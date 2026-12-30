"""The actions. Refused = nothing was sent = ServiceValidationError; Rejected = sent = HomeAssistantError."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

import probatio

from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from . import commands
from .const import DOMAIN
from .models import SIDES, Notice, Refused, Rejected
from .permissions import async_require_control
from .printer import Printer, find_printer
from .start import StartRequest

type Action = Callable[[Printer, dict[str, Any]], Awaitable[dict[str, Any]]]


def whole_number(value: Any) -> int:
    """Accept 60 and 60.0, but do not round 60.5."""
    number = probatio.Coerce(float)(value)
    if isinstance(value, bool) or not number.is_integer():
        raise probatio.Invalid("expected a whole number")
    return int(number)


SWITCH = probatio.In(["auto", "on", "off"])
SIDE = probatio.In(list(SIDES))


async def _start_print(printer: Printer, data: dict[str, Any]) -> dict[str, Any]:
    commands.confirm_empty_plate(data["plate_is_empty"])
    request = StartRequest(
        path=data["path"],
        plate=data["plate"],
        trays=data["trays"],
        bed_leveling=data["bed_leveling"],
        flow_calibration=data["flow_calibration"],
        timelapse=data["timelapse"],
    )
    return {"start_id": await printer.start.async_start(request)}


async def _cancel_start(printer: Printer, data: dict[str, Any]) -> dict[str, Any]:
    await printer.start.async_cancel(data["start_id"])
    return {}


async def _set_temperatures(printer: Printer, data: dict[str, Any]) -> dict[str, Any]:
    return {"sent": await printer.set_temperatures({part: data[part] for part in commands.PARTS if part in data})}


async def _select_nozzle(printer: Printer, data: dict[str, Any]) -> dict[str, Any]:
    return {"sent": await printer.run(partial(commands.select_nozzle, side=data["nozzle"]))}


async def _load_filament(printer: Printer, data: dict[str, Any]) -> dict[str, Any]:
    return {"sent": await printer.run(partial(commands.load_filament, entity_id=data["tray"]))}


async def _unload_filament(printer: Printer, data: dict[str, Any]) -> dict[str, Any]:
    return {"sent": await printer.run(partial(commands.unload_filament, side=data["nozzle"]))}


async def _calibrate(printer: Printer, data: dict[str, Any]) -> dict[str, Any]:
    chosen = [name for name in commands.CALIBRATIONS if data[name]]
    build = partial(commands.calibrate, chosen=chosen, plate_is_empty=data["plate_is_empty"])
    return {"sent": await printer.run(build)}


async def _answer_error(printer: Printer, data: dict[str, Any]) -> dict[str, Any]:
    build = partial(
        commands.answer_error, code=data["code"], action=data["action"], at_printer=data["at_printer"]
    )
    return {"sent": await printer.run(build, during_start=True)}


ACTIONS: dict[str, tuple[Action, dict[Any, Any]]] = {
    "start_print": (
        _start_print,
        {
            probatio.Required("path"): cv.string,
            probatio.Required("plate"): probatio.All(whole_number, probatio.Range(min=1)),
            probatio.Required("trays"): {probatio.Coerce(int): cv.entity_id},
            probatio.Optional("bed_leveling", default="auto"): SWITCH,
            probatio.Optional("flow_calibration", default="auto"): SWITCH,
            probatio.Optional("timelapse", default=False): cv.boolean,
            probatio.Optional("plate_is_empty", default=False): cv.boolean,
        },
    ),
    "cancel_start": (_cancel_start, {probatio.Required("start_id"): cv.string}),
    "set_temperatures": (
        _set_temperatures,
        {probatio.Optional(part): whole_number for part in commands.PARTS},
    ),
    "select_nozzle": (_select_nozzle, {probatio.Required("nozzle"): SIDE}),
    "load_filament": (_load_filament, {probatio.Required("tray"): cv.entity_id}),
    "unload_filament": (_unload_filament, {probatio.Required("nozzle"): SIDE}),
    "calibrate": (
        _calibrate,
        {
            **{probatio.Optional(name, default=False): cv.boolean for name in commands.CALIBRATIONS},
            probatio.Optional("plate_is_empty", default=False): cv.boolean,
        },
    ),
    "answer_error": (
        _answer_error,
        {
            probatio.Required("code"): cv.string,
            probatio.Required("action"): probatio.In(["ignore", "retry", "done", "dismiss", "resume"]),
            probatio.Optional("at_printer", default=False): cv.boolean,
        },
    ),
}


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions."""
    for name, (action, fields) in ACTIONS.items():
        schema = probatio.Schema({probatio.Required(ATTR_DEVICE_ID): cv.string, **fields})
        if name == "set_temperatures":
            schema = probatio.All(schema, cv.has_at_least_one_key(*commands.PARTS))
        hass.services.async_register(
            DOMAIN,
            name,
            partial(_async_handle, hass, action),
            schema=schema,
            supports_response=SupportsResponse.OPTIONAL,
        )


async def _async_handle(hass: HomeAssistant, action: Action, call: ServiceCall) -> ServiceResponse:
    try:
        printer = find_printer(hass, call.data[ATTR_DEVICE_ID])
        await async_require_control(hass, call.context, printer.control_entity_id)
        response = await action(printer, call.data)
    except Refused as refused:
        raise ServiceValidationError(**_translated(refused.notice)) from refused
    except Rejected as rejected:
        raise HomeAssistantError(**_translated(rejected.notice)) from rejected
    return response if call.return_response else None


def _translated(notice: Notice) -> dict[str, Any]:
    """Name the text of a notice. Where one code has many texts, the translation is just "{message}"."""
    values = {name: str(value) for name, value in notice.values.items() if value is not None}
    return {
        "translation_domain": DOMAIN,
        "translation_key": notice.code,
        "translation_placeholders": {**values, "message": notice.message},
    }
