"""Typed validation for durable acquisition commands."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any
import json


class CommandKind(str, Enum):
    START_EXPERIMENT = "start_experiment"
    STOP_EXPERIMENT = "stop_experiment"
    CLEAR_LOGS = "clear_logs"
    ACTIVATE_CALIBRATION = "activate_calibration"
    REVERT_CALIBRATION = "revert_calibration"


class CommandState(str, Enum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    EXPIRED = "expired"


@dataclass(frozen=True)
class Command:
    command_id: str
    kind: CommandKind
    payload: dict[str, Any]
    state: CommandState
    created_utc: str
    updated_utc: str
    result: dict[str, Any] | None = None
    error: str | None = None


def validate_command(kind: str | CommandKind, payload: dict[str, Any]) -> dict[str, Any]:
    """Return a normalized payload or reject unknown fields and invalid values."""
    try:
        normalized_kind = CommandKind(kind)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"unsupported command kind: {kind}") from exc
    if not isinstance(payload, dict):
        raise TypeError("command payload must be an object")
    if normalized_kind is CommandKind.START_EXPERIMENT:
        if set(payload) != {"name"} or not isinstance(payload["name"], str):
            raise ValueError("start_experiment payload must contain only a string name")
        name = payload["name"].strip()
        if not name or len(name) > 200:
            raise ValueError("experiment name must contain 1 to 200 characters")
        return {"name": name}
    if normalized_kind is CommandKind.STOP_EXPERIMENT:
        if payload:
            raise ValueError("stop_experiment payload must be empty")
        return {}
    # Clear is introduced in the later retention task. Accept a structurally
    # valid command now so its durable lifecycle and restart expiry are defined.
    if normalized_kind is CommandKind.CLEAR_LOGS:
        if set(payload) != {"preview_token", "confirmation"}:
            raise ValueError("clear_logs requires preview_token and confirmation")
        if not all(isinstance(payload[key], str) and payload[key] for key in payload):
            raise ValueError("clear_logs fields must be non-empty strings")
        if payload["confirmation"] != "DELETE":
            raise ValueError("type DELETE to confirm measurement deletion")
        return dict(payload)
    if normalized_kind is CommandKind.ACTIVATE_CALIBRATION:
        if set(payload) - {"profile_id", "channels"} or not isinstance(payload.get("profile_id"), str) or not payload["profile_id"].strip():
            raise ValueError("activate_calibration requires profile_id and optional channels")
        channels = payload.get("channels")
        if channels is not None and (not isinstance(channels, list) or not channels or any(not isinstance(c, str) or not c.strip() for c in channels)):
            raise ValueError("channels must be a non-empty list of strings")
        return {"profile_id": payload["profile_id"].strip(), "channels": list(dict.fromkeys(c.strip() for c in channels)) if channels is not None else None}
    if normalized_kind is CommandKind.REVERT_CALIBRATION:
        if set(payload) - {"channel", "profile_id"} or not isinstance(payload.get("channel"), str) or not payload["channel"].strip():
            raise ValueError("revert_calibration requires channel and optional profile_id")
        profile_id = payload.get("profile_id")
        if "profile_id" in payload and (not isinstance(profile_id, str) or not profile_id.strip()):
            raise ValueError("profile_id must be a non-empty string when provided")
        normalized = {"channel": payload["channel"].strip()}
        if "profile_id" in payload:
            normalized["profile_id"] = profile_id.strip()
        return normalized
    raise ValueError(f"unsupported command kind: {kind}")


def from_row(row) -> Command:
    """Build the typed public command view from a SQLite row."""
    return Command(command_id=row["command_id"], kind=CommandKind(row["kind"]),
                   payload=json.loads(row["payload_json"]), state=CommandState(row["state"]),
                   created_utc=row["created_utc"], updated_utc=row["updated_utc"],
                   result=json.loads(row["result_json"]) if row["result_json"] else None,
                   error=row["error"])
