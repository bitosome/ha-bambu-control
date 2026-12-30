"""The only module that touches the Bambu Lab integration (`bambu_lab`).

It uses that integration's private objects, because there is no public way to its connection. Three rules
keep that safe:

- Everything is looked up again on every call. A reload of `bambu_lab` replaces all of its objects.
- Whatever is missing or has another type than expected counts as "untested version": no crash, no command.
- The options of a `bambu_lab` entry hold the access code. They are never read here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
import itertools
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import quote

from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.loader import IntegrationNotLoaded, async_get_loaded_integration

from . import decode
from .models import (
    EXTERNAL_UNIT,
    LEFT,
    RIGHT,
    SIDE,
    SIDES,
    Notice,
    Nozzle,
    PrinterState,
    Refused,
    Rejected,
    Side,
    Slot,
    Tray,
)

_LOGGER = logging.getLogger(__name__)

BAMBU_LAB = "bambu_lab"
TESTED_BAMBU_LAB: frozenset[str] = frozenset({"3.0.2"})
NOT_A_PRINTER = ("makerworld", "filament_inventory")

# bambu_lab's own watchdog reports the printer offline after 60 s without a message, but it does not run
# for a printer whose address is unknown.
SILENCE = 90.0
# A dead connection does not show for that long. A command needs a printer that was heard just now.
QUIET = 10.0
ANSWER_LIMIT = 5.0
FULL_STATUS_AGAIN = 60.0
CONNECTING = 0.1

# Bambu Studio numbers its commands from 20000 and treats those answers as its own.
LAST_SEQUENCE_ID = 19999
_sequence = itertools.count()

FEEDS: dict[str | None, frozenset[Side]] = {
    "left": frozenset({LEFT}),
    "right": frozenset({RIGHT}),
    "track_switch": frozenset(SIDES),
}


class LinkStatus(StrEnum):
    """Whether commands can be sent. The values are the states of the `control` sensor."""

    READY = "ready"
    STARTING = "starting"
    OFFLINE = "offline"
    SIGNING_REQUIRED = "signing_required"
    UNTESTED_VERSION = "untested_version"
    UNAVAILABLE_INTEGRATION = "unavailable_integration"


NOT_READY = {
    LinkStatus.STARTING: "The printer's data is not complete yet. Try again in a moment.",
    LinkStatus.OFFLINE: "The printer is offline.",
    LinkStatus.SIGNING_REQUIRED: "The printer only accepts signed commands. Turn on its Developer LAN mode.",
    LinkStatus.UNTESTED_VERSION: "The installed Bambu Lab integration was not tested with Bambu Control.",
    LinkStatus.UNAVAILABLE_INTEGRATION: "The Bambu Lab integration is not loaded.",
}


@dataclass(frozen=True, slots=True)
class Reply:
    """The printer's own answer to one command."""

    command: str
    result: str | None
    reason: str | None
    err_code: int | None
    data: dict[str, Any]


def printer_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return the printers of bambu_lab, loaded or not."""
    return [entry for entry in hass.config_entries.async_entries(BAMBU_LAB) if _is_printer(entry)]


def _is_printer(entry: ConfigEntry | None) -> bool:
    return (
        entry is not None
        and entry.domain == BAMBU_LAB
        and bool(entry.data.get("serial"))
        and entry.data.get("entry_type") not in NOT_A_PRINTER
    )


def printer_device(hass: HomeAssistant, entry_id: str) -> dr.DeviceEntry | None:
    """Return the printer's own device."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if not _is_printer(entry):
        return None
    identifier = (BAMBU_LAB, entry.data["serial"])
    return dr.async_get(hass).async_get_device_by_identifier(identifier, entry_id)


def printer_serial(entry: ConfigEntry) -> str:
    """Return the serial number of a printer entry."""
    return str(entry.data["serial"])


def entry_id_for_device(hass: HomeAssistant, device_id: str) -> str | None:
    """Return the entry of a printer device; None for an AMS, a spool or anything else."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None or (entry_id := device.config_entry_id) is None:
        return None
    printer = printer_device(hass, entry_id)
    return entry_id if printer is not None and printer.id == device_id else None


class _Tap:
    """Listens in on the MQTT connection of bambu_lab, in place of its `on_message`.

    paho has room for one `on_message`, and bambu_lab goes blind when a filtered callback takes a message
    away. So this object takes that place and always passes the message on. It is called on the MQTT
    thread: nothing in it may raise, and everything for Home Assistant goes through the event loop.
    """

    def __init__(self, link: PrinterLink, client: Any, mqtt: Any) -> None:
        self.link = link
        self.client = client
        self.mqtt = mqtt
        current = mqtt.on_message
        self.original = current.original if isinstance(current, _Tap) else current
        self.status: dict[str, Any] = {}  # see decode.kept
        self.full = False  # a full status has arrived over the present connection
        self.heard = link.hass.loop.time()
        self.asked: float | None = None
        self.behind = False
        mqtt.on_message = self

    def remove(self) -> None:
        """Give bambu_lab its callback back, unless the connection is gone or someone else took over."""
        if self.mqtt.on_message is self:
            self.mqtt.on_message = self.original

    def __call__(self, mqtt: Any, userdata: Any, message: Any) -> None:
        """Take one message (MQTT thread)."""
        try:
            if not self.client._device_confirmed:
                # The first message after a new connection: what was known before may be outdated.
                # bambu_lab has just asked for everything.
                self.full = False
                self.asked = self.link.hass.loop.time()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not check the connection", exc_info=True)
        before = self.status, self.full
        everything = False
        try:  # before bambu_lab, which may ask the cloud for half a minute when a job begins
            everything = self._read(json.loads(message.payload))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Unreadable message from the printer", exc_info=True)
        self.behind = True
        try:
            self.original(mqtt, userdata, message)
        except Exception:
            _LOGGER.exception("bambu_lab failed on a message of the printer")
        finally:
            self.behind = False
        try:
            self.full = self.full or everything  # not earlier: trays and temperatures come from bambu_lab
            if (self.status, self.full) != before:
                self._hop(self.link._updated)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Could not pass on a change of the printer", exc_info=True)

    def _read(self, data: dict[str, Any]) -> bool:
        """Remember what matters. Returns True for a full status."""
        self.heard = self.link.hass.loop.time()
        everything = False
        for body in data.values():
            if not isinstance(body, dict) or "command" not in body:
                continue
            if body["command"] == "push_status":
                everything = self._read_status(body)
            elif "sequence_id" in body:
                self._keep_text(decode.number(body.get("err_code")))
                self._hop(self.link._answered, body)
        return everything

    def _read_status(self, status: dict[str, Any]) -> bool:
        before = self.status
        everything = status.get("msg", 0) == 0
        now = decode.kept(status) if everything else decode.merge(before, decode.kept(status))
        self._keep_text(decode.number(now.get("print_error")))  # before anyone sees the error
        self.status = now
        if self.status != before or not self.full:
            self._hop(self.link._updated)
        return everything

    def _hop(self, target: Callable[..., None], *args: Any) -> None:
        self.link.hass.loop.call_soon_threadsafe(target, *args)

    def _keep_text(self, code: int | None) -> None:
        """Look up the text of an error. That reads a file, which is allowed here and not on the event loop."""
        if not code or code in self.link._texts:
            return
        try:
            from custom_components.bambu_lab.pybambu.utils import get_print_error_text

            text = get_print_error_text(
                decode.error_code(code), self.client.get_device().info.device_type, self.client.user_language
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("No text for error %s", decode.error_code(code), exc_info=True)
            text = None
        self.link._texts[code] = None if text in (None, "", "unknown") else str(text)


class PrinterLink:
    """One printer of bambu_lab: its live state, and a way to send it one command at a time."""

    def __init__(self, hass: HomeAssistant, entry_id: str, *, allow_untested: bool = False) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self._allow_untested = allow_untested
        self._tap: _Tap | None = None
        self._texts: dict[int, str | None] = {}
        self._listeners: list[Callable[[], None]] = []
        self._waiting: dict[tuple[str, str], asyncio.Future[dict[str, Any]]] = {}
        self._remove_signal: Callable[[], None] | None = None
        self._remove_updates: Callable[[], None] | None = None
        self._retry: asyncio.TimerHandle | None = None
        self._logged: str | None = None

    # Life with bambu_lab

    async def async_start(self) -> None:
        """Follow the bambu_lab entry until `stop`, through all its reloads."""
        self._remove_signal = async_dispatcher_connect(
            self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._entry_changed
        )
        self._attach()

    @callback
    def stop(self) -> None:
        """Let go of everything."""
        if self._remove_signal is not None:
            self._remove_signal()
            self._remove_signal = None
        self._detach()
        self._listeners.clear()

    @callback
    def _entry_changed(self, _change: Any, entry: ConfigEntry) -> None:
        if entry.entry_id != self.entry_id:
            return
        if self._coordinator() is None:
            self._detach()
        else:
            self._attach()
        self._notify()

    @callback
    def _attach(self) -> None:
        """Listen to the coordinator and the connection that bambu_lab uses now."""
        self._cancel_retry()
        if (coordinator := self._coordinator()) is None:
            return
        try:
            if self._remove_updates is None:
                self._remove_updates = coordinator.async_add_listener(self._updated)
            client = coordinator.client
            mqtt = client.client
            if mqtt is None:  # bambu_lab connects right after its entry is loaded
                self._retry = self.hass.loop.call_later(CONNECTING, self._attach)
            elif self._tap is None or self._tap.mqtt is not mqtt or mqtt.on_message is not self._tap:
                self._tap = _Tap(self, client, mqtt)
                if coordinator.get_model().push_all_data is None:
                    self._tap.asked = self._tap.heard  # bambu_lab asks when it connects
            self._ask_for_full_status()
        except (AttributeError, TypeError) as err:
            self._log_once(err)

    def _cancel_retry(self) -> None:
        if self._retry is not None:
            self._retry.cancel()
            self._retry = None

    @callback
    def _detach(self) -> None:
        self._cancel_retry()
        if self._remove_updates is not None:
            self._remove_updates()
            self._remove_updates = None
        if self._tap is not None:
            self._tap.remove()
            self._tap = None

    def _ask_for_full_status(self) -> None:
        """Ask the printer for its whole status when only parts of it were seen. This is not a command."""
        tap, now = self._tap, self.hass.loop.time()
        if tap is None or tap.full or (tap.asked is not None and now - tap.asked < FULL_STATUS_AGAIN):
            return
        if tap.client.connected:
            tap.asked = now
            tap.client.publish({"pushing": {"sequence_id": "0", "command": "pushall"}})

    @callback
    def _updated(self) -> None:
        """Something changed: called by bambu_lab's coordinator and by the tap."""
        if self._remove_updates is None:
            return  # a late message of a connection that is gone
        self._attach()
        self._notify()

    @callback
    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    @callback
    def listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call back on every change of the printer, the connection or bambu_lab itself."""
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    # Reading

    @property
    def behind(self) -> bool:
        """Return True while bambu_lab holds a message: the printer may have said more since."""
        return self._tap is not None and self._tap.behind

    @property
    def _loaded(self) -> bool:
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        return _is_printer(entry) and entry.state is ConfigEntryState.LOADED

    def _coordinator(self) -> Any | None:
        """Return the live coordinator. Look it up each time, never keep it."""
        coordinators = self.hass.data.get(BAMBU_LAB)
        return coordinators.get(self.entry_id) if self._loaded and isinstance(coordinators, dict) else None

    @property
    def bambu_lab_version(self) -> str | None:
        """Return the version of the running bambu_lab."""
        try:
            return str(async_get_loaded_integration(self.hass, BAMBU_LAB).version)
        except IntegrationNotLoaded:
            return None

    @property
    def status(self) -> LinkStatus:
        """Return whether commands can be sent right now."""
        return self._look()[0]

    def snapshot(self) -> PrinterState:
        """Return the printer's state at this moment."""
        status, state = self._look()
        if state is None:
            raise _not_ready(status)
        return state

    def _look(self) -> tuple[LinkStatus, PrinterState | None]:
        """Return the status and, only when it is READY, the state."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is not None and entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
            return LinkStatus.STARTING, None
        if not self._loaded:
            return LinkStatus.UNAVAILABLE_INTEGRATION, None
        if not self._allow_untested and self.bambu_lab_version not in TESTED_BAMBU_LAB:
            return LinkStatus.UNTESTED_VERSION, None
        try:
            if (coordinator := self._coordinator()) is None:
                raise LookupError("no coordinator in its usual place")
            status = self._connection(coordinator)
            state = self._state(coordinator.get_model()) if status is LinkStatus.READY else None
        except (AttributeError, LookupError, TypeError, ValueError) as err:
            self._log_once(err)
            return LinkStatus.UNTESTED_VERSION, None
        return status, state

    def _connection(self, coordinator: Any) -> LinkStatus:
        client, model, tap = coordinator.client, coordinator.get_model(), self._tap
        # Used later; looked up here so that a missing one shows before a command is sent.
        _ = (
            client.publish,
            client.ftp_enabled,
            coordinator.async_add_listener,
            coordinator.get_file_cache_directory,
            model.push_all_data,
            model.print_job.async_ftp_file_check,
            model.print_job.async_ftp_upload_file,
        )
        if client.client is None:
            return LinkStatus.STARTING
        _ = client.client.on_message
        if not client.connected:
            return LinkStatus.OFFLINE
        if not client._device_confirmed:  # connected, but not one message yet
            return LinkStatus.STARTING
        if not model.info.online or (tap and self.hass.loop.time() - tap.heard > SILENCE):
            return LinkStatus.OFFLINE
        if not model.has_full_printer_data or tap is None or tap.mqtt is not client.client or not tap.full:
            return LinkStatus.STARTING
        if model.print_fun.mqtt_signature_required:
            return LinkStatus.SIGNING_REQUIRED
        return LinkStatus.READY

    def _state(self, model: Any) -> PrinterState:
        raw = self._tap.status
        gcode_state = str(raw.get("gcode_state") or "unknown").upper()
        extruders = decode.parts(raw, "extruder")
        head = decode.extruder_state(raw)
        temperature = model.temperature
        return PrinterState(
            serial=model.info.serial,
            model=str(model.info.device_type),
            gcode_state=gcode_state,
            print_error=decode.number(raw.get("print_error")) or 0,
            fdm=decode.fdm(raw),
            job_blocks_resume=decode.job_blocks_resume(raw),
            active_nozzle=SIDE.get(head.active),
            switching=head.switching,
            filament_moving=decode.filament_moving(raw),
            calibrating=decode.calibrating(raw, gcode_state in PrinterState.IDLE),
            door_open=decode.door_open(raw),
            storage_ok=decode.storage_ok(raw),
            subtask_name=raw.get("subtask_name") or None,
            subtask_id=str(raw.get("subtask_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            job_id=str(raw.get("job_id") or "0"),
            gcode_file=str(raw.get("gcode_file") or ""),
            mapping=decode.mapping(raw),
            bed_temperature=decode.number(temperature.bed_temp),
            bed_target=decode.number(temperature.target_bed_temp),
            chamber_temperature=decode.number(temperature.chamber_temp),
            chamber_target=decode.number(temperature.target_chamber_temp),
            nozzles={
                SIDE[ident]: self._nozzle(ident, extruder, decode.parts(raw, "nozzle"), temperature)
                for ident, extruder in extruders.items()
            },
            trays=self._trays(model, two_nozzles=len(extruders) > 1),
            features=decode.features(raw),
            moving_nozzle=SIDE.get(head.loading),
            chamber_cooling=decode.chamber_cooling(raw),
            updating=decode.updating(raw),
            ams_setting_up=decode.ams_setting_up(raw),
        )

    @staticmethod
    def _nozzle(ident: int, extruder: dict[str, Any], nozzles: dict[int, dict], temperature: Any) -> Nozzle:
        nozzle = {} if decode.nozzle_installed(extruder) is False else nozzles.get(ident, {})
        return Nozzle(
            side=SIDE[ident],
            diameter=decode.nozzle_diameter(nozzle),
            flow=decode.nozzle_flow(nozzle),
            temperature=decode.number(temperature.nozzle_temps[ident]),
            target=decode.number(temperature.target_nozzle_temps[ident]),
            has_filament=decode.has_filament(extruder),
            loaded=decode.loaded_slot(extruder),
            installed=decode.nozzle_installed(extruder),
        )

    def _trays(self, model: Any, *, two_nozzles: bool) -> tuple[Tray, ...]:
        registry = er.async_get(self.hass)
        printer = f"{model.info.device_type}_{model.info.serial}"

        def tray(slot: Slot, unique_id: str, source: Any, nozzles: frozenset[Side], **known: Any) -> Tray:
            return Tray(
                slot=slot,
                entity_id=registry.async_get_entity_id("sensor", BAMBU_LAB, f"{printer}_{unique_id}"),
                nozzles=nozzles,
                type=decode.material(source.type),
                name=decode.material(source.name),
                color=decode.color(source.color),
                remain=_remain(source),
                temp_min=decode.number(source.nozzle_temp_min) or None,
                temp_max=decode.number(source.nozzle_temp_max) or None,
                **known,
            )

        # A copy: the MQTT thread adds a unit when one is connected.
        found = [
            tray(
                Slot(unit, index),
                f"AMS_{ams.serial}_tray_{index + 1}",
                source,
                FEEDS.get(ams.connected_nozzle, frozenset()),
                filled=not source.empty and source.exists is not False,
                drying=ams.is_drying is True,
            )
            for unit, ams in sorted(list(model.ams.data.items()))
            for index, source in enumerate(ams.tray)
        ]
        # The names cross over: "ExternalSpool" is the left holder (index 1) where there are two.
        holders = {LEFT: (1, ""), RIGHT: (0, "2")} if two_nozzles else {RIGHT: (0, "")}
        trays = (
            *found,
            *(
                tray(
                    Slot(EXTERNAL_UNIT[side], 0),
                    f"ExternalSpool{suffix}_external_spool",
                    model.external_spool[index],
                    frozenset({side}),
                    filled=None,
                )
                for side, (index, suffix) in holders.items()
            ),
        )
        if not any(tray.entity_id for tray in trays) and self._has_sensors(registry):
            raise LookupError("no tray has an entity")
        return trays

    def _has_sensors(self, registry: er.EntityRegistry) -> bool:
        """Return True once bambu_lab has added the printer's own sensors. Those of the trays come before them."""
        device = printer_device(self.hass, self.entry_id)
        return device is not None and any(
            entity.domain == "sensor" and entity.platform == BAMBU_LAB
            for entity in er.async_entries_for_device(registry, device.id, include_disabled_entities=True)
        )

    def error_text(self, code: int) -> str | None:
        """Return bambu_lab's text for an error the printer has reported."""
        return self._texts.get(code)

    def _log_once(self, err: Exception) -> None:
        if (text := f"{type(err).__name__}: {err}") != self._logged:
            self._logged = text
            _LOGGER.warning("bambu_lab %s does not look as expected: %s", self.bambu_lab_version, text)

    # Sending

    async def make_sure(self, *, caught_up: bool = False) -> None:
        """Ask a quiet printer for its version, which changes nothing. Raises Refused when it does not answer.

        What it said in the meantime arrives before its answer. So this goes before the look at its state.
        `caught_up`: ask too while bambu_lab holds a message, for the temperatures in it are not known yet.
        """
        self.snapshot()  # raises unless the link is ready
        tap, heard = self._tap, self._tap.heard
        if self.hass.loop.time() - heard < QUIET and not (caught_up and self.behind):
            return
        reply = await self.send({"command": "get_version"}, section="info", reply_timeout=ANSWER_LIMIT)
        if reply is None and self._tap is tap and tap.heard == heard:
            raise _not_ready(LinkStatus.OFFLINE)

    async def send(
        self, message: dict[str, Any], *, section: str = "print", reply_timeout: float = 10.0
    ) -> Reply | None:
        """Send one command, exactly once, and return the printer's answer.

        Raises Refused when nothing was sent, Rejected when the printer said no. None means that it did not
        answer in time: the command may still have worked, so look at the status and never send again.
        """
        self.snapshot()  # raises unless the link is ready
        command = message["command"]
        sequence_id = str(next(_sequence) % LAST_SEQUENCE_ID + 1)
        answer: asyncio.Future[dict[str, Any]] = self.hass.loop.create_future()
        self._waiting[command, sequence_id] = answer
        try:
            self._publish({section: {**message, "sequence_id": sequence_id}})
            async with asyncio.timeout(reply_timeout):
                data = await answer
        except TimeoutError:
            return None
        finally:
            del self._waiting[command, sequence_id]
        reply = Reply(
            command=command,
            result=_text(data.get("result")),
            reason=_text(data.get("reason")),
            err_code=decode.number(data.get("err_code")) or None,
            data=data,
        )
        if (reply.result or "").lower().startswith("fail") or reply.err_code:
            raise self._rejected(reply)
        return reply

    def _publish(self, payload: dict[str, Any]) -> None:
        """Hand a message to bambu_lab's connection. paho drops it, and does not keep it, when offline."""
        try:
            handed_over = self._coordinator().client.publish(payload)
        except Exception as err:
            _LOGGER.warning("bambu_lab could not send a command: %r", err)
            raise _not_ready(LinkStatus.OFFLINE) from err
        if handed_over is not True:
            raise _not_ready(LinkStatus.OFFLINE)

    def _rejected(self, reply: Reply) -> Rejected:
        values = {"command": reply.command, "reason": reply.reason}
        why = reply.reason
        if errno := decode.number(reply.data.get("errno")):
            values["errno"] = errno
        if reply.err_code:
            values["code"] = decode.error_code(reply.err_code)
            why = self.error_text(reply.err_code) or why or f"error {values['code']}"
        return Rejected(
            Notice("printer_refused", f"The printer refused the command: {why or 'no reason given'}", values)
        )

    @callback
    def _answered(self, data: dict[str, Any]) -> None:
        """Give an answer to the command it belongs to. Other programs' commands are answered here too."""
        answer = self._waiting.get((str(data["command"]), str(data["sequence_id"])))
        if answer is not None and not answer.done():
            answer.set_result(data)
        self._notify()

    async def wait_for(self, predicate: Callable[[PrinterState], bool], timeout: float) -> bool:
        """Wait until the printer's status shows something. Keeps waiting while the printer is offline."""
        changed = asyncio.Event()
        remove = self.listen(changed.set)
        try:
            async with asyncio.timeout(timeout):
                while True:
                    changed.clear()
                    status, state = self._look()
                    if status is LinkStatus.READY and predicate(state):
                        return True
                    await changed.wait()
        except TimeoutError:
            return False
        finally:
            remove()

    # Files

    async def file_on_printer(self, remote: str, size: int) -> bool:
        """Return True when the printer's storage holds this file with exactly this size."""
        coordinator = self._require_coordinator()
        if not coordinator.client.ftp_enabled:
            return False
        job = coordinator.get_model().print_job
        return await job.async_ftp_file_check(remote, int(size)) is True

    async def upload(self, local: Path, remote: str, progress: Callable[[int], None]) -> bool:
        """Copy a file to the printer's storage. `progress` gets each new percentage, on the event loop."""
        coordinator = self._require_coordinator()
        if not coordinator.client.ftp_enabled:
            return False
        job = coordinator.get_model().print_job
        last = -1
        running = True

        @callback
        def report(percent: int) -> None:
            if running:  # a cancelled upload goes on in its thread
                progress(percent)

        def sent_part(part: dict[str, Any]) -> None:  # in the worker thread, every 8 kB
            nonlocal last
            percent = min(100, part["bytes_sent"] * 100 // max(1, part["total"]))
            if percent > last:
                last = percent
                self.hass.loop.call_soon_threadsafe(report, percent)

        try:
            return await job.async_ftp_upload_file(str(local), remote, sent_part) is True
        finally:
            running = False

    async def async_prints_root(self) -> Path:
        """Return the folder in which bambu_lab keeps the printed files."""
        return await self._folder("prints")

    async def async_timelapse_root(self) -> Path:
        """Return the folder in which bambu_lab keeps the timelapse videos."""
        return await self._folder("timelapse")

    async def _folder(self, name: str) -> Path:
        find = self._require_coordinator().get_file_cache_directory  # creates the folder: not on the loop
        return Path(await self.hass.async_add_executor_job(find)) / name

    def media_path(self, folder: str, relative: str) -> str:
        """Return bambu_lab's address of a cached file. It still has to be signed."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        serial = entry.data["serial"] if _is_printer(entry) else ""
        return f"/api/bambu_lab/file_cache/{quote(serial, safe='')}/{quote(f'{folder}/{relative}')}"

    def _require_coordinator(self) -> Any:
        if (coordinator := self._coordinator()) is None:
            raise _not_ready(self.status)
        return coordinator


def _not_ready(status: LinkStatus) -> Refused:
    return Refused(Notice("not_ready", NOT_READY[status], {"status": status.value}))


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def _remain(source: Any) -> int | None:
    """Return the filament left in percent. Without a tag the printer reports -1 or a meaningless 0."""
    remain = decode.number(source.remain)
    if remain is None or remain < 0 or (remain == 0 and not str(source.tag_uid or "").strip("0")):
        return None
    return min(remain, 100)
