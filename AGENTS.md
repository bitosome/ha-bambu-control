# Bambu Control

<!-- workspace-pointer -->
## Shared workspace rules

Part of the bitosome Home Assistant workspace. Shared rules, access (SSH, ha-mcp) and processes
are in `../AGENTS.md` (the workspace entry point) and `../home-assistant-knowledge/`; they take
precedence over this file. Build, test, release and known gotchas for this repo:
[repo catalog](../home-assistant-knowledge/docs/repo-catalog.md#ha-bambu-control).

- Edit and release from this checkout; never patch production directly.
- Push, tag/release, HACS install, production changes, reloads and restarts need the owner's explicit approval.
- After a release or install, update `docs/current-state.md` and `docs/changelog.md` in the knowledge repo.

## This repository

- `docs/contract.md` fixes what the printer card (`3d-printer-card`) may rely on. Change it first, then the code and the card.
- Never send a command to a real printer to try something. The simulator in `tests/fake_printer.py` runs the real `bambu_lab`; its rules come from recorded and published behaviour of the printer.
- `bambu_link.py` is the only module that touches `bambu_lab`. Never read the options of its entries: they hold the access code.
- Every command goes through `Printer.run` in `printer.py`: checked on a fresh snapshot, sent once, never queued or repeated, successful only when the status shows it. The start of a print has its own way through `start.py`, with the same rules.
- Never offered: silencing the fire alarm, aborting a filament change, starting while any job exists.
- A new error needs its text in `commands.TEXTS`, `strings.json` and `translations/en.json`. `tests/test_package.py` compares them.
- No serial numbers, access codes, print names or pictures of a real installation. Test data is made up.
- Facts about Bambu Studio and OrcaSlicer (AGPL) may be used, their code and texts may not.

A new version of `bambu_lab`: update `tools/fetch_bambu_lab.py`, run all tests, and only then add it to `TESTED_BAMBU_LAB`.

Keep the version in `manifest.json`, `const.py` and `CHANGELOG.md` the same. The release workflow compares the tag with the manifest.
