"""Saved maps and room (segment) names, via Tasshack's map decoder.

Prop 6.8 MAP_LIST points to a cloud file: {"mapstr": [{"id", "name", "angle", "map": <encrypted blob>}], "curr_id"}.
Each blob decodes (with the per-model key from Tasshack's DEVICE_INFO table) to a MapData whose `map_id` is the id
schedules use — NOT the list entry's "id". Verified on L40 r2492b: Downstairs list id 0 -> map_id 1.
"curr_id" is a decoded map_id (the robot's current map): on the L10s r2338a it is 36 while list ids are 0/1.
"""

from __future__ import annotations

import base64
import json
import math
import zlib
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from dreame.const import DEVICE_INFO
from dreame.map import DreameVacuumMapDecoder

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed

from dreame_cli.cloud import CloudError, DreameDevice, PropKey

MAP_LIST = PropKey(6, 8)

# Default (un-renamed) room names where the Dreame app's English label differs from Tasshack's. Applied as a prefix
# so numbered duplicates stay distinct ("Primary Bedroom 2" -> "Master Bedroom 2"). Verified from L40 app screenshots.
APP_NAME_PREFIXES = {"Primary Bedroom": "Master Bedroom", "Dining Hall": "Dining Room"}


@dataclass
class Room:
    id: int
    name: str
    type: int
    aliases: list[str] = field(default_factory=list)
    neighbors: list[int] = field(default_factory=list)  # rooms reachable through a doorway (Tasshack's segmentation)
    dock_distance_m: float | None = None  # straight line from the dock to the room's centre
    hidden: bool = False  # hidden in the app: not cleaned, left out of the cleaning order

    def matches(self, text: str) -> bool:
        return text.casefold() in (n.casefold() for n in (self.name, *self.aliases))


@dataclass
class SavedMap:
    map_id: int
    name: str
    current: bool
    rooms: list[Room]
    dock_room: int | None = None  # room containing the dock (else the one whose centre is nearest)
    order: list[int] | None = None  # current custom cleaning order (room ids); None = robot decides
    version: int = 1  # saved-map format; >1 uses the v2 cleaning-order payload

    def room(self, room_id: int) -> Room:
        return next(r for r in self.rooms if r.id == room_id)

    def resolve(self, text: str) -> Room:
        """Room by numeric id or (case-insensitive) name/alias."""
        if text.isdigit():
            matches = [r for r in self.rooms if r.id == int(text)]
        else:
            matches = [r for r in self.rooms if r.matches(text)]
        if len(matches) != 1:
            raise ValueError(
                f"room {text!r} matched {len(matches)} rooms on map {self.map_id} ({self.name}); "
                f"rooms: {', '.join(f'{r.id}={r.name}' for r in self.rooms)}"
            )

        return matches[0]


def _map_key(model: str) -> str | None:
    info = json.loads(zlib.decompress(base64.b64decode(DEVICE_INFO), zlib.MAX_WBITS | 32))
    suffix = model.rsplit(".", 1)[-1]
    if suffix not in info[3]:
        raise ValueError(f"model {model} not in Tasshack's device table; can't decrypt its map")

    entry = info[0][info[3][suffix]]
    return info[2][entry[3]] if len(entry) == 4 else None


def _app_name(tasshack_name: str) -> str:
    for prefix, app_prefix in APP_NAME_PREFIXES.items():
        if tasshack_name.startswith(prefix):
            return app_prefix + tasshack_name[len(prefix) :]

    return tasshack_name


def _room(segment_id: int, segment, dock: tuple[float, float] | None) -> Room:
    tasshack_name = segment.custom_name or segment.name
    name = segment.custom_name or _app_name(segment.name)
    return Room(
        segment_id,
        name,
        segment.type,
        aliases=[tasshack_name] if tasshack_name != name else [],
        neighbors=list(segment.neighbors or []),
        dock_distance_m=round(math.hypot(segment.x - dock[0], segment.y - dock[1]) / 1000, 1) if dock else None,
        hidden=segment.visibility is False,
    )


def _dock_room(data, dock: tuple[float, float] | None) -> int | None:
    if not dock or not data.segments:
        return None
    inside = [sid for sid, s in data.segments.items() if s.x0 <= dock[0] <= s.x1 and s.y0 <= dock[1] <= s.y1]
    return min(inside or data.segments, key=lambda sid: math.hypot(data.segments[sid].x - dock[0], data.segments[sid].y - dock[1]))


def _current_order(data) -> list[int] | None:
    """Room ids in custom cleaning order; None when the map has none (all zero / missing)."""
    seq = {int(k): v for k, v in (data.cleaning_sequence or {}).items() if v}
    return [sid for sid, _ in sorted(seq.items(), key=lambda kv: kv[1])] or None


LIVE_MAP_OBJECT = "6.3"  # cloud-cached OBJECT_NAME: "<object path>[,<key>]" of the robot's live (current) map


def live_cleanset(device: DreameDevice) -> dict[int, list[int]]:
    """Per-room settings of the robot's live current map. On v1 maps (L10s) the cleaning order lives here, at index 3
    of each room's list (0 = not in the order), not in the saved-map file — verified 2026-12-05 after a write."""
    cached = device.cloud_props([LIVE_MAP_OBJECT])
    if not cached or not (value := cached[0].get("value")):
        raise CloudError("no live map object name cached in the cloud")
    obj, _, key = value.partition(",")
    partial = DreameVacuumMapDecoder.decode_map_partial(device.download_file(obj).decode(), 1, _map_key(device.model), key or None)
    data = json.loads(partial.data_json) if isinstance(partial.data_json, str) else partial.data_json
    cleanset = json.loads(data["cleanset"]) if isinstance(data.get("cleanset"), str) else data.get("cleanset") or {}
    return {int(k): v for k, v in cleanset.items()}


def _order_from_cleanset(cleanset: dict[int, list[int]]) -> list[int] | None:
    ordered = {sid: v[3] for sid, v in cleanset.items() if len(v) > 3 and v[3]}
    return [sid for sid, _ in sorted(ordered.items(), key=lambda kv: kv[1])] or None


def _decoded(device: DreameDevice) -> tuple[dict[str, Any], list[tuple[dict[str, Any], Any]]]:
    """The saved-map list file and each entry's decoded Tasshack MapData."""
    if not (pointer := device.get_props([MAP_LIST])[str(MAP_LIST)]) or not isinstance(pointer, str):
        raise ValueError(f"device has no saved-map list (6.8 = {pointer!r})")

    info = json.loads(device.download_file(json.loads(pointer)["object_name"]).decode())
    key = _map_key(device.model)
    out = []
    for entry in info["mapstr"]:
        if not entry.get("map"):
            # Some accounts store the blob as a separate object ("rismobj"); not seen on the verified models yet.
            raise ValueError(f"map {entry.get('name')!r} has no inline data (keys: {sorted(entry)})")

        data = DreameVacuumMapDecoder.decode_saved_map(entry["map"], 1, int(entry.get("angle") or 0), key)
        if data is None:
            raise ValueError(f"failed to decode map {entry.get('name')!r}")
        out.append((entry, data))
    return info, out


def map_data(device: DreameDevice, map_id: int) -> Any:
    """Decoded Tasshack MapData of one saved map (room grid, segments, dock) — for drawing."""
    for _, data in _decoded(device)[1]:
        if data.map_id == map_id:
            return data
    raise ValueError(f"no saved map {map_id}")


def fetch(device: DreameDevice) -> list[SavedMap]:
    info, decoded = _decoded(device)
    maps = []
    for entry, data in decoded:
        dock = (data.charger_position.x, data.charger_position.y) if data.charger_position else None
        rooms = [_room(sid, seg, dock) for sid, seg in sorted((data.segments or {}).items())]
        maps.append(
            SavedMap(
                data.map_id,
                entry.get("name") or f"Map {data.map_id}",
                data.map_id == info["curr_id"],
                rooms,
                dock_room=_dock_room(data, dock),
                order=_current_order(data),
                version=data.version or 1,
            )
        )
    # v1 maps keep the order only in the live map's cleanset, so the saved file shows none for the current map.
    if (current := next((m for m in maps if m.current), None)) and current.order is None and current.version < 2:
        current.order = _order_from_cleanset(live_cleanset(device))

    return maps


def find_map(maps: list[SavedMap], selector: str | None) -> SavedMap:
    """By map_id or name; None = the robot's current map."""
    if selector is None:
        matches = [m for m in maps if m.current]
    elif selector.isdigit():
        matches = [m for m in maps if m.map_id == int(selector)]
    else:
        matches = [m for m in maps if m.name.casefold() == selector.casefold()]
    if len(matches) != 1:
        raise ValueError(f"map {selector!r} matched {len(matches)}; maps: {[(m.map_id, m.name) for m in maps]}")

    return matches[0]


def branch_order(saved_map: SavedMap) -> list[int]:
    """Dock-outward cleaning order that finishes one branch before starting the next.

    Rooms form a graph through doorways. A breadth-first walk from the dock's room gives each room its shortest route
    (so every room hangs off the branch that reaches it first); a depth-first walk of that tree then cleans each branch
    outward to its end before moving to the next. Branches, and rooms within a branch, go nearest-to-dock first.
    Hidden rooms are skipped; rooms not connected to the dock's room go last, nearest first.
    """
    if saved_map.dock_room is None:
        raise ValueError(f"map {saved_map.name} has no dock position")
    visible = {r.id: r for r in saved_map.rooms if not r.hidden}
    parent: dict[int, int | None] = {saved_map.dock_room: None}
    queue = deque([saved_map.dock_room])
    while queue:
        room = queue.popleft()
        for n in sorted(visible[room].neighbors, key=lambda i: visible[i].dock_distance_m if i in visible else 0):
            if n in visible and n not in parent:
                parent[n] = room
                queue.append(n)
    children: dict[int, list[int]] = {}
    for room, p in parent.items():
        if p is not None:
            children.setdefault(p, []).append(room)

    order: list[int] = []

    def walk(room: int) -> None:
        order.append(room)
        for child in sorted(children.get(room, []), key=lambda i: visible[i].dock_distance_m):
            walk(child)

    walk(saved_map.dock_room)
    return order + sorted((i for i in visible if i not in parent), key=lambda i: visible[i].dock_distance_m)


UPDATE_MAP_DATA = (6, 2)  # action siid.aiid; payload goes in piid 4 (MAP_EXTEND_DATA) as compact JSON


class OrderWriteUnconfirmed(RuntimeError):
    pass


def write_order(device: DreameDevice, saved_map: SavedMap, room_ids: list[int], v2: bool) -> list[int]:
    """Set the custom cleaning order of the robot's CURRENT map (the only one the firmware edits), as Tasshack's
    set_cleaning_sequence does, then confirm by re-reading the saved map."""
    if not saved_map.current:
        raise ValueError(f"map {saved_map.name} is not the robot's current map; only the current map's order can be set")
    known = {r.id for r in saved_map.rooms}
    if bad := [i for i in room_ids if i not in known]:
        raise ValueError(f"unknown room ids {bad} on map {saved_map.name}")

    payload = {"cleanareaorder": [{str(i): n} for n, i in enumerate(room_ids, 1)]} if v2 else {"cleanOrder": room_ids}
    result = device.action(*UPDATE_MAP_DATA, [{"piid": 4, "value": json.dumps(payload, separators=(",", ":"))}])
    if not isinstance(result, dict) or result.get("code") != 0:
        raise CloudError(f"robot rejected cleaning order: {result}")

    return _confirm_order(device, saved_map.map_id, room_ids)


@retry(stop=stop_after_attempt(12), wait=wait_fixed(5), retry=retry_if_exception_type(OrderWriteUnconfirmed), reraise=True)
def _confirm_order(device: DreameDevice, map_id: int, expected: list[int]) -> list[int]:
    # The saved-map file is regenerated by the robot after a change, so this can take a little while.
    stored = find_map(fetch(device), str(map_id)).order
    if stored != expected:
        raise OrderWriteUnconfirmed(f"map {map_id}: sent order {expected}, saved map has {stored}")

    return stored


# ---- renaming rooms ----

ROOM_TYPES = {  # Tasshack SEGMENT_TYPE_CODE_TO_NAME, lower-cased; the app labels typed rooms itself ("Bathroom 2", ...)
    "living_room": 1, "primary_bedroom": 2, "study": 3, "kitchen": 4, "dining_hall": 5, "bathroom": 6, "balcony": 7,
    "corridor": 8, "utility_room": 9, "closet": 10, "meeting_room": 11, "office": 12, "fitness_area": 13,
    "recreation_area": 14, "secondary_bedroom": 15,
}


REQUEST_MAP = (6, 1)  # action: robot uploads a fresh frame; FRAME_INFO piid 2 = {"frame_type": "I"} (full frame)


class LiveMapStale(RuntimeError):
    pass


def _cached_live_object(device: DreameDevice) -> dict[str, Any]:
    cached = device.cloud_props([LIVE_MAP_OBJECT])
    if not cached or not cached[0].get("value"):
        raise CloudError("no live map object name cached in the cloud")
    return cached[0]


@retry(stop=stop_after_attempt(12), wait=wait_fixed(2.5), retry=retry_if_exception_type(LiveMapStale), reraise=True)
def _wait_for_new_frame(device: DreameDevice, previous_update: Any) -> None:
    if _cached_live_object(device).get("updateDate") == previous_update:
        raise LiveMapStale("robot hasn't uploaded the requested frame yet")


def request_full_frame(device: DreameDevice) -> None:
    """Make the robot upload a fresh full map frame — the cached one can be stale (L10s: 240 route points vs 2,783)."""
    before = _cached_live_object(device).get("updateDate")
    payload = json.dumps({"frame_type": "I"}, separators=(",", ":"))
    result = device.action(*REQUEST_MAP, [{"piid": 2, "value": payload}])
    if not isinstance(result, dict) or result.get("code") != 0:
        raise CloudError(f"robot rejected map request: {result}")
    _wait_for_new_frame(device, before)


def live_map(device: DreameDevice, refresh: bool = False):
    """The robot's live current map (Tasshack MapData): route so far, obstacles, robot position. `refresh` asks the
    robot for a fresh full frame first. Its map_id is what map edits must carry (it can differ from the saved map id:
    L10s live 3 vs saved 36), mirroring Tasshack's set_segment_name."""
    if refresh:
        request_full_frame(device)
    cached = device.cloud_props([LIVE_MAP_OBJECT])
    if not cached or not (value := cached[0].get("value")):
        raise CloudError("no live map object name cached in the cloud")
    obj, _, key = value.partition(",")
    data, _ = DreameVacuumMapDecoder.decode_map(device.download_file(obj).decode(), 1, 0, _map_key(device.model), key or None)
    if data is None or not data.segments:
        raise CloudError("live map has no rooms")

    return data


def _nsr_entry(segment) -> dict[str, Any]:
    if segment.custom_name is not None:
        entry: dict[str, Any] = {"name": base64.b64encode(segment.custom_name.encode()).decode(), "type": 0, "index": 0}
    else:
        entry = {"type": segment.type, "index": segment.index}
    return entry | ({"roomID": segment.unique_id} if segment.unique_id else {})


def rename_rooms(device: DreameDevice, saved_map: SavedMap, changes: list[tuple[int, str]]) -> list[dict[str, Any]]:
    """Give rooms on the CURRENT map a custom name, or a room type (`type:bathroom`) that the app labels and numbers
    itself. Same payload as Tasshack's set_segment_name: action 6.2 with {"nsr": {...}, "mapid": <live map id>}; a
    custom name sends that room only, a type change re-sends every typed room so their indices stay consistent.

    The live map is fetched once and every change is applied to that copy in turn: re-fetching between changes reads
    a map the cloud hasn't updated yet, which gave two rooms the same type index ("Bathroom" twice)."""
    if not saved_map.current:
        raise ValueError(f"map {saved_map.name} is not the robot's current map; only the current map can be edited")
    live = live_map(device)
    if live.saved_map_id != saved_map.map_id:
        raise ValueError(f"live map ({live.saved_map_id}) isn't {saved_map.name} ({saved_map.map_id})")

    payloads = []
    for room_id, target in changes:
        if room_id not in live.segments:
            raise ValueError(f"room {room_id} not on the live map")
        seg = live.segments[room_id]
        if target.startswith("type:"):
            if (code := ROOM_TYPES.get(target[5:].strip().lower().replace(" ", "_"))) is None:
                raise ValueError(f"unknown room type {target[5:]!r}; use one of {sorted(ROOM_TYPES)}")
            seg.custom_name, seg.type = None, code
            seg.index = seg.next_type_index(code, live.segments)
            nsr = {sid: _nsr_entry(s) for sid, s in live.segments.items() if s.custom_name is None and s.type}
        else:
            if not target.strip():
                raise ValueError("empty room name")
            seg.custom_name, seg.type, seg.index = target.strip(), 0, 0
            nsr = {room_id: _nsr_entry(seg)}

        payload = {"nsr": {str(k): v for k, v in nsr.items()}, "mapid": live.map_id}
        result = device.action(*UPDATE_MAP_DATA, [{"piid": 4, "value": json.dumps(payload, separators=(",", ":"))}])
        if not isinstance(result, dict) or result.get("code") != 0:
            raise CloudError(f"robot rejected rename of room {room_id}: {result}")
        payloads.append(payload)
    return payloads


# ---- splitting rooms ----


class SplitUnconfirmed(RuntimeError):
    pass


def split_room(device: DreameDevice, saved_map: SavedMap, room_id: int, line: tuple[int, int, int, int]) -> list[int]:
    """Split a room on the CURRENT map along a line in map mm (wall to wall across the room), as Tasshack's
    split_segments: action 6.2 with {"dsrid": [x1, y1, x2, y2, room_id], "mapid": <saved map id>}. Returns the ids of
    the rooms that appeared, confirmed by re-reading the saved map."""
    if not saved_map.current:
        raise ValueError(f"map {saved_map.name} is not the robot's current map; only the current map can be edited")
    if room_id not in {r.id for r in saved_map.rooms}:
        raise ValueError(f"room {room_id} not on map {saved_map.name}")

    before = {r.id for r in saved_map.rooms}
    payload = {"dsrid": [*line, room_id], "mapid": saved_map.map_id}
    result = device.action(*UPDATE_MAP_DATA, [{"piid": 4, "value": json.dumps(payload, separators=(",", ":"))}])
    if not isinstance(result, dict) or result.get("code") != 0:
        raise CloudError(f"robot rejected split: {result}")

    return _confirm_split(device, saved_map.map_id, before)


@retry(stop=stop_after_attempt(12), wait=wait_fixed(5), retry=retry_if_exception_type(SplitUnconfirmed), reraise=True)
def _confirm_split(device: DreameDevice, map_id: int, before: set[int]) -> list[int]:
    if not (new := sorted({r.id for r in find_map(fetch(device), str(map_id)).rooms} - before)):
        raise SplitUnconfirmed(f"map {map_id}: no new room yet")

    return new


# ---- floor material ----

FLOOR_TYPES = {"none": 0, "wood": 1, "tile": 2, "medium_pile_carpet": 5, "low_pile_carpet": 6, "carpet": 7}
PLANK_DIRECTIONS = {"horizontal": 0, "vertical": 90}  # on the map, as the app draws it (rotation 0)


class FloorUnconfirmed(RuntimeError):
    pass


def floor_entries(data) -> dict[int, tuple[int, int | None]]:
    """Current (material, plank direction) per room of a decoded saved map."""
    return {sid: (s.floor_material or 0, s.floor_material_direction if s.floor_material == 1 else None)
            for sid, s in data.segments.items()}


def parse_floor(text: str) -> tuple[int, int | None]:
    """'wood:vertical' | 'wood' | 'tile' | 'none' | carpet types. Wood without a direction defaults to vertical."""
    kind, _, direction = text.strip().lower().partition(":")
    if kind not in FLOOR_TYPES:
        raise ValueError(f"unknown floor {kind!r}; use one of {sorted(FLOOR_TYPES)} (there is no vinyl type)")
    if kind != "wood":
        if direction:
            raise ValueError("only wood has a plank direction")
        return FLOOR_TYPES[kind], None
    if (d := PLANK_DIRECTIONS.get(direction or "vertical")) is None:
        raise ValueError(f"plank direction must be one of {sorted(PLANK_DIRECTIONS)}")
    return 1, d


def set_floors(device: DreameDevice, saved_map: SavedMap, changes: dict[int, tuple[int, int | None]]) -> dict[int, tuple]:
    """Set floor types on the CURRENT map, as Tasshack's set_floor_material: action 6.2 with {"nsm": {...}, "mapid"}.
    The firmware takes the full set — a room left out becomes "none" — so every room is sent, unchanged ones with
    their current values. Confirmed by re-reading the saved map."""
    if not saved_map.current:
        raise ValueError(f"map {saved_map.name} is not the robot's current map; only the current map can be edited")
    wanted = floor_entries(map_data(device, saved_map.map_id)) | changes
    nsm = {
        str(room): {"material": m, "direction": d} if m == 1 and d is not None else {"material": m}
        for room, (m, d) in sorted(wanted.items())
    }
    payload = {"nsm": nsm, "mapid": saved_map.map_id}
    result = device.action(*UPDATE_MAP_DATA, [{"piid": 4, "value": json.dumps(payload, separators=(",", ":"))}])
    if not isinstance(result, dict) or result.get("code") != 0:
        raise CloudError(f"robot rejected floor change: {result}")

    return _confirm_floors(device, saved_map.map_id, wanted)


@retry(stop=stop_after_attempt(12), wait=wait_fixed(5), retry=retry_if_exception_type(FloorUnconfirmed), reraise=True)
def _confirm_floors(device: DreameDevice, map_id: int, wanted: dict[int, tuple[int, int | None]]) -> dict[int, tuple]:
    stored = floor_entries(map_data(device, map_id))
    if diff := {r: (stored.get(r), w) for r, w in wanted.items() if stored.get(r) != w}:
        raise FloorUnconfirmed(f"map {map_id}: floors not updated yet (stored, wanted): {diff}")

    return stored
