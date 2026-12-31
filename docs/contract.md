# Contract between Bambu Control and the printer card

API version 1. Bambu Control (`bambu_control`) sends the printer commands that the Bambu Lab
integration (`bambu_lab`) lacks, over that integration's existing connection. It opens no
connection of its own, stores no credentials and never reads the ones `bambu_lab` stores.

Rules that hold for every command:

- **Checked at the moment of sending**, against the printer's live state, whatever the card showed. A printer that was
  quiet for 10 seconds is asked for a sign of life first; when none comes within 5 seconds, the command is refused with `not_ready`.
  Only a target of 0 is sent without asking. When that target already seems to be 0, the printer is asked before `{"sent": false}`.
- **Sent once.** Nothing is ever retried or queued by this integration.
- **Answered honestly.** The printer's own reply (matched by command and `sequence_id`) is read, and
  success is claimed only when the printer's status shows the result. "Not confirmed" is its own outcome.
- **Refused with a reason** when a rule is not met. `ServiceValidationError` = nothing was sent.
  `HomeAssistantError` = it was sent, and the printer refused it or did not confirm it.
- Sides: `left` = extruder 1, `right` = extruder 0.

## 1. Entities (one set per printer, on the printer's own device)

Found by `platform: "bambu_control"`, `device_id` = the printer, and `translation_key`.

### `sensor` · `control`: can commands be sent?

State: `ready`, `starting` (Home Assistant or the printer data is not complete yet), `offline`,
`signing_required` (Developer LAN mode is off), `untested_version` (the installed `bambu_lab` is
not one this version was tested with), `unavailable_integration` (`bambu_lab` is missing or not loaded).

Attributes: `api_version` (1), `version`, `bambu_lab_version`, `supports` (list, see below),
`limits` (°C: `{"nozzle": 350, "bed": 120, "chamber": 65}`), `nozzles`
(`{"left": {"diameter": 0.4, "flow": "standard" | "high_flow" | "tpu_high_flow" | null}, "right": {…}}`),
`blocked` (codes of what keeps the printer from starting any print now, such as `["printer_busy"]`; empty while not `ready`).

`supports`: `start_print`, `nozzle_temperature`, `bed_temperature`, `chamber_temperature`,
`select_nozzle`, `load_filament`, `unload_filament`, `answer_error`, `calibrate_bed_leveling`,
`calibrate_vibration`, `calibrate_motor_noise`, `calibrate_nozzle_offset`, `calibrate_high_temperature_bed`.
Empty for printers other than the H2D, for an untested version, and until the first data has arrived.

### `sensor` · `print_start`: the start in progress, or the last one

State: `idle`, `checking`, `uploading`, `starting`, `started`, `failed`, `unconfirmed`, `cancelled`.
Attributes: `start_id`, `path`, `plate`, `title`, `task_name` (the name given to the printer; map it to `title` for
display; null until `starting`), `progress` (0–100 while uploading, else null), `code` and `message`, `changed_at`.
Back to `idle` after a Home Assistant restart. A `start_print` that is refused at once leaves this sensor as it is.

`code` and `message` say why:

- `failed`: a block code of the plan, or `printer_refused`, `start_failed`, `tray_changed`, `printer_used`,
  `upload_failed`, `upload_too_slow`, `command_running`, `start_broken`.
- `failed` with **`wrong_trays`: the print is running, but from other trays than chosen.** The print is not stopped.
  The card must show this as an alarm while the printer prints.
- `unconfirmed`: `not_confirmed`, or `trays_unknown` (the print runs, its trays could not be checked).
- `cancelled`: null when a person cancelled, `interrupted` when a reload did.

### `sensor` · `printer_error`: the error that blocks the printer now

State: `none` or `0500_8051` style code from the raw value (`bambu_lab` hides unknown codes and cuts long ones).
Attributes: `message` (the integration's text when it has one, else null), `actions`: list of
`{"action": "ignore" | "retry" | "done" | "dismiss" | "resume", "at_printer": bool}`. `at_printer` = someone must have
looked at the printer, in our own judgement (Bambu Lab's table says nothing about it); the card asks for that (also when
the field is missing). Actions come from Bambu Lab's published
table, plus `dismiss` for a print whose file is missing (`0500_4002`); several of the table's buttons share one name here
(`resume` also covers "resume with defects" and "problem solved", `retry` also "continue", `dismiss` is OK). Unknown code =
empty list; a fire also has none. The card asks before `ignore`, `resume` and `retry` in any case.

## 2. Reads (WebSocket; need read permission on the printer's `control` entity)

### `bambu_control/prints` `{device_id}`

```jsonc
{ "prints": [ Print ], "timelapses": [ { "id", "title", "saved_at", "size", "picture", "url" } ], "skipped": 0 }
```

`Print`:

```jsonc
{
  "path": "cache/123456-Name.gcode.3mf",  // key for plan and start_print, relative to the prints folder
  "title": "Name", "plate_name": "…" | null, "plate": 1,
  "saved_at": "2026-01-30T10:00:00+02:00", "size": 123456,
  "seconds": 3600 | null, "grams": 24.75 | null,
  "filaments": [ { "filament": 1, "type": "PETG", "color": "#000000", "grams": 24.75, "nozzle": "left" | "right" | null } ],
  "plate_type": "textured_plate" | null, "plate_type_name": "Textured PEI plate" | null, "objects": 3,
  "picture": "/api/…signed…" | null,
  "problem": { "code": "nozzle_flow", "message": "…" } | null   // cannot start on this printer as it is now
}
```

While the printer cannot be asked, `problem` is the lasting reason from its last known state, else `not_ready`: ask again
when `control` becomes `ready`.

Newest first. Unreadable files are counted in `skipped`, never shown half-parsed. Pictures and videos are signed URLs.
Each works for 24 hours and stays the same for 12, so that browsers can cache it: a link in a new list has at least 12 hours
left. A Core restart ends them all. The card asks again before that time is over, after a lost connection, and once when a
picture does not load; it never loads a link that is too old, as Home Assistant reports that as a failed login.

### `bambu_control/plan` `{device_id, path, plate}`

Everything the Start page shows, worked out in one place:

```jsonc
{
  "print": Print,
  "filaments": [ {
    "filament": 1, "type": "PETG", "color": "#000000", "grams": 24.75, "nozzle": "right",
    "suggested": "sensor.…_tray_3" | null,
    "trays": [ { "entity_id": "sensor.…", "ams": 2 | null, "tray": 3 | null, "external": "left" | "right" | null,
                 "type": "PETG", "name": "…", "color": "#000000", "remain": 71 | null, "fits": true,
                 "reason": null | "material" | "empty" | "unknown_material" | "drying",
                 "warnings": [ { "code", "message" } ] } ]   // for this tray alone
  } ],
  "blocked": [ { "code", "message" } ],   // non-empty: Start stays disabled
  "warnings": [ { "code", "message" } ]
}
```

`trays` holds only the trays that can reach the filament's nozzle. The plan's own `warnings` describe the `suggested`
trays; for another choice the card shows that tray's `warnings`. `suggested` can be null although trays fit (two
different colours, one tray): the card then asks for a choice, and Start stays disabled until every filament has a tray.
While the printer cannot be asked, `blocked` starts with `not_ready` and the trays are the last known ones or empty.
The card asks for the plan again when the printer's status, trays or doors change, or `blocked` of `control`: an update, an
AMS set-up and an interrupted start end without any other sign. Asking also brings `control` up to date, so both say the same.

Errors of both reads carry a code, an English message, `translation_key` and placeholders: `not_ready` (`bambu_lab` is not
loaded, or keeps its data elsewhere), `not_set_up`, `unknown_printer`, `file_missing`, `unreadable`, and Home Assistant's own
`unauthorized` and `invalid_format`.

Block codes: `not_ready`, `printer_busy`, `start_in_progress`, `printer_error`, `filament_moving`, `other_printer_model`,
`nozzle_size`, `nozzle_flow`, `nozzle_unknown`, `no_tray`, `no_storage`, `file_missing`, `file_changed`, `unreadable`.
Warning codes: `door_open`, `low_filament`, `amount_unknown`, `color_differs`, `drying_other`, `bed_type`.

## 3. Actions (services; need control permission on the printer's `control` entity)

All take `device_id` (the printer). All may return a response: `start_print` returns `{"start_id"}`, `cancel_start` `{}`, the
others `{"sent": true | false}`. `false` means that the printer already was as wanted; that is a success.

One command at a time per printer: a second one is refused with `command_running`, never queued. During a start
`select_nozzle`, `load_filament`, `unload_filament` and `calibrate` are refused with `start_in_progress`; between its last
check and its result everything else is refused too. When a reload interrupts a start whose command was already sent, these
four and a new start stay refused with `start_in_progress` until the printer shows the job, for at most a minute.
Every refusal has its code as `translation_key` (texts in `translations/en.json`).

While the printer reports a fire (`0300_8044`, `0300_C056`, `0500_C059`) everything that moves or heats is refused with
`printer_error`, whatever else the table allows; while it installs an update, with `printer_busy`. Targets of 0 are still
sent. While the AMS is being set up, loading, unloading and a start are refused with `filament_moving`.
During a fire the card also holds back what it sends through `bambu_lab`: Resume, movements, drying and higher targets.

| Action | Fields | Allowed when | Proof |
| --- | --- | --- | --- |
| `start_print` | `path`, `plate`, `trays` (`{"1": entity_id}`; one per used filament), `bed_leveling` / `flow_calibration` (`auto`, `on`, `off`), `timelapse` (bool), `plate_is_empty` (must be `true`) | `plan` has no blocks and every tray fits | returns `{"start_id"}` once checked; the rest is in `print_start` |
| `cancel_start` | `start_id` | before the start command is sent (else `start_sent` or `start_over`), also while `control` is not ready | `print_start` = `cancelled` |
| `set_temperatures` | any of `left_nozzle`, `right_nozzle`, `bed`, `chamber` (whole °C, 0 = off; the chamber heats from 40) | ready; several changes belong in one call | reported targets |
| `select_nozzle` | `nozzle` | idle or paused, no filament moving | active nozzle |
| `load_filament` | `tray` (entity_id) | idle, no filament moving, tray filled, its material and nozzle known, the source of filament that is still in the nozzle known, its AMS and the one that takes the old filament back not drying | loading begins or is done |
| `unload_filament` | `nozzle` | idle, no filament moving, filament in that nozzle, its AMS not drying | that nozzle begins to empty, or is empty |
| `calibrate` | booleans `bed_leveling`, `vibration`, `motor_noise`, `nozzle_offset`, `high_temperature_bed`; `plate_is_empty` (`true`) | idle; for the high-temperature bed nothing is loaded | the calibration job runs |
| `answer_error` | `code` (as shown), `action`, `at_printer` (`true` where the action needs it) | that same error is still there; `ignore` and `resume`: the print is paused and may go on from here; during an update only `dismiss` | the error clears (and the print stays out of pause for `ignore` / `resume`) |

## 4. What the card does without Bambu Control, or with another API version

It works as before: no Prints page, only the active nozzle can be heated, loading and drying through `bambu_lab`.
`api_version` greater than 1 is treated as compatible; the card uses only what `supports` lists.
