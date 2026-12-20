"""Stream handling: events, reconnects, availability and device maintenance."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.drift_beacon.const import (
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
    UNAVAILABLE_GRACE_PERIOD,
)

from .conftest import (
    NOW,
    USER_ID,
    WORKSPACE_ID,
    FakeDriftBeacon,
    activity,
    device_for,
    entity_id_for,
    live_action,
    live_session,
    make_entry,
    make_snapshot,
    schedule_trigger,
    session_event,
    snapshot_activity,
    wait_for,
)


def _device(hass: HomeAssistant, activity_id: str) -> dr.DeviceEntry | None:
    return device_for(hass, f"{WORKSPACE_ID}:activity:{activity_id}")


def _capture(hass: HomeAssistant) -> dict[str, list[Event]]:
    return {
        name: async_capture_events(hass, name)
        for name in (
            EVENT_SESSION_JOINED,
            EVENT_SESSION_LEFT,
            EVENT_SESSION_REMOVED,
            EVENT_SESSION_STARTED,
            EVENT_SESSION_STOPPED,
            EVENT_ACTIVITY_PINNED,
            EVENT_ACTIVITY_UNPINNED,
            EVENT_ACTIVITY_MARKED,
            EVENT_SCHEDULE_TRIGGERED,
            EVENT_FOCUS_ACTION,
        )
    }


@pytest.fixture
def events(hass: HomeAssistant) -> dict[str, list[Event]]:
    """Captured Drift Beacon bus events, registered before setup."""
    return _capture(hass)


async def test_real_hub_stream(hass, server, events):
    """Replay the integration-handler-wire.test.ts capture shared with the desktop clients."""
    path = Path(__file__).with_name("hub-wire.json")
    snapshot, *messages = json.loads(await hass.async_add_executor_job(path.read_text))
    server.snapshot = snapshot
    entry = make_entry(server, workspace_id=snapshot["workspaceId"])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await server.push(*messages)
    await wait_for(lambda: len(events[EVENT_ACTIVITY_MARKED]) == 1)
    assert events[EVENT_ACTIVITY_MARKED][0].data["activity_name"] == "Water"
    assert not events[EVENT_SESSION_STARTED] and not events[EVENT_SESSION_STOPPED]
    assert not events[EVENT_FOCUS_ACTION]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_pause_and_pin_promotion_have_one_target_each(
    events, setup_integration, server
):
    def pin(activity_id):
        return {
            "activity": snapshot_activity(activity_id),
            "placedBy": USER_ID,
            "pinnedAt": NOW,
        }

    await server.push(
        {"_tag": "LiveSessionUpserted", "session": live_session("s1", "reading")},
        live_action(
            session_event("ended", reason="stopped", endedAt=NOW),
            {
                "kind": "board.pin_changed",
                "data": {"previous": None, "current": pin("reading")},
            },
            cause="session.pause",
        ),
        {"_tag": "LiveSessionRemoved", "sessionId": "s1", "activityId": "reading"},
        live_action(
            {
                "kind": "board.pin_changed",
                "data": {"previous": pin("reading"), "current": pin("water")},
            },
            cause="board.unpin",
            action_id="promotion",
        ),
    )
    await wait_for(lambda: len(events[EVENT_FOCUS_ACTION]) == 2)
    assert [
        (e.data["state"], e.data["activity_id"]) for e in events[EVENT_FOCUS_ACTION]
    ] == [("pinned", "reading"), ("pinned", "water")]


async def test_action_needs_readiness_for_this_workspace(
    events, setup_integration, server
):
    valid = live_action(session_event())
    foreign = live_action(session_event(), action_id="other")
    foreign["action"]["workspaceId"] = "other"
    await server.push(
        {"_tag": "Snapshot", **make_snapshot()},
        live_action(session_event(), action_id="early"),
        {"_tag": "SubscriptionReady"},
        foreign,
        valid,
    )
    await wait_for(lambda: len(events[EVENT_SESSION_STARTED]) == 1)
    assert events[EVENT_SESSION_STARTED][0].data["action_id"] == "action"


async def test_state_never_fires_automations(
    hass: HomeAssistant, events, setup_integration, server
) -> None:
    coordinator = setup_integration.runtime_data
    await server.push(
        {"_tag": "LiveSessionUpserted", "session": live_session("s1", "reading")},
        {
            "_tag": "ActivityUpdated",
            "activity": activity("reading", "Read", color="#ffffff"),
        },
        {
            "_tag": "CurrentPin",
            "pinnedActivity": {
                "activityId": "water",
                "pinnedAt": NOW,
                "placedBy": USER_ID,
            },
        },
    )
    await wait_for(lambda: coordinator.data.pinned is not None)
    assert coordinator.data.focus == "live"
    await server.push(
        {"_tag": "LiveSessionRemoved", "sessionId": "s1", "activityId": "reading"}
    )
    await wait_for(lambda: coordinator.data.focus == "pinned")
    server.snapshot["liveSessions"] = [live_session("s9", "reading")]
    await server.disconnect()
    await wait_for(lambda: coordinator.data.live_session is not None)
    assert server.connections == 2
    assert hass.states.get("switch.reading_session").state == "on"
    assert not any(events.values())


async def test_switch_has_one_destination_and_uses_snapshots(
    hass, events, setup_integration, server
):
    await server.push(
        live_action(
            session_event(
                "ended", endedAt=NOW, reason="switched", switchedToSessionId="s2"
            ),
            session_event("started", "s2", "run"),
        )
    )
    await wait_for(lambda: len(events[EVENT_FOCUS_ACTION]) == 1)
    assert events[EVENT_SESSION_STOPPED][0].data["event_id"] == "action-0"
    assert events[EVENT_SESSION_STARTED][0].data["event_id"] == "action-1"
    assert (
        events[EVENT_SESSION_STOPPED][0].data["activity_device_id"]
        == _device(hass, "reading").id
    )
    focus = events[EVENT_FOCUS_ACTION][0].data
    assert (focus["state"], focus["activity_name"], focus["color"]) == (
        "live",
        "Run",
        [51, 102, 153],
    )
    assert focus["action_id"] == "action"
    assert setup_integration.runtime_data.data.focus == "idle"


async def test_membership_is_distinct_from_session_lifetime(
    events, setup_integration, server
):
    await server.push(
        live_action(session_event(user="other"), action_id="other"),
        live_action(
            session_event("member_joined", memberId=USER_ID, joinedAt=NOW),
            action_id="join",
            cause="session.join",
        ),
        live_action(
            session_event("member_left", memberId=USER_ID, leftAt=NOW, reason="left"),
            action_id="leave",
            cause="session.leave",
        ),
        live_action(
            session_event("removed", removedAt=NOW, reason="discarded"),
            action_id="discard",
            cause="session.discard",
        ),
    )
    await wait_for(lambda: len(events[EVENT_SESSION_REMOVED]) == 1)
    assert not events[EVENT_SESSION_STARTED] and not events[EVENT_SESSION_STOPPED]
    assert len(events[EVENT_SESSION_JOINED]) == len(events[EVENT_SESSION_LEFT]) == 1
    assert [e.data["state"] for e in events[EVENT_FOCUS_ACTION]] == [
        "live",
        "idle",
        "idle",
    ]


async def test_no_intermediate_idle_or_disruption_of_new_session(
    events, setup_integration, server
):
    await server.push(
        live_action(
            session_event(
                "ended", endedAt=NOW, reason="switched", switchedToSessionId=None
            )
        ),
        {"_tag": "LiveSessionUpserted", "session": live_session("new", "reading")},
        live_action(
            session_event("ended", endedAt=NOW, reason="stopped"), action_id="stale"
        ),
    )
    await wait_for(lambda: len(events[EVENT_SESSION_STOPPED]) == 2)
    assert not events[EVENT_FOCUS_ACTION]


async def test_marks_and_schedules_are_scoped_and_deduplicated(
    events, setup_integration, server
):
    mark = live_action(
        session_event("marked", activity_id="water"), cause="session.mark"
    )
    await server.push(
        live_action(session_event("marked", user="other"), action_id="other"),
        live_action(
            schedule_trigger("private", "reading", recipientIds=["other"]),
            action_id="foreign",
            cause="schedule.fire",
        ),
        mark,
        mark,
        live_action(
            schedule_trigger("mine", "water", behavior="queue_back"),
            action_id="queue",
            cause="schedule.fire",
        ),
    )
    await wait_for(lambda: len(events[EVENT_SCHEDULE_TRIGGERED]) == 1)
    assert events[EVENT_SCHEDULE_TRIGGERED][0].data["schedule_id"] == "mine"
    assert len(events[EVENT_ACTIVITY_MARKED]) == 1
    assert not events[EVENT_FOCUS_ACTION]


async def test_pin_and_schedule_at_readiness_and_reconnect(hass, server, events):
    def pin(activity_id):
        return {
            "activity": snapshot_activity(activity_id),
            "placedBy": None,
            "pinnedAt": NOW,
        }

    server.after_snapshot = [
        live_action(
            {
                "kind": "board.pin_changed",
                "data": {"previous": pin("water"), "current": pin("reading")},
            },
            schedule_trigger("morning", "reading"),
            cause="schedule.fire",
        )
    ]
    entry = make_entry(server)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await wait_for(lambda: len(events[EVENT_SCHEDULE_TRIGGERED]) == 1)
    assert events[EVENT_ACTIVITY_UNPINNED][0].data["activity_id"] == "water"
    assert events[EVENT_ACTIVITY_PINNED][0].data["activity_id"] == "reading"
    assert events[EVENT_FOCUS_ACTION][0].data["state"] == "pinned"
    server.snapshot["workspaceName"] = "Reconnected"
    await server.disconnect()
    await wait_for(lambda: entry.runtime_data.data.workspace_name == "Reconnected")
    assert len(events[EVENT_SCHEDULE_TRIGGERED]) == 1
    await hass.config_entries.async_unload(entry.entry_id)


async def test_new_device_and_live_action_in_same_chunk(
    hass, events, setup_integration, server
):
    await server.push(
        {"_tag": "ActivityCreated", "activity": activity("run", "Run")},
        live_action(session_event(activity_id="run")),
    )
    await wait_for(lambda: len(events[EVENT_SESSION_STARTED]) == 1)
    assert (
        events[EVENT_SESSION_STARTED][0].data["activity_device_id"]
        == _device(hass, "run").id
    )


@pytest.mark.parametrize(
    ("activity_id", "at"), [("gone", NOW), ("water", "2026-09-24T11:00:00.000Z")]
)
async def test_delayed_stop_does_not_use_ambiguous_pin(
    activity_id, at, events, setup_integration, server
):
    await server.push(
        {
            "_tag": "CurrentPin",
            "pinnedActivity": {
                "activityId": activity_id,
                "pinnedAt": at,
                "placedBy": USER_ID,
            },
        },
        live_action(
            session_event("ended", reason="stopped", endedAt=NOW), cause="session.stop"
        ),
    )
    await wait_for(lambda: len(events[EVENT_SESSION_STOPPED]) == 1)
    assert not events[EVENT_FOCUS_ACTION]


async def test_malformed_action_is_atomic_and_does_not_poison_following_action(
    events, setup_integration, server
):
    bad = live_action(
        session_event(),
        schedule_trigger("morning", "reading", scheduleId=[], recipientIds=["other"]),
    )
    mismatch = live_action(schedule_trigger("morning", "reading"), cause="session.mark")
    await server.push(bad, mismatch, live_action(session_event("marked", activity_id="water")))
    await wait_for(lambda: len(events[EVENT_ACTIVITY_MARKED]) == 1)
    assert not events[EVENT_SESSION_STARTED]
    assert not events[EVENT_SCHEDULE_TRIGGERED]
    assert not events[EVENT_FOCUS_ACTION]
    assert server.connections == 1


async def test_a_reconnect_to_an_address_that_now_answers_as_another_hub(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The key isn't sent: the entry is set up again, so it shows as not ready, and says why."""
    server.hub_id = "another-hub"
    handshakes = server.handshakes
    await server.disconnect()
    await wait_for(lambda: setup_integration.state is ConfigEntryState.SETUP_RETRY, 5)
    await hass.async_block_till_done()
    assert server.handshakes == handshakes
    said = "now answers as another Drift Beacon hub (another-hub)"
    assert said in (setup_integration.reason or "")
    # Once, not again by the setup that follows.
    warnings = [
        r for r in caplog.records if r.levelname == "WARNING" and said in r.getMessage()
    ]
    assert len(warnings) == 1
    assert hass.states.get("switch.reading_pin").state == "unavailable"


async def test_short_disconnects_do_not_flap_entities(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Entities stay available through the grace period and go unavailable after it."""
    server.handshake_status = 503
    await server.disconnect()
    # A refused reconnect proves the client noticed the drop and started its grace period.
    await wait_for(lambda: server.handshakes >= 2)
    await hass.async_block_till_done()
    assert hass.states.get("switch.reading_pin").state == "off"

    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=UNAVAILABLE_GRACE_PERIOD + 1)
    )
    await hass.async_block_till_done()
    assert hass.states.get("switch.reading_pin").state == "unavailable"

    server.handshake_status = None
    await wait_for(lambda: hass.states.get("switch.reading_pin").state == "off", 5)


async def test_malformed_message_is_skipped_without_reconnecting(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """One bad message must not cost the connection or the rest of its chunk."""
    await server.push(
        {"_tag": "LiveSessionUpserted", "session": {"id": "broken"}},
        {"_tag": "LiveSessionUpserted", "session": live_session("s1", "reading")},
    )
    await wait_for(lambda: hass.states.get("switch.reading_session").state == "on")
    assert server.connections == 1


async def test_garbage_frames_are_ignored(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Non-JSON frames and unsolicited errors are logged and skipped."""
    await server.send_raw("not json")
    await server.send_raw('{"jsonrpc":"2.0","id":-32603,"error":{"_tag":"Defect"}}')
    await server.push(
        {"_tag": "LiveSessionUpserted", "session": live_session("s1", "reading")}
    )
    await wait_for(lambda: hass.states.get("switch.reading_session").state == "on")
    assert server.connections == 1


async def test_server_ending_the_stream_triggers_a_reconnect(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """A subscription Exit is treated as a lost connection, not silently ignored."""
    await server.end_stream()
    await wait_for(lambda: server.connections == 2)


async def test_rename_and_type_change_update_the_device(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Renames follow the activity unless the user named the device; types swap entities."""
    registry = dr.async_get(hass)
    water = _device(hass, "water")
    registry.async_update_device(water.id, name_by_user="Hydration")

    await server.push(
        {"_tag": "ActivityUpdated", "activity": activity("reading", "Books")},
        {"_tag": "ActivityUpdated", "activity": activity("water", "Drink")},
    )
    await wait_for(lambda: _device(hass, "reading").name == "Books")
    assert _device(hass, "water").name == "Drink"
    assert _device(hass, "water").name_by_user == "Hydration"
    assert _device(hass, "water").model_id == "span"

    session_uid = f"{WORKSPACE_ID}:water:session"
    await wait_for(lambda: entity_id_for(hass, "switch", session_uid) is not None)
    assert entity_id_for(hass, "button", f"{WORKSPACE_ID}:water:mark") is None
    # New entities take the user's device name.
    session = er.async_get(hass).async_get(entity_id_for(hass, "switch", session_uid))
    assert session.entity_id == "switch.hydration_session"
    assert session.hidden_by is not None


def _renamed(name: str, workspace_id: str = WORKSPACE_ID) -> dict[str, Any]:
    return {
        "_tag": "WorkspaceUpdated",
        "workspaceId": workspace_id,
        "workspaceName": name,
    }


async def test_a_renamed_workspace_renames_its_device_and_the_entry_at_once(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """The names follow the workspace while connected; what automations refer to stays."""
    workspace = device_for(hass, WORKSPACE_ID)
    user_sensor = entity_id_for(hass, "sensor", f"{WORKSPACE_ID}:connected_user")
    assert (workspace.name, setup_integration.title) == ("Home", "Home")
    assert user_sensor is not None
    coordinator = setup_integration.runtime_data

    await server.push(_renamed("Local Test Space"))
    await wait_for(lambda: setup_integration.title == "Local Test Space")
    renamed = device_for(hass, WORKSPACE_ID)
    assert renamed.name == "Local Test Space"
    assert renamed.id == workspace.id
    assert (
        entity_id_for(hass, "sensor", f"{WORKSPACE_ID}:connected_user") == user_sensor
    )
    assert coordinator.data.workspace_name == "Local Test Space"
    # No reload, and no new connection: the entry only got a title.
    assert setup_integration.runtime_data is coordinator
    assert server.connections == 1

    # Another workspace's rename is not this entry's.
    await server.push(
        _renamed("Office", "ws-other"),
        {"_tag": "ActivityUpdated", "activity": activity("reading", "Books")},
    )
    await wait_for(
        lambda: device_for(hass, f"{WORKSPACE_ID}:activity:reading").name == "Books"
    )
    assert setup_integration.title == "Local Test Space"


async def test_a_workspace_renamed_while_disconnected_is_renamed_by_the_snapshot(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """A reconnect's Snapshot carries the name, from a server of any age."""
    server.snapshot = make_snapshot(workspaceName="Local Test Space")
    await server.disconnect()
    await wait_for(lambda: setup_integration.title == "Local Test Space")
    assert device_for(hass, WORKSPACE_ID).name == "Local Test Space"


async def test_an_entry_titled_before_a_rename_takes_the_name_at_setup(
    hass: HomeAssistant,
    server: FakeDriftBeacon,
) -> None:
    """An entry added as "My Workspace" is renamed by its first Snapshot."""
    entry = make_entry(server, title="My Workspace")
    entry.add_to_hass(hass)
    server.snapshot = make_snapshot(workspaceName="Local Test Space")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.title == "Local Test Space"
    assert device_for(hass, WORKSPACE_ID).name == "Local Test Space"
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_title_given_in_home_assistant_stays_until_the_workspace_is_renamed(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """An update of anything else leaves the user's title; a rename or a Snapshot replaces it."""
    hass.config_entries.async_update_entry(setup_integration, title="Kitchen tablet")
    await server.push(
        {"_tag": "ActivityUpdated", "activity": activity("reading", "Books")}
    )
    await wait_for(
        lambda: device_for(hass, f"{WORKSPACE_ID}:activity:reading").name == "Books"
    )
    assert setup_integration.title == "Kitchen tablet"

    await server.push(_renamed("Local Test Space"))
    await wait_for(lambda: setup_integration.title == "Local Test Space")


async def test_a_workspace_the_server_names_by_its_id_keeps_the_entry_title(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """A server that knows no name sends the id in its place: that is no title."""
    server.snapshot = make_snapshot(workspaceName=WORKSPACE_ID)
    await server.disconnect()
    await wait_for(
        lambda: setup_integration.runtime_data.data.workspace_name == WORKSPACE_ID
    )
    assert setup_integration.title == "Home"


async def test_deleted_activity_loses_its_device_and_gets_it_back(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Archive removes the device; unarchive restores the same id, keeping automations valid."""
    reading_id = _device(hass, "reading").id
    await server.push({"_tag": "ActivityDeleted", "activityId": "reading"})
    await wait_for(lambda: _device(hass, "reading") is None)
    assert er.async_get(hass).async_get("switch.reading_session") is None

    await server.push(
        {"_tag": "ActivityCreated", "activity": activity("reading", "Reading")}
    )
    await wait_for(lambda: _device(hass, "reading") is not None)
    assert _device(hass, "reading").id == reading_id
    await wait_for(lambda: hass.states.get("switch.reading_session") is not None)


async def test_snapshot_removes_devices_of_activities_gone_while_offline(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Reconciling against each snapshot catches deletions missed while disconnected."""
    server.snapshot["activities"] = [activity("reading", "Reading")]
    await server.disconnect()
    await wait_for(lambda: _device(hass, "water") is None)
    assert _device(hass, "reading") is not None
