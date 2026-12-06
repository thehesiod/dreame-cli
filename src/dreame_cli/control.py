"""Start / stop / dock a robot, confirmed by reading its status back.

Raw MIoT actions (Tasshack's DreameVacuumAction table): 2.1 START (also resumes a paused task; verified on the L10s),
4.2 STOP (ends the task where the robot is), 3.1 CHARGE (ends the task and returns to the dock).
Tasshack's start/stop/return_to_base add special cases (fast mapping, paused mop washing, drying, climber); those
aren't handled here, so such a state fails the read-back instead of being guessed at.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed

from dreame_cli import status
from dreame_cli.cloud import CloudError, DreameDevice

DOCK_STATES = {"returning", "returning_auto_empty", "entering_dock", "charging", "charging_completed"}


def _running(v: dict[str, Any]) -> bool:
    return v["task"] != "completed" and "paused" not in str(v["task"]) and v["state"] != "paused"


def _stopped(v: dict[str, Any]) -> bool:
    return v["task"] == "completed"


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

    if (reply := device.action(cmd.siid, cmd.aiid)).get("code", 0) != 0:
        raise CloudError(f"{name}: {command} rejected by robot: {reply}")

    return {"robot": name, "command": command, "sent": True, "before": before, "after": _confirm(name, device, command)}
