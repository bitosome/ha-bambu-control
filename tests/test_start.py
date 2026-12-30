"""Starting a print, called like the card does, against the simulated H2D."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
from pathlib import Path
import threading
from types import SimpleNamespace

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import CoreState, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
import pytest

from custom_components.bambu_control import start
from custom_components.bambu_control.const import DOMAIN
from custom_components.bambu_control.models import LEFT, RIGHT, Slot
from custom_components.bambu_control.printer import LOOK_AGAIN
from tests.conftest import unload, wait_until
from tests.fake_printer import FakePrinter, no_spool, spool
from tests.print_files import Filament, SlicedPlate, save_print
from tests.test_services import (  # noqa: F401 - `call` is a fixture
    BUSY_HEAD,
    CALIBRATING,
    LASER,
    LOADING,
    PAUSED,
    PREPARING,
    RUNNING,
    SETTING_UP,
    SWITCHING,
    UNKNOWN,
    UPDATING,
    all_of,
    call,
    dry,
    failed,
    refused,
    sent,
    tray,
)
from tests.test_setup import sensor

ENDED = ("started", "failed", "unconfirmed", "cancelled")
NAME = "Box_Lid"
# Two of the project's four filaments: white PLA for the left nozzle, black PETG for the right one.
TWO_NOZZLES = SlicedPlate(
    index=2, filaments=[Filament(1, "PLA", "#FFFFFF", nozzle=1), Filament(3, "PETG", "#000000")], project_filaments=4
)
ONE = SlicedPlate()  # black PETG for the right nozzle: AMS 2 tray 3


class Starter:
    """A saved print, the chosen trays and everything the sensor has shown."""

    def __init__(self, hass, call, control, printer: FakePrinter, root: Path) -> None:
        self.hass = hass
        self.call = call
        self.control = control
        self.printer = printer
        self.root = root
        self.shown: list[tuple[str, dict]] = []
        entity_id = sensor(hass, "print_start").entity_id

        @callback
        def note(event) -> None:
            if event.data["entity_id"] == entity_id and event.data["new_state"]:
                self.shown.append((event.data["new_state"].state, dict(event.data["new_state"].attributes)))

        self.forget = hass.bus.async_listen(EVENT_STATE_CHANGED, note)

    def save(self, plate: SlicedPlate = ONE, *, padding: int = 0, name: str = NAME) -> Path:
        """Save a print. `padding` makes it so many bytes longer, to have an upload of several parts."""
        extra = {"Metadata/padding.bin": os.urandom(padding)} if padding else None
        self.file = save_print(self.root, name, [plate], replace=extra)
        self.path = f"cache/{self.file.name}"
        self.data = {
            "path": self.path,
            "plate": plate.index,
            "trays": {"1": tray(self.control, 1, 2)},
            "plate_is_empty": True,
        }
        return self.file

    def on_stick(self, *, old_name: bool = False) -> None:
        """Lay the file on the printer's USB stick, under our name or as the slicer calls it."""
        name = self.file.name.split("-", 1)[1] if old_name else self.file.name
        self.printer.storage.put(f"cache/{name}", self.file.read_bytes())

    async def begin(self, **changes) -> str:
        response = await self.call("start_print", **{**self.data, **changes})
        assert set(response) == {"start_id"}
        return response["start_id"]

    @property
    def job(self) -> start.StartJob:
        return self.control.start

    async def reach(self, *states: str) -> None:
        await wait_until(lambda: self.job.state in states)

    async def end(self, clock=None) -> tuple[str, str | None]:
        """Wait for the end and return its state and code. With a clock, minutes pass at once."""
        for _ in range(3000):
            if self.job.state in ENDED:
                break
            await clock.advance(0.5) if clock else None
            await asyncio.sleep(0.001 if clock else 0.002)
        assert self.job.state in ENDED
        # Whatever the end was, the printer is free for the next command.
        await wait_until(lambda: not self.control.busy)
        assert self.job.active is False
        shown = sensor(self.hass, "print_start")
        assert shown.state == self.job.state
        assert shown.attributes["message"] == self.job.attributes["message"]
        return self.job.state, self.job.attributes["code"]

    @property
    def states(self) -> list[str]:
        """The states of the sensor, each once per change."""
        names = [state for state, _ in self.shown]
        return [name for n, name in enumerate(names) if n == 0 or names[n - 1] != name]

    @property
    def starts(self) -> list[dict]:
        return self.printer.commands("project_file")


@pytest.fixture
async def starter(hass, call, control, printer):  # noqa: F811
    starter = Starter(hass, call, control, printer, await control.link.async_prints_root())
    starter.save()
    yield starter
    starter.forget()
    printer.storage.go_on()
    if (upload := starter.job._upload) is not None:
        await asyncio.wait([upload])


# The good way


async def test_the_file_is_already_on_the_printer(hass, starter, printer, control) -> None:
    starter.save(TWO_NOZZLES)
    starter.on_stick()
    trays = {"1": tray(control, 0, 0), "3": tray(control, 1, 2)}
    start_id = await starter.begin(trays=trays, bed_leveling="on", flow_calibration="off", timelapse=True)
    assert await starter.end() == ("started", None)

    name = starter.file.name.removesuffix(".gcode.3mf")
    (message,) = [message for message in sent(printer) if "print" in message]
    assert message.keys() == {"print"}
    assert message["print"].pop("sequence_id").isdigit()
    assert message == {
        "print": {
            "command": "project_file",
            "param": "Metadata/plate_2.gcode",
            "url": f"file:///media/usb0/cache/{starter.file.name}",
            "file": starter.file.name,
            "subtask_name": name,
            "md5": "from_sd_card",
            "project_id": "0",
            "profile_id": "0",
            "task_id": "0",
            "subtask_id": "0",
            "bed_type": "textured_plate",
            "timelapse": True,
            "bed_leveling": True,
            "auto_bed_leveling": 1,
            "flow_cali": False,
            "extrude_cali_flag": 0,
            "extrude_cali_manual_mode": 0,
            "nozzle_offset_cali": 2,
            "vibration_cali": False,
            "layer_inspect": True,
            "use_ams": True,
            "ams_mapping": [0, -1, 6, -1],
            "ams_mapping2": [
                {"ams_id": 0, "slot_id": 0},
                {"ams_id": 255, "slot_id": 255},
                {"ams_id": 1, "slot_id": 2},
                {"ams_id": 255, "slot_id": 255},
            ],
            "cfg": "0",
        }
    }
    assert not [line for line in printer.storage.log if line.startswith("STOR")]
    assert starter.states == ["checking", "starting", "started"]
    attributes = starter.shown[-1][1]
    assert attributes["changed_at"] is not None
    expected = {
        "start_id": start_id, "path": starter.path, "plate": 2, "title": NAME, "task_name": name, "progress": None,
        "code": None, "message": None,
    }  # fmt: skip
    assert {key: attributes[key] for key in expected} == expected
    assert {shown["start_id"] for _, shown in starter.shown} == {start_id}

    state = control.link.snapshot()
    assert (state.gcode_state, state.subtask_name, state.mapping) == ("RUNNING", name, (0, 65535, 258, 65535))
    assert (state.nozzles[LEFT].loaded, state.nozzles[RIGHT].loaded) == (Slot(0, 0), Slot(1, 2))
    await starter.call("set_temperatures", bed=65)
    await refused(printer, starter.begin(), "printer_busy")
    assert starter.job.state == "started"  # a start that never was does not take its place


async def test_the_file_has_the_name_of_the_slicer(starter, printer) -> None:
    starter.on_stick(old_name=True)
    await starter.begin()
    assert await starter.end() == ("started", None)
    (body,) = starter.starts
    assert body["url"] == f"file:///media/usb0/cache/{NAME}.gcode.3mf"
    assert (body["file"], body["subtask_name"]) == (f"{NAME}.gcode.3mf", NAME)
    assert (body["auto_bed_leveling"], body["extrude_cali_flag"], body["timelapse"]) == (2, 2, False)
    assert starter.job.attributes["task_name"] == NAME
    assert "uploading" not in starter.states


async def test_upload(starter, printer, clock) -> None:
    file = starter.save(padding=400_000)
    printer.storage.put(starter.path, b"half of it")  # an upload that broke off
    printer.storage.put(f"cache/{NAME}.gcode.3mf", b"another print of this name")
    printer.storage.hold(40)
    await starter.begin()
    await starter.reach("uploading")
    await wait_until(printer.storage.held.is_set)
    assert sensor(starter.hass, "print_start").attributes["progress"] == 0
    await clock.advance(2)
    assert starter.starts == []
    printer.storage.go_on()
    assert await starter.end() == ("started", None)
    assert printer.storage.files["/" + starter.path] == file.read_bytes()
    assert len(starter.starts) == 1
    assert starter.starts[0]["url"].endswith(starter.path)
    assert starter.states == ["checking", "uploading", "starting", "started"]
    progress = [shown["progress"] for state, shown in starter.shown if state == "uploading"]
    assert progress[0] == 0 and 40 <= progress[1] < 60
    assert starter.shown[-1][1]["progress"] is None


async def test_progress_is_shown_once_a_second(starter, clock) -> None:
    starter.job._show("uploading", start_id="1")
    shown = len(starter.shown)
    progress = starter.job._progress()
    for percent in range(100):
        clock.ahead += 0.05
        progress(percent)
    await starter.hass.async_block_till_done()
    assert 4 <= len(starter.shown) - shown <= 6
    starter.job._show("uploading", start_id="2")
    clock.ahead += 5
    progress(100)  # of the upload before
    assert starter.job.attributes["progress"] is None
    starter.job._show("cancelled")


async def test_external_spool(starter, printer, control) -> None:
    printer.set_tray(254, 0, spool("TPU", "FF0000FF", temperatures=(200, 250)))
    starter.save(SlicedPlate(filaments=[Filament(1, "TPU", "#FF0000", nozzle=1)]))
    starter.on_stick()
    await starter.begin(trays={"1": tray(control, 254)})
    await wait_until(lambda: control.state.mapping == (65024,))
    (body,) = starter.starts
    assert (body["use_ams"], body["ams_mapping"]) == (False, [-1])
    assert body["ams_mapping2"] == [{"ams_id": 254, "slot_id": 0}]
    assert body["extrude_cali_flag"] == 0
    assert body["nozzle_offset_cali"] == 0


# Refused at once: nothing is sent, and the sensor does not change

FLOW = SlicedPlate(filaments=[Filament(flow="High Flow")])
SIZE = SlicedPlate(filaments=[Filament(diameter="0.60")])
OTHER_MODEL = SlicedPlate(model="N2S")
ASA = SlicedPlate(filaments=[Filament(type="ASA")])
LEFT_BLACK = SlicedPlate(filaments=[Filament(nozzle=1)])
BLOCKS = [
    *((ONE, change, "printer_busy") for change in (RUNNING, PAUSED, PREPARING, CALIBRATING, all_of(CALIBRATING, PAUSED))),
    (ONE, UNKNOWN, "not_ready"),
    (ONE, LASER, "not_ready"),
    (ONE, UPDATING, "printer_busy"),
    *((ONE, change, "filament_moving") for change in (LOADING, BUSY_HEAD, SWITCHING, SETTING_UP)),
    (ONE, lambda p: p.report(print_error=0x0300404B), "printer_error"),
    (ONE, lambda p: p.set_storage(0), "no_storage"),
    (ONE, lambda p: p.set_storage(3), "no_storage"),
    (OTHER_MODEL, None, "other_printer_model"),
    (FLOW, None, "nozzle_flow"),
    (ONE, lambda p: p.set_nozzle(0, "HH01"), "nozzle_flow"),
    (SIZE, None, "nozzle_size"),
    (ONE, lambda p: p.set_nozzle(0, "HS01", 0.6), "nozzle_size"),
    (ONE, lambda p: p.set_nozzle(0, ""), "nozzle_unknown"),
    (SlicedPlate(maps=""), None, "nozzle_unknown"),
    (ASA, None, "no_tray"),
    (LEFT_BLACK, None, "no_tray"),  # the chosen tray feeds the right nozzle
    (ONE, lambda p: p.set_tray(1, 2, no_spool()), "no_tray"),
    (ONE, lambda p: p.set_tray(1, 2, spool("PLA", "000000FF")), "no_tray"),
    (ONE, dry(1), "no_tray"),
    (ONE, lambda p: p.require_signing(), "not_ready"),
]  # fmt: skip


@pytest.mark.parametrize(("plate", "change", "code"), BLOCKS, ids=[f"{n}-{code}" for n, (*_, code) in enumerate(BLOCKS)])
async def test_blocked(starter, printer, plate, change, code) -> None:
    starter.save(plate)
    starter.on_stick()
    if change:
        change(printer)
    await refused(printer, starter.begin(), code)
    assert (starter.job.state, starter.job.active, starter.shown) == ("idle", False, [])


async def test_wrong_choices(starter, printer, control, call) -> None:  # noqa: F811
    right = starter.data["trays"]["1"]
    for change, code in (
        ({"trays": {}}, "no_tray"),
        ({"trays": {"1": right, "2": right}}, "no_tray"),
        ({"trays": {"1": "sensor.somewhere_else"}}, "no_tray"),
        ({"trays": {"1": tray(control, 0, 3)}}, "no_tray"),  # PETG, but on the left
        ({"trays": {"1": tray(control, 1, 0)}}, "no_tray"),  # PLA
        ({"trays": {"1": tray(control, 1, 3)}}, "no_tray"),  # nobody said what it holds
        ({"plate": 2}, "file_missing"),
        ({"path": "cache/other.gcode.3mf"}, "file_missing"),
        ({"path": f"../prints/{starter.path}"}, "file_missing"),
        ({"path": str(starter.file)}, "file_missing"),
        ({"plate_is_empty": False}, "plate_not_confirmed"),
    ):
        await refused(printer, starter.begin(**change), code)
    starter.file.write_bytes(b"not a zip")
    await refused(printer, starter.begin(), "unreadable")
    await refused(printer, call("cancel_start", start_id="1"), "start_over")
    assert starter.shown == []


async def test_offline(starter, printer, hass, bambu_entry) -> None:
    printer.drop()
    await refused(printer, starter.begin(), "not_ready")
    printer.reconnect()
    await wait_until(lambda: starter.control.link.status == "ready")
    await hass.config_entries.async_unload(bambu_entry.entry_id)
    await refused(printer, starter.begin(), "not_ready")
    assert starter.shown == []


# Things change while the file is on its way


def replace_file(starter: Starter) -> None:
    """Another file of the same size."""
    data = starter.file.read_bytes()
    starter.file.write_bytes(data)
    os.utime(starter.file, (1, 1))


CHANGES: list[tuple[str, Callable[[Starter], object], str]] = [
    ("tray emptied", lambda s: s.printer.set_tray(1, 2, no_spool()), "no_tray"),
    ("other material", lambda s: s.printer.set_tray(1, 2, spool("PLA", "000000FF")), "no_tray"),
    ("other colour", lambda s: s.printer.set_tray(1, 2, spool("PETG", "FF0000FF")), "tray_changed"),
    ("tray dries", lambda s: s.printer.dry(1, 60), "no_tray"),
    ("printing", lambda s: s.printer.report(gcode_state="RUNNING"), "printer_busy"),
    ("update", lambda s: UPDATING(s.printer), "printer_busy"),
    ("AMS set up", lambda s: SETTING_UP(s.printer), "filament_moving"),
    ("paused", lambda s: s.printer.report(gcode_state="PAUSE"), "printer_busy"),
    ("another print has ended", lambda s: s.printer.report(gcode_state="FINISH", task_id="6201"), "printer_used"),
    ("filament moves", lambda s: s.printer.report(ams_status=0x0103), "filament_moving"),
    ("error", lambda s: s.printer.report(print_error=0x0300404B), "printer_error"),
    ("stick pulled out", lambda s: s.printer.set_storage(0), "no_storage"),
    ("other nozzle", lambda s: s.printer.set_nozzle(0, "HH01"), "nozzle_flow"),
    ("file replaced", replace_file, "file_changed"),
    ("file changed", lambda s: s.file.write_bytes(s.file.read_bytes() + b" "), "file_changed"),
    ("file broken", lambda s: s.file.write_bytes(b"broken"), "unreadable"),
    ("file deleted", lambda s: s.file.unlink(), "file_missing"),
    ("signing", lambda s: s.printer.require_signing(), "not_ready"),
]


@pytest.mark.parametrize(("change", "code"), [item[1:] for item in CHANGES], ids=[item[0] for item in CHANGES])
async def test_changed_during_the_upload(starter, printer, clock, change, code) -> None:
    printer.storage.hold(0)
    await starter.begin()
    await wait_until(printer.storage.held.is_set)
    change(starter)
    printer.storage.go_on()
    assert await starter.end(clock) == ("failed", code)
    assert starter.starts == []
    assert starter.states == ["checking", "uploading", "failed"]
    assert starter.job.attributes["message"]


@pytest.mark.parametrize("change", [lambda p: p.open_door(), dry(0)], ids=["door", "other AMS"])
async def test_a_warning_does_not_stop_the_start(starter, printer, change) -> None:
    printer.storage.hold(0)
    await starter.begin()
    await wait_until(printer.storage.held.is_set)
    change(printer)
    printer.storage.go_on()
    assert await starter.end() == ("started", None)


async def test_offline_during_the_upload(starter, printer, clock) -> None:
    printer.storage.hold(0)
    await starter.begin()
    await wait_until(printer.storage.held.is_set)
    printer.drop()
    printer.storage.go_on()  # this connection lives on
    assert await starter.end(clock) == ("failed", "not_ready")
    printer.reconnect()
    await wait_until(lambda: starter.control.link.status == "ready")
    await clock.advance(60)
    assert starter.starts == []


async def test_a_short_drop_during_the_upload(starter, printer) -> None:
    printer.storage.hold(0)
    await starter.begin()
    await wait_until(printer.storage.held.is_set)
    printer.drop()
    printer.storage.go_on()
    await wait_until(lambda: printer.storage.files.get("/" + starter.path))
    await asyncio.sleep(0.05)
    assert starter.starts == []
    printer.reconnect()
    assert await starter.end() == ("started", None)
    assert len(starter.starts) == 1


async def test_the_printer_falls_silent_before_the_command(starter, printer, clock) -> None:
    starter.on_stick()
    printer.silent = True
    printer.set(ams_status=0x0103)  # somebody loads filament there
    await clock.advance(80)
    assert starter.control.link.status == "ready"
    await starter.begin()
    assert await starter.end(clock) == ("failed", "not_ready")
    assert starter.starts == []


# The upload itself


@pytest.mark.parametrize("trouble", [{"fail_uploads": True}, {"reachable": False}])
async def test_the_upload_fails(starter, printer, trouble) -> None:
    for name, value in trouble.items():
        setattr(printer.storage, name, value)
    await starter.begin()
    assert await starter.end() == ("failed", "upload_failed")
    assert starter.starts == []


async def test_the_upload_takes_too_long(starter, printer, clock) -> None:
    printer.storage.hold(0)
    await starter.begin()
    await wait_until(printer.storage.held.is_set)
    await clock.advance(start.COPY_LIMIT - 5, step=5)
    assert starter.job.state == "uploading"
    assert await starter.end(clock) == ("failed", "upload_too_slow")
    assert "15 minutes" in starter.job.attributes["message"]
    printer.storage.go_on()
    await wait_until(starter.job._upload.done)
    assert starter.starts == []


async def test_a_new_start_waits_for_an_upload_that_was_given_up(starter, printer) -> None:
    printer.storage.hold(0)
    start_id = await starter.begin()
    await wait_until(printer.storage.held.is_set)
    await starter.call("cancel_start", start_id=start_id)
    assert await starter.begin() != start_id
    await asyncio.sleep(0.05)
    assert starter.job.state == "checking"
    printer.storage.go_on()
    assert await starter.end() == ("started", None)
    # The first upload has brought the file.
    assert len([line for line in printer.storage.log if line.startswith("STOR")]) == 1
    assert len(starter.starts) == 1


# Cancel


@pytest.fixture
def hold_checks(printer):
    """Let the look for the file on the printer stand still until the event is set."""
    go_on, size = threading.Event(), printer.storage.size

    def slow(path: str) -> int:
        go_on.wait(10)
        return size(path)

    printer.storage.size = slow
    yield go_on
    go_on.set()


async def test_cancel_while_checking(starter, printer, hold_checks) -> None:
    starter.on_stick()
    start_id = await starter.begin()
    assert starter.job.state == "checking"
    assert await starter.call("cancel_start", start_id=start_id) == {}
    assert await starter.end() == ("cancelled", None)
    hold_checks.set()
    await asyncio.sleep(0.05)
    assert (starter.starts, starter.states) == ([], ["checking", "cancelled"])
    await refused(printer, starter.call("cancel_start", start_id=start_id), "start_over")


async def test_cancel_during_the_upload(starter, printer) -> None:
    printer.storage.hold(0)
    start_id = await starter.begin()
    await wait_until(printer.storage.held.is_set)
    await refused(printer, starter.call("cancel_start", start_id="another"), "start_over")
    await starter.call("cancel_start", start_id=start_id)
    assert await starter.end() == ("cancelled", None)
    printer.storage.go_on()
    await wait_until(starter.job._upload.done)
    await asyncio.sleep(0.05)
    assert (starter.starts, starter.states) == ([], ["checking", "uploading", "cancelled"])


async def test_cancel_in_the_last_check(starter, control, monkeypatch) -> None:
    starter.on_stick()
    reached, go_on = threading.Event(), threading.Event()
    recheck = control.library.recheck

    def slow(root, file) -> None:
        reached.set()
        go_on.wait(10)
        recheck(root, file)

    monkeypatch.setattr(control.library, "recheck", slow)
    start_id = await starter.begin()
    await wait_until(reached.is_set)
    await refused(starter.printer, starter.call("set_temperatures", bed=50), "command_running")
    await starter.call("cancel_start", start_id=start_id)
    go_on.set()
    assert await starter.end() == ("cancelled", None)
    await asyncio.sleep(0.05)
    assert starter.starts == []


async def test_cancel_after_the_command_was_sent(starter, printer, clock) -> None:
    starter.on_stick()
    printer.no_reply.add("project_file")
    printer.pace = 0.05
    start_id = await starter.begin()
    await starter.reach("starting")
    assert len(starter.starts) == 1
    await refused(printer, starter.call("cancel_start", start_id=start_id), "start_sent")
    assert await starter.end(clock) == ("started", None)
    await refused(printer, starter.call("cancel_start", start_id=start_id), "start_over")
    assert printer.has_job


async def cancel_when(hass, control, state: str) -> None:
    """Let an automation cancel every start as soon as the sensor shows this state."""
    data = {"device_id": control.device.id, "start_id": "{{ trigger.to_state.attributes.start_id }}"}
    automation = {
        "triggers": [{"trigger": "state", "entity_id": sensor(hass, "print_start").entity_id, "to": state}],
        "actions": [{"action": f"{DOMAIN}.cancel_start", "data": data}],
    }
    assert await async_setup_component(hass, "automation", {"automation": automation})
    await hass.async_block_till_done()


@pytest.mark.parametrize("state", ["checking", "uploading"])
async def test_an_automation_cancels(hass, starter, printer, control, state) -> None:
    """It runs inside the write of the state, before the start goes on."""
    if state == "checking":
        starter.on_stick()
    await cancel_when(hass, control, state)
    await starter.begin()
    assert await starter.end() == ("cancelled", None)
    if starter.job._upload is not None:
        await asyncio.wait([starter.job._upload])
    await asyncio.sleep(0.05)
    assert starter.starts == []
    assert starter.states == ["checking", "cancelled"] if state == "checking" else ["checking", "uploading", "cancelled"]
    assert starter.job.state == "cancelled"


async def test_an_automation_cancels_the_second_start(hass, starter, printer, control) -> None:
    starter.on_stick()
    await starter.begin()
    assert await starter.end() == ("started", None)
    printer.finish()
    await cancel_when(hass, control, "checking")
    await starter.begin()
    assert await starter.end() == ("cancelled", None)
    await asyncio.sleep(0.05)
    assert len(starter.starts) == 1
    assert starter.job.state == "cancelled"


async def test_an_automation_is_too_late(hass, starter, printer, control, caplog) -> None:
    starter.on_stick()
    await cancel_when(hass, control, "starting")
    await starter.begin()
    assert await starter.end() == ("started", None)
    assert starter.states == ["checking", "starting", "started"]
    assert len(starter.starts) == 1
    assert "The printer already has this print" in caplog.text


# What the printer makes of it


async def test_the_printer_refuses(starter, printer) -> None:
    starter.on_stick()
    printer.refuse["project_file"] = {"reason": "I do not want to"}
    await starter.begin()
    assert await starter.end() == ("failed", "printer_refused")
    assert "I do not want to" in starter.job.attributes["message"]
    assert len(starter.starts) == 1


async def test_somebody_else_was_faster(starter, printer) -> None:
    """The printer has a job that its status did not show yet."""
    starter.on_stick()
    printer.refuse["project_file"] = {"reason": "", "err_code": 0x05004004}
    await starter.begin()
    assert await starter.end() == ("failed", "printer_refused")
    assert "0500_4004" not in starter.job.attributes["message"]  # there is a text for it


async def test_no_sign_at_all(starter, printer, clock) -> None:
    starter.on_stick()
    printer.no_reply.add("*")
    printer.no_effect.add("*")
    await starter.begin()
    assert await starter.end(clock) == ("unconfirmed", "not_confirmed")
    await clock.advance(300, step=5)
    assert len(starter.starts) == 1
    assert starter.job.state == "unconfirmed"


async def test_success_without_effect(starter, printer, clock) -> None:
    starter.on_stick()
    printer.no_effect.add("project_file")
    await starter.begin()
    assert await starter.end(clock) == ("unconfirmed", "not_confirmed")
    assert len(starter.starts) == 1


async def test_the_connection_breaks_after_the_command(starter, printer, clock) -> None:
    starter.on_stick()
    printer.no_effect.add("project_file")
    await starter.begin()
    await starter.reach("starting")
    printer.drop()
    assert await starter.end(clock) == ("unconfirmed", "not_confirmed")
    printer.reconnect()
    await wait_until(lambda: starter.control.link.status == "ready")
    assert len(starter.starts) == 1


async def test_the_message_is_not_handed_over(starter, printer) -> None:
    """The connection breaks in the last moment, and nobody has noticed yet."""
    starter.on_stick()
    (mqtt,) = printer.connections
    mqtt.publish = lambda *_args: SimpleNamespace(rc=4)
    await starter.begin()
    assert await starter.end() == ("failed", "not_ready")
    assert starter.states == ["checking", "starting", "failed"]
    del mqtt.publish
    assert starter.starts == []


@pytest.mark.parametrize("before", ["IDLE", "FAILED"])
async def test_the_printer_does_not_find_the_file(starter, printer, before) -> None:
    printer.report(gcode_state=before)
    starter.on_stick()
    begin = printer._on_project_file

    def without_the_file(body):
        printer.storage.files.clear()
        return begin(body)

    printer._on_project_file = without_the_file
    await starter.begin()
    assert await starter.end() == ("failed", "start_failed")
    message = starter.job.attributes["message"]
    assert message.startswith("The printer did not start the print: ") and message.endswith(".")
    assert "error 0" not in message  # there is a text for it
    assert len(starter.starts) == 1

    # The message stays and keeps the next start back, until it is taken away.
    printer._on_project_file = begin
    starter.on_stick()
    await refused(printer, starter.begin(), "printer_error")
    assert sensor(starter.hass, "printer_error").attributes["actions"] == [{"action": "dismiss", "at_printer": False}]
    await starter.call("answer_error", code="0500_4002", action="dismiss")
    await starter.begin()
    assert await starter.end() == ("started", None)


@pytest.mark.parametrize(("error", "words"), [(0, "no reason"), (0x0BADC0DE, "error 0BAD_C0DE")])
@pytest.mark.parametrize("before", ["FINISH", "FAILED"])
async def test_the_print_fails_at_once(starter, printer, clock, before, error, words) -> None:
    printer.report(gcode_state=before)
    starter.on_stick()

    def fails(_body):
        yield 1
        printer.set(gcode_state="FAILED", task_id="6300", print_error=error)

    printer._on_project_file = fails
    await starter.begin()
    assert await starter.end(clock) == ("failed", "start_failed")
    assert words in starter.job.attributes["message"]


async def test_an_old_failure_is_not_taken_for_a_new_one(starter, printer, clock) -> None:
    printer.report(gcode_state="FAILED")
    starter.on_stick()

    def slowly(body):
        yield 2000
        yield from FakePrinter._on_project_file(printer, body)

    printer._on_project_file = slowly
    await starter.begin()
    await starter.reach("starting")
    assert await starter.end() == ("started", None)


async def test_a_paused_print_has_begun(starter, printer) -> None:
    """The printer looks for the right plate and pauses. It has the job, and shows its question."""
    starter.on_stick()
    printer.fault = 0x05008051
    await starter.begin()
    assert await starter.end() == ("started", None)
    await wait_until(lambda: sensor(starter.hass, "printer_error").state == "0500_8051")


def reports(printer: FakePrinter, *mappings: list[int], every: float = 1) -> None:
    """Let the next print report these mappings, one after the other."""

    def steps(_body):
        printer.set(gcode_state="PREPARE", task_id="6300")
        for mapping in mappings:
            printer.set(mapping=mapping)
            yield every
        printer.set(gcode_state="RUNNING")

    printer._on_project_file = steps


async def test_the_printer_uses_other_trays(starter, printer, clock, caplog) -> None:
    starter.on_stick()
    reports(printer, [257])
    await starter.begin()
    assert await starter.end(clock) == ("failed", "wrong_trays")
    assert "Stop the print" in starter.job.attributes["message"]
    assert "other trays than chosen: (257,) instead of (258,)" in caplog.text
    # It is an alarm. Stopping the print is not ours to decide.
    assert [body["command"] for body in printer.commands()] == ["project_file"]
    assert printer.has_job


async def test_the_printer_does_not_say_which_trays_it_uses(starter, printer, clock) -> None:
    starter.on_stick()
    reports(printer, [])
    await starter.begin()
    assert await starter.end(clock) == ("unconfirmed", "trays_unknown")


async def test_the_trays_of_the_print_before_show_at_first(starter, printer) -> None:
    starter.on_stick()
    printer.report(mapping=[3])
    reports(printer, [3], [258], every=50)
    await starter.begin()
    assert await starter.end() == ("started", None)


async def test_the_print_before_used_the_chosen_tray_and_this_one_does_not(starter, printer, clock, caplog) -> None:
    starter.on_stick()
    printer.report(mapping=[258])
    reports(printer, [258], [257], every=50)
    await starter.begin()
    assert await starter.end(clock) == ("failed", "wrong_trays")
    assert "other trays than chosen: (257,) instead of (258,)" in caplog.text


async def test_the_printer_clears_the_right_trays_for_a_while(starter, printer, clock) -> None:
    starter.on_stick()
    printer.report(mapping=[258])
    reports(printer, [258], [65535], [258], every=12 / printer.pace)  # the second one shows when the watch ends
    await starter.begin()
    assert await starter.end(clock) == ("started", None)


@pytest.mark.parametrize("printer", [{"threaded": True}], indirect=True)
@pytest.mark.parametrize(
    ("mappings", "end"),
    [(([3], [258]), ("started", None)), (([3], [257]), ("failed", "wrong_trays"))],
    ids=["right", "wrong"],
)
async def test_the_trays_are_judged_when_bambu_lab_lets_the_next_message_through(
    starter, printer, clock, held, mappings, end
) -> None:
    starter.on_stick()
    printer.report(mapping=[3])
    reports(printer, *mappings)
    await starter.begin()
    await wait_until(lambda: starter.control.state.gcode_state == "PREPARE")
    await clock.advance(45)
    assert starter.job.state == "starting"
    held.set()
    assert await starter.end(clock) == end


@pytest.mark.parametrize("printer", [{"threaded": True}], indirect=True)
async def test_bambu_lab_never_lets_the_next_message_through(starter, printer, clock, held) -> None:
    starter.on_stick()
    printer.report(mapping=[3])
    reports(printer, [3], [258])
    await starter.begin()
    assert await starter.end(clock) == ("unconfirmed", "trays_unknown")


async def test_places_of_unused_filaments_do_not_matter() -> None:
    assert start._same_trays((0, 65535, 258, 65535), (0, 0, 258))
    assert not start._same_trays((0, 65535, 258), (0, 65535))
    assert not start._same_trays((0, 258), (258, 0))
    assert not start._same_trays((0,), None)


async def test_the_connection_breaks_before_the_trays_show(starter, printer, clock) -> None:
    starter.on_stick()
    reports(printer, [3], every=1e6)
    await starter.begin()
    await wait_until(lambda: starter.control.state.gcode_state == "PREPARE")
    printer.drop()
    assert await starter.end(clock) == ("unconfirmed", "not_confirmed")


async def test_the_connection_breaks_after_the_trays_show(starter, printer, clock) -> None:
    starter.on_stick()
    reports(printer, [258], every=1e6)
    await starter.begin()
    await wait_until(lambda: starter.control.state.gcode_state == "PREPARE")
    printer.drop()
    assert await starter.end(clock) == ("started", None)


# One at a time


async def test_two_starts_at_once(starter, printer) -> None:
    starter.on_stick()
    results = await asyncio.gather(starter.begin(), starter.begin(), return_exceptions=True)
    (error,) = [result for result in results if isinstance(result, HomeAssistantError)]
    assert error.translation_key == "start_in_progress"
    assert await starter.end() == ("started", None)
    assert len(starter.starts) == 1


async def test_a_second_start_during_the_upload(starter, printer) -> None:
    printer.storage.hold(0)
    start_id = await starter.begin()
    await wait_until(printer.storage.held.is_set)
    await refused(printer, starter.begin(), "start_in_progress")
    for name, data in (("select_nozzle", {"nozzle": "left"}), ("unload_filament", {"nozzle": "right"})):
        await refused(printer, starter.call(name, **data), "start_in_progress")
    await starter.call("set_temperatures", bed=60)
    printer.storage.go_on()
    assert await starter.end() == ("started", None)
    assert (starter.job.attributes["start_id"], len(starter.starts)) == (start_id, 1)


async def test_the_start_waits_for_a_temperature(starter, printer, clock) -> None:
    printer.storage.hold(0)
    await starter.begin()
    await wait_until(printer.storage.held.is_set)
    printer.no_effect.add("set_bed_temp")
    setting = asyncio.create_task(starter.call("set_temperatures", bed=60))
    await wait_until(lambda: starter.control.busy)
    printer.storage.go_on()
    await wait_until(starter.job._upload.done)
    await clock.advance(2)
    assert starter.starts == []
    assert await starter.end(clock) == ("started", None)
    await failed(clock, setting, "not_confirmed")


async def test_nothing_else_between_the_command_and_its_result(starter, printer) -> None:
    starter.on_stick()
    printer.pace = 0.05
    await starter.begin()
    await starter.reach("starting")
    await refused(printer, starter.call("set_temperatures", bed=60), "command_running")
    await refused(printer, starter.call("select_nozzle", nozzle="left"), "start_in_progress")
    assert starter.job.state == "starting"
    await starter.end()


async def test_again_after_a_failure(starter, printer) -> None:
    starter.on_stick()
    printer.refuse["project_file"] = {"reason": "no"}
    first = await starter.begin()
    assert await starter.end() == ("failed", "printer_refused")
    printer.refuse.clear()
    second = await starter.begin()
    assert starter.job.attributes["message"] is None
    assert await starter.end() == ("started", None)
    assert first != second


async def test_an_error_of_our_own(starter, printer, monkeypatch, caplog) -> None:
    starter.on_stick()

    def broken(*_args, **_options):
        raise KeyError("oops")

    with monkeypatch.context() as patch:
        patch.setattr(start, "start_message", broken)
        await starter.begin()
        assert await starter.end() == ("failed", "start_broken")
    assert starter.starts == []
    monkeypatch.setattr(start, "_same_trays", broken)
    await starter.begin()
    assert await starter.end() == ("unconfirmed", "not_confirmed")
    assert len(starter.starts) == 1
    assert caplog.text.count("The start of a print stopped") == 2


# Reloads, removals and restarts


async def _reload_bambu_lab(hass, control_entry, bambu_entry, printer) -> None:
    assert await hass.config_entries.async_reload(bambu_entry.entry_id)


async def _reload_us(hass, control_entry, bambu_entry, printer) -> None:
    assert await hass.config_entries.async_reload(control_entry.entry_id)


async def _remove_the_printer(hass, control_entry, bambu_entry, printer) -> None:
    await unload(hass, bambu_entry, printer)
    await hass.config_entries.async_remove(bambu_entry.entry_id)


ENDINGS = [_reload_bambu_lab, _reload_us, _remove_the_printer]


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("phase", ["checking", "uploading"])
async def test_the_ground_is_pulled_away_before_the_command(
    hass, starter, printer, control_entry, bambu_entry, hold_checks, ending, phase
) -> None:
    printer.storage.hold(0)
    if phase == "checking":
        starter.on_stick()
    else:
        hold_checks.set()
    await starter.begin()
    await starter.reach(phase)
    if phase == "uploading":
        await wait_until(printer.storage.held.is_set)
    job = starter.job
    await ending(hass, control_entry, bambu_entry, printer)
    assert (job.state, job.attributes["code"], job.active) == ("cancelled", "interrupted", False)
    hold_checks.set()
    printer.storage.go_on()
    await hass.async_block_till_done()
    await asyncio.sleep(0.1)
    assert starter.starts == []
    assert job.state == "cancelled"
    if ending is not _remove_the_printer:
        await wait_until(lambda: sensor(hass, "control").state == "ready")
        assert sensor(hass, "print_start").state == "cancelled"
        # And the next one works.
        await starter.begin()
        await wait_until(lambda: job.state in ENDED)
        assert job.state == "started"
        assert len(starter.starts) == 1


@pytest.mark.parametrize("ending", ENDINGS)
async def test_the_ground_is_pulled_away_after_the_command(
    hass, starter, printer, control_entry, bambu_entry, ending
) -> None:
    starter.on_stick()
    printer.pace = 0.05
    await starter.begin()
    await starter.reach("starting")
    job = starter.job
    await ending(hass, control_entry, bambu_entry, printer)
    assert (job.state, job.attributes["code"]) == ("unconfirmed", "not_confirmed")
    await asyncio.sleep(0.1)
    assert len(starter.starts) == 1
    if ending is not _remove_the_printer:
        await wait_until(lambda: sensor(hass, "control").state == "ready")
        assert sensor(hass, "print_start").state == "unconfirmed"


@pytest.mark.parametrize("ending", [_reload_bambu_lab, _reload_us])
@pytest.mark.parametrize("begins", [True, False])
async def test_no_second_start_while_the_first_may_still_begin(
    hass, starter, printer, control_entry, bambu_entry, clock, ending, begins
) -> None:
    """After a reload nobody follows the command any more, but the printer still has it."""

    def slowly(body):
        yield 1e6
        yield from FakePrinter._on_project_file(printer, body)

    starter.on_stick()
    printer._on_project_file = slowly
    await starter.begin()
    await starter.reach("starting")
    await ending(hass, control_entry, bambu_entry, printer)
    await wait_until(lambda: sensor(hass, "control").state == "ready")
    await refused(printer, starter.begin(), "start_in_progress")
    await refused(printer, starter.call("select_nozzle", nozzle="left"), "start_in_progress")
    assert starter.job.state == "unconfirmed"
    assert sensor(hass, "control").attributes["blocked"] == ["start_in_progress"]
    if begins:
        printer.report(gcode_state="PREPARE", task_id="6300")
        await wait_until(lambda: starter.job.printer.state.gcode_state == "PREPARE")
        assert starter.job.active is False
        await refused(printer, starter.begin(), "printer_busy")
        return
    await clock.advance(start.BEGIN_LIMIT)
    assert starter.job.active is False
    await clock.advance(LOOK_AGAIN.total_seconds() + 1)
    assert sensor(hass, "control").attributes["blocked"] == []  # by time alone: the card has no other sign
    del printer._on_project_file
    await starter.begin()
    assert await starter.end() == ("started", None)
    assert len(starter.starts) == 2


async def test_a_reload_while_the_request_is_checked(hass, starter, printer, bambu_entry, monkeypatch) -> None:
    starter.on_stick()
    go_on, find = threading.Event(), starter.control.library.find

    def slow(*args):
        go_on.wait(10)
        return find(*args)

    monkeypatch.setattr(starter.control.library, "find", slow)
    starting = asyncio.create_task(starter.begin())
    await wait_until(lambda: starter.job.active)
    await unload(hass, bambu_entry, printer)
    go_on.set()
    await refused(printer, starting, "not_ready")
    assert (starter.job.state, starter.job.active) == ("idle", False)


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_request_that_comes_to_nothing_leaves_no_trace(
    hass, starter, printer, control, monkeypatch, cancelled
) -> None:
    """Something changes while the file is read, so the control sensor shows a start that never comes."""
    go_on, find = threading.Event(), control.library.find

    def slow(*args):
        go_on.wait(10)
        return find(*args)

    monkeypatch.setattr(control.library, "find", slow)
    starting = asyncio.create_task(starter.begin(trays={"1": tray(control, 0, 0)}))
    await wait_until(lambda: starter.job.active)
    printer.open_door()
    await wait_until(lambda: sensor(hass, "control").attributes["blocked"] == ["start_in_progress"])
    if cancelled:  # by a script that starts again, for example
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting
        go_on.set()
    else:
        go_on.set()
        await refused(printer, starting, "no_tray")
    assert sensor(hass, "control").attributes["blocked"] == []


async def test_home_assistant_stops_during_the_upload(hass, starter, printer) -> None:
    printer.storage.hold(0)
    await starter.begin()
    await wait_until(printer.storage.held.is_set)
    task = starter.job._task
    stopping = asyncio.create_task(hass.async_stop(force=True))
    await wait_until(task.done)
    assert task.cancelled()
    printer.storage.go_on()
    await stopping
    assert hass.state is CoreState.stopped
    printer.reachable = False  # so that the fixture does not wait for a connection
    assert starter.starts == []


async def test_idle_after_a_restart(hass, control) -> None:
    assert sensor(hass, "print_start").state == "idle"
    assert hass.data[start._JOBS] == {control.serial: control.start}
    assert DOMAIN in hass.config.components
