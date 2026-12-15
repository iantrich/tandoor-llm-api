"""Config flow for the Tandoor LLM API integration."""

from __future__ import annotations

from typing import Any

import probatio
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import DOMAIN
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


class TandoorConfigFlow(ConfigFlow, domain=DOMAIN):
    """Collect and verify a Tandoor URL and API token.

    The token lives in Home Assistant's config entry store, not in this
    repository and not in a file on disk.
    """

    VERSION = 1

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
