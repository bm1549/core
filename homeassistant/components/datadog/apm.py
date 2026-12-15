"""Datadog APM traces and profiling through ddtrace."""

import logging
import os
import sys
from typing import Any

from homeassistant.const import __version__ as HA_VERSION

from .const import SERVICE_NAME

_LOGGER = logging.getLogger(__name__)

# ddtrace is configured once per process, when it is imported.
_loaded: dict[str, dict[str, str]] = {}


def load_ddtrace(host: str, apm_port: int, env: str) -> None:
    """Configure and import ddtrace, which reads its settings only when imported.

    Blocking: run in the import executor.
    """
    settings = {"DD_AGENT_HOST": host, "DD_TRACE_AGENT_PORT": str(apm_port)}
    if env:
        settings["DD_ENV"] = env

    if (loaded_settings := _loaded.get("settings")) is not None:
        if settings != loaded_settings:
            _LOGGER.warning(
                "Restart Home Assistant to apply the changed Datadog APM settings"
            )
        return

    if "ddtrace" in sys.modules:
        _LOGGER.warning(
            "The ddtrace library was loaded before the Datadog integration, so"
            " its own configuration is used instead of the integration's"
        )
    else:
        for key, value in {
            **settings,
            "DD_SERVICE": SERVICE_NAME,
            "DD_VERSION": HA_VERSION,
            # The recorder's constant writes would drown out everything else.
            "DD_TRACE_SQLITE3_ENABLED": "false",
            # Every template render would be a span.
            "DD_TRACE_JINJA2_ENABLED": "false",
            # Keep spans from libraries like requests under Home Assistant's
            # service instead of a service per library.
            "DD_TRACE_REMOVE_INTEGRATION_SERVICE_NAMES_ENABLED": "true",
        }.items():
            os.environ.setdefault(key, value)
    # ddtrace unloads already-imported modules when gevent is installed,
    # which would break a running Home Assistant.
    os.environ["DD_UNLOAD_MODULES_FROM_SITECUSTOMIZE"] = "false"

    import ddtrace.auto  # noqa: F401, PLC0415

    _loaded["settings"] = settings


class DatadogApm:
    """Turn ddtrace tracing and profiling on and off for a config entry."""

    def __init__(self, traces: bool, profiling: bool) -> None:
        """Initialize."""
        self._traces = traces
        self._profiling = profiling
        self._profiler: Any = None

    def start(self) -> None:
        """Start tracing and profiling as configured; blocking."""
        from ddtrace.trace import tracer  # noqa: PLC0415

        tracer.enabled = self._traces
        if self._profiling:
            from ddtrace.profiling import Profiler  # noqa: PLC0415

            self._profiler = Profiler()
            self._profiler.start()

    def stop(self) -> None:
        """Stop tracing and profiling; blocking."""
        from ddtrace.trace import tracer  # noqa: PLC0415

        tracer.enabled = False
        if self._profiler is not None:
            self._profiler.stop()
            self._profiler = None
