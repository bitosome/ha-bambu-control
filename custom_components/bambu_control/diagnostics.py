"""Diagnostics: versions, states and yes/no facts. No serial number, print name, colour or file."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant

from . import commands, decode
from .bambu_link import TESTED_BAMBU_LAB
from .const import API_VERSION, VERSION
from .models import PrinterState
from .printer import BambuControlEntry


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: BambuControlEntry) -> dict[str, Any]:
    """Return what helps to find a fault."""
    printers = entry.runtime_data.by_entry.values()
    return {
        "version": VERSION,
        "api_version": API_VERSION,
        "tested_bambu_lab": sorted(TESTED_BAMBU_LAB),
        "options": dict(entry.options),
        "printers": [
            {
                "serial": REDACTED,
                "bambu_lab_version": printer.link.bambu_lab_version,
                "status": printer.status.value,
                "supports": commands.supports(printer.state),
                "print_start": {
                    "state": printer.start.state,
                    "code": printer.start.attributes["code"],
                },
                "last_known": _state(printer.state) if printer.state else None,
            }
            for printer in printers
        ],
    }


def _state(state: PrinterState) -> dict[str, Any]:
    return {
        "model": state.model,
        "gcode_state": state.gcode_state,
        "print_error": decode.error_code(state.print_error) if state.print_error else None,
        "fdm": state.fdm,
        "job_blocks_resume": state.job_blocks_resume,
        "active_nozzle": state.active_nozzle,
        "switching": state.switching,
        "filament_moving": state.filament_moving,
        "calibrating": state.calibrating,
        "updating": state.updating,
        "ams_setting_up": state.ams_setting_up,
        "chamber_cooling": state.chamber_cooling,
        "door_open": state.door_open,
        "storage_ok": state.storage_ok,
        "features": sorted(state.features),
        "nozzles": {
            side: {
                "installed": nozzle.installed,
                "diameter": nozzle.diameter,
                "flow": nozzle.flow,
                "has_filament": nozzle.has_filament,
                "source_known": nozzle.loaded is not None,
            }
            for side, nozzle in state.nozzles.items()
        },
        "trays": [
            {
                "ams": tray.ams_number,
                "tray": tray.tray_number,
                "external": tray.slot.external,
                "nozzles": sorted(tray.nozzles),
                "filled": tray.filled,
                "type_known": tray.type is not None,
                "drying": tray.drying,
                "has_entity": tray.entity_id is not None,
            }
            for tray in state.trays
        ],
    }
