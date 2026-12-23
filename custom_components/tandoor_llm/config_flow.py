"""Config flow for the Tandoor LLM API integration."""

from __future__ import annotations

from typing import Any

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import CONF_HOUSE_RULES, DOMAIN
from .tandoor_client import (
    TandoorAPIError,
    TandoorAuthError,
    TandoorClient,
    normalize_url,
)

STEP_USER_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_URL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.URL)
        ),
        probatio.Required(CONF_TOKEN): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)


OPTIONS_SCHEMA = probatio.Schema(
    {
        probatio.Optional(CONF_HOUSE_RULES): TextSelector(
            TextSelectorConfig(multiline=True)
        ),
    }
)


class TandoorOptionsFlow(OptionsFlowWithReload):
    """Edit the house rules that are returned with every skill."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the only step."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )


class TandoorConfigFlow(ConfigFlow, domain=DOMAIN):
    """Collect and verify a Tandoor URL and API token.

    The token lives in Home Assistant's config entry store, not in this
    repository and not in a file on disk.
    """

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> TandoorOptionsFlow:
        """Return the options flow."""
        return TandoorOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                url = normalize_url(user_input[CONF_URL])
            except ValueError:
                errors["base"] = "invalid_url"
            else:
                await self.async_set_unique_id(url)
                self._abort_if_unique_id_configured()
                client = TandoorClient(
                    async_get_clientsession(self.hass), url, user_input[CONF_TOKEN]
                )
                try:
                    await client.validate()
                except TandoorAuthError:
                    errors["base"] = "invalid_auth"
                except TandoorAPIError:
                    errors["base"] = "cannot_connect"
                else:
                    return self.async_create_entry(
                        title=url, data={CONF_URL: url, CONF_TOKEN: user_input[CONF_TOKEN]}
                    )

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )
