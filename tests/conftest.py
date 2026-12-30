"""Fixtures that run the real bambu_lab with a simulated printer.

Nothing here is imported or started for a test that does not ask for it, so tests of the pure modules
need no Home Assistant.

    printer       the simulated H2D (tests/fake_printer.py), before anything talks to it
    bambu_entry   bambu_lab's config entry, loaded, with the printer's entities there
    link          a started PrinterLink for it, ready to send
    control_entry Bambu Control's config entry, loaded and ready to send
    control       its `Printer` for the simulated printer
    held          bambu_lab stands still with a message about the job until `held.set()`
    clock         `await clock.advance(120)` lets two minutes pass on the event loop at once
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import threading
import time

import pytest


async def wait_until(condition, timeout: float = 5.0) -> None:
    """Wait for something that threads or timers bring about."""
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.002)


class Clock:
    """Moves the event loop's time forward, for timeouts of minutes in the code under test."""

    def __init__(self, loop) -> None:
        self.ahead = 0.0
        loop.time = lambda: time.monotonic() + self.ahead

    async def advance(self, seconds: float, step: float = 0.5) -> None:
        """Let time pass in small steps, so that timers run in their order."""
        while seconds > 0:
            self.ahead += min(step, seconds)
            seconds -= step
            for _ in range(4):
                await asyncio.sleep(0)


@pytest.fixture
def clock(hass) -> Clock:
    return Clock(hass.loop)


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """bambu_lab writes media and storage files: never into the installed test package."""
    return hass_tmp_config_dir


@pytest.fixture
def make_printer(hass, monkeypatch: pytest.MonkeyPatch):
    """Return a function that builds simulated printers and lets bambu_lab find them."""
    from tests.fake_printer import FakePrinter, install

    if not (Path(__file__).parent / "vendor" / "custom_components" / "bambu_lab").is_dir():
        pytest.fail("bambu_lab is missing: run tools/fetch_bambu_lab.py")
    printers = []

    def make(serial: str = "MOCK-H2D", **options) -> FakePrinter:
        printers.append(FakePrinter(hass.loop, serial, **options))
        install(*printers, patch=monkeypatch.setattr)
        return printers[-1]

    yield make
    for printer in printers:
        printer.close()
        assert printer.violations == []


@pytest.fixture
def printer(request, make_printer):
    return make_printer(**getattr(request, "param", {}))


@pytest.fixture
async def bambu_entry(hass, printer, tmp_path: Path):
    entry = await add_bambu_entry(hass, printer, tmp_path)
    yield entry
    await unload(hass, entry, printer)


async def add_bambu_entry(hass, printer, media: Path):
    """Set up bambu_lab for a simulated printer and wait for its entities."""
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry, mock_component

    from tests.fake_printer import entry_data

    hass.config.media_dirs = {"local": str(media / "media")}
    # Large or needing a program, and not used by anything tested here.
    for component in ("frontend", "stream", "ffmpeg"):
        if component not in hass.config.components:
            mock_component(hass, component)
    entry = MockConfigEntry(domain="bambu_lab", **entry_data(printer))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    model = entry.data["device_type"]
    spool = f"{model}_{printer.serial}_ExternalSpool{'2' if model == 'H2D' else ''}_external_spool"
    await wait_until(lambda: er.async_get(hass).async_get_entity_id("sensor", "bambu_lab", spool))
    await hass.async_block_till_done()
    return entry


async def unload(hass, entry, printer) -> None:
    """Unload a bambu_lab entry and wait for its threads."""
    from homeassistant.config_entries import ConfigEntryState

    await hass.async_block_till_done()
    if entry.state is ConfigEntryState.LOADED:
        # bambu_lab trips over an unload while it is still connecting.
        await wait_until(lambda: hass.data["bambu_lab"][entry.entry_id].client.connected or not printer.reachable)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    await wait_until(lambda: not any(thread.name.startswith("H2D-") for thread in threading.enumerate()))


@pytest.fixture
async def link(hass, bambu_entry):
    from custom_components.bambu_control.bambu_link import LinkStatus, PrinterLink

    link = PrinterLink(hass, bambu_entry.entry_id)
    await link.async_start()
    await wait_until(lambda: link.status is LinkStatus.READY)
    yield link
    link.stop()


@pytest.fixture
async def control_entry(hass, bambu_entry):
    """Bambu Control, set up beside bambu_lab and ready to send."""
    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(domain="bambu_control", title="Bambu Control")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    printer = entry.runtime_data.by_entry[bambu_entry.entry_id]
    await wait_until(lambda: printer.status == "ready")
    await hass.async_block_till_done()
    yield entry
    if entry.state.recoverable and hass.config_entries.async_get_entry(entry.entry_id):
        await hass.config_entries.async_unload(entry.entry_id)


@pytest.fixture
def control(control_entry, bambu_entry):
    """The `Printer` of Bambu Control for the simulated printer."""
    return control_entry.runtime_data.by_entry[bambu_entry.entry_id]


@pytest.fixture
def held(control):
    """Let bambu_lab stand still with a message about the job until the event is set: it asks the cloud."""
    go_on, original = threading.Event(), control.link._tap.original

    def slow(mqtt, userdata, message) -> None:
        if b"gcode_state" in message.payload:
            go_on.wait(10)
        original(mqtt, userdata, message)

    control.link._tap.original = slow
    yield go_on
    go_on.set()
