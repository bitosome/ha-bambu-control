"""What fits, what blocks, what to warn about, and the exact start command."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

try:
    from .print_files import Filament, SlicedPlate, load, save_print
except ImportError:
    from print_files import Filament, SlicedPlate, load, save_print

models = load("models")
plan = load("plan")
prints = load("prints")

LEFT, RIGHT = models.LEFT, models.RIGHT
BLACK, WHITE, RED = "#000000", "#FFFFFF", "#FF0000"
BRAND_BLACK, BRAND_WHITE = "#161616", "#E8E8E8"
NAME = "123456-Box.gcode.3mf"


def use(number=1, kind="PETG", color=BLACK, grams=30.0, side=RIGHT, diameter=0.4, flow="standard"):
    return models.FilamentUse(number, kind, color, grams, side, diameter, flow)


def sliced(*uses, count=None, **changes):
    """A file as `prints` returns it."""
    uses = uses or (use(),)
    file = models.PrintFile(
        path=f"cache/{NAME}",
        title="Box",
        plate_name=None,
        plate=1,
        saved_at=datetime(2026, 1, 30, tzinfo=UTC),
        size=123456,
        seconds=3600,
        grams=30.0,
        filaments=uses,
        filament_count=count or max(item.id for item in uses),
        printer_model="O1D",
        bed_type="textured_plate",
        objects=3,
    )
    return replace(file, **changes)


def tray(unit, slot, kind="PETG", color=BLACK, remain=80, side=None, **changes):
    """An AMS tray. AMS 1 feeds the left nozzle, AMS 2 the right one."""
    side = side or {0: LEFT, 1: RIGHT, 254: LEFT, 255: RIGHT}[unit]
    name = {254: "left_spool", 255: "right_spool"}.get(unit, f"ams_{unit + 1}_tray_{slot + 1}")
    values = {
        "slot": models.Slot(unit, slot),
        "entity_id": f"sensor.{name}",
        "nozzles": frozenset({side}),
        "filled": None if unit in (254, 255) else True,
        "type": kind,
        "name": kind,
        "color": color,
        "remain": remain,
        "temp_min": 230,
        "temp_max": 270,
    }
    return models.Tray(**{**values, **changes})


def spool(side, kind="PETG", color=BLACK):
    """An external spool as the user set it."""
    return tray(models.EXTERNAL_UNIT[side], 0, kind, color, None)


def nozzle(side, diameter=0.4, flow="standard"):
    return models.Nozzle(side, diameter, flow, 28, 0, True, None)


def printer(*trays, **changes):
    """An idle H2D that could start."""
    values = {
        "serial": "SERIAL",
        "model": "H2D",
        "gcode_state": "FINISH",
        "print_error": 0,
        "fdm": True,
        "job_blocks_resume": False,
        "active_nozzle": RIGHT,
        "switching": False,
        "filament_moving": False,
        "calibrating": False,
        "door_open": False,
        "storage_ok": True,
        "subtask_name": None,
        "subtask_id": "0",
        "task_id": "1",
        "job_id": "0",
        "gcode_file": "",
        "mapping": None,
        "bed_temperature": 25,
        "bed_target": 0,
        "chamber_temperature": 25,
        "chamber_target": 0,
        "nozzles": {side: nozzle(side) for side in models.SIDES},
        "trays": trays or (tray(1, 2),),
    }
    return models.PrinterState(**{**values, **changes})


def codes(notices) -> list[str]:
    return [notice.code for notice in notices]


def texts(notices) -> list[str]:
    return [notice.message for notice in notices]


def suggested(result) -> dict[int, str | None]:
    return {
        item.use.id: item.suggested and item.suggested.entity_id.removeprefix("sensor.")
        for item in result.filaments
    }


def test_everything_right() -> None:
    result = plan.make_plan(sliced(), printer())
    assert (result.blocked, result.warnings) == ((), ())
    assert suggested(result) == {1: "ams_2_tray_3"}
    assert plan.problem(sliced(), printer()) is None


# Blocks by the printer's state.


@pytest.mark.parametrize(
    ("changes", "code", "text"),
    [
        ({"gcode_state": "RUNNING"}, "printer_busy", "is printing"),
        ({"gcode_state": "PREPARE"}, "printer_busy", "is printing"),
        ({"gcode_state": "SLICING"}, "printer_busy", "is printing"),
        ({"gcode_state": "PAUSE"}, "printer_busy", "paused print is waiting"),
        ({"gcode_state": "RUNNING", "calibrating": True}, "printer_busy", "is calibrating"),
        ({"gcode_state": "UNKNOWN"}, "not_ready", "not ready yet"),
        ({"gcode_state": "INIT"}, "not_ready", "not ready yet"),
        ({"gcode_state": "OFFLINE"}, "not_ready", "not ready yet"),
        ({"fdm": False}, "not_ready", "laser or cutting module"),
        ({"print_error": 0x0300404B}, "printer_error", "still shows an error. Solve and clear it first."),
        ({"print_error": 0x05FFFFFF}, "printer_error", "Clear it on the printer's screen."),
        ({"print_error": 0x05008051}, "printer_error", "on the printer's screen"),  # its answers need a paused print
        ({"print_error": 0x03008044}, "printer_error", "reports a fire"),
        ({"print_error": 0x0300400C, "gcode_state": "FAILED"}, "printer_error", "was cancelled. Wait a moment."),
        ({"print_error": 0x0500400E, "gcode_state": "FAILED"}, "printer_error", "was cancelled. Wait a moment."),
        ({"updating": True}, "printer_busy", "installing an update"),
        ({"ams_setting_up": True}, "filament_moving", "AMS is being set up"),
        ({"filament_moving": True}, "filament_moving", "loaded or unloaded"),
        ({"switching": True}, "filament_moving", "switching nozzles"),
        ({"storage_ok": False}, "no_storage", "USB stick"),
    ],
)
def test_printer_blocks(changes, code, text) -> None:
    state = printer(**changes)
    (notice,) = plan.make_plan(sliced(), state).blocked
    assert notice.code == code
    assert text in notice.message
    assert plan.problem(sliced(), state) is None, "says nothing about the file"


@pytest.mark.parametrize("gcode_state", ["IDLE", "FINISH", "FAILED"])
def test_states_that_allow_a_start(gcode_state) -> None:
    state = printer(gcode_state=gcode_state, fdm=None, storage_ok=None, door_open=None)
    assert plan.make_plan(sliced(), state).blocked == ()


def test_start_in_progress() -> None:
    assert codes(plan.make_plan(sliced(), printer(), starting=True).blocked) == [
        "start_in_progress"
    ]


# Blocks by the file.


@pytest.mark.parametrize("model", ["N1", None])
def test_other_printer_model(model) -> None:
    file = sliced(printer_model=model)
    assert codes(plan.make_plan(file, printer()).blocked) == ["other_printer_model"]
    assert plan.problem(file, printer()).code == "other_printer_model"


def test_other_printer() -> None:
    assert plan.problem(sliced(), printer(model="X1C")).code == "other_printer_model"
    assert plan.problem(sliced(printer_model="O1E"), printer()) is None


@pytest.mark.parametrize(
    ("uses", "message"),
    [
        (
            [use(flow="high_flow")],
            "Sliced for high-flow nozzles. The right nozzle is a standard one."
            " Slice it again for this printer.",
        ),
        (
            [use(1, flow="high_flow"), use(2, side=LEFT, flow="high_flow")],
            "Sliced for high-flow nozzles. Both nozzles are standard ones."
            " Slice it again for this printer.",
        ),
        (
            [use(1), use(2, side=LEFT, flow="tpu_high_flow")],
            "Sliced for TPU high-flow nozzles. The left nozzle is a standard one."
            " Slice it again for this printer.",
        ),
    ],
)
def test_nozzle_flow(uses, message) -> None:
    state = printer(tray(0, 0), tray(1, 0))
    file = sliced(*uses)
    assert texts(plan.make_plan(file, state).blocked) == [message]
    assert plan.problem(file, state).code == "nozzle_flow"


def test_nozzle_size() -> None:
    state = printer(nozzles={LEFT: nozzle(LEFT, 0.6), RIGHT: nozzle(RIGHT, 0.4)})
    assert plan.problem(sliced(), state) is None, "the left nozzle is not used"
    notice = plan.problem(sliced(use(diameter=0.6)), state)
    assert notice.code == "nozzle_size"
    assert notice.message == (
        "Sliced for 0.6 mm nozzles. The right nozzle is 0.4 mm. Slice it again for this printer."
    )


@pytest.mark.parametrize("change", [{"diameter": None}, {"flow": None}])
def test_nozzle_unknown_at_the_printer(change) -> None:
    nozzles = {LEFT: nozzle(LEFT, **change), RIGHT: nozzle(RIGHT)}
    assert plan.problem(sliced(), printer(nozzles=nozzles)) is None
    notice = plan.problem(sliced(use(side=LEFT)), printer(nozzles=nozzles))
    assert notice.code == "nozzle_unknown"
    assert "the left nozzle" in notice.message


def test_no_nozzle_reported() -> None:
    file = sliced(use(1), use(2, side=LEFT))
    state = printer(tray(0, 0), tray(1, 0), nozzles={})
    (notice,) = plan.make_plan(file, state).blocked
    assert notice.code == "nozzle_unknown"
    assert "both nozzles" in notice.message


@pytest.mark.parametrize("change", [{"side": None}, {"diameter": None}, {"flow": None}])
def test_nozzle_unknown_in_the_file(change) -> None:
    result = plan.make_plan(sliced(use(**change)), printer())
    assert codes(result.blocked) == ["nozzle_unknown"]
    assert "file does not say" in result.blocked[0].message


# Trays.


def offers(result, number=1) -> dict[str, str | None]:
    (item,) = (item for item in result.filaments if item.use.id == number)
    return {o.tray.entity_id.removeprefix("sensor."): o.reason for o in item.options}


def test_only_trays_that_reach_the_nozzle() -> None:
    state = printer(
        spool(RIGHT),
        spool(LEFT),
        tray(1, 3, "PLA"),
        tray(1, 1, None),
        tray(1, 0, filled=False),
        tray(1, 2, " pet g"),
        tray(0, 0),
        tray(0, 1, nozzles=frozenset()),
        tray(1, 3, entity_id=None),
    )
    result = plan.make_plan(sliced(), state)
    assert list(offers(result).items()) == [
        ("ams_2_tray_1", "empty"),
        ("ams_2_tray_2", "unknown_material"),
        ("ams_2_tray_3", None),
        ("ams_2_tray_4", "material"),
        ("right_spool", None),
    ]
    assert [o.fits for o in result.filaments[0].options] == [False, False, True, False, True]
    assert suggested(result) == {1: "ams_2_tray_3"}


def test_similar_material_is_another_material() -> None:
    result = plan.make_plan(sliced(use(kind="PETG-CF")), printer())
    assert offers(result) == {"ams_2_tray_3": "material"}
    assert codes(result.blocked) == ["no_tray"]


def test_drying_ams() -> None:
    state = printer(tray(1, 0, drying=True), tray(1, 1, "PLA", drying=True), tray(0, 0))
    result = plan.make_plan(sliced(), state)
    assert offers(result) == {"ams_2_tray_1": "drying", "ams_2_tray_2": "material"}
    assert texts(result.blocked) == [
        "AMS 2 is drying, and this print needs its PETG. Wait or stop the drying."
    ]
    assert result.warnings == (), "said once is enough"


def test_other_ams_is_drying() -> None:
    state = printer(tray(0, 0, drying=True), tray(0, 1, drying=True), tray(1, 0))
    result = plan.make_plan(sliced(), state)
    assert result.blocked == ()
    assert codes(result.warnings) == ["drying_other"]
    assert result.warnings[0].message.startswith("AMS 1 is drying.")


def test_material_on_the_wrong_side() -> None:
    result = plan.make_plan(sliced(), printer(tray(0, 1), tray(1, 0, "PLA")))
    assert suggested(result) == {1: None}
    assert texts(result.blocked) == [
        "No tray for the right nozzle holds PETG. AMS 1 tray 2 does, but feeds the left nozzle."
        " Move the spool or slice the print again."
    ]


def test_material_nowhere() -> None:
    result = plan.make_plan(sliced(use(1), use(3)), printer(tray(1, 0, "PLA")))
    assert texts(result.blocked) == [
        "No tray for the right nozzle holds PETG. Load it, or slice the print again with another"
        " material."
    ], "two filaments, one text"


def test_soft_tpu_only_from_a_spool() -> None:
    file = sliced(use(kind="TPU"))
    result = plan.make_plan(file, printer(tray(1, 0, "TPU")))
    assert offers(result) == {"ams_2_tray_1": "material"}
    assert "cannot go through an AMS" in result.blocked[0].message
    assert suggested(plan.make_plan(file, printer(tray(1, 0, "TPU"), spool(RIGHT, "TPU")))) == {
        1: "right_spool"
    }
    result = plan.make_plan(sliced(use(kind="TPU-AMS")), printer(tray(1, 0, "TPU-AMS")))
    assert suggested(result) == {1: "ams_2_tray_1"}


def test_all_reasons_at_once() -> None:
    file = sliced(use(flow="high_flow"), printer_model="C11")
    state = printer(tray(1, 0, "PLA"), print_error=1, storage_ok=False, filament_moving=True)
    assert codes(plan.make_plan(file, state).blocked) == [
        "printer_error",
        "filament_moving",
        "no_storage",
        "other_printer_model",
        "nozzle_flow",
        "no_tray",
    ]


# Suggestions.


@pytest.mark.parametrize(
    ("trays", "expected"),
    [
        ([tray(1, 0, color=WHITE), tray(1, 1, color=BRAND_BLACK)], "ams_2_tray_2"),
        ([tray(1, 0, color=RED, remain=100), tray(1, 1, remain=1)], "ams_2_tray_2"),
        ([tray(1, 0, remain=2), tray(1, 1, remain=None), tray(1, 2, remain=50)], "ams_2_tray_3"),
        ([tray(1, 0, remain=2), tray(1, 1, remain=None)], "ams_2_tray_2"),
        ([tray(1, 0, "PLA"), tray(1, 1, color=WHITE)], "ams_2_tray_2"),
        ([tray(1, 0, color=None), tray(1, 1, color=BRAND_BLACK)], "ams_2_tray_2"),
        ([tray(1, 0, color=None), tray(1, 1, color=WHITE)], "ams_2_tray_1"),
        ([spool(RIGHT), tray(1, 1, remain=None)], "ams_2_tray_2"),
        ([spool(RIGHT), tray(1, 1, "PLA")], "right_spool"),
        ([tray(1, 0, drying=True), tray(1, 1, color=WHITE)], None),
    ],
)
def test_suggestion(trays, expected) -> None:
    if expected is None:  # one unit dries as a whole, so nothing is left
        trays = [replace(item, drying=True) for item in trays]
    assert suggested(plan.make_plan(sliced(), printer(*trays))) == {1: expected}


def test_better_match_first() -> None:
    """Dark grey is nearer to black than to white, but black belongs to the black filament."""
    file = sliced(use(1, color="#505050"), use(2, color=BLACK))
    state = printer(tray(1, 0, color=BLACK), tray(1, 1, color=WHITE))
    assert suggested(plan.make_plan(file, state)) == {1: "ams_2_tray_2", 2: "ams_2_tray_1"}


def test_two_colours_never_share_a_suggested_tray() -> None:
    file = sliced(use(1, color=WHITE), use(2, color=BLACK), use(3, color=BRAND_BLACK))
    result = plan.make_plan(file, printer(tray(1, 0, color=BLACK)))
    assert suggested(result) == {1: None, 2: "ams_2_tray_1", 3: "ams_2_tray_1"}
    assert result.blocked == (), "the user may still choose it for all"


def test_ams_and_loose_spool_are_not_mixed_on_one_nozzle() -> None:
    file = sliced(use(1, color=BLACK), use(2, color=WHITE), use(3, color=WHITE, side=LEFT))
    state = printer(tray(1, 0, color=BLACK), spool(RIGHT, color=WHITE), spool(LEFT, color=WHITE))
    result = plan.make_plan(file, state)
    assert suggested(result) == {1: "ams_2_tray_1", 2: None, 3: "left_spool"}


# Warnings.


def test_door() -> None:
    result = plan.make_plan(sliced(), printer(door_open=True))
    assert (codes(result.blocked), codes(result.warnings)) == ([], ["door_open"])


@pytest.mark.parametrize(
    ("bed_type", "text"),
    [
        ("hot_plate", "Sliced for the smooth PEI plate. Check that it is on the bed."),
        ("cool_plate", "Sliced for the cool plate. Check that it is on the bed."),
        (None, "The file does not say which plate it needs. Check the plate on the bed."),
    ],
)
def test_bed_type(bed_type, text) -> None:
    result = plan.make_plan(sliced(bed_type=bed_type), printer())
    assert (codes(result.warnings), texts(result.warnings)) == (["bed_type"], [text])


@pytest.mark.parametrize(
    ("color", "tray_color", "warns"),
    [
        (BLACK, BRAND_BLACK, False),
        (WHITE, BRAND_WHITE, False),
        (BLACK, WHITE, True),
        (RED, "#00FF00", True),
        (BLACK, "#404040", True),
        (None, WHITE, False),
        (BLACK, None, False),
    ],
)
def test_color(color, tray_color, warns) -> None:
    result = plan.make_plan(sliced(use(color=color)), printer(tray(1, 0, color=tray_color)))
    assert codes(result.warnings) == (["color_differs"] if warns else [])


@pytest.mark.parametrize(
    ("remain", "grams", "code", "text"),
    [
        (80, 30.0, None, None),
        (30, 299.0, None, None),
        (6, None, None, None),
        (
            12,
            247.4,
            "low_filament",
            "AMS 2 tray 1 has 12% left, about 120 g if it was a 1 kg spool."
            " This print needs 247 g.",
        ),
        (
            5,
            0.2,
            "low_filament",
            "AMS 2 tray 1 has 5% left, about 50 g if it was a 1 kg spool. This print needs 1 g.",
        ),
        (
            0,
            None,
            "low_filament",
            "AMS 2 tray 1 has 0% left, about 0 g if it was a 1 kg spool.",
        ),
        (
            None,
            30.0,
            "amount_unknown",
            "The printer cannot tell how much is left in AMS 2 tray 1. This print needs 30 g.",
        ),
        (None, None, "amount_unknown", "The printer cannot tell how much is left in AMS 2 tray 1."),
    ],
)
def test_amount(remain, grams, code, text) -> None:
    result = plan.make_plan(sliced(use(grams=grams)), printer(tray(1, 0, remain=remain)))
    assert codes(result.warnings) == ([code] if code else [])
    assert texts(result.warnings) == ([text] if text else [])


def test_amount_of_an_external_spool() -> None:
    result = plan.make_plan(sliced(), printer(spool(RIGHT)))
    assert texts(result.warnings) == [
        "The printer cannot see the right external spool. Check that PETG is on it."
        " This print needs 30 g."
    ]
    assert codes(result.warnings) == ["amount_unknown"]


def test_two_filaments_from_one_tray_add_up() -> None:
    file = sliced(use(1, grams=150.0), use(2, grams=150.0))
    result = plan.make_plan(file, printer(tray(1, 0, remain=20)))
    assert suggested(result) == {1: "ams_2_tray_1", 2: "ams_2_tray_1"}
    (notice,) = result.warnings
    assert (notice.code, "300 g" in notice.message) == ("low_filament", True)
    assert notice.values == {"entity_id": "sensor.ams_2_tray_1", "filaments": [1, 2]}


def test_every_tray_carries_its_own_warnings() -> None:
    state = printer(tray(1, 0), tray(1, 1, color=WHITE, remain=None), tray(1, 2, "PLA", WHITE))
    (item,) = plan.make_plan(sliced(), state).filaments
    assert [codes(option.warnings) for option in item.options] == [
        [],
        ["color_differs", "amount_unknown"],
        [],
    ]


# Choosing.


def refused(result, trays) -> str:
    with pytest.raises(models.Refused) as err:
        plan.choose(result, trays)
    assert err.value.notice.code == "no_tray"
    return err.value.notice.message


def test_choose() -> None:
    state = printer(
        tray(1, 0),
        tray(1, 1, "PLA"),
        tray(1, 2, filled=False),
        tray(1, 3, None),
        tray(0, 0),
        spool(RIGHT),
    )
    result = plan.make_plan(sliced(use(2)), state)
    assert plan.choose(result, {2: "sensor.ams_2_tray_1"}) == {2: state.trays[0]}
    assert plan.choose(result, {2: "sensor.right_spool"}) == {2: state.trays[5]}
    assert refused(result, {}) == "Choose a tray for filament 2 (PETG)."
    assert "does not use filament 1" in refused(result, {1: "sensor.ams_2_tray_1"})
    assert "holds PLA, but this print needs PETG" in refused(result, {2: "sensor.ams_2_tray_2"})
    assert "AMS 2 tray 3 is empty" in refused(result, {2: "sensor.ams_2_tray_3"})
    assert "material on AMS 2 tray 4 is not set" in refused(result, {2: "sensor.ams_2_tray_4"})
    for wrong in ("sensor.ams_1_tray_1", "sensor.nothing", ""):
        assert "does not feed the right nozzle" in refused(result, {2: wrong})


def test_choose_from_a_drying_ams() -> None:
    state = printer(tray(1, 0, drying=True), spool(RIGHT))
    message = refused(plan.make_plan(sliced(), state), {1: "sensor.ams_2_tray_1"})
    assert message.startswith("AMS 2 is drying")


def test_choose_on_a_blocked_plan() -> None:
    result = plan.make_plan(sliced(), printer(gcode_state="PAUSE"))
    with pytest.raises(models.Refused) as err:
        plan.choose(result, {1: "sensor.ams_2_tray_3"})
    assert err.value.notice.code == "printer_busy"


# The start command.


def test_remote_paths() -> None:
    assert plan.remote_paths(sliced()) == (f"/cache/{NAME}", "/cache/Box.gcode.3mf")
    other = sliced(path="2026-Box.gcode.3mf")
    assert plan.remote_paths(other) == ("/2026-Box.gcode.3mf",) * 2


def start(file, state, trays, remote=None, **options) -> tuple[str, tuple[int, ...]]:
    """The message as it goes over the wire, and the mapping the printer must show."""
    chosen = plan.choose(plan.make_plan(file, state), trays)
    options = {
        "bed_leveling": "auto",
        "flow_calibration": "auto",
        "timelapse": False,
        **options,
    }
    message = plan.start_message(file, chosen, remote or plan.remote_paths(file)[0], **options)
    return json.dumps(message), plan.expected_mapping(file, chosen)


def test_start_from_one_tray(tmp_path: Path) -> None:
    """A real file on plate 2, from the disk to the wire."""
    save_print(tmp_path, "Box_Top", [SlicedPlate(index=2, name="Top")])
    (file,) = prints.PrintLibrary().prints(tmp_path).prints
    message, mapping = start(file, printer(), {1: "sensor.ams_2_tray_3"}, timelapse=True)
    name = f"{file.size}-Box_Top"
    assert message == (
        '{"command": "project_file", "param": "Metadata/plate_2.gcode",'
        f' "url": "file:///media/usb0/cache/{name}.gcode.3mf",'
        f' "file": "{name}.gcode.3mf", "subtask_name": "{name}",'
        ' "md5": "from_sd_card", "project_id": "0", "profile_id": "0", "task_id": "0",'
        ' "subtask_id": "0", "bed_type": "textured_plate", "timelapse": true,'
        ' "bed_leveling": false, "auto_bed_leveling": 2, "flow_cali": false,'
        ' "extrude_cali_flag": 2, "extrude_cali_manual_mode": 0, "nozzle_offset_cali": 0,'
        ' "vibration_cali": false, "layer_inspect": true, "use_ams": true,'
        ' "ams_mapping": [6], "ams_mapping2": [{"ams_id": 1, "slot_id": 2}], "cfg": "0"}'
    )
    assert mapping == (258,)


def test_start_with_six_filaments_on_both_nozzles(tmp_path: Path) -> None:
    """Unused filaments between, an AMS on the left and an AMS HT on the right."""
    filaments = [
        Filament(2, "PLA", WHITE, nozzle=1),
        Filament(5, "ABS", RED, nozzle=2),
        Filament(6, "PLA", BLACK, nozzle=1),
    ]
    save_print(tmp_path, "Box", [SlicedPlate(filaments=filaments, project_filaments=6)])
    (file,) = prints.PrintLibrary().prints(tmp_path).prints
    trays = (
        tray(0, 0, "PLA", BLACK),
        tray(0, 3, "PLA", WHITE),
        tray(128, 0, "ABS", RED, side=RIGHT),
    )
    result = plan.make_plan(file, printer(*trays))
    choice = {item.use.id: item.suggested.entity_id for item in result.filaments}
    message, mapping = start(
        file, printer(*trays), choice, bed_leveling="on", flow_calibration="off"
    )
    assert message == (
        '{"command": "project_file", "param": "Metadata/plate_1.gcode",'
        f' "url": "file:///media/usb0/cache/{file.size}-Box.gcode.3mf",'
        f' "file": "{file.size}-Box.gcode.3mf", "subtask_name": "{file.size}-Box",'
        ' "md5": "from_sd_card", "project_id": "0", "profile_id": "0", "task_id": "0",'
        ' "subtask_id": "0", "bed_type": "textured_plate", "timelapse": false,'
        ' "bed_leveling": true, "auto_bed_leveling": 1, "flow_cali": false,'
        ' "extrude_cali_flag": 0, "extrude_cali_manual_mode": 0, "nozzle_offset_cali": 2,'
        ' "vibration_cali": false, "layer_inspect": true, "use_ams": true,'
        ' "ams_mapping": [-1, 3, -1, -1, 128, 0],'
        ' "ams_mapping2": [{"ams_id": 255, "slot_id": 255}, {"ams_id": 0, "slot_id": 3},'
        ' {"ams_id": 255, "slot_id": 255}, {"ams_id": 255, "slot_id": 255},'
        ' {"ams_id": 128, "slot_id": 0}, {"ams_id": 0, "slot_id": 0}], "cfg": "0"}'
    )
    assert mapping == (65535, 3, 65535, 65535, 32768, 0)


def test_start_from_both_external_spools() -> None:
    """The slicer's own copy on the printer, no AMS, and an unknown plate."""
    file = sliced(use(1), use(2, side=LEFT), count=3, bed_type=None)
    message, mapping = start(
        file,
        printer(spool(LEFT), spool(RIGHT)),
        {1: "sensor.right_spool", 2: "sensor.left_spool"},
        plan.remote_paths(file)[1],
        bed_leveling="off",
        flow_calibration="on",
    )
    assert message == (
        '{"command": "project_file", "param": "Metadata/plate_1.gcode",'
        ' "url": "file:///media/usb0/cache/Box.gcode.3mf",'
        ' "file": "Box.gcode.3mf", "subtask_name": "Box",'
        ' "md5": "from_sd_card", "project_id": "0", "profile_id": "0", "task_id": "0",'
        ' "subtask_id": "0", "bed_type": "auto", "timelapse": false,'
        ' "bed_leveling": false, "auto_bed_leveling": 0, "flow_cali": true,'
        ' "extrude_cali_flag": 1, "extrude_cali_manual_mode": 0, "nozzle_offset_cali": 2,'
        ' "vibration_cali": false, "layer_inspect": true, "use_ams": false,'
        ' "ams_mapping": [-1, -1, -1],'
        ' "ams_mapping2": [{"ams_id": 255, "slot_id": 0}, {"ams_id": 254, "slot_id": 0},'
        ' {"ams_id": 255, "slot_id": 255}], "cfg": "0"}'
    )
    assert mapping == (65280, 65024, 65535)


def test_ams_and_external_spool_use_the_ams() -> None:
    file = sliced(use(1), use(2, side=LEFT))
    trays = {1: "sensor.ams_2_tray_3", 2: "sensor.left_spool"}
    message, mapping = start(file, printer(tray(1, 2), spool(LEFT)), trays)
    message = json.loads(message)
    assert message["use_ams"] is True
    assert message["ams_mapping"] == [6, -1]
    assert mapping == (258, 65024)


@pytest.mark.parametrize(
    ("kind", "asked", "sent"),
    [
        ("TPU", "auto", (False, 0)),
        ("ASA-Aero", "auto", (False, 0)),
        ("TPU", "on", (True, 1)),
        ("ASA", "auto", (False, 2)),
    ],
)
def test_soft_filament_is_not_calibrated_automatically(kind, asked, sent) -> None:
    file = sliced(use(kind=kind))
    trays = {1: "sensor.right_spool"}
    message, _ = start(file, printer(spool(RIGHT, kind)), trays, flow_calibration=asked)
    message = json.loads(message)
    assert (message["flow_cali"], message["extrude_cali_flag"]) == sent


def test_nothing_is_built_from_an_incomplete_choice() -> None:
    file = sliced(use(1), use(2))
    options = {"bed_leveling": "auto", "flow_calibration": "auto", "timelapse": False}
    for chosen in ({}, {1: tray(1, 2)}):
        with pytest.raises(ValueError, match="every used filament"):
            plan.start_message(file, chosen, "/cache/Box.gcode.3mf", **options)
        with pytest.raises(ValueError, match="every used filament"):
            plan.expected_mapping(file, chosen)
