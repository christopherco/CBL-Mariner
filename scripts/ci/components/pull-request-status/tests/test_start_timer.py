# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check when another call follows. Two workflows that start each other must never do that without a pause."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import start_timer

if TYPE_CHECKING:
    from samples import FakeGitHub

WORKFLOW = f"repos/owner/fork/actions/workflows/{start_timer.TIMER}.yml"
STARTED = [(f"{WORKFLOW}/dispatches", {"ref": "main", "return_run_details": True})]


def _rules(*minutes: int) -> dict[str, Any]:
    """Describe an environment like GitHub, with a wait timer or without."""
    timers = [{"type": "wait_timer", "wait_timer": each} for each in minutes]
    return {"protection_rules": [*timers, {"type": "branch_policy"}]}


def _start(fake: FakeGitHub, environment: dict[str, Any] | None, *timers: tuple[float, str | None]) -> list[Any]:
    """Call this once, and return what it has started. Each earlier timer has an age in minutes and a conclusion."""
    if environment:
        fake.answers[f"repos/owner/fork/environments/{start_timer.TIMER}"] = environment
    runs = []
    for age, conclusion in timers:
        created = f"{datetime.now(UTC) - timedelta(minutes=age):%Y-%m-%dT%H:%M:%SZ}"
        runs.append({"html_url": "https://example.org/earlier", "created_at": created, "conclusion": conclusion})
    fake.answers[f"{WORKFLOW}/runs"] = {"workflow_runs": runs}
    fake.answers[f"{WORKFLOW}/dispatches"] = {"html_url": "https://example.org/new"}
    start_timer.main()
    return fake.changes


@pytest.mark.parametrize("environment", [None, _rules(), _rules(9)])
def test_nothing_starts_again_without_a_pause(fake: FakeGitHub, environment: dict[str, Any] | None) -> None:
    """Start nothing if the environment does not exist, has no wait timer, or a very short one."""
    assert _start(fake, environment) == []


@pytest.mark.parametrize(
    "timers",
    [
        [],
        # It has started this call, and may still have to end.
        [(30.5, None)],
        [(30.5, "success")],
        # It could not start the next call, or somebody has canceled it.
        [(32, "failure")],
        [(1, "cancelled")],
        # The owner did not want to wait.
        [(1, "success"), (32, "success")],
        # Until now, the wait timer was shorter.
        [(10.5, "success"), (21, "success")],
    ],
)
def test_timer_starts_if_none_is_waiting(fake: FakeGitHub, timers: list[tuple[float, str | None]]) -> None:
    """Go on, also after a break."""
    assert _start(fake, _rules(30), *timers) == STARTED


def test_only_one_timer_waits(fake: FakeGitHub) -> None:
    """Start no second one, however many calls there are in between."""
    assert _start(fake, _rules(30), (1, "cancelled"), (29, None)) == []


def test_timers_that_do_not_wait_come_to_an_end(fake: FakeGitHub) -> None:
    """Stop if GitHub does not make them wait, whatever it says about the environment."""
    assert _start(fake, _rules(30), (1, "success"), (2, "success")) == []


def test_trial_does_not_start_again(fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave a call from another branch alone."""
    monkeypatch.setenv("GITHUB_REF_NAME", "feature")
    assert _start(fake, _rules(30)) == []
