"""What may be sent to the printer, when, and how its effect shows in the status.

Pure rules on one `PrinterState`. Each function raises Refused, or returns the Command to send, or None when
the printer already is as wanted. The printer checks little of this itself.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from . import decode, errors
from .models import (
    EXTRUDER,
    LEFT,
    NOTHING,
    RIGHT,
    SIDES,
    Notice,
    PrinterState,
    Refused,
    Side,
    Slot,
    Tray,
)
from .plan import (
    FILE_MODELS,
    ams_block,
    fire_block,
    job_block,
    laser_block,
    moving_block,
    update_block,
)

LIMITS = {"nozzle": 350, "bed": 120, "chamber": 65}  # °C
CHAMBER_HEATS_FROM = 40
PARTS: dict[str, str] = {
    "left_nozzle": "left nozzle",
    "right_nozzle": "right nozzle",
    "bed": "bed",
    "chamber": "chamber",
}
NOZZLES: dict[str, Side] = {"left_nozzle": LEFT, "right_nozzle": RIGHT}

CALIBRATIONS = {
    "bed_leveling": 2,
    "vibration": 4,
    "motor_noise": 8,
    "nozzle_offset": 16,
    "high_temperature_bed": 32,
}

# What the card can offer. `calibrate_motor_noise` depends on the firmware.
SUPPORTS = (
    "start_print",
    "nozzle_temperature",
    "bed_temperature",
    "chamber_temperature",
    "select_nozzle",
    "load_filament",
    "unload_filament",
    "answer_error",
    *(f"calibrate_{name}" for name in CALIBRATIONS),
)

# The same texts as under "exceptions" in strings.json.
TEXTS = {
    "action_not_offered": "This error has no such answer. Look at the printer's screen.",
    "ams_drying": "{ams} is drying. Wait until it is done, or stop the drying.",
    "ams_too_warm": "The AMS is too warm for this filament. Let it cool down first.",
    "at_printer_needed": "Go to the printer and look at it first, then confirm that.",
    "chamber_filament": "The loaded filament does not allow a warm chamber. Unload it first.",
    "chamber_kept_cool": "This print keeps the chamber cool. Heat the chamber after the print.",
    "chamber_too_warm": "The chamber is too warm for this filament. Let it cool down first.",
    "command_running": "Another command is still running. Wait until it is done.",
    "continue_at_printer": "This job can only be continued at the printer.",
    "error_changed": "The printer no longer shows this error. Check what it shows now.",
    "error_returned": "The printer paused again. Solve the problem at the printer.",
    "interrupted": "The connection to the printer was interrupted before the print was sent. Start it again.",
    "no_nozzle": "The printer sees no hotend on the {side} side. Check it at the printer.",
    "not_confirmed": "The command was sent, but the printer did not confirm it. Check the printer before you try again.",
    "not_offered": "This printer cannot do that.",
    "not_paused": "The print is not paused. Check what the printer shows now.",
    "not_set_up": "Bambu Control is not loaded. Check it under Settings > Devices & services.",
    "nothing_chosen": "Choose at least one calibration.",
    "nothing_loaded": "There is no filament in the {side} nozzle.",
    "plate_not_confirmed": "Check that the build plate is empty, and confirm that.",
    "print_ended": "The print has ended. It did not go on.",
    "printer_used": "The printer has done something else in the meantime. Check the plate and start the print again.",
    "start_broken": "An unexpected error stopped the start. Nothing was sent. The log of Home Assistant says more.",
    "start_failed": "The printer did not start the print: {reason}",
    "start_over": "This start is already over.",
    "start_sent": "The printer already has this print. Stop the print instead.",
    "stopped_with_error": "The printer stopped with error {error}. Check what it shows.",
    "switch_failed": "The printer could not switch nozzles. Check its screen.",
    "temperature_range": "The {part} can be set to {range} °C.",
    "temperatures_failed": "Not set: {parts}. {reason}",
    "tray_changed": "The filament in a chosen tray has changed. Check the trays and start the print again.",
    "tray_empty": "This tray is empty. Put filament in first.",
    "tray_not_set": "The filament in this tray is not set. Set its type first.",
    "tray_nozzle_unknown": "The printer does not say which nozzle this tray feeds. Load it at the printer.",
    "trays_unknown": "The print has begun, but the printer does not say which trays it uses. Check the printer.",
    "unknown_printer": "Choose the printer itself, not an AMS or another device.",
    "unknown_source": "The printer does not say where this filament came from. Unload it at the printer.",
    "unknown_tray": "This is not a tray of this printer. Choose one of its AMS trays or external spools.",
    "unload_first": "This calibration needs empty nozzles. Unload the filament first.",
    "upload_failed": "The file could not be copied to the printer. Check its USB stick and its network connection.",
    "upload_too_slow": "Copying the file took more than {minutes} minutes. Check the printer's network connection.",
    "wrong_nozzle": "The printer is unloading the other nozzle. Check the printer.",
    "wrong_trays": "The printer uses other trays than you chose. Stop the print and check the trays.",
}

# `errno` in the printer's answer, where its own reason says little.
ERRNO = {
    ("set_ctt", -2): "chamber_filament",
    ("ams_change_filament", -2): "chamber_too_warm",
    ("ams_change_filament", -4): "ams_too_warm",
}


@dataclass(frozen=True, slots=True)
class Command:
    """One command, and how to see that it worked."""

    message: dict[str, Any]
    done: Callable[[PrinterState], bool]
    limit: float  # seconds until the effect must show
    failed: Callable[[PrinterState], Notice | None] = lambda _state: None
    hold: float = 0  # seconds for which the effect must last
    then: dict[str, Any] | None = None  # closes the printer's own window ("system" section)


def notice(code: str, **values: Any) -> Notice:
    """Return one of the texts above."""
    return Notice(code, TEXTS[code].format(**values), values)


def _refuse(code: str, **values: Any) -> Refused:
    return Refused(notice(code, **values))


def _pass(*blocks: Notice | None) -> None:
    for block in blocks:
        if block:
            raise Refused(block)


def _known_model(state: PrinterState) -> None:
    if state.model not in FILE_MODELS:
        raise _refuse("not_offered")


def supports(state: PrinterState | None) -> list[str]:
    """Return what can be offered for this printer."""
    if state is None or state.model not in FILE_MODELS:
        return []
    return [name for name in SUPPORTS if name != "calibrate_motor_noise" or name in state.features]


# Temperatures


def set_temperature(state: PrinterState, part: str, value: int) -> Command | None:
    """Set one target. Switching off is allowed in every state, heating also while printing."""
    _known_model(state)
    side = NOZZLES.get(part)
    limit = LIMITS["nozzle" if side else part]
    if not 0 <= value <= limit or (part == "chamber" and 0 < value < CHAMBER_HEATS_FROM):
        allowed = f"0 or {CHAMBER_HEATS_FROM} to {limit}" if part == "chamber" else f"0 to {limit}"
        raise _refuse("temperature_range", part=PARTS[part], range=allowed)
    if _target(state, part) == value:
        return None
    if value:
        _pass(fire_block(state), update_block(state))
    if side:
        nozzle = state.nozzles.get(side)
        if nozzle is None or not nozzle.installed:
            raise _refuse("no_nozzle", side=side)
        message = {"command": "set_nozzle_temp", "extruder_index": EXTRUDER[side], "target_temp": value}
    elif part == "bed":
        if "set_bed_temp" in state.features:
            message = {"command": "set_bed_temp", "temp": value}
        else:
            message = {"command": "gcode_line", "param": f"M140 S{value}\n"}
    else:
        if value and state.chamber_cooling and not state.idle:
            raise _refuse("chamber_kept_cool")
        message = {"command": "set_ctt", "ctt_val": value}
    return Command(message, done=lambda now: _target(now, part) == value, limit=10)


def _target(state: PrinterState, part: str) -> int | None:
    if part == "bed":
        return state.bed_target
    if part == "chamber":
        return state.chamber_target
    nozzle = state.nozzles.get(NOZZLES[part])
    return nozzle.target if nozzle else None


# Nozzle and filament


def select_nozzle(state: PrinterState, side: Side) -> Command | None:
    """Use the other nozzle. Also possible while a print is paused."""
    _known_model(state)
    paused_print = state.paused and not state.calibrating
    busy = (fire_block(state) or update_block(state)) if paused_print else job_block(state)
    _pass(laser_block(state), busy, moving_block(state))
    if state.active_nozzle == side:
        return None
    if not (nozzle := state.nozzles.get(side)) or not nozzle.installed:
        raise _refuse("no_nozzle", side=side)
    new_error = _new_error(state)
    failed_before = _switch_failed(state)

    def failed(now: PrinterState) -> Notice | None:
        if _switch_failed(now) and not failed_before:
            return notice("switch_failed")
        return new_error(now)

    message = {"command": "select_extruder", "extruder_index": EXTRUDER[side]}
    return Command(message, done=lambda now: now.active_nozzle == side, limit=60, failed=failed)


def _switch_failed(state: PrinterState) -> bool:
    return state.active_nozzle is None and not state.switching


def load_filament(state: PrinterState, entity_id: str) -> Command | None:
    """Load a tray or an external spool into the nozzle it feeds."""
    _known_model(state)
    _pass(job_block(state), laser_block(state), moving_block(state), ams_block(state))
    if (tray := state.tray_for(entity_id)) is None:
        raise _refuse("unknown_tray")
    if tray.filled is False:
        raise _refuse("tray_empty")
    if tray.type is None:
        raise _refuse("tray_not_set")
    if len(tray.nozzles) != 1:
        raise _refuse("tray_nozzle_unknown")
    (side,) = tray.nozzles
    nozzle = state.nozzles.get(side)
    if nozzle is None or not nozzle.installed:
        raise _refuse("no_nozzle", side=side)
    if nozzle.loaded == tray.slot:
        return None
    old = state.tray_at(nozzle.loaded) if nozzle.loaded else None
    if nozzle.has_filament and old is None:
        raise _refuse("unknown_source")
    for unit in (tray, old):  # the old filament goes back into its AMS
        if unit and unit.drying:
            raise _refuse("ams_drying", ams=_ams(unit))
    message = {
        "command": "ams_change_filament",
        "ams_id": tray.slot.unit,
        "slot_id": tray.slot.slot,
        "target": tray.slot.flat,
        "curr_temp": _middle(old),
        "tar_temp": _middle(tray),
    }
    return _change(state, message, done=lambda now: _loaded(now, side) == tray.slot)


def unload_filament(state: PrinterState, side: Side) -> Command | None:
    """Pull the filament out of one nozzle. The command names the AMS it came from, not the nozzle."""
    _known_model(state)
    _pass(job_block(state), laser_block(state), moving_block(state), ams_block(state))
    nozzle = state.nozzles.get(side)
    if nozzle is None or not nozzle.has_filament:
        raise _refuse("nothing_loaded", side=side)
    if nozzle.loaded is None or (tray := state.tray_at(nozzle.loaded)) is None:
        raise _refuse("unknown_source")
    if tray.drying:
        raise _refuse("ams_drying", ams=_ams(tray))
    message = {
        "command": "ams_change_filament",
        "ams_id": nozzle.loaded.unit,
        "slot_id": NOTHING,
        "target": NOTHING,
        "curr_temp": 210,
        "tar_temp": 210,
    }

    both = all(other.has_filament for other in state.nozzles.values())

    def wrong(now: PrinterState) -> Notice | None:
        # Some printers take this command as "unload whatever is loaded".
        return notice("wrong_nozzle") if both and now.moving_nozzle not in (None, side) else None

    def empty(now: PrinterState) -> bool:
        return side in now.nozzles and now.nozzles[side].has_filament is False

    return _change(state, message, done=empty, wrong=wrong)


def _change(
    before: PrinterState,
    message: dict[str, Any],
    *,
    done: Callable[[PrinterState], bool],
    wrong: Callable[[PrinterState], Notice | None] = lambda _state: None,
) -> Command:
    """A filament change takes minutes, so it counts as done as soon as the printer is at work on it."""
    new_error = _new_error(before)

    def begun(now: PrinterState) -> bool:
        return not wrong(now) and (done(now) or now.filament_moving or now.switching)

    return Command(message, done=begun, limit=30, failed=lambda now: wrong(now) or new_error(now))


def _loaded(state: PrinterState, side: Side) -> Slot | None:
    return state.nozzles[side].loaded if side in state.nozzles else None


def _middle(tray: Tray | None) -> int:
    """Return the nozzle temperature for a filament; -1 leaves it to the printer."""
    if tray is None or not tray.temp_min or not tray.temp_max:
        return -1
    return (tray.temp_min + tray.temp_max) // 2


def _ams(tray: Tray) -> str:
    return f"AMS{' HT' if tray.slot.unit >= 128 else ''} {tray.ams_number}"


def _new_error(before: PrinterState) -> Callable[[PrinterState], Notice | None]:
    def failed(now: PrinterState) -> Notice | None:
        if now.print_error in (0, before.print_error):
            return None
        return notice("stopped_with_error", error=decode.error_code(now.print_error))

    return failed


# Calibration


def confirm_empty_plate(confirmed: bool) -> None:
    """The printer does not look whether something is on the plate."""
    if not confirmed:
        raise _refuse("plate_not_confirmed")


def calibrate(state: PrinterState, chosen: Collection[str], *, plate_is_empty: bool) -> Command:
    """Run the printer's own calibration. Never while any job exists."""
    _known_model(state)
    if not chosen:
        raise _refuse("nothing_chosen")
    confirm_empty_plate(plate_is_empty)
    _pass(job_block(state), laser_block(state), moving_block(state))
    if "motor_noise" in chosen and "calibrate_motor_noise" not in state.features:
        raise _refuse("not_offered")
    if "high_temperature_bed" in chosen and any(
        side not in state.nozzles or state.nozzles[side].has_filament is not False for side in SIDES
    ):
        raise _refuse("unload_first")
    message = {"command": "calibration", "option": sum(CALIBRATIONS[name] for name in chosen)}
    return Command(message, done=lambda now: now.calibrating, limit=60, failed=_new_error(state))


# Errors


def answer_error(state: PrinterState, code: str, action: str, *, at_printer: bool) -> Command:
    """Answer the error that the printer shows, the way its own screen would."""
    shown = state.print_error
    if not shown or code.strip().upper() != decode.error_code(shown):
        raise _refuse("error_changed")
    offered = errors.actions(state.model, shown)
    if action not in offered:
        raise _refuse("action_not_offered")
    if offered[action] and not at_printer:
        raise _refuse("at_printer_needed")
    goes_on = action in (errors.IGNORE, errors.RESUME)
    if goes_on and not state.paused:
        raise _refuse("not_paused")
    if (goes_on or action == errors.RETRY) and state.job_blocks_resume:
        raise _refuse("continue_at_printer")
    if action != errors.DISMISS:  # the others move something
        _pass(update_block(state))

    if not goes_on:
        then = None
        if action == errors.DISMISS:
            message = {
                "command": "clean_print_error",
                "subtask_id": state.subtask_id,
                "print_error": shown,
            }
            then = {
                "command": "uiop",
                "name": "print_error",
                "action": "close",
                "source": 1,
                "type": "dialog",
                "err": f"{shown:08X}",
            }
        else:
            message = {"command": "ams_control", "param": "done" if action == errors.DONE else "resume"}
        return Command(message, done=lambda now: now.print_error != shown, limit=20, then=then)

    if action == errors.IGNORE:
        # Decimal: the printer silently drops this command with a code in hexadecimal.
        message = {"command": "ignore", "err": str(shown), "param": "reserve", "job_id": state.job_id}
    else:
        message = {"command": "resume", "param": ""}
    return Command(
        message,
        done=lambda now: now.print_error != shown and not now.paused and now.gcode_state != "FAILED",
        limit=20,
        failed=lambda now: notice("print_ended") if now.gcode_state == "FAILED" else None,
        hold=5,  # a problem that is still there pauses the print again a second or two later
    )
