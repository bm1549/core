"""Tests for forwarding logs to the Datadog Agent."""

import asyncio
from collections.abc import AsyncGenerator, Generator
import json
import logging
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.datadog.const import DOMAIN
from homeassistant.const import KEY_DATA_LOGGING
from homeassistant.core import HomeAssistant

from .common import MOCK_OPTIONS

_LOGGER = logging.getLogger("tests.datadog.forwarded")


class LogListener:
    """A TCP log listener that collects the JSON lines it receives."""

    def __init__(self) -> None:
        """Initialize."""
        self.lines: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.port = 0

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Queue every line from a connection."""
        while line := await reader.readline():
            self.lines.put_nowait(json.loads(line))
        writer.close()

    async def next_from(self, logger_name: str) -> dict[str, Any]:
        """Return the next line logged by the given logger."""
        async with asyncio.timeout(5):
            while (line := await self.lines.get())["logger"]["name"] != logger_name:
                pass
        return line


def _fail() -> None:
    raise ValueError("bad value")


@pytest.fixture(autouse=True)
def mock_dogstatsd() -> Generator[None]:
    """Keep the metrics client off the network."""
    with patch("homeassistant.components.datadog.DogStatsd"):
        yield


@pytest.fixture
async def listener(socket_enabled: None) -> AsyncGenerator[LogListener]:
    """Run a log listener on a free local port."""
    log_listener = LogListener()
    server = await asyncio.start_server(log_listener.handle, "127.0.0.1", 0)
    log_listener.port = server.sockets[0].getsockname()[1]
    yield log_listener
    server.close()


@pytest.fixture
async def entry(hass: HomeAssistant, listener: LogListener) -> MockConfigEntry:
    """Set up an entry that forwards logs to the listener."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "127.0.0.1", "port": 8125},
        options={**MOCK_OPTIONS, "logs": True, "logs_port": listener.port},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_forwards_log(
    hass: HomeAssistant, entry: MockConfigEntry, listener: LogListener
) -> None:
    """Test a record arrives as a JSON line with Datadog's standard attributes."""
    _LOGGER.warning("Disk %s is full", "sda")

    line = await listener.next_from(_LOGGER.name)

    assert line["status"] == "warning"
    assert line["message"] == "Disk sda is full"
    assert line["logger"]["thread_name"] == "MainThread"
    assert isinstance(line["timestamp"], int)
    assert "error" not in line
    assert not any(key.startswith("dd.") for key in line)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_forwards_exception(
    hass: HomeAssistant, entry: MockConfigEntry, listener: LogListener
) -> None:
    """Test an exception is sent as Datadog error attributes."""
    try:
        _fail()
    except ValueError:
        _LOGGER.exception("Update failed")

    line = await listener.next_from(_LOGGER.name)

    assert line["status"] == "error"
    assert line["message"] == "Update failed"
    assert line["error"]["kind"] == "ValueError"
    assert line["error"]["message"] == "bad value"
    assert 'raise ValueError("bad value")' in line["error"]["stack"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_forwards_trace_correlation(
    hass: HomeAssistant, entry: MockConfigEntry, listener: LogListener
) -> None:
    """Test the trace context ddtrace's log injection adds is sent along."""
    _LOGGER.warning(
        "In a span",
        extra={"dd.trace_id": "6981e9ec00000000a1b2c3d4e5f60718", "dd.span_id": "42"},
    )

    line = await listener.next_from(_LOGGER.name)

    assert line["dd.trace_id"] == "6981e9ec00000000a1b2c3d4e5f60718"
    assert line["dd.span_id"] == "42"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_stops_on_unload(
    hass: HomeAssistant, entry: MockConfigEntry, listener: LogListener
) -> None:
    """Test records logged after unload are not forwarded."""
    _LOGGER.warning("Before")
    assert (await listener.next_from(_LOGGER.name))["message"] == "Before"

    assert await hass.config_entries.async_unload(entry.entry_id)
    _LOGGER.warning("After")

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await listener.next_from(_LOGGER.name)


@pytest.mark.usefixtures("socket_enabled")
async def test_agent_unreachable(hass: HomeAssistant) -> None:
    """Test logging keeps working while the listener is down."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "127.0.0.1", "port": 8125},
        options={**MOCK_OPTIONS, "logs": True, "logs_port": 1},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)

    _LOGGER.warning("Nobody is listening")

    assert await hass.config_entries.async_unload(entry.entry_id)


_BACKFILL_LOGGER = "custom_components.flaky"
_CURSOR_MS = 1767268800000  # 2026-01-01 12:00:00 UTC
_CURRENT_LOG = """\
2026-01-01 11:59:59.000+00:00 WARNING (MainThread) [custom_components.flaky] Already sent
2026-01-01 12:00:01.500+00:00 WARNING (SyncWorker_0) [custom_components.flaky] Slow setup
2026-01-01 12:00:02.000+00:00 ERROR (Thread-3 (_run)) [custom_components.flaky] Setup failed
line two of the message
Traceback (most recent call last):
  File "flaky.py", line 1, in setup
ValueError: bad value
"""
_PREVIOUS_LOG = """\
2026-01-01 11:30:00.000+00:00 INFO (MainThread) [custom_components.flaky] Sent before the crash
2026-01-01 12:00:00.250+00:00 CRITICAL (MainThread) [custom_components.flaky] Last words
"""


async def _received(listener: LogListener) -> list[dict[str, Any]]:
    """Return the backfilled lines received until the listener goes quiet."""
    lines = []
    try:
        while True:
            async with asyncio.timeout(0.5):
                line = await listener.lines.get()
            if line.get("backfill"):
                lines.append(line)
    except TimeoutError:
        return lines


@pytest.fixture
def log_files(hass: HomeAssistant, tmp_path: Path) -> Path:
    """Point Home Assistant's log and crash dump at temporary files."""
    hass.config.config_dir = str(tmp_path)
    log_path = tmp_path / "home-assistant.log"
    log_path.write_text(_CURRENT_LOG)
    (tmp_path / "home-assistant.log.1").write_text(_PREVIOUS_LOG)
    hass.data[KEY_DATA_LOGGING] = str(log_path)
    return tmp_path


async def _setup_logs(
    hass: HomeAssistant, listener: LogListener, entry_id: str = "entry"
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id=entry_id,
        data={"host": "127.0.0.1", "port": 8125},
        options={**MOCK_OPTIONS, "logs": True, "logs_port": listener.port},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    return entry


@pytest.mark.usefixtures("log_files")
async def test_backfill_first_run(hass: HomeAssistant, listener: LogListener) -> None:
    """Test the first run sends this run's earlier records but not the last run's."""
    entry = await _setup_logs(hass, listener)

    lines = await _received(listener)

    assert [line["message"] for line in lines] == [
        "Already sent",
        "Slow setup",
        "Setup failed\nline two of the message",
    ]
    failed = lines[2]
    assert failed["status"] == "error"
    assert failed["backfill"] is True
    assert failed["timestamp"] == _CURSOR_MS + 2000
    assert failed["logger"] == {
        "name": _BACKFILL_LOGGER,
        "thread_name": "Thread-3 (_run)",
    }
    assert failed["error"]["stack"].endswith("ValueError: bad value")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_backfill_after_crash(
    hass: HomeAssistant,
    listener: LogListener,
    log_files: Path,
    hass_storage: dict[str, Any],
) -> None:
    """Test records and the crash dump after the last sent record are sent."""
    hass_storage["datadog.entry.logs"] = {
        "version": 1,
        "minor_version": 1,
        "key": "datadog.entry.logs",
        "data": {"last_sent_ms": _CURSOR_MS},
    }
    fault = log_files / "home-assistant.log.fault"
    fault.write_text("Fatal Python error: Segmentation fault\n")
    os.utime(fault, (_CURSOR_MS / 1000 + 1, _CURSOR_MS / 1000 + 1))

    entry = await _setup_logs(hass, listener)
    lines = await _received(listener)

    assert [(line["logger"]["name"], line["message"]) for line in lines] == [
        (_BACKFILL_LOGGER, "Last words"),
        ("faulthandler", "Home Assistant crashed"),
        (_BACKFILL_LOGGER, "Slow setup"),
        (_BACKFILL_LOGGER, "Setup failed\nline two of the message"),
    ]
    crash = lines[1]
    assert crash["status"] == "critical"
    assert crash["error"]["stack"] == "Fatal Python error: Segmentation fault"
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("log_files")
async def test_saves_last_sent(
    hass: HomeAssistant, listener: LogListener, hass_storage: dict[str, Any]
) -> None:
    """Test the newest sent record is remembered for the next start."""
    entry = await _setup_logs(hass, listener)
    _LOGGER.warning("Live record")
    live = await listener.next_from(_LOGGER.name)

    assert await hass.config_entries.async_unload(entry.entry_id)

    assert (
        hass_storage["datadog.entry.logs"]["data"]["last_sent_ms"]
        >= (live["timestamp"])
    )


async def test_remove_entry_deletes_position(
    hass: HomeAssistant, listener: LogListener, hass_storage: dict[str, Any]
) -> None:
    """Test removing the entry removes its stored position."""
    entry = await _setup_logs(hass, listener)
    _LOGGER.warning("Live record")
    await listener.next_from(_LOGGER.name)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert "datadog.entry.logs" in hass_storage

    await hass.config_entries.async_remove(entry.entry_id)

    assert "datadog.entry.logs" not in hass_storage
