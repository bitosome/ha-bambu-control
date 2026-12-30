"""Setup without questions, and one option."""

from __future__ import annotations

from typing import Any

import probatio

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow, OptionsFlowWithReload
from homeassistant.core import callback
from homeassistant.helpers.selector import BooleanSelector

from .bambu_link import TESTED_BAMBU_LAB, printer_entries
from .const import CONF_ALLOW_UNTESTED, DOMAIN


class BambuControlConfigFlow(ConfigFlow, domain=DOMAIN):
    """One entry serves all printers of the Bambu Lab integration."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Create the entry."""
        if not printer_entries(self.hass):
            return self.async_abort(reason="no_printer")
        return self.async_create_entry(title="Bambu Control", data={})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options."""
        return BambuControlOptionsFlow()


class BambuControlOptionsFlow(OptionsFlowWithReload):
    """Allow commands with a version of bambu_lab that nobody has tried."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the switch."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        allowed = self.config_entry.options.get(CONF_ALLOW_UNTESTED, False)
        schema = {probatio.Required(CONF_ALLOW_UNTESTED, default=allowed): BooleanSelector()}
        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(schema),
            description_placeholders={"tested": ", ".join(sorted(TESTED_BAMBU_LAB))},
        )
