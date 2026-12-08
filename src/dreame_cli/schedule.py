"""Scheduled-cleaning support (Tasshack reads these but has no edit API).

Wire format of property 8.2, `;`-separated tasks, each `-`-separated:
    id-status-HH:MM-repeats-once-map_id-suction-water-options
status: 0=off, 1/2=on, 3=invalid. repeats: 7-char day bitmask. once: "0" means one-off. options: "0" or comma list.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed

from dreame_cli.cloud import DreameDevice, PropKey

SCHEDULE = PropKey(8, 2)


@dataclass
class ScheduledTask:
    id: int
    status: str
    time: str
    repeats: str
    once: bool
    map_id: str
    suction_level: int
    water_volume: int
    options: list[str] | None

    @property
    def enabled(self) -> bool:
        return self.status in ("1", "2")

    @classmethod
    def parse(cls, text: str) -> ScheduledTask:
        p = text.split("-")
        # Exactly 9: extra fields would be silently dropped on re-serialize, corrupting writes.
        if len(p) != 9:
            raise ValueError(f"unexpected schedule task format: {text!r}")

        return cls(
            id=int(p[0]),
            status=p[1],
            time=p[2],
            repeats=p[3].zfill(7),
            once=p[4] == "0",
            map_id=p[5],
            suction_level=int(p[6]),
            water_volume=int(p[7]),
            options=p[8].split(",") if p[8] != "0" else None,
        )

    def format(self) -> str:
        options = ",".join(self.options) if self.options else "0"
        return "-".join(
            str(x)
            for x in (
                self.id,
                self.status,
                self.time,
                self.repeats,
                "0" if self.once else "1",
                self.map_id,
                self.suction_level,
                self.water_volume,
                options,
            )
        )


@dataclass
class RoomSetting:
    """One packed per-room entry in a task's options list (reverse-engineered on L40 Ultra r2492b, fw 4.3.9_1782).

    List position = cleaning order. Bit layout (LSB first):
      0-7   room_id     segment id on the map
      8-11  passes      1-3
      12-15 wetness_mode  1 = explicit wetness (any slider value, preset marks included);
                          4 = unset/room default: wetness=0, app displays 16. Seen only on a room never adjusted.
      16-19 suction     0=Quiet 1=Standard 2=Intense 3=Max
      20-23 mode        0=Vacuum 2=Vac&Mop (1=Mop presumed, unverified)
      24-25 unk_b3lo    ? (always 3 so far) — preserved verbatim
      26-31 wetness     slider value when wetness_mode=1, 1-32 (marks: Slightly dry=5, Moist=16, Wet≈29/30); 0 otherwise
    """

    room_id: int
    passes: int
    wetness_mode: int
    suction: int
    mode: int
    unk_b3lo: int
    wetness: int

    @classmethod
    def unpack(cls, v: int) -> RoomSetting:
        return cls(
            room_id=v & 0xFF,
            passes=(v >> 8) & 0xF,
            wetness_mode=(v >> 12) & 0xF,
            suction=(v >> 16) & 0xF,
            mode=(v >> 20) & 0xF,
            unk_b3lo=(v >> 24) & 0x3,
            wetness=(v >> 26) & 0x3F,
        )

    def pack(self) -> int:
        return (
            self.room_id
            | self.passes << 8
            | self.wetness_mode << 12
            | self.suction << 16
            | self.mode << 20
            | self.unk_b3lo << 24
            | self.wetness << 26
        )


def rooms(task: ScheduledTask) -> list[RoomSetting]:
    return [RoomSetting.unpack(int(o)) for o in task.options or []]


def set_rooms(task: ScheduledTask, room_list: list[RoomSetting]) -> None:
    if not room_list:
        raise ValueError("a task needs at least one room (whole-house tasks not reverse-engineered yet)")

    task.options = [str(r.pack()) for r in room_list]


# ---- user-facing value names ----

DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")  # repeats string index 0 = Sunday (verified: Tue+Sat)
MODE = {"vacuum": 0, "mop": 1, "vacmop": 2}  # mop=1 unverified


def parse_days(text: str) -> str:
    """'tue,sat' | 'daily' | 'weekdays' | 'weekends' -> 7-char bitmask (Sunday first)."""
    aliases = {"daily": DAYS, "weekdays": DAYS[1:6], "weekends": ("sun", "sat")}
    days = aliases.get(text.lower()) or [d.strip().lower()[:3] for d in text.split(",")]
    if bad := [d for d in days if d not in DAYS]:
        raise ValueError(f"unknown day(s) {bad}; use {','.join(DAYS)} or daily/weekdays/weekends")

    return "".join("1" if d in days else "0" for d in DAYS)


def parse_time(text: str) -> str:
    hh, mm = (int(x) for x in text.split(":"))
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError(f"bad time {text!r}")

    return f"{hh:02d}:{mm:02d}"


def _lookup(table: dict[str, int], val: str, key: str) -> int:
    if val not in table:
        raise ValueError(f"bad {key} {val!r}; use one of {list(table)}")

    return table[val]


def parse_room(spec: str, resolve: Callable[[str], int], suction_labels: Sequence[str]) -> RoomSetting:
    """'Balcony' / '7' / 'Balcony:suction=max,passes=2,mode=vacmop,wetness=20'. `resolve` maps the room part to a
    segment id (name lookup + existence check); `suction_labels` are the model's app names for levels 0-3
    (see app_names). Unset fields take app-default-like values."""
    room, _, opts = spec.partition(":")
    room = RoomSetting(room_id=resolve(room), passes=1, wetness_mode=1, suction=1, mode=2, unk_b3lo=3, wetness=16)
    for kv in filter(None, opts.split(",")):
        key, _, val = kv.partition("=")
        match key:
            case "suction":
                room.suction = _lookup({name: level for level, name in enumerate(suction_labels)}, val, key)
            case "mode":
                room.mode = _lookup(MODE, val, key)
            case "passes":
                room.passes = int(val)
            case "wetness":
                room.wetness = int(val)
            case _:
                raise ValueError(f"unknown room option {key!r}; use suction/mode/passes/wetness")

    if not (1 <= room.passes <= 3 and 1 <= room.wetness <= 32 and 0 < room.room_id < 256):
        raise ValueError(f"room value out of range: {room}")

    return room


def serialize(tasks: list[ScheduledTask]) -> str:
    return ";".join(t.format() for t in tasks)


class ScheduleWriteUnconfirmed(RuntimeError):
    pass


@retry(
    stop=stop_after_attempt(5),
    wait=wait_fixed(1.5),
    retry=retry_if_exception_type(ScheduleWriteUnconfirmed),
    reraise=True,
)
def _confirm(device: DreameDevice, expected: str) -> str:
    if (stored := read_raw(device)) != expected:
        raise ScheduleWriteUnconfirmed(f"schedule write not confirmed: sent {expected!r}, robot has {stored!r}")

    return stored


SCHEDULE_ID = PropKey(8, 3)
DELETE_TASK_AIID = 1  # action 8.1; deletion can't be done by writing 8.2 (an empty write is silently ignored)


def delete(device: DreameDevice, tasks: list[ScheduledTask], task_id: int) -> str:
    """Delete via the dedicated action (as Tasshack does), then confirm the remaining schedule."""
    # value must be a string: an int id returns code 0 but deletes nothing (verified on L40)
    device.action(SCHEDULE.siid, DELETE_TASK_AIID, [{"piid": SCHEDULE_ID.piid, "value": str(task_id)}])
    return _confirm(device, serialize([t for t in tasks if t.id != task_id]))


def write(device: DreameDevice, tasks: list[ScheduledTask]) -> str:
    """Write the full schedule and verify the robot stored exactly what we sent."""
    raw = serialize(tasks)
    device.set_props({SCHEDULE: raw})
    return _confirm(device, raw)


def read_raw(device: DreameDevice) -> str:
    return device.get_props([SCHEDULE])[str(SCHEDULE)] or ""


def parse(raw: str) -> list[ScheduledTask]:
    return [ScheduledTask.parse(t) for t in raw.split(";") if t]
