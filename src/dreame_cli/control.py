"""Start / pause / stop / dock a robot and clean chosen rooms, confirmed by reading its status back.

Raw MIoT actions (Tasshack's DreameVacuumAction table): 2.1 START (also resumes a paused task; verified on the L10s),
2.2 PAUSE, 4.2 STOP (ends the task where the robot is), 3.1 CHARGE (ends the task and returns to the dock).
Tasshack's start/stop/return_to_base add special cases (fast mapping, paused mop washing, drying, climber); those
aren't handled here, so such a state fails the read-back instead of being guessed at.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed

from dreame_cli import maps, settings, status
from dreame_cli.cloud import CloudError, DreameDevice

DOCK_STATES = {"returning", "returning_auto_empty", "entering_dock", "charging", "charging_completed"}


def _running(v: dict[str, Any]) -> bool:
    return v["task"] != "completed" and "paused" not in str(v["task"]) and v["state"] != "paused"


def _stopped(v: dict[str, Any]) -> bool:
    return v["task"] == "completed"


def _paused(v: dict[str, Any]) -> bool:
    return v["state"] == "paused" or "paused" in str(v["task"])


def _docking(v: dict[str, Any]) -> bool:
    # A fully charged robot on the dock can report state idle, so the charging prop (3.2) decides "on the dock".
    return v["state"] in DOCK_STATES or v["charging"] in {"charging", "charging_completed", "return_to_charge"}


@dataclass(frozen=True)
class Command:
    siid: int
    aiid: int
    reached: Callable[[dict[str, Any]], bool]  # the status this command should lead to


COMMANDS = {
    "start": Command(2, 1, _running),
    "pause": Command(2, 2, _paused),
    "stop": Command(4, 2, _stopped),
    "dock": Command(3, 1, _docking),
}


class CommandUnconfirmed(RuntimeError):
    pass


@retry(stop=stop_after_attempt(10), wait=wait_fixed(3), retry=retry_if_exception_type(CommandUnconfirmed), reraise=True)
def _confirm(name: str, device: DreameDevice, command: str) -> dict[str, Any]:
    if not COMMANDS[command].reached(after := status.read(name, device).values):
        raise CommandUnconfirmed(f"{name}: {command} sent, but robot reports {after['state']} ({after['task']})")

    return after


def run(name: str, device: DreameDevice, command: str) -> dict[str, Any]:
    """Send start/stop/dock unless the robot is already there; return before/after status."""
    cmd = COMMANDS[command]
    before = status.read(name, device).values
    if cmd.reached(before):
        return {"robot": name, "command": command, "sent": False, "reason": "already in that state", "status": before}
    if command == "pause" and _stopped(before):
        return {"robot": name, "command": command, "sent": False, "reason": "no run in progress", "status": before}

    if (reply := device.action(cmd.siid, cmd.aiid)).get("code", 0) != 0:
        raise CloudError(f"{name}: {command} rejected by robot: {reply}")

    return {"robot": name, "command": command, "sent": True, "before": before, "after": _confirm(name, device, command)}


def clean_rooms(name: str, device: DreameDevice, rooms: list[str]) -> dict[str, Any]:
    """Clean the named rooms of the robot's current map (one pass, the robot's current suction and mop settings).

    The payload comes from Tasshack's own clean_segment, run on a headless device fed this robot's properties, with
    its action call captured instead of sent: action 4.1 START_CUSTOM, piid 1 = 18 (segment cleaning), piid 10 =
    {"selects": [[room, passes, suction, water, order]]}. On models with customized cleaning (the L40 and L10s) Tasshack
    sends order 1 for every room ("sending index other than 1 breaks 5th gen devices").
    """
    if not rooms:
        raise ValueError("no rooms given")

    saved = maps.find_map(maps.fetch(device), None)
    targets = [saved.resolve(r) for r in rooms]
    hd = settings.headless(device)
    captured: list[Any] = []
    hd.call_action = lambda action, parameters=None: captured.append(parameters) or {"code": 0}
    hd.schedule_update = lambda *args, **kwargs: None  # headless: no polling thread
    hd.clean_segment([r.id for r in targets])
    (payload,) = captured

    before = status.read(name, device).values
    if (reply := device.action(4, 1, payload)).get("code", 0) != 0:
        raise CloudError(f"{name}: room cleaning rejected by robot: {reply}")

    return {
        "robot": name,
        "map": saved.name,
        "rooms": [r.name for r in targets],
        "sent": True,
        "payload": payload,
        "before": before,
        "after": _confirm(name, device, "start"),
    }
