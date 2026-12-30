"""The two reads of the card: the saved prints, and everything about starting one of them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from datetime import datetime
from typing import Any

import probatio

from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import Unauthorized
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .models import FilamentUse, Notice, PrinterState, PrintFile, Refused
from .permissions import allowed
from .plan import FilamentPlan, Option, Plan, make_plan, problem
from .printer import Printer, find_printer
from .prints import PLATE_TYPES, Timelapse, picture_path
from .services import translated

type Read = Callable[[Printer, dict[str, Any]], Awaitable[dict[str, Any]]]


@callback
def async_setup_websocket(hass: HomeAssistant) -> None:
    """Register the reads."""
    websocket_api.async_register_command(hass, _prints)
    websocket_api.async_register_command(hass, _plan)


@websocket_api.websocket_command(
    {probatio.Required("type"): f"{DOMAIN}/prints", probatio.Required(ATTR_DEVICE_ID): str}
)
@websocket_api.async_response
async def _prints(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    await _answer(hass, connection, msg, _read_prints)


@websocket_api.websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/plan",
        probatio.Required(ATTR_DEVICE_ID): str,
        probatio.Required("path"): str,
        probatio.Required("plate"): int,
    }
)
@websocket_api.async_response
async def _plan(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    await _answer(hass, connection, msg, _read_plan)


async def _answer(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any], read: Read
) -> None:
    try:
        printer = find_printer(hass, msg[ATTR_DEVICE_ID])
        entity_id = printer.control_entity_id
        if not allowed(connection.user, entity_id, POLICY_READ):
            raise Unauthorized(entity_id=entity_id, permission=POLICY_READ)
        result = await read(printer, msg)
    except Refused as refused:
        why = refused.notice
        connection.send_error(msg["id"], why.code, why.message, **translated(why))
    else:
        connection.send_result(msg["id"], result)


async def _read_prints(printer: Printer, _msg: dict[str, Any]) -> dict[str, Any]:
    run = printer.hass.async_add_executor_job
    listing = await run(printer.library.prints, await printer.link.async_prints_root())
    timelapses = await run(printer.library.timelapses, await printer.link.async_timelapse_root())
    state, silent = _look(printer)
    return {
        "prints": [_print(printer, file, state, silent) for file in listing.prints],
        "timelapses": [_timelapse(printer, video) for video in timelapses],
        "skipped": listing.skipped,
    }


async def _read_plan(printer: Printer, msg: dict[str, Any]) -> dict[str, Any]:
    root = await printer.link.async_prints_root()
    file = await printer.hass.async_add_executor_job(printer.library.find, root, msg["path"], msg["plate"])
    state, silent = _look(printer)
    if state:
        plan = make_plan(file, state, starting=printer.start.active)
    else:
        plan = Plan(file, tuple(FilamentPlan(use, None, ()) for use in file.filaments), (), ())
    if silent:  # what the printer was busy with is long over
        never = problem(file, state) if state else None
        plan = replace(plan, blocked=(silent, never) if never else (silent,))
    return {
        "print": _print(printer, file, state, silent),
        "filaments": [
            {
                **_filament(item.use),
                "suggested": item.suggested.entity_id if item.suggested else None,
                "trays": [_tray(option) for option in item.options],
            }
            for item in plan.filaments
        ],
        "blocked": _notices(plan.blocked),
        "warnings": _notices(plan.warnings),
    }


def _look(printer: Printer) -> tuple[PrinterState | None, Notice | None]:
    """Return the printer's state now; or the last known one, and why it cannot be asked."""
    try:
        return printer.link.snapshot(), None
    except Refused as refused:
        return printer.state, refused.notice


def _print(
    printer: Printer, file: PrintFile, state: PrinterState | None, silent: Notice | None
) -> dict[str, Any]:
    why = (problem(file, state) if state else None) or silent
    return {
        "path": file.path,
        "title": file.title,
        "plate_name": file.plate_name,
        "plate": file.plate,
        "saved_at": _time(file.saved_at),
        "size": file.size,
        "seconds": file.seconds,
        "grams": file.grams,
        "filaments": [_filament(use) for use in file.filaments],
        "plate_type": file.bed_type,
        "plate_type_name": PLATE_TYPES.get(file.bed_type),
        "objects": file.objects,
        "picture": _address(printer, "prints", picture_path(file)),
        "problem": _notices((why,))[0] if why else None,
    }


def _timelapse(printer: Printer, video: Timelapse) -> dict[str, Any]:
    return {
        "id": video.id,
        "title": video.title,
        "saved_at": _time(video.saved_at),
        "size": video.size,
        "picture": _address(printer, "timelapse", video.picture_path),
        "url": _address(printer, "timelapse", video.path),
    }


def _filament(use: FilamentUse) -> dict[str, Any]:
    return {
        "filament": use.id,
        "type": use.type,
        "color": use.color,
        "grams": use.grams,
        "nozzle": use.side,
    }


def _tray(option: Option) -> dict[str, Any]:
    tray = option.tray
    return {
        "entity_id": tray.entity_id,
        "ams": tray.ams_number,
        "tray": tray.tray_number,
        "external": tray.slot.external,
        "type": tray.type,
        "name": tray.name,
        "color": tray.color,
        "remain": tray.remain,
        "fits": option.fits,
        "reason": option.reason,
        "warnings": _notices(option.warnings),
    }


def _notices(notices: Iterable[Notice]) -> list[dict[str, str]]:
    return [{"code": item.code, "message": item.message} for item in notices]


def _address(printer: Printer, folder: str, path: str | None) -> str | None:
    return printer.media.sign(printer.link.media_path(folder, path)) if path else None


def _time(value: datetime) -> str:
    return dt_util.as_local(value).isoformat(timespec="seconds")
