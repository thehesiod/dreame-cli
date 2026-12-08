"""`dreame` CLI. All output is JSON on stdout so skills/agents can parse it; logs go to stderr."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import re
import sys
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Any

from dreame.types import DreameVacuumPropertyMapping
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed

from dreame_cli import app_names, auth, history, live, maps, schedule, settings, status
from dreame_cli.cloud import CloudError, DreameCloud, DreameDevice, PropKey

# Common props used by `probe` (from Tasshack types.py DreameVacuumProperty mapping).
PROBE_PROPS = {
    "state": PropKey(2, 1),
    "error": PropKey(2, 2),
    "battery": PropKey(3, 1),
    "charging_status": PropKey(3, 2),
    "status": PropKey(4, 1),
    "suction_level": PropKey(4, 4),
    "schedule": schedule.SCHEDULE,
}


def _out(data: Any) -> None:
    json.dump(data, sys.stdout, indent=2, default=str, ensure_ascii=False)
    sys.stdout.write("\n")


def _safe_filename(text: str) -> str:
    """Letters, digits, dot, dash, underscore only; no leading dots (so never '..')."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).lstrip(".") or "unnamed"


def _device_label(d: dict[str, Any]) -> str:
    return d.get("customName") or d.get("deviceInfo", {}).get("displayName") or d["model"]


def _labels(records: list[dict[str, Any]]) -> dict[str, str]:
    """did -> display name. Names need not be unique (same-model defaults, custom names), so a shared name gets the
    did appended: devices are keyed by did, and outputs keyed by these labels can't drop a robot."""
    counts = Counter(_device_label(d) for d in records)
    labels = {d["did"]: _device_label(d) + (f" ({d['did']})" if counts[_device_label(d)] > 1 else "") for d in records}
    if dupes := [label for label, n in Counter(labels.values()).items() if n > 1]:
        raise ValueError(f"robot labels still collide after adding the did: {dupes}; rename a robot in the app")

    return labels


def _pick(cloud: DreameCloud, selector: str | None) -> DreameDevice:
    devices = [d for d in cloud.devices() if ".vacuum." in d["model"]]
    if selector:
        sel = selector.lower()
        devices = [d for d in devices if str(d["did"]) == selector or sel in _device_label(d).lower()]
    if len(devices) != 1:
        names = [f"{_device_label(d)} ({d['did']})" for d in devices]
        # ValueError, not SystemExit: the MCP server shares this, and SystemExit in its worker thread hangs the call.
        raise ValueError(f"--device must match exactly one vacuum; matched {len(devices)}: {names}")

    return cloud.device(devices[0]["did"])


def cmd_login(args: argparse.Namespace) -> None:
    username = args.username or input("DreameHome email: ").strip()
    password = getpass.getpass(f"DreameHome password for {username}: ")
    cloud = DreameCloud.login_with_password(username, password, args.country, args.account_type)
    _out({"logged_in": True, "devices": len(cloud.devices())})


def cmd_logout(_: argparse.Namespace) -> None:
    auth.clear()
    _out({"logged_in": False})


def cmd_devices(args: argparse.Namespace) -> None:
    cloud = DreameCloud.from_keyring()
    keys = ("did", "model", "customName", "ver", "online", "latestStatus", "battery", "mac")
    _out([
        {"name": _device_label(d), **{k: d.get(k) for k in keys}} if not args.full else d for d in cloud.devices()
    ])


def cmd_probe(args: argparse.Namespace) -> None:
    cloud = DreameCloud.from_keyring()
    results = []
    for d in cloud.devices():
        if ".vacuum." not in d["model"]:
            continue
        dev = cloud.device(d["did"])
        props = dev.get_props(list(PROBE_PROPS.values()))
        results.append({
            "name": _device_label(d),
            "did": d["did"],
            "model": dev.model,
            "props": {name: props.get(str(k)) for name, k in PROBE_PROPS.items()},
        })
    _out(results)


def cmd_props_get(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    _out(dev.get_props([PropKey.parse(k) for k in args.keys]))


def _read_batched(dev: DreameDevice, keys: list[PropKey], batch: int = 15) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for i in range(0, len(keys), batch):
        out |= dev.get_props(keys[i : i + batch])
    return out


def cmd_props_dump(args: argparse.Namespace) -> None:
    """Every property Tasshack knows about, labelled with its name — baseline for spotting what changed."""
    dev = _pick(DreameCloud.from_keyring(), args.device)
    named = {PropKey(m["siid"], m["piid"]): prop.name for prop, m in DreameVacuumPropertyMapping.items()}
    values = _read_batched(dev, list(named))
    _out({
        f"{k} {name}": v
        for k, name in named.items()
        if (v := values.get(str(k))) is not None and (args.include_errors or not isinstance(v, dict))
    })


def cmd_props_scan(args: argparse.Namespace) -> None:
    """Probe raw siid/piid ranges, flagging ones Tasshack has no mapping for (new/unsupported features)."""
    dev = _pick(DreameCloud.from_keyring(), args.device)
    known = {PropKey(m["siid"], m["piid"]) for m in DreameVacuumPropertyMapping.values()}
    keys = [PropKey(s, p) for s in args.siids for p in range(1, args.max_piid + 1)]
    values = _read_batched(dev, keys)
    _out({
        str(k): {"value": v, "known": k in known}
        for k in keys
        if (v := values.get(str(k))) is not None and not isinstance(v, dict) and (args.include_known or k not in known)
    })


def cmd_props_snapshot(args: argparse.Namespace) -> None:
    """Every readable siid.piid (mapped or not) -> value. Pair with `props diff` to reverse-engineer a setting:
    snapshot, change one thing in the Dreame app, snapshot again, diff."""
    dev = _pick(DreameCloud.from_keyring(), args.device)
    keys = {PropKey(m["siid"], m["piid"]) for m in DreameVacuumPropertyMapping.values()}
    keys |= {PropKey(s, p) for s in range(1, args.max_siid + 1) for p in range(1, args.max_piid + 1)}
    values = _read_batched(dev, sorted(keys, key=lambda k: (k.siid, k.piid)))
    _out({"did": dev.did, "model": dev.model, "props": {k: v for k, v in values.items() if not isinstance(v, dict)}})


def cmd_props_diff(args: argparse.Namespace) -> None:
    names = {f"{m['siid']}.{m['piid']}": prop.name for prop, m in DreameVacuumPropertyMapping.items()}
    with open(args.before, encoding="utf-8") as f:
        before = json.load(f)["props"]
    with open(args.after, encoding="utf-8") as f:
        after = json.load(f)["props"]
    _out({
        f"{k} {names.get(k, '?')}": {"before": before.get(k), "after": after.get(k)}
        for k in sorted(before.keys() | after.keys(), key=lambda s: tuple(map(int, s.split("."))))
        if before.get(k) != after.get(k)
    })


def cmd_props_watch(args: argparse.Namespace) -> None:
    """Poll props and print each change — tweak one setting in the app at a time and watch what moves."""
    dev = _pick(DreameCloud.from_keyring(), args.device)
    keys = [PropKey.parse(k) for k in args.keys]
    last: dict[str, Any] = {}
    while True:
        for k, v in dev.get_props(keys).items():
            if v != last.get(k):
                ts = time.strftime("%H:%M:%S")
                print(f"[{ts}] {k}: {v!r}", flush=True)
                if k == str(schedule.SCHEDULE) and v:
                    for t in schedule.parse(v):
                        rooms = [f"0x{int(o):08x}" for o in t.options or []]
                        print(f"    task {t.id} status={t.status} {t.time} days={t.repeats} rooms={rooms}", flush=True)
                last[k] = v
        time.sleep(args.interval)


def cmd_props_set(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    _out(dev.set_props({PropKey.parse(args.key): json.loads(args.value)}))


def cmd_action(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    siid, aiid = (int(x) for x in args.key.split("."))
    _out(dev.action(siid, aiid, json.loads(args.params)))


def cmd_send(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    _out(dev.send(args.method, json.loads(args.params)))


def cmd_schedule_list(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    raw = schedule.read_raw(dev)
    _out({"raw": raw} if args.raw else _decoded(raw, maps.fetch(dev), dev.model))


def _decoded(raw: str, saved_maps: list[maps.SavedMap], model: str) -> list[dict[str, Any]]:
    labels = app_names.suction_labels(model)
    out = []
    for t in schedule.parse(raw):
        m = maps.find_map(saved_maps, t.map_id)
        names = {r.id: r.name for r in m.rooms}
        rooms = [
            {"name": names.get(r.room_id), "suction_name": labels[r.suction] if r.suction < len(labels) else None}
            | asdict(r)
            for r in schedule.rooms(t)
        ]
        out.append(asdict(t) | {"enabled": t.enabled, "map_name": m.name, "rooms": rooms})
    return out


def _commit(
    dev: DreameDevice,
    saved_maps: list[maps.SavedMap],
    before: str,
    tasks: list[schedule.ScheduledTask],
    apply: bool,
) -> None:
    """Preview by default; write + verify only with --apply."""
    after = schedule.serialize(tasks)
    if apply:
        after = schedule.write(dev, tasks)
    _out({"applied": apply, "before": before, "after": after, "tasks": _decoded(after, saved_maps, dev.model)})
    if not apply:
        print("preview only - re-run with --apply to write", file=sys.stderr)


def _find(tasks: list[schedule.ScheduledTask], task_id: int) -> schedule.ScheduledTask:
    if not (matches := [t for t in tasks if t.id == task_id]):
        raise SystemExit(f"no task with id {task_id}; existing: {[t.id for t in tasks]}")

    return matches[0]


def cmd_schedule_add(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    before = schedule.read_raw(dev)
    tasks = schedule.parse(before)
    saved_maps = maps.fetch(dev)
    target = maps.find_map(saved_maps, args.map)
    task = schedule.ScheduledTask(
        id=max((t.id for t in tasks), default=0) + 1,
        status="0" if args.disabled else "1",
        time=schedule.parse_time(args.time),
        repeats=schedule.parse_days(args.days),
        once=False,
        map_id=str(target.map_id),
        suction_level=0,
        water_volume=0,
        options=None,
    )
    labels = app_names.suction_labels(dev.model)
    schedule.set_rooms(task, [schedule.parse_room(r, lambda t: target.resolve(t).id, labels) for r in args.room])
    _commit(dev, saved_maps, before, [*tasks, task], args.apply)


def cmd_schedule_edit(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    before = schedule.read_raw(dev)
    tasks = schedule.parse(before)
    task = _find(tasks, args.id)
    saved_maps = maps.fetch(dev)
    task_map = maps.find_map(saved_maps, task.map_id)
    if args.time:
        task.time = schedule.parse_time(args.time)
    if args.days:
        task.repeats = schedule.parse_days(args.days)
    if args.enable:
        task.status = "1"
    if args.disable:
        task.status = "0"
    if args.room:
        labels = app_names.suction_labels(dev.model)
        schedule.set_rooms(task, [schedule.parse_room(r, lambda t: task_map.resolve(t).id, labels) for r in args.room])
    _commit(dev, saved_maps, before, tasks, args.apply)


def cmd_schedule_delete(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    before = schedule.read_raw(dev)
    tasks = schedule.parse(before)
    _find(tasks, args.id)
    saved_maps = maps.fetch(dev)
    remaining = [t for t in tasks if t.id != args.id]
    if not args.apply:
        _commit(dev, saved_maps, before, remaining, apply=False)
        return

    after = schedule.delete(dev, tasks, args.id)
    _out({"applied": True, "before": before, "after": after, "tasks": _decoded(after, saved_maps, dev.model)})


def cmd_rooms(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    _out([asdict(m) for m in maps.fetch(dev)])


def cmd_rename(args: argparse.Namespace) -> None:
    """Rename rooms on the current map: ROOM=New Name (custom) or ROOM=type:bathroom (app labels/numbers it)."""
    dev = _pick(DreameCloud.from_keyring(), args.device)
    saved = maps.find_map(maps.fetch(dev), None)
    plan = []
    for spec in args.changes:
        room, sep, target = spec.partition("=")
        if not sep:
            raise ValueError(f"expected ROOM=NAME or ROOM=type:TYPE, got {spec!r}")
        plan.append((saved.resolve(room.strip()), target.strip()))
    preview = {"map": saved.name, "changes": [{"room": r.name, "id": r.id, "to": t} for r, t in plan]}
    if not args.apply:
        _out(preview | {"applied": False})
        print("preview only - re-run with --apply to write", file=sys.stderr)
        return

    maps.rename_rooms(dev, saved, [(r.id, t) for r, t in plan])
    after = _confirm_names(dev, saved.map_id, {r.id: t for r, t in plan})
    _out(preview | {"applied": True, "names_now": after})


@retry(stop=stop_after_attempt(12), wait=wait_fixed(5), retry=retry_if_exception_type(maps.OrderWriteUnconfirmed), reraise=True)
def _confirm_names(dev: DreameDevice, map_id: int, targets: dict[int, str]) -> dict[int, str]:
    """Wait until the saved map shows each change: the exact custom name, or the requested room type."""
    rooms = {r.id: r for r in maps.find_map(maps.fetch(dev), str(map_id)).rooms}
    pending = {
        i: rooms[i].name
        for i, t in targets.items()
        if (rooms[i].type != maps.ROOM_TYPES[t[5:].strip().lower().replace(" ", "_")] if t.startswith("type:") else rooms[i].name != t)
    }
    if pending:
        raise maps.OrderWriteUnconfirmed(f"saved map not updated yet for {pending}")
    names = [r.name for r in rooms.values()]
    if dupes := sorted({n for n in names if names.count(n) > 1}):
        raise maps.OrderWriteUnconfirmed(f"duplicate room names on the map: {dupes}")

    return {i: rooms[i].name for i in targets}


def _require_docked(dev: DreameDevice) -> None:
    """Map edits need the robot idle on its dock (a finished task alone also matches a robot stopped mid-room)."""
    if not (state := status.read("robot", dev)).docked:
        raise SystemExit(f"robot isn't docked ({state.values['state']}, {state.values['task']}, {state.values['charging']}); dock it first")


def cmd_split(args: argparse.Namespace) -> None:
    """Split a room on the current map along a line (map mm). Preview by default; --apply needs the robot docked."""
    dev = _pick(DreameCloud.from_keyring(), args.device)
    saved = maps.find_map(maps.fetch(dev), None)
    room = saved.resolve(args.room)
    line = tuple(int(v) for v in args.line.split(","))
    if len(line) != 4:
        raise ValueError("--line is x1,y1,x2,y2 in map mm")
    preview = {"map": saved.name, "room": room.name, "id": room.id, "line_mm": line}
    if not args.apply:
        _out(preview | {"applied": False})
        print("preview only - re-run with --apply (robot must be docked)", file=sys.stderr)
        return

    _require_docked(dev)
    new_ids = maps.split_room(dev, saved, room.id, line)
    rooms = {r.id: r.name for r in maps.find_map(maps.fetch(dev), str(saved.map_id)).rooms}
    _out(preview | {"applied": True, "new_rooms": {i: rooms[i] for i in new_ids}, "rooms_now": rooms})


def cmd_floor(args: argparse.Namespace) -> None:
    """Show or set room floor types on the current map: ROOM=wood:vertical | tile | none | carpet types."""
    dev = _pick(DreameCloud.from_keyring(), args.device)
    saved = maps.find_map(maps.fetch(dev), None)
    names = {r.id: r.name for r in saved.rooms}
    current = maps.floor_entries(maps.map_data(dev, saved.map_id))
    kind = {v: k for k, v in maps.FLOOR_TYPES.items()}
    direction = {v: k for k, v in maps.PLANK_DIRECTIONS.items()}

    def label(entry: tuple[int, int | None]) -> str:
        m, d = entry
        return kind.get(m, str(m)) + (f":{direction.get(d, d)}" if m == 1 and d is not None else "")

    changes = {}
    for spec in args.changes:
        room, sep, floor = spec.partition("=")
        if not sep:
            raise ValueError(f"expected ROOM=FLOOR, got {spec!r}")
        changes[saved.resolve(room.strip()).id] = maps.parse_floor(floor)
    report = {
        "map": saved.name,
        "floors": {names.get(r, r): label(e) for r, e in sorted(current.items())},
        "changes": {names.get(r, r): f"{label(current[r])} -> {label(e)}" for r, e in changes.items() if current.get(r) != e},
    }
    if not changes or not args.apply:
        _out(report | {"applied": False})
        if changes:
            print("preview only - re-run with --apply (robot must be docked)", file=sys.stderr)
        return

    _require_docked(dev)
    stored = maps.set_floors(dev, saved, changes)
    _out(report | {"applied": True, "floors_now": {names.get(r, r): label(e) for r, e in sorted(stored.items())}})


def cmd_order(args: argparse.Namespace) -> None:
    """Show a map's cleaning order next to the per-branch dock-outward proposal; --apply sets it (current map)."""
    dev = _pick(DreameCloud.from_keyring(), args.device)
    saved = maps.find_map(maps.fetch(dev), args.map)
    proposed = [saved.resolve(r).id for r in args.rooms.split(",")] if args.rooms else maps.branch_order(saved)

    def names(ids: list[int] | None) -> list[str] | None:
        return [saved.room(i).name for i in ids] if ids else None

    report = {
        "map": saved.name,
        "current_map": saved.current,
        "dock_room": saved.room(saved.dock_room).name if saved.dock_room is not None else None,
        "current_order": names(saved.order),
        "proposed_order": names(proposed),
        "hidden_rooms": [r.name for r in saved.rooms if r.hidden],
    }
    if not args.apply:
        _out(report | {"applied": False})
        print("preview only - re-run with --apply to write (robot must be docked, map must be current)", file=sys.stderr)
        return

    _require_docked(dev)
    v2 = saved.version > 1 or settings.headless(dev).capability.cleaning_sequence_v2
    stored = maps.write_order(dev, saved, proposed, v2)
    _out(report | {"applied": True, "confirmed_order": names(stored)})


def cmd_settings(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    _, current = settings.read(dev)
    if args.names:
        current = [settings.find(current, n) for n in args.names]
    elif not args.all:
        # The robot can report a value for a feature it doesn't have; HA's exists_fn hides those.
        current = [s for s in current if s.available is not False]
    _out({s.name: settings.public(s, full=args.verbose_values) for s in current})


def cmd_status(args: argparse.Namespace) -> None:
    """One-shot JSON, or --watch: print a line per change; with --until-done, exit after a polling pass in which every
    selected robot is idle (right away if none is cleaning)."""
    cloud = DreameCloud.from_keyring()
    vacuums = [d for d in cloud.devices() if ".vacuum." in d["model"]]
    if args.device:
        vacuums = [_pick_record(vacuums, sel) for sel in args.device]
    labels = _labels(vacuums)
    devices = {d["did"]: cloud.device(d["did"]) for d in vacuums}
    if not args.watch:
        _out({labels[did]: status.read(labels[did], dev).values for did, dev in devices.items()})
        return

    last: dict[str, str] = {}
    was_running: set[str] = set()
    idle: set[str] = set()  # dids whose latest read in this pass shows no task running
    alerter = status.Alerter(args.stall_minutes, args.route_check_minutes) if args.alert else None
    while True:
        idle.clear()
        for did, dev in devices.items():
            name = labels[did]
            try:
                snap = status.read(name, dev)
            except CloudError as ex:  # the L40's live reads time out now and then; report, keep watching
                print(f"[{time.strftime('%H:%M:%S')}] {name}: read failed ({ex})", flush=True)
                continue
            if (line := snap.line()) != last.get(did):
                print(f"[{time.strftime('%H:%M:%S')}] {line}", flush=True)
                last[did] = line
            if alerter and (alerts := alerter.check(snap, dev, time.time())):
                for alert in alerts:
                    print(f"[{time.strftime('%H:%M:%S')}] ALERT {alert}", flush=True)
                raise SystemExit(3)  # exit so whoever runs the watch (a background task) is woken now
            if not snap.done:
                was_running.add(did)
                continue
            idle.add(did)
            if did in was_running:
                was_running.discard(did)
                print(f"[{time.strftime('%H:%M:%S')}] {name}: FINISHED", flush=True)
        # after a full pass, so robots that were idle from the start count too; a failed read isn't idle
        if args.until_done and idle == devices.keys():
            return

        time.sleep(args.interval)


def cmd_history_sync(args: argparse.Namespace) -> None:
    cloud = DreameCloud.from_keyring()
    vacuums = [d for d in cloud.devices() if ".vacuum." in d["model"]]
    if args.device:
        vacuums = [_pick_record(vacuums, sel) for sel in args.device]
    labels = _labels(vacuums)
    _out({"db": str(history.DB_PATH)} | {labels[d["did"]]: history.sync(cloud.device(d["did"])) for d in vacuums})


def cmd_history_report(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    saved = maps.find_map(maps.fetch(dev), args.map)
    synced = history.sync(dev)  # cheap when nothing is new; makes a report right after a run include it
    _out({"robot": dev.model, "map": saved.name, "synced": synced} | history.report(dev.did, saved.map_id, recent=args.recent))


def cmd_history_heatmap(args: argparse.Namespace) -> None:
    """PNG per map: how often each spot got cleaned across all stored runs (sync first)."""
    dev = _pick(DreameCloud.from_keyring(), args.device)
    history.sync(dev)
    saved_maps = maps.fetch(dev)
    targets = saved_maps if args.all_maps else [maps.find_map(saved_maps, args.map)]
    written = {}
    for saved in targets:
        covered, _, runs = history.coverage_counts(dev.did, saved.map_id)
        # Map names come from the cloud (set in the app): never let them shape the path.
        robot = _safe_filename(_device_label({"model": dev.model, "customName": args.device}))
        out_dir = Path(args.out_dir).resolve()
        out = (out_dir / f"heatmap_{robot}_{_safe_filename(saved.name)}.png").resolve()
        if out.parent != out_dir:
            raise ValueError(f"refusing to write outside {out_dir}: {out}")
        history.heatmap_png(
            maps.map_data(dev, saved.map_id), {r.id: r.name for r in saved.rooms}, covered, runs, out,
            f"{saved.name}",
        )
        written[saved.name] = {"file": str(out), "runs": runs}
    _out(written)


def cmd_live(args: argparse.Namespace) -> None:
    """A run in progress: fresh full frame -> position/room, route stats + stuck check, obstacles (+photos), PNG."""
    dev = _pick(DreameCloud.from_keyring(), args.device)
    rep, data = live.report(dev, with_photos=args.photos)
    out = {"robot": dev.model} | asdict(rep)
    if args.png:
        names = {r.id: r.name for r in maps.find_map(maps.fetch(dev), None).rooms}
        png = Path.home() / ".dreame-cli" / f"live_{_safe_filename(dev.model)}.png"
        out["png"] = str(live.render(data, names, png))
    _out(out)


def cmd_settings_compare(args: argparse.Namespace) -> None:
    """A merge of each robot's `settings get` records."""
    cloud = DreameCloud.from_keyring()
    vacuums = [d for d in cloud.devices() if ".vacuum." in d["model"]]
    if args.device:
        vacuums = [_pick_record(vacuums, sel) for sel in args.device]
    labels = _labels(vacuums)
    records = {
        labels[d["did"]]: {s.name: settings.public(s) for s in settings.read(cloud.device(d["did"]))[1]}
        for d in vacuums
    }
    rows = settings.compare(records)
    if args.markdown:
        sys.stdout.write(settings.markdown(rows, list(records)) + "\n")
        return

    _out([asdict(r) for r in rows])


def _pick_record(vacuums: list[dict[str, Any]], selector: str) -> dict[str, Any]:
    sel = selector.lower()
    if len(matches := [d for d in vacuums if str(d["did"]) == selector or sel in _device_label(d).lower()]) != 1:
        raise ValueError(f"--device {selector!r} matched {len(matches)} vacuums")

    return matches[0]


def cmd_settings_set(args: argparse.Namespace) -> None:
    dev = _pick(DreameCloud.from_keyring(), args.device)
    hd, current = settings.read(dev)
    setting = settings.find(current, args.name)
    raw = settings.raw_value(hd, setting, args.value)
    change = {
        "setting": setting.name,
        "source": setting.source,
        "before": setting.value,
        "raw_before": setting.raw,
        "raw_after": raw,
    }
    if raw == setting.raw:
        _out(change | {"applied": False, "note": "already set"})
        return
    if not args.apply:
        _out(change | {"applied": False, "after": args.value})
        print("preview only - re-run with --apply to write", file=sys.stderr)
        return

    stored = settings.write(dev, setting, raw)
    _out(change | {"applied": True, "after": args.value, "raw_confirmed": stored})


ROOM_HELP = "room spec, repeat in cleaning order: NAME|ID[:suction=<app label: L40 quiet|standard|intense|max, L10s quiet|standard|turbo|max>,passes=1-3,mode=vacuum|mop|vacmop,wetness=1-32]"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dreame")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--log", help="append all output to this file (for scheduled/unattended runs)")
    sub = p.add_subparsers(required=True)

    s = sub.add_parser("login", help="password login once; stores refresh token in keyring")
    s.add_argument("--username", help="prompted if omitted")
    s.add_argument("--country", required=True, help="cloud region: us, eu, cn, sg, ru, ...")
    s.add_argument("--account-type", default="dreame", choices=["dreame", "mova", "trouver"])
    s.set_defaults(func=cmd_login)

    sub.add_parser("logout").set_defaults(func=cmd_logout)

    s = sub.add_parser("devices")
    s.add_argument("--full", action="store_true", help="dump full cloud records")
    s.set_defaults(func=cmd_devices)

    sub.add_parser("probe", help="read core props from every vacuum").set_defaults(func=cmd_probe)

    s = sub.add_parser("history", help="local run history: coverage, obstacles, blocked rooms, run health")
    hsub = s.add_subparsers(required=True)
    hs = hsub.add_parser("sync", help="store runs the cloud has that aren't stored yet")
    hs.add_argument("--device", action="append", help="limit to these robots (repeatable); default: all vacuums")
    hs.set_defaults(func=cmd_history_sync)
    hr = hsub.add_parser("report", help="prioritised issues from stored runs (sync first)")
    hr.add_argument("--device")
    hr.add_argument("--map", help="map id or name (default: current map)")
    hr.add_argument("--recent", type=int, default=4, help="runs treated as 'recent' (rest are the baseline)")
    hr.set_defaults(func=cmd_history_report)
    hh = hsub.add_parser("heatmap", help="PNG: how often each spot was cleaned across stored runs")
    hh.add_argument("--device")
    hh.add_argument("--map", help="map id or name (default: current map)")
    hh.add_argument("--all-maps", action="store_true")
    hh.add_argument("--out-dir", default=str(Path.home() / ".dreame-cli" / "heatmaps"))
    hh.set_defaults(func=cmd_history_heatmap)

    s = sub.add_parser("live", help="run in progress: route so far, stuck check, obstacles (+photos), map PNG")
    s.add_argument("--device")
    s.add_argument("--photos", action="store_true", help="download obstacle photos to ~/.dreame-cli/photos/<did>/live")
    s.add_argument("--png", action="store_true", help="render the live map with the route")
    s.set_defaults(func=cmd_live)

    s = sub.add_parser("status", help="cleaning status with readable names; --watch to follow runs")
    s.add_argument("--device", action="append", help="limit to these robots (repeatable); default: all vacuums")
    s.add_argument("--watch", action="store_true", help="print a line whenever a robot's status changes")
    s.add_argument("--until-done", action="store_true", help="with --watch: exit once every selected robot is idle")
    s.add_argument("--interval", type=float, default=30)
    s.add_argument("--alert", action="store_true",
                   help="with --watch: exit (code 3) on an error, a failed bin empty, a stall or a stuck-looking route")
    s.add_argument("--stall-minutes", type=float, default=8, help="no progress this long while cleaning = alert")
    s.add_argument("--route-check-minutes", type=float, default=10, help="live route check interval (0 = off)")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("settings", help="named settings with model-aware values (Tasshack's HA setting list)")
    setsub = s.add_subparsers(required=True)
    sg = setsub.add_parser("get", help="all settings, or only the named ones")
    sg.add_argument("--device")
    sg.add_argument("--full", dest="verbose_values", action="store_true", help="raw value, options, source, writable")
    sg.add_argument("--all", action="store_true", help="include settings this model reports but doesn't have")
    sg.add_argument("names", nargs="*")
    sg.set_defaults(func=cmd_settings)
    sc = setsub.add_parser("compare", help="settings side by side across robots, with n/a where a model lacks one")
    sc.add_argument("--device", action="append", help="limit to these robots (repeatable); default: all vacuums")
    sc.add_argument("--markdown", action="store_true", help="grouped markdown tables instead of JSON")
    sc.set_defaults(func=cmd_settings_compare)
    ss = setsub.add_parser("set", help="change one setting (preview unless --apply)")
    ss.add_argument("--device")
    ss.add_argument("name")
    ss.add_argument("value", help="option name, on/off, or integer")
    ss.add_argument("--apply", action="store_true")
    ss.set_defaults(func=cmd_settings_set)

    s = sub.add_parser("rooms", help="saved maps and their rooms (names from the map)")
    s.add_argument("--device")
    s.set_defaults(func=cmd_rooms)

    s = sub.add_parser("rename", help="rename rooms on the current map (preview unless --apply)")
    s.add_argument("--device")
    s.add_argument("changes", nargs="+", help='ROOM="New name" or ROOM=type:bathroom (ROOM = name or id)')
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_rename)

    s = sub.add_parser("split", help="split a room on the current map along a line (preview unless --apply)")
    s.add_argument("--device")
    s.add_argument("--room", required=True, help="room name or id")
    s.add_argument("--line", required=True, help="x1,y1,x2,y2 in map mm, wall to wall across the room")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_split)

    s = sub.add_parser("floor", help="show/set room floor types on the current map (preview unless --apply)")
    s.add_argument("--device")
    s.add_argument("changes", nargs="*", help="ROOM=wood:vertical|wood:horizontal|tile|none|carpet...")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_floor)

    s = sub.add_parser("order", help="room cleaning order: current vs per-branch dock-outward (preview unless --apply)")
    s.add_argument("--device")
    s.add_argument("--map", help="map id or name (default: current map; only the current map can be written)")
    s.add_argument("--rooms", help="explicit order, comma-separated names/ids (default: proposed branch order)")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_order)

    s = sub.add_parser("props", help="raw MIoT property access (siid.piid)")
    psub = s.add_subparsers(required=True)
    g = psub.add_parser("get")
    g.add_argument("--device")
    g.add_argument("keys", nargs="+")
    g.set_defaults(func=cmd_props_get)
    d = psub.add_parser("dump", help="read all Tasshack-mapped props, labelled")
    d.add_argument("--device")
    d.add_argument("--include-errors", action="store_true", help="also show props the device rejects")
    d.set_defaults(func=cmd_props_dump)
    sc = psub.add_parser("scan", help="probe siid/piid ranges for props Tasshack doesn't map")
    sc.add_argument("--device")
    sc.add_argument("--siids", type=int, nargs="+", default=list(range(1, 31)))
    sc.add_argument("--max-piid", type=int, default=60)
    sc.add_argument("--include-known", action="store_true")
    sc.set_defaults(func=cmd_props_scan)
    sn = psub.add_parser("snapshot", help="all readable props (mapped + scanned) as JSON, for diffing")
    sn.add_argument("--device")
    sn.add_argument("--max-siid", type=int, default=30)
    sn.add_argument("--max-piid", type=int, default=60)
    sn.set_defaults(func=cmd_props_snapshot)
    df = psub.add_parser("diff", help="show props that changed between two snapshots")
    df.add_argument("before")
    df.add_argument("after")
    df.set_defaults(func=cmd_props_diff)
    w = psub.add_parser("watch", help="poll props, print on change (Ctrl-C to stop)")
    w.add_argument("--device")
    w.add_argument("--interval", type=float, default=3)
    w.add_argument("keys", nargs="+")
    w.set_defaults(func=cmd_props_watch)
    st = psub.add_parser("set")
    st.add_argument("--device")
    st.add_argument("key")
    st.add_argument("value", help="JSON value, e.g. 2 or '\"text\"'")
    st.set_defaults(func=cmd_props_set)

    s = sub.add_parser("action", help="raw MIoT action (siid.aiid)")
    s.add_argument("--device")
    s.add_argument("key")
    s.add_argument("params", nargs="?", default="[]")
    s.set_defaults(func=cmd_action)

    s = sub.add_parser("send", help="raw cloud RPC method")
    s.add_argument("--device")
    s.add_argument("method")
    s.add_argument("params", nargs="?", default="[]")
    s.set_defaults(func=cmd_send)

    s = sub.add_parser("schedule")
    ssub = s.add_subparsers(required=True)
    sl = ssub.add_parser("list")
    sl.add_argument("--device")
    sl.add_argument("--raw", action="store_true")
    sl.set_defaults(func=cmd_schedule_list)

    sa = ssub.add_parser("add", help="add a task (preview unless --apply)")
    sa.add_argument("--device")
    sa.add_argument("--time", required=True, help="HH:MM, 24h")
    sa.add_argument("--days", required=True, help="tue,sat | daily | weekdays | weekends")
    sa.add_argument("--room", action="append", required=True, help=ROOM_HELP)
    sa.add_argument("--map", help="map id or name (default: robot's current map)")
    sa.add_argument("--disabled", action="store_true")
    sa.add_argument("--apply", action="store_true")
    sa.set_defaults(func=cmd_schedule_add)

    se = ssub.add_parser("edit", help="edit a task; --room replaces the whole room list (preview unless --apply)")
    se.add_argument("--device")
    se.add_argument("id", type=int)
    se.add_argument("--time")
    se.add_argument("--days")
    on_off = se.add_mutually_exclusive_group()
    on_off.add_argument("--enable", action="store_true")
    on_off.add_argument("--disable", action="store_true")
    se.add_argument("--room", action="append", help=ROOM_HELP)
    se.add_argument("--apply", action="store_true")
    se.set_defaults(func=cmd_schedule_edit)

    sd = ssub.add_parser("delete", help="delete a task (preview unless --apply)")
    sd.add_argument("--device")
    sd.add_argument("id", type=int)
    sd.add_argument("--apply", action="store_true")
    sd.set_defaults(func=cmd_schedule_delete)

    return p


def main() -> None:
    args = build_parser().parse_args()
    if args.log:
        # For unattended runs (scheduled task under pythonw.exe, where stdout/stderr are None): append everything.
        log = open(args.log, "a", encoding="utf-8")  # noqa: SIM115 - lives for the whole process
        sys.stdout = sys.stderr = log
        print(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(sys.argv[1:])}", flush=True)
    else:
        sys.stdout.reconfigure(encoding="utf-8")  # Windows defaults to cp1252; room/map names are often non-ASCII
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, stream=sys.stderr)
    try:
        args.func(args)
    except (
        CloudError,
        auth.NotLoggedInError,
        ValueError,
        schedule.ScheduleWriteUnconfirmed,
        settings.SettingWriteUnconfirmed,
        maps.OrderWriteUnconfirmed,
        maps.SplitUnconfirmed,
        maps.FloorUnconfirmed,
    ) as ex:
        raise SystemExit(f"error: {ex}") from ex
