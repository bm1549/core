"""Support for sending data to Datadog."""

from datetime import timedelta
import logging
from typing import Any

from datadog import DogStatsd, initialize

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_PORT,
    CONF_PREFIX,
    EVENT_LOGBOOK_ENTRY,
    EVENT_STATE_CHANGED,
    KEY_DATA_LOGGING,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, state as state_helper
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .apm import DatadogApm, load_ddtrace
from .const import (
    CONF_APM_PORT,
    CONF_ENV,
    CONF_LOGS,
    CONF_LOGS_PORT,
    CONF_PROFILING,
    CONF_RATE,
    CONF_TRACES,
    DEFAULT_APM_PORT,
    DEFAULT_ENV,
    DEFAULT_LOGS,
    DEFAULT_LOGS_PORT,
    DEFAULT_PROFILING,
    DEFAULT_TRACES,
    DOMAIN,
)
from .logs import FAULT_LOG_FILENAME, DatadogLogForwarder, read_backfill

_LOGGER = logging.getLogger(__name__)

type DatadogConfigEntry = ConfigEntry[DogStatsd]

LOGS_STORAGE_VERSION = 1
LOGS_SAVE_INTERVAL = timedelta(seconds=10)

CONFIG_SCHEMA = cv.removed(DOMAIN, raise_if_present=False)


async def async_setup_entry(hass: HomeAssistant, entry: DatadogConfigEntry) -> None:
    """Set up Datadog from a config entry."""

    data = entry.data
    options = entry.options
    host = data[CONF_HOST]
    port = data[CONF_PORT]
    prefix = options[CONF_PREFIX]
    sample_rate = options[CONF_RATE]

    statsd_client = DogStatsd(
        host=host, port=port, namespace=prefix, disable_telemetry=True
    )
    entry.runtime_data = statsd_client

    initialize(statsd_host=host, statsd_port=port)

    def logbook_entry_listener(event):
        name = event.data.get("name")
        message = event.data.get("message")

        entry.runtime_data.event(
            title="Home Assistant",
            message=f"%%% \n **{name}** {message} \n %%%",
            tags=[
                f"entity:{event.data.get('entity_id')}",
                f"domain:{event.data.get('domain')}",
            ],
        )

    def state_changed_listener(event):
        state = event.data.get("new_state")
        if state is None or state.state == STATE_UNKNOWN:
            return

        metric = f"{prefix}.{state.domain}"
        tags = [f"entity:{state.entity_id}"]

        for key, value in state.attributes.items():
            if isinstance(value, (float, int, bool)):
                value = int(value) if isinstance(value, bool) else value
                attribute = f"{metric}.{key.replace(' ', '_')}"
                entry.runtime_data.gauge(
                    attribute, value, sample_rate=sample_rate, tags=tags
                )

        try:
            value = state_helper.state_as_number(state)
            entry.runtime_data.gauge(metric, value, sample_rate=sample_rate, tags=tags)
        except ValueError:
            pass

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_LOGBOOK_ENTRY, logbook_entry_listener)
    )
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_STATE_CHANGED, state_changed_listener)
    )

    traces = options.get(CONF_TRACES, DEFAULT_TRACES)
    profiling = options.get(CONF_PROFILING, DEFAULT_PROFILING)
    if traces or profiling:
        try:
            await hass.async_add_import_executor_job(
                load_ddtrace,
                host,
                options.get(CONF_APM_PORT, DEFAULT_APM_PORT),
                options.get(CONF_ENV, DEFAULT_ENV),
            )
        except ImportError:
            _LOGGER.exception("Unable to load ddtrace; traces and profiles are off")
            traces = profiling = False
    if traces or profiling:
        apm = DatadogApm(traces=traces, profiling=profiling)
        await hass.async_add_executor_job(apm.start)

        async def _stop_apm() -> None:
            await hass.async_add_executor_job(apm.stop)

        entry.async_on_unload(_stop_apm)

    if options.get(CONF_LOGS, DEFAULT_LOGS):
        await _async_start_logs(hass, entry, host)


def _logs_store(
    hass: HomeAssistant, entry: DatadogConfigEntry
) -> Store[dict[str, Any]]:
    return Store(hass, LOGS_STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.logs")


async def _async_start_logs(
    hass: HomeAssistant, entry: DatadogConfigEntry, host: str
) -> None:
    """Forward logs, first sending what was logged while nothing forwarded them."""
    store = _logs_store(hass, entry)
    last_sent_ms = ((await store.async_load()) or {}).get("last_sent_ms")
    forwarder = DatadogLogForwarder(
        host, entry.options.get(CONF_LOGS_PORT, DEFAULT_LOGS_PORT), last_sent_ms
    )
    started_ms = forwarder.start()
    forwarder.send_backfill(
        await hass.async_add_executor_job(
            read_backfill,
            hass.data.get(KEY_DATA_LOGGING),
            hass.config.path(FAULT_LOG_FILENAME),
            last_sent_ms,
            started_ms,
        )
    )

    def _cursor() -> dict[str, Any]:
        return {"last_sent_ms": forwarder.last_sent_ms}

    @callback
    def _save_cursor(*_: Any) -> None:
        # Delayed saves are also flushed when Home Assistant stops.
        if forwarder.last_sent_ms is not None:
            store.async_delay_save(_cursor, LOGS_SAVE_INTERVAL.total_seconds())

    _save_cursor()
    entry.async_on_unload(
        async_track_time_interval(hass, _save_cursor, LOGS_SAVE_INTERVAL)
    )

    async def _stop_logs() -> None:
        await hass.async_add_executor_job(forwarder.stop)
        if forwarder.last_sent_ms is not None:
            await store.async_save(_cursor())

    entry.async_on_unload(_stop_logs)


async def async_unload_entry(hass: HomeAssistant, entry: DatadogConfigEntry) -> None:
    """Unload a Datadog config entry."""
    runtime = entry.runtime_data
    runtime.flush()
    runtime.close_socket()


async def async_remove_entry(hass: HomeAssistant, entry: DatadogConfigEntry) -> None:
    """Remove the stored log forwarding position."""
    await _logs_store(hass, entry).async_remove()
