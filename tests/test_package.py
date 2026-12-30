"""The files that Home Assistant and HACS read: what hassfest would check, and that they agree with the code."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re

from homeassistant.helpers.selector import validate_selector
import pytest
import yaml

from custom_components.bambu_control import commands, start
from custom_components.bambu_control.bambu_link import LinkStatus
from custom_components.bambu_control.const import DOMAIN, VERSION
from custom_components.bambu_control.services import ACTIONS

ROOT = Path(__file__).parent.parent
PACKAGE = ROOT / "custom_components" / DOMAIN
STRINGS = json.loads((PACKAGE / "strings.json").read_text())
SERVICES = yaml.safe_load((PACKAGE / "services.yaml").read_text())
ICONS = json.loads((PACKAGE / "icons.json").read_text())
MANIFEST = json.loads((PACKAGE / "manifest.json").read_text())
CODE = {path.name: ast.parse(path.read_text()) for path in PACKAGE.glob("*.py")}
# Codes with more than one text.
FREE = {key for key, value in STRINGS["exceptions"].items() if value["message"] == "{message}"}


def test_manifest() -> None:
    keys = list(MANIFEST)
    assert keys[:2] == ["domain", "name"] and keys[2:] == sorted(keys[2:])
    assert (MANIFEST["domain"], MANIFEST["version"]) == (DOMAIN, VERSION)
    assert re.fullmatch(r"\d+\.\d+\.\d+", VERSION)
    assert f"\n## {VERSION} " in (ROOT / "CHANGELOG.md").read_text()
    # bambu_lab is a custom integration too: as a hard dependency its absence would block our setup.
    assert MANIFEST["after_dependencies"] == ["bambu_lab"] and "dependencies" not in MANIFEST
    assert MANIFEST["requirements"] == []


def test_hacs() -> None:
    assert json.loads((ROOT / "hacs.json").read_text()) == {
        "name": MANIFEST["name"],
        "homeassistant": "2026.12.0",
        "render_readme": True,
    }


def test_english_is_the_source() -> None:
    assert json.loads((PACKAGE / "translations" / "en.json").read_text()) == STRINGS


def _texts(value) -> list[str]:
    return [text for item in value.values() for text in _texts(item)] if isinstance(value, dict) else [value]


def test_texts_are_plain() -> None:
    for text in _texts(STRINGS):
        assert text == text.strip() and text
        assert "—" not in text and "<" not in text and "'{" not in text


def test_every_error_has_its_text() -> None:
    exceptions = {key: value["message"] for key, value in STRINGS["exceptions"].items()}
    assert {key: exceptions[key] for key in commands.TEXTS} == commands.TEXTS
    assert set(exceptions) == set(commands.TEXTS) | FREE

    raised = set()
    for name, tree in CODE.items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args or not isinstance(node.args[0], ast.Constant):
                continue
            called = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if called in ("Notice", "notice", "_refuse", "_problem", "_block"):
                raised.add((name, node.args[0].value))
    codes = {code for _, code in raised} - {"door_open", "low_filament", "amount_unknown", "color_differs", "drying_other", "bed_type"}  # fmt: skip
    assert codes <= set(exceptions), codes - set(exceptions)
    assert set(commands.ERRNO.values()) <= set(exceptions)


def test_block_codes_of_the_contract_have_texts() -> None:
    contract = (ROOT / "docs" / "contract.md").read_text()
    blocks = re.search(r"Block codes: (.*?)\.\n", contract, re.DOTALL).group(1)
    assert set(re.findall(r"`(\w+)`", blocks)) <= FREE


def test_sensor_states_have_names_and_icons() -> None:
    sensors = STRINGS["entity"]["sensor"]
    assert set(sensors) == set(ICONS["entity"]["sensor"]) == {"control", "print_start", "printer_error"}
    assert set(sensors["control"]["state"]) == set(LinkStatus)
    assert set(sensors["print_start"]["state"]) == set(start.STATES)
    for key, icons in ICONS["entity"]["sensor"].items():
        assert set(icons["state"]) <= set(sensors[key]["state"])


@pytest.mark.parametrize("name", ACTIONS)
def test_actions(name: str) -> None:
    fields = {str(key) for key in ACTIONS[name][1]} | {"device_id"}
    texts = STRINGS["services"][name]
    assert set(SERVICES[name]["fields"]) == set(texts["fields"]) == fields
    assert texts["name"] and texts["description"]
    assert name in ICONS["services"]
    for field in SERVICES[name]["fields"].values():
        validate_selector(field["selector"])
        options = field["selector"].get("select")
        if options:
            assert set(options["options"]) == set(STRINGS["selector"][options["translation_key"]]["options"])


def test_no_action_is_missing() -> None:
    assert set(SERVICES) == set(STRINGS["services"]) == set(ICONS["services"]) == set(ACTIONS)


def test_limits_in_the_forms() -> None:
    fields = SERVICES["set_temperatures"]["fields"]
    for part, limit in (("left_nozzle", "nozzle"), ("right_nozzle", "nozzle"), ("bed", "bed"), ("chamber", "chamber")):
        assert fields[part]["selector"]["number"]["max"] == commands.LIMITS[limit]


def test_brand_images() -> None:
    brand = PACKAGE / "brand"
    for name, size in (("icon.png", 256), ("icon@2x.png", 512)):
        header = (brand / name).read_bytes()[:24]
        assert header[:8] == b"\x89PNG\r\n\x1a\n"
        assert (int.from_bytes(header[16:20]), int.from_bytes(header[20:24])) == (size, size)
