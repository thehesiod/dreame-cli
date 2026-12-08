"""Local run history: what each run covered, missed, avoided and was blocked by — kept beyond the cloud's window.

Source per run (cloud event history of 4.1 STATUS, Tasshack CleaningHistory): metadata, blocked rooms, and a run log
(`object_name` + `key`) that decodes to a map with the route (`path`), that run's room layout (`pixel_type`, 50 mm
grid) and AI obstacles (position, type, room, confidence, photo).

Coverage: the route is rasterised and widened by the robot's radius; a room pixel the robot never came within
ROBOT_RADIUS_MM of counts as missed. Missed pixels are aggregated to CELL_MM cells in map coordinates, which are
stable across runs of the same saved map, so cells can be compared run to run.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from dreame.map import DreameVacuumMapDecoder
from dreame.types import CleaningHistory, DreameVacuumPropertyMapping

from dreame_cli import maps, photos
from dreame_cli.cloud import CloudError, DreameDevice

# Under the home dir, not %LOCALAPPDATA%: the venv runs on Microsoft Store Python, which silently redirects writes to
# AppData\Local into its package's LocalCache, so the printed path wouldn't be where the file actually is.
DB_PATH = Path.home() / ".dreame-cli" / "history.sqlite"
ROBOT_RADIUS_MM = 175
CELL_MM = 250
ROOM_CLEANED = 0.25  # a run "cleaned" a room if it drove over at least this share of it
# Obstacle types you can pick up or move — ranked before generic OBSTACLE/BASE detections, which recur at the same
# spot every run and are usually furniture (chair/table bases, a toilet).
MOVABLE = {"SHOES", "SOCK", "TOY", "WIRE", "THREAD", "FABRIC", "POWER_STRIP", "PAPER", "CLEANING_TOOLS", "PET_BED",
           "FOOD_BOWL", "TRASH_CAN", "SCALE", "SUNDRY"}
HISTORY_START = 1_600_000_000  # fetch everything the cloud still has

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    did TEXT, started INTEGER, map_id INTEGER, area_m2 INTEGER, minutes INTEGER, completed INTEGER,
    interrupt TEXT, blocked TEXT, path_m REAL, turns INTEGER, hotspot_share REAL, hotspot_cell TEXT,
    decoded INTEGER, PRIMARY KEY (did, started)
);
CREATE TABLE IF NOT EXISTS room_coverage (
    did TEXT, started INTEGER, room_id INTEGER, room_name TEXT, pixels INTEGER, covered INTEGER,
    missed_cells TEXT, room_cells TEXT, PRIMARY KEY (did, started, room_id)
);
CREATE TABLE IF NOT EXISTS obstacles (
    did TEXT, started INTEGER, x INTEGER, y INTEGER, type TEXT, room TEXT, confidence INTEGER,
    photo TEXT  -- local JPEG path (None if the cloud no longer had it)
);
"""


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    return db


# ---- sync ----


def _records(device: DreameDevice) -> list[CleaningHistory]:
    rows = device._activate().get_device_event("4.1", 200, HISTORY_START) or []
    return [CleaningHistory(json.loads(r["history"] if "history" in r else r["value"]), DreameVacuumPropertyMapping) for r in rows]


def _path_metrics(points: list[tuple[float, float]]) -> tuple[float, int, float, str]:
    length = sum(math.dist(points[i], points[i + 1]) for i in range(len(points) - 1)) / 1000
    turns, prev = 0, None
    for a, b in zip(points, points[1:]):
        if math.dist(a, b) < 80:  # ignore jitter
            continue
        angle = math.atan2(b[1] - a[1], b[0] - a[0])
        if prev is not None and abs((angle - prev + math.pi) % (2 * math.pi) - math.pi) > math.radians(60):
            turns += 1
        prev = angle
    cells = Counter((int(x // 500), int(y // 500)) for x, y in points)
    (hx, hy), n = cells.most_common(1)[0] if cells else ((0, 0), 0)
    return length, turns, n / max(len(points), 1), f"{hx * 0.5:.1f},{hy * 0.5:.1f}"


def _coverage(map_data, points: list[tuple[float, float]], room_names: dict[int, str]) -> list[tuple[int, str, int, int, list, list]]:
    """Per room: (id, name, room pixels, covered pixels, missed cells, room cells) — cells as [cx, cy] map indices."""
    dims = map_data.dimensions
    grid = np.asarray(map_data.pixel_type)
    covered = np.zeros(grid.shape, dtype=bool)
    # Rasterise the route every half pixel, then widen by the robot radius.
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        steps = max(1, int(math.dist((x0, y0), (x1, y1)) / (dims.grid_size / 2)))
        for t in np.linspace(0, 1, steps + 1):
            px = int((x0 + (x1 - x0) * t - dims.left) / dims.grid_size)
            py = int((y0 + (y1 - y0) * t - dims.top) / dims.grid_size)
            if 0 <= px < grid.shape[0] and 0 <= py < grid.shape[1]:
                covered[px, py] = True
    r = ROBOT_RADIUS_MM // dims.grid_size
    disk = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1) if dx * dx + dy * dy <= r * r]
    widened = np.zeros_like(covered)
    for dx, dy in disk:
        widened |= np.roll(np.roll(covered, dx, axis=0), dy, axis=1)

    xs = (dims.left + np.arange(grid.shape[0]) * dims.grid_size) // CELL_MM
    ys = (dims.top + np.arange(grid.shape[1]) * dims.grid_size) // CELL_MM
    out = []
    for room_id in sorted(int(v) for v in np.unique(grid) if 0 < v < 64 and int(v) in (map_data.segments or {})):
        in_room = grid == room_id
        missed = in_room & ~widened
        room_cells = Counter(zip(xs[np.nonzero(in_room)[0]].tolist(), ys[np.nonzero(in_room)[1]].tolist()))
        missed_cells = Counter(zip(xs[np.nonzero(missed)[0]].tolist(), ys[np.nonzero(missed)[1]].tolist()))
        # a cell counts as missed when most of its room pixels were missed
        missed_list = [list(c) for c, n in missed_cells.items() if n * 2 > room_cells[c]]
        out.append((room_id, room_names.get(room_id, f"Room {room_id}"), int(in_room.sum()), int((in_room & widened).sum()),
                    missed_list, [list(c) for c in room_cells]))
    return out


def sync(device: DreameDevice) -> dict[str, int]:
    """Store every run the cloud has that isn't stored yet, and retry run logs that failed to download before.
    Returns counts."""
    db = connect()
    stored = dict(db.execute("SELECT started, decoded FROM runs WHERE did = ?", (device.did,)).fetchall())
    known = set(stored)
    missing_log = {started for started, decoded in stored.items() if not decoded}
    room_names = {m.map_id: {r.id: r.name for r in m.rooms} for m in maps.fetch(device)}
    key = maps._map_key(device.model)
    added = decoded = recovered = unavailable = photo_count = photos_missing = 0
    for h in _records(device):
        started = int(h.date.timestamp())
        # a stored run without its map is retried while the cloud still lists its run log
        retry = started in missing_log and bool(h.object_name)
        if (started in known and not retry) or not h.status or h.cleaning_time is None:
            continue
        known.add(started)
        missing_log.discard(started)
        md = None
        if h.object_name:
            try:
                raw = device.download_file(h.object_name).decode()
            except CloudError:  # older run logs expire from the cloud; keep the run's metadata, counted below
                unavailable += 1
            else:
                md, _ = DreameVacuumMapDecoder.decode_map(raw, 1, None, key, h.key)
        if retry and md is None:  # still unavailable (counted above); the stored metadata row stays as it is
            continue
        points = [(p.x, p.y) for p in (md.path or [])] if md else []
        metrics = _path_metrics(points) if len(points) > 1 else (None, None, None, None)
        map_id = md.saved_map_id if md else None
        blocked = {str(k): [getattr(v[0], "name", v[0])] + list(v[1:]) for k, v in (h.blocked_segments or {}).items()}
        db.execute(
            "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (device.did, started, map_id, h.cleaned_area, h.cleaning_time, int(bool(h.completed)),
             getattr(h.task_interrupt_reason, "name", h.task_interrupt_reason), json.dumps(blocked), *metrics, int(md is not None)),
        )
        if md is not None and len(points) > 1:
            for row in _coverage(md, points, room_names.get(map_id, {})):
                db.execute("INSERT INTO room_coverage VALUES (?,?,?,?,?,?,?,?)",
                           (device.did, started, row[0], row[1], row[2], row[3], json.dumps(row[4]), json.dumps(row[5])))
            for idx, o in (md.obstacles or {}).items():
                kind = getattr(o.type, "name", str(o.type))
                try:  # photos are part of the record: keep them locally, the cloud drops them with the run log
                    photo = str(photos.save(device, o, str(started), f"{idx}_{kind}"))
                    photo_count += 1
                except (photos.PhotoUnavailable, CloudError):
                    photo = None
                    photos_missing += 1
                db.execute("INSERT INTO obstacles VALUES (?,?,?,?,?,?,?,?)",
                           (device.did, started, int(o.x), int(o.y), kind,
                            room_names.get(map_id, {}).get(o.segment_id, o.segment), o.possibility, photo))
            decoded += 1
        if retry:
            recovered += 1
        else:
            added += 1
    db.commit()
    return {"added": added, "decoded": decoded, "logs_recovered": recovered, "logs_unavailable": unavailable, "photos": photo_count,
            "photos_unavailable": photos_missing, "stored": len(known)}


def last_cleaned(did: str, map_id: int, room_id: int) -> dict[str, Any]:
    """The latest stored run that cleaned this room (>= ROOM_CLEANED of it driven over), plus the latest run that
    covered it at all, in case that one fell short (blocked door, stopped early)."""
    db = connect()
    rows = db.execute(
        "SELECT r.started, r.minutes, r.completed, c.covered * 1.0 / c.pixels FROM room_coverage c "
        "JOIN runs r ON r.did = c.did AND r.started = c.started "
        "WHERE c.did = ? AND r.map_id = ? AND c.room_id = ? AND c.pixels > 0 ORDER BY r.started DESC",
        (did, map_id, room_id),
    ).fetchall()

    def run(row: tuple | None) -> dict[str, Any] | None:
        if row is None:
            return None
        started, minutes, completed, share = row
        return {"started": datetime.fromtimestamp(started).astimezone().isoformat(timespec="minutes"),
                "run_minutes": minutes, "run_completed": bool(completed), "room_covered_pct": round(100 * share)}

    return {
        "last_cleaned": run(next((r for r in rows if r[3] >= ROOM_CLEANED), None)),
        "last_visited": run(next((r for r in rows if r[3] > 0), None)),
        "stored_runs_on_map": len(rows),
    }


# ---- report ----


@dataclass
class Spot:
    room: str
    cells: int
    area_m2: float
    centre_m: tuple[float, float]
    missed_recent: int
    recent_runs: int
    usually_covered: bool
    nearby_obstacles: list[str]


def _clusters(cells: set[tuple[int, int]]) -> list[set[tuple[int, int]]]:
    """4-connected groups of cells."""
    out, todo = [], set(cells)
    while todo:
        stack, group = [todo.pop()], set()
        while stack:
            c = stack.pop()
            group.add(c)
            for n in ((c[0] + 1, c[1]), (c[0] - 1, c[1]), (c[0], c[1] + 1), (c[0], c[1] - 1)):
                if n in todo:
                    todo.remove(n)
                    stack.append(n)
        out.append(group)
    return out


def report(did: str, map_id: int, recent: int = 4, baseline: int = 12) -> dict[str, Any]:
    """Prioritised issues for one robot+map from the stored runs (full runs only: completed, area >= 40 m²)."""
    db = connect()
    runs = db.execute(
        "SELECT started, area_m2, minutes, path_m, turns, hotspot_share, hotspot_cell, blocked FROM runs "
        "WHERE did=? AND map_id=? AND completed=1 AND area_m2>=40 AND decoded=1 ORDER BY started DESC LIMIT ?",
        (did, map_id, recent + baseline),
    ).fetchall()
    if len(runs) < 2:
        return {"error": f"need at least 2 stored full runs on map {map_id}; have {len(runs)} — run `history sync`"}
    recent_runs, older_runs = runs[:recent], runs[recent:]

    def cells_by_run(started: int) -> dict[str, tuple[set, set]]:
        """Rooms this run actually cleaned (>= ROOM_CLEANED of the room driven over): room-only runs and rooms behind
        a closed door would otherwise read as everything missed."""
        return {name: ({tuple(c) for c in json.loads(m)}, {tuple(c) for c in json.loads(rc)})
                for name, m, rc, px, cov in db.execute(
                    "SELECT room_name, missed_cells, room_cells, pixels, covered FROM room_coverage WHERE did=? AND started=?",
                    (did, started))
                if px and cov / px >= ROOM_CLEANED}

    per_run = {r[0]: cells_by_run(r[0]) for r in runs}
    all_rooms = {name for (name,) in db.execute(
        "SELECT DISTINCT room_name FROM room_coverage WHERE did=? AND started IN (%s)" % ",".join("?" * len(runs)),
        (did, *[r[0] for r in runs]))}
    cleaned_in = Counter(room for cells in per_run.values() for room in cells)
    not_cleaned = sorted(
        ({"room": room, "cleaned_in_runs": cleaned_in[room], "of_runs": len(runs)} for room in all_rooms
         if cleaned_in[room] <= len(runs) // 4),
        key=lambda r: r["cleaned_in_runs"],
    )
    recent_missed: Counter = Counter()
    older_missed: Counter = Counter()
    older_seen: Counter = Counter()
    room_of: dict[tuple[int, int], str] = {}
    for started, *_ in recent_runs:
        for room, (missed, cells) in per_run[started].items():
            room_of.update({c: room for c in cells})
            recent_missed.update(missed)
    for started, *_ in older_runs:
        for room, (missed, cells) in per_run[started].items():
            older_seen.update(cells)
            older_missed.update(missed)

    obstacles = db.execute(
        "SELECT started, x, y, type, room, photo FROM obstacles WHERE did=? AND started IN (%s)" % ",".join("?" * len(runs)),
        (did, *[r[0] for r in runs]),
    ).fetchall()

    def nearby(group: set) -> list[str]:
        xs = [c[0] * CELL_MM for c in group]
        ys = [c[1] * CELL_MM for c in group]
        box = (min(xs) - 500, max(xs) + 750, min(ys) - 500, max(ys) + 750)
        types = Counter(t for _, x, y, t, _, _ in obstacles if box[0] <= x <= box[1] and box[2] <= y <= box[3])
        return [f"{t} x{n}" for t, n in types.most_common(3)]

    # A spot = cells missed in most recent runs. "Regression" if older runs usually covered them.
    threshold = max(2, math.ceil(len(recent_runs) * 0.75))
    chronic = {c for c, n in recent_missed.items() if n >= threshold}
    spots = []
    for group in _clusters(chronic):
        if len(group) < 2:  # < 0.125 m²: noise along walls
            continue
        seen = sum(older_seen[c] for c in group)
        usually_covered = bool(older_runs) and seen > 0 and sum(older_missed[c] for c in group) / seen < 0.4
        cx = sum(c[0] for c in group) / len(group) * CELL_MM / 1000
        cy = sum(c[1] for c in group) / len(group) * CELL_MM / 1000
        spots.append(Spot(Counter(room_of.get(c, "?") for c in group).most_common(1)[0][0], len(group),
                          round(len(group) * (CELL_MM / 1000) ** 2, 2), (round(cx, 1), round(cy, 1)),
                          max(recent_missed[c] for c in group), len(recent_runs), usually_covered, nearby(group)))
    regressions = sorted((s for s in spots if s.usually_covered), key=lambda s: -s.area_m2)
    structural = sorted((s for s in spots if not s.usually_covered and s.area_m2 >= 0.5), key=lambda s: -s.area_m2)

    # Recurring obstacles: positions within ~0.6 m across runs.
    groups: list[dict[str, Any]] = []
    for started, x, y, t, room, photo in sorted(obstacles, key=lambda o: -o[0]):
        g = next((g for g in groups if math.dist((g["x"], g["y"]), (x, y)) < 600), None)
        if g is None:
            g = {"x": x, "y": y, "runs": set(), "types": Counter(), "room": room, "last_seen": started, "photo": photo}
            groups.append(g)
        g["runs"].add(started)
        g["types"][t] += 1
    recurring = sorted(
        ({"room": g["room"], "at_m": (round(g["x"] / 1000, 1), round(g["y"] / 1000, 1)), "runs": len(g["runs"]),
          "of_runs": len(runs), "types": dict(g["types"].most_common(3)), "movable": sum(n for t, n in g["types"].items() if t in MOVABLE) * 2 >= sum(g["types"].values()),
          "last_seen": g["last_seen"], "photo": g["photo"]}
         for g in groups if len(g["runs"]) >= 2),
        key=lambda g: (not g["movable"], -g["runs"]),  # things you can pick up first; furniture-like last
    )

    blocked: Counter = Counter()
    for *_, b in recent_runs:
        for room_id, info in json.loads(b or "{}").items():
            blocked[(room_id, info[0])] += 1
    # room ids are per map: only this map's rooms, latest name last so it wins
    names = {r: n for r, n in db.execute(
        "SELECT c.room_id, c.room_name FROM room_coverage c JOIN runs r ON r.did = c.did AND r.started = c.started "
        "WHERE c.did=? AND r.map_id=? ORDER BY r.started", (did, map_id))}

    def med(values: list[float]) -> float:
        values = sorted(v for v in values if v is not None)
        return values[len(values) // 2] if values else float("nan")

    base = older_runs or runs[1:]
    base_mpm2 = med([r[3] / r[1] for r in base if r[3]])
    base_tpm = med([r[4] / r[3] for r in base if r[3]])
    base_hot = med([r[5] for r in base])
    base_rate = med([r[1] / r[2] for r in base if r[2]])
    health = []
    for started, area, minutes, path_m, turns, hot, hot_cell, _ in recent_runs:
        flags = []
        if path_m and path_m / area > base_mpm2 * 1.15:
            flags.append(f"{path_m / area:.1f} m driven per m² (usual {base_mpm2:.1f})")
        if path_m and turns / path_m > base_tpm * 1.2:
            flags.append(f"{turns / path_m:.2f} sharp turns per m (usual {base_tpm:.2f})")
        if hot and hot > max(base_hot * 2, 0.02):
            flags.append(f"lingered at {hot_cell} m: {hot:.1%} of route (usual {base_hot:.1%})")
        if minutes and area / minutes < base_rate * 0.85:
            flags.append(f"{area / minutes:.2f} m²/min (usual {base_rate:.2f})")
        health.append({"started": started, "area_m2": area, "minutes": minutes, "flags": flags})

    return {
        "runs_compared": {"recent": len(recent_runs), "baseline": len(older_runs)},
        "rooms_not_cleaned": not_cleaned,
        "regressions": [vars(s) for s in regressions],
        "recurring_obstacles": recurring,
        "blocked_rooms": [{"room": names.get(int(r), f"Room {r}"), "reason": why, "runs": n} for (r, why), n in blocked.most_common()],
        "run_health": health,
        "never_covered": [vars(s) for s in structural],
    }


# ---- heat map ----


def coverage_counts(did: str, map_id: int) -> tuple[Counter, Counter, int]:
    """Per 250 mm cell: runs that covered it, runs in which it was part of a room. Over all decoded runs on the map."""
    db = connect()
    runs = [r[0] for r in db.execute("SELECT started FROM runs WHERE did=? AND map_id=? AND decoded=1", (did, map_id))]
    covered: Counter = Counter()
    seen: Counter = Counter()
    for started in runs:
        run_seen: set = set()
        run_covered: set = set()
        for missed, cells in db.execute(
            "SELECT missed_cells, room_cells FROM room_coverage WHERE did=? AND started=?", (did, started)
        ):
            cells_set = {tuple(c) for c in json.loads(cells)}
            run_seen |= cells_set
            run_covered |= cells_set - {tuple(c) for c in json.loads(missed)}
        # once per run: a cell on a room boundary appears in both rooms' rows
        seen.update(run_seen)
        covered.update(run_covered)
    return covered, seen, len(runs)


COLD, MID, HOT = (215, 48, 39), (254, 224, 139), (26, 152, 80)  # rarely -> sometimes -> every run
WALL, FLOOR, BACKGROUND = (90, 90, 90), (235, 235, 235), (255, 255, 255)


def _ramp(share: float) -> tuple[int, int, int]:
    lo, hi, t = (COLD, MID, share * 2) if share < 0.5 else (MID, HOT, share * 2 - 1)
    return tuple(int(a + (b - a) * t) for a, b in zip(lo, hi))


def heatmap_png(map_data, room_names: dict[int, str], covered: Counter, runs: int, out_path: Path, title: str) -> Path:
    """Draw, for every floor pixel of today's rooms, the share of the map's runs that drove over its 250 mm cell:
    red = rarely, yellow = about half, green = every run. Map y grows up, so rows are flipped for the image."""
    dims = map_data.dimensions
    grid = np.asarray(map_data.pixel_type)
    scale = 2  # image pixels per 50 mm map pixel
    w, h = grid.shape
    img = np.full((h, w, 3), BACKGROUND, dtype=np.uint8)
    rooms = {int(k) for k in (map_data.segments or {})}
    img[(grid == 255).T[::-1]] = WALL
    for px, py in zip(*np.nonzero(np.isin(grid, list(rooms)))):
        cell = ((dims.left + px * dims.grid_size) // CELL_MM, (dims.top + py * dims.grid_size) // CELL_MM)
        img[h - 1 - py, px] = _ramp(covered[cell] / runs) if runs else FLOOR

    image = Image.fromarray(img).resize((w * scale, h * scale), Image.NEAREST)
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=16)
    for room_id in rooms:
        xs, ys = np.nonzero(grid == room_id)
        if len(xs):
            cx, cy = xs.mean() * scale, (h - 1 - ys.mean()) * scale
            label = room_names.get(room_id, f"Room {room_id}")
            box = draw.textbbox((cx, cy), label, font=font, anchor="mm")
            draw.rectangle((box[0] - 3, box[1] - 2, box[2] + 3, box[3] + 2), fill=(255, 255, 255))
            draw.text((cx, cy), label, fill=(0, 0, 0), font=font, anchor="mm")
    if map_data.charger_position:
        dx = (map_data.charger_position.x - dims.left) / dims.grid_size * scale
        dy = (h - 1 - (map_data.charger_position.y - dims.top) / dims.grid_size) * scale
        draw.ellipse((dx - 8, dy - 8, dx + 8, dy + 8), fill=(40, 120, 255), outline=(255, 255, 255), width=2)

    # Title and legend strip on top.
    canvas = Image.new("RGB", (image.width, image.height + 60), BACKGROUND)
    canvas.paste(image, (0, 60))
    draw = ImageDraw.Draw(canvas)
    draw.text((10, 8), f"{title} - share of {runs} runs that covered each spot (blue dot = dock)", fill=(0, 0, 0), font=font)
    for i in range(200):
        draw.line((10 + i, 34, 10 + i, 50), fill=_ramp(i / 199))
    draw.text((215, 42), "0%  …  50%  …  100% of runs", fill=(0, 0, 0), font=font, anchor="lm")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path)
    return out_path
