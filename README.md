# Bambu Control

![Bambu Control](custom_components/bambu_control/brand/icon.png)

A Home Assistant integration that adds printer commands to the [Bambu Lab integration](https://github.com/greghesp/ha-bambulab): the temperature of each nozzle, switching nozzles, loading and unloading filament, calibration, and answers to printer errors.

It uses the connection that the Bambu Lab integration already has. It opens no connection of its own and never reads or stores the printer's access code. It is made for the Bambu Lab H2D. Other printers get the sensors, but no commands.

This is a private project, not a product of Bambu Lab.

<!-- ha-marketplace:exclude-start -->
## Install

1. Set up your printer in the Bambu Lab integration. Version 3.0.2 is tested.
2. Add `https://github.com/bitosome/ha-bambu-control` to HACS as an **Integration**, download it and restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Set up

1. Turn on **Developer LAN mode** on the printer. Without it the printer only accepts commands from Bambu Lab's own programs.
2. Add **Bambu Control** in Settings > Devices & services. It asks nothing and serves all your printers, also those you add later.

Home Assistant 2026.12 or newer is needed.

### Versions of Bambu Lab

Bambu Control uses internal parts of the Bambu Lab integration, and an update can change them. With a version that was not tested, it sends nothing and shows a repair message. You can allow such versions in the options of Bambu Control. Then try the commands next to the printer first.

## Sensors

They are on the printer's own device. The history keeps their states, but not their attributes.

| Sensor | Shows |
| --- | --- |
| Control | Whether commands can be sent: ready, starting, offline, Developer LAN mode is off, Bambu Lab version not tested, or Bambu Lab is not loaded |
| Print start | The start of a print that Home Assistant sends |
| Printer error | The code of the error that the printer shows, its text, and the answers that are possible |

## Actions

All actions take the printer's device. A user needs the right to control the printer's **Control** sensor.

| Action | What it does | When |
| --- | --- | --- |
| `bambu_control.set_temperatures` | Sets `left_nozzle`, `right_nozzle` (up to 350 °C), `bed` (up to 120 °C) and `chamber` (40 to 65 °C). 0 turns a heater off | Always |
| `bambu_control.select_nozzle` | Switches to the `left` or `right` nozzle | Idle or paused |
| `bambu_control.load_filament` | Loads a tray, given by its entity, into the nozzle it feeds | Idle, and the AMS is not drying |
| `bambu_control.unload_filament` | Empties the `left` or `right` nozzle | Idle, and the AMS is not drying |
| `bambu_control.calibrate` | Runs `bed_leveling`, `vibration`, `motor_noise`, `nozzle_offset` or `high_temperature_bed` | Idle, with an empty plate. The last one also needs empty nozzles |
| `bambu_control.answer_error` | Answers the error that the printer shows: `ignore`, `retry`, `done`, `dismiss` or `resume` | That error is still there and offers the answer |

`bambu_control.start_print` and `bambu_control.cancel_start` exist, but this version refuses them. The Control sensor lists what works in its `supports` attribute.

```yaml
action: bambu_control.set_temperatures
data:
  device_id: 0123456789abcdef0123456789abcdef
  left_nozzle: 220
  bed: 60
```

### What an action tells you

- **An error before anything was sent** says why the command was refused. The state of the printer is checked at that moment, not what a dashboard showed.
- **An error after it was sent** means that the printer refused it, stopped with an error, or did not confirm it. Look at the printer before you try again. Bambu Control never repeats a command by itself.
- **No error** means that the printer's status shows the result. With `response_variable` you also get `sent`: it is `false` when the printer already was as you wanted and nothing was sent.

Loading, unloading and calibrating take minutes. These actions end as soon as the printer has begun. Follow the rest on the sensors of the Bambu Lab integration, and watch **Printer error**: an external spool, for example, must be fed by hand, and the printer asks for that with an error.

Only one command runs at a time for each printer. A second one is refused, not queued.

### Limits of what can be checked

- The printer does not say whether something is on the plate. `calibrate` needs `plate_is_empty: true`, and somebody has to look.
- `answer_error` needs `at_printer: true` where Bambu Lab's list expects somebody at the printer. The other answers deserve a look too, for example with the camera, before a print goes on.
- A chamber temperature below 40 °C is refused, because the heater does not work there.
- While a print keeps the chamber cool, the chamber heater can only be turned off.
- The fire alarm can only be answered at the printer.

## If something does not work

The repair messages of Home Assistant say what to do about Developer LAN mode and about versions. For anything else, download the diagnostics of Bambu Control and add them to an [issue](https://github.com/bitosome/ha-bambu-control/issues). They contain versions and states, but no serial number, print names or addresses.

<!-- ha-marketplace:exclude-start -->
## Development

[docs/contract.md](docs/contract.md) describes what a dashboard card can rely on.

```bash
pip install -r requirements-test.txt
python tools/fetch_bambu_lab.py   # the tested Bambu Lab integration, for the tests only
python -m pytest -q
```

The tests run the real Bambu Lab integration against a simulated H2D. No printer is needed and none is contacted.

`tools/build_error_actions.py` makes `h2d_error_actions.json`, the list of answers to each error, from Bambu Lab's published table. The icon is `custom_components/bambu_control/brand/icon.svg`; the PNG files next to it are drawn from it at 256 and 512 pixels.
<!-- ha-marketplace:exclude-end -->

## License

[MIT](LICENSE)
