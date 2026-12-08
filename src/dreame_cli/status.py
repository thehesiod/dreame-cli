"""Live cleaning status with readable names (Tasshack's enums), for one-shot reads and change-tracking."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from dreame.types import (
    DreameVacuumAutoEmptyStatus,
    DreameVacuumChargingStatus,
    DreameVacuumErrorCode,
    DreameVacuumState,
    DreameVacuumStatus,
    DreameVacuumTaskStatus,
)

from dreame_cli import live
from dreame_cli.cloud import CloudError, DreameDevice, PropKey

FIELDS: dict[str, tuple[PropKey, type[IntEnum] | None]] = {
    "state": (PropKey(2, 1), DreameVacuumState),
    "status": (PropKey(4, 1), DreameVacuumStatus),
    "task": (PropKey(4, 7), DreameVacuumTaskStatus),
    "error": (PropKey(2, 2), DreameVacuumErrorCode),
    "charging": (PropKey(3, 2), DreameVacuumChargingStatus),
    "auto_empty": (PropKey(15, 5), DreameVacuumAutoEmptyStatus),  # not_performed = docked but bin not emptied
    "battery": (PropKey(3, 1), None),
    "minutes": (PropKey(4, 2), None),
    "area_m2": (PropKey(4, 3), None),
    "progress_pct": (PropKey(4, 63), None),
}
DOCKED_CHARGING = {DreameVacuumChargingStatus.CHARGING.name.lower(), DreameVacuumChargingStatus.CHARGING_COMPLETED.name.lower()}


@dataclass
class Snapshot:
    name: str
    values: dict[str, Any]

    @property
    def done(self) -> bool:
        """No task running: Tasshack's task status COMPLETED."""
        return self.values["task"] == DreameVacuumTaskStatus.COMPLETED.name.lower()

    @property
    def docked(self) -> bool:
        """No task running and on the dock: a robot stopped mid-room also has a completed task, but isn't charging."""
        return self.done and self.values["charging"] in DOCKED_CHARGING

    def line(self) -> str:
        v = self.values
        err = "" if v["error"] in ("no_error", 0) else f" ERROR={v['error']}"
        err += "" if v["auto_empty"] in ("idle", 0) else f" auto_empty={v['auto_empty']}"
        return (
            f"{self.name}: {v['state']} ({v['task']}) · {v['progress_pct']}% · {v['area_m2']} m² · "
            f"{v['minutes']} min · battery {v['battery']}%{err}"
        )


def _name(enum: type[IntEnum], raw: Any) -> Any:
    if isinstance(raw, dict):  # get_props' {"error": code} for a rejected property: report it as a (hashable) value
        return f"rejected({raw['error']})"

    return enum(raw).name.lower() if raw in enum._value2member_map_ else raw


def read(name: str, device: DreameDevice) -> Snapshot:
    raw = device.get_props([key for key, _ in FIELDS.values()])
    return Snapshot(
        name,
        {field: _name(enum, raw[str(key)]) if enum else raw[str(key)] for field, (key, enum) in FIELDS.items()},
    )


# ---- alerts (for `status --watch --alert`) ----

CLEANING_STATES = {"sweeping", "mopping", "sweeping_and_mopping", "second_cleaning", "extra_cleaning", "spot_cleaning"}
BENIGN_ERRORS = {"no_error", "battery_low", 0}  # battery_low = normal return to charge mid-run


class Alerter:
    """Turns a stream of snapshots (and an occasional live-route check) into alerts worth waking someone for:
    a new error, the station not emptying, no progress while cleaning, or a stuck-looking stretch of route."""

    def __init__(self, stall_minutes: float, route_check_minutes: float) -> None:
        self.stall_s = stall_minutes * 60
        self.route_s = route_check_minutes * 60
        self._last_error: dict[str, Any] = {}
        self._progress: dict[str, tuple[tuple, float]] = {}
        self._last_route_check: dict[str, float] = {}

    def check(self, snap: Snapshot, device: DreameDevice, now: float) -> list[str]:
        v, name, alerts = snap.values, snap.name, []
        if v["error"] not in BENIGN_ERRORS and v["error"] != self._last_error.get(name):
            alerts.append(f"{name}: ERROR {v['error']} ({v['state']}, {v['progress_pct']}%, {v['area_m2']} m²)")
        self._last_error[name] = v["error"]
        if v["auto_empty"] == "not_performed":
            alerts.append(f"{name}: docked but the station did NOT empty the bin")

        progress = (v["progress_pct"], v["area_m2"])
        if v["state"] not in CLEANING_STATES:
            self._progress.pop(name, None)
        elif (seen := self._progress.get(name)) is None or seen[0] != progress:
            self._progress[name] = (progress, now)
        elif now - seen[1] >= self.stall_s:
            alerts.append(f"{name}: no progress for {(now - seen[1]) / 60:.0f} min while {v['state']} "
                          f"(stuck at {v['progress_pct']}%, {v['area_m2']} m²)")

        if self.route_s and v["state"] in CLEANING_STATES and now - self._last_route_check.get(name, 0) >= self.route_s:
            self._last_route_check[name] = now
            try:
                rep, _ = live.report(device)
            except (CloudError, ValueError) as ex:
                print(f"{name}: live route check failed ({ex})", flush=True)
            else:
                alerts += [f"{name} in {rep.room}: {flag}" for flag in rep.flags]
        return alerts
