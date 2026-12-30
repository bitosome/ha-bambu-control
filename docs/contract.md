# Contract between Bambu Control and the printer card

API version 1. Bambu Control (`bambu_control`) sends the printer commands that the Bambu Lab
integration (`bambu_lab`) lacks, over that integration's existing connection. It opens no
connection of its own, stores no credentials and never reads the ones `bambu_lab` stores.

Rules that hold for every command:

- **Checked at the moment of sending**, against the printer's live state, whatever the card showed.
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
`limits` (`{"nozzle": 350, "bed": 120, "chamber": 65}`), `nozzles`
(`{"left": {"diameter": 0.4, "flow": "standard" | "high_flow" | "tpu_high_flow" | null}, "right": {…}}`).

`supports`: `start_print`, `nozzle_temperature`, `bed_temperature`, `chamber_temperature`,
`select_nozzle`, `load_filament`, `unload_filament`, `answer_error`, `calibrate_bed_leveling`,
`calibrate_vibration`, `calibrate_motor_noise`, `calibrate_nozzle_offset`, `calibrate_high_temperature_bed`.

### `sensor` · `print_start`: the start in progress, or the last one

State: `idle`, `checking`, `uploading`, `starting`, `started`, `failed`, `unconfirmed`, `cancelled`.
Attributes: `start_id`, `path`, `title`, `task_name` (the name given to the printer; map it to `title` for
display), `progress` (0–100 while uploading, else null), `code` and `message` (failed / unconfirmed), `changed_at`.
Back to `idle` after a Home Assistant restart.

### `sensor` · `printer_error`: the error that blocks the printer now

State: `none` or `0500_8051` style code from the raw value (`bambu_lab` hides unknown codes and cuts long ones).
Attributes: `message` (the integration's text when it has one, else null), `actions`: list of
`{"action": "ignore" | "retry" | "done" | "dismiss" | "resume", "at_printer": bool}`. `at_printer` = someone must have
looked at the printer; the card asks for that. Actions come from Bambu Lab's published table. Unknown code = empty list.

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
  "problem": { "code": "nozzle_flow", "message": "…" } | null   // can never start on this printer as it is now
}
```

Newest first. Unreadable files are counted in `skipped`, never shown half-parsed. Pictures and videos are signed URLs,
stable for hours so browsers can cache them; after a Core restart the card asks again once.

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
                 "reason": null | "material" | "empty" | "unknown_material" | "drying" } ]
  } ],
  "blocked": [ { "code", "message" } ],   // non-empty: Start stays disabled
  "warnings": [ { "code", "message" } ]
}
```

`trays` holds only the trays that can reach the filament's nozzle. The card asks for the plan again when the printer's
status, trays or doors change.

Block codes: `not_ready`, `printer_busy`, `start_in_progress`, `printer_error`, `filament_moving`, `other_printer_model`,
`nozzle_size`, `nozzle_flow`, `nozzle_unknown`, `no_tray`, `no_storage`, `file_missing`, `file_changed`, `unreadable`.
Warning codes: `door_open`, `low_filament`, `amount_unknown`, `color_differs`, `drying_other`, `bed_type`.

## 3. Actions (services; need control permission on the printer's `control` entity)

All take `device_id` (the printer). All may return a response.

| Action | Fields | Allowed when | Proof |
| --- | --- | --- | --- |
| `start_print` | `path`, `plate`, `trays` (`{"1": entity_id}`; one per used filament), `bed_leveling` / `flow_calibration` (`auto`, `on`, `off`), `timelapse` (bool), `plate_is_empty` (must be `true`) | `plan` has no blocks and every tray fits | returns `{"start_id"}` once checked; the rest is in `print_start` |
| `cancel_start` | `start_id` | before the start command is sent | `print_start` = `cancelled` |
| `set_temperatures` | any of `left_nozzle`, `right_nozzle`, `bed`, `chamber` (whole °C, 0 = off) | ready | reported target |
| `select_nozzle` | `nozzle` | idle or paused, no filament moving | active nozzle |
| `load_filament` | `tray` (entity_id) | idle, no filament moving, tray filled, its AMS not drying | loading begins or is done |
| `unload_filament` | `nozzle` | idle, no filament moving, filament in that nozzle | that nozzle empties |
| `calibrate` | booleans `bed_leveling`, `vibration`, `motor_noise`, `nozzle_offset`, `high_temperature_bed`; `plate_is_empty` (`true`) | idle; for the high-temperature bed nothing is loaded | the calibration job runs |
| `answer_error` | `code` (as shown), `action`, `at_printer` (`true` where the action needs it) | that same error is still there | the error clears (and the print goes on for `ignore` / `resume`) |

## 4. What the card does without Bambu Control, or with another API version

It works as before: no Prints page, only the active nozzle can be heated, loading and drying through `bambu_lab`.
`api_version` greater than 1 is treated as compatible; the card uses only what `supports` lists.
