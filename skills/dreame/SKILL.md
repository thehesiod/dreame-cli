---
name: dreame
description: Control Dreame robot vacuums (verified on the L40 Ultra and L10s Pro Ultra Heat) through the local `dreame` CLI — status, settings, scheduled cleanings (list/add/edit/delete), raw MIoT properties, and reverse-engineering settings the app has but Home Assistant/Tasshack doesn't. Use when asked about the vacuums, robot mop, cleaning schedules, suction/mop/wetness settings, room cleaning, consumables, or "the Dreame".
---

# Dreame vacuums

The `dreame` CLI, built on Tasshack/dreame-vacuum's protocol package (git submodule, pinned tag).
Talks to the DreameHome cloud. All output is JSON on stdout.

Run from any directory:

```bash
uv run --project <path to dreame-cli> dreame <command>
```

**Read `household.md` next to this file first if it exists**: it is the local, gitignored record of this home's
robots (aliases, dids, map ids), room names, baselines and past decisions. Record new household-specific facts
there, never in this file.

## Robots

`dreame devices` lists the account's vacuums. `--device` matches a did or a case-insensitive name substring (e.g.
`L40`, `L10s`) and must match exactly one vacuum.

A robot can have several saved maps (e.g. one per floor). `dreame rooms --device X` lists every map with its rooms
(names decoded from the map). Room IDs are per map, and the same name can exist on both floors, so a room name is
always resolved within one map: the task's map, or `--map` (id or name; default = the robot's current map).

Map IDs are the decoded `map_id` (e.g. 1 and 6, or 18 and 36), not the position
in the map list. Un-renamed rooms show the app's English label ("Master Bedroom", "Dining Room"); Tasshack's labels
("Primary Bedroom", "Dining Hall") are accepted as aliases.

## MCP server

`dreame-mcp` (or `python -m dreame_cli.mcp_server`) serves over stdio, with the CLI's keyring login. The repo is
also a Claude Code plugin (`.claude-plugin/`: this skill + the server via `uv run --project ${CLAUDE_PLUGIN_ROOT}`).
- Read: list_vacuums, get_status, list_rooms, list_schedules, get_settings, get_floors, get_cleaning_order,
  get_history_report and last_cleaned (both store new runs in the local history DB first) and get_properties.
- last_cleaned(device, room, map?): latest stored run that drove over >= 25% of the room, plus the latest that touched
  it at all (a room behind a usually-closed door can be months stale while still being touched each run).
- Control (`control.py`): start_cleaning (2.1; also resumes a paused run), pause_cleaning (2.2), stop_cleaning (4.2;
  ends the run, robot stays put), return_to_dock (3.1). Each one is skipped when the robot is already in that state,
  otherwise sent, then confirmed by reading status back for up to 30 s. A failure returns a readable error (no match /
  refused / unconfirmed). Verified: start resumes a paused run; return_to_dock brings an off-dock robot home; the
  no-op paths. pause and stop haven't been sent to a moving robot yet.
- clean_rooms(device, rooms): payload built by Tasshack's own `clean_segment` on the headless device with its action
  call captured: action 4.1, `[{"piid":1,"value":18},{"piid":10,"value":"{\"selects\":[[room,passes,suction,water,
  order]]}"}]`, suction/water = the robot's current values. Both models get order 1 for every room (Tasshack: other
  values break gen-5 devices), so the robot picks the order. Verified on the L40 with two rooms: it cleaned the
  first, skipped the second (door closed; the run log records `BLOCKED_BY_DOOR`) and docked. Order vs. the map's
  order is still unverified.
- "On the dock" = state returning/charging/... OR the charging prop (3.2) is charging / charging_completed /
  return_to_charge: a charged robot on its dock can report state idle.
- No settings, schedule or map tools: those go through the CLI below.
- Install on Windows: python-miio needs `netifaces` (sdist only, needs a C compiler); pyproject uses netifaces-plus
  on win32 plus a uv override dropping netifaces there. `uv sync` can't replace `.venv\Scripts\dreame.exe` while a
  `dreame` process (e.g. a status watcher) is running — wait for it to exit.

## Safety rules

- **Writes preview by default.** `schedule add/edit/delete` print `before`/`after` without `--apply`. Show the user the
  preview and get an explicit yes for that change before re-running with `--apply`.
- `props set`, `action` and `send` write immediately with no preview — only with the user's go-ahead for that exact call,
  and only for properties whose meaning is verified.
- The schedule is one string for all tasks (read-modify-write). Don't write while the user is editing schedules in the app.
- Never handle the DreameHome password. If auth fails, have the user run the login in a terminal tab
  (`uv run dreame login --country us` in the repo; it prompts for email and password itself).

## Read

```bash
dreame devices                       # account devices, online, battery
dreame rooms --device L40            # saved maps, which is current, rooms with ids/names
dreame probe                         # state/battery/status/suction/schedule for every vacuum
dreame schedule list --device L40    # decoded tasks + per-room settings (--raw for the wire string)
dreame props dump --device L40       # every Tasshack-named property with its value
dreame props get --device L40 5.1 5.2 5.3   # specific siid.piid values
```

Useful property IDs (from Tasshack's mapping; values verified on the L40):

| siid.piid | Meaning |
|-|-|
| 2.1 / 2.2 | state / error |
| 3.1 | battery % |
| 4.4 | suction level |
| 5.1–5.3 | DND on, start, end; 5.4 = DND task list (JSON) |
| 7.1 | volume |
| 8.2 | schedule string |
| 9.x / 10.x / 11.x | main brush / side brush / filter life |
| 12.x | lifetime totals (time, count, area) |

`props dump` gives names for everything else.

## Status, alerts and live runs

```bash
dreame status                                   # every vacuum: state/task/progress/area/minutes/battery, readable
dreame status --watch --until-done --interval 60  # a line per change; exits once every robot is idle (at once if none is cleaning)
dreame status --watch --until-done --alert      # ALSO exits (code 3) on an alert -> run it in the background so
                                                # its exit wakes you; restart it after handling the alert
dreame live --device L10s [--photos] [--png]    # run in progress: fresh full frame, room/position, route so far,
                                                # stuck check, obstacles (+ photos), live map PNG
```

- Alerts (`status.Alerter`): a new error other than battery_low (e.g. brush = something jammed); station
  auto-empty `not_performed`; no progress for `--stall-minutes` (8) while in a cleaning state; and every
  `--route-check-minutes` (10) a live route check (`live.report`) flagging a stretch beyond this run's own 95th
  percentile of tightness AND turns/m (a median baseline false-flagged normal lane cleaning).
- Live photos go to `~\.dreame-cli\photos\<did>\live\`; history sync keeps each run's photos in
  `~\.dreame-cli\photos\<did>\<run start>\` (photos expire from the cloud sooner than route logs).
- A jam can sit for hours if only the run end is checked — use `--alert`.
- Don't pipe the watcher through `tee`: the pipe's exit code (0) hides the alert's code 3. Redirect to a log instead.
- The stall alert also fires near the end of a run: progress sits at ~95% for 10+ min while the robot does its edge
  and re-mop passes. Check `dreame live` (is position moving, any route flags?) before calling it stuck.
- Do Not Disturb: a robot that returns to charge mid-run just before DND starts sits `paused` all night. When DND
  ends the L40 resumed on its own, but the L10s washed and then stayed `auto_cleaning_paused` (no error) — check for
  this in the morning and resume it if the user wants (action 2.1).

## Cleaning order

```bash
dreame order --device L10s                      # current room order vs per-branch dock-outward proposal
dreame order --device L10s --apply              # write it (robot docked; current map only), then read back
dreame order --device L40 --rooms "Entry,Office,Dining Room,..."  # explicit order instead of the proposal
dreame action --device L10s 4.2                 # stop;  3.1 = return to dock;  2.1 start;  2.2 pause
```

- Proposed order: BFS from the dock's room over doorway neighbours gives each room its branch; a DFS then cleans
  each branch outward to its end, nearest branch first. Hidden rooms are left out.
- Write = action 6.2 with piid 4 = `{"cleanOrder":[ids]}` (v1) or `{"cleanareaorder":[{"id":n},...]}` (v2 maps).
- Read-back: v2/L40 keep the order in the saved map's `cleaning_sequence`; v1/L10s only in the LIVE map's `cleanset`
  (index 3; cloud-cached 6.3 gives the live map object). `maps.fetch` handles both.
- Only the current map
  can be edited; the other floor needs a map switch while docked.

## Health signals (for spotting a bad run, e.g. something stuck under the robot)

- Live: `status` error field (2.2, Tasshack DreameVacuumErrorCode: BRUSH, SIDE_BRUSH, *_WHEEL_MOTOR, ROBOT_STUCK_*,
  BLOCKED*, MOP_PAD_STOP_ROTATE, FAN_SPEED_ERROR, BUMPER_REPEAT, ...); progress/area stalling while minutes rise.
- Per run (cloud event history of 4.1, `CleaningHistory`): date, cleaned_area, cleaning_time, completed,
  task_interrupt_reason, blocked_segments {room: [ObstacleReason, x, y]} (door, threshold, dynamic obstacle, passage
  too low, ...), plus a per-run log object (route + obstacle photos, Tasshack get_history_map).
  `cloud._activate().get_device_event("4.1", 60, 1700000000)` → `CleaningHistory(json.loads(row["history"]), mapping)`.
- Baselines: compare a run against that robot's own past full runs of the same map (area, minutes, m²/min);
  a full run well under those areas, or a rate drop, flags a bad run. Record this home's numbers in household.md.
- AI obstacle types the camera can log: WIRE, TOY, SHOES, SOCK, FABRIC, POWER_STRIP, PAPER, LARGE_PARTICLES, PET, ...
- Bin emptying: `auto_empty_mode` high_frequency is the max on these models (custom-by-area needs the
  auto_empty_area capability, which neither has). `status` now shows station auto-empty status (15.5:
  idle/active/not_performed/returning); not_performed = docked but didn't empty. Manual empty while docked: action
  15.1 (START_AUTO_EMPTY). A mid-run dock visit (refill + mop wash) was seen NOT to empty
  the bin, so mid-run returns can't be relied on to empty; splitting a full clean into room batches (each finished
  task docks and empties) is the reliable lever.
- Route per run: each CleaningHistory has `object_name` + `key`; `dev.download_file(object_name)` then
  `DreameVacuumMapDecoder.decode_map(raw, 1, None, maps._map_key(model), key)` → map_data.path (x, y mm points, no
  timestamps; dock trips included). Stable per-robot metrics: metres driven per m² cleaned, turns >60° per m,
  share of points in the busiest 0.5 m cell. Divergence (more metres per m², more turns, a new or denser hotspot) flags stuck/dragging runs; per-room breakdown
  (path points → room via pixel_type) would localise it.
- LIVE route of a run in progress: the cloud-cached 6.3 object can be a stale frame (L10s showed 240 points). Ask
  the robot for a fresh full frame first: action 6.1 REQUEST_MAP, `[{"piid": 2, "value": "{\"frame_type\":\"I\"}"}]`,
  wait until 6.3's updateDate changes (~5 s), then `maps.live_map` — 2,783 points = the whole run, as the app shows.
  The cloud keeps no 6.1 frame history for DreameHome (Tasshack gets P-frames over MQTT).
- Obstacle photos: each obstacle has file_name, object_id, key. Cloud path (worked on L10s): object
  `f"{file_name}-{object_id}"` → `proto.get_file_url(obj)` (non-interim) → `proto.get_file` = raw ciphertext (Tasshack's
  base64 encode → after first ',' → decode is a no-op) → AES-ECB with key = bytes.fromhex(md5(obstacle.key)) → PKCS7
  unpad → JPEG. A photo that fails to decrypt is counted unavailable, not fatal. (Models with
  local_storage instead use action 14.1 RSA key exchange + AES-CBC.)
- Small flat items can go under the robot without a camera detection, so a brush error may be the only signal.
- Battery: robots return to charge at ~15% (capability.min_battery); the battery keeps draining during mop washes.
- Not exposed: brush/wheel motor load, suction pressure, wheel slip — so a jam that raises no error is only
  visible indirectly (area/rate, route, obstacle photos).

## Mopping / wetness (checked on the L40)

- CleanGenius = deep_cleaning (vacuum_and_mop), when on, makes the robot pick suction and wetness itself per area; manual
  suction/wetness are greyed out in HA/app while `status.cleangenius_cleaning` is true (Tasshack select.py gates them).
- Manual values apply only with CleanGenius off: wetness_level 16 = "Moist" mark (mop_pad_humidity moist). With
  customized_cleaning off, per-room cleanset entries ([suction, water, passes, order, mode, …] in the live map) are
  not applied.
- Floor tags (segment.floor_material): the firmware only knows NONE 0, WOOD 1, TILE 2 and three carpet types — there
  is no vinyl/laminate option. WOOD carries a plank direction (floor_material_direction 0 = horizontal, 90 =
  vertical on the map) used to mop along the planks. Vinyl/laminate plank floors are best tagged wood.
- `dreame floor --device L40` shows each room's floor; `dreame floor --device L40 "Kitchen=wood:vertical"
  "Bathroom=tile" [--apply]` changes them (preview by default; docked only; confirmed by re-reading the saved map).
  The CLI always sends every room (unmentioned ones unchanged), because a room missing from the payload becomes
  "none".
- Plank direction only matters with the `floor_direction_cleaning` setting on (4.50 key MaterialDirectionClean;
  `settings set --device L40 floor_direction_cleaning on --apply`). The app offers it only while docked and when
  the map has wood rooms with a direction.
- Write (Tasshack set_floor_material): action 6.2, piid 4 = `{"nsm": {"<room>": {"material": 1, "direction": 90} |
  {"material": 2}, ...}, "mapid": <saved map id>}` for every room; refused while the robot is running.

## Run history and issue report

```bash
dreame history sync                       # store new runs from the cloud (both robots)
dreame history report --device L40        # syncs that robot first, then prioritised issues for its current map
dreame history report --device L10s --map Downstairs --recent 6
```

- DB: `~\.dreame-cli\history.sqlite` (not %LOCALAPPDATA%: the venv is Microsoft Store Python, which
  silently redirects AppData\Local writes into its package LocalCache). Tables: runs, room_coverage, obstacles.
- Run it daily, e.g. a Windows scheduled task (StartWhenAvailable) with pythonw.exe from the venv:
  `-m dreame_cli --log ~\.dreame-cli\sync.log history sync`. `--log FILE` is global and needed under pythonw.
- Cloud keeps run logs ~5 months, so daily sync is ample; runs whose
  log failed to download are stored without a route (`decoded=0`, counted as logs_unavailable) and retried on later
  syncs while the cloud still lists the run (counted as logs_recovered once it decodes).
- Report sections, in priority order: rooms_not_cleaned (a room driven over <25% in most stored runs), regressions
  (spots usually covered but missed in ≥75% of recent runs, with nearby obstacle types), recurring_obstacles (same
  ~0.6 m spot in ≥2 runs; movable types — shoes, power strips, fabric, socks, toys, paper… — first, generic
  OBSTACLE/BASE treated as furniture), blocked_rooms (with reason), run_health (vs that robot's own baseline:
  m/m², turns/m, hotspot share, m²/min), never_covered (structural, low priority).
- `dreame history heatmap --device X [--map M | --all-maps]` → `~\.dreame-cli\heatmaps\heatmap_<robot>_<map>.png`:
  each floor pixel coloured by the share of ALL stored runs on that map that drove over its cell (red rarely →
  yellow half → green every run; rooms cleaned only in full runs read lower than ones in every run), room names,
  dock as a blue dot. Counts each cell once per run (boundary cells sit in two rooms' rows).
- Coverage model: route rasterised on the run's 50 mm room grid, widened by a 175 mm robot radius, aggregated to
  250 mm cells; only rooms the run actually cleaned count (room-only runs don't read as "everything missed").

## Renaming rooms

```bash
dreame rename --device L10s "Room 11=Study" "Room 5=type:bathroom"   # preview
dreame rename --device L10s "Room 11=Study" "Room 5=type:bathroom" --apply
```

- `ROOM=Name` sets a custom name; `ROOM=type:bathroom` sets a room type and the app labels/numbers it ("Bathroom",
  "Bathroom 2") with the type's icon. Types: living_room, primary_bedroom, study, kitchen, dining_hall, bathroom,
  balcony, corridor, utility_room, closet, meeting_room, office, fitness_area, recreation_area, secondary_bedroom.
- Current map only. Payload (as Tasshack's set_segment_name): action 6.2, piid 4 = `{"nsr": {id: {name(base64)|type,
  index[, roomID]}}, "mapid": <LIVE map id>}`. The live map id can differ from the saved one (e.g. live 3, saved 36);
  `maps.live_map` reads it from the cloud-cached 6.3 object.
- A room has a type OR a custom name, not both: a custom name stores type 0 (generic icon), and setting a type
  replaces the name with the type's label. `"3=type:bathroom" "3=Ensuite"` ends as type 0 — pick one.
  Prefer the type for bathrooms (icon + the robot's room-type behaviour); verify with `rooms` (type 6 = bathroom).
- Several renames go in one command: the live map is fetched once and changes are applied to that copy in turn
  (re-fetching between them gave two bathrooms index 0). The read-back also fails on duplicate room names.

## Map images and splitting rooms

- Render a saved map: decode it (`maps.fetch` path), convert `cleaning_sequence` keys to int, set each segment's
  `name` to the app name, then `DreameVacuumMapRenderer(imperial=True, cache=False).render_map(map_data)` → PNG. Don't
  pass `segment_names` (it expects per-type templates and crashes).
- The renderer skips virtual walls on saved maps, so preview a split by recolouring: set the pixels that would form
  the new room (`pixel_type == room_id` on one side of the line) to a spare id, add a copied Segment for it, render.
- Room geometry in map mm: `x = dimensions.left + px * grid_size`, `y = dimensions.top + py * grid_size`
  (pixel_type[x, y] holds the room id; y grows "up" in mm). An ASCII dump of one room's pixels finds doorways.
- `dreame split --device L40 --room "Master Bedroom" --line=-5050,10350,-5050,11400 [--apply]` (use `--line=` so
  the leading minus isn't read as a flag). Refuses unless the robot is docked; confirms a new room appears.
- Split payload (Tasshack split_segments): action 6.2, piid 4 = `{"dsrid": [x1, y1, x2, y2, room_id], "mapid":
  <saved map id>}` with the line in map mm, crossing the room wall to wall. Current map only; do it while docked;
  then give the new room a type/name with `rename`.

## Settings

Option names are Tasshack's except where app labels are confirmed per model (`app_names.py`): suction_level shows
L40 quiet/standard/intense/max and L10s quiet/standard/turbo/max (same raw levels 0–3).

Every setting comes back as one record shape, so comparing robots is just a merge:
`{"value": "high_frequency", "options": ["off", "standard", "high_frequency", "low_frequency"], "writable": true}`.
Switches use `"on"`/`"off"` with options `["off", "on"]` (the same words `set` takes), so `value` is always one of
`options`. A setting the model doesn't have is `{"available": false}`. Numbers have `options: null` and, when HA
defines limits, `range` + `unit` (from the entity's own min/max/value lambdas), e.g.
`"self_clean_area": {"value": 20, "range": [10, 35], "unit": "m²", "writable": false}`.

Mop-wash frequency = `self_clean_frequency` (by_area/by_time/by_room) plus `self_clean_area` (m²) or
`self_clean_time` (min). Both are views of one stored value; the one not matching the frequency shows `null`
("not in use"). The app shows ft²: 20 m² ≈ 215 ft² (the app displays 216).

```bash
dreame settings get --device L40                     # every setting this model has: value/options/writable
dreame settings get --device L40 auto_empty_mode dnd # just these
dreame settings get --device L40 --full              # + raw value, options, source prop, writable/reason
dreame settings compare --markdown                   # both robots side by side, grouped by which have each
                                                     # setting; n/a where a model lacks it, per-robot options
dreame settings set --device L40 auto_empty_mode high_frequency          # preview
dreame settings set --device L40 auto_empty_mode high_frequency --apply  # write + read back
```

How it works: the setting list is Tasshack's Home Assistant entity list (~90), parsed from its source. A *headless*
Tasshack device is fed our property reads, so values and option lists are model-correct (e.g. auto-empty `2` means
high_frequency on these models but "intelligent" on V2 models). Writes go through our own path, never Tasshack's setters.

Availability: robots report values for features they don't have. Each setting runs the HA entity's own `exists_fn`
(parsed with `ast` from the pinned Tasshack source, evaluated on the headless device). `settings get` hides n/a
settings (`--all` shows them); a named n/a setting prints `"n/a"`; `set` refuses it. Option lists are per model too
(e.g. `carpet_cleaning` has `remove_mop` only on the L40). Model differences worth knowing:
- Water heat: L40 has `water_temperature` (normal/mild/warm/hot); L10s Pro Ultra Heat has on/off `hot_washing`.
- Mop washing: L40 `washing_mode` (light/standard/deep); L10s `mop_wash_level` (deep/daily/water_saving).
- Wetness: `water_volume` is n/a on both (self-wash bases use the per-room 1–32 wetness instead).

Read-only by design (shown with a reason in `--full`), because a raw write could do the wrong thing:
- Tasshack's setter has extra logic or touches several properties: e.g. `suction_level`, `water_volume`, `volume`,
  `cleaning_mode`, `dnd` (these models use the 5.4 DND task list), `carpet_cleaning`, `drying_time`.
- Two available settings share one property ambiguously.
- The value is encoded: raw not among the option values, or Tasshack reads a switch inverted (`stain_avoidance`).
Use `props set` for these only after decoding the exact value with snapshot/diff.

DND on these models is the 5.4 task list, e.g. `[{"id":0,"en":true,"st":"22:00","et":"08:00","wk":127,"ss":0}]`
(wk = 7-day bitmask).

## Schedules

```bash
dreame schedule add --device L40 --time 09:30 --days weekdays \
  --room "Dining Room" --room "Balcony:suction=max,passes=2,mode=vacmop,wetness=20"
dreame schedule add --device L10s --map Upstairs --time 10:00 --days sat --room "Family Room"
dreame schedule edit 1 --device L40 --time 14:52 --disable
dreame schedule edit 1 --device L40 --room Balcony:suction=intense --room 7   # --room replaces the whole room list
dreame schedule delete 1 --device L40
# add --apply to actually write; it reads back and fails unless the robot stored exactly what was sent
```

- `--days`: `tue,sat` | `daily` | `weekdays` | `weekends`
- `--room` order is cleaning order. Options: `suction=` the robot's app label (L40 quiet|standard|intense|max,
  L10s quiet|standard|turbo|max — "turbo" is level 2 on the L10s, so labels are per model), `passes=1-3`,
  `mode=vacuum|mop|vacmop`, `wetness=1-32` (app marks: Slightly dry=5, Moist=16, Wet≈29). Unset options default to
  standard / 1 pass / vacmop / 16.

### Wire format (prop 8.2) — reverse-engineered on the L40, fw 4.3.9_1782

Tasks joined by `;`, fields by `-`: `id-status-HH:MM-days-once-map_id-suction-water-rooms`

- status `1` on, `0` off. days: 7 chars, Sunday first (`0010001` = Tue+Sat). once: `1` = repeating.
- task-level suction/water are `0` when rooms are set. rooms: comma-separated packed ints, list position = order.

Per-room int, bits from LSB:

| Bits | Field |
|-|-|
| 0–7 | room_id |
| 8–11 | passes |
| 12–15 | wetness_mode: 1 = explicit, 4 = never set (app shows 16) |
| 16–19 | suction 0–3 (Quiet..Max) |
| 20–23 | mode: 0 vacuum, 2 vac&mop (1 = mop, unverified) |
| 24–25 | always 3 (preserved) |
| 26–31 | wetness 1–32 |

Add/edit write prop 8.2 directly. **Delete cannot**: writing an empty 8.2 is silently ignored. Delete uses action
8.1 with `[{"piid": 3, "value": "<id>"}]`; the id must be a string (an int returns code 0 but deletes nothing).

Not yet observed: `mode=mop`, whole-house tasks (no rooms), one-off tasks, and any of this on the L10s.

## Reverse-engineering an unsupported setting

Use this when the app has a setting the CLI doesn't model:

```bash
dreame props snapshot --device L40 > snapshots/before.json   # every readable prop, mapped or not
# the user changes exactly ONE thing in the app and confirms/saves it
dreame props snapshot --device L40 > snapshots/after.json
dreame props diff snapshots/before.json snapshots/after.json
```

For faster loops, run `dreame props watch --device L40 <siid.piid>...` in a terminal tab and have the user change one value
at a time; it prints each saved change (schedule values with per-room hex).

- Pick unusual values (e.g. 14:47, Tue+Sat) so the right field stands out from battery/progress noise.
- The app only sends a schedule change after both the room sheet's confirm and the top ✓ are tapped.
- `props scan --device L40` lists readable props Tasshack has no name for.
- Record the decoded meaning in `src/dreame_cli/` (with the model and firmware it was verified on) and in this skill.
