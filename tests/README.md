# Testing the Drift Beacon Home Assistant integration

The suite runs the integration inside a real Home Assistant instance using
[pytest-homeassistant-custom-component](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component),
against a fake Drift Beacon server (`conftest.py`) that speaks the real `/api/ws` JSON-RPC
protocol over a local WebSocket. Nothing talks to a real server.

## Running

From the repository root (the plugin version pins Home Assistant 2026.9.3 and needs Python 3.14):

```sh
uv run --no-project --python 3.14 \
  --with pytest-homeassistant-custom-component==0.13.366 \
  --with habluetooth==6.26.11 \
  --with jsonschema==4.25.1 \
  env PYTHONPATH=. pytest -q tests
```

`pyproject.toml` holds the pytest settings (`asyncio_mode = "auto"` is required by the
plugin). Add `-k <name>` to select tests, or a file path to run one module.

When the platform contract changes, copy the generated schema from
`core/packages/platform-contract/schema.json` to `custom_components/drift_beacon/platform_schema.json`.
Copy both JSON files in the adjacent `fixtures/` directory to `tests/custom_components/drift_beacon/platform-{valid,invalid}.json`. Check the semantic rules in `events.py` against the hub’s `semantics.ts` when these change.
The wire regression uses the same `hub-wire.json` capture as Stream Deck.

## Layout

| File | Covers |
| --- | --- |
| `conftest.py` | `FakeDriftBeacon` server (plugin commands, plugin controls and their values, schedule events only for subscribers that ask, answers that come late or never, every connection it accepts: TLS handshakes and connections with no request), config entry and setup fixtures (`make_entry` for more workspaces), `wait_for` |
| `test_models.py` | State reducer, a renamed workspace, marks and schedule triggers carried for the coordinator, colour parsing |
| `test_init.py` | Setup errors, the hub id check at setup (another hub, one that gives no id), hub ids learnt by old entries, the dashboard link, device model, hidden entities, unload, legacy entries, device deletion |
| `test_coordinator.py` | Events, focus, schedule events (once per occurrence, none from a reconnect), reconnect diffs, a reconnect to an address that now answers as another hub, grace period, malformed input, device rename/type change/removal, a renamed workspace (its device and the entry's title, while connected, from a reconnect's Snapshot and at setup; a title given in Home Assistant; a workspace named by its id) |
| `test_entities.py` | Switch, button and sensor state and actions, error propagation, write-on-change |
| `test_services.py` | Device-target resolution and rejection, per-service RPCs, multi-target failures |
| `test_plugin_services.py` | Plugin commands as actions: names, fields and selectors, registration from the first chunk, list changes, reconnects, calls, errors, several workspaces, stored lists |
| `test_plugin_control_kinds.py` | A plugin's toggle, range and trigger as a switch, a number and a button: each kind's parts in the catalogue and what is left out, a boolean never taken for a number, the entities and where they live, the value sent (true or false, a whole number for a field of them, nothing for a trigger), a range without a step, errors, unknown against unavailable, a value of another type, a control that leaves and returns on each platform, and one that changes kind: its old platform's registry entry removed, there and back, and at setup when the kind changed while Home Assistant was off |
| `test_plugin_controls.py` | Plugin controls as selects: parsing (unknown, empty and null kept apart; a malformed entry left out), unique labels, options and the current one, choosing an option (the value with its type, null for the null wording), errors, unavailable against unknown, writes only on change, a control that leaves and returns (across chunks, at once, with a removal that takes a while, around an unload, and one the user disabled), a new and a renamed control, nothing before the catalogue, reconnects, several workspaces, diagnostics |
| `test_config_flow.py` | User, zeroconf, reauth and reconfigure flows: the hub on this machine, a new hub confirmed then given a key, known hubs followed by every entry with no card, IPv4 over IPv6, protocols and announcements skipped, ignored hubs, no key sent to another hub, the order an address is asked in, one protocol at a time (http first at 9821, a discovered hub's port, the hub found on this machine and, on reconfigure, the port of an entry over http at a new host; https first elsewhere; https still asked at 9821 when http gets no answer, and once at the loopback address; a TLS failure reported when neither protocol answers, in either order, and http still asked after one; on reconfigure, the entry's own protocol at its address, then only the other, after a timeout too), counted at the fake hub as the TLS handshakes that reach it |
| `test_pinning.py` | The TLS key fingerprint against a known certificate and its renewal |
| `test_device_trigger.py` | Device triggers, diagnostics redaction |
| `test_blueprints.py` | Blueprint schemas; each blueprint run as a real automation |

The WebSocket reader runs outside Home Assistant's task tracking, so tests that wait on
pushed server messages use `wait_for(predicate)` instead of `hass.async_block_till_done()`.

## Style

```sh
uvx ruff check custom_components tests
uvx ruff format --check custom_components tests
```
