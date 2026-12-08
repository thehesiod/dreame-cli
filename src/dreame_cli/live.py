"""A run in progress: route so far, where the robot is, what its camera flagged — as the app shows it.

Route checks compare the latest stretch of the route with the rest of this run: a stretch where the robot drives
much more than usual within a small area, with many sharp turns, is what being stuck, wedged or dragging something
looks like from the route alone (there are no motor-load signals).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from dreame.map import DreameVacuumMapRenderer

from dreame_cli import maps, photos
from dreame_cli.cloud import CloudError, DreameDevice

WINDOW = 60  # route points per stretch
# Flag the latest stretch only if it's beyond this run's own extremes: normal lane-by-lane cleaning in a room is
# already tight and turny next to the straight transit between rooms, so a median baseline flags ordinary cleaning.
PERCENTILE = 0.95
MARGIN = 1.2  # ... and at least this far beyond them


def _stats(seg: list[tuple[float, float]]) -> tuple[float, float, float]:
    """(metres driven, sharp turns per metre, metres driven per metre of area spanned)."""
    length = sum(math.dist(a, b) for a, b in zip(seg, seg[1:])) / 1000
    turns, prev = 0, None
    for a, b in zip(seg, seg[1:]):
        if math.dist(a, b) < 80:
            continue
        angle = math.atan2(b[1] - a[1], b[0] - a[0])
        if prev is not None and abs((angle - prev + math.pi) % (2 * math.pi) - math.pi) > math.radians(60):
            turns += 1
        prev = angle
    xs, ys = [p[0] for p in seg], [p[1] for p in seg]
    span = max(math.dist((min(xs), min(ys)), (max(xs), max(ys))) / 1000, 0.05)
    return length, turns / max(length, 0.1), length / span


@dataclass
class LiveReport:
    room: str | None
    position_m: tuple[float, float] | None
    route_points: int
    route_m: float
    turns_per_m: float
    latest_stretch: dict[str, float]
    flags: list[str]
    obstacles: list[dict[str, Any]] = field(default_factory=list)


def report(device: DreameDevice, with_photos: bool = False) -> tuple[LiveReport, Any]:
    data = maps.live_map(device, refresh=True)
    names = {r.id: r.name for r in maps.find_map(maps.fetch(device), None).rooms}
    dims, grid = data.dimensions, np.asarray(data.pixel_type)

    def room_at(x: float, y: float) -> str | None:
        px, py = int((x - dims.left) / dims.grid_size), int((y - dims.top) / dims.grid_size)
        if 0 <= px < grid.shape[0] and 0 <= py < grid.shape[1] and 0 < (v := int(grid[px, py])) < 64:
            return names.get(v, f"Room {v}")
        return None

    pts = [(p.x, p.y) for p in (data.path or [])]
    total_m, total_tpm, _ = _stats(pts) if len(pts) > 1 else (0.0, 0.0, 0.0)
    flags: list[str] = []
    latest: dict[str, float] = {}
    if len(pts) > 3 * WINDOW:
        windows = [_stats(pts[i : i + WINDOW]) for i in range(0, len(pts) - 2 * WINDOW, WINDOW // 2)]  # excl. latest
        p_tpm = sorted(w[1] for w in windows)[int(len(windows) * PERCENTILE)]
        p_tight = sorted(w[2] for w in windows)[int(len(windows) * PERCENTILE)]
        m, tpm, tight = _stats(pts[-WINDOW:])
        latest = {"metres": round(m, 1), "turns_per_m": round(tpm, 2), "tightness": round(tight, 1),
                  "run_p95_turns_per_m": round(p_tpm, 2), "run_p95_tightness": round(p_tight, 1)}
        if tight > p_tight * MARGIN and tpm > p_tpm * MARGIN:
            flags.append(f"latest stretch beyond anything else this run: tightness {tight:.1f} (run p95 {p_tight:.1f}), "
                         f"{tpm:.2f} turns/m (p95 {p_tpm:.2f}) — stuck, wedged or dragging something?")
    robot = data.robot_position
    report_ = LiveReport(
        room=room_at(robot.x, robot.y) if robot else None,
        position_m=(round(robot.x / 1000, 1), round(robot.y / 1000, 1)) if robot else None,
        route_points=len(pts), route_m=round(total_m, 1), turns_per_m=round(total_tpm, 2),
        latest_stretch=latest, flags=flags,
    )
    for idx, o in (data.obstacles or {}).items():
        kind = getattr(o.type, "name", str(o.type))
        entry = {"type": kind, "room": room_at(o.x, o.y), "at_m": (round(o.x / 1000, 1), round(o.y / 1000, 1)),
                 "confidence": o.possibility}
        if with_photos:
            try:
                entry["photo"] = str(photos.save(device, o, photos.PHOTO_DIR / device.did / "live", f"{idx}_{kind}"))
            except (photos.PhotoUnavailable, CloudError) as ex:
                entry["photo"] = f"unavailable: {ex}"
        report_.obstacles.append(entry)
    return report_, data


def render(data, names: dict[int, str], out: Path) -> Path:
    """The live map with the route so far, as Tasshack renders it."""
    for sid, seg in (data.segments or {}).items():
        seg.name = names.get(sid, seg.name)
    if data.cleaning_sequence:
        data.cleaning_sequence = {int(k): v for k, v in data.cleaning_sequence.items()}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(DreameVacuumMapRenderer(imperial=True, cache=False).render_map(data))
    return out
