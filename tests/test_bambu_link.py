"""The link to a printer, with the real bambu_lab 3.0.2 and a simulated H2D."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import threading
from types import SimpleNamespace

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.bambu_control import bambu_link
from custom_components.bambu_control.bambu_link import (
    LinkStatus,
    PrinterLink,
    Reply,
    entry_id_for_device,
    printer_device,
    printer_entries,
)
from custom_components.bambu_control.models import LEFT, RIGHT, Nozzle, Refused, Rejected, Slot, Tray
from tests.conftest import wait_until
from tests.fake_printer import AMS_IS_DRYING, CANCELLED, FEED_BY_HAND, FILE_MISSING, no_spool, spool

PAUSED_BY_CAMERA = 0x05008051
HEAT = {"command": "set_nozzle_temp", "extruder_index": 0, "target_temp": 200}
START = {
    "command": "project_file",
    "param": "Metadata/plate_1.gcode",
    "url": "file:///media/usb0/cache/123456-Test cube.gcode.3mf",
    "file": "123456-Test cube.gcode.3mf",
    "subtask_name": "123456-Test cube",
    "md5": "from_sd_card",
    "project_id": "0",
    "profile_id": "0",
    "task_id": "0",
    "subtask_id": "0",
    "bed_type": "textured_plate",
    "timelapse": False,
    "bed_leveling": False,
    "auto_bed_leveling": 2,
    "flow_cali": False,
    "extrude_cali_flag": 2,
    "extrude_cali_manual_mode": 0,
    "nozzle_offset_cali": 0,
    "vibration_cali": False,
    "layer_inspect": True,
    "use_ams": True,
    "ams_mapping": [-1, 6],
    "ams_mapping2": [{"ams_id": 255, "slot_id": 255}, {"ams_id": 1, "slot_id": 2}],
    "cfg": "0",
}
FILE = "cache/123456-Test cube.gcode.3mf"


def coordinator(hass, entry):
    return hass.data["bambu_lab"][entry.entry_id]


def change(unit: int, slot: int) -> dict:
    """Load a tray, or unload what came from a unit with slot 255."""
    target = 255 if slot == 255 else unit if unit >= 254 else unit * 4 + slot
    return {
        "command": "ams_change_filament",
        "ams_id": unit,
        "slot_id": slot,
        "target": target,
        "curr_temp": 210,
        "tar_temp": 210,
    }


# Finding printers


async def test_printers_and_their_device(hass, bambu_entry) -> None:
    for kind in ("makerworld", "filament_inventory"):
        MockConfigEntry(domain="bambu_lab", data={"entry_type": kind}).add_to_hass(hass)
    MockConfigEntry(domain="other", data={"serial": "X"}).add_to_hass(hass)
    assert printer_entries(hass) == [bambu_entry]

    device = printer_device(hass, bambu_entry.entry_id)
    assert ("bambu_lab", "MOCK-H2D") in device.identifiers
    assert entry_id_for_device(hass, device.id) == bambu_entry.entry_id

    others = [
        other
        for other in dr.async_entries_for_config_entry(dr.async_get(hass), bambu_entry.entry_id)
        if other.id != device.id
    ]
    assert len(others) >= 2  # AMS units and spool holders
    assert [entry_id_for_device(hass, other.id) for other in others] == [None] * len(others)
    assert entry_id_for_device(hass, "unknown") is None
    assert printer_device(hass, "unknown") is None


# The snapshot


async def test_snapshot_of_the_idle_printer(link) -> None:
    state = link.snapshot()
    assert (state.serial, state.model, state.gcode_state, state.idle) == ("MOCK-H2D", "H2D", "IDLE", True)
    assert (state.print_error, state.fdm, state.job_blocks_resume) == (0, True, False)
    assert (state.active_nozzle, state.switching, state.filament_moving, state.calibrating) == (
        RIGHT, False, False, False,
    )  # fmt: skip
    assert (state.door_open, state.storage_ok) == (False, True)
    assert (state.job_id, state.subtask_id, state.task_id, state.subtask_name) == ("0", "0", "6200", None)
    assert (state.mapping, state.gcode_file) == ((), "")
    assert (state.bed_temperature, state.bed_target) == (25, 0)
    assert (state.chamber_temperature, state.chamber_target) == (25, 0)
    assert state.features == {"set_bed_temp", "calibrate_motor_noise"}
    assert (state.moving_nozzle, state.chamber_cooling) == (None, True)
    assert state.nozzles == {
        RIGHT: Nozzle(RIGHT, 0.4, "standard", 31, 0, True, Slot(1, 2), True),
        LEFT: Nozzle(LEFT, 0.4, "standard", 30, 0, False, None, True),
    }


async def test_trays_and_the_nozzles_they_feed(hass, printer, link) -> None:
    trays = link.snapshot().trays
    assert [tray.slot for tray in trays] == [
        *(Slot(unit, slot) for unit in (0, 1) for slot in range(4)), Slot(254, 0), Slot(255, 0),
    ]  # fmt: skip
    assert [tray.nozzles for tray in trays] == [{LEFT}] * 4 + [{RIGHT}] * 4 + [{LEFT}, {RIGHT}]
    # The entities are bambu_lab's own, and each one is about the tray it stands for.
    assert all(hass.states.get(tray.entity_id) for tray in trays)
    printer.set_tray(1, 2, spool("ASA", "123456FF", tag="C3" * 8, remain=44, temperatures=(240, 270)))
    printer.set_tray(254, 0, spool("PETG", "00FF00FF"))
    printer.set_tray(255, 0, spool("TPU", "FF0000FF"))
    await hass.async_block_till_done()
    state = link.snapshot()
    assert hass.states.get(state.tray_at(Slot(1, 2)).entity_id).attributes["type"] == "ASA"
    assert hass.states.get(state.tray_at(Slot(254, 0)).entity_id).attributes["type"] == "PETG"
    assert hass.states.get(state.tray_at(Slot(255, 0)).entity_id).attributes["type"] == "TPU"
    asa = state.tray_at(Slot(1, 2))
    assert asa == Tray(
        Slot(1, 2), asa.entity_id, frozenset({RIGHT}), True, "ASA", asa.name, "#123456", 44, 240, 270, False
    )


async def test_what_a_tray_does_not_say(printer, link) -> None:
    state = link.snapshot()
    empty, no_tag, unnamed, holder = (
        state.tray_at(slot) for slot in (Slot(0, 2), Slot(0, 3), Slot(1, 3), Slot(255, 0))
    )
    assert (empty.filled, empty.type, empty.remain) == (False, None, None)
    assert (no_tag.filled, no_tag.type, no_tag.remain) == (True, "PETG", None)
    assert (unnamed.filled, unnamed.type, unnamed.color, unnamed.temp_max) == (True, None, None, None)
    assert (holder.filled, holder.type, holder.remain) == (None, None, None)
    printer.set_tray(1, 2, no_spool())
    assert link.snapshot().tray_at(Slot(1, 2)).filled is False


async def test_drying_and_the_track_switch(printer, link) -> None:
    printer.dry(1, 300)
    assert [tray.drying for tray in link.snapshot().trays] == [False] * 4 + [True] * 4 + [False] * 2
    # Bits 8-11: 0xE is the filament track switch, anything else unknown.
    for info, nozzles in (("2E03", {LEFT, RIGHT}), ("2703", frozenset())):
        printer.status["ams"]["ams"][0]["info"] = info
        printer.push()
        assert link.snapshot().tray_at(Slot(0, 0)).nozzles == nozzles


async def test_snapshot_follows_the_printer(printer, link) -> None:
    before = link.snapshot()
    printer.set(device={"extruder": {"state": 274}})
    printer.report(
        gcode_state="PAUSE", print_error=PAUSED_BY_CAMERA, mapping=[258, 65535], job_id="77", task_id="6300",
        subtask_name="123456-Test cube", gcode_file="/data/Metadata/plate_1.gcode", job_attr=2 << 4,
        bed_temper=54.8, bed_target_temper=55.0,
        device={"bed": {"info": {"temp": 55 << 16 | 54}}, "bed_temp": 55 << 16 | 54},
    )  # fmt: skip
    printer.set_extruder(0, temp=220 << 16 | 218)
    printer.open_door()
    printer.set_storage(0)
    state = link.snapshot()
    assert (state.gcode_state, state.paused, state.idle) == ("PAUSE", True, False)
    assert (state.print_error, state.mapping, state.job_blocks_resume) == (PAUSED_BY_CAMERA, (258, 65535), True)
    assert (state.job_id, state.task_id, state.subtask_name) == ("77", "6300", "123456-Test cube")
    assert (state.active_nozzle, state.door_open, state.storage_ok) == (LEFT, True, False)
    assert (state.nozzles[RIGHT].temperature, state.nozzles[RIGHT].target) == (218, 220)
    assert (state.bed_temperature, state.bed_target) == (54, 55)
    assert before.gcode_state == "IDLE"


async def test_nozzle_types(printer, link) -> None:
    printer.set_nozzle(0, "HH01", 0.6)
    printer.set_extruder(1, info=1024)  # nothing in the left one
    nozzles = link.snapshot().nozzles
    assert (nozzles[RIGHT].diameter, nozzles[RIGHT].flow) == (0.6, "high_flow")
    assert (nozzles[LEFT].diameter, nozzles[LEFT].flow) == (None, None)


async def test_error_text(link, printer) -> None:
    printer.raise_error(CANCELLED)
    assert "cancel" in link.error_text(CANCELLED).lower()
    printer.raise_error(0x05FFFFFF)
    assert link.error_text(0x05FFFFFF) is None
    assert link.error_text(1) is None


async def test_a_refusal_counts_without_an_error_text(printer, link, monkeypatch) -> None:
    from custom_components.bambu_lab.pybambu import utils

    monkeypatch.delattr(utils, "get_print_error_text")
    printer.refuse["set_nozzle_temp"] = {"reason": "", "err_code": AMS_IS_DRYING}
    with pytest.raises(Rejected, match="0500_C04F"):
        await link.send(HEAT)


# The status


def assert_not_ready(link: PrinterLink, status: LinkStatus) -> None:
    assert link.status is status
    with pytest.raises(Refused) as refused:
        link.snapshot()
    assert refused.value.notice.code == "not_ready"
    assert refused.value.notice.values == {"status": status.value}


async def test_ready(link) -> None:
    assert link.status is LinkStatus.READY == "ready"
    assert link.bambu_lab_version == "3.0.2"


async def test_starting_until_the_first_full_status(hass, printer, tmp_path) -> None:
    from tests.conftest import add_bambu_entry, unload

    entry = MockConfigEntry(domain="bambu_lab", data={"serial": "MOCK-H2D", "device_type": "H2D"})
    entry.add_to_hass(hass)
    link = PrinterLink(hass, entry.entry_id)
    await link.async_start()
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    assert_not_ready(link, LinkStatus.STARTING)
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
    link.stop()
    await hass.config_entries.async_remove(entry.entry_id)

    entry = await add_bambu_entry(hass, printer, tmp_path)
    link = PrinterLink(hass, entry.entry_id)
    asked = len(printer.commands("pushall", "pushing"))
    await link.async_start()
    assert_not_ready(link, LinkStatus.STARTING)  # connected, but the link has not seen everything yet
    assert len(printer.commands("pushall", "pushing")) == asked + 1
    printer.report(wifi_signal="-50dBm")  # a part is not enough
    assert_not_ready(link, LinkStatus.STARTING)
    await wait_until(lambda: link.status is LinkStatus.READY)
    assert len(printer.commands("pushall", "pushing")) == asked + 1
    link.stop()
    await unload(hass, entry, printer)


async def test_offline_after_a_drop_and_starting_until_all_is_known_again(hass, printer, link) -> None:
    printer.drop()
    assert_not_ready(link, LinkStatus.OFFLINE)
    printer.set(gcode_state="RUNNING", task_id="6201")  # unnoticed
    printer.reconnect()
    assert_not_ready(link, LinkStatus.STARTING)
    printer.report(wifi_signal="-50dBm")
    # bambu_lab believes that it still knows everything, but that is from before.
    assert_not_ready(link, LinkStatus.STARTING)
    await wait_until(lambda: link.status is LinkStatus.READY)
    assert (link.snapshot().gcode_state, link.snapshot().task_id) == ("RUNNING", "6201")


async def test_offline_when_the_watchdog_of_bambu_lab_fires(hass, printer, link) -> None:
    heard = []
    link.listen(lambda: heard.append(link.status))
    printer.silent = True
    printer.watchdog()
    await hass.async_block_till_done()
    assert coordinator(hass, hass.config_entries.async_entries("bambu_lab")[0]).client.connected
    assert_not_ready(link, LinkStatus.OFFLINE)
    assert heard[-1] is LinkStatus.OFFLINE
    printer.silent = False
    printer.report(wifi_signal="-50dBm")
    await wait_until(lambda: link.status is LinkStatus.READY)


async def test_offline_after_silence_without_a_watchdog(printer, link, clock) -> None:
    await clock.advance(300, step=2)
    assert link.status is LinkStatus.READY  # the printer never stops talking
    printer.silent = True
    await clock.advance(80, step=2)
    assert link.status is LinkStatus.READY
    await clock.advance(15, step=2)
    assert_not_ready(link, LinkStatus.OFFLINE)
    printer.silent = False
    printer.report(wifi_signal="-50dBm")
    assert link.status is LinkStatus.READY


async def test_offline_when_the_printer_is_off_from_the_start(hass, printer, link, bambu_entry) -> None:
    printer.drop()
    await hass.config_entries.async_reload(bambu_entry.entry_id)
    await wait_until(lambda: link.status is LinkStatus.OFFLINE)
    assert_not_ready(link, LinkStatus.OFFLINE)


async def test_signing_required(hass, printer, link) -> None:
    printer.require_signing()
    assert_not_ready(link, LinkStatus.SIGNING_REQUIRED)
    with pytest.raises(Refused):
        await link.send(HEAT)
    await hass.async_block_till_done()
    assert_not_ready(link, LinkStatus.SIGNING_REQUIRED)
    printer.require_signing(False)
    await hass.async_block_till_done()  # bambu_lab reloads itself to bring its controls back
    await wait_until(lambda: link.status is LinkStatus.READY)
    assert printer.commands("set_nozzle_temp") == []


async def test_untested_version(hass, printer, link, bambu_entry, monkeypatch) -> None:
    monkeypatch.setattr(bambu_link, "TESTED_BAMBU_LAB", frozenset({"3.0.1"}))
    assert_not_ready(link, LinkStatus.UNTESTED_VERSION)
    with pytest.raises(Refused):
        await link.send(HEAT)
    assert printer.commands("set_nozzle_temp") == []
    brave = PrinterLink(hass, bambu_entry.entry_id, allow_untested=True)
    await brave.async_start()
    await wait_until(lambda: brave.status is LinkStatus.READY)
    brave.stop()


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (lambda c: c, "client"),
        (lambda c: type(c), "get_model"),
        (lambda c: type(c), "get_file_cache_directory"),
        (lambda c: c.client, "_device_confirmed"),
        (lambda c: type(c.client), "publish"),
        (lambda c: type(c.client), "connected"),
        (lambda c: type(c.client), "ftp_enabled"),
        (lambda c: c.get_model(), "ams"),
        (lambda c: c.get_model(), "external_spool"),
        (lambda c: c.get_model(), "print_fun"),
        (lambda c: c.get_model().info, "online"),
        (lambda c: type(c.get_model().print_job), "async_ftp_upload_file"),
        (lambda c: c.get_model().temperature, "nozzle_temps"),
    ],
)
async def test_something_private_has_disappeared(
    hass, printer, link, bambu_entry, owner, name, caplog
) -> None:
    with pytest.MonkeyPatch.context() as without:
        without.delattr(owner(coordinator(hass, bambu_entry)), name)
        for _ in range(3):
            assert_not_ready(link, LinkStatus.UNTESTED_VERSION)
        link._updated()  # must not raise either
        with pytest.raises(Refused):
            await link.send(HEAT)
    assert caplog.text.count("does not look as expected") == 1
    assert link.status is LinkStatus.READY
    assert printer.commands("set_nozzle_temp") == []


@pytest.mark.parametrize("version", ["3.0.2", "3.0.3"])
@pytest.mark.parametrize("moved", ["the coordinator", "all of them"])
async def test_the_coordinator_is_kept_somewhere_else(hass, link, bambu_entry, monkeypatch, moved, version) -> None:
    """A loaded bambu_lab that hides it is another version, not a missing integration."""
    monkeypatch.setattr(PrinterLink, "bambu_lab_version", version)
    with monkeypatch.context() as elsewhere:
        if moved == "all of them":
            elsewhere.setitem(hass.data, "bambu_lab", SimpleNamespace())
        else:
            elsewhere.delitem(hass.data["bambu_lab"], bambu_entry.entry_id)
        assert_not_ready(link, LinkStatus.UNTESTED_VERSION)
        link._updated()
        for call in (link.send(HEAT), link.async_prints_root()):
            with pytest.raises(Refused) as refused:
                await call
            assert refused.value.notice.values == {"status": "untested_version"}


async def test_the_trays_have_other_unique_ids(hass, link, bambu_entry, caplog) -> None:
    """Without their entities no tray can be chosen, so this version cannot be used."""
    registry = er.async_get(hass)
    trays = [tray.entity_id for tray in link.snapshot().trays]
    for entity_id in trays[:-1]:
        registry.async_update_entity(entity_id, new_unique_id=f"new_{entity_id}")
    assert link.status is LinkStatus.READY  # one can be missing for other reasons
    registry.async_update_entity(trays[-1], new_unique_id="new")
    assert_not_ready(link, LinkStatus.UNTESTED_VERSION)
    assert "no tray has an entity" in caplog.text


async def test_trays_whose_entities_are_not_there_yet(hass, link, bambu_entry) -> None:
    """At the first setup the entities appear a moment after the printer is ready."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, bambu_entry.entry_id):
        registry.async_remove(entity.entity_id)
    assert {tray.entity_id for tray in link.snapshot().trays} == {None}
    # An accessory comes first of all, and our own sensors are on the printer's device too.
    registry.async_get_or_create("sensor", "bambu_lab", "accessory", config_entry=bambu_entry)
    device = printer_device(hass, bambu_entry.entry_id).id
    registry.async_get_or_create("sensor", "bambu_control", "control", device_id=device)
    assert link.status is LinkStatus.READY
    registry.async_get_or_create("sensor", "bambu_lab", "nozzle", config_entry=bambu_entry, device_id=device)
    assert_not_ready(link, LinkStatus.UNTESTED_VERSION)


async def test_trays_are_registered_before_the_sensors_of_the_printer(hass, printer, tmp_path) -> None:
    from tests.conftest import add_bambu_entry, unload

    created = []
    hass.bus.async_listen(
        er.EVENT_ENTITY_REGISTRY_UPDATED,
        callback(lambda event: created.append(event.data["entity_id"]) if event.data["action"] == "create" else None),
    )
    entry = await add_bambu_entry(hass, printer, tmp_path)
    device, registry = printer_device(hass, entry.entry_id).id, er.async_get(hass)
    sensors = [registry.async_get(entity_id) for entity_id in created if entity_id.startswith("sensor.")]
    first_tray = next(n for n, entity in enumerate(sensors) if entity.unique_id.endswith("_tray_1"))
    assert first_tray < next(n for n, entity in enumerate(sensors) if entity.device_id == device)
    await unload(hass, entry, printer)


async def test_bambu_lab_unloaded_disabled_and_removed(hass, link, bambu_entry) -> None:
    heard = []
    link.listen(lambda: heard.append(link.status))
    await hass.config_entries.async_unload(bambu_entry.entry_id)
    assert_not_ready(link, LinkStatus.UNAVAILABLE_INTEGRATION)
    assert heard[-1] is LinkStatus.UNAVAILABLE_INTEGRATION
    await hass.config_entries.async_set_disabled_by(bambu_entry.entry_id, ConfigEntryDisabler.USER)
    assert_not_ready(link, LinkStatus.UNAVAILABLE_INTEGRATION)
    assert printer_entries(hass) == [bambu_entry]
    await hass.config_entries.async_set_disabled_by(bambu_entry.entry_id, None)
    await wait_until(lambda: link.status is LinkStatus.READY)
    await hass.config_entries.async_remove(bambu_entry.entry_id)
    assert_not_ready(link, LinkStatus.UNAVAILABLE_INTEGRATION)
    for call in (link.file_on_printer(FILE, 1), link.async_prints_root(), link.send(HEAT)):
        with pytest.raises(Refused):
            await call


async def test_link_without_bambu_lab(hass) -> None:
    link = PrinterLink(hass, "gone")
    await link.async_start()
    assert_not_ready(link, LinkStatus.UNAVAILABLE_INTEGRATION)
    assert link.bambu_lab_version is None
    link.stop()


# Reloads and the place in the connection


async def test_reload_in_the_middle(hass, printer, link, bambu_entry) -> None:
    heard = []
    link.listen(lambda: heard.append(link.status))
    old = coordinator(hass, bambu_entry)
    old_mqtt, old_tap = old.client.client, link._tap
    assert old_mqtt.on_message is old_tap

    waiting = asyncio.create_task(link.wait_for(lambda state: state.gcode_state == "PAUSE", 5))
    await hass.config_entries.async_reload(bambu_entry.entry_id)
    assert link.status is not LinkStatus.READY
    assert old_mqtt.on_message is old_tap.original
    await wait_until(lambda: link.status is LinkStatus.READY)

    new = coordinator(hass, bambu_entry)
    assert new is not old
    assert new.client.client.on_message is link._tap is not old_tap
    assert LinkStatus.UNAVAILABLE_INTEGRATION in heard
    assert LinkStatus.READY in heard
    assert (await link.send(HEAT)).result == "success"
    assert len(printer.commands("set_nozzle_temp")) == 1
    printer.report(gcode_state="PAUSE")
    assert await waiting


async def test_reload_while_waiting_for_an_answer(hass, printer, link, bambu_entry, clock) -> None:
    printer.no_reply.add("set_nozzle_temp")
    sending = asyncio.create_task(link.send(HEAT))
    await asyncio.sleep(0)
    await hass.config_entries.async_reload(bambu_entry.entry_id)
    await wait_until(lambda: link.status is LinkStatus.READY)
    await clock.advance(11)
    assert await sending is None
    assert len(printer.commands("set_nozzle_temp")) == 1


async def test_one_place_in_the_connection(hass, link, bambu_entry) -> None:
    mqtt = coordinator(hass, bambu_entry).client.client
    tap = link._tap
    for _ in range(3):
        link._attach()
    assert mqtt.on_message is tap

    # A second link, or one that was never stopped, does not end up inside of another.
    second = PrinterLink(hass, bambu_entry.entry_id)
    await second.async_start()
    assert mqtt.on_message is second._tap
    assert second._tap.original is tap.original
    second.stop()
    assert mqtt.on_message is tap.original
    link._updated()
    assert mqtt.on_message is link._tap


async def test_stop(hass, printer, bambu_entry, link) -> None:
    mqtt = coordinator(hass, bambu_entry).client.client
    original, heard = link._tap.original, []
    link.listen(lambda: heard.append(1))
    link.stop()
    assert mqtt.on_message == original
    printer.report(gcode_state="PAUSE")
    await hass.async_block_till_done()
    assert heard == []
    assert coordinator(hass, bambu_entry).get_model().print_job.gcode_state == "PAUSE"


async def test_stop_leaves_the_place_of_another_program(hass, printer, bambu_entry, link) -> None:
    mqtt = coordinator(hass, bambu_entry).client.client
    tap, heard = link._tap, []
    link.listen(lambda: heard.append(1))
    mqtt.on_message = other = lambda *args: tap(*args)
    link.stop()
    assert mqtt.on_message is other
    printer.report(gcode_state="PAUSE")
    await hass.async_block_till_done()
    assert heard == []
    assert coordinator(hass, bambu_entry).get_model().print_job.gcode_state == "PAUSE"


async def test_nothing_gets_out_of_the_message_callback(hass, link, bambu_entry, monkeypatch) -> None:
    mqtt = coordinator(hass, bambu_entry).client.client

    def deliver(payload: bytes) -> None:
        mqtt.on_message(mqtt, None, SimpleNamespace(topic="", payload=payload))

    for payload in (b"", b"no json", b"[]", b"1", b'{"print": 1}', b'{"print": {}}', b'{"print": {"command": "x"}}',
                    b'{"print": {"command": "push_status", "msg": 1, "device": {"extruder": 7}}}',
                    b'{"print": {"command": [], "sequence_id": {}}}'):  # fmt: skip
        deliver(payload)
    passed_on = []

    def broken(*args) -> None:
        passed_on.append(args)
        raise RuntimeError("bambu_lab has a bad day")

    monkeypatch.setattr(link._tap, "original", broken)
    deliver(b'{"print": {"command": "push_status", "msg": 1, "print_error": 5}}')
    assert len(passed_on) == 1
    monkeypatch.setattr(link._tap, "original", lambda *args: None)
    with monkeypatch.context() as going_down:
        going_down.setattr(link, "hass", SimpleNamespace(loop=None))
        deliver(b'{"print": {"command": "x", "sequence_id": "1"}}')


async def test_messages_from_the_mqtt_thread(hass, make_printer, tmp_path) -> None:
    from tests.conftest import add_bambu_entry, unload

    printer = make_printer(threaded=True)
    entry = await add_bambu_entry(hass, printer, tmp_path)
    link = PrinterLink(hass, entry.entry_id)
    await link.async_start()
    await wait_until(lambda: link.status is LinkStatus.READY)
    threads = set()
    link.listen(lambda: threads.add(threading.current_thread()))
    assert (await link.send(HEAT)).result == "success"
    assert await link.wait_for(lambda state: state.nozzles[RIGHT].target == 200, 5)
    printer.raise_error(CANCELLED)
    assert await link.wait_for(lambda state: state.print_error == CANCELLED, 5)
    assert link.error_text(CANCELLED)
    assert threads == {threading.main_thread()}
    link.stop()
    await unload(hass, entry, printer)


@pytest.fixture
async def slow_link(hass, make_printer, tmp_path):
    """A link whose bambu_lab takes its time with a message about the job until `go_on`: it asks the cloud."""
    from tests.conftest import add_bambu_entry, unload

    printer = make_printer(threaded=True)
    entry = await add_bambu_entry(hass, printer, tmp_path)
    link = PrinterLink(hass, entry.entry_id)
    await link.async_start()
    await wait_until(lambda: link.status is LinkStatus.READY)
    go_on, original = threading.Event(), link._tap.original
    go_on.set()

    def slow(mqtt, userdata, message) -> None:
        if b"gcode_state" in message.payload:
            go_on.wait(10)
        original(mqtt, userdata, message)

    link._tap.original = slow
    yield link, printer, go_on
    go_on.set()
    link.stop()
    await unload(hass, entry, printer)


async def test_the_status_does_not_wait_for_bambu_lab(slow_link) -> None:
    link, printer, go_on = slow_link
    heard = []
    link.listen(lambda: heard.append(link.snapshot().gcode_state))
    go_on.clear()
    printer.report(gcode_state="RUNNING", bed_temper=40.0, device={"bed_temp": 40, "bed": {"info": {"temp": 40}}})
    await wait_until(lambda: "RUNNING" in heard)
    assert link.snapshot().bed_temperature == 25  # that comes from bambu_lab
    go_on.set()
    assert await link.wait_for(lambda state: state.bed_temperature == 40, 5)


async def test_an_error_does_not_show_before_its_text(slow_link, monkeypatch) -> None:
    """Nothing would say later that the text is there: the state of the printer has not changed again."""
    from custom_components.bambu_lab.pybambu import utils

    link, printer, _ = slow_link
    read, asked, found = utils.get_print_error_text, threading.Event(), threading.Event()

    def slowly(*args):  # it is in a packed file
        asked.set()
        found.wait(10)
        return read(*args)

    monkeypatch.setattr(utils, "get_print_error_text", slowly)
    printer.report(print_error=CANCELLED)
    await wait_until(asked.is_set)
    before = link.snapshot().print_error
    found.set()
    assert before == 0
    assert await link.wait_for(lambda state: state.print_error == CANCELLED, 5)
    assert link.error_text(CANCELLED)


async def test_after_a_new_connection_bambu_lab_has_to_know_everything_too(slow_link) -> None:
    link, printer, go_on = slow_link
    printer.drop()
    printer.set_tray(1, 2, no_spool())  # unnoticed
    go_on.clear()
    printer.reconnect()
    printer.report(wifi_signal="-50dBm")
    await wait_until(lambda: link._tap.client._device_confirmed)
    await asyncio.sleep(0.05)  # the whole status is on its way through bambu_lab
    assert_not_ready(link, LinkStatus.STARTING)
    go_on.set()
    await wait_until(lambda: link.status is LinkStatus.READY)
    assert link.snapshot().tray_at(Slot(1, 2)).filled is False


# Sending


async def test_send(printer, link) -> None:
    before = len(printer.published)
    reply = await link.send(HEAT)
    assert reply == Reply("set_nozzle_temp", "success", "success", None, reply.data)
    assert len(printer.published) == before + 1
    first = printer.published[-1]
    assert first == {"print": {**HEAT, "sequence_id": first["print"]["sequence_id"]}}
    assert await link.wait_for(lambda state: state.nozzles[RIGHT].target == 200, 5)

    await link.send({"command": "uiop", "name": "print_error"}, section="system")
    second = printer.published[-1]["system"]
    numbers = [first["print"]["sequence_id"], second["sequence_id"]]
    assert all(isinstance(number, str) for number in numbers)
    assert 0 < int(numbers[0]) < int(numbers[1]) < 20000
    assert "sequence_id" not in HEAT


async def test_sequence_numbers_stay_below_bambu_studio(printer, link, monkeypatch) -> None:
    monkeypatch.setattr(bambu_link, "_sequence", iter([19997, 19998, 19999]))
    for _ in range(3):
        await link.send(HEAT)
    assert [body["sequence_id"] for body in printer.commands("set_nozzle_temp")] == ["19998", "19999", "1"]


@pytest.mark.parametrize(
    ("answer", "values", "words"),
    [
        ({"result": "fail", "reason": "busy"}, {"reason": "busy"}, "busy"),
        ({"result": "FAIL", "reason": ""}, {"reason": ""}, "no reason given"),
        ({"result": "Failed", "reason": "no"}, {"reason": "no"}, "no"),
        (
            {"result": "fail", "reason": "", "err_code": AMS_IS_DRYING, "errno": -9},
            {"reason": "", "code": "0500_C04F", "errno": -9},
            "drying",
        ),
        ({"result": "success", "reason": "", "err_code": 0x05FFFFFF}, {"reason": "", "code": "05FF_FFFF"}, "05FF_FFFF"),
    ],
)
async def test_the_printer_refuses(printer, link, answer, values, words) -> None:
    printer.refuse["set_nozzle_temp"] = answer
    with pytest.raises(Rejected) as rejected:
        await link.send(HEAT)
    notice = rejected.value.notice
    assert notice.code == "printer_refused"
    assert notice.values == {"command": "set_nozzle_temp", **values}
    assert words in notice.message
    assert len(printer.commands("set_nozzle_temp")) == 1
    assert link.snapshot().nozzles[RIGHT].target == 0


async def test_no_answer(printer, link, clock) -> None:
    printer.no_reply.add("set_nozzle_temp")
    before = len(printer.published)
    sending = asyncio.create_task(link.send(HEAT))
    await clock.advance(9)
    assert not sending.done()
    await clock.advance(2)
    assert await sending is None
    assert link._waiting == {}
    # A late answer finds nobody, and nothing is ever sent again.
    printer.deliver({"print": printer.commands("set_nozzle_temp")[0] | {"result": "fail"}})
    await clock.advance(600, step=5)
    assert len(printer.published) == before + 1
    assert link.snapshot().nozzles[RIGHT].target == 200


async def test_nothing_is_sent_later_when_offline(printer, link, clock) -> None:
    printer.drop()
    with pytest.raises(Refused) as refused:
        await link.send(HEAT)
    assert refused.value.notice.values == {"status": "offline"}
    printer.reconnect()
    await clock.advance(120, step=2)
    assert link.status is LinkStatus.READY
    assert printer.commands("set_nozzle_temp") == []


@pytest.mark.parametrize("failure", ["not connected", "error"])
async def test_handing_over_fails(hass, printer, link, bambu_entry, monkeypatch, failure) -> None:
    tried = []

    def publish(message):
        tried.append(message)
        if failure == "error":
            raise OSError("broken pipe")
        return False

    monkeypatch.setattr(coordinator(hass, bambu_entry).client, "publish", publish)
    with pytest.raises(Refused):
        await link.send(HEAT)
    assert len(tried) == 1
    assert link._waiting == {}


async def test_only_the_right_answer_counts(printer, link, clock) -> None:
    printer.no_reply.add("set_nozzle_temp")
    sending = asyncio.create_task(link.send(HEAT))
    await asyncio.sleep(0)
    number = printer.commands("set_nozzle_temp")[0]["sequence_id"]
    failed = {"result": "fail", "reason": "not yours"}
    printer.deliver({"print": {"command": "set_nozzle_temp", "sequence_id": "0", **failed}})
    printer.deliver({"print": {"command": "set_nozzle_temp", "sequence_id": str(int(number) + 1), **failed}})
    printer.deliver({"print": {"command": "select_extruder", "sequence_id": number, **failed}})
    printer.deliver({"print": {"command": "push_status", "msg": 1, "sequence_id": number, **failed}})
    await clock.advance(1)
    assert not sending.done()
    printer.deliver({"print": {"command": "set_nozzle_temp", "sequence_id": number, "result": "success"}})
    printer.deliver({"print": {"command": "set_nozzle_temp", "sequence_id": number, **failed}})
    reply = await sending
    assert (reply.result, reply.reason) == ("success", None)


async def test_two_commands_at_once(printer, link) -> None:
    printer.refuse["select_extruder"] = {"reason": "busy"}
    heated, switched = await asyncio.gather(
        link.send(HEAT), link.send({"command": "select_extruder", "extruder_index": 1}), return_exceptions=True
    )
    assert heated.result == "success"
    assert isinstance(switched, Rejected)


async def test_an_answer_is_not_a_status(hass, printer, link, bambu_entry) -> None:
    """bambu_lab takes over the fields that an answer repeats; the link must not."""
    printer.raise_error(PAUSED_BY_CAMERA)
    printer.no_effect.add("*")
    await link.send(
        {"command": "stop", "print_error": 0, "task_id": "1", "subtask_id": "1", "subtask_name": "other"}
    )
    state = link.snapshot()
    assert (state.print_error, state.task_id, state.subtask_id) == (PAUSED_BY_CAMERA, "6200", "0")
    assert state.subtask_name is None
    assert coordinator(hass, bambu_entry).get_model().print_job.print_error == 0


# Waiting


async def test_wait_for(printer, link, clock) -> None:
    assert await link.wait_for(lambda state: state.idle, 1)
    waiting = asyncio.create_task(link.wait_for(lambda state: state.gcode_state == "PAUSE", 60))
    await clock.advance(5)
    printer.drop()
    await clock.advance(20)
    assert not waiting.done()
    printer.set(gcode_state="PAUSE")
    printer.reconnect()
    await clock.advance(3)
    assert await waiting

    waiting = asyncio.create_task(link.wait_for(lambda state: state.idle, 60))
    await clock.advance(59)
    assert not waiting.done()
    await clock.advance(2)
    assert await waiting is False
    assert link._listeners == []


async def test_listen(hass, printer, link) -> None:
    heard = []
    remove = link.listen(lambda: heard.append(link.status))
    printer.report(print_error=5)
    await hass.async_block_till_done()
    assert heard
    remove()
    remove()
    heard.clear()
    printer.report(print_error=0)
    await hass.async_block_till_done()
    assert heard == []


# Files


async def test_file_on_printer(printer, link) -> None:
    printer.storage.put(FILE, b"x" * 100)
    assert await link.file_on_printer(FILE, 100) is True
    assert await link.file_on_printer(FILE, 99) is False
    assert await link.file_on_printer("cache/other.gcode.3mf", 100) is False
    printer.storage.reachable = False
    assert await link.file_on_printer(FILE, 100) is False


async def test_no_files_without_ftp(hass, printer, link, bambu_entry, tmp_path) -> None:
    printer.storage.put(FILE, b"x")
    coordinator(hass, bambu_entry).client._enable_ftp = False
    assert await link.file_on_printer(FILE, 1) is False
    assert await link.upload(tmp_path / "x", FILE, lambda percent: None) is False


async def test_upload_from_the_cache(hass, printer, link, tmp_path) -> None:
    root = await link.async_prints_root()
    assert root.parts[-2:] == ("MOCK-H2D", "prints")
    assert root.is_relative_to(tmp_path)
    assert await link.async_timelapse_root() == root.parent / "timelapse"
    local = root / FILE
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(b"3mf" * 100_000)

    progress = []

    def report(percent: int) -> None:
        assert threading.current_thread() is threading.main_thread()
        progress.append(percent)

    printer.storage.hold(40)
    uploading = asyncio.create_task(link.upload(local, FILE, report))
    await wait_until(lambda: progress and progress[-1] >= 40)
    assert not uploading.done()
    assert max(progress) < 50
    printer.storage.go_on()
    assert await uploading is True
    await hass.async_block_till_done()
    assert progress == sorted(set(progress))
    assert progress[-1] == 100
    assert len(progress) <= 101
    assert printer.storage.files["/" + FILE] == local.read_bytes()
    assert await link.file_on_printer(FILE, 300_000)


async def test_upload_that_fails_or_is_given_up(hass, printer, link, tmp_path) -> None:
    local = tmp_path / "new.gcode.3mf"
    local.write_bytes(b"3mf" * 100_000)
    progress = []
    printer.storage.fail_uploads = True
    assert await link.upload(local, "cache/new.gcode.3mf", progress.append) is False
    assert not await link.file_on_printer("cache/new.gcode.3mf", 300_000)

    printer.storage.fail_uploads = False
    printer.storage.hold(20)
    uploading = asyncio.create_task(link.upload(local, "cache/new.gcode.3mf", progress.append))
    await wait_until(printer.storage.held.is_set)
    uploading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await uploading
    seen = list(progress)
    printer.storage.go_on()
    await wait_until(lambda: len(printer.storage.files.get("/cache/new.gcode.3mf", b"")) == 300_000)
    await hass.async_block_till_done()
    assert progress == seen


async def test_media_path_is_served_by_bambu_lab(hass, hass_client, link) -> None:
    name = "cache/123456-Test cube #1 100%.png"
    picture = await link.async_prints_root() / name
    picture.parent.mkdir(parents=True, exist_ok=True)
    picture.write_bytes(b"picture")
    path = link.media_path("prints", name)
    assert path == "/api/bambu_lab/file_cache/MOCK-H2D/prints/cache/123456-Test%20cube%20%231%20100%25.png"
    client = await hass_client()
    response = await client.get(path)
    assert (response.status, await response.read()) == (200, b"picture")


def test_the_options_of_bambu_lab_are_never_touched() -> None:
    source = Path(bambu_link.__file__).read_text()
    assert ".options" not in source
    assert "as_dict" not in source


async def test_no_secrets_in_the_log(hass, link, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    await link.send(HEAT)
    ours = [record for record in caplog.records if "bambu_control" in record.name]
    assert ours == []


# The simulated printer: what the other tests build on


async def until(link: PrinterLink, predicate) -> None:
    assert await link.wait_for(predicate, 10)


async def test_simulated_temperatures(printer, link) -> None:
    await link.send({"command": "set_nozzle_temp", "extruder_index": 1, "target_temp": 220})
    await link.send({"command": "set_bed_temp", "temp": 60})
    await link.send({"command": "set_ctt", "ctt_val": 45})
    await until(link, lambda s: (s.nozzles[LEFT].target, s.bed_target, s.chamber_target) == (220, 60, 45))
    await until(link, lambda s: (s.nozzles[LEFT].temperature, s.bed_temperature) == (220, 60))
    await until(link, lambda s: s.chamber_temperature == 45)
    assert link.snapshot().nozzles[RIGHT].target == 0
    reply = await link.send({"command": "set_ctt", "ctt_val": 30})
    assert (reply.result, reply.data["errno"]) == ("success", -4)
    await until(link, lambda s: s.chamber_target == 0)
    await link.send({"command": "gcode_line", "param": "M140 S0\n"})
    await until(link, lambda s: s.bed_target == 0 and s.bed_temperature == 25)


async def test_simulated_nozzle_switch(printer, link) -> None:
    printer.pace = 0.01
    await link.send({"command": "select_extruder", "extruder_index": 1})
    await until(link, lambda s: s.switching and s.active_nozzle is None)
    with pytest.raises(Rejected, match="busy"):
        await link.send({"command": "select_extruder", "extruder_index": 0})
    await until(link, lambda s: s.active_nozzle == LEFT and not s.switching)
    printer.report(gcode_state="RUNNING")
    with pytest.raises(Rejected, match="printing"):
        await link.send({"command": "select_extruder", "extruder_index": 0})


async def test_simulated_load_and_unload(printer, link) -> None:
    await link.send(change(0, 1))
    await until(link, lambda s: s.filament_moving)
    await until(link, lambda s: s.nozzles[LEFT].loaded == Slot(0, 1) and not s.filament_moving)
    assert link.snapshot().active_nozzle == LEFT
    assert link.snapshot().nozzles[RIGHT].loaded == Slot(1, 2)

    await link.send(change(1, 0))  # another tray in the right nozzle: out, then in
    await until(link, lambda s: s.filament_moving and s.nozzles[RIGHT].has_filament is False)
    await until(link, lambda s: s.nozzles[RIGHT].loaded == Slot(1, 0) and not s.filament_moving)

    await link.send(change(1, 255))
    await until(link, lambda s: s.nozzles[RIGHT].has_filament is False and not s.filament_moving)
    assert printer.status["ams_status"] == 0x0300  # the left one is still loaded
    await link.send(change(0, 255))
    await until(link, lambda s: s.nozzles[LEFT].has_filament is False and not s.filament_moving)
    assert printer.status["ams_status"] == 0
    assert link.snapshot().nozzles[LEFT].target == 0


async def test_simulated_refusals_of_a_filament_change(printer, link) -> None:
    printer.dry(0, 60)
    with pytest.raises(Rejected) as rejected:
        await link.send(change(0, 0))
    assert rejected.value.notice.values["code"] == "0500_C04F"
    with pytest.raises(Rejected, match="empty"):
        printer.dry(0, 0)
        await link.send(change(0, 2))


@pytest.mark.parametrize(("unit", "side", "number"), [(254, LEFT, 1), (255, RIGHT, 0)])
async def test_simulated_external_spool(printer, link, unit, side, number) -> None:
    await link.send(change(unit, 0))
    await until(link, lambda s: s.print_error == FEED_BY_HAND[number])
    assert link.snapshot().filament_moving
    await link.send({"command": "ams_control", "param": "resume"})  # try again
    await until(link, lambda s: s.print_error == 0)
    await until(link, lambda s: s.print_error == FEED_BY_HAND[number])
    await link.send({"command": "ams_control", "param": "done"})
    await until(link, lambda s: s.nozzles[side].loaded == Slot(unit, 0) and not s.filament_moving)
    assert link.snapshot().print_error == 0


async def test_simulated_calibration(printer, link) -> None:
    await link.send({"command": "calibration", "option": 2 | 4})
    await until(link, lambda s: s.calibrating and s.gcode_state == "RUNNING")
    with pytest.raises(Rejected):
        await link.send({"command": "calibration", "option": 2})
    await until(link, lambda s: s.gcode_state == "FINISH")
    assert link.snapshot().calibrating is False
    with pytest.raises(Rejected):
        await link.send({"command": "calibration", "option": 1})


async def test_simulated_print(hass, printer, link) -> None:
    printer.storage.put(FILE, b"x" * 123456)
    task = link.snapshot().task_id
    printer.pace = 0.01
    await link.send(START)
    await until(link, lambda s: s.gcode_state == "PREPARE")
    state = link.snapshot()
    assert state.task_id == str(int(task) + 1)
    assert (state.subtask_name, state.mapping) == ("123456-Test cube", (65535, 258))
    printer.pace = 0.002
    await until(link, lambda s: s.gcode_state == "RUNNING")
    assert link.snapshot().gcode_file == "/data/Metadata/plate_1.gcode"

    with pytest.raises(Rejected) as rejected:
        await link.send(START)
    assert rejected.value.notice.values["code"] == "0500_4004"
    assert printer.violations == ["project_file: sent while a job exists"]
    printer.violations.clear()

    await link.send({"command": "pause", "param": ""})
    await until(link, lambda s: s.paused)
    await link.send({"command": "resume", "param": ""})
    await until(link, lambda s: s.gcode_state == "RUNNING")
    printer.finish()
    assert link.snapshot().gcode_state == "FINISH"
    await hass.async_block_till_done()


async def test_simulated_print_with_other_filament_and_layers(printer, link) -> None:
    printer.storage.put(FILE, b"x")
    printer.layers, printer.layer_seconds = 5, 1
    await link.send(START | {"ams_mapping": [0], "ams_mapping2": [{"ams_id": 0, "slot_id": 0}]})
    await until(link, lambda s: s.filament_moving)
    await until(link, lambda s: s.gcode_state == "RUNNING" and s.nozzles[LEFT].loaded == Slot(0, 0))
    await until(link, lambda s: s.gcode_state == "FINISH")
    assert printer.status["layer_num"] == 5


async def test_simulated_start_of_a_missing_file(printer, link) -> None:
    await link.send(START)
    await until(link, lambda s: s.gcode_state == "FAILED" and s.print_error == FILE_MISSING)
    with pytest.raises(Rejected):  # the old error blocks the next start
        await link.send(START)
    await link.send({"command": "clean_print_error", "subtask_id": "0", "print_error": FILE_MISSING})
    await until(link, lambda s: s.print_error == 0)


async def test_simulated_trouble_in_a_print(printer, link, clock) -> None:
    printer.storage.put(FILE, b"x")
    printer.fault = PAUSED_BY_CAMERA
    await link.send(START)
    await until(link, lambda s: s.paused and s.print_error == PAUSED_BY_CAMERA)

    await link.send({"command": "resume", "param": ""})
    await until(link, lambda s: s.gcode_state == "RUNNING")
    await until(link, lambda s: s.paused and s.print_error == PAUSED_BY_CAMERA)  # there it is again

    ignore = {"command": "ignore", "param": "reserve", "job_id": "0"}
    unread = asyncio.create_task(link.send(ignore | {"err": "05008051"}))
    await clock.advance(12)
    assert await unread is None
    assert link.snapshot().paused

    await link.send(ignore | {"err": str(PAUSED_BY_CAMERA)})
    await until(link, lambda s: s.gcode_state == "RUNNING" and s.print_error == 0)
    await clock.advance(10)
    assert link.snapshot().gcode_state == "RUNNING"

    printer.raise_error(PAUSED_BY_CAMERA)
    await link.send({"command": "clean_print_error", "subtask_id": "0", "print_error": PAUSED_BY_CAMERA})
    await until(link, lambda s: s.print_error == 0)
    assert link.snapshot().paused

    await link.send({"command": "stop", "param": ""})
    await until(link, lambda s: s.gcode_state == "FAILED" and s.print_error == CANCELLED)
    await until(link, lambda s: s.idle and s.print_error == 0)


async def test_simulated_command_without_effect(printer, link, clock) -> None:
    printer.no_effect.add("select_extruder")
    assert (await link.send({"command": "select_extruder", "extruder_index": 1})).result == "success"
    await clock.advance(30)
    assert link.snapshot().active_nozzle == RIGHT


async def test_simulated_printer_notes_dangerous_messages(printer, link) -> None:
    printer.storage.put(FILE, b"x")
    await link.send(START | {"use_ams": 1, "ams_mapping": [-1, 254]})
    assert printer.violations == [
        "project_file: use_ams is not true or false",
        "project_file: mapping [-1, 254] [{'ams_id': 255, 'slot_id': 255}, {'ams_id': 1, 'slot_id': 2}]",
    ]
    printer.violations.clear()


async def test_a_command_of_bambu_lab_itself(hass, printer, link) -> None:
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": "light.h2d_mock_h2d_chamber_light"}, blocking=True
    )
    await wait_until(lambda: printer.status["lights_report"][0]["mode"] == "off")
    assert printer.commands("ledctrl", "system")
