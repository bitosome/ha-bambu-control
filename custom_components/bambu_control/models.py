"""Plain data shared by the modules of Bambu Control.

Nothing here knows Home Assistant or the Bambu Lab integration. `bambu_link` turns the live,
constantly changing printer model into one frozen `PrinterState`; every decision is made on
such a snapshot, and the snapshot is taken again right before a command is sent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

Side = Literal["left", "right"]
Flow = Literal["standard", "high_flow", "tpu_high_flow"]

LEFT: Side = "left"
RIGHT: Side = "right"
SIDES: tuple[Side, Side] = (LEFT, RIGHT)

# The printer's own numbers.
EXTRUDER: dict[Side, int] = {RIGHT: 0, LEFT: 1}
SIDE: dict[int, Side] = {0: RIGHT, 1: LEFT}
EXTERNAL_UNIT: dict[Side, int] = {LEFT: 254, RIGHT: 255}
NOTHING = 255


@dataclass(frozen=True, slots=True)
class Slot:
    """A filament position in the printer's numbering.

    `unit` 0-3 is an AMS, 128 and up an AMS HT, 254 the left and 255 the right external spool.
    `slot` counts from 0; it is 0 for an external spool.
    """

    unit: int
    slot: int

    @property
    def external(self) -> Side | None:
        """Return the side of an external spool, or None for an AMS slot."""
        return {254: LEFT, 255: RIGHT}.get(self.unit)

    @property
    def flat(self) -> int:
        """Return the single number that commands use for an AMS slot (4 slots per unit)."""
        return self.unit if self.unit >= 128 else self.unit * 4 + self.slot


@dataclass(frozen=True, slots=True)
class Tray:
    """What is known about one filament position."""

    slot: Slot
    entity_id: str | None
    nozzles: frozenset[Side]  # the nozzles this position can feed; empty when unknown
    filled: bool | None  # None: the printer does not say (external spools)
    type: str | None  # "PETG"; None when unknown
    name: str | None
    color: str | None  # "#RRGGBB"
    remain: int | None  # percent; None when unknown
    temp_min: int | None
    temp_max: int | None
    drying: bool = False  # the whole unit is drying

    @property
    def ams_number(self) -> int | None:
        """Return the AMS number people see (1, 2, …), or None for an external spool."""
        if self.slot.external:
            return None
        return self.slot.unit - 127 if self.slot.unit >= 128 else self.slot.unit + 1

    @property
    def tray_number(self) -> int | None:
        """Return the tray number people see (1-4), or None for an external spool."""
        return None if self.slot.external else self.slot.slot + 1


@dataclass(frozen=True, slots=True)
class Nozzle:
    """One hot end."""

    side: Side
    diameter: float | None
    flow: Flow | None
    temperature: int | None
    target: int | None
    has_filament: bool | None
    loaded: Slot | None  # where the filament in this nozzle came from
    installed: bool | None = None


@dataclass(frozen=True, slots=True)
class PrinterState:
    """One consistent look at the printer."""

    serial: str
    model: str  # bambu_lab's device type, "H2D"
    gcode_state: str  # upper case; "UNKNOWN" when not reported
    print_error: int  # 0 when there is none
    fdm: bool | None  # False while a laser or cutting module is in use
    job_blocks_resume: bool  # Bambu Studio's guard on job_attr bits 4-7
    active_nozzle: Side | None  # None while switching or unknown
    switching: bool
    filament_moving: bool
    calibrating: bool
    door_open: bool | None
    storage_ok: bool | None
    subtask_name: str | None
    subtask_id: str
    task_id: str
    job_id: str
    gcode_file: str
    mapping: tuple[int, ...] | None  # print.mapping, unit * 256 + slot per filament
    bed_temperature: int | None
    bed_target: int | None
    chamber_temperature: int | None
    chamber_target: int | None
    nozzles: dict[Side, Nozzle] = field(default_factory=dict)
    trays: tuple[Tray, ...] = ()
    features: frozenset[str] = frozenset()  # command names the printer says it knows
    moving_nozzle: Side | None = None  # whose filament is moving; None when nothing moves or not reported
    chamber_cooling: bool | None = None  # the air duct cools the chamber instead of keeping it warm
    updating: bool = False  # new firmware is being installed
    ams_setting_up: bool = False

    IDLE = frozenset({"IDLE", "FINISH", "FAILED"})

    @property
    def idle(self) -> bool:
        """Return True when no job exists. A paused job is a job."""
        return self.gcode_state in self.IDLE

    @property
    def paused(self) -> bool:
        """Return True when a job is waiting."""
        return self.gcode_state == "PAUSE"

    def tray_at(self, slot: Slot) -> Tray | None:
        """Return the tray at a position."""
        return next((tray for tray in self.trays if tray.slot == slot), None)

    def tray_for(self, entity_id: str) -> Tray | None:
        """Return the tray that an entity stands for."""
        return next((tray for tray in self.trays if tray.entity_id == entity_id), None)


@dataclass(frozen=True, slots=True)
class FilamentUse:
    """One filament that a sliced plate really uses."""

    id: int  # position in the project's filament list, from 1
    type: str
    color: str | None
    grams: float | None
    side: Side | None
    diameter: float | None
    flow: Flow | None


@dataclass(frozen=True, slots=True)
class PrintFile:
    """One sliced plate that Home Assistant has kept."""

    path: str  # below the printer's `prints` folder: "cache/123456-Name.gcode.3mf"
    title: str
    plate_name: str | None
    plate: int
    saved_at: datetime
    size: int
    seconds: int | None
    grams: float | None
    filaments: tuple[FilamentUse, ...]
    filament_count: int  # all filaments of the project, used or not
    printer_model: str | None  # the slicer's id, "O1D"
    bed_type: str | None
    objects: int
    has_picture: bool = False


@dataclass(frozen=True, slots=True)
class Notice:
    """A reason or a warning: a stable code, an English sentence and its values."""

    code: str
    message: str
    values: dict[str, Any] = field(default_factory=dict)


class Refused(Exception):
    """A rule was not met. Nothing was sent to the printer."""

    def __init__(self, notice: Notice) -> None:
        super().__init__(notice.message)
        self.notice = notice


class Rejected(Exception):
    """The command was sent, and the printer refused it or did not confirm it."""

    def __init__(self, notice: Notice) -> None:
        super().__init__(notice.message)
        self.notice = notice
