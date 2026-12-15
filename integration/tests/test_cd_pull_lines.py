"""Pull lines from `kubectl get pods` and `get events` recorded on K3s v1.33.5.

Namespace `sdi-recorded` placed four Deployments on `xycar`: `rec-pulled` pulled
pause 3.10, `rec-crash` pulled busybox and then restarted, `rec-absent` named an
absent digest, and `rec-present` started 45 s later on the pause image that
`rec-pulled` had already pulled.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sdi_pipeline_integration._cd_adapter import pull_lines

RECORDED = Path(__file__).parent / "data" / "cd-events"
SERVICES = ("rec-pulled", "rec-crash", "rec-absent", "rec-present", "rec-unplaced")


def _recorded(name: str) -> dict[str, Any]:
    return json.loads((RECORDED / f"{name}.json").read_text())


def _lines(events: dict[str, Any]) -> list[str]:
    return pull_lines(
        SERVICES,
        (RECORDED / "pods.json").read_bytes(),
        json.dumps(events).encode(),
    )


def test_cd_pull_lines_name_each_placements_first_pull() -> None:
    assert _lines(_recorded("events")) == [
        "rec-pulled: pulled in 144ms",
        "rec-crash: pulled in 178ms",
        "rec-absent: no pull event recorded",
        "rec-present: image already present",
        "rec-unplaced: no pull event recorded",
    ]


def test_cd_pull_lines_take_the_earliest_pulled_event_whatever_the_list_order() -> None:
    events = _recorded("events")
    events["items"].reverse()

    assert _lines(events)[1] == "rec-crash: pulled in 178ms"


@pytest.mark.parametrize(
    ("field", "value"),
    [("reason", "Pulling"), ("message", "Pulled image from a cache")],
)
def test_cd_pull_lines_match_the_pulled_reason_and_a_message_prefix(
    field: str, value: str
) -> None:
    events = _recorded("events")
    for item in events["items"]:
        if item["reason"] == "Pulled" and item["involvedObject"]["name"].startswith(
            "rec-pulled-"
        ):
            item[field] = value

    assert _lines(events)[0] == "rec-pulled: no pull event recorded"
