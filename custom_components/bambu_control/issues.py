"""Repair issues: the two things that only the user can put right. They disappear when that is done."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .bambu_link import TESTED_BAMBU_LAB, LinkStatus
from .const import DOMAIN
from .plan import FILE_MODELS

if TYPE_CHECKING:
    from .printer import BambuControlEntry, Printer

UNTESTED = "untested_version"
SIGNING = "signing_required"
README = "https://github.com/bitosome/ha-bambu-control#readme"

# Statuses that say nothing about the version of bambu_lab, or about the Developer LAN mode.
_UNDECIDED = frozenset({LinkStatus.STARTING, LinkStatus.UNAVAILABLE_INTEGRATION})


@callback
def update(hass: HomeAssistant, entry: BambuControlEntry, printers: Collection[Printer]) -> None:
    """Create and delete the issues. Keeps them while it is not known whether they are solved."""
    untested = [printer for printer in printers if printer.status is LinkStatus.UNTESTED_VERSION]
    if untested:
        values = {
            "version": untested[0].link.bambu_lab_version or "?",
            "tested": ", ".join(sorted(TESTED_BAMBU_LAB)),
        }
        _create(hass, entry, UNTESTED, UNTESTED, values)
    elif not printers or any(printer.status not in _UNDECIDED for printer in printers):
        ir.async_delete_issue(hass, DOMAIN, UNTESTED)

    for printer in printers:
        issue_id = f"{SIGNING}_{printer.link.entry_id}"
        # Only for printers that there are commands for: the mode makes a printer less protected.
        if printer.status is LinkStatus.SIGNING_REQUIRED and printer.device.model in FILE_MODELS:
            name = printer.device.name_by_user or printer.device.name or "?"
            _create(hass, entry, issue_id, SIGNING, {"printer": name})
        elif printer.status in (LinkStatus.READY, LinkStatus.SIGNING_REQUIRED):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


def _create(hass: HomeAssistant, entry: BambuControlEntry, issue_id: str, key: str, values: dict[str, str]) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        config_entry_id=entry.entry_id,
        is_fixable=False,
        learn_more_url=README,
        severity=ir.IssueSeverity.WARNING,
        translation_key=key,
        translation_placeholders=values,
    )


@callback
def forget(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the issue of a printer that is gone."""
    ir.async_delete_issue(hass, DOMAIN, f"{SIGNING}_{entry_id}")
