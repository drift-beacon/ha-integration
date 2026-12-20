"""Translate an admitted action into member-specific Home Assistant events."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from .const import (
    ATTR_ACTIVITY_DEVICE_ID,
    ATTR_ACTIVITY_ID,
    ATTR_ACTIVITY_NAME,
    ATTR_BEHAVIOR,
    ATTR_COLOR,
    ATTR_MARKED_AT,
    ATTR_MEMBER_IDS,
    ATTR_PINNED_AT,
    ATTR_PLACED_BY,
    ATTR_SCHEDULE_ID,
    ATTR_SESSION_ID,
    ATTR_STARTED_AT,
    ATTR_STATE,
    ATTR_TRIGGERED_AT,
    ATTR_WORKSPACE_DEVICE_ID,
    ATTR_WORKSPACE_ID,
    EVENT_ACTIVITY_MARKED,
    EVENT_ACTIVITY_PINNED,
    EVENT_ACTIVITY_UNPINNED,
    EVENT_FOCUS_ACTION,
    EVENT_SCHEDULE_TRIGGERED,
    EVENT_SESSION_JOINED,
    EVENT_SESSION_LEFT,
    EVENT_SESSION_REMOVED,
    EVENT_SESSION_STARTED,
    EVENT_SESSION_STOPPED,
    FOCUS_IDLE,
    FOCUS_LIVE,
    FOCUS_PINNED,
)
from .models import WorkspaceState, parse_color


@cache
def action_validator() -> Draft202012Validator:
    """Load the hub's generated schema off the event loop during setup."""
    schema = json.loads(Path(__file__).with_name("platform_schema.json").read_text())
    schema["$defs"]["Instant"]["format"] = "instant"
    checker = FormatChecker()

    @checker.checks("instant", raises=ValueError)
    def instant(value: str) -> bool:
        return isinstance(value, str) and datetime.fromisoformat(value) is not None

    return Draft202012Validator(schema, format_checker=checker)


def validate_action(message: dict[str, Any]) -> None:
    """Check the whole projection before any member filtering or device lookup."""
    if not action_validator().is_valid(message):
        raise ValueError("Invalid platform action")
    action = message["action"]
    firing = action["cause"] == "schedule.fire"
    if firing and (action["origin"]["kind"] != "hub" or action["actorId"] is not None):
        raise ValueError("Invalid schedule origin")
    seen: set[str] = set()
    for entry in action["events"]:
        if entry["id"] in seen:
            raise ValueError("Repeated transition")
        seen.add(entry["id"])
        kind, data = entry["kind"], entry["data"]
        if kind == "schedule.triggered":
            if not firing:
                raise ValueError("Invalid schedule cause")
        elif kind == "board.pin_changed":
            previous, current = data["previous"], data["current"]
            if (
                previous
                and current
                and previous["activity"]["id"] == current["activity"]["id"]
            ):
                raise ValueError("Unchanged pin")
        elif kind != "session.marked":
            session = data["session"]
            active = set(
                session.get("activeMemberIds", session.get("activeMemberIdsBefore", []))
            )
            members = set(session["memberIds"])
            if not active <= members:
                raise ValueError("Invalid active members")
            if "memberId" in data:
                member = data["memberId"]
                if member not in members or (member in active) != (
                    kind == "session.member_joined"
                ):
                    raise ValueError("Invalid membership transition")
            if data.get("switchedToSessionId") == session["id"]:
                raise ValueError("Invalid switch destination")


type Event = tuple[str, dict[str, Any]]


class EventBuilder:
    """Builds event payloads, resolving activity names and device ids."""

    def __init__(
        self,
        workspace_id: str,
        workspace_device_id: Callable[[], str | None],
        activity_device_id: Callable[[str], str | None],
    ) -> None:
        """Bind the workspace identity and the device lookups."""
        self._workspace_id = workspace_id
        self._workspace_device_id = workspace_device_id
        self._activity_device_id = activity_device_id

    @property
    def _base(self) -> dict[str, Any]:
        return {
            ATTR_WORKSPACE_ID: self._workspace_id,
            ATTR_WORKSPACE_DEVICE_ID: self._workspace_device_id(),
        }

    def _activity(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        activity_id = snapshot["id"]
        return {
            ATTR_ACTIVITY_ID: activity_id,
            ATTR_ACTIVITY_DEVICE_ID: self._activity_device_id(activity_id),
            ATTR_ACTIVITY_NAME: snapshot["name"],
            ATTR_COLOR: parse_color(snapshot["color"]),
        }

    def for_action(self, message: dict[str, Any], state: WorkspaceState) -> list[Event]:
        """Translate in publication order, resolving lighting once for the whole action."""
        validate_action(message)
        action = message["action"]
        entries = action["events"]
        if action["workspaceId"] != self._workspace_id:
            raise ValueError("Unexpected workspace")
        occurred = datetime.fromisoformat(action["occurredAt"])
        context = {
            **self._base,
            "action_id": action["id"],
            "cause": action["cause"],
            "occurred_at": action["occurredAt"],
        }
        user = state.user_id
        events: list[Event] = []
        started = None
        ended = None
        switched = False
        pin_changed = False
        pinned = None
        for entry in entries:
            event_id = entry["id"]
            data = entry["data"]
            kind = entry["kind"]
            base = {**context, "event_id": event_id}
            if kind == "schedule.triggered":
                if user in data["recipientIds"]:
                    events.append(
                        (
                            EVENT_SCHEDULE_TRIGGERED,
                            {
                                **base,
                                **self._activity(data["activity"]),
                                ATTR_SCHEDULE_ID: data["scheduleId"],
                                "timing": data["timing"],
                                ATTR_BEHAVIOR: data["behavior"],
                                ATTR_TRIGGERED_AT: context["occurred_at"],
                            },
                        )
                    )
                continue
            if kind == "board.pin_changed":
                pin_changed = True
                for side, name in (
                    ("previous", EVENT_ACTIVITY_UNPINNED),
                    ("current", EVENT_ACTIVITY_PINNED),
                ):
                    pin = data[side]
                    activity = (
                        self._activity(pin["activity"]) if pin is not None else None
                    )
                    if side == "current":
                        pinned = activity
                    if activity is not None:
                        events.append(
                            (
                                name,
                                {
                                    **base,
                                    **activity,
                                    ATTR_PINNED_AT: pin["pinnedAt"],
                                    ATTR_PLACED_BY: pin["placedBy"],
                                },
                            )
                        )
                continue

            session = data["session"]
            members = session["memberIds"]
            session_id = session["id"]
            activity = self._activity(session["activity"])
            payload = {
                **base,
                **activity,
                ATTR_SESSION_ID: session_id,
                ATTR_MEMBER_IDS: members,
            }
            if kind == "session.marked":
                if user in members:
                    events.append(
                        (
                            EVENT_ACTIVITY_MARKED,
                            {
                                **payload,
                                ATTR_MARKED_AT: session["markedAt"],
                            },
                        )
                    )
                continue
            payload[ATTR_STARTED_AT] = session["startedAt"]
            match kind:
                case "session.started":
                    if user not in session["activeMemberIds"]:
                        continue
                    event = EVENT_SESSION_STARTED
                    started = activity
                case "session.member_joined" | "session.member_left":
                    if data["memberId"] != user:
                        continue
                    if kind == "session.member_joined":
                        event = EVENT_SESSION_JOINED
                        payload["joined_at"] = data["joinedAt"]
                        started = activity
                    else:
                        event = EVENT_SESSION_LEFT
                        payload["left_at"] = data["leftAt"]
                        ended = session_id
                case "session.ended" | "session.removed":
                    if user not in session["activeMemberIdsBefore"]:
                        continue
                    ended = session_id
                    if kind == "session.ended":
                        event = EVENT_SESSION_STOPPED
                        payload["ended_at"] = data["endedAt"]
                    else:
                        event = EVENT_SESSION_REMOVED
                        payload["removed_at"] = data["removedAt"]
                case _:
                    raise ValueError("Unknown transition")
            if event in (
                EVENT_SESSION_LEFT,
                EVENT_SESSION_STOPPED,
                EVENT_SESSION_REMOVED,
            ):
                payload["reason"] = data["reason"]
                switched |= payload["reason"] == "switched"
            events.append((event, payload))

        # A switch has one destination. Never turn off lights for an intermediate
        # departure or a hidden destination. A pin cannot override a running session.
        if started is not None:
            focus, target = FOCUS_LIVE, started
        elif switched or (state.live_session and state.live_session.id != ended):
            return events
        elif ended is not None or pin_changed:
            if not pin_changed and state.pinned:
                # A stop can reveal a pin that wasn't changed by this action.
                activity_id = state.pinned.activity_id
                row = state.activity(activity_id)
                # State can overtake a delayed action. Never borrow a newer pin
                # or use a missing activity as an instruction to switch off.
                if (
                    not row
                    or not row.color
                    or datetime.fromisoformat(state.pinned.pinned_at) > occurred
                ):
                    return events
                pinned = {
                    ATTR_ACTIVITY_ID: activity_id,
                    ATTR_ACTIVITY_DEVICE_ID: self._activity_device_id(activity_id),
                    ATTR_ACTIVITY_NAME: row.name,
                    ATTR_COLOR: row.color,
                }
            focus, target = (
                (FOCUS_PINNED, pinned)
                if pinned
                else (
                    FOCUS_IDLE,
                    {
                        ATTR_ACTIVITY_ID: None,
                        ATTR_ACTIVITY_DEVICE_ID: None,
                        ATTR_ACTIVITY_NAME: None,
                        ATTR_COLOR: None,
                    },
                )
            )
        else:
            return events
        events.append((EVENT_FOCUS_ACTION, {**context, **target, ATTR_STATE: focus}))
        return events
