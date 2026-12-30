"""Decide whether a saved print can start, from which trays, and what to tell the printer.

Pure rules on one `PrinterState`. The printer itself checks neither the nozzle nor the side a tray
feeds: a wrong choice would only show at the first tool change. So everything is checked here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import sqrt
from pathlib import PurePosixPath
from typing import Any, Literal

from . import errors
from .models import (
    NOTHING,
    SIDES,
    FilamentUse,
    Flow,
    Notice,
    PrinterState,
    PrintFile,
    Refused,
    Side,
    Slot,
    Tray,
)
from .prints import PLATE_TYPES, base_name

Reason = Literal["material", "empty", "unknown_material", "drying"]
Switch = Literal["auto", "on", "off"]

# How the printer names a file on its USB stick. The only place that knows this form.
STORAGE_URL = "file:///media/usb0/"

# The slicer's printer ids that Bambu Studio accepts per printer model. O1E is the H2D Pro.
FILE_MODELS: dict[str, frozenset[str]] = {"H2D": frozenset({"O1D", "O1E"})}

FLOW_NAMES: dict[Flow, str] = {
    "standard": "standard",
    "high_flow": "high-flow",
    "tpu_high_flow": "TPU high-flow",
}

SPOOL_GRAMS = 1000  # the printer reports percent only; most spools hold 1 kg
LOW_PERCENT = 5
OTHER_COLOR = 100  # black to white is 765; the blacks and whites of two brands stay below 80

# "Fire detected", "a minor fire, extinguishing was aborted" and "extinguishing a fire" in Bambu Lab's list.
FIRE = frozenset({0x03008044, 0x0300C056, 0x0500C059})
# "The print was cancelled". The first one goes away by itself after some seconds; whether the second does is not known.
CANCELLED = frozenset({0x0300400C, 0x0500400E})

START_IN_PROGRESS = Notice(
    "start_in_progress", "Another print is being started. Wait until that is done."
)


@dataclass(frozen=True, slots=True)
class Option:
    """A tray that can reach the filament's nozzle, and why it cannot be used."""

    tray: Tray
    reason: Reason | None
    warnings: tuple[Notice, ...] = ()  # what to know when this tray is chosen

    @property
    def fits(self) -> bool:
        """Return True when the filament can be printed from this tray now."""
        return self.reason is None


@dataclass(frozen=True, slots=True)
class FilamentPlan:
    """One filament of the print with the trays offered for it."""

    use: FilamentUse
    suggested: Tray | None
    options: tuple[Option, ...]


@dataclass(frozen=True, slots=True)
class Plan:
    """Everything the Start page shows."""

    file: PrintFile
    filaments: tuple[FilamentPlan, ...]
    blocked: tuple[Notice, ...]
    warnings: tuple[Notice, ...]  # for the suggested trays


def problem(file: PrintFile, state: PrinterState) -> Notice | None:
    """Return why this file can never start on this printer as it is, whatever the trays hold."""
    return next(iter(_file_problems(file, state)), None)


def make_plan(file: PrintFile, state: PrinterState, *, starting: bool = False) -> Plan:
    """Work out trays, blocks and warnings. `starting`: another start is in progress."""
    options = {use.id: _options(use, file, state) for use in file.filaments}
    suggested = _suggest(file.filaments, options)
    without = [use for use in file.filaments if not any(item.fits for item in options[use.id])]
    blocked = [
        *printer_blocks(state, starting=starting),
        *_file_problems(file, state),
        *(_no_tray(use, options[use.id], state) for use in without if use.side),
    ]
    waiting = {
        item.tray.slot.unit
        for use in without
        for item in options[use.id]
        if item.reason == "drying"
    }
    warnings = [
        *_printer_warnings(state, waiting),
        *_plate_warning(file),
        *tray_warnings(file, suggested),
    ]
    return Plan(
        file,
        tuple(FilamentPlan(use, suggested.get(use.id), options[use.id]) for use in file.filaments),
        _once(blocked),
        _once(warnings),
    )


def choose(plan: Plan, trays: Mapping[int, str]) -> dict[int, Tray]:
    """Turn chosen entities into trays. Refused when the plan is blocked or a choice is wrong."""
    if plan.blocked:
        raise Refused(plan.blocked[0])
    if unknown := set(trays) - {item.use.id for item in plan.filaments}:
        raise Refused(Notice("no_tray", f"This print does not use filament {min(unknown)}."))
    chosen: dict[int, Tray] = {}
    for item in plan.filaments:
        use = item.use
        if (entity_id := trays.get(use.id)) is None:
            raise Refused(Notice("no_tray", f"Choose a tray for filament {use.id} ({use.type})."))
        option = next((o for o in item.options if o.tray.entity_id == entity_id), None)
        if option is None:
            message = f"The tray chosen for filament {use.id} does not feed the {use.side} nozzle."
            raise Refused(Notice("no_tray", message))
        if option.reason:
            raise Refused(Notice("no_tray", _why_not(use, option)))
        chosen[use.id] = option.tray
    return chosen


def tray_warnings(file: PrintFile, chosen: Mapping[int, Tray]) -> tuple[Notice, ...]:
    """Return what to know about these trays: another colour, too little or an unknown amount."""
    users: dict[Slot, list[FilamentUse]] = {}
    for use in file.filaments:
        if use.id in chosen:
            users.setdefault(chosen[use.id].slot, []).append(use)
    notices: list[Notice] = []
    for slot, uses in users.items():
        tray = next(tray for tray in chosen.values() if tray.slot == slot)
        values = {"entity_id": tray.entity_id, "filaments": [use.id for use in uses]}
        if any(_distance(use.color, tray.color) > OTHER_COLOR for use in uses):
            message = f"{_sentence(_place(tray))} has another colour than the print."
            notices.append(Notice("color_differs", message, values))
        if amount := _amount_warning(tray, uses):
            notices.append(Notice(*amount, values))
    return tuple(notices)


def remote_paths(file: PrintFile) -> tuple[str, str]:
    """Return where the file belongs on the printer, and where the slicer may have put it.

    The slicer's name has no size in front. Both are the same when there is no size to drop.
    """
    path = PurePosixPath("/", file.path)
    return str(path), str(path.with_name(path.name.removeprefix(f"{file.size}-")))


def start_message(
    file: PrintFile,
    chosen: Mapping[int, Tray],
    remote: str,
    *,
    bed_leveling: Switch,
    flow_calibration: Switch,
    timelapse: bool,
) -> dict[str, Any]:
    """Build `print.project_file` for the file at `remote`. The link adds the sequence_id.

    The printer needs real booleans: one took a 1 in `use_ams` for a nozzle and overloaded a motor.
    """
    slots = _slots(file, chosen)
    # Automatic flow calibration cannot handle soft and foaming filament.
    if flow_calibration == "auto" and any(
        word in _material(use.type) for use in file.filaments for word in ("tpu", "aero")
    ):
        flow_calibration = "off"
    both_nozzles = {use.side for use in file.filaments} >= set(SIDES)
    return {
        "command": "project_file",
        "param": f"Metadata/plate_{file.plate}.gcode",
        "url": STORAGE_URL + remote.lstrip("/"),
        "file": PurePosixPath(remote).name,
        "subtask_name": base_name(remote),
        "md5": "from_sd_card",
        "project_id": "0",
        "profile_id": "0",
        "task_id": "0",
        "subtask_id": "0",
        "bed_type": file.bed_type or "auto",
        "timelapse": bool(timelapse),
        "bed_leveling": bed_leveling == "on",
        "auto_bed_leveling": _switch(bed_leveling),
        "flow_cali": flow_calibration == "on",
        "extrude_cali_flag": _switch(flow_calibration),
        "extrude_cali_manual_mode": 0,
        "nozzle_offset_cali": 2 if both_nozzles else 0,
        "vibration_cali": False,
        "layer_inspect": True,
        "use_ams": any(not tray.slot.external for tray in chosen.values()),
        "ams_mapping": [-1 if slot is None or slot.external else slot.flat for slot in slots],
        "ams_mapping2": [
            {"ams_id": slot.unit, "slot_id": slot.slot}
            if slot
            else {"ams_id": NOTHING, "slot_id": NOTHING}
            for slot in slots
        ],
        "cfg": "0",
    }


def expected_mapping(file: PrintFile, chosen: Mapping[int, Tray]) -> tuple[int, ...]:
    """Return what `print.mapping` must show once the printer has the job; 65535 = not used."""
    return tuple(
        slot.unit * 256 + slot.slot if slot else NOTHING * 256 + NOTHING
        for slot in _slots(file, chosen)
    )


def _slots(file: PrintFile, chosen: Mapping[int, Tray]) -> list[Slot | None]:
    """Return one position per filament of the whole project: the printer needs the full length."""
    if set(chosen) != {use.id for use in file.filaments}:
        raise ValueError("every used filament needs exactly one tray")
    return [
        chosen[number].slot if number in chosen else None
        for number in range(1, file.filament_count + 1)
    ]


def _switch(value: Switch) -> int:
    return {"off": 0, "on": 1, "auto": 2}[value]


# What blocks a start.


def fire_block(state: PrinterState) -> Notice | None:
    """Return a notice while the printer reports a fire. Only switching heat off is allowed then."""
    if state.print_error not in FIRE:
        return None
    return Notice("printer_error", "The printer reports a fire. Go to the printer and look at it.")


def update_block(state: PrinterState) -> Notice | None:
    """Return a notice while the printer updates itself."""
    if not state.updating:
        return None
    return Notice("printer_busy", "The printer is installing an update. Wait until it is done.")


def job_block(state: PrinterState) -> Notice | None:
    """Return a fire, an update, or which job is in the way. A paused one and a calibration are jobs too."""
    if block := fire_block(state) or update_block(state):
        return block
    if state.paused:
        return Notice("printer_busy", "A paused print is waiting. Resume or stop it first.")
    if state.calibrating:
        return Notice("printer_busy", "The printer is calibrating. Wait until it is done.")
    if state.gcode_state in ("RUNNING", "PREPARE", "SLICING"):
        return Notice("printer_busy", "The printer is printing. Wait until it is done.")
    if not state.idle:
        return Notice("not_ready", "The printer is not ready yet. Wait a moment.")
    return None


def laser_block(state: PrinterState) -> Notice | None:
    """Return a notice while the printer is not a 3D printer."""
    if state.fdm is not False:
        return None
    message = "The laser or cutting module is in use. Switch the printer back to 3D printing."
    return Notice("not_ready", message)


def moving_block(state: PrinterState) -> Notice | None:
    """Return what the tool head is busy with."""
    if state.filament_moving:
        message = "Filament is being loaded or unloaded. Wait until it is done."
        return Notice("filament_moving", message)
    if state.switching:
        message = "The printer is switching nozzles. Wait until it is done."
        return Notice("filament_moving", message)
    return None


def ams_block(state: PrinterState) -> Notice | None:
    """Return a notice while no AMS can be used."""
    if not state.ams_setting_up:
        return None
    return Notice("filament_moving", "The AMS is being set up. Wait until it is done.")


def printer_blocks(state: PrinterState, *, starting: bool = False) -> list[Notice]:
    """Return what keeps the printer from starting any print. `starting`: another start is in progress."""
    before = [START_IN_PROGRESS] if starting else []
    if job := job_block(state):
        return [*before, job]
    # Ignoring and resuming are for a paused print; they cannot clear what is left over from an old one.
    clears = errors.actions(state.model, state.print_error).keys() - {errors.IGNORE, errors.RESUME}
    how = "Solve and clear it first." if clears else "Clear it on the printer's screen."
    error = f"The printer still shows an error. {how}"
    if state.print_error in CANCELLED:
        error = (
            "The printer still shows that the last print was cancelled. Wait a moment. "
            "If it stays, clear it on the printer's screen."
        )
    storage = "The printer's USB stick is missing or cannot be used. Check the stick."
    notices = (
        laser_block(state),
        Notice("printer_error", error) if state.print_error else None,
        moving_block(state),
        ams_block(state),
        Notice("no_storage", storage) if state.storage_ok is False else None,
    )
    return before + [notice for notice in notices if notice]


def _file_problems(file: PrintFile, state: PrinterState) -> list[Notice]:
    notices = []
    if file.printer_model not in FILE_MODELS.get(state.model, ()):
        message = "Sliced for another printer model. Slice it again for this printer."
        notices.append(Notice("other_printer_model", message))
    if any(use.side is None or use.diameter is None or use.flow is None for use in file.filaments):
        message = "The file does not say which nozzle it needs. Slice it again in Bambu Studio."
        notices.append(Notice("nozzle_unknown", message))

    wrong: dict[tuple[str, Any, Any], list[Side]] = {}
    for side in SIDES:
        nozzle = state.nozzles.get(side)
        for use in file.filaments:
            if use.side != side or use.diameter is None or use.flow is None:
                continue
            if nozzle is None or nozzle.diameter is None or nozzle.flow is None:
                found = ("nozzle_unknown", None, None)
            elif abs(use.diameter - nozzle.diameter) > 0.01:
                found = ("nozzle_size", use.diameter, nozzle.diameter)
            elif use.flow != nozzle.flow:
                found = ("nozzle_flow", use.flow, nozzle.flow)
            else:
                continue
            if side not in wrong.setdefault(found, []):
                wrong[found].append(side)
    return notices + [_nozzle_notice(*found, sides) for found, sides in wrong.items()]


def _nozzle_notice(code: str, needed: Any, fitted: Any, sides: list[Side]) -> Notice:
    both = len(sides) == 2
    if code == "nozzle_unknown":
        which = "both nozzles" if both else f"the {sides[0]} nozzle"
        message = f"The printer does not report the size or type of {which}. Set it at the printer."
        return Notice(code, message, {"sides": sides})
    which = "Both nozzles are" if both else f"The {sides[0]} nozzle is"
    if code == "nozzle_size":
        what, has = f"{needed:g} mm", f"{fitted:g} mm"
    else:
        what = FLOW_NAMES[needed]
        has = f"{FLOW_NAMES[fitted]} ones" if both else f"a {FLOW_NAMES[fitted]} one"
    message = f"Sliced for {what} nozzles. {which} {has}. Slice it again for this printer."
    return Notice(code, message, {"sides": sides})


def _no_tray(use: FilamentUse, options: tuple[Option, ...], state: PrinterState) -> Notice:
    """Say what is missing, and where the material is if only the wrong nozzle can get it."""
    values = {"filament": use.id}
    for option in options:
        if option.reason == "drying":
            return Notice("no_tray", _why_not(use, option), values)
    if _only_external(use.type):
        message = f"{use.type} cannot go through an AMS. Put it on the {use.side} external spool."
        return Notice("no_tray", message, values)
    message = f"No tray for the {use.side} nozzle holds {use.type}."
    elsewhere = next(
        (
            tray
            for tray in state.trays
            if tray.nozzles and use.side not in tray.nozzles and _reason(use, tray) is None
        ),
        None,
    )
    if elsewhere:
        side = next(iter(elsewhere.nozzles))
        message += f" {_sentence(_place(elsewhere))} does, but feeds the {side} nozzle."
        message += " Move the spool or slice the print again."
    else:
        message += " Load it, or slice the print again with another material."
    return Notice("no_tray", message, values)


def _why_not(use: FilamentUse, option: Option) -> str:
    place = _sentence(_place(option.tray))
    if option.reason == "drying":
        unit = _sentence(_unit(option.tray))
        return f"{unit} is drying, and this print needs its {use.type}. Wait or stop the drying."
    if option.reason == "empty":
        return f"{place} is empty. Load {use.type} or choose another tray."
    if option.reason == "unknown_material":
        return f"The material on {_place(option.tray)} is not set. Set it at the printer."
    if _only_external(use.type):
        return f"{use.type} cannot go through an AMS. Put it on the {use.side} external spool."
    return f"{place} holds {option.tray.type}, but this print needs {use.type}."


# Which tray for which filament.


def _options(use: FilamentUse, file: PrintFile, state: PrinterState) -> tuple[Option, ...]:
    trays = sorted(
        (tray for tray in state.trays if tray.entity_id and use.side in tray.nozzles),
        key=lambda tray: (tray.slot.external is not None, tray.slot.unit, tray.slot.slot),
    )
    return tuple(_option(use, tray, file) for tray in trays)


def _option(use: FilamentUse, tray: Tray, file: PrintFile) -> Option:
    if reason := _reason(use, tray):
        return Option(tray, reason)
    return Option(tray, None, tray_warnings(file, {use.id: tray}))


def _reason(use: FilamentUse, tray: Tray) -> Reason | None:
    if tray.filled is False:
        return "empty"
    if not _material(tray.type):
        return "unknown_material"
    if _material(tray.type) != _material(use.type):
        return "material"
    if _only_external(use.type) and not tray.slot.external:
        return "material"
    return "drying" if tray.drying else None


def _suggest(
    uses: Iterable[FilamentUse], options: Mapping[int, tuple[Option, ...]]
) -> dict[int, Tray]:
    """Give out the best pairs first: no filament takes the tray that another one matches better."""
    pairs = sorted(
        ((use, option.tray) for use in uses for option in options[use.id] if option.fits),
        key=lambda pair: (
            _distance(pair[0].color, pair[1].color),
            _shortage(pair[1], pair[0].grams),
            pair[1].slot.external is not None,
        ),
    )
    given: dict[int, tuple[FilamentUse, Tray]] = {}
    for use, tray in pairs:
        if use.id not in given and all(_together(use, tray, *other) for other in given.values()):
            given[use.id] = (use, tray)
    return {number: tray for number, (_, tray) in given.items()}


def _together(use: FilamentUse, tray: Tray, other: FilamentUse, taken: Tray) -> bool:
    """Return False for two colours from one tray, or an AMS and a loose spool on one nozzle."""
    if tray.slot == taken.slot:
        return _distance(use.color, other.color) <= OTHER_COLOR
    return use.side != other.side or bool(tray.slot.external) == bool(taken.slot.external)


def _distance(one: str | None, other: str | None) -> float:
    """Return how different two colours look, 0 to 765. Unknown ones rank behind similar ones."""
    if one is None or other is None:
        return OTHER_COLOR
    (r1, g1, b1), (r2, g2, b2) = (bytes.fromhex(color[1:7]) for color in (one, other))
    red = (r1 + r2) / 2
    return sqrt(
        (2 + red / 256) * (r1 - r2) ** 2
        + 4 * (g1 - g2) ** 2
        + (2 + (255 - red) / 256) * (b1 - b2) ** 2
    )


def _material(name: str | None) -> str:
    return "".join((name or "").split()).casefold()


def _only_external(kind: str) -> bool:
    """Return True for plain TPU: too soft for an AMS. "TPU-AMS" is made for it."""
    return _material(kind) == "tpu"


# What to know before a start.


def _printer_warnings(state: PrinterState, waiting: set[int]) -> list[Notice]:
    """`waiting`: units whose drying already blocks this print."""
    notices = []
    if state.door_open:
        notices.append(Notice("door_open", "The printer's door is open. Close it first."))
    units = {tray.slot.unit: tray for tray in state.trays if tray.drying}
    for unit, tray in sorted(units.items()):
        if unit not in waiting:
            message = f"{_unit(tray)} is drying. Its filament cannot be used until that is done."
            notices.append(Notice("drying_other", message))
    return notices


def _plate_warning(file: PrintFile) -> list[Notice]:
    """The printer comes with the textured plate; for another one a reminder is needed."""
    if file.bed_type == "textured_plate":
        return []
    if file.bed_type is None:
        message = "The file does not say which plate it needs. Check the plate on the bed."
    else:
        name = PLATE_TYPES[file.bed_type]
        message = f"Sliced for the {name[0].lower()}{name[1:]}. Check that it is on the bed."
    return [Notice("bed_type", message)]


def _shortage(tray: Tray, grams: float | None) -> int:
    """Return 0 for enough, 1 for unknown, 2 for too little. An estimate, see SPOOL_GRAMS."""
    if tray.remain is None:
        return 1
    left = tray.remain * SPOOL_GRAMS / 100
    return 2 if tray.remain <= LOW_PERCENT or (grams or 0) > left else 0


def _amount_warning(tray: Tray, uses: list[FilamentUse]) -> tuple[str, str] | None:
    grams = None if any(use.grams is None for use in uses) else sum(use.grams or 0 for use in uses)
    needs = "" if grams is None else f" This print needs {max(1, round(grams))} g."
    if tray.slot.external:
        message = f"The printer cannot see {_place(tray)}. Check that {tray.type} is on it."
        return "amount_unknown", message + needs
    shortage = _shortage(tray, grams)
    if shortage == 1:
        message = f"The printer cannot tell how much is left in {_place(tray)}."
        return "amount_unknown", message + needs
    if shortage == 2:
        about = f"about {tray.remain * SPOOL_GRAMS // 100} g if it was a 1 kg spool"
        return "low_filament", f"{_place(tray)} has {tray.remain}% left, {about}.{needs}"
    return None


def _unit(tray: Tray) -> str:
    return f"AMS{' HT' if tray.slot.unit >= 128 else ''} {tray.ams_number}"


def _place(tray: Tray) -> str:
    if side := tray.slot.external:
        return f"the {side} external spool"
    return _unit(tray) if tray.slot.unit >= 128 else f"{_unit(tray)} tray {tray.tray_number}"


def _sentence(text: str) -> str:
    return text[0].upper() + text[1:]


def _once(notices: Iterable[Notice]) -> tuple[Notice, ...]:
    return tuple({(notice.code, notice.message): notice for notice in notices}.values())
