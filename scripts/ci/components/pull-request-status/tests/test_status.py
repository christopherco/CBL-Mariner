# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check what is started, and what is written where."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import dashboard
import pytest
import status
from data import Data, Pull
from overview import Overview
from problems import version
from samples import HEAD, OLDER, both, make_record, make_test

if TYPE_CHECKING:
    from collections.abc import Iterable

    from samples import FakeGitHub

NAME = "microsoft/azurelinux"
LINE = f"<!-- pull-request-status {NAME} 7 -->"
TRIAL_LINE = f"<!-- pull-request-status-trial {NAME} 7 -->"
ISSUES = "repos/owner/fork/issues"
WORKFLOWS = "repos/owner/fork/actions/workflows"
WEBSITE = {"html_url": "https://owner.github.io/fork/", "build_type": "workflow"}
TEST, REPEAT = "test-upstream-pull-request.lock.yml", "repeat-pull-request-tests.yml"
CHECK = "check-compatibility.lock.yml"
OF_CHECK = {"path": f".github/workflows/{CHECK}", "display_title": "Compatibility: 7"}


def _ago(hours: float) -> str:
    """Return a time in the past."""
    return f"{datetime.now(UTC) - timedelta(hours=hours):%Y-%m-%dT%H:%M:%SZ}"


def _attempt(hours_ago: float, commit: str = HEAD, conclusion: str | None = "failure") -> dict[str, Any]:
    """Describe an attempt to repeat the tests that took five hours."""
    started, ended = _ago(hours_ago + 5), _ago(hours_ago)
    return {"run": 8, "commit": commit, "started": started, "ended": ended, "conclusion": conclusion}


def _pull(author: str | None, branch: str | None, name: str = NAME) -> dict[str, Any]:
    """Describe a pull request like GitHub, with its author, the repository of its branch and its own one."""
    place = {"full_name": branch, "owner": {"login": branch.partition("/")[0]}} if branch else None
    return {
        "title": "fix(foo): bar",
        "user": {"login": author} if author else None,
        "merged": False,
        "state": "open",
        "head": {"sha": HEAD, "repo": place},
        "base": {"repo": {"full_name": name}},
    }


def _active(subject: str, commit: str | None) -> dict[str, Any]:
    """Describe a run that has not finished."""
    return {"run": 9, "subject": subject, "mode": "agent", "started": "2026-01-09T00:00:00Z", "commit": commit}


@pytest.mark.parametrize(
    ("author", "branch", "expected"),
    [
        ("someone", NAME, True),
        ("someone", "someone/azurelinux", False),
        # The owner of this repository, and somebody that the variable names.
        ("Owner", "owner/azurelinux", True),
        ("friend", "Friend/azurelinux", True),
        ("other-friend", "other-friend/azurelinux", True),
        # What counts is who can push to the branch, and who has opened the pull request.
        ("friend", "someone/azurelinux", False),
        ("someone", "friend/azurelinux", False),
        # GitHub does not know the repository or the author anymore.
        ("owner", None, False),
        (None, "someone/azurelinux", False),
    ],
)
@pytest.mark.usefixtures("fake")
def test_only_known_people_are_trusted(
    monkeypatch: pytest.MonkeyPatch, author: str | None, branch: str | None, *, expected: bool
) -> None:
    """Build nothing by itself from a branch to which anybody else can push."""
    monkeypatch.setenv("TRUSTED_AUTHORS", "Friend, other-friend\n")
    assert status.is_trusted(_pull(author, branch)) == expected


@pytest.mark.usefixtures("fake")
def test_nobody_is_trusted_by_accident(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read a variable that does not exist as an empty list."""
    monkeypatch.setenv("TRUSTED_AUTHORS", "")
    assert not status.is_trusted(_pull(None, "/azurelinux"))


@pytest.mark.parametrize(
    ("info", "tested", "active", "expected"),
    [
        ({}, OLDER, [], True),
        ({}, HEAD, [], False),
        ({"state": "closed"}, OLDER, [], False),
        ({"trusted": False}, OLDER, [], False),
        ({}, OLDER, [_active("tests", OLDER)], True),
        ({}, OLDER, [_active("tests", HEAD)], False),
        ({}, OLDER, [_active("tests", None)], False),
        ({}, OLDER, [_active("compatibility", None)], True),
        ({"repeats": [_attempt(3, OLDER)] * 2}, OLDER, [], True),
        ({"repeats": [_attempt(3)]}, OLDER, [], True),
        ({"repeats": [_attempt(0.5)]}, OLDER, [], False),
        ({"repeats": [_attempt(3, conclusion="cancelled")]}, OLDER, [], False),
        ({"repeats": [_attempt(3, conclusion="replaced")]}, OLDER, [], True),
        ({"repeats": [_attempt(5), _attempt(3) | {"run": 9}]}, OLDER, [], False),
    ],
)
def test_tests_repeat_only_when_that_makes_sense(
    tmp_path: Path, info: dict[str, Any], tested: str, active: list[dict[str, Any]], *, expected: bool
) -> None:
    """Test each new commit once, and give up if that fails twice or somebody does not want it."""
    pull = _tested(tmp_path, commit=tested, **info)
    assert status.needs_repeat(pull, active) == expected


def _tested(directory: Path, *, commit: str = OLDER, **info: object) -> Pull:
    """Describe an open pull request for which an agent chose the test `new` on January 1."""
    pull = Pull(directory, NAME, 7)
    pull.info |= {"state": "open", "head": HEAD, "trusted": True, **info}
    pull.add(make_record(1, commit=commit, tests=[make_test("new", "passed", "passed")]), {"new": both(b"1")})
    return pull


def _repeated(name: str = "new", script: bytes = b"1", *levels: str) -> dict[str, Any]:
    """Describe a test that ran again."""
    test = make_test(name, *(levels or ("passed", "passed")), origin="repeated")
    for result in test["results"].values():
        result["script"] = version(script)
        if result["level"] == "unknown":
            result["pull-request"] = None
    return test


@pytest.mark.parametrize(
    "run",
    [
        {"mode": "repeat", "tests": [_repeated("new", b"1", "failed", "unknown")]},
        {"mode": "repeat", "tests": [_repeated("new", b"1", "failed")]},
        # The VMs did not start, so this agent could do nothing.
        {"mode": "agent", "tests": [], "held_back": True},
    ],
)
def test_commit_gets_a_second_attempt(tmp_path: Path, run: dict[str, Any]) -> None:
    """Try again if an accident kept a test from ending, but not forever."""
    pull = _tested(tmp_path)
    pull.add(make_record(2, **run, finished=_attempt(0.5)["ended"]), {})
    assert not status.needs_repeat(pull, []), "whatever is wrong may last for a while"
    pull.add(make_record(2, **run), {})
    assert status.needs_repeat(pull, [])
    pull.add(make_record(3, **run), {})
    assert not status.needs_repeat(pull, []), "twice is enough"


def test_every_version_of_a_test_runs_with_the_newest_commit(tmp_path: Path) -> None:
    """Repeat again if an agent that was busy with an older commit has added or corrected a test."""
    pull = _tested(tmp_path)
    pull.add(make_record(2, mode="repeat", tests=[_repeated()]), {})
    assert not status.needs_repeat(pull, []), "it does not matter who has started that"
    pull.add(make_record(3, commit=OLDER, held_back=True, tests=[make_test("lost", "failed")]), {})
    assert not status.needs_repeat(pull, []), "that test was not saved"
    pull.add(make_record(4, commit=OLDER, tests=[make_test("other", "failed", "passed")]), {"other": both(b"1")})
    assert status.needs_repeat(pull, []), "a new one"
    pull.info["repeats"] = [_attempt(1.5) | {"run": 5}, _attempt(1.2) | {"run": 6}]
    assert not status.needs_repeat(pull, []), "two attempts have failed"
    pull.add(make_record(7, mode="repeat", tests=[_repeated(), _repeated("other")]), {})
    assert not status.needs_repeat(pull, [])
    changed = make_test("new", "passed", "passed", origin="changed")
    pull.add(make_record(8, commit=OLDER, tests=[changed], finished=status.now()), {"new": both(b"2")})
    assert status.needs_repeat(pull, []), "the correction gets attempts of its own"
    pull.add(make_record(9, mode="repeat", tests=[_repeated("new", b"2"), _repeated("other")]), {})
    assert not status.needs_repeat(pull, [])


def test_repeat_that_did_not_know_a_test_is_no_attempt(tmp_path: Path) -> None:
    """Give a new test two attempts of its own, although a repeat was still running when an agent chose it."""
    pull = _tested(tmp_path, repeats=[_attempt(1.5) | {"run": 3}])
    entry = pull.info["repeats"][0]
    pull.add(make_record(3, mode="repeat", tests=[_repeated()], finished=entry["ended"]), {})
    middle = _attempt(3)["ended"]
    unknown = make_test("other", "unknown", "unknown")
    pull.add(make_record(4, tests=[_repeated(), unknown], finished=middle), {"other": both(b"1")})
    assert [run["run"] for run in pull.attempts] == [4]
    assert status.needs_repeat(pull, [])
    pull.info["repeats"].append(_attempt(-4) | {"run": 5, "ended": _attempt(1.2)["ended"]})
    assert ([run["run"] for run in pull.attempts], status.needs_repeat(pull, [])) == ([4, 5], False)


def test_agent_that_did_not_know_a_test_is_no_attempt(tmp_path: Path) -> None:
    """If two of them run in a row, the second one starts before the results of the first one are saved."""
    pull = _tested(tmp_path)
    pull.add(make_record(2, earlier=[], tests=[make_test("other", "passed", "passed")]), {"other": both(b"1")})
    assert (pull.waiting, pull.attempts) == (["new"], [])
    assert status.needs_repeat(pull, []), "at once"
    lost = {"mode": "repeat", "tests": [_repeated("new", b"1", "unknown", "unknown"), _repeated("other")]}
    pull.add(make_record(3, earlier=[2], **lost), {})
    assert pull.attempts == [], "it did not know that one either"
    pull.add(make_record(4, earlier=[1, 2, 3], **lost), {})
    pull.info["repeats"] = [_attempt(3) | {"run": 4, "conclusion": "success"}, _attempt(2) | {"run": 5}]
    assert [run["run"] for run in pull.attempts] == [4, 5], "the second one broke off"
    assert not status.needs_repeat(pull, [])


def _follow(pull: Pull, *running: dict[str, Any], listed: Iterable[dict[str, Any]] = ()) -> list[tuple[int, str]]:
    """Look up how the repeats are doing, with the runs that GitHub lists. Return how each of them ended."""
    status.follow(pull, "repeats", list(running), listed, status.Trouble())
    return [(entry["run"], entry["conclusion"]) for entry in pull.info["repeats"]]


def _ended(fake: FakeGitHub, number: int, started: str, ended: str, conclusion: str = "cancelled") -> dict[str, Any]:
    """Add a repeat that is over."""
    times = {"run_started_at": started, "updated_at": ended}
    run = _run(number, path=f".github/workflows/{REPEAT}", conclusion=conclusion, **times)
    fake.answers[f"repos/owner/fork/actions/runs/{number}"] = run
    fake.answers[f"repos/owner/fork/actions/runs/{number}/jobs"] = {"jobs": []}
    return run


def test_repeats_that_people_start_count_too(fake: FakeGitHub, tmp_path: Path) -> None:
    """Do not start one again that somebody has canceled, but go on if another one has only replaced it."""
    pull = _tested(tmp_path, repeats=[_attempt(3, conclusion=None)])
    entry = pull.info["repeats"][0]
    by_hand = {"run": 9, "subject": "tests", "mode": "repeat", "started": entry["ended"], "commit": None}
    _ended(fake, 8, entry["started"], entry["ended"])
    fake.answers["repos/owner/fork/actions/runs/9"] = _run(9, "in_progress")
    assert _follow(pull, by_hand) == [(8, "replaced"), (9, None)]
    assert pull.info["repeats"][1]["commit"] == HEAD, "it will take the newest one"

    _ended(fake, 9, entry["ended"], _ago(1.5), "failure")
    assert _follow(pull) == [(8, "replaced"), (9, "failure")]
    assert status.needs_repeat(pull, []), "that was the first attempt"
    # Somebody runs the older one again, and then cancels it.
    _ended(fake, 8, _ago(1), status.now())
    assert _follow(pull, by_hand | {"run": 8, "started": _ago(1)}) == [(8, "cancelled"), (9, "failure")]
    assert not status.needs_repeat(pull, []), "nobody wants it"


def test_canceling_once_is_enough(fake: FakeGitHub, tmp_path: Path) -> None:
    """Do not start another one if somebody cancels a repeat while the one that it has replaced still ends."""
    older = _attempt(3, OLDER, None)
    newer: dict[str, Any] = _attempt(0.5, conclusion=None) | {"run": 9}
    pull = _tested(tmp_path, repeats=[older | {"ended": None}, newer | {"ended": None}])
    _ended(fake, 8, older["started"], status.now())
    _ended(fake, 9, newer["started"], newer["ended"])
    assert _follow(pull) == [(8, "replaced"), (9, "cancelled")]
    assert not status.needs_repeat(pull, []), "nobody wants it"


@pytest.mark.parametrize(
    ("commit", "conclusions", "expected"),
    [
        # It never found out which commit it was about, so it would have been the newest one.
        (None, ["cancelled"], False),
        (HEAD, ["cancelled"], False),
        (OLDER, ["cancelled"], True),
        (None, ["failure"], True),
        (None, ["failure", "failure"], False),
        (OLDER, ["failure", "failure"], True),
    ],
)
def test_repeats_that_end_before_anybody_looks_count_too(
    fake: FakeGitHub, tmp_path: Path, commit: str | None, conclusions: list[str], *, expected: bool
) -> None:
    """Find those in GitHub's list that somebody has started and that were over within a minute."""
    pull = _tested(tmp_path)
    listed = [
        _ended(fake, number, _ago(12 - number), _ago(11.9 - number), conclusion)
        for number, conclusion in enumerate(conclusions, 8)
    ]
    for run in listed if commit else ():
        fake.add_artifact(run["id"], "pull-request", {"pull-request.json": json.dumps({"head": {"sha": commit}})})
    # Neither this one nor another pull request says anything about it.
    others = [_run(6, conclusion="cancelled"), listed[0] | {"id": 7, "display_title": f"Test {NAME}#8"}]
    assert _follow(pull, listed=[*others, *listed]) == list(enumerate(conclusions, 8))
    assert status.needs_repeat(pull, []) == expected
    fake.requests.clear()
    _follow(pull, listed=[*others, *listed])
    assert not fake.requests, "once is enough"


def test_repeat_that_ran_again_unseen_counts_again(fake: FakeGitHub, tmp_path: Path) -> None:
    """Notice that somebody has run an older one again and canceled that at once."""
    pull = _tested(tmp_path, repeats=[_attempt(3)])
    before = pull.info["repeats"][0]
    first = _ended(fake, 8, before["started"], before["ended"], "failure")
    assert (_follow(pull, listed=[first]), fake.requests) == ([(8, "failure")], []), "that is known"
    assert _follow(pull, listed=[_ended(fake, 8, _ago(1.1), _ago(1))]) == [(8, "cancelled")]
    assert not status.needs_repeat(pull, []), "nobody wants it"


def test_repeat_can_be_replaced_unseen(fake: FakeGitHub, tmp_path: Path) -> None:
    """Do not blame a person for the end of a repeat, even if GitHub's list shows late what took its place."""
    pull = _tested(tmp_path, repeats=[_attempt(3, conclusion=None) | {"ended": None}])
    _ended(fake, 8, _ago(8), _ago(3))
    assert _follow(pull) == [(8, "cancelled")]
    assert _follow(pull, listed=[_ended(fake, 9, _ago(3), _ago(2.9), "failure")]) == [(8, "replaced"), (9, "failure")]
    assert status.needs_repeat(pull, []), "that was one attempt"


@pytest.mark.parametrize(("overdue", "expected"), [("failure", "timed_out"), ("skipped", "cancelled")])
def test_time_limit_is_nobodys_decision(fake: FakeGitHub, tmp_path: Path, overdue: str, expected: str) -> None:
    """Try again if a job took too long, although GitHub says that the run was canceled."""
    pull = _tested(tmp_path, repeats=[_attempt(3, conclusion=None)])
    fake.answers["repos/owner/fork/actions/runs/8"] = _run(8, conclusion="cancelled")
    fake.answers["repos/owner/fork/actions/runs/8/jobs"] = {"jobs": [{"name": "overdue", "conclusion": overdue}]}
    assert _follow(pull) == [(8, expected)]
    assert status.needs_repeat(pull, []) == (expected == "timed_out")


def _checked(directory: Path, *commits: str, **info: object) -> Pull:
    """Describe an open pull request with a result of the compatibility check for each of these commits."""
    pull = Pull(directory, NAME, 7)
    pull.info |= {"state": "open", "head": HEAD, "trusted": True, **info}
    for run, commit in enumerate(commits, 1):
        pull.add(make_record(run, workflow="compatibility", mode="script", commit=commit, tests=[]), {})
    return pull


@pytest.mark.parametrize(
    ("info", "checked", "active", "expected"),
    [
        ({}, [OLDER], [], True),
        ({}, [], [], False),
        # The pull request can go back to an earlier commit.
        ({}, [HEAD, OLDER], [], False),
        ({"state": "merged"}, [OLDER], [], False),
        ({"trusted": False}, [OLDER], [], False),
        # Another one would only wait until this one has ended.
        ({}, [OLDER], [_active("compatibility", OLDER)], False),
        ({}, [OLDER], [_active("tests", HEAD)], True),
        ({"repeats": [_attempt(3)] * 2}, [OLDER], [], True),
        ({"checks": [_attempt(3, OLDER)] * 2}, [OLDER], [], True),
        ({"checks": [_attempt(3)]}, [OLDER], [], True),
        ({"checks": [_attempt(0.5)]}, [OLDER], [], False),
        ({"checks": [_attempt(5), _attempt(3) | {"run": 9}]}, [OLDER], [], False),
        ({"checks": [_attempt(3, conclusion="cancelled")]}, [OLDER], [], False),
        ({"checks": [_attempt(0.5, conclusion="replaced")]}, [OLDER], [], True),
        # Nobody has seen that it was about the older commit, until its result said so.
        ({"checks": [_attempt(0.5, conclusion="success") | {"run": 1}]}, [OLDER], [], True),
    ],
)
def test_check_repeats_only_when_that_makes_sense(
    tmp_path: Path, info: dict[str, Any], checked: list[str], active: list[dict[str, Any]], *, expected: bool
) -> None:
    """Check each new commit once, if somebody has checked an earlier one. Give up like with the tests."""
    assert status.needs_check(_checked(tmp_path, *checked, **info), active) == expected


def test_check_that_somebody_cancels_is_not_wanted(fake: FakeGitHub, tmp_path: Path) -> None:
    """Notice it like for the tests, also if that was over at the first look, and mix the two up in no way."""
    pull = _checked(tmp_path, OLDER)
    canceled = _ended(fake, 8, _ago(0.1), status.now()) | OF_CHECK
    for field in status.REPEATS:
        status.follow(pull, field, [], [canceled], status.Trouble())
    assert (pull.info["repeats"], [entry["conclusion"] for entry in pull.info["checks"]]) == ([], ["cancelled"])
    assert not status.needs_check(pull, [])


def test_nothing_repeats_without_tests(tmp_path: Path) -> None:
    """Do not build a pull request only to run the fixed checks."""
    pull = Pull(tmp_path, NAME, 7)
    pull.info |= {"state": "open", "head": HEAD, "trusted": True}
    pull.add(make_record(1, commit=OLDER), {})
    assert not status.needs_repeat(pull, [])


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeGitHub) -> str:
    """Keep the data in a local repository, and describe a pull request with a finished run."""
    path = str(tmp_path / "remote")
    subprocess.run(["git", "init", "--quiet", "--bare", path], check=True)
    monkeypatch.setattr(
        status,
        "Data",
        lambda _root, _remote, branch: Data(tmp_path / f"data-{len(list(tmp_path.iterdir()))}", path, branch),
    )
    monkeypatch.setattr("sys.argv", ["status.py"])
    monkeypatch.setattr(status.records, "REPEAT", tmp_path / REPEAT)
    fake.answers["repos/microsoft/azurelinux/pulls/7"] = _pull("someone", NAME)
    fake.answers[f"{WORKFLOWS}/{TEST}/runs"] = {"workflow_runs": [_run(3)]}
    fake.add_artifact(3, "status", {"status.json": json.dumps(make_record(3)), "tests/new/x86_64.sh": "echo"})
    return path


def _run(number: int, state: str = "completed", **changes: object) -> dict[str, Any]:
    """Describe a run like GitHub."""
    return {
        "id": number,
        "run_attempt": 1,
        "status": state,
        "conclusion": "success" if state == "completed" else None,
        "path": f".github/workflows/{TEST}",
        "display_title": f"Test {NAME}#7",
        "html_url": f"https://github.com/owner/fork/actions/runs/{number}",
        # Somebody has run it again.
        "created_at": "2026-01-08T00:00:00Z",
        "run_started_at": "2026-01-09T00:00:00Z",
        "updated_at": "2026-01-09T01:00:00Z",
        **changes,
    }


def _call(fake: FakeGitHub, *arguments: str) -> tuple[int, list[tuple[str, dict[str, Any]]]]:
    """Run the program. Return its exit code and what it changed, except for the labels of the repository."""
    fake.changes.clear()
    with pytest.raises(SystemExit) as error:
        status.main()
    assert arguments == ()
    fake.answers["repos/owner/fork/labels"] = [{"name": name} for name in status.LABELS]
    return int(error.value.code or 0), [change for change in fake.changes if change[0] != "repos/owner/fork/labels"]


@pytest.mark.usefixtures("remote")
def test_issue_is_written_once(fake: FakeGitHub) -> None:
    """Write the result into the issue, keep the labels of other people, and then leave it alone."""
    fake.add_issue(5, f"{LINE}\nText", "theirs", "running")
    fake.add_issue(6, TRIAL_LINE)
    code, [(path, written)] = _call(fake)
    assert (code, path) == (0, f"{ISSUES}/5"), "and nothing else"
    assert written["title"] == "✅ nothing new found: PR 7 fix(foo): bar"
    assert written["labels"] == ["passed", "pr-status", "theirs"]
    assert written["state"] == "open"
    assert written["body"].startswith(f"{LINE}\n"), "the next workflow has to find it"
    assert _call(fake) == (0, []), "nothing has changed"

    pull = "repos/microsoft/azurelinux/pulls/7"
    for state, changes in (("closed", {"state": "closed"}), ("open", {"state": "open"}), ("closed", {"merged": True})):
        fake.answers[pull] |= {"state": state, **changes}
        code, [(_, written)] = _call(fake)
        assert (code, written["state"]) == (0, state)
        fake.requests.clear()
        assert _call(fake) == (0, []), "nothing has changed"
        assert pull not in fake.requests, "GitHub limits how many there can be in an hour"
    assert "The pull request is merged." in written["body"]


@pytest.mark.parametrize("ends", [True, False])
@pytest.mark.usefixtures("remote")
def test_run_that_starts_this_counts_as_soon_as_it_ends(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, *, ends: bool
) -> None:
    """Wait for the end of a run whose last job has started this. GitHub's list can still show it as running."""
    fake.add_issue(5, LINE)
    path = "repos/owner/fork/actions/runs/3"
    fake.answers[path] = _run(3, "in_progress")
    fake.answers[f"{WORKFLOWS}/{TEST}/runs"] = {"workflow_runs": [fake.answers[path]]}
    monkeypatch.setattr("sys.argv", ["status.py", "3"])
    monkeypatch.setattr(status.time, "sleep", lambda _: fake.answers.update({path: _run(3)}))
    if not ends:
        monkeypatch.setattr(status, "END_LIMIT", 0)
    code, [(_, written)] = _call(fake)
    title = "✅ nothing new found: PR 7" if ends else "⚠️ not finished, running: PR 7"
    assert (code, written["title"].startswith(title)) == (0, True)


@pytest.mark.usefixtures("remote")
def test_second_issue_is_closed(fake: FakeGitHub) -> None:
    """Keep the older one, and say so on the other one."""
    fake.add_issue(9, LINE)
    fake.add_issue(5, LINE)
    code, changes = _call(fake)
    assert (code, [path for path, _ in changes]) == (0, [f"{ISSUES}/5", f"{ISSUES}/9/comments", f"{ISSUES}/9"])
    assert "#5" in changes[1][1]["body"]
    assert changes[2][1]["state"] == "closed"
    assert _call(fake) == (0, []), "it stays closed"


def test_trial_leaves_real_data_and_issues_alone(
    fake: FakeGitHub, remote: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Let unfinished versions of the workflows change nothing that people rely on."""
    fake.add_issue(5, LINE)
    fake.add_issue(6, TRIAL_LINE)
    monkeypatch.setenv("GITHUB_REF_NAME", "feature")
    code, [(path, written)] = _call(fake)
    assert (code, path) == (0, f"{ISSUES}/6"), "only the trial issue"
    assert written["title"].startswith("Trial: ")
    command = ["git", f"--git-dir={remote}", "branch"]
    branches = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    assert branches.split() == ["pull-request-data-trial"], "only the trial data"


@pytest.mark.usefixtures("remote")
def test_new_commit_is_tested_again(fake: FakeGitHub, tmp_path: Path) -> None:
    """Start the repeat once, and show that on the issue."""
    fake.add_issue(5, LINE)
    _call(fake)
    fake.answers["repos/microsoft/azurelinux/pulls/7"]["head"]["sha"] = OLDER
    assert _call(fake)[1][0][1]["title"].startswith("⚠️ not finished, outdated: "), "the workflow is missing"

    start = f"{WORKFLOWS}/{REPEAT}/dispatches"
    (tmp_path / REPEAT).touch()
    place = fake.answers["repos/microsoft/azurelinux/pulls/7"]["head"]["repo"]
    place["full_name"] = "someone/azurelinux"
    _, [(path, written)] = _call(fake)
    assert (path, "**look at [the changes](" in written["body"]) == (f"{ISSUES}/5", True), "a person has to do it"
    place["full_name"] = NAME
    fake.answers[start] = {"workflow_run_id": 8, "html_url": "https://github.com/owner/fork/actions/runs/8"}
    _, [(first, order), (_, written)] = _call(fake)
    assert (first, order["ref"], order["inputs"]) == (start, "main", {"pull_request": "7"})
    assert written["title"].startswith("⚠️ not finished, outdated, running: ")

    # GitHub's lists do not show a new run at once.
    fake.answers["repos/owner/fork/actions/runs/8"] = repeating = _run(8, "in_progress")
    assert _call(fake) == (0, []), "it is running already, and the issue says so"

    failed = {"status": "completed", "conclusion": "failure", "updated_at": status.now()}
    fake.answers["repos/owner/fork/actions/runs/8"] = repeating | failed
    code, [(path, written)] = _call(fake)
    assert (code, path) == (0, f"{ISSUES}/5"), "the next attempt has to wait"
    assert "**could not be tested**: [attempt 1](" in written["body"]


@pytest.mark.parametrize("is_named", [True, False])
@pytest.mark.usefixtures("remote")
def test_repeat_that_somebody_canceled_at_once_does_not_start_again(
    fake: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, is_named: bool
) -> None:
    """Notice it although it was over at the first look. Its last job names it if GitHub's list does not show it yet."""
    fake.add_issue(5, LINE)
    fake.answers["repos/microsoft/azurelinux/pulls/7"]["head"]["sha"] = OLDER
    (tmp_path / REPEAT).touch()
    canceled = _ended(fake, 8, _ago(0.02), status.now())
    if is_named:
        monkeypatch.setattr("sys.argv", ["status.py", "8"])
    else:
        fake.answers[f"{WORKFLOWS}/{REPEAT}/runs"] = {"workflow_runs": [canceled]}
    code, [(path, written)] = _call(fake)
    assert (code, path, "running" in written["labels"]) == (0, f"{ISSUES}/5", False)


def _result(commit: str) -> dict[str, str]:
    """Describe what the compatibility check found, like that workflow."""
    result = {
        "pull_request": {"repository": NAME, "number": 7, "head": commit},
        "checked_at": "2026-01-02T00:00:00Z",
        "result": "PASS",
        "reason": "Nothing is wrong.",
        "findings": [],
        "checks": {},
    }
    return {"result.json": json.dumps(result)}


@pytest.mark.usefixtures("remote")
def test_new_commit_is_checked_again(fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    """Start the compatibility check without AI, only after the one that is still running, and show its result."""
    fake.add_issue(5, LINE)
    workflow, runs = f"{WORKFLOWS}/{CHECK}", "repos/owner/fork/actions/runs"
    fake.answers |= {f"{WORKFLOWS}/{TEST}/runs": {"workflow_runs": []}, f"{ISSUES}/5/comments": []}
    fake.answers[f"{workflow}/runs"] = {"workflow_runs": [_run(3, **OF_CHECK)]}
    fake.add_artifact(3, "result", _result(OLDER))
    fake.answers["repos/microsoft/azurelinux/pulls/7"]["head"]["sha"] = "c" * 40
    fake.answers[f"{workflow}/runs"]["workflow_runs"].append(_run(4, "in_progress", **OF_CHECK))
    fake.add_artifact(4, "plan", {"plan.json": json.dumps({"head": "d" * 40})})
    assert [path for path, _ in _call(fake)[1]] == [f"{ISSUES}/5"], "it is busy with a commit in between"

    fake.answers[f"{runs}/4"] = _run(4, conclusion="failure", **OF_CHECK)
    fake.answers[f"{workflow}/runs"]["workflow_runs"][1] = fake.answers[f"{runs}/4"]
    fake.answers[f"{workflow}/dispatches"] = {"workflow_run_id": 8, "html_url": "https://example.org/8"}
    _, [(first, order), (_, written)] = _call(fake)
    assert (first, order["ref"]) == (f"{workflow}/dispatches", "main")
    assert order["inputs"] == {"pull_request": "7", "explain": "false"}
    assert written["title"].startswith("✅ nothing new found, outdated, running: ")
    assert ", and its compatibility check is running." in written["body"]
    fake.answers[f"{runs}/8"] = _run(8, "in_progress", **OF_CHECK)
    assert _call(fake) == (0, []), "it is running already, and the issue says so"

    # GitHub does not tell that it has ended. Its last job does.
    fake.answers[f"{runs}/8"] = _run(8, **OF_CHECK)
    fake.add_artifact(8, "result", _result("c" * 40))
    monkeypatch.setattr("sys.argv", ["status.py", "8"])
    code, [(path, written)] = _call(fake)
    assert (code, path, written["labels"]) == (0, f"{ISSUES}/5", ["passed", "pr-status"])


@pytest.mark.parametrize("commit", [HEAD, OLDER])
@pytest.mark.usefixtures("remote")
def test_commit_without_changed_packages_is_checked_once(fake: FakeGitHub, commit: str) -> None:
    """Take that as the answer, but only for the commit that it is about. There is no report to link to."""
    fake.add_issue(5, LINE)
    fake.add_issue(4, f"<!-- compatibility-check {NAME} 7 -->\nAn old report")
    fake.answers |= {f"{WORKFLOWS}/{TEST}/runs": {"workflow_runs": []}, f"{ISSUES}/5/comments": []}
    fake.answers[f"{WORKFLOWS}/{CHECK}/runs"] = {"workflow_runs": [_run(3, **OF_CHECK)]}
    fake.answers[f"{WORKFLOWS}/{CHECK}/dispatches"] = {"workflow_run_id": 8, "html_url": "https://example.org/8"}
    plan = {"repository": NAME, "number": 7, "head": commit, "components": {}}
    fake.add_artifact(3, "plan", {"plan.json": json.dumps(plan)})
    code, changes = _call(fake)
    assert (code, [path for path, _ in changes[:-1]]) == (0, [f"{WORKFLOWS}/{CHECK}/dispatches"] * (commit == OLDER))
    [row] = [line for line in changes[-1][1]["body"].splitlines() if line.startswith("| Compatibility |")]
    assert row.startswith("| Compatibility | ✅ The pull request changes no package, so there is nothing to check. |")
    assert "[Report](https://redirect.github.com/owner/fork/actions/runs/3)" in row


@pytest.mark.usefixtures("remote")
def test_own_pull_request_is_tested_again(fake: FakeGitHub, tmp_path: Path) -> None:
    """Name the repository when the repeat starts, because a number alone means an upstream pull request."""
    name = "owner/fork"
    fake.add_issue(5, LINE.replace(NAME, name))
    fake.answers[f"repos/{name}/pulls/7"] = _pull("someone", name, name)
    fake.answers[f"{WORKFLOWS}/{TEST}/runs"] = {"workflow_runs": [_run(3, display_title=f"Test {name}#7")]}
    results = json.dumps(make_record(3, repository=name, commit=OLDER))
    fake.add_artifact(3, "status", {"status.json": results, "tests/new/x86_64.sh": "echo"})
    start = f"{WORKFLOWS}/{REPEAT}/dispatches"
    fake.answers[start] = {"workflow_run_id": 8, "html_url": "https://github.com/owner/fork/actions/runs/8"}
    (tmp_path / REPEAT).touch()
    code, [(first, order), (path, written)] = _call(fake)
    assert (code, first, order["inputs"]) == (0, start, {"pull_request": f"{name}#7"})
    assert (path, f"with `{name}#7`" in written["body"]) == (f"{ISSUES}/5", True), "people have to do that too"


def test_repeat_finds_the_tests_that_were_just_added(
    fake: FakeGitHub, remote: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Save the data before anything starts that reads it."""
    fake.add_issue(5, LINE)
    fake.answers["repos/microsoft/azurelinux/pulls/7"]["head"]["sha"] = OLDER
    (tmp_path / REPEAT).touch()
    saved = []

    def start(pull: Pull, _field: str, _running: object) -> None:
        file = f"pull-request-data:pulls/{pull.name}/{pull.number}/tests/new/x86_64.sh"
        command = ["git", f"--git-dir={remote}", "show", file]
        saved.append(subprocess.run(command, check=True, capture_output=True, text=True).stdout)

    monkeypatch.setattr(status, "repeat", start)
    assert _call(fake)[0] == 0
    assert saved == ["echo"]


@pytest.mark.parametrize(
    ("changes", "overdue", "is_named"),
    [
        ({"conclusion": "failure"}, "skipped", True),
        ({"conclusion": "cancelled"}, "skipped", False),
        # Nobody has canceled this one. A job took too long.
        ({"conclusion": "cancelled"}, "failure", True),
        ({"conclusion": "failure", "display_title": f"Test {NAME}#8"}, "skipped", False),
        ({"status": "in_progress"}, "skipped", False),
    ],
)
@pytest.mark.usefixtures("remote")
def test_broken_run_shows_on_its_issue(
    fake: FakeGitHub, changes: dict[str, str], overdue: str, *, is_named: bool
) -> None:
    """Say that a run broke off, but not that somebody canceled it."""
    fake.add_issue(5, LINE)
    fake.answers["repos/owner/fork/actions/runs/4/jobs"] = {"jobs": [{"name": "overdue", "conclusion": overdue}]}
    fake.answers[f"{WORKFLOWS}/{TEST}/runs"]["workflow_runs"].insert(0, _run(4, **changes))
    code, [(_, written)] = _call(fake)
    assert (code, "/runs/4): started 2026-01-09 00:00 UTC, but ended" in written["body"]) == (0, is_named)


@pytest.mark.usefixtures("remote")
def test_disabled_repeats_stop_nothing_else(
    fake: FakeGitHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Keep the issues up to date if the tests cannot repeat."""
    fake.add_issue(5, LINE)
    fake.answers["repos/microsoft/azurelinux/pulls/7"]["head"]["sha"] = OLDER
    (tmp_path / REPEAT).touch()
    fake.broken.add(f"{WORKFLOWS}/{REPEAT}/dispatches")
    code, changes = _call(fake)
    assert (code, changes[-1][0]) == (0, f"{ISSUES}/5")
    assert "Repeat Pull Request Tests does not start for microsoft/azurelinux#7: GitHub" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("artifact", "content"),
    [("status", "{}"), ("result", '{"pull_request": {}, "result": "PASS", "findings": [], "checks": []}')],
)
@pytest.mark.usefixtures("remote")
def test_one_bad_run_stops_nothing_else(
    fake: FakeGitHub, capsys: pytest.CaptureFixture[str], artifact: str, content: str
) -> None:
    """Complain about malformed results, and go on."""
    fake.add_issue(5, LINE)
    fake.add_artifact(2, artifact, {f"{artifact}.json": content})
    workflow = {"status": TEST, "result": CHECK}[artifact]
    runs = [_run(2, path=f".github/workflows/{workflow}"), _run(3)]
    fake.answers[f"{WORKFLOWS}/{workflow}/runs"] = {"workflow_runs": runs}
    code, [(path, written)] = _call(fake)
    assert (code, path) == (0, f"{ISSUES}/5")
    assert "/runs/2): started 2026-01-09 00:00 UTC, but ended without a result." in written["body"]
    warning = "::warning::The results of https://github.com/owner/fork/actions/runs/2 cannot be used"
    assert warning in capsys.readouterr().out
    fake.requests.clear()
    assert _call(fake) == (0, []), "nothing has changed"
    assert "repos/owner/fork/actions/runs/2/artifacts" not in fake.requests, "it will not get better"


def test_report_of_a_compatibility_check_is_found(fake: FakeGitHub) -> None:
    """Link to the comment of its run, not to one that only contains the same line."""
    fake.add_issue(5, LINE)
    line, bot = "<!-- run 3-1 -->", {"login": "github-actions[bot]"}
    bodies = [(f"One\n\n{line}\n", bot), (f"Two\n\n{line}\nThree\n", bot), (f"Four\n\n{line}\n", {"login": "x"})]
    fake.answers[f"{ISSUES}/5/comments"] = [
        {"body": body, "user": user, "html_url": f"https://example.org/{number}"}
        for number, (body, user) in enumerate(bodies, 1)
    ]
    record = make_record(3, attempt=2)
    assert status.report_of(record, fake.issues, trial=False) == "https://example.org/1", "another job ran again"
    assert not status.report_of(record | {"run": 4}, fake.issues, trial=False)


@pytest.mark.usefixtures("remote")
def test_failed_request_is_tried_again(fake: FakeGitHub) -> None:
    """Do not give up on the results of a run because GitHub did not answer once."""
    fake.add_issue(5, LINE)
    fake.broken.add("repos/owner/fork/actions/artifacts/3/zip")
    code, [(_, written)] = _call(fake)
    assert (code, written["title"].startswith("⚠️ not finished: ")) == (0, True)
    fake.broken.clear()
    code, [(_, written)] = _call(fake)
    assert (code, written["title"].startswith("✅ nothing new found: ")) == (0, True)


@pytest.mark.usefixtures("remote")
def test_mistake_in_this_program_stops_nothing_else(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Keep the other issues up to date, and fail at the end."""
    fake.add_issue(5, LINE)
    fake.add_issue(6, LINE.replace(" 7 ", " 8 "))
    fake.answers["repos/microsoft/azurelinux/pulls/8"] = fake.answers["repos/microsoft/azurelinux/pulls/7"]

    def fail(pull: Pull, *_: object, **options: Any) -> Overview:  # noqa: ANN401 - like the real one
        return {}["Foreign text"] if pull.number == 8 else Overview(pull, [], **options)  # noqa: PLR2004 - as above

    monkeypatch.setattr(status, "Overview", fail)
    code, changes = _call(fake)
    assert (code, [path for path, _ in changes]) == (1, [f"{ISSUES}/5"])
    output = capsys.readouterr().out
    assert "::error::The issue about microsoft/azurelinux#8: KeyError in test_status.py:" in output
    assert "Foreign" not in output, "the runner obeys commands in the log"


@pytest.mark.usefixtures("remote")
def test_log_has_no_foreign_text(fake: FakeGitHub, capsys: pytest.CaptureFixture[str]) -> None:
    """GitHub's runner obeys `##[...]` anywhere in a line, and `::...::` at its start."""
    fake.add_issue(5, LINE)
    fake.answers["repos/microsoft/azurelinux/pulls/7"]["title"] = "Foreign title"
    fake.add_artifact(3, "status", {"status.json": json.dumps(make_record(3, headline="Foreign headline"))})
    code, [(_, written)] = _call(fake)
    assert (code, "Foreign title" in written["title"], "Foreign headline" in written["body"]) == (0, True, True)
    output = capsys.readouterr().out
    assert "Updated https://github.com/owner/fork/issues/5" in output
    assert "Foreign" not in output


@pytest.mark.usefixtures("remote")
def test_unknown_pull_request_stops_nothing_else(fake: FakeGitHub) -> None:
    """GitHub no longer shows the pull requests of blocked people."""
    fake.add_issue(5, LINE)
    fake.add_issue(6, LINE.replace(" 7 ", " 8 "))
    code, changes = _call(fake)
    assert (code, [path for path, _ in changes]) == (0, [f"{ISSUES}/5"])


@pytest.mark.usefixtures("remote")
def test_text_that_would_reach_others_is_not_written(fake: FakeGitHub) -> None:
    """Notify nobody, but do not keep an old title that promises too much."""
    fake.add_issue(5, LINE)
    fake.rendered = '<a data-hovercard-type="user" href="https://github.com/somebody">@somebody</a>'
    code, [(_, written)] = _call(fake)
    assert code == 1, "the run has to fail visibly"
    assert written["title"].startswith("✅ nothing new found: ")
    assert "The rest is left out" in written["body"]
    assert _call(fake) == (1, []), "nothing has changed"


@pytest.fixture
def pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Work in a directory of its own, where the pages of the dashboard end up."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", "output")
    # Nobody has published anything yet.
    monkeypatch.setattr(dashboard, "published", {WEBSITE["html_url"]: ""}.__getitem__)
    return tmp_path / "dashboard"


def _published(pages: Path) -> bool:
    """Tell whether the last call wants to publish the pages, and forget about them."""
    shutil.rmtree(pages, ignore_errors=True)
    output = Path("output")
    wanted = output.exists() and output.read_text(encoding="utf-8") == "dashboard=true\n"
    output.unlink(missing_ok=True)
    return wanted


@pytest.mark.parametrize(
    ("website", "start", "written", "published"),
    [
        (None, ("schedule", "main"), False, False),
        (None, ("workflow_run", "main"), False, False),
        (None, ("workflow_dispatch", "main"), True, False),
        (WEBSITE, ("schedule", "main"), True, True),
        (WEBSITE, ("workflow_dispatch", "feature"), True, False),
        (WEBSITE | {"build_type": "legacy"}, ("schedule", "main"), False, False),
    ],
)
@pytest.mark.usefixtures("remote")
def test_dashboard_is_only_for_those_who_want_it(  # noqa: PLR0913 - what decides, and what happens
    fake: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    pages: Path,
    website: dict[str, str] | None,
    start: tuple[str, str],
    *,
    written: bool,
    published: bool,
) -> None:
    """Do nothing without GitHub Pages unless somebody asks. Publish no trial, and replace no other website."""
    if website:
        fake.answers["repos/owner/fork/pages"] = website
    fake.add_issue(5, LINE if start[1] == "main" else TRIAL_LINE)
    monkeypatch.setenv("GITHUB_EVENT_NAME", start[0])
    monkeypatch.setenv("GITHUB_REF_NAME", start[1])
    code, [(_, issue)] = _call(fake)
    assert (code, (pages / "index.html").exists()) == (0, written)
    links = re.findall(r"\]\((https://owner\.github\.io/[^)]*)\)", issue["body"])
    assert links == ([f"{WEBSITE['html_url']}{NAME}/7.html"] if published else [])
    assert all((pages / link.removeprefix(WEBSITE["html_url"])).exists() for link in links)
    assert _published(pages) == published


@pytest.mark.usefixtures("remote")
def test_dashboard_is_published_when_the_issue_changes(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch, pages: Path
) -> None:
    """Show what the issue shows, also about runs that have not finished, but publish nothing twice."""
    fake.answers["repos/owner/fork/pages"] = WEBSITE
    fake.add_issue(5, LINE)
    runs = fake.answers[f"{WORKFLOWS}/{TEST}/runs"]["workflow_runs"]
    for is_running in (False, True):
        if is_running:
            runs.append(_run(4, "in_progress"))
        code, [(_, written)] = _call(fake)
        assert (code, "running" in written["labels"]) == (0, is_running)
        page = (pages / NAME / "7.html").read_text(encoding="utf-8")
        assert ('<span class="pill running">' in page) == is_running
        version = (pages / "version.txt").read_text(encoding="utf-8")
        assert _published(pages)

        monkeypatch.setattr(dashboard, "published", {WEBSITE["html_url"]: version}.__getitem__)
        assert _call(fake) == (0, []), "nothing has changed"
        assert not _published(pages)


@pytest.mark.parametrize("has_website", [True, False])
@pytest.mark.usefixtures("remote")
def test_mistake_in_a_page_stops_nothing_else(
    fake: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    pages: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    has_website: bool,
) -> None:
    """Keep the issues and all other pages up to date. At the end, only fail if somebody relies on the pages."""
    if has_website:
        fake.answers["repos/owner/fork/pages"] = WEBSITE
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    fake.add_issue(5, LINE)
    fake.add_issue(6, LINE.replace(" 7 ", " 8 "))
    fake.answers["repos/microsoft/azurelinux/pulls/8"] = fake.answers["repos/microsoft/azurelinux/pulls/7"]
    page = dashboard.Page

    def fail(overview: Overview) -> dashboard.Page:
        return {}["Foreign text"] if overview.pull.number == 8 else page(overview)  # noqa: PLR2004 - as above

    monkeypatch.setattr(dashboard, "Page", fail)
    code, changes = _call(fake)
    assert (code, {path for path, _ in changes}) == (has_website, {f"{ISSUES}/5", f"{ISSUES}/6"})
    assert [file.name for file in (pages / NAME).iterdir()] == ["7.html"]
    assert _published(pages) == has_website
    output = capsys.readouterr().out
    assert "::error::The dashboard leaves out microsoft/azurelinux#8: KeyError in test_status.py:" in output
    assert "Foreign" not in output, "the runner obeys commands in the log"
