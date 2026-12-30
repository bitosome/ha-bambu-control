"""The printer's raw numbers, turned into values. Pure functions, no Home Assistant.

bambu_lab does not keep everything that decides whether a command is safe (job id, job type, most of the
extruder status), and it also takes over fields that the printer merely repeats in the answer to a command.
So `bambu_link` remembers the few raw fields below from real status messages; this module reads them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .models import EXTERNAL_UNIT, NOTHING, Flow, Slot

# Status fields that are remembered; of `device` only these parts, of `upgrade_state` and `ams` one field each.
KEPT = frozenset(
    {
        "ams_status",
        "aux",
        "fun",
        "gcode_file",
        "gcode_state",
        "job_attr",
        "job_id",
        "mapping",
        "print_error",
        "stat",
        "stg_cur",
        "subtask_id",
        "subtask_name",
        "task_id",
    }
)
KEPT_DEVICE = frozenset({"type", "extruder", "nozzle"})
COOLING = 0  # air duct mode

CALIBRATION_FILE = "auto_cali_for_user"
CHANGING_FILAMENT = 1  # AMS main status
COLD_PULL = 7  # AMS main status: someone pulls filament out by hand
SWITCH_FAILED = 3  # nozzle switch status
UPDATE_IN_PROGRESS = 2  # upgrade_state.dis_state
AMS_SETTING_UP = range(1, 5)  # ams.cali_stat, bits 0-7

# Commands that only some firmware knows, by their bit in `print.fun`.
FEATURES = {10: "calibrate_motor_noise", 39: "set_bed_temp"}

FLOWS: dict[str, Flow] = {
    "S": "standard",
    "H": "high_flow",
    "E": "high_flow",
    "U": "tpu_high_flow",
}


def number(value: Any) -> int | None:
    """Return a whole number, or None when there is none."""
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def flags(value: Any) -> int | None:
    """Return bits that the printer sends as hexadecimal text."""
    if not isinstance(value, str):
        return number(value)
    try:
        return int(value, 16)
    except ValueError:
        return None


def bit(value: Any, position: int) -> bool | None:
    """Return one bit of hexadecimal text, or None when it was not reported."""
    bits = flags(value)
    return None if bits is None else bool(bits >> position & 1)


def kept(status: dict[str, Any]) -> dict[str, Any]:
    """Return the part of a status message that is remembered."""
    part = {key: value for key, value in status.items() if key in KEPT}
    for block, key in (("upgrade_state", "dis_state"), ("ams", "cali_stat")):
        if isinstance(values := status.get(block), dict) and key in values:
            part[block] = {key: values[key]}
    if isinstance(device := status.get("device"), dict):
        part["device"] = {key: value for key, value in device.items() if key in KEPT_DEVICE}
        # Only the mode: the fans beside it change all the time.
        if isinstance(airduct := device.get("airduct"), dict) and "modeCur" in airduct:
            part["device"]["airduct"] = {"modeCur": airduct["modeCur"]}
    return part


def merge(old: Any, new: Any) -> Any:
    """Apply an incremental status. Lists of numbered parts are merged part by part."""
    if isinstance(old, dict) and isinstance(new, dict):
        return old | {key: merge(old.get(key), value) for key, value in new.items()}
    if _numbered(old) and _numbered(new):
        parts = {part["id"]: part for part in old}
        for part in new:
            parts[part["id"]] = merge(parts.get(part["id"]), part)
        return list(parts.values())
    return new


def _numbered(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(part, dict) and "id" in part for part in value)


def parts(status: dict[str, Any], block: str) -> dict[int, dict[str, Any]]:
    """Return the entries of device.extruder or device.nozzle by extruder number."""
    entries = ((status.get("device") or {}).get(block) or {}).get("info")
    return {part["id"]: part for part in entries if part["id"] in (0, 1)} if _numbered(entries) else {}


@dataclass(frozen=True, slots=True)
class ExtruderState:
    """device.extruder.state: which nozzle is in use, and what the tool head is busy with."""

    active: int | None  # None while switching, after a failed switch, or when not reported
    switching: bool
    loading: int | None  # the extruder that loads or unloads


def extruder_state(status: dict[str, Any]) -> ExtruderState:
    """Read bits 4-7 current, 8-11 target, 12-14 switch status, 19 loading or unloading, 15-18 in which."""
    value = number(((status.get("device") or {}).get("extruder") or {}).get("state"))
    if value is None:
        return ExtruderState(None, False, None)
    current, target, switch = value >> 4 & 0xF, value >> 8 & 0xF, value >> 12 & 0x7
    settled = switch == 0 and current == target
    return ExtruderState(
        active=current if settled and current in (0, 1) else None,
        switching=not settled and switch != SWITCH_FAILED,
        loading=value >> 15 & 0xF if value >> 19 & 1 else None,
    )


def filament_moving(status: dict[str, Any]) -> bool:
    """Return True while filament is being loaded, unloaded or pulled."""
    main = (number(status.get("ams_status")) or 0) >> 8 & 0xFF
    return main in (CHANGING_FILAMENT, COLD_PULL) or extruder_state(status).loading is not None


def updating(status: dict[str, Any]) -> bool:
    """Return True while the printer installs new firmware. Its job state does not show that."""
    return number((status.get("upgrade_state") or {}).get("dis_state")) == UPDATE_IN_PROGRESS


def ams_setting_up(status: dict[str, Any]) -> bool:
    """Return True while the printer gets to know its AMS."""
    return (number((status.get("ams") or {}).get("cali_stat")) or 0) & 0xFF in AMS_SETTING_UP


def calibrating(status: dict[str, Any], idle: bool) -> bool:
    """Return True while the printer runs its own calibration job. The file name stays after its end."""
    return (
        not idle
        and CALIBRATION_FILE in str(status.get("gcode_file") or "")
        and number(status.get("stg_cur")) != 0
    )


def fdm(status: dict[str, Any]) -> bool | None:
    """Return False while a laser or cutting module is in use."""
    kind = number((status.get("device") or {}).get("type"))
    return None if kind is None else bool(kind & 1)


def job_blocks_resume(status: dict[str, Any]) -> bool:
    """Return True for a job that must be continued at the printer (for example a laser job)."""
    return ((number(status.get("job_attr")) or 0) >> 4 & 0xF) > 1


def chamber_cooling(status: dict[str, Any]) -> bool | None:
    """Return True while the air duct cools the chamber."""
    mode = number(((status.get("device") or {}).get("airduct") or {}).get("modeCur"))
    return None if mode is None else mode == COOLING


def door_open(status: dict[str, Any]) -> bool | None:
    """Return whether the front door is open."""
    return bit(status.get("stat"), 23)


def storage_ok(status: dict[str, Any]) -> bool | None:
    """Return True for a usable USB stick. `aux` bits 12-13: 0 none, 1 good, 2 faulty, 3 read only."""
    value = flags(status.get("aux"))
    return None if value is None else (value >> 12 & 0x3) == 1


def features(status: dict[str, Any]) -> frozenset[str]:
    """Return the optional commands the firmware says it knows."""
    return frozenset(name for position, name in FEATURES.items() if bit(status.get("fun"), position))


def mapping(status: dict[str, Any]) -> tuple[int, ...] | None:
    """Return print.mapping: where each filament of the job comes from."""
    value = status.get("mapping")
    if not isinstance(value, list) or any(number(entry) is None for entry in value):
        return None
    return tuple(int(entry) for entry in value)


def nozzle_installed(extruder: dict[str, Any]) -> bool | None:
    """Return whether a hot end is in this extruder (`info` bit 3)."""
    info = number(extruder.get("info"))
    return None if info is None else bool(info >> 3 & 1)


def has_filament(extruder: dict[str, Any]) -> bool | None:
    """Return what this extruder's filament sensor says (`info` bit 1)."""
    info = number(extruder.get("info"))
    return None if info is None else bool(info >> 1 & 1)


def loaded_slot(extruder: dict[str, Any]) -> Slot | None:
    """Return where the filament in this extruder came from.

    `snow` is unit * 256 + slot. It already names the new slot when loading starts, so it only counts
    while the sensor sees filament.
    """
    snow = number(extruder.get("snow"))
    if snow is None or not has_filament(extruder) or snow & 0xFF == NOTHING:
        return None
    slot = Slot(snow >> 8, snow & 0xFF)
    known = slot.unit < 4 or 128 <= slot.unit < 136 or slot.unit in EXTERNAL_UNIT.values()
    return slot if known else None


def nozzle_diameter(nozzle: dict[str, Any]) -> float | None:
    """Return the diameter in millimetres."""
    try:
        return round(float(nozzle.get("diameter")), 2) or None
    except (TypeError, ValueError):
        return None


def nozzle_flow(nozzle: dict[str, Any]) -> Flow | None:
    """Return the flow type from the nozzle code: "HS01" is standard, "HH01" high flow."""
    return FLOWS.get(str(nozzle.get("type") or "")[1:2])


def color(rgba: Any) -> str | None:
    """Return "#RRGGBB" from "RRGGBBAA". All zeros means that no colour is set."""
    text = str(rgba or "")
    if len(text) < 6 or not text.strip("0") or flags(text) is None:
        return None
    return f"#{text[:6].upper()}"


def material(name: Any) -> str | None:
    """Return a filament type or name; bambu_lab writes "Empty" and "?" when there is none."""
    return None if name in (None, "", "Empty", "?", "unknown") else str(name)


def error_code(code: int) -> str:
    """Return an error the way Bambu Lab writes it: 0500_8051."""
    text = f"{code & 0xFFFFFFFF:08X}"
    return f"{text[:4]}_{text[4:]}"
