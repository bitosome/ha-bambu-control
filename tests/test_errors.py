"""The table of answers to printer errors."""

from __future__ import annotations

import json
from pathlib import Path

from custom_components.bambu_control import errors, plan

TABLE = json.loads(Path(errors.__file__).with_name("h2d_error_actions.json").read_text())["codes"]


def test_known_errors() -> None:
    assert errors.actions("H2D", 0x05008051) == {"ignore": False, "resume": True}  # wrong plate
    assert errors.actions("H2D", 0x07FF8007) == {"done": True, "retry": True}  # feed the external spool by hand
    assert set(errors.actions("H2D", 0x0300404B)) == {"dismiss"}


def test_a_start_without_its_file_can_be_cleared() -> None:
    """Our own addition: Bambu Lab's table does not name this error, and it keeps the next start back."""
    assert errors.actions("H2D", 0x05004002) == {"dismiss": False}


def test_nothing_is_offered_for_what_is_not_known() -> None:
    assert errors.actions("H2D", 0) == {}
    assert errors.actions("H2D", 0x01020304) == {}
    assert errors.actions("X1C", 0x05008051) == {}
    assert errors.actions("H2D", 0x5008051 + (1 << 32)) == {}


def test_the_fire_alarm_is_never_answered_from_here() -> None:
    assert plan.FIRE == {0x03008044, 0x0300C056, 0x0500C059}
    for code in plan.FIRE:
        assert errors.actions("H2D", code) == {}


def test_the_table_holds_only_known_answers() -> None:
    known = {errors.RESUME, errors.IGNORE, errors.RETRY, errors.DONE, errors.DISMISS}
    assert len(TABLE) == 410
    for code, offered in TABLE.items():
        assert len(code) == 8 and code == f"{int(code, 16):08X}"
        assert offered and offered.keys() <= known
        assert all(isinstance(there, bool) for there in offered.values())


def test_a_caller_cannot_change_the_table() -> None:
    errors.actions("H2D", 0x05008051).clear()
    assert errors.actions("H2D", 0x05008051)
