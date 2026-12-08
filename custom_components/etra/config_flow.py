"""Config and options flow for ETRA."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import EtraApiError, EtraAuthError, EtraClient, EtraConnectionError, EtraError
from .const import (
    CONF_INCLUDE_INACTIVE,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DOMAIN,
    MAX_SCAN_INTERVAL_HOURS,
    MIN_SCAN_INTERVAL_HOURS,
)
from .coordinator import include_inactive_supplies, normalize_scan_interval

_LOGGER = logging.getLogger(__name__)

_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)
_REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): str})


async def _async_validate(hass, username: str, password: str) -> bool:
    """Return True when the account has at least one classified supply."""
    session = async_get_clientsession(hass)
    client = EtraClient(session, username, password)
    supplies = await client.async_get_supplies()
    return bool(supplies)


class EtraConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config entry for an ETRA account."""

    VERSION = 1

    def __init__(self) -> None:
        self._reauth_username = ""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for Sportello Online credentials."""
        errors: dict[str, str] = {}
        username_default = ""
        if user_input is not None:
            username = str(user_input[CONF_USERNAME]).strip()
            username_default = username
            password = str(user_input[CONF_PASSWORD])
            error = await self._async_credentials_error(username, password)
            if error is None:
                await self.async_set_unique_id(username.lower())
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=username,
                    data={CONF_USERNAME: username, CONF_PASSWORD: password},
                )
            errors["base"] = error
        schema = _USER_SCHEMA
        if username_default:
            schema = vol.Schema(
                {
                    vol.Required(CONF_USERNAME, default=username_default): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            )
        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start a password update after authentication fails."""
        self._reauth_username = str(entry_data.get(CONF_USERNAME, "")).strip()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the current password."""
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        errors: dict[str, str] = {}
        if entry is None:
            return self.async_abort(reason="reauth_successful")
        if user_input is not None:
            password = str(user_input[CONF_PASSWORD])
            error = await self._async_credentials_error(self._reauth_username, password)
            if error is None:
                return self.async_update_reload_and_abort(
                    entry,
                    data={**entry.data, CONF_PASSWORD: password},
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_REAUTH_SCHEMA,
            errors=errors,
            description_placeholders={"username": self._reauth_username},
        )

    async def _async_credentials_error(self, username: str, password: str) -> str | None:
        if not username or not password:
            return "invalid_auth"
        try:
            found = await _async_validate(self.hass, username, password)
        except EtraAuthError:
            return "invalid_auth"
        except (EtraConnectionError, EtraApiError):
            return "cannot_connect"
        except EtraError:
            return "cannot_connect"
        except Exception:  # noqa: BLE001 - config flow must stay on the form
            _LOGGER.exception("Unexpected error while validating the ETRA account")
            return "unknown"
        if not found:
            return "no_supplies"
        return None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> EtraOptionsFlow:
        """Return the options flow."""
        return EtraOptionsFlow(config_entry)


class EtraOptionsFlow(OptionsFlow):
    """Change the polling interval and inactive-supply filter."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit integration options."""
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    CONF_SCAN_INTERVAL: normalize_scan_interval(
                        user_input[CONF_SCAN_INTERVAL]
                    ),
                    CONF_INCLUDE_INACTIVE: bool(user_input[CONF_INCLUDE_INACTIVE]),
                },
            )
        options = self._config_entry.options
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL,
                    default=normalize_scan_interval(
                        options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_HOURS)
                    ),
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=MIN_SCAN_INTERVAL_HOURS, max=MAX_SCAN_INTERVAL_HOURS),
                ),
                vol.Required(
                    CONF_INCLUDE_INACTIVE,
                    default=include_inactive_supplies(options),
                ): bool,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
