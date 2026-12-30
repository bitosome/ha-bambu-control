"""The printer's raw numbers. Values marked "live" were seen on an H2D with firmware 01.04.20.00."""

from __future__ import annotations

import pytest

from custom_components.bambu_control import decode
from custom_components.bambu_control.models import Slot


def extruder(state) -> dict:
    return {"device": {"extruder": {"state": state}}}


@pytest.mark.parametrize(
    ("state", "active", "switching", "loading"),
    [
        (2, 0, False, None),  # live: right
        (274, 1, False, None),  # live: left
        (2 | 1 << 8 | 1 << 12, None, True, None),  # right, the left one is wanted
        (2 | 0xF << 4 | 1 << 8 | 2 << 12, None, True, None),  # on its way
        (2 | 1 << 8, None, True, None),  # not where it should be
        (2 | 0xF << 4 | 1 << 8 | 3 << 12, None, False, None),  # the switch failed
        (2 | 1 << 19, 0, False, 0),
        (274 | 1 << 15 | 1 << 19, 1, False, 1),
        (None, None, False, None),
        ("nonsense", None, False, None),
    ],
)
def test_extruder_state(state, active, switching, loading) -> None:
    assert decode.extruder_state(extruder(state)) == decode.ExtruderState(active, switching, loading)


def test_extruder_state_without_a_report() -> None:
    assert decode.extruder_state({}).active is None
    assert decode.extruder_state({"device": None}).active is None


@pytest.mark.parametrize(
    ("status", "moving"),
    [
        ({}, False),
        ({"ams_status": 0}, False),
        ({"ams_status": 0x0300}, False),  # live: at rest, filament from an AMS is in a nozzle
        ({"ams_status": 0x0102}, True),
        ({"ams_status": 0x0700}, True),
        ({"ams_status": 0x0300, **extruder(2 | 1 << 19)}, True),
    ],
)
def test_filament_moving(status, moving) -> None:
    assert decode.filament_moving(status) is moving


@pytest.mark.parametrize(
    ("info", "snow", "loaded"),
    [
        (1102, 258, Slot(1, 2)),  # live
        (1048, 65279, None),  # live: empty
        (1048, 258, None),  # loading has begun, nothing has arrived
        (1102, 65279, None),  # filament of unknown origin
        (1102, 254 << 8, Slot(254, 0)),
        (1102, 255 << 8, Slot(255, 0)),
        (1102, 128 << 8, Slot(128, 0)),
        (1102, 77 << 8, None),
        (None, 258, None),
        (1102, None, None),
    ],
)
def test_loaded_slot(info, snow, loaded) -> None:
    assert decode.loaded_slot({"info": info, "snow": snow}) == loaded


def test_extruder_info() -> None:
    assert decode.has_filament({"info": 1102}) is True
    assert decode.has_filament({"info": 1048}) is False
    assert decode.has_filament({}) is None
    assert decode.nozzle_installed({"info": 1048}) is True
    assert decode.nozzle_installed({"info": 1024}) is False
    assert decode.nozzle_installed({}) is None


@pytest.mark.parametrize(
    ("status", "idle", "calibrating"),
    [
        ({"gcode_file": "/usr/etc/print/auto_cali_for_user.gcode", "stg_cur": 1}, False, True),
        ({"gcode_file": "/usr/etc/print/auto_cali_for_user.gcode", "stg_cur": 1}, True, False),
        ({"gcode_file": "/usr/etc/print/auto_cali_for_user.gcode", "stg_cur": 0}, False, False),
        ({"gcode_file": "/data/Metadata/plate_1.gcode", "stg_cur": 1}, False, False),
        ({}, False, False),
    ],
)
def test_calibrating(status, idle, calibrating) -> None:
    assert decode.calibrating(status, idle) is calibrating


def test_job_type() -> None:
    assert decode.job_blocks_resume({"job_attr": 18}) is False  # live
    assert decode.job_blocks_resume({"job_attr": 2 << 4}) is True
    assert decode.job_blocks_resume({}) is False


def test_tool_module() -> None:
    assert decode.fdm({"device": {"type": 1}}) is True  # live
    assert decode.fdm({"device": {"type": 2}}) is False
    assert decode.fdm({}) is None


def test_door_and_storage() -> None:
    assert decode.door_open({"stat": "16382181F0"}) is False  # live
    assert decode.door_open({"stat": f"{0x16382181F0 | 1 << 23:X}"}) is True
    assert decode.door_open({}) is None
    assert decode.storage_ok({"aux": "2001004"}) is True  # live
    assert [decode.storage_ok({"aux": aux}) for aux in ("2000004", "2002004", "2003004")] == [False] * 3
    assert decode.storage_ok({}) is None
    assert decode.storage_ok({"aux": "no number"}) is None


def test_features() -> None:
    assert decode.features({"fun": "27FF18FFF9CB7"}) == {"set_bed_temp", "calibrate_motor_noise"}  # live
    assert decode.features({"fun": "0"}) == frozenset()
    assert decode.features({}) == frozenset()


def test_mapping() -> None:
    assert decode.mapping({"mapping": [258]}) == (258,)  # live
    assert decode.mapping({"mapping": []}) == ()
    assert decode.mapping({"mapping": [65535, None]}) is None
    assert decode.mapping({}) is None


def test_nozzle() -> None:
    assert decode.nozzle_diameter({"diameter": 0.4}) == 0.4
    assert decode.nozzle_diameter({"diameter": "0.40"}) == 0.4
    assert decode.nozzle_diameter({"diameter": 0}) is None
    assert decode.nozzle_diameter({}) is None
    flows = {code: decode.nozzle_flow({"type": code}) for code in ("HS01", "HH01", "HU01", "HX05", "", None)}
    assert flows == {
        "HS01": "standard", "HH01": "high_flow", "HU01": "tpu_high_flow", "HX05": None, "": None, None: None,
    }  # fmt: skip


def test_filament_words() -> None:
    assert decode.color("0A2CA5FF") == "#0A2CA5"
    assert decode.color("000000FF") == "#000000"
    assert [decode.color(value) for value in ("00000000", "", None, "nonsense")] == [None] * 4
    assert decode.material("PETG") == "PETG"
    assert [decode.material(value) for value in ("Empty", "?", "", None)] == [None] * 4


def test_error_code() -> None:
    assert decode.error_code(83918929) == "0500_8051"
    assert decode.error_code(83935311) == "0500_C04F"
    assert decode.error_code(0x0300400C) == "0300_400C"


@pytest.mark.parametrize(
    ("status", "updating"),
    [
        ({"upgrade_state": {"dis_state": 2, "status": "FLASHING"}}, True),
        ({"upgrade_state": {"dis_state": 0}}, False),
        ({"upgrade_state": {"dis_state": 1}}, False),  # there is an update
        ({"upgrade_state": {"dis_state": 3}}, False),  # it is done
        ({"upgrade_state": {}}, False),
        ({"upgrade_state": None}, False),
        ({}, False),
    ],
)
def test_updating(status, updating) -> None:
    assert decode.updating(decode.kept(status)) is updating


@pytest.mark.parametrize(
    ("cali_stat", "setting_up"), [(0, False), (1, True), (4, True), (5, False), (0x100, False), (0x102, True), (None, False)]
)
def test_ams_setting_up(cali_stat, setting_up) -> None:
    status = decode.kept({"ams": {"cali_stat": cali_stat}})
    assert decode.ams_setting_up(status) is setting_up
    # Most messages about the AMS do not repeat it.
    assert decode.ams_setting_up(decode.merge(status, decode.kept({"ams": {"tray_now": "2"}}))) is setting_up


def test_only_what_matters_is_remembered() -> None:
    status = {
        "command": "push_status",
        "mc_percent": 0,
        "job_id": "0",
        "ams": {"cali_stat": 0, "ams": [{"id": "0"}]},
        "upgrade_state": {"dis_state": 2, "progress": "40", "message": "12KB/s"},
        "net": {"info": [{"ip": 1}]},
        "device": {"type": 1, "cam": {}, "nozzle": {"info": []}, "airduct": {"modeCur": 1, "parts": [{"id": 16}]}},
    }
    assert decode.kept(status) == {
        "job_id": "0",
        "ams": {"cali_stat": 0},
        "upgrade_state": {"dis_state": 2},
        "device": {"type": 1, "nozzle": {"info": []}, "airduct": {"modeCur": 1}},
    }
    assert decode.kept({"device": None, "ams": None, "upgrade_state": None}) == {}


def test_chamber_cooling() -> None:
    assert decode.chamber_cooling({"device": {"airduct": {"modeCur": 0}}}) is True
    assert decode.chamber_cooling({"device": {"airduct": {"modeCur": 1}}}) is False
    assert decode.chamber_cooling({"device": {"airduct": {}}}) is None
    assert decode.chamber_cooling({}) is None


def test_incremental_status() -> None:
    old = {
        "print_error": 5,
        "mapping": [258],
        "device": {
            "type": 1,
            "extruder": {"state": 2, "info": [{"id": 0, "info": 1102, "snow": 258}, {"id": 1, "info": 1048}]},
        },
    }
    new = decode.merge(
        old, {"mapping": [1, 2], "device": {"extruder": {"info": [{"id": 0, "info": 1048}]}}}
    )
    assert new["print_error"] == 5
    assert new["mapping"] == [1, 2]
    assert new["device"]["type"] == 1
    assert new["device"]["extruder"]["state"] == 2
    assert decode.parts(new, "extruder") == {0: {"id": 0, "info": 1048, "snow": 258}, 1: {"id": 1, "info": 1048}}
    # A snapshot in use must not change underneath.
    assert old["device"]["extruder"]["info"][0]["info"] == 1102


def test_parts_of_an_unexpected_shape() -> None:
    assert decode.parts({}, "extruder") == {}
    assert decode.parts({"device": {"extruder": {"info": [1, 2]}}}, "extruder") == {}
    assert decode.parts({"device": {"nozzle": {"info": [{"id": 16}, {"id": 1}]}}}, "nozzle") == {1: {"id": 1}}
