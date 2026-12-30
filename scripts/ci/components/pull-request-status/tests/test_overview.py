# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that an issue never looks better than the results, and never older or newer than they are."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import pytest
import records
from data import Pull
from overview import LABELS, Overview
from samples import HEAD, OLDER, make_record, make_test

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.usefixtures("fake")

FAILED = make_record(1, result="problems", tests=[make_test("new", "failed", "passed")])
OLD_BUG = make_record(1, tests=[make_test("new", "known", "known")])
STOPPED = make_record(1, result="unclear", complete=False, held_back=True, stopped_early=True)
FLAGGED = STOPPED | {"stopped_early": False}
REPEATED = make_record(9, mode="repeat")
REPEATING = {"run": 10, "subject": "tests", "mode": "repeat", "started": "2026-01-10T00:00:00Z", "commit": None}
CHECKING = REPEATING | {"run": 11, "subject": "compatibility", "mode": "script"}
ATTEMPT = {"run": 7, "commit": HEAD, "started": "2026-01-10T00:00:00Z", "ended": "2026-01-10T01:00:00Z"}


def _checked(result: str, *, complete: bool = True, **changes: Any) -> dict[str, Any]:  # noqa: ANN401 - any field
    """Describe a run of the compatibility check."""
    findings = {"review": [{"title": "2 macros are gone"}]} if result == "unclear" and complete else {}
    details = {"workflow": "compatibility", "mode": "script", "tests": [], "result": result, "complete": complete}
    return make_record(5, **(details | findings | changes))


def _overview(
    directory: Path,
    *runs: dict[str, Any],
    running: tuple[dict[str, Any], ...] = (),
    broken: tuple[dict[str, Any], ...] = (),
    trial: bool = False,
    **info: object,
) -> Overview:
    """Sum up some runs."""
    pull = Pull(directory, "microsoft/azurelinux", 7)
    pull.info |= {"title": "fix(foo): bar", "author": "someone", "trusted": True, "state": "open"}
    pull.info |= {"head": HEAD, "issue": 5, **info}
    pull.runs = list(runs)
    return Overview(pull, list(running), broken, trial=trial)


def _save(directory: Path, *names: str) -> None:
    """Save tests for x86_64."""
    for name in names:
        (directory / "tests" / name).mkdir(parents=True)
        (directory / "tests" / name / "test.json").write_text('{"architectures": ["x86_64"]}', encoding="utf-8")
        (directory / "tests" / name / "x86_64.sh").write_text("true", encoding="utf-8")


def _broken(run: int, mode: str) -> dict[str, Any]:
    """Describe a run that broke off on January 3."""
    subject = "compatibility" if mode == "script" else "tests"
    times = {"started": "2026-01-03T01:00:00Z", "ended": "2026-01-03T02:00:00Z"}
    return {"run": run, "subject": subject, "mode": mode, **times}


@pytest.mark.parametrize(
    ("runs", "title", "label"),
    [
        ([make_record(1)], "✅ nothing new found", "passed"),
        ([make_record(1), _checked("passed")], "✅ nothing new found", "passed"),
        ([OLD_BUG], "✅ nothing new found", "passed"),
        ([FAILED], "❌ 1 problem", "problems"),
        ([FAILED, make_record(2, tests=[make_test("other", "passed")])], "❌ 1 problem", "problems"),
        ([FAILED, REPEATED], "✅ nothing new found", "passed"),
        (
            [FAILED, _checked("problems", problems=[{"title": "x", "url": "", "tests": []}] * 2)],
            "❌ 3 problems",
            "problems",
        ),
        ([make_record(1), _checked("unclear")], "⚠️ needs a review", "unclear"),
        ([make_record(1), _checked("unclear", complete=False)], "⚠️ not finished", "unclear"),
        ([make_record(1, complete=False)], "⚠️ not finished", "unclear"),
        ([make_record(1, complete=False), REPEATED], "✅ nothing new found", "passed"),
        ([STOPPED, REPEATED], "⚠️ not finished", "unclear"),
        ([FLAGGED, REPEATED], "⚠️ not finished", "unclear"),
        ([STOPPED, make_record(2), REPEATED], "✅ nothing new found", "passed"),
        ([make_record(1), STOPPED, REPEATED], "⚠️ not finished", "unclear"),
        ([], "⚠️ not finished", "unclear"),
    ],
)
def test_title_has_the_worst_result(tmp_path: Path, runs: list[dict[str, Any]], title: str, label: str) -> None:
    """Say nothing good before everything has finished and every problem is gone."""
    overview = _overview(tmp_path, *runs)
    assert overview.title == f"{title}: PR 7 fix(foo): bar"
    assert overview.labels == {"pr-status", label}


@pytest.mark.parametrize(
    ("commits", "running", "words"),
    [
        ((HEAD, HEAD), (), "✅ nothing new found"),
        ((OLDER, OLDER), (), "⚠️ not finished, outdated"),
        ((HEAD, OLDER), (), "✅ nothing new found, compatibility outdated"),
        ((OLDER, HEAD), (), "⚠️ not finished, tests outdated"),
        ((OLDER, OLDER), (REPEATING,), "⚠️ not finished, outdated, running"),
    ],
)
def test_title_says_what_is_outdated(
    tmp_path: Path, commits: tuple[str, str], running: tuple[dict[str, Any], ...], words: str
) -> None:
    """Never show results for an older commit as if they were about the newest one."""
    runs = make_record(1, commit=commits[0]), _checked("passed", commit=commits[1])
    overview = _overview(tmp_path, *runs, running=running)
    assert overview.title == f"{words}: PR 7 fix(foo): bar"
    assert ("outdated" in overview.labels, "running" in overview.labels) == (OLDER in commits, bool(running))
    assert ("the newest one of" in overview.body) == (commits[0] == HEAD), "the first sentence is about the tests"
    assert overview.body.count(" (older) |") == commits.count(OLDER), "in the table"


@pytest.mark.parametrize(
    ("mode", "results", "is_named"),
    [
        ("agent", [], True),
        ("agent", [make_record(2)], True),
        ("agent", [make_record(4)], False),
        ("agent", [REPEATED], True),
        ("repeat", [make_record(2)], True),
        ("repeat", [make_record(4)], False),
        ("script", [make_record(4)], True),
        ("script", [_checked("passed")], False),
    ],
)
def test_broken_run_is_named_until_another_replaces_it(
    tmp_path: Path, mode: str, results: list[dict[str, Any]], *, is_named: bool
) -> None:
    """Let nobody wait for a report that never comes, but do not change the result."""
    overview, before = _overview(tmp_path, *results, broken=(_broken(8, mode),)), _overview(tmp_path, *results)
    note = "/owner/fork/actions/runs/8): started 2026-01-03 01:00 UTC, but ended without a result."
    assert (note in overview.body) == is_named
    assert (overview.title, overview.labels) == (before.title, before.labels)


def test_newest_commit_is_accounted_for(tmp_path: Path) -> None:
    """Say whether the newest commit is being tested, could not be tested, or was forgotten."""
    run = make_record(1, commit=OLDER)
    assert "and its tests are running." in _overview(tmp_path, run, running=(REPEATING,)).body
    assert "which nobody has tested yet." in _overview(tmp_path, run).body
    times = {"started": "2026-01-03T01:00:00Z", "ended": "2026-01-03T02:00:00Z"}
    failed: dict[str, Any] = {**times, "conclusion": "failure"}
    attempts = [failed | {"run": run, "commit": commit} for run, commit in ((6, OLDER), (7, HEAD), (8, HEAD))]
    broken = tuple(_broken(attempt["run"], "repeat") for attempt in attempts)
    text = _overview(tmp_path, run, repeats=attempts, broken=broken).body
    assert re.search(
        r"\*\*could not be tested\*\*: \[attempt 1\]\(\S+/runs/7\) and \[attempt 2\]\(\S+/runs/8\) ended", text
    )
    assert [text.count(f"/runs/{number})") for number in (6, 7, 8)] == [1, 1, 1], "none is named twice"


def test_outdated_check_is_accounted_for(tmp_path: Path) -> None:
    """Say the same about the compatibility check, whether there are tests or not."""
    check = _checked("passed", commit=OLDER)
    failed: dict[str, Any] = {"checks": [ATTEMPT | {"conclusion": "failure"}]}
    link = r"\[attempt 1\]\(\S+/runs/7\) ended without a result\."
    alone, behind = (check,), (make_record(1), check)
    older = "The compatibility check is about an older commit"
    for runs, running, info, expected in (
        (alone, (CHECKING,), {}, r"The pull request is now at \S+, and its compatibility check is running\."),
        (alone, (), {}, r"The pull request is now at \S+, which nobody has checked yet\.\n"),
        (alone, (), failed, rf"The pull request is now at \S+, which \*\*could not be checked\*\*: {link}"),
        (behind, (CHECKING,), {}, rf"{older}, and is running again\."),
        # That one has begun before the newest commit was there.
        (behind, (CHECKING | {"commit": OLDER},), {}, rf"{older}\.\n"),
        (behind, (), failed, rf"{older}, because the newest one \*\*could not be checked\*\*: {link}"),
    ):
        assert re.search(expected, _overview(tmp_path, *runs, running=running, **info).body), expected
    assert older not in _overview(tmp_path, make_record(1), _checked("passed")).body


def test_problems_lead_to_their_logs(tmp_path: Path) -> None:
    """List each problem once, under the heading that fits its state."""
    described = {"title": "It `crashes`", "url": "https://github.com/o/r/issues/1", "tests": ["fixed"]}
    tests = [make_test("fixed", "failed"), make_test("open", "passed", "failed"), make_test("old", "known")]
    first = make_record(1, commit=OLDER, problems=[described], tests=tests)
    body = _overview(tmp_path, first, make_record(2, tests=[make_test("fixed", "passed")])).body
    sections = dict(re.findall(r"### ([^\n]+)\n\n(.*?)(?=\n\n###|\Z)", body, flags=re.DOTALL))
    assert sections["Open problems"] == (
        "- **`open` fails**<br>Shown by [`open`](https://example.org/open) on aarch64. What it checks: Reason of open"
    )
    assert sections["Fixed problems"].startswith("- It `crashes`: fixed since [`aaaaaaaaaa`]("), "with the title it had"
    assert sections["Old bugs"].endswith("\n\n- [`old`](https://example.org/old): Reason of old")
    assert "For a person to judge" not in sections, "empty sections are left out"
    assert sections["All runs"].index("2026-01-02") < sections["All runs"].index("2026-01-01"), "the newest first"


def test_open_problem_on_one_architecture_is_no_problem_on_the_other(tmp_path: Path) -> None:
    """Mark only the one that the pull request is to blame for, whatever the agent calls the test."""
    described = {"title": "It crashes", "url": "", "tests": ["a", "b"]}
    tests = [make_test("a", "failed", "known"), make_test("b", "known", "known")]
    body = _overview(tmp_path, make_record(1, problems=[described], tests=tests)).body
    rows = [line.split(" | ") for line in _section(body, "All tests").splitlines() if line.startswith("| `")]
    assert [[cell[:1] for cell in row[1:3]] for row in rows] == [["❌", "⚠️"[:1]], ["❌", "❌"]]


def test_fixed_problem_can_leave_an_old_bug(tmp_path: Path) -> None:
    """Say that it is fixed, although its test still fails with both builds on the other architecture."""
    described = {"title": "It crashes", "url": "", "tests": ["a", "b"]}
    tests = [make_test("a", "failed", "known"), make_test("b", "failed", "passed")]
    first = make_record(1, commit=OLDER, problems=[described], tests=tests)
    tests = [make_test("a", "passed", "known"), make_test("b", "passed", "passed")]
    overview = _overview(tmp_path, first, make_record(2, mode="repeat", tests=tests))
    assert "**Nothing new was found, 1 problem fixed** in" in overview.body
    assert _section(overview.body, "Fixed problems").startswith("- It crashes: fixed since [`aaaaaaaaaa`](")
    old = _section(overview.body, "Old bugs")
    assert old.endswith(" What they check:\n\n- [`a`](https://example.org/a): Reason of a"), "and not b, which passes"


def test_copied_results_say_where_they_come_from(tmp_path: Path) -> None:
    """Never show results of another pull request as if they were about this one."""
    other = {"repository": "owner/fork", "number": 9, "commit": OLDER}
    copied = make_record(1, **other, result="problems", tests=[make_test("a", "failed")])
    source = "[pull request 9](https://redirect.github.com/owner/fork/pull/9) of owner/fork"
    start = f"It started with the tests and results of {source}."
    body = _overview(tmp_path, copied).body
    assert re.search(rf"\*\*1 problem open\*\* in commit \S+ of {re.escape(source)}\. This is about \[pull req", body)
    assert start in body
    own = make_record(2, mode="repeat", tests=[make_test("a", "passed")])
    body = _overview(tmp_path, copied, own).body
    assert re.search(r"1 problem fixed\*\* in commit \S+, the newest one of \[pull request 7\]", body)
    assert start in body
    assert [source in line for line in _section(body, "All runs").splitlines()[2:]] == [False, True]
    assert source not in _overview(tmp_path, own).body


def _section(body: str, title: str) -> str:
    """Find a section of the text."""
    return body.split(f"### {title}\n\n")[1].split("\n\n### ", maxsplit=1)[0]


def test_failure_that_nobody_can_repeat_needs_a_person(tmp_path: Path) -> None:
    """Do not take it for fixed only because another agent ran other tests."""
    stopped = STOPPED | {"result": "problems", "tests": [make_test("crash", "failed")]}
    overview = _overview(tmp_path, stopped)
    assert overview.summary == "1 problem"
    assert "The agent stopped before it had run all tests that it wanted to." in overview.body
    overview = _overview(tmp_path, stopped, make_record(2))
    assert overview.summary == "needs a review"
    assert "**A person has to judge 1 finding** in" in overview.body
    assert _section(overview.body, "For a person to judge") == (
        "- `crash` fails. The test was not saved, because its agent stopped early or its text is held back. "
        "([log](https://example.org/crash))"
    )
    assert "Open problems" not in overview.body
    assert "| `crash` | ⚠️ [passed](https://example.org/crash) |" in overview.body, "the sample has no other outcome"
    tested = make_record(3, tests=[make_test("crash", "passed")])
    assert _overview(tmp_path, stopped, make_record(2), tested).summary == "nothing new found"


def test_commit_has_to_pass_every_saved_test(tmp_path: Path) -> None:
    """Do not approve it because of a run that did not know one of them, or whose VMs broke."""
    _save(tmp_path, "a", "b")
    first = make_record(1, commit=OLDER, tests=[make_test("a", "passed"), make_test("b", "passed")])
    overview = _overview(tmp_path, first, make_record(2))
    assert (overview.summary, overview.result) == ("not finished", "unclear")
    assert "2 tests have no result for this commit yet." in overview.body
    again = make_record(3, mode="repeat", tests=[make_test("a", "passed"), make_test("b", "unknown")])
    assert "1 test has no result for this commit yet." in _overview(tmp_path, first, again).body
    last = make_record(4, mode="repeat", tests=[make_test("b", "passed")])
    assert _overview(tmp_path, first, again, last).summary == "nothing new found"
    assert "no result for this commit" not in _overview(tmp_path, first).body, "the first sentences say that already"
    assert _overview(tmp_path, _checked("passed")).summary == "not finished", "somebody can copy tests that never ran"


def test_text_without_foreign_parts(tmp_path: Path) -> None:
    """Have something to fall back on if GitHub would link to something in the usual text."""
    foreign = {"title": "Foreign", "url": "https://example.org/foreign", "tests": ["foreign"]}
    record = make_record(1, headline="Foreign", problems=[foreign], tests=[make_test("foreign", "failed")])
    overview = _overview(tmp_path, record, _checked("unclear", headline="Foreign"), title="Foreign")
    assert overview.own_text.startswith("<!-- pull-request-status microsoft/azurelinux 7 -->\n**1 problem open** in")
    assert "oreign" not in overview.own_text


def test_changes_are_measured_against_earlier_commits(tmp_path: Path) -> None:
    """Say what a new commit has fixed and what it has broken, but not what a second run found in the same one."""
    first = make_record(1, commit=OLDER, tests=[make_test("a", "failed"), make_test("b", "failed")])
    second = make_record(2, commit=OLDER, tests=[make_test("c", "failed")])
    overview = _overview(tmp_path, first, second)
    assert "**3 problems open** in" in overview.body
    assert "New: " not in overview.body

    levels = {"a": "passed", "b": "failed", "c": "known", "d": "failed"}
    third = make_record(3, mode="repeat", tests=[make_test(name, level) for name, level in levels.items()])
    body = _overview(tmp_path, first, second, third).body
    assert "**3 problems open, 1 fixed, 1 new** in" in body
    marked = [line for line in _section(body, "Open problems").splitlines() if line.startswith("- New: ")]
    assert [line.split("**")[1] for line in marked] == ["`d` fails"]

    levels = dict.fromkeys("abc", "passed")
    fourth = make_record(4, mode="repeat", tests=[make_test(name, level) for name, level in levels.items()])
    assert "**Nothing new was found, 3 problems fixed** in" in _overview(tmp_path, first, second, fourth).body

    breaks = _checked("problems", problems=[{"title": "x", "url": "", "tests": []}])
    older = breaks | {"commit": OLDER, "started": "2026-01-01T00:00:00Z", "problems": []}
    assert "**1 problem open, none fixed, 1 new** in" in _overview(tmp_path, make_record(1), older, breaks).body


def test_finding_of_the_compatibility_check_can_be_fixed(tmp_path: Path) -> None:
    """Say so, but only if the check could look at everything."""
    gone = _checked("problems", problems=[{"title": "`lib.so` is gone", "url": "", "tests": []}])
    first = gone | {"commit": OLDER, "started": "2026-01-01T00:00:00Z"}
    overview = _overview(tmp_path, make_record(1), first, _checked("passed"))
    assert "**Nothing new was found, 1 problem fixed** in" in overview.body
    assert _section(overview.body, "Fixed problems").startswith("- `lib.so` is gone: fixed since [`aaaaaaaaaa`](")
    unfinished = _overview(tmp_path, make_record(1), first, _checked("unclear", complete=False))
    assert unfinished.summary == "not finished"
    assert "Fixed problems" not in unfinished.body
    nothing = _overview(tmp_path, make_record(1), first, _checked("passed", verdict=records.NOTHING))
    assert (nothing.summary, nothing.fixed) == ("nothing new found", []), "Azure Linux can have the same problem by now"
    back = [first, _checked("passed", started="2026-01-02T00:00:00Z"), gone]
    assert "Fixed problems" not in _overview(tmp_path, make_record(1), *back).body, "it came back"


def test_other_tools_can_rely_on_the_issue(tmp_path: Path) -> None:
    """Keep these parts as they are. If one has to change, talk to the team of Coast Guard first."""
    tests = make_record(1, commit=OLDER, headline="1 of 1 tests failed", result="problems", tests=FAILED["tests"])
    check = _checked("passed", headline="PASS: Nothing is wrong.")
    overview = _overview(tmp_path, tests, check, running=(REPEATING,))
    assert overview.body.split("\n", maxsplit=1)[0] == "<!-- pull-request-status microsoft/azurelinux 7 -->"
    assert LABELS.keys() == {"pr-status", "problems", "unclear", "passed", "outdated", "running"}
    assert overview.labels == {"pr-status", "problems", "outdated", "running"}
    assert overview.is_open
    names = "| Package tests |", "| Compatibility |"
    rows = [line.split(" | ") for line in overview.body.splitlines() if line.startswith(names)]
    commit = "https://redirect.github.com/microsoft/azurelinux/commit/"
    assert [row[:4] for row in rows] == [
        [
            "| Package tests",
            "❌ 1 of 1 tests failed",
            f"[`bbbbbbbbbb`]({commit}{OLDER}) (older)",
            "2026-01-01 00:00 UTC",
        ],
        ["| Compatibility", "✅ PASS: Nothing is wrong.", f"[`aaaaaaaaaa`]({commit}{HEAD})", "2026-01-05 00:00 UTC"],
    ]
    report, logs = "https://github.com/owner/fork/issues/5#1", "https://redirect.github.com/owner/fork/logs/1"
    assert rows[0][4] == f"[Report]({report}) · [Logs]({logs}) |"
    assert "\n| Package tests | not run |" in _overview(tmp_path, check).body


def test_all_tests_are_listed(tmp_path: Path) -> None:
    """Answer which tests have run, with the newest result that says something."""
    first = make_record(1, commit=OLDER, tests=[make_test("fine", "passed"), make_test("odd", "failed", "passed")])
    lost = make_test("odd", "passed", "unknown", reason="")
    lost["results"]["aarch64"]["pull-request"] = None
    body = _overview(tmp_path, first, make_record(2, tests=[make_test("a", "known"), lost])).body
    rows = [line.split(" | ") for line in _section(body, "All tests").splitlines() if line.startswith("| `")]
    assert [row[0] for row in rows] == ["| `a`", "| `fine`", "| `odd`"], "the worst first, and then in their order"
    assert [cell[:1] for cell in rows[2][1:3]] == ["✅", "✅"], "the lost result does not hide the one before"
    assert rows[2][3].count("[`") == 2, "the two results are about different commits"  # noqa: PLR2004 - as said
    assert rows[2][4] == "Reason of odd |", "also if the newest run holds it back"
    assert rows[1][2] == "not run"


def test_unstable_test_is_marked(tmp_path: Path) -> None:
    """Show a race that the pull request may have brought, without calling it a problem."""
    race = make_test("race", "passed", "passed")
    race["results"]["aarch64"]["unstable"] = {
        "pull-request": "failed",
        "published": "passed",
        "level": "failed",
        "log": "https://example.org/other",
    }
    tests = [make_test("fine", "passed"), make_test("old", "known"), race, make_test("broken", "failed")]
    overview = _overview(tmp_path, make_record(1, tests=tests))
    rows = [line.split(" | ") for line in _section(overview.body, "All tests").splitlines() if line.startswith("| `")]
    assert [row[0] for row in rows] == ["| `broken`", "| `race` (unstable)", "| `old`", "| `fine`"]
    both = "✅ [passed](https://example.org/race)<br>❌ [failed, published: passed](https://example.org/other)"
    assert rows[1][2] == both, "with both logs"
    assert overview.summary == "1 problem", "the second result counts"


def test_run_for_an_older_commit_does_not_win(tmp_path: Path) -> None:
    """Show the results for the newest commit, also if an older one was still being tested."""
    late = make_record(2, commit=OLDER, result="problems", tests=[make_test("new", "failed")])
    overview = _overview(tmp_path, make_record(1), late)
    assert overview.title == "✅ nothing new found: PR 7 fix(foo): bar"
    assert overview.newest["tests"]["run"] == 1


def test_person_has_to_start_what_is_not_trusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Say what to do with a new commit that nothing tests by itself."""
    monkeypatch.setattr(records, "REPEAT", tmp_path / "repeat.yml")
    records.REPEAT.touch()
    changes = "[the changes](https://redirect.github.com/microsoft/azurelinux/pull/7/files)"
    run = make_record(1, commit=OLDER)
    text = _overview(tmp_path, run, trusted=False).body
    assert f"**look at {changes} first**, then start [Test Upstream Pull Request](" in text, "no test was saved"
    _save(tmp_path, "new")
    start = "[Repeat Pull Request Tests](https://redirect.github.com/owner/fork/actions/workflows/repeat.yml)"
    order = f"**look at {changes} first**, then start {start} with `7`."
    text = _overview(tmp_path, run, trusted=False).body
    assert order in text
    assert "by themselves" not in text
    assert order not in _overview(tmp_path, run).body, "Pull Request Status will start it"
    assert order not in _overview(tmp_path, make_record(1), trusted=False).body, "it has been tested"
    check = f"[Check Compatibility](https://redirect.github.com/owner/fork/actions/workflows/{records.CHECK})"
    order = f"**look at {changes} first**, then start "
    for runs, workflows in (
        ((run, _checked("passed", commit=OLDER)), f"{start} and {check}"),
        ((run, _checked("passed")), start),
        ((make_record(1), _checked("passed", commit=OLDER)), check),
        ((_checked("passed", commit=OLDER),), check),
    ):
        assert f"{order}{workflows} with `7`." in _overview(tmp_path, *runs, trusted=False).body
        assert order not in _overview(tmp_path, *runs).body
    both = run, _checked("passed", commit=OLDER)
    text = _overview(tmp_path, *both, running=(CHECKING,), trusted=False).body
    assert f"{order}{start} with `7`." in text, "somebody has started the other one already"
    warning = f"**Look at {changes} before you start anything.**"
    assert warning in _overview(tmp_path, _checked("passed"), trusted=False).body, "that check runs nothing"
    assert warning not in _overview(tmp_path, _checked("passed")).body


def test_repeats_are_only_promised_if_there_are_any(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The workflow comes later than this one, and a merged pull request gets no new commits."""
    monkeypatch.setattr(records, "REPEAT", tmp_path / "repeat.yml")
    promise = "After a new commit, the tests of the earlier runs repeat by themselves"
    assert promise not in _overview(tmp_path, make_record(1)).body
    records.REPEAT.touch()
    assert promise not in _overview(tmp_path, make_record(1)).body, "no test was saved"
    _save(tmp_path, "new")
    assert promise in _overview(tmp_path, make_record(1)).body
    assert promise not in _overview(tmp_path, make_record(1), state="merged").body
    promise = "After a new commit, the compatibility check repeats by itself"
    assert promise not in _overview(tmp_path, make_record(1)).body, "nobody has checked it"
    assert promise in _overview(tmp_path, _checked("passed")).body
    assert promise not in _overview(tmp_path, _checked("passed"), trusted=False).body
    assert promise not in _overview(tmp_path, _checked("passed"), state="merged").body


def test_text_fits_into_an_issue(tmp_path: Path) -> None:
    """Keep the issue up to date however much there is to say, and drop what matters least."""
    tests = [make_test(f"test-{number}", "passed", "passed", reason="x" * 250) for number in range(200)]
    broken = [make_test(f"broken-{number}", "failed", reason="x" * 250) for number in range(90)]
    findings = [{"title": f"{number} {'x' * 280}", "url": "", "tests": []} for number in range(400)]
    check = _checked("problems", problems=findings, review=findings)
    body = _overview(tmp_path, make_record(1, tests=[*tests, *broken]), *([check] * 40)).body
    github_limit = 65_536
    assert len(body) < github_limit
    assert "\n- 460 more, see the reports\n" in body, "of 90 failed tests and 400 findings"
    assert "| `broken-0` |" in body, "the table starts with the failures"
    assert re.search(r"\n\n\d+ more did not fit here\. See the reports\.\n\n</details>\n\n### All runs", body)


def test_link_to_the_dashboard_moves_nothing_else(tmp_path: Path) -> None:
    """Keep the parts of the issue that other tools rely on as they are."""
    before = _overview(tmp_path, FAILED, _checked("passed"), running=(REPEATING,))
    page = "https://owner.github.io/fork/microsoft/azurelinux/7.html"
    after = Overview(before.pull, before.running, trial=False, dashboard=page)
    assert (after.title, after.labels) == (before.title, before.labels)
    for old, new in ((before.body, after.body), (before.own_text, after.own_text)):
        start, end = new.split(f"\n\nThe [dashboard]({page}) shows all runs side by side.")
        assert start + end == old
    assert "\n| Compatibility |" in after.body.split(page)[0], "it comes after the table"


def test_title_stays_as_github_stores_it(tmp_path: Path) -> None:
    """Do not write the issue again in every pass."""
    names = [f"{'x' * length} {'y' * 60}" for length in range(200, 240)]
    titles = [_overview(tmp_path, make_record(1), title=name).title for name in names]
    assert titles == [title.strip() for title in titles], "wherever the title is cut"


@pytest.mark.parametrize(
    ("author", "trial", "shows_up"), [("Owner", False, True), ("x", False, False), ("owner", True, False)]
)
def test_only_own_pull_requests_are_mentioned(tmp_path: Path, author: str, *, trial: bool, shows_up: bool) -> None:
    """Leave the pull requests of other people alone, whatever the texts contain."""
    foreign = "@user owner/repo#1 https://github.com/o/r/pull/3 github.com/o/r/pull/4 <img src=x> </sub> | a\n# b"
    record = make_record(
        1,
        headline=foreign,
        problems=[{"title": foreign, "url": "https://github.com/o/r/issues/2", "tests": ["a"]}],
        tests=[
            make_test("a", "failed"),
            make_test("b", "failed", reason=foreign),
            make_test("c", "known", reason=foreign),
        ],
    )
    check = _checked("unclear", headline=foreign, review=[{"title": foreign}])
    overview = _overview(tmp_path, record, check, title=foreign, author=author, trial=trial)
    body = overview.body.replace("https://github.com/owner/fork/issues/5#", "")
    live = re.findall(
        r"(?<![a-z0-9])@[a-z0-9]|\S*#\d+|https?://github\.com\S*|<(?!/?(?:br|details|sub|summary)>|!-- pull)[a-z/!]",
        body,
    )
    assert live == (["microsoft/azurelinux#7"] if shows_up else [])
    assert "o/r/pull/4" not in body, "GitHub links to that, too"
    assert re.findall(r"@[a-z]|#\d", overview.title) == [], "the title shows up on the pull request too"
    rows = [line for line in body.splitlines() if line.startswith("| ")]
    assert {len(re.findall(r"(?<!\\)\|", row)) for row in rows} == {5, 6}, "both tables keep their columns"
    assert overview.title.startswith("Trial: ") == trial


def test_issue_closes_with_the_pull_request(tmp_path: Path) -> None:
    """Keep a merged pull request with problems findable."""
    overview = _overview(tmp_path, FAILED, state="merged")
    assert not overview.is_open
    assert "problems" in overview.labels
    assert "The pull request is merged." in overview.body
