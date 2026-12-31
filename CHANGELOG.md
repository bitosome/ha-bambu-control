# Changelog

## 0.1.0 — 2026-12-31

First version. Tested with Bambu Lab 3.0.2 and a simulated H2D, not with a real printer.

- Lists the prints and timelapses that Home Assistant has saved, and works out which trays fit.
- Starts a saved print: checks everything, copies the file to the printer when it is missing, checks again, and follows the start until the printer has begun.
- Sets the temperature of each nozzle, the bed and the chamber.
- Switches nozzles, loads and unloads filament, and runs the printer's calibrations.
- Answers printer errors with the actions that Bambu Lab offers for them.
- Adds three sensors to the printer: whether it can be controlled, the start of a print, and its error.
- Shows a repair message when Developer LAN mode is off, or when the installed version of Bambu Lab was not tested.
