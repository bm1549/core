"""Config flow for Datadog."""

from typing import Any, override

from datadog import DogStatsd
import probatio

from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_PREFIX
from homeassistant.core import HomeAssistant, callback

from . import DatadogConfigEntry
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
    DEFAULT_HOST,
    DEFAULT_LOGS,
    DEFAULT_LOGS_PORT,
    DEFAULT_PORT,
    DEFAULT_PREFIX,
    DEFAULT_PROFILING,
    DEFAULT_RATE,
    DEFAULT_TRACES,
    DOMAIN,
)

_APM_DEFAULTS = {
    CONF_TRACES: DEFAULT_TRACES,
    CONF_PROFILING: DEFAULT_PROFILING,
    CONF_LOGS: DEFAULT_LOGS,
    CONF_APM_PORT: DEFAULT_APM_PORT,
    CONF_LOGS_PORT: DEFAULT_LOGS_PORT,
    CONF_ENV: DEFAULT_ENV,
}


class DatadogConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Datadog."""

    VERSION = 1

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle user config flow."""
        errors: dict[str, str] = {}
        if user_input:
            self._async_abort_entries_match(
                {CONF_HOST: user_input[CONF_HOST], CONF_PORT: user_input[CONF_PORT]}
            )
            # Validate connection to Datadog Agent
            success = await validate_datadog_connection(
                self.hass,
                user_input,
            )
            if not success:
                errors["base"] = "cannot_connect"
            else:
                return self.async_create_entry(
                    title=f"Datadog {user_input['host']}",
                    data={
                        CONF_HOST: user_input[CONF_HOST],
                        CONF_PORT: user_input[CONF_PORT],
                    },
                    options={
                        CONF_PREFIX: user_input[CONF_PREFIX],
                        CONF_RATE: user_input[CONF_RATE],
                    },
                )
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_HOST, default=DEFAULT_HOST): str,
                    probatio.Required(CONF_PORT, default=DEFAULT_PORT): int,
                    probatio.Required(CONF_PREFIX, default=DEFAULT_PREFIX): str,
                    probatio.Required(CONF_RATE, default=DEFAULT_RATE): int,
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: DatadogConfigEntry) -> OptionsFlow:
        """Get the options flow handler."""
        return DatadogOptionsFlowHandler()


def _options_schema(current: dict[str, Any]) -> probatio.Schema:
    """Return the options schema with the current values as defaults."""
    return probatio.Schema(
        {
            probatio.Required(CONF_PREFIX, default=current[CONF_PREFIX]): str,
            probatio.Required(CONF_RATE, default=current[CONF_RATE]): int,
            probatio.Required(CONF_TRACES, default=current[CONF_TRACES]): bool,
            probatio.Required(CONF_PROFILING, default=current[CONF_PROFILING]): bool,
            probatio.Required(CONF_LOGS, default=current[CONF_LOGS]): bool,
            probatio.Required(CONF_APM_PORT, default=current[CONF_APM_PORT]): int,
            probatio.Required(CONF_LOGS_PORT, default=current[CONF_LOGS_PORT]): int,
            probatio.Optional(CONF_ENV, default=current[CONF_ENV]): str,
        }
    )


class DatadogOptionsFlowHandler(OptionsFlowWithReload):
    """Handle Datadog options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the Datadog options."""
        data = self.config_entry.data
        current = {
            CONF_PREFIX: data.get(CONF_PREFIX, DEFAULT_PREFIX),
            CONF_RATE: data.get(CONF_RATE, DEFAULT_RATE),
            **_APM_DEFAULTS,
            **self.config_entry.options,
        }

        if user_input is None:
            return self.async_show_form(
                step_id="init", data_schema=_options_schema(current)
            )

        if await validate_datadog_connection(self.hass, {**data, **user_input}):
            return self.async_create_entry(data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=_options_schema({**current, **user_input}),
            errors={"base": "cannot_connect"},
        )


async def validate_datadog_connection(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> bool:
    """Attempt to send a test metric to the Datadog agent."""
    try:
        client = DogStatsd(user_input[CONF_HOST], user_input[CONF_PORT])
        await hass.async_add_executor_job(client.increment, "connection_test")
    except OSError, ValueError:
        return False
    else:
        return True
