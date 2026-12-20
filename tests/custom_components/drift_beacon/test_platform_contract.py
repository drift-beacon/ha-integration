"""Same synthetic action fixtures as the hub and Stream Deck."""

import json
from pathlib import Path

import pytest

from custom_components.drift_beacon.events import validate_action


def examples(group):
    return json.loads(Path(__file__).with_name(f"platform-{group}.json").read_text())


@pytest.mark.parametrize(
    "message", examples("valid").values(), ids=examples("valid").keys()
)
def test_valid(message):
    validate_action(message)


@pytest.mark.parametrize(
    "message", examples("invalid").values(), ids=examples("invalid").keys()
)
def test_invalid(message):
    with pytest.raises(ValueError):
        validate_action(message)
