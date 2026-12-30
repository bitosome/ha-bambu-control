"""Three sensors on the printer's own device: can it be controlled, the start of a print, and its error."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import MATCH_ALL, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import commands, decode, errors, plan, start
from .bambu_link import LinkStatus
from .const import API_VERSION, CONTROL, PRINT_START, PRINTER_ERROR, VERSION
from .models import SIDES
from .printer import BambuControlEntry, Printer

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: BambuControlEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sensors of every printer, also of those that appear later."""

    @callback
    def add(printer: Printer) -> None:
        async_add_entities([ControlSensor(printer), PrintStartSensor(printer), PrinterErrorSensor(printer)])

    entry.runtime_data.for_each(add)


class PrinterSensor(SensorEntity):
    """A sensor that is written when its own state or attributes change."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # Print names and lists that change often have no place in the history.
    _unrecorded_attributes = frozenset({MATCH_ALL})
    key: str

    def __init__(self, printer: Printer) -> None:
        self.printer = printer
        self.device_entry = printer.device
        self._attr_translation_key = self.key
        self._attr_unique_id = f"{printer.serial}_{self.key}"
        self._shown = self._show()

    def _read(self) -> tuple[str | None, dict[str, Any]]:
        """Return state and attributes. None: not known at the moment."""
        raise NotImplementedError

    def _show(self) -> tuple[str | None, dict[str, Any]]:
        self._attr_native_value, self._attr_extra_state_attributes = shown = self._read()
        self._attr_available = shown[0] is not None
        return shown

    async def async_added_to_hass(self) -> None:
        """Follow the printer."""
        await super().async_added_to_hass()
        self.async_on_remove(self.printer.listen(self._changed))
        self._shown = self._show()

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Nothing here depends on the entity id."""
        super().async_entity_id_changed(old_entity_id)

    @callback
    def _changed(self) -> None:
        before = self._shown
        self._shown = self._show()
        if self._shown != before:
            self.async_write_ha_state()


class ControlSensor(PrinterSensor):
    """Can commands be sent, and which."""

    key = CONTROL
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [status.value for status in LinkStatus]

    def _read(self) -> tuple[str, dict[str, Any]]:
        state = self.printer.state
        nozzles = state.nozzles if state else {}
        ready = state is not None and self.printer.status is LinkStatus.READY
        blocks = plan.printer_blocks(state, starting=self.printer.start.active) if ready else []
        return self.printer.status.value, {
            "api_version": API_VERSION,
            "version": VERSION,
            "bambu_lab_version": self.printer.link.bambu_lab_version,
            "supports": commands.supports(state),
            "limits": commands.LIMITS,
            "blocked": [block.code for block in blocks],
            "nozzles": {
                side: {
                    "diameter": nozzles[side].diameter if side in nozzles else None,
                    "flow": nozzles[side].flow if side in nozzles else None,
                }
                for side in SIDES
            },
        }


class PrintStartSensor(PrinterSensor):
    """The start of a print in progress, or the last one."""

    key = PRINT_START
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = start.STATES

    def _read(self) -> tuple[str, dict[str, Any]]:
        return self.printer.start.state, dict(self.printer.start.attributes)


class PrinterErrorSensor(PrinterSensor):
    """The error that the printer shows, with the answers it offers. Not available while it is offline."""

    key = PRINTER_ERROR

    def _read(self) -> tuple[str | None, dict[str, Any]]:
        state = self.printer.state
        if state is None or self.printer.status is not LinkStatus.READY:
            return None, {}
        if not state.print_error:
            return "none", {"message": None, "actions": []}
        offered = errors.actions(state.model, state.print_error)
        return decode.error_code(state.print_error), {
            "message": self.printer.link.error_text(state.print_error),
            "actions": [{"action": action, "at_printer": there} for action, there in offered.items()],
        }
