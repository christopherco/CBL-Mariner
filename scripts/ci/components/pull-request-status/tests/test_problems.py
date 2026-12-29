# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check when a problem counts as fixed."""

from __future__ import annotations

from typing import Any

import problems


def _run(number: int, *described: dict[str, Any], **tests: str) -> dict[str, Any]:
    """Describe a run by the levels of its tests on x86_64 and aarch64, such as `failed passed`."""
    return {
        "workflow": "tests",
        "mode": "agent",
        "held_back": False,
        "run": number,
        "commit": f"commit-{number}",
        "started": f"2026-01-{number:02}T00:00:00Z",
        "finished": f"2026-01-{number:02}T00:00:00Z",
        "problems": list(described),
        "tests": [
            {
                "name": name,
                "origin": "new",
                "reason": f"Reason {number}",
                "results": {
                    arch: {
                        "pull-request": level,
                        "level": "unknown" if level == "skipped" else level,
                        "log": f"{name}-{arch}-{number}",
                    }
                    for arch, level in zip(("x86_64", "aarch64"), levels.split(), strict=False)
                },
            }
            for name, levels in tests.items()
        ],
    }


def _described(title: str, *tests: str) -> dict[str, Any]:
    """Describe a problem like the agent."""
    return {"title": title, "url": "https://example.org", "tests": list(tests)}


def _held_back(run: dict[str, Any]) -> dict[str, Any]:
    """Leave the text of the agent out."""
    return run | {"held_back": True}


def _states(*runs: dict[str, Any]) -> dict[str, str]:
    """Return the state of each problem."""
    return {problem.title: problem.state for problem in problems.find(runs)}


def test_newest_result_on_each_architecture_counts() -> None:
    """Call a problem fixed only when every place where it showed up has passed since."""
    first = _run(1, _described("Crash", "a", "b"), a="failed failed", b="failed", other="passed passed")
    assert _states(first) == {"Crash": "open"}
    assert _states(first, _run(2, a="passed passed")) == {"Crash": "open"}, "nobody tried b again"
    assert _states(first, _run(2, a="passed", b="passed")) == {"Crash": "open"}, "nobody tried aarch64 again"
    assert _states(first, _run(2, a="passed unknown", b="passed")) == {"Crash": "open"}, "no result is no pass"
    fixed = _run(2, a="passed passed", b="passed")
    assert _states(first, fixed) == {"Crash": "fixed"}
    assert _states(fixed, first) == {"Crash": "fixed"}, "in the order in which they started"
    assert _states(first, fixed, _run(3, b="failed")) == {"Crash": "open"}, "it can come back"


def test_newest_commit_counts_more_than_a_later_run() -> None:
    """Do not bring a problem back if a pull request returns to an older commit."""
    runs = [_run(1, a="passed"), _run(2, a="failed")]
    assert {problem.state for problem in problems.find(runs, "commit-1")} == {"fixed"}
    assert problems.newest(runs, "commit-1")["a"]["results"]["x86_64"]["level"] == "passed"
    assert {problem.state for problem in problems.find(runs, "commit-3")} == {"open"}, "nobody has tested that yet"


def test_slow_run_for_an_older_commit_fixes_nothing() -> None:
    """Go by the order of the commits, not by how long their tests took."""
    slow = _run(1, a="passed") | {"finished": "2026-01-09T00:00:00Z"}
    assert _states(slow, _run(2, a="failed")) == {"`a` fails": "open"}


def test_test_that_no_longer_applies_shows_no_problem() -> None:
    """Agree with the reports, in which a test that skips one architecture and passes on the other has passed."""
    first = _run(1, a="passed failed")
    assert _states(first, _run(2, a="passed skipped")) == {"`a` fails": "fixed"}
    assert _states(first, _run(2, a="failed skipped")) == {"`a` fails": "open"}
    assert _states(first, _run(2, a="skipped skipped")) == {"`a` fails": "open"}, "it has passed nowhere"


def test_failure_that_nobody_can_repeat_counts_until_another_agent_has_finished() -> None:
    """Do not hide what an agent found before it stopped early, but do not keep it open forever."""
    stopped = _held_back(_run(1, a="failed"))
    assert _states(stopped) == {"`a` fails": "open"}
    assert _states(stopped, _run(2) | {"mode": "repeat"}) == {"`a` fails": "open"}, "that looks for nothing new"
    assert _states(stopped, _held_back(_run(2))) == {"`a` fails": "open"}, "that did not finish either"
    assert _states(stopped, _run(2)) == {"`a` fails": "unconfirmed"}
    assert problems.newest([stopped, _run(2)], "")["a"]["results"]["x86_64"]["level"] == "unconfirmed"
    assert _states(stopped, _run(2), _run(3, a="failed")) == {"`a` fails": "open"}
    assert _states(stopped, _run(2, a="passed")) == {"`a` fails": "fixed"}


def test_test_that_nobody_checked_closes_no_problem() -> None:
    """An agent that something in the pull request has misled could make every test pass."""
    first, misled = _run(1, a="failed"), _held_back(_run(2, a="passed"))
    assert _states(first, misled) == {"`a` fails": "open"}
    assert _states(first, _held_back(_run(2, a="failed")), _run(3)) == {"`a` fails": "open"}
    unconfirmed = [_held_back(_run(1, a="failed")), _run(2)]
    assert _states(*unconfirmed, _held_back(_run(3, a="skipped passed"))) == {"`a` fails": "unconfirmed"}
    misled["tests"][0]["origin"] = "repeated"
    assert _states(first, misled) == {"`a` fails": "fixed"}, "it ran before the agent"


def test_problem_stays_open_when_the_published_packages_get_it_too() -> None:
    """Do not let a problem disappear because the pull request was released."""
    first = _run(1, a="failed")
    assert _states(first, _run(2, a="known")) == {"`a` fails": "open"}
    assert _states(first, _run(2, a="known"), _run(3, a="passed")) == {"`a` fails": "fixed"}


def test_old_failure_counts_only_if_the_agent_calls_it_a_problem() -> None:
    """Do not blame the pull request for old bugs, but for a fix that does not work."""
    old = _run(1, a="known known")
    assert _states(old) == {"`a` fails": "old"}
    assert _states(old, _run(2, a="passed passed")) == {}, "it never was a problem"
    assert _states(old, _run(2, a="failed known")) == {"`a` fails": "open"}, "now it is one"
    assert _states(_run(1, _described("The fix does not work", "a"), a="known")) == {"The fix does not work": "open"}
    assert _states(old, _run(2, _described("The fix does not work", "a"))) == {"The fix does not work": "open"}


def test_every_failure_belongs_to_one_problem() -> None:
    """Count what several tests show once, and what nobody described, too."""
    runs = [
        _run(
            1,
            _described("First", "a", "b"),
            _described("Unproven", "fine", "missing"),
            a="failed",
            b="failed",
            fine="passed",
        ),
        _run(2, _described("Second", "b", "c"), c="failed", d="passed failed"),
    ]
    found = {problem.title: problem for problem in problems.find(runs)}
    assert {title: list(problem.tests) for title, problem in found.items()} == {
        "First": ["a"],
        "Second": ["b", "c"],
        "`d` fails": ["d"],
    }, "the newest description counts"
    assert found["First"].reason is None, "it has a description"
    assert (found["`d` fails"].reason, found["`d` fails"].architectures) == ("Reason 2", ["aarch64"])


def test_same_title_is_the_same_problem() -> None:
    """Count a problem once if two runs found it with different tests."""
    first, second = _run(1, _described("Crash", "a"), a="failed"), _run(2, _described("Crash", "b"), b="failed")
    second["problems"][0]["url"] = ""
    [problem] = problems.find([first, second])
    assert list(problem.tests) == ["a", "b"]
    assert problem.url == "https://example.org", "the only explanation there is"
    assert _states(first, second, _run(3, a="passed")) == {"Crash": "open"}
    assert _states(first, second, _run(3, a="passed", b="passed")) == {"Crash": "fixed"}


def test_problem_leads_to_the_runs_and_logs_that_matter() -> None:
    """Say since when it is as it is, and link to the newest log of a failure."""
    runs = [
        _run(1, _described("Crash", "a"), a="failed failed"),
        _run(2, a="passed failed"),
        _run(3, a="passed passed"),
        _run(4, a="passed passed"),
    ]
    [still_open] = problems.find(runs[:2])
    assert (still_open.found["run"], still_open.since["run"]) == (1, 1)
    assert (still_open.tests, still_open.architectures) == ({"a": "a-aarch64-2"}, ["aarch64"])
    [fixed] = problems.find(runs)
    assert (fixed.found["run"], fixed.since["run"]) == (1, 3), "it has been fixed for a while"
