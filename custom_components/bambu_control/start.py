"""The start of a print: check, upload, check again, send once, follow.

Not written yet: this module only fixes how services, sensors and `Printer` use the job.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .models import Notice, Refused
from .plan import Switch

if TYPE_CHECKING:
    from .printer import Printer

STATES = ["idle", "checking", "uploading", "starting", "started", "failed", "unconfirmed", "cancelled"]
ACTIVE = frozenset({"checking", "uploading", "starting"})

NOT_YET = Notice("not_available_yet", "Starting a print is not available in this version yet.")


@dataclass(frozen=True, slots=True)
class StartRequest:
    """What the user chose on the Start page. Trays are entity ids by filament number."""

    path: str
    plate: int
    trays: dict[int, str]
    bed_leveling: Switch
    flow_calibration: Switch
    timelapse: bool


class StartJob:
    """The start in progress, or the last one. One per printer."""

    def __init__(self, printer: Printer) -> None:
        self.printer = printer  # call printer.changed() after every change of `state` or `attributes`
        self.state = "idle"
        self.attributes: dict[str, Any] = dict.fromkeys(
            ("start_id", "path", "title", "task_name", "progress", "code", "message", "changed_at")
        )

    @property
    def active(self) -> bool:
        """Return True from the first check until the printer has the job, or the start has failed."""
        return self.state in ACTIVE

    async def async_start(self, request: StartRequest) -> str:
        """Check everything, go on in the background and return the start_id."""
        raise Refused(NOT_YET)

    async def async_cancel(self, start_id: str) -> None:
        """Give up a start whose command has not been sent."""
        raise Refused(NOT_YET)

    def stop(self) -> None:
        """Let go of everything: Home Assistant unloads this printer."""
