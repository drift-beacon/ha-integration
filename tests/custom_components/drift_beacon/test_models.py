"""The pure state reducer and colour parsing."""

from __future__ import annotations

import pytest

from custom_components.drift_beacon.models import (
    WorkspaceState,
    apply_message,
    parse_color,
)

from .conftest import USER_ID, activity, live_session, make_snapshot, schedule_trigger


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("#336699", [51, 102, 153]),
        ("336699", [51, 102, 153]),
        ("#369", [51, 102, 153]),
        ("#336699cc", [51, 102, 153]),
        ("oklch(0.7 0.1 200)", None),
        ("#zzzzzz", None),
        (None, None),
        (42, None),
    ],
)
def test_parse_color_never_raises(value: object, expected: list[int] | None) -> None:
    """Colours the server does not normalise degrade to None instead of raising."""
    assert parse_color(value) == expected


def _state(**overrides: object) -> WorkspaceState:
    return WorkspaceState.from_snapshot(make_snapshot(**overrides))


def test_snapshot_keeps_one_live_session_and_the_pin() -> None:
    """The member has at most one live session; the pin is the workspace's, with who placed it."""
    state = _state(
        liveSessions=[live_session("s1", "reading")],
        pinnedActivity={
            "activityId": "water",
            "pinnedAt": "2026-09-24T09:00:00Z",
            "placedBy": "user-2",
        },
    )
    assert state.live_session.id == "s1"
    assert state.pinned.activity_id == "water"
    assert state.pinned.placed_by == "user-2"
    assert state.activity("water").unit == "glasses"
    assert state.activity("reading").color == [51, 102, 153]


def test_a_renamed_workspace_takes_its_new_name() -> None:
    """WorkspaceUpdated replaces the Snapshot's name; one that names nothing new changes nothing."""
    state = _state()
    renamed = apply_message(
        state,
        {
            "_tag": "WorkspaceUpdated",
            "workspaceId": state.workspace_id,
            "workspaceName": "Local Test Space",
        },
    )
    assert renamed.workspace_name == "Local Test Space"
    assert renamed.workspace_id == state.workspace_id
    assert renamed.activities is state.activities
    for message in (
        {"workspaceId": state.workspace_id, "workspaceName": "Home"},
        {"workspaceId": "ws-other", "workspaceName": "Office"},
        {"workspaceId": state.workspace_id, "workspaceName": ""},
        {"workspaceId": state.workspace_id, "workspaceName": None},
        {"workspaceId": state.workspace_id},
    ):
        assert apply_message(state, {"_tag": "WorkspaceUpdated", **message}) is state


def test_session_ended_only_clears_the_session_it_names() -> None:
    """A stale SessionEnded must not clear a newer session."""
    state = _state(liveSessions=[live_session("s2", "reading")])
    assert (
        apply_message(
            state, {"_tag": "SessionEnded", "sessionId": "s1", "activityId": "reading"}
        )
        is state
    )
    cleared = apply_message(
        state, {"_tag": "SessionEnded", "sessionId": "s2", "activityId": "reading"}
    )
    assert cleared.live_session is None


def _span(
    session_id: str,
    activity_id: str,
    *member_ids: str,
    start: str = "2026-09-24T10:00:00.000Z",
) -> dict:
    return {
        **live_session(session_id, activity_id),
        "memberIds": list(member_ids),
        "startTime": start,
    }


def _started(session_id: str, activity_id: str, *member_ids: str) -> dict:
    return {
        "_tag": "SessionStarted",
        "session": _span(session_id, activity_id, *member_ids),
    }


def test_snapshot_keeps_the_span_the_user_is_in_of_every_members() -> None:
    """The stream is the workspace's: another member's span, or one with nobody in it, is not the user's."""
    state = _state(
        liveSessions=[
            _span("theirs", "water", "user-2"),
            _span("shared", "reading", "user-2", USER_ID),
            _span("empty", "water"),
        ]
    )
    assert state.live_session.id == "shared"
    assert state.live_session.member_ids == ("user-2", USER_ID)
    assert (
        _state(liveSessions=[_span("theirs", "reading", "user-2")]).live_session is None
    )


def test_snapshot_takes_the_span_started_last_when_two_meet() -> None:
    """Two can meet after offline devices sync; the one started last is the user's."""
    state = _state(
        liveSessions=[
            _span("later", "water", USER_ID, start="2026-09-24T11:00:00.000Z"),
            _span("earlier", "reading", USER_ID, start="2026-09-24T10:00:00.000Z"),
        ]
    )
    assert state.live_session.id == "later"


def test_another_members_span_starting_and_ending_leaves_the_users_alone() -> None:
    """SessionStarted and SessionEnded come for every member's spans."""
    state = _state(liveSessions=[live_session("s1", "reading")])
    assert apply_message(state, _started("s2", "water", "user-2")) is state
    assert (
        apply_message(
            state, {"_tag": "SessionEnded", "sessionId": "s2", "activityId": "water"}
        )
        is state
    )


def test_joining_and_leaving_a_span_that_runs_on() -> None:
    """A span's SessionStarted comes again as members join or leave; the user's view follows them."""
    state = _state(liveSessions=[_span("s1", "reading", "user-2")])
    assert state.live_session is None
    joined = apply_message(state, _started("s1", "reading", "user-2", USER_ID))
    assert joined.live_session.member_ids == ("user-2", USER_ID)
    other_left = apply_message(joined, _started("s1", "reading", USER_ID))
    assert other_left.live_session.member_ids == (USER_ID,)
    user_left = apply_message(other_left, _started("s1", "reading", "user-2"))
    assert user_left.live_session is None


@pytest.mark.parametrize("left_first", [True, False])
def test_starting_another_span_moves_the_user_whichever_message_comes_first(
    left_first: bool,
) -> None:
    """A start is an implicit leave: the old span runs on for the others, the new one is the user's."""
    state = _state(liveSessions=[_span("s1", "reading", USER_ID, "user-2")])
    left, started = (
        _started("s1", "reading", "user-2"),
        _started("s2", "water", USER_ID),
    )
    for message in (left, started) if left_first else (started, left):
        state = apply_message(state, message)
    assert state.live_session.id == "s2"


def test_activity_lifecycle_and_unknown_tags() -> None:
    """Create, update and delete activities; ignore tags this client does not know."""
    state = _state()
    state = apply_message(
        state, {"_tag": "ActivityCreated", "activity": activity("run", "Run")}
    )
    state = apply_message(
        state,
        {"_tag": "ActivityUpdated", "activity": activity("run", "Running", "point")},
    )
    assert state.activity("run").name == "Running"
    assert state.activity("run").tracking_type == "point"
    state = apply_message(state, {"_tag": "ActivityDeleted", "activityId": "run"})
    assert state.activity("run") is None
    assert apply_message(state, {"_tag": "LabelCreated", "label": {}}) is state


def test_point_marks_accumulate_until_consumed() -> None:
    """Marks are carried on the state for the coordinator to turn into events."""
    state = apply_message(
        _state(),
        {
            "_tag": "PointMarked",
            "session": {
                "id": "m1",
                "activityId": "water",
                "memberIds": ["user-1"],
                "markedAt": "2026-09-24T10:00:00Z",
            },
        },
    )
    assert [mark.id for mark in state.marks] == ["m1"]


def test_only_marks_made_for_the_user_are_carried() -> None:
    """PointMarked comes for every member's marks; the user's are the ones reported, shared ones included."""
    state = _state()
    for mark_id, member_ids in (
        ("m1", ["user-2"]),
        ("m2", []),
        ("m3", ["user-2", USER_ID]),
    ):
        state = apply_message(
            state,
            {
                "_tag": "PointMarked",
                "session": {
                    "id": mark_id,
                    "activityId": "water",
                    "memberIds": member_ids,
                    "markedAt": "2026-09-24T10:00:00Z",
                },
            },
        )
    assert [mark.id for mark in state.marks] == ["m3"]


def test_schedule_triggers_accumulate_until_consumed() -> None:
    """Triggers are carried like marks, whatever their kind and behavior; a Snapshot has none."""
    state = _state()
    assert state.schedule_triggers == ()
    for trigger in (
        schedule_trigger("morning", "reading"),
        schedule_trigger("lunar", "water", kind="everyFullMoon", behavior="later"),
    ):
        state = apply_message(state, {"_tag": "ScheduleTriggered", "trigger": trigger})
    morning, lunar = state.schedule_triggers
    assert (morning.id, morning.schedule_id, morning.activity_id) == (
        "morning:2026-09-24",
        "morning",
        "reading",
    )
    assert (morning.kind, morning.behavior, morning.triggered_at) == (
        "recurring",
        "pin",
        "2026-09-24T09:00:00.000Z",
    )
    assert (lunar.kind, lunar.behavior) == ("everyFullMoon", "later")
