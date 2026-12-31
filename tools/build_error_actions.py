#!/usr/bin/env python3
"""Build h2d_error_actions.json: which answers each error of the H2D offers, and which need a person there.

    python tools/build_error_actions.py tools/h2d-error-actions.json

The input is Bambu Lab's published action table for the H2D, with our own marks for what is safe from away.
Only codes, our action names and the mark "at the printer" are kept. ADDED holds what the table lacks.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

TARGET = Path(__file__).parents[1] / "custom_components" / "bambu_control" / "h2d_error_actions.json"

# The table's actions that send the same command have one name here. All others are never offered.
NAMES = {
    "resume": "resume",
    "resume_defects": "resume",
    "resume_solved": "resume",
    "ignore": "ignore",
    "ignore_remember": "ignore",
    "retry": "retry",
    "continue": "retry",
    "done": "done",
    "ok": "dismiss",
}
# Not in the table: a print whose file is missing. The job is over, but its message keeps the next start back.
ADDED = {"05004002": {"dismiss": False}}
FIRE_ALARM = "silence_alarm"
EXTINGUISHING = "0500C059"  # its OK would only take away the message that keeps the printer from being used


def build(table: dict[str, Any]) -> dict[str, dict[str, bool]]:
    """Return {code: {action: someone has to be at the printer}}."""
    remote = [table["suggested_remote"][group] for group in ("away", "away_after_camera_check")]
    replaced = table["studio_override"]
    found = {}
    for code in sorted(table["codes"].keys() | replaced.keys()):
        official = table["codes"].get(code, [])
        if FIRE_ALARM in official or code == EXTINGUISHING:
            continue
        safe = {NAMES[name] for group in remote for name in group.get(code, [])}
        if code in replaced and safe:
            safe = {"retry"}  # Bambu Studio shows Retry in the place of the table's action
        actions = {NAMES[name] for name in replaced.get(code, official) if name in NAMES}
        if actions:
            found[code] = {name: name != "dismiss" and name not in safe for name in sorted(actions)}
    return dict(sorted((found | ADDED).items()))


def main() -> None:
    table = json.loads(Path(sys.argv[1]).read_text())
    head = {"source": table["source"], "version": table["data_version"], "printer": "H2D"}
    codes = build(table)
    lines = ",\n".join(f"    {json.dumps(code)}: {json.dumps(actions)}" for code, actions in codes.items())
    text = json.dumps(head, indent=2).removesuffix("\n}") + f',\n  "codes": {{\n{lines}\n  }}\n}}\n'
    assert json.loads(text)["codes"] == codes
    TARGET.write_text(text)
    print(f"{TARGET.name}: {len(codes)} codes")


if __name__ == "__main__":
    main()
