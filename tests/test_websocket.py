"""The two reads, through the real WebSocket client, and the whole way from the list to the running print."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import json

from homeassistant.auth.permissions import PolicyPermissions
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
import pytest

from custom_components.bambu_control import media
from tests.conftest import wait_until
from tests.fake_printer import spool
from tests.print_files import Filament, SlicedPlate, png, save_print
from tests.test_services import tray
from tests.test_setup import sensor

NIGHT = datetime(2026, 1, 30, 8, 0, tzinfo=UTC)


@pytest.fixture
async def root(control):
    return await control.link.async_prints_root()


class Card:
    """Talks to Home Assistant like the card does."""

    def __init__(self, client, device_id: str) -> None:
        self.client = client
        self.device_id = device_id

    async def ask(self, **message) -> dict:
        await self.client.send_json_auto_id(message)
        while (answer := await self.client.receive_json())["type"] != "result":
            pass
        return answer

    async def read(self, kind: str, **data) -> dict:
        answer = await self.ask(type=f"bambu_control/{kind}", **{"device_id": self.device_id, **data})
        assert answer["success"], answer
        return answer["result"]

    async def error(self, kind: str, **data) -> dict:
        answer = await self.ask(type=f"bambu_control/{kind}", **{"device_id": self.device_id, **data})
        assert not answer["success"]
        return answer["error"]

    async def act(self, service: str, **data) -> dict:
        return await self.ask(
            type="call_service",
            domain="bambu_control",
            service=service,
            service_data={"device_id": self.device_id, **data},
            return_response=True,
        )


@pytest.fixture
async def card(hass, hass_ws_client, control) -> Card:
    return Card(await hass_ws_client(hass), control.device.id)


@pytest.fixture
async def other_card(hass, hass_ws_client, hass_read_only_access_token, control) -> Card:
    """The card of a user who may read but not control."""
    return Card(await hass_ws_client(hass, hass_read_only_access_token), control.device.id)


# The list


async def test_prints(hass, card, control, root, hass_client_no_auth) -> None:
    await hass.config.async_set_time_zone("Europe/Tallinn")
    plate = SlicedPlate(
        index=2,
        name="Lid",
        filaments=[Filament(1, "PLA", "#FFFFFF", "9.5", nozzle=1), Filament(3, "PETG", "#000000", "15.25")],
        project_filaments=4,
    )
    newest = save_print(root, "Box_Lid", [plate], saved_at=NIGHT)
    older = save_print(root, "Fan", [SlicedPlate(bed=None)], side_files=False, saved_at=NIGHT.replace(day=29))
    (root / "cache" / "9-Broken.gcode.3mf").write_bytes(b"not a zip")
    videos = root.parent / "timelapse"
    videos.mkdir()
    (videos / "video_2026-12-30_14-00-00.mp4").write_bytes(b"film")
    (videos / "video_2026-12-30_14-00-00.jpg").write_bytes(b"still")

    result = await card.read("prints")
    assert result.keys() == {"prints", "timelapses", "skipped"}
    assert result["skipped"] == 1
    first, second = result["prints"]
    picture = first.pop("picture")
    assert first == {
        "path": f"cache/{newest.name}",
        "title": "Box",
        "plate_name": "Lid",
        "plate": 2,
        "saved_at": "2026-01-30T10:00:00+02:00",
        "size": newest.stat().st_size,
        "seconds": 3600,
        "grams": 24.75,
        "filaments": [
            {"filament": 1, "type": "PLA", "color": "#FFFFFF", "grams": 9.5, "nozzle": "left"},
            {"filament": 3, "type": "PETG", "color": "#000000", "grams": 15.25, "nozzle": "right"},
        ],
        "plate_type": "textured_plate",
        "plate_type_name": "Textured PEI plate",
        "objects": 3,
        "problem": None,
    }
    assert (second["path"], second["picture"]) == (f"cache/{older.name}", None)
    assert second["plate_type"] == "textured_plate"  # from the project's settings

    (video,) = result["timelapses"]
    assert video.keys() == {"id", "title", "saved_at", "size", "picture", "url"}
    assert (video["id"], video["title"], video["size"]) == ("video_2026-12-30_14-00-00.mp4", "Timelapse", 4)

    browser = await hass_client_no_auth()
    for address, content in (
        (picture, newest.with_suffix(".png").read_bytes()),
        (video["picture"], b"still"),
        (video["url"], b"film"),
    ):
        response = await browser.get(address)
        assert (response.status, await response.read()) == (200, content)
        assert (await browser.get(address.split("?")[0])).status == 401

    # The same addresses again, so that the browser finds the pictures in its cache.
    again = await card.read("prints")
    assert again["prints"][0]["picture"] == picture
    assert again["timelapses"] == [video]


async def test_names_that_need_care_in_an_address(card, root, hass_client_no_auth) -> None:
    names = ["Test cube #1 100%", "what now", "Größe ø & Co = +1", "50%25 a;b"]
    for name in names:
        save_print(root, name)
    result = await card.read("prints")
    assert {item["title"] for item in result["prints"]} == set(names)
    browser = await hass_client_no_auth()
    for item in result["prints"]:
        assert item["picture"].isascii() and not {" ", "#"} & set(item["picture"])
        assert (await browser.get(item["picture"])).status == 200


async def test_no_saved_prints(card, root) -> None:
    assert not root.exists()
    assert await card.read("prints") == {"prints": [], "timelapses": [], "skipped": 0}


async def test_what_can_never_start(card, root, printer, control, clock, bambu_entry, hass) -> None:
    good = save_print(root, "Good")
    flow = save_print(root, "Flow", [SlicedPlate(filaments=[Filament(flow="High Flow")])])

    async def problems() -> dict:
        return {item["path"]: item["problem"] for item in (await card.read("prints"))["prints"]}

    shown = await problems()
    assert shown[f"cache/{good.name}"] is None
    why = shown[f"cache/{flow.name}"]
    assert why.keys() == {"code", "message"} and why["code"] == "nozzle_flow"

    printer.drop()
    shown = await problems()
    assert shown[f"cache/{good.name}"] == {"code": "not_ready", "message": "The printer is offline."}
    assert shown[f"cache/{flow.name}"] == why  # that will not change when it is back
    control.state = None  # not seen since Home Assistant has started
    assert {item["code"] for item in (await problems()).values()} == {"not_ready"}

    await hass.config_entries.async_unload(bambu_entry.entry_id)
    error = await card.error("prints")
    assert (error["code"], error["message"]) == ("not_ready", "The Bambu Lab integration is not loaded.")
    assert (error["translation_domain"], error["translation_key"]) == ("bambu_control", "not_ready")


async def test_addresses_are_renewed_after_half_their_life(hass, control, monkeypatch) -> None:
    now = 1_800_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    signer = media.SignedMedia(hass)
    path = control.link.media_path("prints", "cache/a.png")
    first = signer.sign(path)
    assert first.startswith(f"{path}?authSig=")
    now += 12 * 3600 - 1
    assert signer.sign(path) == first
    now += 2
    second = signer.sign(path)
    assert second != first
    assert signer.sign(path) == second
    now += 25 * 3600
    signer.sign(control.link.media_path("prints", "cache/b.png"))
    assert len(signer._known) == 1  # deleted files are forgotten


# The plan


async def test_plan(card, control, root, printer) -> None:
    file = save_print(root, "Box")
    listed = (await card.read("prints"))["prints"][0]
    plan = await card.read("plan", path=f"cache/{file.name}", plate=1)
    assert plan.keys() == {"print", "filaments", "blocked", "warnings"}
    assert plan["print"] == listed
    (filament,) = plan["filaments"]
    trays = filament.pop("trays")
    assert filament == {
        "filament": 1, "type": "PETG", "color": "#000000", "grams": 24.75, "nozzle": "right",
        "suggested": tray(control, 1, 2),
    }  # fmt: skip
    assert [(item["ams"], item["tray"], item["external"], item["fits"], item["reason"]) for item in trays] == [
        (2, 1, None, False, "material"),
        (2, 2, None, True, None),
        (2, 3, None, True, None),
        (2, 4, None, False, "unknown_material"),
        (None, None, "right", False, "unknown_material"),
    ]
    assert trays[2] == {
        "entity_id": tray(control, 1, 2), "ams": 2, "tray": 3, "external": None, "type": "PETG",
        "name": trays[2]["name"], "color": "#000000", "remain": 71, "fits": True, "reason": None, "warnings": [],
    }  # fmt: skip
    assert [item["code"] for item in trays[1]["warnings"]] == ["color_differs"]
    assert (plan["blocked"], plan["warnings"]) == ([], [])

    printer.open_door()
    printer.dry(1, 60)
    plan = await card.read("plan", path=f"cache/{file.name}", plate=1)
    assert [item["code"] for item in plan["blocked"]] == ["no_tray"]
    assert [item["code"] for item in plan["warnings"]] == ["door_open"]
    assert plan["filaments"][0]["suggested"] is None
    assert plan["blocked"][0].keys() == plan["warnings"][0].keys() == {"code", "message"}


async def test_plan_looks_at_the_printer_itself(card, control, root, printer) -> None:
    file = save_print(root, "Box")
    printer.report(gcode_state="RUNNING")
    await wait_until(lambda: control.link.snapshot().gcode_state == "RUNNING")
    control.state = None  # what the sensors know does not count
    plan = await card.read("plan", path=f"cache/{file.name}", plate=1)
    assert [item["code"] for item in plan["blocked"]] == ["printer_busy"]


async def test_plan_while_offline(card, control, root, printer) -> None:
    good = save_print(root, "Good")
    flow = save_print(root, "Flow", [SlicedPlate(filaments=[Filament(flow="High Flow")])])
    printer.report(gcode_state="RUNNING")
    printer.drop()
    plan = await card.read("plan", path=f"cache/{good.name}", plate=1)
    assert plan["blocked"] == [{"code": "not_ready", "message": "The printer is offline."}]
    assert len(plan["filaments"][0]["trays"]) == 5
    plan = await card.read("plan", path=f"cache/{flow.name}", plate=1)
    assert [item["code"] for item in plan["blocked"]] == ["not_ready", "nozzle_flow"]
    control.state = None
    plan = await card.read("plan", path=f"cache/{good.name}", plate=1)
    assert [item["code"] for item in plan["blocked"]] == ["not_ready"]
    assert plan["filaments"][0]["trays"] == []
    assert plan["print"]["title"] == "Good"


async def test_a_plan_brings_the_control_sensor_up_to_date(hass, card, control, root, printer) -> None:
    """Otherwise the card keeps "offline" from a gap that the sensor never showed."""
    file = save_print(root, "Box")
    seen = []
    async_track_state_change_event(
        hass, control.control_entity_id, lambda event: seen.append(event.data["new_state"].state)
    )
    printer.drop()
    assert hass.states.get(control.control_entity_id).state == "ready"
    plan = await card.read("plan", path=f"cache/{file.name}", plate=1)
    assert [item["code"] for item in plan["blocked"]] == ["not_ready"]
    assert hass.states.get(control.control_entity_id).state == "offline"
    printer.reconnect()
    await wait_until(lambda: hass.states.get(control.control_entity_id).state == "ready")
    assert (seen[0], seen[-1]) == ("offline", "ready")
    plan = await card.read("plan", path=f"cache/{file.name}", plate=1)
    assert plan["blocked"] == []


async def test_plan_during_a_start(card, control, root) -> None:
    file = save_print(root, "Box")
    control.start.state = "uploading"
    plan = await card.read("plan", path=f"cache/{file.name}", plate=1)
    assert [item["code"] for item in plan["blocked"]] == ["start_in_progress"]
    control.start.state = "idle"


async def test_errors(hass, card, control, control_entry, root, bambu_entry) -> None:
    file = save_print(root, "Box")
    path = f"cache/{file.name}"
    for wrong in ({"path": "cache/other.gcode.3mf"}, {"plate": 2}, {"path": f"/{path}"}, {"path": "../../../x.3mf"}):
        assert (await card.error("plan", **{"path": path, "plate": 1, **wrong}))["code"] == "file_missing"
    file.write_bytes(b"not a zip")
    assert (await card.error("plan", path=path, plate=1))["code"] == "unreadable"
    assert (await card.error("plan", path=path))["code"] == "invalid_format"
    assert (await card.error("plan", path=path, plate="1"))["code"] == "invalid_format"

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), bambu_entry.entry_id)
    ams = next(device for device in devices if device.id != control.device.id)
    for device_id in ("nonsense", ams.id):
        error = await card.error("prints", device_id=device_id)
        assert error["code"] == error["translation_key"] == "unknown_printer"
    await hass.config_entries.async_unload(control_entry.entry_id)
    assert (await card.error("prints"))["code"] == "not_set_up"


# Who may read


async def test_rights(other_card, control, root, hass_read_only_user, monkeypatch) -> None:
    file = save_print(root, "Box")
    plan = {"path": f"cache/{file.name}", "plate": 1}
    assert len((await other_card.read("prints"))["prints"]) == 1
    await other_card.read("plan", **plan)
    answer = await other_card.act("start_print", **plan, trays={"1": tray(control, 1, 2)}, plate_is_empty=True)
    assert answer["error"]["message"] == "Unauthorized"

    # Checked at every call, on the control sensor.
    def forbidden(_path):
        raise AssertionError("signed for a user who may not read")

    monkeypatch.setattr(control.media, "sign", forbidden)
    monkeypatch.setattr(control.library, "prints", forbidden)
    monkeypatch.setattr(control.library, "find", forbidden)
    hass_read_only_user.groups = []
    others = {"entities": {"entity_ids": {sensor(control.hass, "print_start").entity_id: True}}}
    hass_read_only_user.permissions = PolicyPermissions(others, None)
    for kind, data in (("prints", {}), ("plan", plan)):
        assert (await other_card.error(kind, **data))["code"] == "unauthorized"
    monkeypatch.undo()
    only = {"entities": {"entity_ids": {control.control_entity_id: {"read": True}}}}
    hass_read_only_user.permissions = PolicyPermissions(only, None)
    assert len((await other_card.read("prints"))["prints"]) == 1


# The whole way


async def test_from_the_list_to_the_running_print(hass, card, control, root, printer, hass_ws_client) -> None:
    printer._thread = ThreadPoolExecutor(1, "fake-printer")  # messages arrive in a thread, as from paho
    plate = SlicedPlate(
        filaments=[Filament(1, "PLA", "#FFFFFF", nozzle=1), Filament(2, "PETG", "#000000")], project_filaments=2
    )
    file = save_print(root, "Box", [plate], replace={"Metadata/padding.bin": png(64)})
    watcher = Card(await hass_ws_client(hass), control.device.id)
    entity_id = sensor(hass, "print_start").entity_id
    await watcher.ask(type="subscribe_entities", entity_ids=[entity_id])

    (item,) = (await card.read("prints"))["prints"]
    assert item["problem"] is None
    key = {"path": item["path"], "plate": item["plate"]}
    plan = await card.read("plan", **key)
    assert plan["blocked"] == []
    trays = {str(one["filament"]): one["suggested"] for one in plan["filaments"]}
    assert trays == {"1": tray(control, 0, 0), "2": tray(control, 1, 2)}

    answer = await card.act("start_print", **key, trays=trays)
    assert answer["error"]["code"] == "service_validation_error"
    assert answer["error"]["translation_key"] == "plate_not_confirmed"
    choices = {"bed_leveling": "auto", "flow_calibration": "auto", "timelapse": False, "plate_is_empty": True}
    answer = await card.act("start_print", **key, trays=trays, **choices)
    assert answer["success"], answer
    start_id = answer["result"]["response"]["start_id"]

    seen = []
    while not seen or seen[-1] != "started":
        event = (await asyncio.wait_for(watcher.client.receive_json(), 10))["event"]
        changed = event.get("a", {}).get(entity_id) or event.get("c", {}).get(entity_id, {}).get("+", {})
        assert changed.get("a", {}).get("message") is None
        if "s" in changed and changed["s"] != "idle":
            seen.append(changed["s"])
    assert seen == ["checking", "uploading", "starting", "started"]
    attributes = sensor(hass, "print_start").attributes
    assert (attributes["start_id"], attributes["path"], attributes["title"]) == (start_id, item["path"], "Box")
    assert dt_util.parse_datetime(attributes["changed_at"]).tzinfo is not None

    (body,) = printer.commands("project_file")
    assert json.dumps(body["ams_mapping"]) == "[0, 6]"
    assert body["url"] == f"file:///media/usb0/{item['path']}"
    assert printer.storage.files[f"/{item['path']}"] == file.read_bytes()
    assert printer.status["mapping"] == [0, 258]
    await wait_until(lambda: hass.states.get("sensor.h2d_mock_h2d_print_status").state == "running")
    # The Bambu Lab integration recognises the file by the name it was given.
    await wait_until(lambda: hass.states.get("sensor.h2d_mock_h2d_task_name").state == attributes["task_name"])

    answer = await card.act("start_print", **key, trays=trays, **choices)
    assert answer["error"]["translation_key"] == "printer_busy"
    answer = await card.act("cancel_start", start_id=start_id)
    assert answer["error"]["translation_key"] == "start_over"
    assert [one["code"] for one in (await card.read("plan", **key))["blocked"]] == ["printer_busy"]
    assert len(printer.commands("project_file")) == 1


async def test_cancel_like_the_card(card, control, root, printer) -> None:
    file = save_print(root, "Box")
    printer.storage.hold(0)
    data = {"path": f"cache/{file.name}", "plate": 1, "trays": {"1": tray(control, 1, 2)}, "plate_is_empty": True}
    start_id = (await card.act("start_print", **data))["result"]["response"]["start_id"]
    await wait_until(printer.storage.held.is_set)
    answer = await card.act("start_print", **data)
    assert answer["error"]["translation_key"] == "start_in_progress"
    answer = await card.act("cancel_start", start_id=start_id)
    assert answer["success"] and answer["result"]["response"] == {}
    assert sensor(control.hass, "print_start").state == "cancelled"
    printer.storage.go_on()
    await wait_until(control.start._upload.done)
    assert printer.commands("project_file") == []


async def test_an_external_spool_in_the_plan(card, control, root, printer) -> None:
    printer.set_tray(255, 0, spool("PETG", "000000FF"))
    file = save_print(root, "Box")
    plan = await card.read("plan", path=f"cache/{file.name}", plate=1)
    last = plan["filaments"][0]["trays"][-1]
    assert (last["external"], last["ams"], last["fits"], last["remain"]) == ("right", None, True, None)
    assert [item["code"] for item in last["warnings"]] == ["amount_unknown"]
