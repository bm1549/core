"""Forward Home Assistant logs to a TCP log listener on the Datadog Agent."""

import json
import logging
from logging.handlers import QueueHandler, QueueListener, SocketHandler
import queue
import traceback
from typing import Any, cast, override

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


class _JsonLineQueueHandler(QueueHandler):
    """Serialize on the logging thread, where the record's trace context is current."""

    @override
    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        return logging.makeLogRecord({"msg": serialize_record(record)})


class _TcpLineHandler(SocketHandler):
    """Send prepared JSON lines, reconnecting with SocketHandler's backoff."""

    @override
    def emit(self, record: logging.LogRecord) -> None:
        self.send(cast(bytes, record.msg))


class DatadogLogForwarder:
    """Ship root logger records to the Agent without blocking the logging thread."""

    def __init__(self, host: str, port: int) -> None:
        """Initialize the forwarder."""
        self._queue: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
        self._queue_handler = _JsonLineQueueHandler(self._queue)
        self._sender = _TcpLineHandler(host, port)
        self._listener = QueueListener(self._queue, self._sender)

    def start(self) -> None:
        """Start forwarding."""
        self._listener.start()
        logging.root.addHandler(self._queue_handler)

    def stop(self) -> None:
        """Stop forwarding and flush queued records; blocks on the network."""
        logging.root.removeHandler(self._queue_handler)
        self._listener.stop()
        self._sender.close()
