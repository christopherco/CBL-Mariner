# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check how a job reads what its tools say, and which collected data it trusts."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import run


@pytest.mark.parametrize(
    ("status", "text", "expected"),
    [
        (0, "....\n1499 passed in 29.29s\n", {"passed": 1499, "failures": []}),
        (0, "..s.\n1365 passed, 12 skipped in 10.28s\n", {"passed": 1365, "skipped": 12, "failures": []}),
        (
            1,
            "FAILED a.py::test_b - x\n1 failed, 3 passed in 1s\n",
            {"failed": 1, "passed": 3, "failures": ["a.py::test_b"]},
        ),
        (125, "docker: no such image\n", {"failures": ["docker: no such image"]}),
    ],
)
def test_results_of_unit_tests(status: int, text: str, expected: dict[str, Any], tmp_path: Path) -> None:
    """The counts are those of pytest. Without them, the end of the log says what happened."""
    log = tmp_path / "log"
    log.write_text(text, encoding="utf-8")
    assert run.count_tests(status, log) == {"exit_code": status, **expected}, "the same as in the log"


def test_differences_between_two_commits() -> None:
    """Only what one of them says counts, also if the other one does not know the package."""
    same, other = ["review", "macro-gone", "A", ""], ["review", "macro-gone", "B", ""]
    new = {("a", "1", "2"): {"packages": {"a-devel": [same], "a-extra": [other]}}}
    old = {("a", "1", "2"): {"packages": {"a-devel": [same, other]}}}
    names = {"component": "a", "from": "1", "to": "2"}
    assert run.differences(new, old) == [
        {**names, "package": "a-devel", "added": [], "lost": [tuple(other)]},
        {**names, "package": "a-extra", "added": [tuple(other)], "lost": []},
    ], "each package on its own"


def _artifact(number: int, days: int, *, repository: int = 1, expired: bool = False) -> dict[str, Any]:
    """Describe an artifact as GitHub does."""
    created = datetime.now(UTC) - timedelta(days=days)
    source = {"id": number, "repository_id": 1, "head_repository_id": repository}
    return {"id": number, "expired": expired, "created_at": created.isoformat(), "workflow_run": source}


@pytest.mark.parametrize(
    ("artifacts", "chosen", "is_recent"),
    [
        ([], None, False),
        ([_artifact(1, 2, repository=666)], None, False),
        ([_artifact(1, 95, expired=True)], None, False),
        ([_artifact(1, 40), _artifact(2, 3), _artifact(3, 1, repository=666)], 2, True),
        ([_artifact(1, 40)], 1, False),
    ],
    ids=["none", "of a pull request from elsewhere", "expired", "newest", "old"],
)
def test_which_collected_data_a_run_uses(
    artifacts: list[dict[str, Any]],
    chosen: int | None,
    is_recent: bool,  # noqa: FBT001 - pytest passes it by name.
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It is the newest data of this repository. If it is old, the run keeps it for longer."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/fork")
    monkeypatch.setattr(run, "_gh", lambda _: json.dumps({"artifacts": artifacts}))
    commands = []
    monkeypatch.setattr(run.subprocess, "run", lambda command, **_: commands.append(command))
    run.restore({"data": "compat-data-headers-v1"})
    downloads = [command[-1] for command in commands if command[0] == "gh"]
    wanted = [f"repos/owner/fork/actions/artifacts/{chosen}/zip"] if chosen else []
    assert downloads == wanted, "the right one is downloaded"
    assert Path("data/recent").exists() == is_recent, "only recent data is not stored again"


def _replay(monkeypatch: pytest.MonkeyPatch, *statuses: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Run a job with one replay that ends in these ways one after the other. Return its status, and how many ran."""
    waiting = list(statuses)

    def replay(source: str, arch: str, _: float) -> dict[str, Any]:
        (run.RESULTS / "replays" / source / f"comparison-{arch}").mkdir(parents=True)
        return waiting.pop(0)

    monkeypatch.setattr(run, "replay", replay)
    monkeypatch.setattr(run.time, "sleep", lambda _: None)
    monkeypatch.setattr(run, "show", lambda _: None)
    run.run_replays({"sources": ["a"], "arch": "x86_64"})
    path = run.RESULTS / "replays/a/comparison-x86_64/status.json"
    return json.loads(path.read_text(encoding="utf-8")), len(statuses) - len(waiting)


GOOD = {"problem": "", "absent": False, "unreachable": False}
DOWN = {"problem": "exit code 1: curl: (22)", "absent": False, "unreachable": True}


def test_a_replay_is_tried_again_if_the_server_is_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If that does not help, the problem stays in the result."""
    monkeypatch.chdir(tmp_path)
    assert _replay(monkeypatch, GOOD, GOOD)[1] == 1, "once is enough"
    status, attempts = _replay(monkeypatch, DOWN, GOOD)
    assert (status["problem"], attempts) == ("", 2), "the second try worked"
    status, attempts = _replay(monkeypatch, DOWN, DOWN, GOOD)
    assert (status["problem"], attempts) == (DOWN["problem"], 2), "it gives up and says so"


def test_a_replay_without_time_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A job with several updates can run out of time."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run, "LIMIT", 0)
    status, attempts = _replay(monkeypatch, GOOD)
    assert (attempts, "no time left" in status["problem"]) == (0, True), "nothing ran, and the result says why"
