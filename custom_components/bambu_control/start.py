"""The start of a print: check, copy the file to the printer, check again, send once, follow."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from homeassistant.core import callback
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from . import decode
from .commands import notice
from .const import DOMAIN
from .models import NOTHING, Notice, PrinterState, PrintFile, Refused, Rejected, Tray
from .plan import (
    START_IN_PROGRESS,
    Switch,
    choose,
    expected_mapping,
    make_plan,
    remote_paths,
    start_message,
)

if TYPE_CHECKING:
    from .printer import Printer

_LOGGER = logging.getLogger(__name__)

STATES = ["idle", "checking", "uploading", "starting", "started", "failed", "unconfirmed", "cancelled"]
ACTIVE = frozenset({"checking", "uploading", "starting"})

# Seconds
COPY_LIMIT = 15 * 60  # to find or bring the file
PROGRESS_EVERY = 1
FREE_LIMIT = 60  # for another command to end: temperatures can be set during the upload
READY_LIMIT = 15  # for the connection to come back after a short drop
BEGIN_LIMIT = 60  # until the printer has the job
TRAYS_LIMIT = 10  # until it reports the trays; those of the print before may show at first
HELD_LIMIT = 60  # for bambu_lab to let the next message through: it asks the cloud when a job begins
WATCH = 20  # a job that cannot begin, without its file for example, fails soon after

UNUSED = NOTHING * 256 + NOTHING  # in print.mapping

_JOBS: HassKey[dict[str, StartJob]] = HassKey(f"{DOMAIN}_starts")


@dataclass(frozen=True, slots=True)
class StartRequest:
    """What the user chose on the Start page. Trays are entity ids by filament number."""

    path: str
    plate: int
    trays: dict[int, str]
    bed_leveling: Switch
    flow_calibration: Switch
    timelapse: bool


@dataclass(frozen=True, slots=True)
class _Accepted:
    """A request that passed the first check, and what it was checked against."""

    request: StartRequest
    root: Path
    file: PrintFile
    state: PrinterState
    trays: dict[int, Tray]


class Unconfirmed(Rejected):
    """The command was sent, and nobody knows what became of it."""


def start_job(printer: Printer) -> StartJob:
    """Return the printer's job. It outlives a reload of Bambu Control: its result would be lost otherwise."""
    jobs = printer.hass.data.setdefault(_JOBS, {})
    job = jobs.setdefault(printer.serial, StartJob())
    job.printer = printer
    return job


class StartJob:
    """The start in progress, or the last one. One per printer."""

    printer: Printer

    def __init__(self) -> None:
        self.state = "idle"
        self.attributes: dict[str, Any] = dict.fromkeys(
            ("start_id", "path", "plate", "title", "task_name", "progress", "code", "message", "changed_at")
        )
        self._accepting = False  # a request is being checked; the sensor does not show it yet
        self._sent_at: float | None = None
        self._task_before = ""  # the printer's job before the command
        self._task: asyncio.Task[None] | None = None
        self._upload: asyncio.Task[bool] | None = None

    @property
    def active(self) -> bool:
        """Return True from the first check until the printer has the job, or the start has failed."""
        return self._accepting or self.state in ACTIVE or self._may_still_begin()

    def _may_still_begin(self) -> bool:
        """Return True while the printer can have a command that a reload has kept us from following."""
        if self.state != "unconfirmed" or self.printer.hass.loop.time() - self._sent_at >= BEGIN_LIMIT:
            return False
        state = self.printer.state
        return state is None or (state.idle and state.task_id == self._task_before)

    async def async_start(self, request: StartRequest) -> str:
        """Check everything, go on in the background and return the start_id."""
        if self.active:
            raise Refused(START_IN_PROGRESS)
        printer = self.printer
        self._accepting = True
        try:
            root = await printer.link.async_prints_root()
            file = await printer.hass.async_add_executor_job(
                printer.library.find, root, request.path, request.plate
            )
            state = printer.link.snapshot()
            trays = choose(make_plan(file, state), request.trays)
        except BaseException:
            self._accepting = False
            self.printer.look()  # the control sensor may show this start since something else has changed
            raise
        self._accepting = False
        start_id = uuid4().hex
        self._sent_at = None
        # An automation can cancel inside of `_show`, so the task has to be there before. It must not run yet
        # either: it would show the next state first.
        self._task = printer.entry.async_create_background_task(
            printer.hass,
            self._run(_Accepted(request, root, file, state, trays)),
            f"{DOMAIN} start",
            eager_start=False,
        )
        self._show(
            "checking",
            start_id=start_id,
            path=file.path,
            plate=file.plate,
            title=file.title,
            task_name=None,
        )
        return start_id

    async def async_cancel(self, start_id: str) -> None:
        """Give up a start whose command has not been sent."""
        if self.state not in ACTIVE or start_id != self.attributes["start_id"]:
            raise Refused(notice("start_over"))
        if self._sent_at is not None:
            raise Refused(notice("start_sent"))
        self._end("cancelled")

    @callback
    def stop(self) -> None:
        """Let go: Bambu Control or bambu_lab is being unloaded, or the printer was removed."""
        if self.state not in ACTIVE:
            return
        if self._sent_at is not None:
            self._end("unconfirmed", notice("not_confirmed"))
        else:
            self._end("cancelled", notice("interrupted"))

    @callback
    def _end(self, state: str, why: Notice | None = None) -> None:
        self._show(state, why)
        self._task.cancel()

    @callback
    def _show(self, state: str, why: Notice | None = None, **attributes: Any) -> None:
        self.state = state
        self.attributes |= {
            "progress": None,
            "code": why.code if why else None,
            "message": why.message if why else None,
            "changed_at": dt_util.now().isoformat(timespec="seconds"),
            **attributes,
        }
        self.printer.changed()

    async def _run(self, accepted: _Accepted) -> None:
        try:
            await self._send(accepted, await self._bring(accepted.root, accepted.file))
        except Unconfirmed as unconfirmed:
            self._show("unconfirmed", unconfirmed.notice)
        except (Refused, Rejected) as err:
            self._show("failed", err.notice)
        except Exception:
            _LOGGER.exception("The start of a print stopped")
            if self._sent_at is not None:
                self._show("unconfirmed", notice("not_confirmed"))
            else:
                self._show("failed", notice("start_broken"))
        else:
            self._show("started")

    # The file

    async def _bring(self, root: Path, file: PrintFile) -> str:
        """Return where the file lies on the printer. Copy it there when it is missing."""
        link = self.printer.link
        paths = remote_paths(file)
        try:
            async with asyncio.timeout(COPY_LIMIT):
                if self._upload is not None:  # of a start that was given up: its thread cannot be stopped
                    await asyncio.wait([self._upload])
                for remote in dict.fromkeys(paths):
                    if await link.file_on_printer(remote, file.size):
                        return remote
                self._show("uploading", progress=0)
                self._upload = self.printer.hass.async_create_background_task(
                    link.upload(root / file.path, paths[0], self._progress()), f"{DOMAIN} upload"
                )
                if await asyncio.shield(self._upload):
                    return paths[0]
        except TimeoutError:
            raise Refused(notice("upload_too_slow", minutes=COPY_LIMIT // 60)) from None
        await self._recheck(root, file)  # a changed file is the better reason
        raise Refused(notice("upload_failed"))

    async def _recheck(self, root: Path, file: PrintFile) -> None:
        await self.printer.hass.async_add_executor_job(self.printer.library.recheck, root, file)

    def _progress(self) -> Callable[[int], None]:
        start_id, now = self.attributes["start_id"], self.printer.hass.loop.time
        shown = now()

        @callback
        def progress(percent: int) -> None:
            nonlocal shown
            given_up = self.state != "uploading" or self.attributes["start_id"] != start_id
            if given_up or now() - shown < PROGRESS_EVERY:
                return
            shown = now()
            self.attributes["progress"] = percent
            self.printer.changed()

        return progress

    # The command

    async def _send(self, accepted: _Accepted, remote: str) -> None:
        """Check everything again, as if nothing had been checked before, and send."""
        printer, link = self.printer, self.printer.link
        request, file = accepted.request, accepted.file
        await link.wait_for(lambda _state: True, READY_LIMIT)
        with suppress(TimeoutError):
            async with asyncio.timeout(FREE_LIMIT):
                while printer.busy:
                    await asyncio.sleep(0.1)
        with printer.exclusive():
            await link.make_sure()
            await self._recheck(accepted.root, file)
            # Nothing may be awaited from here until the command is out: `link.send` publishes before it first waits.
            before = link.snapshot()
            trays = choose(make_plan(file, before), request.trays)
            if before.task_id != accepted.state.task_id:  # what it has made may lie on the plate
                raise Refused(notice("printer_used"))
            if _contents(trays) != _contents(accepted.trays):
                raise Refused(notice("tray_changed"))
            message = start_message(
                file,
                trays,
                remote,
                bed_leveling=request.bed_leveling,
                flow_calibration=request.flow_calibration,
                timelapse=request.timelapse,
            )
            self._task_before = before.task_id
            # Before it shows: what reacts to "starting" comes too late to cancel.
            self._sent_at = printer.hass.loop.time()
            self._show("starting", task_name=message["subtask_name"])
            try:
                await link.send(message)
            except Refused:
                self._sent_at = None
                raise
            await self._follow(before, expected_mapping(file, trays))

    async def _follow(self, before: PrinterState, expected: tuple[int, ...]) -> None:
        """Return once the printer has begun this print. Raises Rejected or Unconfirmed otherwise."""
        link = self.printer.link
        last = before
        begun = before.gcode_state != "FAILED"  # else FAILED may still be the end of the print before

        def failed(now: PrinterState) -> bool:
            return now.idle and (now.print_error != 0 or (begun and now.gcode_state == "FAILED"))

        async def shows(wanted: Callable[[PrinterState], bool], limit: float) -> bool:
            def look(now: PrinterState) -> bool:
                nonlocal last
                last = now
                return failed(now) or wanted(now)

            found = await link.wait_for(look, limit)
            if failed(last):
                raise Rejected(notice("start_failed", reason=self._reason(last)))
            return found

        if not await shows(lambda now: now.task_id != before.task_id and not now.idle, BEGIN_LIMIT):
            begun = begun or last.task_id != before.task_id
            await shows(lambda _now: True, 1)
            raise Unconfirmed(notice("not_confirmed"))
        begun = True

        async def trays_fit() -> None:
            waited = held = 0
            while not await shows(lambda now: _same_trays(expected, now.mapping), 1):
                if link.behind:
                    held += 1
                else:
                    waited += 1
                if waited >= TRAYS_LIMIT:
                    raise self._other_trays(expected)
                if held >= HELD_LIMIT:
                    raise Unconfirmed(notice("trays_unknown"))

        await trays_fit()
        await shows(lambda now: now.gcode_state != "PREPARE", WATCH)
        if not _same_trays(expected, last.mapping):  # at first those of the print before may have fitted
            await trays_fit()

    def _other_trays(self, expected: tuple[int, ...]) -> Rejected:
        """Return the alarm. The print goes on: whether to stop it is for a person to decide."""
        try:
            mapping = self.printer.link.snapshot().mapping
        except Refused:
            return Unconfirmed(notice("not_confirmed"))
        if not mapping:
            return Unconfirmed(notice("trays_unknown"))
        _LOGGER.error("The printer uses other trays than chosen: %s instead of %s", mapping, expected)
        return Rejected(notice("wrong_trays"))

    def _reason(self, state: PrinterState) -> str:
        if not state.print_error:
            return "it gave no reason."
        code = decode.error_code(state.print_error)
        return self.printer.link.error_text(state.print_error) or f"error {code}."


def _contents(trays: dict[int, Tray]) -> dict[int, tuple[str | None, str | None]]:
    return {number: (tray.type, tray.color) for number, tray in trays.items()}


def _same_trays(expected: tuple[int, ...], mapping: tuple[int, ...] | None) -> bool:
    """Compare the filaments that the print uses. What stands in the places of the others does not matter."""
    mapping = mapping or ()
    return all(
        place == UNUSED or (n < len(mapping) and mapping[n] == place) for n, place in enumerate(expected)
    )
