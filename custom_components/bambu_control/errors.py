"""Which answers an error of the printer offers.

The list is Bambu Lab's own table for the H2D with one addition (tools/build_error_actions.py). Whether somebody has
to be at the printer is our judgement. A code that is not in it, and a fire, offer nothing.
"""

from __future__ import annotations

import json
from pathlib import Path

RESUME = "resume"
IGNORE = "ignore"
RETRY = "retry"
DONE = "done"
DISMISS = "dismiss"

_TABLE = json.loads(Path(__file__).with_name("h2d_error_actions.json").read_text())


def actions(model: str, code: int) -> dict[str, bool]:
    """Return the possible answers. True: someone has to be at the printer for it."""
    if model != _TABLE["printer"]:
        return {}
    return dict(_TABLE["codes"].get(f"{code:08X}", {}))
