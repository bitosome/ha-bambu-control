"""Printer commands that the Bambu Lab integration lacks, sent over its own connection."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .printer import BambuControlEntry, Printers
from .services import async_setup_services
from .websocket import async_setup_websocket

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.SENSOR]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions and the reads."""
    async_setup_services(hass)
    async_setup_websocket(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: BambuControlEntry) -> None:
    """Take over the printers of bambu_lab."""
    entry.runtime_data = Printers(hass, entry)
    await entry.runtime_data.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: BambuControlEntry) -> None:
    """Remove the sensors. The printers are let go of right after."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
