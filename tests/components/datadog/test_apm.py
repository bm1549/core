"""Tests for Datadog APM traces and profiling."""

from collections.abc import Generator
import os
import sys
from types import ModuleType
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.datadog.const import DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant

from .common import MOCK_DATA, MOCK_OPTIONS
from .conftest import FakeDdtrace


@pytest.fixture(autouse=True)
def mock_dogstatsd() -> Generator[None]:
    """Keep the metrics client off the network."""
    with patch("homeassistant.components.datadog.DogStatsd"):
        yield


async def _setup(hass: HomeAssistant, **options: object) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data=MOCK_DATA, options={**MOCK_OPTIONS, **options}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_disabled_does_not_import_ddtrace(
    hass: HomeAssistant, fake_ddtrace: FakeDdtrace
) -> None:
    """Test ddtrace is not loaded unless traces or profiling are on."""
    await _setup(hass)

    assert fake_ddtrace.imported == []


async def test_configures_ddtrace_before_import(
    hass: HomeAssistant, fake_ddtrace: FakeDdtrace
) -> None:
    """Test ddtrace is configured from the entry before it is imported."""
    await _setup(hass, traces=True, apm_port=9126, env="home")

    assert "ddtrace.auto" in fake_ddtrace.imported
    assert fake_ddtrace.env_at_import == {
        "DD_AGENT_HOST": "localhost",
        "DD_TRACE_AGENT_PORT": "9126",
        "DD_ENV": "home",
        "DD_SERVICE": "home-assistant",
        "DD_VERSION": HA_VERSION,
        "DD_TRACE_SQLITE3_ENABLED": "false",
        "DD_TRACE_JINJA2_ENABLED": "false",
        "DD_TRACE_REMOVE_INTEGRATION_SERVICE_NAMES_ENABLED": "true",
        "DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE": "false",
    }


async def test_user_environment_wins(
    hass: HomeAssistant, fake_ddtrace: FakeDdtrace
) -> None:
    """Test settings the user already set in the environment are kept."""
    os.environ["DD_SERVICE"] = "my-hass"
    os.environ["DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE"] = "true"

    await _setup(hass, traces=True)

    assert fake_ddtrace.env_at_import["DD_SERVICE"] == "my-hass"
    # Unloading modules would break the running instance, so this one is forced.
    assert fake_ddtrace.env_at_import["DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE"] == "false"


async def test_ddtrace_already_loaded(
    hass: HomeAssistant,
    fake_ddtrace: FakeDdtrace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a ddtrace loaded elsewhere keeps its own configuration."""
    sys.modules["ddtrace"] = ModuleType("ddtrace")
    sys.modules["ddtrace"].__path__ = []

    await _setup(hass, traces=True)

    assert "DD_AGENT_HOST" not in fake_ddtrace.env_at_import
    assert "its own configuration is used" in caplog.text


@pytest.mark.parametrize(
    ("options", "tracer_enabled", "profiler_started"),
    [
        pytest.param({"traces": True}, True, False, id="traces"),
        pytest.param({"profiling": True}, False, True, id="profiling"),
        pytest.param({"traces": True, "profiling": True}, True, True, id="both"),
    ],
)
async def test_start_and_unload(
    hass: HomeAssistant,
    fake_ddtrace: FakeDdtrace,
    options: dict[str, bool],
    tracer_enabled: bool,
    profiler_started: bool,
) -> None:
    """Test tracing and profiling follow the options and stop on unload."""
    entry = await _setup(hass, **options)

    assert fake_ddtrace.tracer.enabled is tracer_enabled
    assert fake_ddtrace.profiler_cls.return_value.start.called is profiler_started

    assert await hass.config_entries.async_unload(entry.entry_id)

    assert fake_ddtrace.tracer.enabled is False
    assert fake_ddtrace.profiler_cls.return_value.stop.called is profiler_started


async def test_changed_settings_need_restart(
    hass: HomeAssistant,
    fake_ddtrace: FakeDdtrace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test changing settings ddtrace only reads at import asks for a restart."""
    entry = await _setup(hass, traces=True)

    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "apm_port": 9126}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert fake_ddtrace.imported.count("ddtrace.auto") == 1
    assert "Restart Home Assistant" in caplog.text


async def test_ddtrace_import_fails(
    hass: HomeAssistant,
    fake_ddtrace: FakeDdtrace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test metrics keep working when ddtrace cannot be imported."""
    with patch.dict(sys.modules, {"ddtrace.auto": None}):
        entry = await _setup(hass, traces=True, profiling=True)

    assert entry.state is ConfigEntryState.LOADED
    assert "Unable to load ddtrace" in caplog.text
    assert fake_ddtrace.profiler_cls.call_count == 0
    assert await hass.config_entries.async_unload(entry.entry_id)
