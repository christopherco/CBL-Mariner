# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Find out which problems the tests of a pull request found, and which of them are still there.

This works on the records of its runs, in the form that `report.py status` writes.

A problem is a test that failed only with the packages of the pull request, or what an agent
described and showed with failing tests. It is open until these tests pass on every
architecture where that happened, even if the published packages have it too by then. Other
tests that fail with the published packages too are old failures. The pull request is not to
blame for them.

If an agent stopped early or its text is held back, nobody has checked its tests, and their
scripts are not saved. So their passes prove nothing, and nobody can repeat their failures.
Those are problems until another agent has finished. If that did not run the same test, they
are unconfirmed, and a person has to judge them.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Container, Iterable, Sequence

STATES = ("open", "unconfirmed", "old", "fixed")
# What a result says about the pull request, from the worst to the best. An `unknown` one says
# nothing, and a `known` failure happens with the published packages too.
ICONS = {"failed": "❌", "unknown": "⚠️", "unconfirmed": "⚠️", "known": "⚠️", "passed": "✅"}


def label(candidate: str | None, published: str | None) -> str:
    """Name an outcome, together with the one with the published packages unless both passed."""
    if candidate is None:
        return "no result"
    if published is None or candidate == published == "passed":
        return candidate
    return f"{candidate}, published: {published}"


def in_order(runs: Iterable[dict[str, Any]], head: str) -> list[dict[str, Any]]:
    """Sort runs by how much they count. A slow run for an older commit can finish after one for a newer commit."""
    return sorted(runs, key=lambda run: (run["commit"] == head, run["started"], run["finished"]))


def version(script: bytes) -> str:
    """Name the version of a script in a record."""
    return hashlib.sha256(script).hexdigest()


def is_unchecked(run: dict[str, Any], test: dict[str, Any]) -> bool:
    """Tell whether a test comes from an agent whose text is missing or held back."""
    return run["held_back"] and test["origin"] in {"new", "changed"}


def _versions(runs: Iterable[dict[str, Any]]) -> dict[str, dict[str, str | None]]:
    """Find the version of each test that the last agent has saved, by architecture."""
    found: dict[str, dict[str, str | None]] = {}
    for run in sorted(runs, key=lambda run: run["started"]):
        for test in run["tests"]:
            if run["held_back"] or test["origin"] not in {"new", "changed"}:
                continue
            scripts = {arch: result.get("script") for arch, result in test["results"].items()}
            # If it has only run the saved ones again, that corrects nothing on an architecture that is missing.
            if not scripts.items() <= found.get(test["name"], {}).items():
                found[test["name"]] = scripts
    return found


def _counts(result: dict[str, Any], earlier: dict[str, Any], *, has_result: bool) -> bool:
    """Tell whether a result says more than the one before. `has_result`: the test has one on some architecture."""
    if result["unchecked"]:
        if result["level"] == "failed":
            return earlier["level"] != "failed"
        # A failure with both builds does not explain one that only the pull request had.
        return result["level"] == "known" and earlier["level"] not in {"failed", "unconfirmed"}
    if earlier["current"] and not result["current"]:
        # A repeat that had started before an agent corrected the test must not hide what the correction shows.
        return False
    # If it skips itself on one architecture only, it does not apply there anymore.
    return result["level"] != "unknown" or (result["pull-request"] == "skipped" and has_result)


def _add(
    found: dict[tuple[str, str], dict[str, Any]],
    run: dict[str, Any],
    names: Container[str],
    versions: dict[str, dict[str, str | None]],
) -> None:
    """Add the results of some tests from the next run, unless they say less than the earlier ones."""
    for test in run["tests"]:
        if test["name"] not in names:
            continue
        has_result = any(result["level"] != "unknown" for result in test["results"].values())
        scripts = versions.get(test["name"], {})
        for arch, result in test["results"].items():
            key = test["name"], arch
            # A correction is also for an architecture that could not be tested.
            script = scripts.get(arch, next(iter(scripts.values()), None))
            unchecked = is_unchecked(run, test)
            # Whether it comes from the version that is saved.
            current = not unchecked and script is not None and result.get("script") == script
            details = {"commit": run["commit"], "unchecked": unchecked, "current": current}
            earlier = found.get(key, {"level": "unknown", "current": False})
            counts = _counts(result | details, earlier, has_result=has_result)
            if counts or key not in found:
                found[key] = result | details | {"current": current and counts}
    if run["mode"] == "agent" and not run["held_back"]:
        for key, result in found.items():
            if result["unchecked"] and result["level"] == "failed":
                found[key] = result | {"level": "unconfirmed"}


def newest(runs: Iterable[dict[str, Any]], head: str) -> dict[str, dict[str, Any]]:
    """Return each test with its reason, and its newest result and the commit of that on each architecture."""
    tests: dict[str, dict[str, Any]] = {}
    found: dict[tuple[str, str], dict[str, Any]] = {}
    runs = in_order(runs, head)
    versions = _versions(runs)
    for run in runs:
        for test in run["tests"]:
            entry = tests.setdefault(test["name"], {"reason": "", "results": {}})
            entry["reason"] = test["reason"] or entry["reason"]
        _add(found, run, tests, versions)
    for (name, arch), result in found.items():
        tests[name]["results"][arch] = result
    return tests


@dataclass(frozen=True)
class Problem:
    """Something that goes wrong."""

    title: str
    # What the test checks, if nobody described the problem.
    reason: str | None
    # An explanation elsewhere, if there is one.
    url: str
    # The tests that show it. Those that still fail come with their newest log.
    tests: dict[str, str]
    # Where they still fail.
    architectures: list[str]
    state: str
    # Whether nothing is left of what the pull request was to blame for. Old failures can remain.
    is_fixed: bool
    # The first run that had it, and the one that brought it into its current state or fixed it.
    found: dict[str, Any]
    since: dict[str, Any]


@dataclass
class _Group:
    """Tests that show the same problem."""

    title: str
    reason: str | None = None
    url: str = ""
    tests: list[str] = field(default_factory=list)


def _groups(runs: Sequence[dict[str, Any]]) -> list[_Group]:
    """Sort all tests that ever failed into the problems that they show. The newest description counts."""
    described: dict[str, _Group] = {}
    owners: dict[str, _Group] = {}
    for run in runs:
        for problem in run["problems"]:
            group = described.setdefault(problem["title"], _Group(problem["title"]))
            group.url = problem["url"] or group.url
            owners.update(dict.fromkeys(problem["tests"], group))
    groups = list(described.values())
    failures = {
        test["name"]: test
        for run in runs
        for test in run["tests"]
        if {"failed", "known"} & {result["level"] for result in test["results"].values()}
    }
    for name, test in failures.items():
        if name not in owners:
            owners[name] = _Group(f"`{name}` fails", reason=test["reason"])
            groups.append(owners[name])
        owners[name].tests.append(name)
    return [group for group in groups if group.tests]


def _blamed(results: dict[tuple[str, str], dict[str, Any]], run: dict[str, Any]) -> set[tuple[str, str]]:
    """Find where the pull request is to blame: what fails only with it, and what the agent of a run describes."""
    levels = {key: result["level"] for key, result in results.items() if not result["unchecked"]}
    caused = {key for key, level in levels.items() if level == "failed"}
    # If a test fails only with the pull request on one architecture, the agent means that one.
    named = {name for problem in run["problems"] for name in problem["tests"]} - {name for name, _ in caused}
    return caused | {(name, arch) for (name, arch), level in levels.items() if level == "known" and name in named}


def _follow(
    group: _Group, runs: Sequence[dict[str, Any]], versions: dict[str, dict[str, str | None]]
) -> Problem | None:
    """Go through the runs to find out what became of a problem."""
    results: dict[tuple[str, str], dict[str, Any]] = {}
    blamed: set[tuple[str, str]] = set()
    is_fixed = False
    places: dict[str, set[tuple[str, str]]] = {}
    states = []
    for run in runs:
        _add(results, run, group.tests, versions)
        levels = {key: result["level"] for key, result in results.items()}
        failing = {key for key, level in levels.items() if level not in {"passed", "unknown"}}
        blamed |= _blamed(results, run)
        is_fixed = is_fixed or not blamed <= failing
        # Where it has passed since, another failure with both builds is an old one.
        blamed &= failing
        places = {
            "open": blamed | {key for key in failing if levels[key] == "failed"},
            "unconfirmed": {key for key in failing if levels[key] == "unconfirmed"},
            "old": failing,
        }
        states.append(next((state for state, found in places.items() if found), "fixed"))
    state = states[-1]
    if state == "fixed" and "open" not in states:
        return None
    same = {"old", "fixed"} if state in {"old", "fixed"} else {state}
    logs = {key: result["log"] for key, result in results.items() if key in places.get(state, ())}
    return Problem(
        title=group.title,
        reason=group.reason,
        url=group.url,
        tests={name: next((log for (test, _), log in logs.items() if test == name), "") for name in group.tests},
        architectures=sorted({arch for _, arch in logs}, reverse=True),
        state=state,
        is_fixed=state == "fixed" or (state == "old" and is_fixed),
        found=runs[next(index for index, then in enumerate(states) if then != "fixed")],
        since=runs[next(index for index in range(len(states)) if same.issuperset(states[index:]))],
    )


def find(runs: Iterable[dict[str, Any]], head: str = "") -> list[Problem]:
    """Find all problems, sorted by their state and then in the order in which they were found.

    What was found in the newest commit, `head`, counts more than what is known about older ones.
    """
    runs = in_order((run for run in runs if run["workflow"] == "tests"), head)
    versions = _versions(runs)
    found = [problem for group in _groups(runs) if (problem := _follow(group, runs, versions))]
    return sorted(found, key=lambda problem: (STATES.index(problem.state), problem.found["finished"]))
