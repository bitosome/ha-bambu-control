"""Bambu Control in Home Assistant: setup, sensors, printers that come and go, repairs, diagnostics."""

from __future__ import annotations

from homeassistant.config_entries import SOURCE_USER, ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import MATCH_ALL, EntityCategory
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry

from custom_components.bambu_control import bambu_link
from custom_components.bambu_control.const import CONF_ALLOW_UNTESTED, DOMAIN
from tests.conftest import add_bambu_entry, unload, wait_until
from tests.fake_printer import entry_data

SENSORS = ("control", "print_start", "printer_error")


def sensor(hass, key: str, serial: str = "MOCK-H2D"):
    """Return the state of one of our sensors."""
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{serial}_{key}")
    return hass.states.get(entity_id) if entity_id else None


def issues(hass) -> dict[str, ir.IssueEntry]:
    return {issue_id: issue for (domain, issue_id), issue in ir.async_get(hass).issues.items() if domain == DOMAIN}


async def shows(hass, key: str, value: str, serial: str = "MOCK-H2D") -> None:
    await wait_until(lambda: (state := sensor(hass, key, serial)) is not None and state.state == value)


async def drop(printer, clock) -> None:
    """Lose the connection. Nobody calls back for that, so it shows after a few seconds."""
    printer.drop()
    await clock.advance(16)


@pytest.fixture
def fresh_entry(hass) -> MockConfigEntry:
    """Bambu Control's entry, not set up yet."""
    entry = MockConfigEntry(domain=DOMAIN, title="Bambu Control")
    entry.add_to_hass(hass)
    return entry


# Sensors


async def test_sensors_are_on_the_printer(hass, control) -> None:
    registry = er.async_get(hass)
    for key in SENSORS:
        entity = registry.async_get(registry.async_get_entity_id("sensor", DOMAIN, f"MOCK-H2D_{key}"))
        assert entity.device_id == control.device.id
        assert (entity.translation_key, entity.entity_category) == (key, EntityCategory.DIAGNOSTIC)
        state = hass.states.get(entity.entity_id)
        assert MATCH_ALL in state.state_info["unrecorded_attributes"]
    # The device still belongs to bambu_lab alone.
    assert dr.async_get(hass).async_get(control.device.id).config_entry_id == control.link.entry_id
    assert control.control_entity_id == sensor(hass, "control").entity_id


async def test_control_sensor(hass, control) -> None:
    state = sensor(hass, "control")
    assert state.state == "ready"
    attributes = dict(state.attributes)
    assert (attributes["api_version"], attributes["version"], attributes["bambu_lab_version"]) == (1, "0.1.0", "3.0.2")
    assert attributes["supports"] == [
        "start_print", "nozzle_temperature", "bed_temperature", "chamber_temperature", "select_nozzle",
        "load_filament", "unload_filament", "answer_error", "calibrate_bed_leveling", "calibrate_vibration",
        "calibrate_motor_noise", "calibrate_nozzle_offset", "calibrate_high_temperature_bed",
    ]  # fmt: skip
    assert attributes["limits"] == {"nozzle": 350, "bed": 120, "chamber": 65}
    assert attributes["nozzles"] == {side: {"diameter": 0.4, "flow": "standard"} for side in ("left", "right")}
    assert attributes["blocked"] == []


async def test_control_sensor_says_what_blocks_a_print(hass, control, printer, clock) -> None:
    """The card asks for its plan again when this changes. Nothing else shows an update or an AMS set-up."""

    async def blocked(*codes: str) -> None:
        await wait_until(lambda: sensor(hass, "control").attributes["blocked"] == list(codes))

    printer.report(upgrade_state={"dis_state": 2, "status": "FLASHING", "progress": "40"})
    await blocked("printer_busy")
    printer.report(upgrade_state={"dis_state": 3})
    await blocked()
    printer.report(ams={"cali_stat": 1})
    await blocked("filament_moving")
    printer.report(ams={"cali_stat": 0})
    await blocked()
    printer.report(gcode_state="RUNNING")
    await blocked("printer_busy")
    await drop(printer, clock)
    await blocked()
    assert sensor(hass, "control").state == "offline"


async def test_control_sensor_follows_the_connection(hass, control, printer, bambu_entry, clock) -> None:
    printer.set_nozzle(0, "HH01", 0.6)
    await wait_until(lambda: sensor(hass, "control").attributes["nozzles"]["right"]["flow"] == "high_flow")
    await drop(printer, clock)
    await shows(hass, "control", "offline")
    # What is known of the printer stays, so that the card does not lose its pages.
    assert sensor(hass, "control").attributes["nozzles"]["right"] == {"diameter": 0.6, "flow": "high_flow"}
    assert "answer_error" in sensor(hass, "control").attributes["supports"]
    printer.reconnect()
    await shows(hass, "control", "ready")
    await hass.config_entries.async_unload(bambu_entry.entry_id)
    await shows(hass, "control", "unavailable_integration")
    assert sensor(hass, "print_start").state == "idle"


async def test_a_silent_printer_is_noticed(hass, control, printer, clock) -> None:
    printer.silent = True
    await clock.advance(110)
    assert sensor(hass, "control").state == "offline"


async def test_printer_error_sensor(hass, control, printer, clock) -> None:
    state = sensor(hass, "printer_error")
    assert (state.state, state.attributes["message"], state.attributes["actions"]) == ("none", None, [])
    printer.raise_error(0x05008051)
    await shows(hass, "printer_error", "0500_8051")
    state = sensor(hass, "printer_error")
    assert "plate" in state.attributes["message"].lower()
    assert state.attributes["actions"] == [
        {"action": "ignore", "at_printer": False},
        {"action": "resume", "at_printer": True},
    ]
    printer.raise_error(0x03008044)  # fire alarm
    await shows(hass, "printer_error", "0300_8044")
    assert sensor(hass, "printer_error").attributes["actions"] == []
    printer.raise_error(0x01020304)  # nobody knows it
    await shows(hass, "printer_error", "0102_0304")
    assert sensor(hass, "printer_error").attributes["message"] is None
    await drop(printer, clock)
    await shows(hass, "printer_error", "unavailable")


async def test_sensors_are_written_only_when_they_change(hass, control, printer) -> None:
    written = []
    for event_type in ("state_changed", "state_reported"):
        hass.bus.async_listen(
            event_type,
            callback(lambda event: written.append(event.data["entity_id"])),
            event_filter=callback(lambda data: True),
        )
    printer.report(bed_temper=33.0, mc_percent=5)
    printer.set_extruder(0, temp=220 << 16 | 218)
    await wait_until(lambda: control.state.nozzles["right"].temperature == 218)
    await hass.async_block_till_done()
    ours = {sensor(hass, key).entity_id for key in SENSORS}
    assert not ours & set(written)

    control.start.state = "uploading"
    control.changed()
    await hass.async_block_till_done()
    assert ours & set(written) == {sensor(hass, "print_start").entity_id, control.control_entity_id}
    written.clear()
    control.start.attributes["progress"] = 12
    control.changed()
    state = sensor(hass, "print_start")
    assert (state.state, state.attributes["progress"]) == ("uploading", 12)
    await hass.async_block_till_done()
    assert ours & set(written) == {state.entity_id}
    control.start.state = "idle"


async def test_a_renamed_sensor_goes_on(hass, control, printer, clock) -> None:
    er.async_get(hass).async_update_entity(control.control_entity_id, new_entity_id="sensor.mine")
    await hass.async_block_till_done()
    assert control.control_entity_id == "sensor.mine"
    await drop(printer, clock)
    await wait_until(lambda: hass.states.get("sensor.mine").state == "offline")


# Printers that come and go


async def test_no_printer_at_first(hass, fresh_entry, make_printer, tmp_path) -> None:
    assert await hass.config_entries.async_setup(fresh_entry.entry_id)
    assert fresh_entry.runtime_data.by_entry == {}
    printer = make_printer()
    bambu = await add_bambu_entry(hass, printer, tmp_path)
    await shows(hass, "control", "ready")
    await shows(hass, "printer_error", "none")
    assert await hass.config_entries.async_unload(fresh_entry.entry_id)
    await unload(hass, bambu, printer)


async def test_a_second_printer_comes_and_goes(hass, control_entry, control, make_printer, tmp_path) -> None:
    second = make_printer("MOCK-TWO")
    entry = await add_bambu_entry(hass, second, tmp_path)
    await shows(hass, "control", "ready", "MOCK-TWO")
    other = control_entry.runtime_data.by_entry[entry.entry_id]
    data = {"device_id": other.device.id, "bed": 45}
    await hass.services.async_call(DOMAIN, "set_temperatures", data, blocking=True)
    assert (other.link.snapshot().bed_target, control.link.snapshot().bed_target) == (45, 0)

    second.require_signing()
    await shows(hass, "control", "signing_required", "MOCK-TWO")
    assert list(issues(hass)) == [f"signing_required_{entry.entry_id}"]

    await unload(hass, entry, second)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert list(control_entry.runtime_data.by_entry) == [control.link.entry_id]
    ours = er.async_entries_for_config_entry(er.async_get(hass), control_entry.entry_id)
    assert {entity.unique_id for entity in ours} == {f"MOCK-H2D_{key}" for key in SENSORS}
    assert issues(hass) == {}
    assert sensor(hass, "control").state == "ready"


async def test_a_printer_removed_while_we_were_not_loaded(hass, control_entry, control, bambu_entry, printer) -> None:
    await hass.config_entries.async_unload(control_entry.entry_id)
    await unload(hass, bambu_entry, printer)
    await hass.config_entries.async_remove(bambu_entry.entry_id)
    await hass.config_entries.async_setup(control_entry.entry_id)
    await hass.async_block_till_done()
    assert er.async_entries_for_config_entry(er.async_get(hass), control_entry.entry_id) == []


async def test_reload_of_bambu_lab(hass, control, bambu_entry, printer) -> None:
    await hass.config_entries.async_reload(bambu_entry.entry_id)
    await shows(hass, "control", "ready")
    printer.raise_error(0x05008051)
    await shows(hass, "printer_error", "0500_8051")


async def test_bambu_lab_disabled(hass, control, control_entry, bambu_entry) -> None:
    await hass.config_entries.async_set_disabled_by(bambu_entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(control_entry.entry_id)
    assert control_entry.state is ConfigEntryState.LOADED
    await hass.config_entries.async_set_disabled_by(bambu_entry.entry_id, None)
    await wait_until(lambda: control_entry.runtime_data.by_entry[bambu_entry.entry_id].link.status == "ready")


async def test_unload_and_load_again(hass, control, control_entry, printer) -> None:
    link = control.link
    assert await hass.config_entries.async_unload(control_entry.entry_id)
    await hass.async_block_till_done()
    assert (link._tap, link._listeners, control._listeners) == (None, [], [])
    assert sensor(hass, "control").state == "unavailable"
    assert await hass.config_entries.async_setup(control_entry.entry_id)
    await shows(hass, "control", "ready")
    assert await hass.config_entries.async_remove(control_entry.entry_id)
    assert sensor(hass, "control") is None


# Setup and options


async def test_setup_asks_nothing(hass, bambu_entry) -> None:
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert (flow["type"], flow["title"], flow["data"]) == (FlowResultType.CREATE_ENTRY, "Bambu Control", {})
    await shows(hass, "control", "ready")
    again = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert (again["type"], again["reason"]) == (FlowResultType.ABORT, "single_instance_allowed")
    await hass.config_entries.async_unload(flow["result"].entry_id)


async def test_setup_without_a_printer(hass, make_printer) -> None:
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert (flow["type"], flow["reason"]) == (FlowResultType.ABORT, "no_printer")


async def test_untested_version_and_its_option(hass, bambu_entry, fresh_entry, printer, monkeypatch) -> None:
    monkeypatch.setattr(bambu_link, "TESTED_BAMBU_LAB", frozenset({"3.0.1"}))
    monkeypatch.setattr("custom_components.bambu_control.issues.TESTED_BAMBU_LAB", frozenset({"3.0.1"}))
    assert await hass.config_entries.async_setup(fresh_entry.entry_id)
    await shows(hass, "control", "untested_version")
    assert sensor(hass, "control").attributes["supports"] == []
    issue = issues(hass)["untested_version"]
    assert issue.translation_placeholders == {"version": "3.0.2", "tested": "3.0.1"}
    assert (issue.is_fixable, issue.severity) == (False, ir.IssueSeverity.WARNING)

    flow = await hass.config_entries.options.async_init(fresh_entry.entry_id)
    assert (flow["type"], flow["step_id"]) == (FlowResultType.FORM, "init")
    result = await hass.config_entries.options.async_configure(flow["flow_id"], {CONF_ALLOW_UNTESTED: True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await shows(hass, "control", "ready")  # reloaded by itself
    assert issues(hass) == {}
    data = {"device_id": fresh_entry.runtime_data.by_entry[bambu_entry.entry_id].device.id, "bed": 45}
    await hass.services.async_call(DOMAIN, "set_temperatures", data, blocking=True)
    assert len(printer.commands("set_bed_temp")) == 1

    flow = await hass.config_entries.options.async_init(fresh_entry.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], {CONF_ALLOW_UNTESTED: False})
    await shows(hass, "control", "untested_version")
    assert list(issues(hass)) == ["untested_version"]
    await hass.config_entries.async_unload(fresh_entry.entry_id)


@pytest.mark.parametrize("moved", ["the coordinator", "all of them"])
async def test_a_version_that_keeps_its_coordinator_elsewhere(hass, bambu_entry, fresh_entry, monkeypatch, moved) -> None:
    monkeypatch.setattr(bambu_link, "TESTED_BAMBU_LAB", frozenset({"3.0.1"}))
    with monkeypatch.context() as elsewhere:
        if moved == "all of them":
            elsewhere.setitem(hass.data, "bambu_lab", object())
        else:
            elsewhere.delitem(hass.data["bambu_lab"], bambu_entry.entry_id)
        assert await hass.config_entries.async_setup(fresh_entry.entry_id)
        await shows(hass, "control", "untested_version")
        assert list(issues(hass)) == ["untested_version"]
        await hass.config_entries.async_unload(fresh_entry.entry_id)


async def test_developer_mode_issue(hass, control, bambu_entry, printer, clock) -> None:
    printer.require_signing()
    await shows(hass, "control", "signing_required")
    issue = issues(hass)[f"signing_required_{bambu_entry.entry_id}"]
    assert issue.translation_key == "signing_required"
    await drop(printer, clock)  # nobody knows now
    await shows(hass, "control", "offline")
    assert len(issues(hass)) == 1
    printer.require_signing(False)
    printer.reconnect()
    await shows(hass, "control", "ready")
    assert issues(hass) == {}


async def test_no_developer_mode_issue_for_a_printer_without_commands(
    hass, printer, fresh_entry, tmp_path, monkeypatch
) -> None:
    """Turning on Developer LAN mode would loosen its protection for nothing."""
    data, version = entry_data(printer), printer._version()
    data["data"]["device_type"] = "P2S"
    version["module"][0]["product_name"] = "Bambu Lab P2S"
    monkeypatch.setattr(printer, "_version", lambda: version)
    monkeypatch.setattr("tests.fake_printer.entry_data", lambda _printer: data)
    bambu = await add_bambu_entry(hass, printer, tmp_path)
    assert await hass.config_entries.async_setup(fresh_entry.entry_id)
    await shows(hass, "control", "ready")
    assert sensor(hass, "control").attributes["supports"] == []
    printer.require_signing()
    await shows(hass, "control", "signing_required")
    assert issues(hass) == {}
    await hass.config_entries.async_unload(fresh_entry.entry_id)
    await unload(hass, bambu, printer)


async def test_the_version_issue_goes_with_the_last_printer(hass, bambu_entry, fresh_entry, printer, monkeypatch) -> None:
    monkeypatch.setattr(bambu_link, "TESTED_BAMBU_LAB", frozenset({"3.0.1"}))
    assert await hass.config_entries.async_setup(fresh_entry.entry_id)
    await shows(hass, "control", "untested_version")
    assert list(issues(hass)) == ["untested_version"]
    await unload(hass, bambu_entry, printer)
    assert list(issues(hass)) == ["untested_version"]  # it may come back
    await hass.config_entries.async_remove(bambu_entry.entry_id)
    await hass.async_block_till_done()
    assert fresh_entry.runtime_data.by_entry == {}
    assert issues(hass) == {}
    await hass.config_entries.async_unload(fresh_entry.entry_id)


# Diagnostics


async def test_diagnostics(hass, hass_client, control, control_entry, printer) -> None:
    printer.report(subtask_name="123456-Test cube", gcode_state="PAUSE", print_error=0x05008051)
    await wait_until(lambda: control.state.paused)
    assert await async_setup_component(hass, "diagnostics", {})
    data = await get_diagnostics_for_config_entry(hass, hass_client, control_entry)
    (shown,) = data["printers"]
    assert (data["version"], data["tested_bambu_lab"], data["options"]) == ("0.1.0", ["3.0.2"], {})
    assert (shown["serial"], shown["status"], shown["bambu_lab_version"]) == ("**REDACTED**", "ready", "3.0.2")
    assert (shown["last_known"]["gcode_state"], shown["last_known"]["print_error"]) == ("PAUSE", "0500_8051")
    assert len(shown["last_known"]["trays"]) == 10
    text = str(data)
    for private in ("MOCK", "Test cube", "sensor.", control.device.id, "192.168", "access", "#"):
        assert private not in text
