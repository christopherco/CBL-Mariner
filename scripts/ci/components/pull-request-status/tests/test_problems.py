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
        "attempt": 1,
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


def _version(run: dict[str, Any], scripts: str, origin: str = "repeated") -> dict[str, Any]:
    """Say which version of its tests a run had, or which one on each architecture."""
    for test in run["tests"]:
        test["origin"] = origin
        for result, script in zip(test["results"].values(), scripts.split() * 2, strict=False):
            result["script"] = script
    return run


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


def test_old_version_of_a_test_does_not_hide_what_the_new_one_shows() -> None:
    """Count the correction of an agent, although a repeat that did not know it has started later."""
    corrected = _version(_run(2, a="failed"), "new", "changed")
    assert _states(corrected, _version(_run(3, a="passed passed"), "old")) == {"`a` fails": "open"}
    assert _states(corrected, _version(_run(3, a="passed passed"), "new")) == {"`a` fails": "fixed"}
    wrong = _version(_run(3, a="failed"), "old")
    assert _states(_version(_run(2, a="passed"), "new", "changed"), wrong) == {}
    lost = _version(_run(2, a="unknown"), "new", "changed")
    assert _states(lost, wrong) == {"`a` fails": "open"}, "the new one has shown nothing"
    # A correction is also for an architecture that could not be tested.
    later = _version(_run(3, a="passed failed"), "new"), _version(_run(4, a="passed passed"), "old")
    assert _states(corrected, *later) == {"`a` fails": "open"}


def test_saved_version_that_ran_again_corrects_nothing() -> None:
    """Remember that the other architecture has a version of its own, although that could not be tested."""
    runs = _version(_run(1, a="passed passed"), "1", "new"), _version(_run(2, a="passed passed"), "1 2", "changed")
    again = _version(_run(3, a="passed"), "1", "changed")
    assert _states(*runs, again, _version(_run(4, a="passed failed"), "1 2")) == {"`a` fails": "open"}


def test_agent_that_did_not_know_a_correction_does_not_undo_it() -> None:
    """If two run in a row, the second one can repeat the old version, and run it itself elsewhere."""
    corrected = _version(_run(2, a="failed passed"), "2 1", "changed")
    late = _version(_run(3, a="passed passed"), "1", "changed")
    late["tests"][0]["results"]["x86_64"]["repeated"] = True
    assert _states(_version(_run(1, a="passed passed"), "1", "new"), corrected, late) == {"`a` fails": "open"}


def test_test_that_no_longer_applies_shows_no_problem() -> None:
    """Agree with the reports, in which a test that skips one architecture and passes on the other has passed."""
    first = _run(1, a="passed failed")
    assert _states(first, _run(2, a="passed skipped")) == {"`a` fails": "fixed"}
    assert _states(first, _run(2, a="failed skipped")) == {"`a` fails": "open"}
    assert _states(first, _run(2, a="known skipped")) == {"`a` fails": "open"}, "an old bug is no pass"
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
    for levels, state in (("skipped passed", "unconfirmed"), ("known", "unconfirmed"), ("failed", "open")):
        assert _states(*unconfirmed, _held_back(_run(3, a=levels))) == {"`a` fails": state}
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
    described = _run(2, _described("The fix does not work", "a"), a="known known")
    assert _states(old, described) == {"The fix does not work": "open"}


def test_old_failure_keeps_no_problem_open() -> None:
    """Blame the pull request only where a test fails only with it, and only until it passes there."""
    first = _run(1, a="failed known")
    assert _states(first, _run(2, a="known passed")) == {"`a` fails": "open"}, "it has not passed on x86_64"
    assert _states(first, _run(2, a="passed known")) == {"`a` fails": "old"}, "aarch64 never was its fault"
    first["problems"].append(_described("Crash", "a"))
    assert _states(first, _run(2, a="passed known")) == {"Crash": "old"}, "the agent did not mean aarch64"
    assert _states(first, _run(2, a="passed passed"), _run(3, a="known known")) == {"Crash": "old"}
    [problem] = problems.find([first, _run(2, a="passed known"), _run(3, a="passed passed"), _run(4, a="known")])
    assert (problem.is_fixed, problem.since["run"]) == (True, 2), "what is left never was its fault"
    renamed = _run(1, _described("Crash", "a"), a="known"), _run(2, _described("It crashes", "a"), a="unknown failed")
    assert problems.find(renamed)[0].architectures == ["x86_64", "aarch64"], "an earlier description still counts"
    [problem] = problems.find([_run(1, a="known failed")])
    assert (problem.tests, problem.architectures) == ({"a": "a-aarch64-1"}, ["aarch64"]), "the log that matters"


def test_description_is_about_what_its_own_run_shows() -> None:
    """Let no older failure on the other architecture decide what the agent means."""
    first = _run(1, _described("It crashes", "a"), a="failed known")
    second = _run(2, _described("The fix does not work", "a"), a="unknown known")
    assert _states(first, second, _run(3, a="passed known")) == {"The fix does not work": "open"}
    assert _states(first, second, _run(3, a="passed passed")) == {"The fix does not work": "fixed"}


def test_corrected_test_no_longer_blames_the_pull_request() -> None:
    """Do not keep a problem open forever that only a wrong test has shown."""
    wrong = _version(_run(1, a="failed"), "1", "new")
    corrected = _version(_run(2, a="known"), "2", "changed")
    assert _states(wrong, corrected) == {"`a` fails": "old"}
    assert not problems.find([wrong, corrected])[0].is_fixed, "it never was a problem"
    assert _states(wrong, _version(_run(2, a="unknown"), "2", "changed")) == {"`a` fails": "open"}, "it shows nothing"
    assert _states(wrong, _version(_run(2, a="known"), "1")) == {"`a` fails": "open"}, "that is the same version"


def test_lost_fix_is_no_old_bug() -> None:
    """Notice it, although the run did not know that an earlier commit had fixed this."""
    fixed = _version(_run(1, a="passed"), "1")
    fixed["tests"][0]["results"]["x86_64"]["published"] = "failed"
    skipped, lost = _version(_run(2, a="skipped passed"), "1"), _version(_run(3, a="known"), "1")
    assert _states(fixed, lost) == {"`a` fails": "open"}
    assert _states(fixed, skipped, lost, _version(_run(4, a="known"), "1")) == {"`a` fails": "open"}, "still lost"
    assert _states(fixed, _version(_run(3, a="known"), "2", "changed")) == {"`a` fails": "old"}, "another test"
    described = _version(_run(3, _described("The fix does not work", "a"), a="known known"), "1")
    partly = _version(_run(4, a="passed known"), "1")
    assert _states(fixed, described, partly) == {"The fix does not work": "open"}, "that can be about aarch64"
    fixed["tests"][0]["results"]["x86_64"]["published"] = "passed"
    assert _states(fixed, lost) == {"`a` fails": "old"}, "the published packages got it, too"


def test_failure_that_nobody_could_repeat_can_be_an_old_one() -> None:
    """Believe the next agent that tests the same. Without one, a person has to judge it."""
    lost = _held_back(_run(1, a="failed known"))
    assert _states(lost, _run(2, a="known known")) == {"`a` fails": "old"}
    assert not problems.find([lost, _run(2, a="known known")])[0].is_fixed, "it never was a problem"
    assert _states(lost, _run(2)) == {"`a` fails": "unconfirmed"}, "although it is an old one on aarch64"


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


def test_test_can_show_several_problems() -> None:
    """Lose none of them, unless a later agent describes what the same test shows in another way."""
    first = _run(1, _described("It hangs", "a"), _described("It crashes", "a", "b"), a="failed", b="failed")
    assert _states(first) == {"It hangs": "open", "It crashes": "open"}
    assert _states(first, _run(2, a="passed")) == {"It crashes": "open", "It hangs": "fixed"}
    later = _run(2, _described("It hangs or crashes", "a"), a="failed")
    assert _states(first, later) == {"It crashes": "open", "It hangs or crashes": "open"}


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
