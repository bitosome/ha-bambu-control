"""Every action, called like the card does, against the simulated H2D."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import time

from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr
import probatio
import pytest

from custom_components.bambu_control import plan
from custom_components.bambu_control.const import DOMAIN
from custom_components.bambu_control.models import LEFT, RIGHT, Slot
from custom_components.bambu_control.start import StartRequest
from tests.conftest import wait_until
from tests.fake_printer import FEED_BY_HAND, FakePrinter, no_spool, spool

WRONG_PLATE = 0x05008051  # resume (in person), ignore
FAN_MESSAGE = 0x0300404B  # dismiss
FIRE = 0x03008044
NO_NOZZLE = 1048 & ~8  # device.extruder.info[].info
PRINT = {"path": "cache/1-Cube.gcode.3mf", "plate": 1, "trays": {"1": "sensor.tray"}, "plate_is_empty": True}


@pytest.fixture
def call(hass, control):
    """Return a function that calls an action for the printer."""

    async def call(name: str, /, *, user=None, device_id: str | None = None, **data):
        return await hass.services.async_call(
            DOMAIN,
            name,
            {"device_id": device_id or control.device.id, **data},
            blocking=True,
            return_response=True,
            context=Context(user_id=user.id) if user else None,
        )

    return call


def tray(control, unit: int, slot: int = 0) -> str:
    return control.state.tray_at(Slot(unit, slot)).entity_id


def sent(printer: FakePrinter) -> list[dict]:
    """Everything that reached the printer except requests for its status."""
    return [message for message in printer.published if not {"pushing", "info"} & message.keys()]


async def in_time(clock, coroutine, limit: float = 120):
    """Let the clock run fast until something is done."""
    task = asyncio.ensure_future(coroutine)
    while not task.done():
        assert limit > 0, "too slow"
        await clock.advance(0.5)
        await asyncio.sleep(0.001)
        limit -= 0.5
    return task.result()


async def refused(printer: FakePrinter, coroutine, key: str, error: type = ServiceValidationError):
    """Assert that an action is refused for this reason and that nothing was sent."""
    before = len(sent(printer))
    with pytest.raises(error) as caught:
        await coroutine
    assert caught.value.translation_domain == DOMAIN
    assert caught.value.translation_key == key
    assert type(caught.value) is error
    assert "{" not in str(caught.value)
    assert not str(caught.value).startswith(key)  # there is a text for it
    assert len(sent(printer)) == before
    return caught.value


async def failed(clock, coroutine, key: str) -> HomeAssistantError:
    """Assert that an action was sent and then failed for this reason."""
    with pytest.raises(HomeAssistantError) as caught:
        await in_time(clock, coroutine)
    assert type(caught.value) is HomeAssistantError
    assert caught.value.translation_key == key
    assert "{" not in str(caught.value)
    return caught.value


# Temperatures


async def test_set_temperatures(call, control, printer) -> None:
    wanted = {"left_nozzle": 220, "right_nozzle": 250.0, "bed": 65, "chamber": 45}
    assert await call("set_temperatures", **wanted) == {"sent": True}
    assert [message["print"] | {"sequence_id": ""} for message in sent(printer)] == [
        {"command": "set_nozzle_temp", "extruder_index": 1, "target_temp": 220, "sequence_id": ""},
        {"command": "set_nozzle_temp", "extruder_index": 0, "target_temp": 250, "sequence_id": ""},
        {"command": "set_bed_temp", "temp": 65, "sequence_id": ""},
        {"command": "set_ctt", "ctt_val": 45, "sequence_id": ""},
    ]
    state = control.link.snapshot()
    assert (state.nozzles[LEFT].target, state.nozzles[RIGHT].target) == (220, 250)
    assert (state.bed_target, state.chamber_target, state.chamber_cooling) == (65, 45, False)

    # What is set already is not sent again.
    assert await call("set_temperatures", **{**wanted, "bed": 0}) == {"sent": True}
    assert len(sent(printer)) == 5
    assert await call("set_temperatures", bed=0) == {"sent": False}
    assert len(sent(printer)) == 5
    # "All off"
    await call("set_temperatures", left_nozzle=0, right_nozzle=0, bed=0, chamber=0)
    assert control.link.snapshot().chamber_target == 0


async def test_temperatures_while_printing(call, control, printer) -> None:
    printer.report(gcode_state="RUNNING")
    await call("set_temperatures", right_nozzle=230, bed=70)
    printer.report(gcode_state="PAUSE", device={"airduct": {"modeCur": 1}})
    await call("set_temperatures", chamber=50)
    assert control.link.snapshot().chamber_target == 50


async def test_bed_of_an_older_firmware(call, control, printer) -> None:
    printer.report(fun=f"{int(printer.status['fun'], 16) & ~(1 << 39):X}")
    await call("set_temperatures", bed=60)
    assert printer.commands("gcode_line")[0]["param"] == "M140 S60\n"
    assert printer.commands("set_bed_temp") == []
    assert control.link.snapshot().bed_target == 60


@pytest.mark.parametrize(
    ("wanted", "words"),
    [
        ({"left_nozzle": 351}, "0 to 350"),
        ({"right_nozzle": -1}, "0 to 350"),
        ({"bed": 121}, "0 to 120"),
        ({"chamber": 66}, "0 or 40 to 65"),
        ({"chamber": 39}, "0 or 40 to 65"),
        ({"bed": 60, "left_nozzle": 200, "chamber": 90}, "chamber"),  # not even the good ones
    ],
)
async def test_temperatures_out_of_range(call, printer, wanted, words) -> None:
    assert words in str(await refused(printer, call("set_temperatures", **wanted), "temperature_range"))


@pytest.mark.parametrize("data", [{}, {"bed": 60.5}, {"bed": True}, {"bed": "warm"}, {"bed": None}])
async def test_temperatures_that_are_no_whole_numbers(call, printer, data) -> None:
    with pytest.raises(probatio.Invalid):
        await call("set_temperatures", **data)
    assert sent(printer) == []


async def test_one_temperature_fails_and_the_others_are_set(call, control, printer, clock) -> None:
    printer.refuse["set_nozzle_temp"] = {"reason": "no"}
    error = await failed(clock, call("set_temperatures", left_nozzle=200, bed=60), "temperatures_failed")
    assert str(error).startswith("Not set: left nozzle. The printer refused the command: no")
    assert control.link.snapshot().bed_target == 60


# Nozzle


async def test_select_nozzle(call, control, printer) -> None:
    assert await call("select_nozzle", nozzle="left") == {"sent": True}
    assert control.link.snapshot().active_nozzle == LEFT
    assert [body["extruder_index"] for body in printer.commands("select_extruder")] == [1]
    assert await call("select_nozzle", nozzle="left") == {"sent": False}
    printer.report(gcode_state="PAUSE")
    await call("select_nozzle", nozzle="right")
    assert control.link.snapshot().active_nozzle == RIGHT
    assert len(sent(printer)) == 2


async def test_the_nozzle_switch_fails(call, control, printer, clock) -> None:
    printer.no_effect.add("select_extruder")
    calling = asyncio.create_task(call("select_nozzle", nozzle="left"))
    await wait_until(lambda: printer.commands("select_extruder"))
    printer.report(device={"extruder": {"state": 2 | 0xF << 4 | 1 << 8 | 3 << 12}})
    await failed(clock, calling, "switch_failed")
    # The next attempt is not judged by the old failure.
    printer.no_effect.clear()
    printer._refuse_when_busy = lambda: None
    await in_time(clock, call("select_nozzle", nozzle="left"))
    assert control.link.snapshot().active_nozzle == LEFT


# Filament


async def test_load_and_unload(call, control, printer) -> None:
    assert await call("load_filament", tray=tray(control, 0, 3)) == {"sent": True}
    assert control.link.snapshot().filament_moving or control.link.snapshot().switching  # begun
    body = printer.commands("ams_change_filament")[0]
    assert {key: body[key] for key in ("ams_id", "slot_id", "target", "curr_temp", "tar_temp")} == {
        "ams_id": 0, "slot_id": 3, "target": 3, "curr_temp": -1, "tar_temp": 240,
    }  # fmt: skip
    await wait_until(lambda: control.state.nozzles[LEFT].loaded == Slot(0, 3) and not control.state.filament_moving)
    assert await call("load_filament", tray=tray(control, 0, 3)) == {"sent": False}

    # The other nozzle: the old filament's temperature comes from its own tray.
    await call("load_filament", tray=tray(control, 1, 0))
    body = printer.commands("ams_change_filament")[1]
    assert (body["ams_id"], body["target"], body["curr_temp"], body["tar_temp"]) == (1, 4, 245, 215)
    await wait_until(lambda: control.state.nozzles[RIGHT].loaded == Slot(1, 0) and not control.state.filament_moving)

    # Both nozzles hold filament now: the wanted one empties.
    assert await call("unload_filament", nozzle="left") == {"sent": True}
    body = printer.commands("ams_change_filament")[2]
    assert {key: body[key] for key in ("ams_id", "slot_id", "target", "curr_temp", "tar_temp")} == {
        "ams_id": 0, "slot_id": 255, "target": 255, "curr_temp": 210, "tar_temp": 210,
    }  # fmt: skip
    await wait_until(lambda: control.state.nozzles[LEFT].has_filament is False and not control.state.filament_moving)
    assert control.state.nozzles[RIGHT].loaded == Slot(1, 0)


async def test_external_spool(call, control, printer, clock) -> None:
    printer.set_tray(254, 0, spool("TPU", "FF0000FF", temperatures=(200, 250)))
    await call("load_filament", tray=tray(control, 254))
    body = printer.commands("ams_change_filament")[0]
    assert (body["ams_id"], body["slot_id"], body["target"], body["tar_temp"]) == (254, 0, 254, 225)
    question = "07FE_8007"
    await wait_until(lambda: control.state.print_error == FEED_BY_HAND[1])

    answer = {"code": question, "at_printer": True}
    await call("answer_error", action="retry", **answer)
    await wait_until(lambda: control.link.snapshot().print_error == FEED_BY_HAND[1])  # it asks again
    await call("answer_error", action="done", **answer)
    assert [body["param"] for body in printer.commands("ams_control")] == ["resume", "done"]
    await wait_until(lambda: control.state.nozzles[LEFT].loaded == Slot(254, 0) and not control.state.filament_moving)

    await call("unload_filament", nozzle="left")
    assert printer.commands("ams_change_filament")[1]["ams_id"] == 254


async def test_the_printer_unloads_the_other_nozzle(call, control, printer, clock) -> None:
    printer.set_extruder(1, info=1102, snow=3)
    printer.no_effect.add("ams_change_filament")
    calling = asyncio.create_task(call("unload_filament", nozzle="left"))
    await wait_until(lambda: printer.commands("ams_change_filament"))
    printer.report(ams_status=0x0102, device={"extruder": {"state": 2 | 1 << 19}})
    await failed(clock, calling, "wrong_nozzle")


@pytest.mark.parametrize(
    ("answer", "key"),
    [
        ({"errno": -2}, "chamber_too_warm"),
        ({"errno": -4}, "ams_too_warm"),
        ({"err_code": 83935311, "errno": -9}, "printer_refused"),
    ],
)
async def test_the_printer_refuses_a_load(call, control, printer, clock, answer, key) -> None:
    printer.refuse["ams_change_filament"] = {"reason": "", **answer}
    error = await failed(clock, call("load_filament", tray=tray(control, 0, 0)), key)
    assert "drying" in str(error) or key != "printer_refused"


async def test_an_error_stops_a_load(call, control, printer, clock) -> None:
    printer.no_effect.add("ams_change_filament")
    calling = asyncio.create_task(call("load_filament", tray=tray(control, 0, 0)))
    await wait_until(lambda: printer.commands("ams_change_filament"))
    printer.raise_error(0x07008010)
    assert "0700_8010" in str(await failed(clock, calling, "stopped_with_error"))


async def test_the_loaded_filament_does_not_allow_a_warm_chamber(call, printer, clock) -> None:
    printer.refuse["set_ctt"] = {"reason": "", "errno": -2}
    await failed(clock, call("set_temperatures", chamber=60), "chamber_filament")
    # The same with a "success" in front.
    printer.refuse.clear()
    printer._on_set_ctt = lambda body: {"errno": -2}
    await failed(clock, call("set_temperatures", chamber=60), "chamber_filament")


# Calibration


async def test_calibrate(call, control, printer) -> None:
    chosen = {"bed_leveling": True, "vibration": True, "motor_noise": True, "nozzle_offset": True}
    assert await call("calibrate", **chosen, plate_is_empty=True) == {"sent": True}
    assert control.link.snapshot().calibrating
    assert [body["option"] for body in printer.commands("calibration")] == [2 + 4 + 8 + 16]
    await refused(printer, call("calibrate", vibration=True, plate_is_empty=True), "printer_busy")
    await wait_until(lambda: control.state.idle)


async def test_calibrate_the_hot_bed_with_empty_nozzles(call, printer) -> None:
    printer.set_extruder(0, info=1048)
    await call("calibrate", high_temperature_bed=True, plate_is_empty=True)
    assert [body["option"] for body in printer.commands("calibration")] == [32]


# Answers to errors


def pause(printer: FakePrinter, code: int = WRONG_PLATE) -> None:
    """A print that is paused by an error, which comes back until it is ignored."""
    printer.fault = code
    printer.report(gcode_state="PAUSE", print_error=code, job_id="77", subtask_id="12")


async def test_ignore(call, control, printer, clock) -> None:
    pause(printer)
    started = clock.ahead
    answer = {"code": "0500_8051", "action": "ignore"}
    assert await in_time(clock, call("answer_error", **answer)) == {"sent": True}
    assert clock.ahead - started >= 5  # it has watched the print for a while
    (body,) = printer.commands("ignore")
    assert (body["err"], body["param"], body["job_id"]) == (str(WRONG_PLATE), "reserve", "77")
    assert len(sent(printer)) == 1
    state = control.link.snapshot()
    assert (state.gcode_state, state.print_error) == ("RUNNING", 0)


async def test_resume(call, control, printer, clock) -> None:
    pause(printer)
    answer = {"code": "0500_8051", "action": "resume", "at_printer": True}
    await failed(clock, call("answer_error", **answer), "error_returned")  # the plate is still wrong
    assert control.link.snapshot().paused
    printer.fault = None
    await in_time(clock, call("answer_error", **answer))
    assert [body.keys() for body in printer.commands("resume")] == [{"command", "param", "sequence_id"}] * 2
    assert control.link.snapshot().gcode_state == "RUNNING"


async def test_the_print_ends_after_the_answer(call, printer, clock) -> None:
    pause(printer)
    printer.fault = None
    calling = asyncio.create_task(call("answer_error", code="0500_8051", action="ignore"))
    await wait_until(lambda: printer.status["gcode_state"] == "RUNNING")
    printer.report(gcode_state="FAILED")
    await failed(clock, calling, "print_ended")


async def test_offline_while_watching_the_print(call, control, printer, clock) -> None:
    pause(printer)
    calling = asyncio.create_task(call("answer_error", code="0500_8051", action="ignore"))
    await wait_until(lambda: printer.status["gcode_state"] == "RUNNING" and control.state.print_error == 0)
    printer.drop()
    await failed(clock, calling, "not_confirmed")


async def test_dismiss(call, control, printer) -> None:
    printer.report(print_error=FAN_MESSAGE, subtask_id="12")
    assert await call("answer_error", code="0300_404b", action="dismiss") == {"sent": True}
    clean, close = sent(printer)
    assert clean["print"] | {"sequence_id": ""} == {
        "command": "clean_print_error", "subtask_id": "12", "print_error": FAN_MESSAGE, "sequence_id": "",
    }  # fmt: skip
    assert close["system"] | {"sequence_id": ""} == {
        "command": "uiop", "name": "print_error", "action": "close", "source": 1, "type": "dialog",
        "err": "0300404B", "sequence_id": "",
    }  # fmt: skip
    assert control.link.snapshot().print_error == 0


async def test_dismiss_during_an_update(call, control, printer) -> None:
    all_of(shows(FAN_MESSAGE), UPDATING)(printer)
    assert await call("answer_error", code="0300_404B", action="dismiss") == {"sent": True}
    assert control.link.snapshot().print_error == 0


async def test_dismiss_counts_when_only_the_window_stays_open(call, printer, clock) -> None:
    printer.report(print_error=FAN_MESSAGE)
    printer.refuse["uiop"] = {"reason": "no"}
    await call("answer_error", code="0300_404B", action="dismiss")
    printer.refuse.clear()
    printer.no_reply.add("uiop")
    printer.report(print_error=FAN_MESSAGE)
    await in_time(clock, call("answer_error", code="0300_404B", action="dismiss"))


# Refused before anything is sent

RUNNING = lambda p: p.report(gcode_state="RUNNING")  # noqa: E731
PAUSED = lambda p: p.report(gcode_state="PAUSE")  # noqa: E731
PREPARING = lambda p: p.report(gcode_state="PREPARE")  # noqa: E731
CALIBRATING = lambda p: p.report(gcode_state="RUNNING", gcode_file="auto_cali_for_user.gcode", stg_cur=1)  # noqa: E731
UNKNOWN = lambda p: p.report(gcode_state="OFFLINE")  # noqa: E731
LASER = lambda p: p.report(device={"type": 2})  # noqa: E731
LOADING = lambda p: p.report(ams_status=0x0103)  # noqa: E731
BUSY_HEAD = lambda p: p.report(device={"extruder": {"state": 2 | 1 << 19}})  # noqa: E731
SWITCHING = lambda p: p.report(device={"extruder": {"state": 2 | 1 << 8 | 1 << 12}})  # noqa: E731
UPDATING = lambda p: p.report(upgrade_state={"dis_state": 2, "status": "FLASHING", "progress": "40"})  # noqa: E731
SETTING_UP = lambda p: p.report(ams={"cali_stat": 1})  # noqa: E731
NOTHING = lambda p: None  # noqa: E731


def shows(code: int) -> Callable[[FakePrinter], None]:
    """Show an error. A print is paused by it."""
    return lambda printer: printer.raise_error(code)


def dry(unit: int) -> Callable[[FakePrinter], None]:
    return lambda printer: printer.dry(unit, 60)


def all_of(*changes: Callable[[FakePrinter], None]) -> Callable[[FakePrinter], None]:
    return lambda printer: [change(printer) for change in changes]


LOAD_1 = ("load_filament", {"tray": (0, 0)})  # left
UNLOAD = ("unload_filament", {"nozzle": "right"})
SELECT = ("select_nozzle", {"nozzle": "left"})
LEVEL = ("calibrate", {"bed_leveling": True, "plate_is_empty": True})
HEAT = ("set_temperatures", {"left_nozzle": 200})
IGNORE = ("answer_error", {"code": "0500_8051", "action": "ignore"})
SOLVED = ("answer_error", {"code": "0500_8051", "action": "resume", "at_printer": True})
DISMISS = ("answer_error", {"code": "0300_404B", "action": "dismiss"})

REFUSED = [
    (HEAT, lambda p: p.set_extruder(1, info=NO_NOZZLE), "no_nozzle"),
    (("set_temperatures", {"chamber": 50}), RUNNING, "chamber_kept_cool"),
    (("set_temperatures", {"chamber": 50}), PAUSED, "chamber_kept_cool"),
    (SELECT, RUNNING, "printer_busy"),
    (SELECT, PREPARING, "printer_busy"),
    (SELECT, CALIBRATING, "printer_busy"),
    (SELECT, all_of(CALIBRATING, PAUSED), "printer_busy"),
    (SELECT, UNKNOWN, "not_ready"),
    (SELECT, LASER, "not_ready"),
    (SELECT, LOADING, "filament_moving"),
    (SELECT, SWITCHING, "filament_moving"),
    (SELECT, lambda p: p.set_extruder(1, info=NO_NOZZLE), "no_nozzle"),
    *(
        (action, change, key)
        for action in (LOAD_1, UNLOAD, LEVEL)
        for change, key in (
            (RUNNING, "printer_busy"),
            (PREPARING, "printer_busy"),
            (PAUSED, "printer_busy"),
            (CALIBRATING, "printer_busy"),
            (UNKNOWN, "not_ready"),
            (LASER, "not_ready"),
            (LOADING, "filament_moving"),
            (BUSY_HEAD, "filament_moving"),
            (SWITCHING, "filament_moving"),
        )
    ),
    # A fire comes before everything else, also before the print that it has paused.
    *((action, shows(code), "printer_error") for action in (HEAT, SELECT, LOAD_1, UNLOAD, LEVEL) for code in sorted(plan.FIRE)),
    *((action, all_of(RUNNING, shows(FIRE)), "printer_error") for action in (HEAT, SELECT, LEVEL)),
    *((action, UPDATING, "printer_busy") for action in (HEAT, SELECT, LOAD_1, UNLOAD, LEVEL)),
    (SELECT, all_of(PAUSED, UPDATING), "printer_busy"),
    (LOAD_1, SETTING_UP, "filament_moving"),
    (UNLOAD, SETTING_UP, "filament_moving"),
    (LOAD_1, lambda p: p.set_tray(0, 0, no_spool()), "tray_empty"),
    (LOAD_1, dry(0), "ams_drying"),
    (LOAD_1, lambda p: p.set_extruder(1, info=NO_NOZZLE), "no_nozzle"),
    (("load_filament", {"tray": (1, 3)}), NOTHING, "tray_not_set"),
    (("load_filament", {"tray": (255, 0)}), NOTHING, "tray_not_set"),
    # The filament that is in the way goes back into an AMS that dries.
    (("load_filament", {"tray": (255, 0)}), all_of(lambda p: p.set_tray(255, 0, spool("PLA", "FFFFFFFF")), dry(1)), "ams_drying"),
    # Nobody knows where it has to go.
    (("load_filament", {"tray": (1, 0)}), lambda p: p.set_extruder(0, snow=65535), "unknown_source"),
    (("load_filament", {"tray": (1, 0)}), lambda p: p.set_extruder(0, snow=3 << 8), "unknown_source"),
    (LOAD_1, lambda p: p.report(ams={"ams": [{**p.status["ams"]["ams"][0], "info": "2E03"}, p.status["ams"]["ams"][1]]}), "tray_nozzle_unknown"),
    (("load_filament", {"tray": "sensor.somewhere_else"}), NOTHING, "unknown_tray"),
    (UNLOAD, dry(1), "ams_drying"),
    (UNLOAD, lambda p: p.set_extruder(0, snow=65535), "unknown_source"),
    (UNLOAD, lambda p: p.set_extruder(0, snow=3 << 8), "unknown_source"),  # an AMS that is not there
    (("unload_filament", {"nozzle": "left"}), NOTHING, "nothing_loaded"),
    (("calibrate", {"plate_is_empty": True}), NOTHING, "nothing_chosen"),
    (("calibrate", {"bed_leveling": True}), NOTHING, "plate_not_confirmed"),
    (("calibrate", {"bed_leveling": True, "plate_is_empty": False}), NOTHING, "plate_not_confirmed"),
    (("calibrate", {"motor_noise": True, "plate_is_empty": True}), lambda p: p.report(fun=f"{int(p.status['fun'], 16) & ~(1 << 10):X}"), "not_offered"),
    (("calibrate", {"high_temperature_bed": True, "plate_is_empty": True}), NOTHING, "unload_first"),
    (("calibrate", {"high_temperature_bed": True, "plate_is_empty": True}), all_of(lambda p: p.set_extruder(0, info=1048), lambda p: p.set_extruder(1, info=1102)), "unload_first"),
    (IGNORE, NOTHING, "error_changed"),
    (IGNORE, lambda p: pause(p, 0x05008062), "error_changed"),
    (IGNORE, lambda p: p.report(print_error=WRONG_PLATE), "not_paused"),
    (IGNORE, lambda p: p.report(print_error=WRONG_PLATE, gcode_state="RUNNING"), "not_paused"),
    (IGNORE, all_of(pause, lambda p: p.report(job_attr=2 << 4)), "continue_at_printer"),
    (SOLVED, all_of(pause, lambda p: p.report(job_attr=2 << 4)), "continue_at_printer"),
    (SOLVED, lambda p: p.report(print_error=WRONG_PLATE), "not_paused"),
    # An answer that moves something waits for the end of an update too.
    (IGNORE, all_of(pause, UPDATING), "printer_busy"),
    (SOLVED, all_of(pause, UPDATING), "printer_busy"),
    (("answer_error", {"code": "0700_8010", "action": "retry"}), all_of(shows(0x07008010), UPDATING), "printer_busy"),
    (("answer_error", {"code": "07FF_8007", "action": "done", "at_printer": True}), all_of(shows(0x07FF8007), UPDATING), "printer_busy"),
    (("answer_error", {"code": "0500_8051", "action": "resume"}), pause, "at_printer_needed"),
    (("answer_error", {"code": "0500_8051", "action": "dismiss"}), pause, "action_not_offered"),
    (("answer_error", {"code": "0700_8010", "action": "retry"}), all_of(lambda p: p.report(print_error=0x07008010, job_attr=2 << 4)), "continue_at_printer"),
    (("answer_error", {"code": "07FF_8007", "action": "done"}), lambda p: p.report(print_error=0x07FF8007), "at_printer_needed"),
    (("answer_error", {"code": "0300_8044", "action": "dismiss", "at_printer": True}), lambda p: p.report(print_error=FIRE), "action_not_offered"),
    (("answer_error", {"code": "0500_C059", "action": "dismiss", "at_printer": True}), shows(0x0500C059), "action_not_offered"),
    (("answer_error", {"code": "0100_0001", "action": "resume", "at_printer": True}), lambda p: pause(p, 0x01000001), "action_not_offered"),
    (("start_print", {**PRINT, "plate_is_empty": False}), NOTHING, "plate_not_confirmed"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("action", "change", "key"), REFUSED, ids=[f"{action[0]}-{key}-{n}" for n, (action, _, key) in enumerate(REFUSED)]
)
async def test_refused(call, control, printer, action, change, key) -> None:
    name, data = action
    if isinstance(data.get("tray"), tuple):
        data = {"tray": tray(control, *data["tray"])}
    change(printer)
    await refused(printer, call(name, **data), key)


@pytest.mark.parametrize(
    ("change", "key"),
    [(shows(FIRE), "printer_error"), (all_of(RUNNING, shows(0x0500C059)), "printer_error"), (UPDATING, "printer_busy")],
    ids=["fire", "extinguishing", "update"],
)
async def test_heat_can_always_be_switched_off(call, control, printer, change, key) -> None:
    await call("set_temperatures", left_nozzle=200, bed=60)
    change(printer)
    await refused(printer, call("set_temperatures", left_nozzle=0, bed=70), key)  # one of them heats
    await call("set_temperatures", left_nozzle=0, right_nozzle=0, bed=0, chamber=0)
    state = control.link.snapshot()
    assert (state.nozzles[LEFT].target, state.bed_target) == (0, 0)


READY_TO_ANSWER = {"answer_error": lambda p: p.report(print_error=FAN_MESSAGE)}
ALL = [HEAT, SELECT, LOAD_1, UNLOAD, LEVEL, DISMISS]


def data_of(control, action) -> dict:
    data = action[1]
    return {**data, "tray": tray(control, *data["tray"])} if "tray" in data else data


@pytest.mark.parametrize("action", ALL, ids=[action[0] for action in ALL])
async def test_every_command_when_the_printer_cannot_be_reached_or_does_not_answer(
    hass, call, control, printer, bambu_entry, clock, monkeypatch, action
) -> None:
    name, data = action[0], data_of(control, action)
    prepare = READY_TO_ANSWER.get(name, NOTHING)
    prepare(printer)

    # The model is another one.
    with monkeypatch.context() as patch:
        patch.setattr(plan, "FILE_MODELS", {})
        patch.setattr("custom_components.bambu_control.commands.FILE_MODELS", {})
        patch.setattr("custom_components.bambu_control.errors._TABLE", {"printer": "X1C", "codes": {}})
        await refused(printer, call(name, **data), "action_not_offered" if name == "answer_error" else "not_offered")

    # The printer says no.
    printer.refuse["*"] = {"reason": "I do not want to"}
    assert "I do not want to" in str(await failed(clock, call(name, **data), "printer_refused"))
    printer.refuse.clear()
    assert len(printer.commands()) == 1

    # It does not answer, and nothing happens. Sent once, never again.
    printer.no_reply.add("*")
    printer.no_effect.add("*")
    await failed(clock, call(name, **data), "not_confirmed")
    assert len(printer.commands()) == 2

    # It says "success", and nothing happens.
    printer.no_reply.clear()
    await failed(clock, call(name, **data), "not_confirmed")
    assert len(printer.commands()) == 3

    # It obeys without an answer: the status counts.
    printer.pace = 0.2  # slow enough to still be at it after the wait for the answer
    printer.no_effect.clear()
    printer.no_reply.add("*")
    assert await in_time(clock, call(name, **data)) == {"sent": True}
    assert len(printer.commands()) == 4


@pytest.mark.parametrize("action", ALL, ids=[action[0] for action in ALL])
async def test_every_command_when_the_connection_is_lost(
    hass, call, control, printer, bambu_entry, clock, action
) -> None:
    name, data = action[0], data_of(control, action)
    READY_TO_ANSWER.get(name, NOTHING)(printer)

    # Right after it was sent.
    printer.no_effect.add("*")
    calling = asyncio.create_task(call(name, **data))
    await wait_until(lambda: printer.commands())
    printer.drop()
    await failed(clock, calling, "not_confirmed")
    assert len(printer.commands()) == 1

    # Before.
    error = await refused(printer, call(name, **data), "not_ready")
    assert error.translation_placeholders["status"] == "offline"
    printer.reconnect()
    await wait_until(lambda: control.link.status == "ready")
    assert len(printer.commands()) == 1  # not sent later either

    printer.require_signing()
    error = await refused(printer, call(name, **data), "not_ready")
    assert error.translation_placeholders["status"] == "signing_required"
    printer.require_signing(False)
    await wait_until(lambda: control.link.status == "ready")

    await hass.config_entries.async_unload(bambu_entry.entry_id)
    error = await refused(printer, call(name, **data), "not_ready")
    assert error.translation_placeholders["status"] == "unavailable_integration"


@pytest.mark.parametrize("silence", [12, 55, 85])
@pytest.mark.parametrize("action", ALL, ids=[action[0] for action in ALL])
async def test_the_printer_has_gone_and_nobody_has_noticed(call, control, printer, clock, action, silence) -> None:
    name, data = action[0], data_of(control, action)
    READY_TO_ANSWER.get(name, NOTHING)(printer)
    printer.silent = True
    printer.set(gcode_state="RUNNING", task_id="6201")  # somebody starts a print there
    await clock.advance(silence)
    assert control.link.status == "ready"
    error = await refused(printer, in_time(clock, call(name, **data), 10), "not_ready")
    assert error.translation_placeholders["status"] == "offline"


async def test_a_quiet_printer_is_asked_first(call, control, printer, clock) -> None:
    printer._beat.cancel()
    asked = len(printer.commands("get_version", "info"))
    await call("set_temperatures", bed=40)
    assert len(printer.commands("get_version", "info")) == asked
    await clock.advance(30)
    assert await call("set_temperatures", bed=50) == {"sent": True}
    assert len(printer.commands("get_version", "info")) == asked + 1
    assert [body["temp"] for body in printer.commands("set_bed_temp")] == [40, 50]


ALL_OFF = {"left_nozzle": 0, "right_nozzle": 0, "bed": 0, "chamber": 0}


async def test_heat_goes_off_before_a_quiet_printer_is_asked(call, printer, clock) -> None:
    await call("set_temperatures", bed=60)
    printer._beat.cancel()
    await clock.advance(30)
    before = len(printer.published)
    assert await call("set_temperatures", **ALL_OFF) == {"sent": True}
    first, *others = printer.published[before:]
    assert (first["print"]["command"], first["print"]["temp"]) == ("set_bed_temp", 0)
    assert others == []  # its answer was the sign of life

    # Nobody answers any more: it was sent all the same.
    await call("set_temperatures", bed=60)
    printer.silent = True
    await clock.advance(30)
    await failed(clock, call("set_temperatures", bed=0), "not_confirmed")
    assert [body["temp"] for body in printer.commands("set_bed_temp")] == [60, 0, 60, 0]


@pytest.mark.parametrize("answers", [True, False])
async def test_a_quiet_printer_is_asked_whether_it_is_really_off(call, control, printer, clock, answers) -> None:
    """A print that nobody has heard of yet heats the bed. Its message comes before the answer, or not at all."""
    receive = printer._receive

    def late(message) -> None:
        printer.silent = not answers
        printer.push()
        receive(message)

    printer._beat.cancel()
    printer._set_bed(25, 60)
    await clock.advance(30)
    assert control.link.snapshot().bed_target == 0
    printer._receive = late
    if answers:
        assert await call("set_temperatures", bed=0) == {"sent": True}
        assert control.link.snapshot().bed_target == 0
    else:
        await refused(printer, in_time(clock, call("set_temperatures", bed=0)), "not_ready")


@pytest.mark.parametrize("printer", [{"threaded": True}], indirect=True)
@pytest.mark.parametrize("goes_on", [True, False])
async def test_heat_seems_off_while_bambu_lab_holds_a_message(hass, call, control, printer, clock, held, goes_on) -> None:
    """A print has begun and heats the bed. The printer is not quiet, but its temperatures are not known yet."""
    printer._set_bed(25, 60)
    printer.report(gcode_state="RUNNING", task_id="6300")
    await wait_until(lambda: control.link.behind)
    assert control.link.snapshot().bed_target == 0
    if goes_on:
        hass.loop.call_later(0.05, held.set)
        assert await call("set_temperatures", bed=0) == {"sent": True}
        assert control.link.snapshot().bed_target == 0
    else:
        await refused(printer, in_time(clock, call("set_temperatures", bed=0)), "not_ready")


@pytest.mark.parametrize("printer", [{"threaded": True}], indirect=True)
async def test_heat_does_not_wait_while_bambu_lab_holds_a_message(call, control, printer, held) -> None:
    printer.report(gcode_state="RUNNING", task_id="6300")
    await wait_until(lambda: control.link.behind)
    calling = asyncio.create_task(call("set_temperatures", bed=50))
    await wait_until(lambda: printer.commands("set_bed_temp"))
    assert control.link.behind
    held.set()
    assert await calling == {"sent": True}


async def test_what_a_quiet_printer_said_comes_before_its_answer(call, printer, clock, monkeypatch) -> None:
    """After a gap in the network its messages arrive one after the other."""
    receive = printer._receive

    def late(message) -> None:
        printer.report(task_id="6201")
        printer.after(5, lambda: printer.report(gcode_state="RUNNING"))
        printer.after(10, lambda: receive(message))

    printer._beat.cancel()
    await clock.advance(12)
    monkeypatch.setattr(printer, "_receive", late)
    await refused(printer, call("select_nozzle", nozzle="left"), "printer_busy")


async def test_the_printer_goes_between_two_temperatures(call, printer, clock) -> None:
    printer.no_reply.add("set_nozzle_temp")
    printer.no_effect.add("set_nozzle_temp")
    calling = asyncio.create_task(call("set_temperatures", left_nozzle=200, bed=60))
    await wait_until(lambda: printer.commands("set_nozzle_temp"))
    printer.silent = True
    await failed(clock, calling, "temperatures_failed")
    assert printer.commands("set_bed_temp") == []


async def test_reload_of_bambu_lab_in_the_middle(hass, call, control, printer, bambu_entry, clock) -> None:
    printer.pace = 0.02
    calling = asyncio.create_task(call("select_nozzle", nozzle="left"))
    await wait_until(lambda: printer.commands("select_extruder"))
    await hass.config_entries.async_reload(bambu_entry.entry_id)
    assert await calling == {"sent": True}
    assert len(printer.commands("select_extruder")) == 1
    await call("set_temperatures", bed=50)
    assert control.link.snapshot().bed_target == 50


# One at a time


async def test_two_calls_at_once(call, control, printer) -> None:
    first = asyncio.create_task(call("select_nozzle", nozzle="left"))
    await wait_until(lambda: printer.commands("select_extruder"))
    for name, data in (HEAT, LOAD_1, SELECT):
        await refused(printer, call(name, **data_of(control, (name, data))), "command_running")
    assert await first == {"sent": True}
    assert await call("set_temperatures", left_nozzle=200) == {"sent": True}


async def test_the_printer_is_free_again_after_a_failure(call, printer, clock) -> None:
    printer.refuse["select_extruder"] = {"reason": "no"}
    await failed(clock, call("select_nozzle", nozzle="left"), "printer_refused")
    await call("set_temperatures", bed=40)


async def test_nothing_mechanical_while_a_print_is_being_started(call, control, printer) -> None:
    control.start.state = "uploading"
    for action in (SELECT, LOAD_1, UNLOAD, LEVEL):
        await refused(printer, call(action[0], **data_of(control, action)), "start_in_progress")
    await call("set_temperatures", bed=40)


# Who may do it


async def test_rights(hass, call, control, printer, hass_read_only_user, hass_admin_user) -> None:
    everything = [*ALL, ("start_print", PRINT), ("cancel_start", {"start_id": "1"})]
    for action in everything:
        with pytest.raises(Unauthorized):
            await call(action[0], user=hass_read_only_user, **data_of(control, action))
    assert sent(printer) == []

    # A user who may control only this printer's control entity.
    hass_read_only_user.groups = []
    hass_read_only_user.permissions = _only(control.control_entity_id)
    await call("set_temperatures", user=hass_read_only_user, bed=40)
    hass_read_only_user.permissions = _only("sensor.other")
    with pytest.raises(Unauthorized):
        await call("set_temperatures", user=hass_read_only_user, bed=50)

    await call("set_temperatures", user=hass_admin_user, bed=50)
    hass_admin_user.is_active = False
    with pytest.raises(Unauthorized):
        await call("set_temperatures", user=hass_admin_user, bed=60)
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "set_temperatures", {"device_id": control.device.id, "bed": 60}, blocking=True, context=Context(user_id="gone")
        )
    assert [body["temp"] for body in printer.commands("set_bed_temp")] == [40, 50]


def _only(entity_id: str):
    from homeassistant.auth.permissions import PolicyPermissions

    return PolicyPermissions({"entities": {"entity_ids": {entity_id: {"control": True}}}}, None)


async def test_wrong_devices(hass, call, control, control_entry, bambu_entry, printer) -> None:
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), bambu_entry.entry_id)
    ams = next(device for device in devices if device.id != control.device.id)
    for device_id in ("nonsense", ams.id):
        await refused(printer, call("set_temperatures", device_id=device_id, bed=50), "unknown_printer")
    await hass.config_entries.async_unload(control_entry.entry_id)
    await refused(printer, call("set_temperatures", bed=50), "not_set_up")


async def test_without_a_response(hass, control, printer) -> None:
    data = {"device_id": control.device.id, "bed": 40}
    assert await hass.services.async_call(DOMAIN, "set_temperatures", data, blocking=True) is None
    assert len(printer.commands("set_bed_temp")) == 1


# Start print: the rest is in test_start.py


async def test_start_print_hands_over_what_was_chosen(call, control, monkeypatch) -> None:
    asked = []

    async def start(request):
        asked.append(request)
        return "abc"

    monkeypatch.setattr(control.start, "async_start", start)
    assert await call("start_print", **PRINT, flow_calibration="off", timelapse=True) == {"start_id": "abc"}
    assert asked == [
        StartRequest(
            path="cache/1-Cube.gcode.3mf",
            plate=1,
            trays={1: "sensor.tray"},
            bed_leveling="auto",
            flow_calibration="off",
            timelapse=True,
        )
    ]


async def test_start_print_checks_its_fields(call, printer) -> None:
    for wrong in ({"plate": 0}, {"trays": {"one": "sensor.x"}}, {"bed_leveling": True}, {"path": None}):
        with pytest.raises(probatio.Invalid):
            await call("start_print", **{**PRINT, **wrong})
    assert sent(printer) == []


async def test_time_is_not_real(clock) -> None:
    """The tests above wait for minutes of the printer, not of ours."""
    before = time.monotonic()
    await clock.advance(60)
    assert time.monotonic() - before < 5
