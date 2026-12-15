"""Forward Home Assistant logs to a TCP log listener on the Datadog Agent."""

from datetime import datetime
import json
import logging
from logging.handlers import QueueHandler, QueueListener, SocketHandler
import os
import queue
import re
import time
import traceback
from typing import Any, cast, override

# Home Assistant appends native crash dumps here, in the config directory.
FAULT_LOG_FILENAME = "home-assistant.log.fault"

# The header of a record in Home Assistant's log file; other lines continue it.
_FILE_RECORD = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}) "
    r"([A-Z]+) \((.*?)\) \[(.*?)\] ?(.*)$"
)

# Set on each record by ddtrace's log injection when ddtrace is loaded.
_CORRELATION_ATTRS = ("dd.trace_id", "dd.span_id", "dd.service", "dd.env", "dd.version")


def serialize_record(record: logging.LogRecord) -> bytes:
    """Return the record as one JSON line using Datadog's standard attributes."""
    line: dict[str, Any] = {
        "timestamp": int(record.created * 1000),
        "status": record.levelname.lower(),
        "message": record.getMessage(),
        "logger": {"name": record.name, "thread_name": record.threadName},
    }
    if record.exc_info and (exc := record.exc_info[1]) is not None:
        line["error"] = {
            "kind": type(exc).__name__,
            "message": str(exc),
            "stack": "".join(traceback.format_exception(exc)),
        }
    for attr in _CORRELATION_ATTRS:
        if (value := record.__dict__.get(attr)) not in (None, "", "0", 0):
            line[attr] = value
    return json.dumps(line, default=str).encode() + b"\n"


def _prepared(line: bytes, timestamp_ms: int) -> logging.LogRecord:
    return logging.makeLogRecord({"msg": line, "timestamp_ms": timestamp_ms})


def _file_record_line(
    timestamp_ms: int, header: re.Match[str], continuation: list[str]
) -> bytes:
    message = [header[5]]
    stack: list[str] = []
    for text in continuation:
        if stack or text.startswith("Traceback (most recent call last):"):
            stack.append(text)
        else:
            message.append(text)
    line: dict[str, Any] = {
        "timestamp": timestamp_ms,
        "status": header[2].lower(),
        "message": "\n".join(message),
        "logger": {"name": header[4], "thread_name": header[3]},
        "backfill": True,
    }
    if stack:
        line["error"] = {"stack": "\n".join(stack)}
    return json.dumps(line).encode() + b"\n"


def _read_log_file(path: str, after_ms: int, before_ms: int) -> list[logging.LogRecord]:
    """Return the file's records logged after after_ms and before before_ms."""
    records: list[logging.LogRecord] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as file:
            lines = file.read().splitlines()
    except FileNotFoundError:
        return records

    def flush(header: re.Match[str] | None, continuation: list[str]) -> None:
        if header is None:
            return
        timestamp_ms = int(datetime.fromisoformat(header[1]).timestamp() * 1000)
        if after_ms < timestamp_ms < before_ms:
            records.append(
                _prepared(
                    _file_record_line(timestamp_ms, header, continuation),
                    timestamp_ms,
                )
            )

    header: re.Match[str] | None = None
    continuation: list[str] = []
    for text in lines:
        if match := _FILE_RECORD.match(text):
            flush(header, continuation)
            header, continuation = match, []
        else:
            continuation.append(text)
    flush(header, continuation)
    return records


def _read_fault_file(path: str, after_ms: int) -> list[logging.LogRecord]:
    """Return a crash dump written after after_ms as one critical record."""
    try:
        timestamp_ms = int(os.path.getmtime(path) * 1000)
        with open(path, encoding="utf-8", errors="replace") as file:
            dump = file.read().strip()
    except FileNotFoundError:
        return []
    if not dump or timestamp_ms <= after_ms:
        return []
    line = {
        "timestamp": timestamp_ms,
        "status": "critical",
        "message": "Home Assistant crashed",
        "logger": {"name": "faulthandler"},
        "error": {"kind": "Fatal Python error", "stack": dump},
        "backfill": True,
    }
    return [_prepared(json.dumps(line).encode() + b"\n", timestamp_ms)]


def read_backfill(
    log_path: str | None, fault_path: str, last_sent_ms: int | None, started_ms: int
) -> list[logging.LogRecord]:
    """Return logged records the live forwarder never saw; blocking.

    That is the current run's records from before forwarding started and, once
    something was sent before, the previous run's records after the last one sent,
    which covers a crash. Without a previous send, the previous run is skipped.
    """
    records: list[logging.LogRecord] = []
    if last_sent_ms is not None:
        if log_path is not None:
            records += _read_log_file(f"{log_path}.1", last_sent_ms, started_ms)
        records += _read_fault_file(fault_path, last_sent_ms)
    if log_path is not None:
        records += _read_log_file(log_path, last_sent_ms or 0, started_ms)
    return records


class _JsonLineQueueHandler(QueueHandler):
    """Serialize on the logging thread, where the record's trace context is current."""

    @override
    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        return _prepared(serialize_record(record), int(record.created * 1000))


class _TcpLineHandler(SocketHandler):
    """Send prepared JSON lines, reconnecting with SocketHandler's backoff."""

    def __init__(self, host: str, port: int, last_sent_ms: int | None) -> None:
        """Initialize the handler."""
        super().__init__(host, port)
        self.last_sent_ms = last_sent_ms

    @override
    def emit(self, record: logging.LogRecord) -> None:
        self.send(cast(bytes, record.msg))
        # SocketHandler drops the socket when a send fails.
        if self.sock is not None:
            self.last_sent_ms = max(
                self.last_sent_ms or 0, record.__dict__["timestamp_ms"]
            )


class DatadogLogForwarder:
    """Ship root logger records to the Agent without blocking the logging thread."""

    def __init__(self, host: str, port: int, last_sent_ms: int | None) -> None:
        """Initialize the forwarder."""
        self._queue: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
        self._queue_handler = _JsonLineQueueHandler(self._queue)
        self._sender = _TcpLineHandler(host, port, last_sent_ms)
        self._listener = QueueListener(self._queue, self._sender)

    @property
    def last_sent_ms(self) -> int | None:
        """Return the timestamp of the newest record sent to the Agent."""
        return self._sender.last_sent_ms

    def start(self) -> int:
        """Start forwarding; return the time from which records are sent live."""
        self._listener.start()
        logging.root.addHandler(self._queue_handler)
        return int(time.time() * 1000)

    def send_backfill(self, records: list[logging.LogRecord]) -> None:
        """Queue records from read_backfill."""
        for record in records:
            self._queue.put(record)

    def stop(self) -> None:
        """Stop forwarding and flush queued records; blocks on the network."""
        logging.root.removeHandler(self._queue_handler)
        self._listener.stop()
        self._sender.close()
