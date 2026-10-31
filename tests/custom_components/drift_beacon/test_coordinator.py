"""Stream handling: events, reconnects, availability and device maintenance."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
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
    EVENT_FOCUS_CHANGED,
    EVENT_SCHEDULE_TRIGGERED,
    EVENT_SESSION_STARTED,
    EVENT_SESSION_STOPPED,
    UNAVAILABLE_GRACE_PERIOD,
)

from .conftest import (
    WORKSPACE_ID,
    FakeDriftBeacon,
    activity,
    device_for,
    entity_id_for,
    live_session,
    make_entry,
    make_snapshot,
    schedule_trigger,
    wait_for,
)


def _device(hass: HomeAssistant, activity_id: str) -> dr.DeviceEntry | None:
    return device_for(hass, f"{WORKSPACE_ID}:activity:{activity_id}")


def _capture(hass: HomeAssistant) -> dict[str, list[Event]]:
    return {
        name: async_capture_events(hass, name)
        for name in (
            EVENT_SESSION_STARTED,
            EVENT_SESSION_STOPPED,
            EVENT_ACTIVITY_PINNED,
            EVENT_ACTIVITY_UNPINNED,
            EVENT_ACTIVITY_MARKED,
            EVENT_SCHEDULE_TRIGGERED,
            EVENT_FOCUS_CHANGED,
        )
    }


def _data(events: list[Event]) -> list[dict[str, Any]]:
    return [event.data for event in events]


def _triggered(schedule_id: str, activity_id: str, **overrides: Any) -> dict[str, Any]:
    return {
        "_tag": "ScheduleTriggered",
        "trigger": schedule_trigger(schedule_id, activity_id, **overrides),
    }


def _occurrences(events: dict[str, list[Event]]) -> list[str]:
    return [e["occurrence_id"] for e in _data(events[EVENT_SCHEDULE_TRIGGERED])]


@pytest.fixture
def events(hass: HomeAssistant) -> dict[str, list[Event]]:
    """Captured Drift Beacon bus events, registered before setup."""
    return _capture(hass)


async def test_initial_focus_is_announced_once_after_start(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
) -> None:
    """Lights resync on startup: one focus event, flagged initial, and no transitions."""
    assert _data(events[EVENT_FOCUS_CHANGED]) == [
        {
            "workspace_id": WORKSPACE_ID,
            "workspace_device_id": device_for(hass, WORKSPACE_ID).id,
            "activity_id": None,
            "activity_device_id": None,
            "activity_name": None,
            "color": None,
            "state": "idle",
            "previous_state": None,
            "previous_activity_id": None,
            "initial": True,
        }
    ]
    assert not events[EVENT_SESSION_STARTED]


async def test_switching_activity_is_one_focus_change(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Ended+Started in one chunk: stop and start events, but a single live→live focus."""
    await server.push(
        {"_tag": "SessionStarted", "session": live_session("s1", "reading")}
    )
    await wait_for(lambda: len(events[EVENT_FOCUS_CHANGED]) == 2)
    await server.push(
        {
            "_tag": "ActivityCreated",
            "activity": activity("run", "Run", color="#ff0000"),
        },
    )
    await wait_for(lambda: _device(hass, "run") is not None)
    await server.push(
        {"_tag": "SessionEnded", "sessionId": "s1", "activityId": "reading"},
        {"_tag": "SessionStarted", "session": live_session("s2", "run")},
    )
    await wait_for(lambda: len(events[EVENT_FOCUS_CHANGED]) == 3)

    focus = events[EVENT_FOCUS_CHANGED][-1].data
    assert focus["state"] == "live"
    assert focus["previous_state"] == "live"
    assert focus["previous_activity_id"] == "reading"
    assert focus["activity_id"] == "run"
    assert focus["activity_device_id"] == _device(hass, "run").id
    assert focus["color"] == [255, 0, 0]
    assert focus["initial"] is False
    assert [e["session_id"] for e in _data(events[EVENT_SESSION_STOPPED])] == ["s1"]
    assert [e["session_id"] for e in _data(events[EVENT_SESSION_STARTED])] == [
        "s1",
        "s2",
    ]
    assert hass.states.get("switch.reading_session").state == "off"


async def test_pin_and_mark_events(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Pins report both sides of a change; marks come from PointMarked."""
    pinned = {
        "activityId": "reading",
        "pinnedAt": "2026-09-24T09:00:00Z",
        "placedBy": "user-1",
    }
    await server.push({"_tag": "PinnedActivityChanged", "pinnedActivity": pinned})
    await server.push(
        {
            "_tag": "PinnedActivityChanged",
            "pinnedActivity": {
                "activityId": "water",
                "pinnedAt": "2026-09-24T09:01:00Z",
                "placedBy": None,
            },
        },
        {
            "_tag": "PointMarked",
            "session": {
                "id": "m1",
                "activityId": "water",
                "memberIds": ["user-1"],
                "markedAt": "2026-09-24T09:02:00Z",
            },
        },
    )
    await wait_for(lambda: len(events[EVENT_ACTIVITY_MARKED]) == 1)

    assert [
        (e["activity_id"], e["placed_by"]) for e in _data(events[EVENT_ACTIVITY_PINNED])
    ] == [("reading", "user-1"), ("water", None)]
    assert [e["activity_id"] for e in _data(events[EVENT_ACTIVITY_UNPINNED])] == [
        "reading"
    ]
    mark = events[EVENT_ACTIVITY_MARKED][0].data
    assert mark["activity_name"] == "Water"
    assert mark["activity_device_id"] == _device(hass, "water").id
    assert [e["state"] for e in _data(events[EVENT_FOCUS_CHANGED])] == [
        "idle",
        "pinned",
        "pinned",
    ]
    assert hass.states.get("switch.water_pin").state == "on"
    assert hass.states.get("switch.reading_pin").state == "off"


async def test_deleting_a_live_activity_still_names_its_device(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Events fire before the device is removed, so device triggers still match."""
    await server.push(
        {"_tag": "SessionStarted", "session": live_session("s1", "reading")}
    )
    await wait_for(lambda: len(events[EVENT_SESSION_STARTED]) == 1)
    device_id = _device(hass, "reading").id
    await server.push(
        {"_tag": "SessionEnded", "sessionId": "s1", "activityId": "reading"},
        {"_tag": "ActivityDeleted", "activityId": "reading"},
    )
    await wait_for(lambda: len(events[EVENT_SESSION_STOPPED]) == 1)
    stopped = events[EVENT_SESSION_STOPPED][0].data
    assert stopped["activity_device_id"] == device_id
    assert stopped["activity_name"] == "Reading"
    assert _device(hass, "reading") is None


async def test_recolouring_the_focused_activity_updates_focus(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Lights follow a colour change of whatever is live."""
    await server.push(
        {"_tag": "SessionStarted", "session": live_session("s1", "reading")}
    )
    await server.push(
        {
            "_tag": "ActivityUpdated",
            "activity": activity("reading", "Reading", color="#00ff00"),
        }
    )
    await wait_for(lambda: len(events[EVENT_FOCUS_CHANGED]) == 3)
    assert events[EVENT_FOCUS_CHANGED][-1].data["color"] == [0, 255, 0]


async def test_reconnect_delivers_what_changed_while_disconnected(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """The new snapshot is diffed against the last state, so missed transitions still fire."""
    server.snapshot["liveSessions"] = [live_session("s9", "reading")]
    await server.disconnect()
    await wait_for(lambda: len(events[EVENT_SESSION_STARTED]) == 1)
    assert server.connections == 2
    assert events[EVENT_FOCUS_CHANGED][-1].data["state"] == "live"
    assert hass.states.get("switch.reading_session").state == "on"


async def test_a_schedule_is_announced_after_what_it_did(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """The trigger follows the pin it made: its event comes last and finds the pin in place."""
    fired: list[tuple[str, str]] = []

    @callback
    def record(event: Event) -> None:
        fired.append((event.event_type, hass.states.get("switch.reading_pin").state))

    for name in (EVENT_ACTIVITY_PINNED, EVENT_FOCUS_CHANGED, EVENT_SCHEDULE_TRIGGERED):
        hass.bus.async_listen(name, record)
    await server.push(
        {
            "_tag": "PinnedActivityChanged",
            "pinnedActivity": {
                "activityId": "reading",
                "pinnedAt": "2026-09-24T09:00:00Z",
                "placedBy": None,
            },
        },
        _triggered("morning", "reading"),
    )
    await wait_for(lambda: len(events[EVENT_SCHEDULE_TRIGGERED]) == 1)

    assert _data(events[EVENT_SCHEDULE_TRIGGERED]) == [
        {
            "workspace_id": WORKSPACE_ID,
            "workspace_device_id": device_for(hass, WORKSPACE_ID).id,
            "activity_id": "reading",
            "activity_device_id": _device(hass, "reading").id,
            "activity_name": "Reading",
            "color": [51, 102, 153],
            "schedule_id": "morning",
            "occurrence_id": "morning:2026-09-24",
            "kind": "recurring",
            "behavior": "pin",
            "triggered_at": "2026-09-24T09:00:00.000Z",
        }
    ]
    assert fired == [
        (EVENT_ACTIVITY_PINNED, "on"),
        (EVENT_FOCUS_CHANGED, "on"),
        (EVENT_SCHEDULE_TRIGGERED, "on"),
    ]


async def test_each_schedule_occurrence_is_announced_once(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """One event per message; an occurrence the server repeats, at once or later, is ignored."""
    morning = _triggered("morning", "reading")
    await server.push(
        morning, _triggered("hydrate", "water", behavior="queueBack"), morning
    )
    await server.push(morning)
    await server.push(_triggered("morning", "reading", id="morning:2026-09-25"))
    await wait_for(lambda: "morning:2026-09-25" in _occurrences(events))

    assert _occurrences(events) == [
        "morning:2026-09-24",
        "hydrate:2026-09-24",
        "morning:2026-09-25",
    ]
    # Triggers are handed to the bus, not kept: the state the next chunk starts from has none.
    assert setup_integration.runtime_data.data.schedule_triggers == ()


async def test_a_reconnect_announces_no_schedule(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """A Snapshot shows the pin a schedule made while disconnected, never that it fired."""
    await server.push(_triggered("morning", "reading"))
    await wait_for(lambda: len(events[EVENT_SCHEDULE_TRIGGERED]) == 1)

    server.snapshot["pinnedActivity"] = {
        "activityId": "water",
        "pinnedAt": "2026-09-24T12:00:00Z",
        "placedBy": None,
    }
    await server.disconnect()
    await wait_for(lambda: len(events[EVENT_ACTIVITY_PINNED]) == 1)
    assert server.connections == 2
    assert events[EVENT_ACTIVITY_PINNED][0].data["activity_id"] == "water"
    assert _occurrences(events) == ["morning:2026-09-24"]


async def test_a_schedule_firing_as_the_client_subscribes_is_announced(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Behind the Snapshot in its chunk, a trigger is still a message of its own."""
    server.after_snapshot = [_triggered("morning", "reading")]
    await server.disconnect()
    await wait_for(lambda: len(events[EVENT_SCHEDULE_TRIGGERED]) == 1)
    assert server.connections == 2
    trigger = events[EVENT_SCHEDULE_TRIGGERED][0].data
    assert trigger["occurrence_id"] == "morning:2026-09-24"
    assert trigger["activity_device_id"] == _device(hass, "reading").id


async def test_a_schedule_of_an_activity_deleted_with_it_still_names_its_device(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """Like the other events, it fires before the device is removed, named from the older state."""
    device_id = _device(hass, "reading").id
    await server.push(
        _triggered("morning", "reading"),
        {"_tag": "ActivityDeleted", "activityId": "reading"},
    )
    await wait_for(lambda: len(events[EVENT_SCHEDULE_TRIGGERED]) == 1)
    trigger = events[EVENT_SCHEDULE_TRIGGERED][0].data
    assert trigger["activity_device_id"] == device_id
    assert trigger["activity_name"] == "Reading"
    assert _device(hass, "reading") is None


async def test_schedule_kinds_and_behaviors_this_client_does_not_know_are_passed_on(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """The server can add values: they reach automations as sent, and nothing is dropped."""
    await server.push(
        _triggered("lunar", "water", kind="everyFullMoon", behavior="later")
    )
    await wait_for(lambda: len(events[EVENT_SCHEDULE_TRIGGERED]) == 1)
    trigger = events[EVENT_SCHEDULE_TRIGGERED][0].data
    assert (trigger["kind"], trigger["behavior"]) == ("everyFullMoon", "later")
    assert trigger["activity_name"] == "Water"


async def test_a_malformed_schedule_trigger_costs_only_itself(
    hass: HomeAssistant,
    events: dict[str, list[Event]],
    setup_integration: MockConfigEntry,
    server: FakeDriftBeacon,
) -> None:
    """A trigger without its fields, or with one of the wrong type, is skipped.

    The connection and the triggers after it are kept, and the bad one isn't remembered as
    announced: the same occurrence sent properly later is still announced.
    """
    wrong_type = _triggered("evening", "reading")
    wrong_type["trigger"] = {**wrong_type["trigger"], "activityId": ["reading"]}
    await server.push(
        {"_tag": "ScheduleTriggered", "trigger": {"id": "broken"}},
        {"_tag": "ScheduleTriggered"},
        wrong_type,
        _triggered("morning", "reading"),
    )
    await wait_for(lambda: len(events[EVENT_SCHEDULE_TRIGGERED]) == 1)
    assert _occurrences(events) == ["morning:2026-09-24"]
    assert server.connections == 1

    await server.push(_triggered("evening", "reading"))
    await wait_for(lambda: len(events[EVENT_SCHEDULE_TRIGGERED]) == 2)
    assert _occurrences(events) == ["morning:2026-09-24", "evening:2026-09-24"]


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
        {"_tag": "SessionStarted", "session": {"id": "broken"}},
        {"_tag": "SessionStarted", "session": live_session("s1", "reading")},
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
        {"_tag": "SessionStarted", "session": live_session("s1", "reading")}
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
