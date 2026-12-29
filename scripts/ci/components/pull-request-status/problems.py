# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Find out which problems the tests of a pull request found, and which of them are still there.

This works on the records of its runs, in the form that `report.py status` writes.

A problem is a test that failed only with the packages of the pull request, or what an agent
described and showed with failing tests. It is open until the newest results of all its tests
are passes, even if the published packages have it too by then. Other tests that fail with
the published packages too are old failures. The pull request is not to blame for them.

If an agent stopped early or its text is held back, nobody has checked its tests, and their
scripts are not saved. So their passes prove nothing, and nobody can repeat their failures.
Those are problems until another agent has finished. If that did not run the same test, they
are unconfirmed, and a person has to judge them.
"""

from __future__ import annotations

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


def is_unchecked(run: dict[str, Any], test: dict[str, Any]) -> bool:
    """Tell whether a test comes from an agent whose text is missing or held back."""
    return run["held_back"] and test["origin"] in {"new", "changed"}


def _add(found: dict[tuple[str, str], dict[str, Any]], run: dict[str, Any], names: Container[str]) -> None:
    """Add the results of some tests from the next run, unless they say less than the earlier ones."""
    for test in run["tests"]:
        if test["name"] not in names:
            continue
        unchecked = is_unchecked(run, test)
        has_result = any(result["level"] != "unknown" for result in test["results"].values())
        for arch, result in test["results"].items():
            key = test["name"], arch
            # If it skips itself on one architecture only, it does not apply there anymore.
            says_something = result["level"] != "unknown" or (result["pull-request"] == "skipped" and has_result)
            if unchecked and (result["level"] in {"passed", "unknown"} or found.get(key, {}).get("level") == "failed"):
                says_something = False
            if says_something or key not in found:
                found[key] = result | {"commit": run["commit"], "unchecked": unchecked}
    if run["mode"] == "agent" and not run["held_back"]:
        for key, result in found.items():
            if result["unchecked"] and result["level"] == "failed":
                found[key] = result | {"level": "unconfirmed"}


def newest(runs: Iterable[dict[str, Any]], head: str) -> dict[str, dict[str, Any]]:
    """Return each test with its reason, and its newest result and the commit of that on each architecture."""
    tests: dict[str, dict[str, Any]] = {}
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for run in in_order(runs, head):
        for test in run["tests"]:
            entry = tests.setdefault(test["name"], {"reason": "", "results": {}})
            entry["reason"] = test["reason"] or entry["reason"]
        _add(found, run, tests)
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
    # The first run that had it, and the one that brought it into its current state.
    found: dict[str, Any]
    since: dict[str, Any]


@dataclass
class _Group:
    """Tests that show the same problem."""

    title: str
    reason: str | None = None
    url: str = ""
    tests: list[str] = field(default_factory=list)
    # Runs in which the agent called it a problem.
    described_in: list[int] = field(default_factory=list)


def _groups(runs: Sequence[dict[str, Any]]) -> list[_Group]:
    """Sort all tests that ever failed into the problems that they show. The newest description counts."""
    described: dict[str, _Group] = {}
    owners: dict[str, _Group] = {}
    for run in runs:
        for problem in run["problems"]:
            group = described.setdefault(problem["title"], _Group(problem["title"]))
            group.url = problem["url"] or group.url
            group.described_in.append(run["run"])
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


def _follow(group: _Group, runs: Sequence[dict[str, Any]]) -> Problem | None:
    """Go through the runs to find out what became of a problem."""
    results: dict[tuple[str, str], dict[str, Any]] = {}
    is_problem = False
    states = []
    for run in runs:
        _add(results, run, group.tests)
        failures = {result["level"] for result in results.values()} - {"passed", "unknown"}
        is_problem = is_problem or "failed" in failures or run["run"] in group.described_in
        if not failures:
            states.append("fixed")
        elif failures == {"unconfirmed"}:
            states.append("unconfirmed")
        else:
            states.append("open" if is_problem else "old")
    state = states[-1]
    if state == "fixed" and "open" not in states:
        return None
    failing = {key: result["log"] for key, result in results.items() if result["level"] not in {"passed", "unknown"}}
    return Problem(
        title=group.title,
        reason=group.reason,
        url=group.url,
        tests={name: next((log for (test, _), log in failing.items() if test == name), "") for name in group.tests},
        architectures=sorted({arch for _, arch in failing}, reverse=True),
        state=state,
        found=runs[next(index for index, then in enumerate(states) if then != "fixed")],
        since=runs[next(index for index in range(len(states)) if set(states[index:]) == {state})],
    )


def find(runs: Iterable[dict[str, Any]], head: str = "") -> list[Problem]:
    """Find all problems, sorted by their state and then in the order in which they were found.

    What was found in the newest commit, `head`, counts more than what is known about older ones.
    """
    runs = in_order((run for run in runs if run["workflow"] == "tests"), head)
    found = [problem for group in _groups(runs) if (problem := _follow(group, runs))]
    return sorted(found, key=lambda problem: (STATES.index(problem.state), problem.found["finished"]))
