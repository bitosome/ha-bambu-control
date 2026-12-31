# Bambu Control

![Bambu Control](custom_components/bambu_control/brand/icon.png)

A Home Assistant integration that adds printer commands to the [Bambu Lab integration](https://github.com/greghesp/ha-bambulab): starting a saved print again, the temperature of each nozzle, switching nozzles, loading and unloading filament, calibration, and answers to printer errors.

It uses the connection that the Bambu Lab integration already has. It opens no connection of its own and never reads or stores the printer's access code. It is made for the Bambu Lab H2D. Other printers get the sensors, but no commands.

For buttons on a dashboard, use it with the [Bambu Lab Printer Card](https://github.com/bitosome/3d-printer-card).

This is a private project, not a product of Bambu Lab.

> No command of Bambu Control has been tried on a real printer yet, only on a simulated one. Read [First use at the printer](#first-use-at-the-printer) before you use it.

<!-- ha-marketplace:exclude-start -->
## Install

You need Home Assistant 2026.12 or newer.

1. Set up your printer in the Bambu Lab integration. Version 3.0.2 is tested.
2. Open Settings > Marketplace, choose **Custom repositories** in its menu and add `https://github.com/bitosome/ha-bambu-control` as an **Integration**. If GitHub is not connected yet, you are asked to connect it.
3. Download Bambu Control there and restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Set up

1. Turn on **Developer LAN mode** on the printer. Without it the printer only accepts commands from Bambu Lab's own programs.
2. Add **Bambu Control** in Settings > Devices & services. It asks nothing and serves all your printers, also those you add later.

### Versions of Bambu Lab

Bambu Control uses internal parts of the Bambu Lab integration, and an update can change them. With a version that was not tested, it sends nothing and shows a repair message. You can allow such versions in the options of Bambu Control. Then try the commands next to the printer first.

## Sensors

They are on the printer's own device. The history keeps their states, but not their attributes.

| Sensor | Shows |
| --- | --- |
| Control | Whether commands can be sent: ready, starting, offline, Developer LAN mode is off, Bambu Lab version not tested, or Bambu Lab is not loaded |
| Print start | The start of a print: checking, uploading with its progress, starting, and then started, failed, not confirmed or cancelled. Its `message` says why. It is idle again after a restart of Home Assistant |
| Printer error | The code of the error that the printer shows, its text, and the answers that are possible |

## Actions

All actions take the printer's device. A user needs the right to control the printer's **Control** sensor.

| Action | What it does | When |
| --- | --- | --- |
| `bambu_control.start_print` | Starts a print that Home Assistant has saved. See [below](#start-a-print) | Idle, and everything fits |
| `bambu_control.cancel_start` | Gives up a start, named by its `start_id` | Until the start command is sent |
| `bambu_control.set_temperatures` | Sets `left_nozzle`, `right_nozzle` (up to 350 °C), `bed` (up to 120 °C) and `chamber` (40 to 65 °C). 0 turns a heater off | Always. During a fire alarm or an update of the printer only 0 |
| `bambu_control.select_nozzle` | Switches to the `left` or `right` nozzle | Idle or paused |
| `bambu_control.load_filament` | Loads a tray, given by its entity, into the nozzle it feeds | Idle, and the AMS is not drying |
| `bambu_control.unload_filament` | Empties the `left` or `right` nozzle | Idle, and the AMS is not drying |
| `bambu_control.calibrate` | Runs `bed_leveling`, `vibration`, `motor_noise`, `nozzle_offset` or `high_temperature_bed` | Idle, with an empty plate. The last one also needs empty nozzles |
| `bambu_control.answer_error` | Answers the error that the printer shows: `ignore`, `retry`, `done`, `dismiss` or `resume` | That error is still there and offers the answer. During an update of the printer only `dismiss` |

The Control sensor lists what works with your printer in its `supports` attribute.

```yaml
action: bambu_control.set_temperatures
data:
  device_id: 0123456789abcdef0123456789abcdef
  left_nozzle: 220
  bed: 60
```

### Start a print

The Bambu Lab integration keeps files that the printer has printed; how many is one of its options. Bambu Control starts these again, and nothing else: it cannot slice, and it does not see files that are only on the printer. The [Bambu Lab Printer Card](https://github.com/bitosome/3d-printer-card) (from version 0.11.0) lists these files and shows which trays fit. Without a card, name the file yourself:

```yaml
action: bambu_control.start_print
data:
  device_id: 0123456789abcdef0123456789abcdef
  path: "cache/123456-Test cube.gcode.3mf"
  plate: 1
  trays:
    "1": sensor.h2d_ams_2_tray_3
  plate_is_empty: true
response_variable: start
```

`trays` names one tray for every filament that the print uses. `bed_leveling` and `flow_calibration` are `auto`, `on` or `off`, and `timelapse` is `true` or `false`.

1. Bambu Control checks the file, the printer and the trays, and returns the `start_id`. From then on, follow the **Print start** sensor.
2. If the file is not on the printer's USB stick, it is copied there. This may take minutes. Until it is done you can cancel, but the copy itself runs to its end.
3. Everything is checked again. If a chosen tray or the file has changed in the meantime, or the printer has done something else, nothing is sent.
4. The start command is sent once. The sensor shows **Started** only when the printer reports a new job with the chosen trays.

A start is refused while any job exists, also a paused one, and while the printer shows an error, moves filament or has no USB stick. It is also refused when the file was sliced for another printer, nozzle size or nozzle flow, and when a tray is empty, holds another material, feeds the other nozzle or belongs to an AMS that is drying.

- **Not confirmed** means that nobody knows whether the print began. Look at the printer before you try again.
- "The printer uses other trays than you chose" is an alarm: the print is running. Bambu Control does not stop it for you.
- When Bambu Lab or Bambu Control is reloaded before the command is sent, the start is cancelled. After that, it becomes **Not confirmed**, and a new start is refused for up to a minute, because the printer may still begin.

### What an action tells you

- **An error before anything was sent** says why the command was refused. The state of the printer is checked at that moment, not what a dashboard showed. A printer that has been quiet is asked first, which can take 5 seconds. Only a heater is turned off without asking.
- **An error after it was sent** means that the printer refused it, stopped with an error, or did not confirm it. Look at the printer before you try again. Bambu Control never repeats a command by itself.
- **No error** means that the printer's status shows the result. With `response_variable` you also get `sent`: it is `false` when the printer already was as you wanted and nothing was sent.

`start_print` is different: no error only means that the start was accepted. What becomes of it shows on the **Print start** sensor.

Loading, unloading and calibrating take minutes. These actions end as soon as the printer has begun. Follow the rest on the sensors of the Bambu Lab integration, and watch **Printer error**: an external spool, for example, must be fed by hand, and the printer asks for that with an error.

Only one command runs at a time for each printer. A second one is refused, not queued. While a print is being started, only temperatures and answers to errors are possible, and not even these in the time between the start command and its result.

### Limits of what can be checked

- The printer does not say whether something is on the plate. `start_print` and `calibrate` need `plate_is_empty: true`, and somebody has to look.
- The printer cannot see what is on an external spool, and it knows the amount left only for spools of Bambu Lab.
- Bambu Control does not know which plate lies on the bed. The printer itself may notice a wrong one and pause.
- `answer_error` needs `at_printer: true` for every answer that we did not judge safe from away. That judgement is ours, not Bambu Lab's. The other answers deserve a look too, for example with the camera, before a print goes on.
- A chamber temperature below 40 °C is refused, because the heater does not work there.
- While a print keeps the chamber cool, the chamber heater can only be turned off.
- The fire alarm can only be answered at the printer.

## First use at the printer

All tests run on a simulated H2D. Its behaviour comes from recordings and published facts, but no command has reached a real one. So stay at the printer when you use an action for the first time, watch what it does, and be ready to stop it on its screen. Begin with the harmless ones, in this order:

| First use | What is not known yet |
| --- | --- |
| `set_temperatures`: the bed to 40 °C, then one nozzle, then the other | Whether the printer heats the nozzle that was named |
| `select_nozzle` | Whether it is done within a minute. After that it counts as not confirmed |
| `unload_filament` and `load_filament` from an AMS, with filament in one nozzle only | Whether the printer begins within 30 seconds |
| `unload_filament` with filament in both nozzles | Which nozzle the printer empties. Some printers of Bambu Lab unload whatever is loaded |
| `start_print`: a small print with one filament from an AMS | Whether the printer finds the file under this address, and which name and trays it then reports |
| `start_print` with both nozzles | Whether the second nozzle takes its filament from the chosen tray. Stay until it has changed once |
| `start_print`, `load_filament` and `unload_filament` with an external spool, above all the left one | Nearly everything. An AMS and an external spool in one print has not been seen anywhere |
| `calibrate`, one calibration at a time | Whether each name starts that calibration. The numbers are known from another model, the H2S |
| `answer_error` | `ignore` was only seen on another model, the H2C. The other answers follow Bambu Lab's own programs |

If the printer does something else than you asked for, stop it, do not use that action again, and report it.

## Remove

1. Delete **Bambu Control** in Settings > Devices & services. Its sensors disappear. The Bambu Lab integration and the printer stay as they are.
2. Remove the download and restart Home Assistant.

The files that were copied for a print stay in the `cache` folder of the printer's USB stick. You can delete them there.

## If something does not work

The repair messages of Home Assistant say what to do about Developer LAN mode and about versions. When a file is copied to the printer, the Bambu Lab integration writes the error "Failed to copy file to local cache ... are the same file" to the log. It is harmless: the file is already where it belongs.

For anything else, download the diagnostics of Bambu Control and add them to an [issue](https://github.com/bitosome/ha-bambu-control/issues). They contain versions and states, but no serial number, print names or addresses.

<!-- ha-marketplace:exclude-start -->
## Development

[docs/contract.md](docs/contract.md) describes what a dashboard card can rely on.

```bash
pip install -r requirements-test.txt
python tools/fetch_bambu_lab.py   # the tested Bambu Lab integration, for the tests only
python -m pytest -q
```

The tests run the real Bambu Lab integration against a simulated H2D. No printer is needed and none is contacted.

`tools/build_error_actions.py` makes `h2d_error_actions.json`, the list of answers to each error, from `tools/h2d-error-actions.json`: Bambu Lab's published table for the H2D in our action names, with our own marks for what is safe from away. The icon is `custom_components/bambu_control/brand/icon.svg`; the PNG files next to it are drawn from it at 256 and 512 pixels.
<!-- ha-marketplace:exclude-end -->

## License

[MIT](LICENSE)
