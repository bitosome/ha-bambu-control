"""The printers: one `Printer` for each printer of bambu_lab, for services, sensors and the start of a print."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_time_interval

from . import commands, decode, issues
from .bambu_link import (
    LinkStatus,
    PrinterLink,
    entry_id_for_device,
    printer_device,
    printer_entries,
    printer_serial,
)
from .commands import Command, notice
from .const import CONF_ALLOW_UNTESTED, CONTROL, DOMAIN
from .media import SignedMedia
from .models import Notice, PrinterState, Refused, Rejected
from .plan import START_IN_PROGRESS
from .prints import PrintLibrary
from .start import start_job

_LOGGER = logging.getLogger(__name__)

# The link does not call back for a short drop of the connection, and not when the printer falls silent.
LOOK_AGAIN = timedelta(seconds=15)

type BambuControlEntry = ConfigEntry[Printers]


class Printer:
    """One printer: its connection, its last known state and the only way to send it a command."""

    def __init__(self, hass: HomeAssistant, entry: BambuControlEntry, serial: str, device: dr.DeviceEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.serial = serial
        self.device = device
        self.link = PrinterLink(
            hass, device.config_entry_id, allow_untested=entry.options.get(CONF_ALLOW_UNTESTED, False)
        )
        self.status = LinkStatus.STARTING
        self.state: PrinterState | None = None  # the last one known, also while the printer is offline
        self.library = entry.runtime_data.library
        self.media = entry.runtime_data.media
        self.start = start_job(self)
        self._listeners: list[Callable[[], None]] = []
        self._cleanup: list[Callable[[], None]] = []
        self._busy = False
        self._seen = self._now()

    async def async_start(self) -> None:
        """Follow the printer until `stop`."""
        self._cleanup = [
            self.link.listen(self.look),
            async_track_time_interval(self.hass, self.look, LOOK_AGAIN, cancel_on_shutdown=True),
        ]
        await self.link.async_start()
        self.look()

    @callback
    def stop(self) -> None:
        """Let go of everything."""
        self.start.stop()
        for remove in self._cleanup:
            remove()
        self.link.stop()
        self._listeners.clear()

    @callback
    def look(self, _time: Any = None) -> Notice | None:
        """Take over the state as it is now. Returns why the printer cannot be asked."""
        silent = None
        try:
            self.state = self.link.snapshot()
            self.status = LinkStatus.READY
        except Refused as refused:
            silent = refused.notice
            self.status = LinkStatus(silent.values["status"])
        if self.status is LinkStatus.UNAVAILABLE_INTEGRATION:
            self.start.stop()  # its connection and its upload belong to the bambu_lab that is gone
        if (now := self._now()) != self._seen:
            self._seen = now
            self.changed()
        return silent

    def _now(self) -> tuple[LinkStatus, PrinterState | None, bool]:
        return self.status, self.state, self.start.active  # a start can also stop being active by time alone

    @callback
    def changed(self) -> None:
        """Tell the entities. Also for the start job, which changes by itself."""
        for listener in list(self._listeners):
            listener()

    @callback
    def listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call back on every change. Returns a way to stop that."""
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    @property
    def control_entity_id(self) -> str | None:
        """Return the entity whose permissions count for this printer."""
        return er.async_get(self.hass).async_get_entity_id("sensor", DOMAIN, f"{self.serial}_{CONTROL}")

    # Commands

    @property
    def busy(self) -> bool:
        """Return True while a command runs."""
        return self._busy

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold the printer for one command. Another one is refused meanwhile, never queued."""
        if self._busy:
            raise Refused(notice("command_running"))
        self._busy = True
        try:
            yield
        finally:
            self._busy = False

    async def run(
        self, build: Callable[[PrinterState], Command | None], *, during_start: bool = False
    ) -> bool:
        """Check, send once, and follow until the effect shows. False: the printer already was as wanted."""
        if self.start.active and not during_start:
            raise Refused(START_IN_PROGRESS)
        with self.exclusive():
            return await self._run(build)

    async def _run(
        self,
        build: Callable[[PrinterState], Command | None],
        reply_timeout: float = 10,
        *,
        ask_first: bool = True,
    ) -> bool:
        """`ask_first=False`: right in any state, so ask a quiet printer only when there seems to be nothing to send."""
        if ask_first:
            await self.link.make_sure()
        command = build(self.link.snapshot())
        if command is None and not ask_first:
            await self.link.make_sure(caught_up=True)
            command = build(self.link.snapshot())
        if command is None:
            return False
        # Nothing may be awaited between the snapshot and this call: it publishes before it first waits.
        await self._send(command, reply_timeout)
        await self._follow(command)
        return True

    async def _send(self, command: Command, reply_timeout: float) -> None:
        name = command.message["command"]
        try:
            reply = await self.link.send(command.message, reply_timeout=reply_timeout)
            errno = decode.number(reply.data.get("errno")) if reply else None
        except Rejected as rejected:
            if (name, rejected.notice.values.get("errno")) not in commands.ERRNO:
                raise
            errno = rejected.notice.values["errno"]
        if code := commands.ERRNO.get((name, errno)):
            raise Rejected(notice(code))
        if command.then:
            try:
                await self.link.send(command.then, section="system", reply_timeout=2)
            except (Refused, Rejected) as err:  # the status decides whether the command worked
                _LOGGER.debug("The printer's window was not closed: %s", err)

    async def _follow(self, command: Command) -> None:
        problem: Notice | None = None

        def shows(state: PrinterState) -> bool:
            nonlocal problem
            if command.done(state):
                return True
            problem = command.failed(state)
            return problem is not None

        def undone(state: PrinterState) -> bool:
            nonlocal problem
            if command.done(state):
                return False
            problem = command.failed(state) or notice("error_returned")
            return True

        if not await self.link.wait_for(shows, command.limit):
            raise Rejected(notice("not_confirmed"))
        if problem is None and command.hold:
            await self.link.wait_for(undone, command.hold)
            if problem is None and self.link.status is not LinkStatus.READY:
                raise Rejected(notice("not_confirmed"))
        if problem is not None:
            raise Rejected(problem)

    async def set_temperatures(self, wanted: dict[str, int]) -> bool:
        """Set several targets. All are checked first; then one that fails does not keep the others from being set."""
        with self.exclusive():
            if any(wanted.values()):
                await self.link.make_sure()
            state = self.link.snapshot()
            # What seems to be as wanted comes last: heat that is on must not wait for the printer's answer about it.
            order = sorted(wanted.items(), key=lambda item: commands.set_temperature(state, *item) is None)
            sent = False
            failed: dict[str, Refused | Rejected] = {}
            for part, value in order:
                build = partial(commands.set_temperature, part=part, value=value)
                try:
                    sent |= await self._run(build, reply_timeout=5, ask_first=value > 0)
                except (Refused, Rejected) as err:
                    failed[part] = err
        if not failed:
            return sent
        first = next(iter(failed.values()))
        if len(wanted) == 1 or not (sent or any(isinstance(err, Rejected) for err in failed.values())):
            raise first
        parts = ", ".join(commands.PARTS[part] for part in failed)
        raise Rejected(notice("temperatures_failed", parts=parts, reason=first.notice.message))


class Printers:
    """All printers of bambu_lab. They come and go with their devices there."""

    def __init__(self, hass: HomeAssistant, entry: BambuControlEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.library = PrintLibrary()
        self.media = SignedMedia(hass)
        self.by_entry: dict[str, Printer] = {}  # by the id of the bambu_lab entry
        self._add_entities: list[Callable[[Printer], None]] = []

    async def async_start(self) -> None:
        """Take over the printers that are there, and follow changes."""
        self.entry.async_on_unload(self.stop)
        self.entry.async_on_unload(
            self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._device_changed)
        )
        self._sync()

    @callback
    def stop(self) -> None:
        """Let go of all printers."""
        for printer in self.by_entry.values():
            printer.stop()
        self.by_entry.clear()

    @callback
    def for_each(self, add: Callable[[Printer], None]) -> None:
        """Call `add` for every printer, now and later."""
        self._add_entities.append(add)
        for printer in self.by_entry.values():
            add(printer)

    @callback
    def _device_changed(self, event: Event[dr.EventDeviceRegistryUpdatedData]) -> None:
        if event.data["action"] in ("create", "remove"):
            self._sync()

    @callback
    def _sync(self) -> None:
        found: dict[str, tuple[str, dr.DeviceEntry]] = {}
        for entry in printer_entries(self.hass):
            if device := printer_device(self.hass, entry.entry_id):
                found[entry.entry_id] = printer_serial(entry), device

        for entry_id in self.by_entry.keys() - found.keys():
            self.by_entry.pop(entry_id).stop()
            issues.forget(self.hass, entry_id)
        self._remove_entities(tuple(f"{serial}_" for serial, _ in found.values()))

        for entry_id in found.keys() - self.by_entry.keys():
            printer = self.by_entry[entry_id] = Printer(self.hass, self.entry, *found[entry_id])
            printer.listen(self._update_issues)
            self.entry.async_create_task(self.hass, printer.async_start(), f"start {DOMAIN}", eager_start=True)
            for add in self._add_entities:
                add(printer)
        self._update_issues()

    def _remove_entities(self, known: tuple[str, ...]) -> None:
        registry = er.async_get(self.hass)
        for entity in er.async_entries_for_config_entry(registry, self.entry.entry_id):
            if not entity.unique_id.startswith(known):
                registry.async_remove(entity.entity_id)

    @callback
    def _update_issues(self) -> None:
        issues.update(self.hass, self.entry, self.by_entry.values())


def find_printer(hass: HomeAssistant, device_id: str) -> Printer:
    """Return the printer that a device stands for. Raises Refused."""
    entries: list[BambuControlEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise Refused(notice("not_set_up"))
    printer = entries[0].runtime_data.by_entry.get(entry_id_for_device(hass, device_id) or "")
    if printer is None:
        raise Refused(notice("unknown_printer"))
    return printer
