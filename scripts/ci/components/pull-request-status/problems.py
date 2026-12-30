# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Find out which problems the tests of a pull request found, and which of them are still there.

This works on the records of its runs, in the form that `report.py status` writes.

A problem is a test that failed only with the packages of the pull request, or what an agent
described and showed with failing tests. It is open until these tests pass on every
architecture where that happened, even if the published packages have it too by then. Other
tests that fail with the published packages too are old failures. The pull request is not to
blame for them, unless an earlier commit had fixed that. If an agent corrects a test, the
results of the old version no longer count.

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
    from collections.abc import Container, Iterable, Iterator, Sequence

# A test and an architecture.
Place = tuple[str, str]
# A result: the number and attempt of its run, the test and the architecture.
Result = tuple[int, int, str, str]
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


def _is_same(script: str | None, other: str | None) -> bool:
    """Tell whether two results are from the same version of a test. The first runs did not note it."""
    return None in {script, other} or script == other


def is_unchecked(run: dict[str, Any], test: dict[str, Any]) -> bool:
    """Tell whether a test comes from an agent whose text is missing or held back."""
    return run["held_back"] and test["origin"] in {"new", "changed"}


def written(runs: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Go through the tests that agents have added or corrected, in the order in which these agents started."""
    for run in sorted(runs, key=lambda run: run["started"]):
        if not run["held_back"]:
            yield from (test for test in run["tests"] if test["origin"] in {"new", "changed"})


def version_for(versions: dict[str, str | None], arch: str) -> str | None:
    """Pick the version for an architecture. A correction is also for one that could not be tested."""
    return versions.get(arch, next(iter(versions.values()), None))


def newest_versions(runs: Iterable[dict[str, Any]]) -> dict[str, dict[str, str | None]]:
    """Find the version of each test that counts on each architecture. `Pull` saves exactly these scripts."""
    found: dict[str, dict[str, str | None]] = {}
    for test in written(runs):
        known, results = found.get(test["name"], {}), test["results"]
        # The first runs did not note where a script was only repeated.
        own = {arch: result.get("script") for arch, result in results.items() if not result.get("repeated")}
        # If it has only run the saved ones again, that corrects nothing on an architecture that is missing.
        if not own.items() <= known.items():
            # What it has repeated can be older than a correction that it could not know.
            before = {a: version_for(known, a) if known else result.get("script") for a, result in results.items()}
            found[test["name"]] = before | own
    return found


def _about_fix(result: dict[str, Any], earlier: dict[str, Any]) -> dict[str, Any]:
    """Tell whether the pull request has fixed what fails with the published packages, and if that fix is lost.

    The run itself may not know that there was one, because it can start before the results of the
    last one are saved.
    """
    is_fix = earlier["is_fix"] and _is_same(earlier.get("script"), result.get("script"))
    if result["pull-request"] == "passed" and not result["unchecked"]:
        is_fix = result.get("published") not in {"passed", None}
    is_surprise = is_fix and result["level"] == "known" and not result["unchecked"]
    return {"is_fix": is_fix, "is_surprise": is_surprise, "level": "failed" if is_surprise else result["level"]}


def _counts(result: dict[str, Any], earlier: dict[str, Any], *, has_passed: bool) -> bool:
    """Tell whether a result says more than the one before. `has_passed`: the test has, on some architecture."""
    if result["unchecked"]:
        if result["level"] == "failed":
            return earlier["level"] != "failed"
        # A failure with both builds does not explain one that only the pull request had.
        return result["level"] == "known" and earlier["level"] not in {"failed", "unconfirmed"}
    if earlier["current"] and not result["current"]:
        # A repeat that had started before an agent corrected the test must not hide what the correction shows.
        return False
    # If it skips itself on one architecture and passes on the other one, it does not apply there anymore.
    return result["level"] != "unknown" or (result["pull-request"] == "skipped" and has_passed)


def _add(
    found: dict[Place, dict[str, Any]],
    run: dict[str, Any],
    names: Container[str],
    versions: dict[str, dict[str, str | None]],
) -> set[Place]:
    """Add the results of some tests from the next run where they say more than the earlier ones. Return where."""
    added = set()
    for test in run["tests"]:
        if test["name"] not in names:
            continue
        has_passed = any(result["level"] == "passed" for result in test["results"].values())
        unchecked = is_unchecked(run, test)
        for arch, result in test["results"].items():
            key = test["name"], arch
            script = version_for(versions.get(test["name"], {}), arch)
            # Whether it comes from the version that is saved.
            current = not unchecked and script is not None and result.get("script") == script
            earlier = found.get(key, {"level": "unknown", "current": False, "is_fix": False})
            details = {field: run[field] for field in ("run", "attempt", "commit")}
            details |= {"unchecked": unchecked, "current": current}
            details |= _about_fix(result | details, earlier)
            counts = _counts(result | details, earlier, has_passed=has_passed)
            if counts or key not in found:
                found[key] = result | details | {"current": current and counts}
            if counts:
                added.add(key)
    if run["mode"] == "agent" and not run["held_back"]:
        for key, result in found.items():
            if result["unchecked"] and result["level"] == "failed":
                found[key] = result | {"level": "unconfirmed"}
    return added


def newest(runs: Iterable[dict[str, Any]], head: str) -> dict[str, dict[str, Any]]:
    """Return each test with its reason, and its newest result on each architecture with the run of that."""
    tests: dict[str, dict[str, Any]] = {}
    found: dict[Place, dict[str, Any]] = {}
    runs = in_order(runs, head)
    versions = newest_versions(runs)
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
    # The results that the pull request is to blame for, in all runs.
    faults: frozenset[Result]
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
    """Sort all tests that ever failed into the problems that they show.

    For each test, the newest run counts that describes any.
    """
    described: dict[str, _Group] = {}
    owners: dict[str, dict[str, _Group]] = {}
    for run in runs:
        named: dict[str, dict[str, _Group]] = {}
        for problem in run["problems"]:
            group = described.setdefault(problem["title"], _Group(problem["title"]))
            group.url = problem["url"] or group.url
            for name in problem["tests"]:
                named.setdefault(name, {})[group.title] = group
        owners |= named
    groups = list(described.values())
    failures = {
        test["name"]: test
        for run in runs
        for test in run["tests"]
        if {"failed", "known"} & {result["level"] for result in test["results"].values()}
    }
    for name, test in failures.items():
        if name not in owners:
            groups.append(_Group(f"`{name}` fails", reason=test["reason"], tests=[name]))
        for group in owners.get(name, {}).values():
            group.tests.append(name)
    return [group for group in groups if group.tests]


def _blamed(results: dict[Place, dict[str, Any]], run: dict[str, Any]) -> dict[Place, str | None]:
    """Find what a run blames the pull request for: what fails only with it, and what the agent describes.

    `results` are those of this run. Return the version of the test in each of these places.
    """
    # If a test fails only with the pull request on one architecture, the agent means that one. That does
    # not apply to a lost fix that the run did not know of.
    caused = {
        name for (name, _), result in results.items() if result["level"] == "failed" and not result["is_surprise"]
    }
    named = {name for problem in run["problems"] for name in problem["tests"]} - caused
    return {
        (name, arch): result.get("script")
        for (name, arch), result in results.items()
        if result["level"] == "failed" or (result["level"] == "known" and name in named)
    }


def _follow(
    group: _Group, runs: Sequence[dict[str, Any]], versions: dict[str, dict[str, str | None]]
) -> Problem | None:
    """Go through the runs to find out what became of a problem."""
    results: dict[Place, dict[str, Any]] = {}
    blamed: dict[Place, str | None] = {}
    faults: set[Result] = set()
    is_fixed = False
    places: dict[str, set[Place]] = {}
    states = []
    for run in runs:
        checked = {
            key: results[key] for key in _add(results, run, group.tests, versions) if not results[key]["unchecked"]
        }
        # What a corrected test shows replaces the blame for what the wrong one has shown.
        blamed = {
            key: script
            for key, script in blamed.items()
            if key not in checked or _is_same(script, checked[key].get("script"))
        }
        levels = {key: result["level"] for key, result in results.items()}
        failing = {key for key, level in levels.items() if level not in {"passed", "unknown"}}
        blamed |= _blamed(checked, run)
        is_fixed = is_fixed or not blamed.keys() <= failing
        # Where it has passed since, another failure with both builds is an old one.
        blamed = {key: script for key, script in blamed.items() if key in failing}
        faults |= {(run["run"], run["attempt"], *key) for key in checked.keys() & blamed.keys()}
        places = {
            "open": blamed.keys() | {key for key in failing if levels[key] == "failed"},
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
        faults=frozenset(faults),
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
    versions = newest_versions(runs)
    found = [problem for group in _groups(runs) if (problem := _follow(group, runs, versions))]
    return sorted(found, key=lambda problem: (STATES.index(problem.state), problem.found["finished"]))
