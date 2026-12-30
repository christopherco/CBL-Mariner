# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check which results a new run waits for."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import wait
from data import Data
from samples import make_record

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from samples import FakeGitHub

NAME = "microsoft/azurelinux"
BRANCH = "pull-request-data"
LIST = "repos/owner/fork/actions/workflows/test-upstream-pull-request.lock.yml/runs"
LOOK = "repos/owner/fork/actions/runs/3"


def _run(minutes_ago: float = 1, **changes: object) -> dict[str, Any]:
    """Describe a run like GitHub."""
    return {
        "id": 3,
        "run_attempt": 2,
        "status": "completed",
        "display_title": f"Test {NAME}#7",
        "html_url": "https://github.com/owner/fork/actions/runs/3",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": f"{datetime.now(UTC) - timedelta(minutes=minutes_ago):%Y-%m-%dT%H:%M:%SZ}",
        **changes,
    }


@pytest.fixture
def save(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeGitHub) -> Callable[..., None]:
    """Keep the data in a local repository, and save there how an attempt of the run has ended."""
    remote = str(tmp_path / "remote")
    subprocess.run(["git", "init", "--quiet", "--bare", remote], check=True)
    monkeypatch.setattr(wait, "Data", lambda root, _remote, branch: Data(root, remote, branch))
    monkeypatch.setattr("sys.argv", ["wait.py", NAME, "7", BRANCH])
    fake.answers[LIST] = {"workflow_runs": [_run()]}

    def save(attempt: int, *, has_result: bool = True) -> None:
        data = Data(tmp_path / f"attempt-{attempt}", remote, BRANCH)
        if has_result:
            data.pull(NAME, 7).add(make_record(3, attempt=attempt), {})
        else:
            data.without_result.add((3, attempt))
        data.push()

    return save


@pytest.mark.parametrize("has_result", [True, False])
@pytest.mark.parametrize("listed", ["completed", "in_progress"])
def test_next_run_waits_for_the_results_of_the_last_one(
    fake: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    save: Callable[..., None],
    listed: str,
    *,
    has_result: bool,
) -> None:
    """Go on as soon as they are saved, or it is clear that there are none. GitHub's list can lag behind."""
    fake.answers |= {LIST: {"workflow_runs": [_run(status=listed)]}, LOOK: _run()}
    later = iter([lambda: save(1), lambda: save(2, has_result=has_result)])
    monkeypatch.setattr(wait.time, "sleep", lambda _: next(later)())
    wait.main()
    assert next(later, None) is None, "the first attempt is not enough"


@pytest.mark.parametrize(
    "run",
    [_run(id=1), _run(display_title=f"Test {NAME}#8"), _run(minutes_ago=61), _run(status="in_progress")],
    ids=["itself", "another pull request", "long ago", "still running"],
)
@pytest.mark.usefixtures("save")
def test_nothing_else_is_worth_a_wait(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], run: dict[str, Any]
) -> None:
    """Start at once if nothing new can arrive."""
    fake.answers |= {LIST: {"workflow_runs": [run]}, LOOK: run}
    monkeypatch.setattr(wait, "LIMIT", 0)
    wait.main()
    assert "::notice::" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("listed", "reason"),
    [("completed", "those of https://github.com/owner/fork/actions/runs/3 are"), ("queued", "GitHub does not know")],
)
@pytest.mark.usefixtures("save")
def test_missing_results_do_not_stop_the_next_run(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], listed: str, reason: str
) -> None:
    """Say what is wrong, and go on without them."""
    fake.answers[LIST] = {"workflow_runs": [_run(status=listed)]}
    monkeypatch.setattr(wait, "LIMIT", 0)
    wait.main()
    assert f"::notice::This run may not know all results of the earlier ones: {reason}" in capsys.readouterr().out
