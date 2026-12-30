# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test how the results of the checks become one result and one report."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import report
import verdict
from markup import cell, code, code_block, sentence
from rules import CHECKS

if TYPE_CHECKING:
    from pathlib import Path

PLAN = {
    "repository": "microsoft/azurelinux",
    "number": 20048,
    "title": "chore: update wget2",
    "state": "merged",
    "head": "c" * 40,
    "before": "a" * 40,
    "after": "b" * 40,
    "as_of": 1794081994,
    "components": {"wget2": "changed"},
}
VERSIONS = {"published": "2.2.1-4.azl4", "after": "2.3.0-7.azl4", "now": "2.3.0-8.azl4"}
RUN = "https://github.com/christopherco/CBL-Mariner/actions/runs/1"


def finding(kind: str, item: str = "libwget.so.4", detail: str = "", **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    """Describe a finding like a comparison job."""
    fixed = {"kind": kind, "package": "wget2-libs", "subject": "", "symbols": [], "users": {}, "unknown": ""}
    fixed |= {"is_ambiguous": False, "outdated": [], "today": {}, "unlinked": None, "unchecked": 0}
    return fixed | {"items": [[item, detail]] if item else []} | fields


def comparison(**changes: dict[str, Any]) -> dict[str, Any]:
    """Describe the result of a comparison job in which only some checks have something to say."""
    quiet = {"examined": "3 things", "unfinished": [], "findings": [], "existing": []}
    return {
        "checks": {name: quiet | changes.get(name.replace("-", "_"), {}) for name in ("self-test", *CHECKS)},
        "versions": {"wget2": {side: {"version": version} for side, version in VERSIONS.items()}},
        "builds": changes.get("builds", {side: {"wget2": {"status": "built"}} for side in ("before", "after")}),
        "evidence": {
            "tools": {"rpm": "6.0"},
            "repositories": [{"url": "https://example.org", "sha256": "12", "packages": 7}],
            "packages": [{"side": "after", "file": "wget2.rpm", "sha256": "34"}],
        },
    }


def decide(directory: Path, x86_64: dict[str, Any] | None, aarch64: dict[str, Any] | None = None) -> dict[str, Any]:
    """Decide about the results of two jobs. Without the second, it has the same as the first."""
    for name, data in (("x86_64", x86_64), ("aarch64", aarch64 or x86_64)):
        path = directory / f"comparison-{name}"
        path.mkdir()
        if data:
            (path / "result.json").write_text(json.dumps(data), encoding="utf-8")
            (path / "transactions.json").write_text(json.dumps(data["checks"]["transactions"]), encoding="utf-8")
    return verdict.decide(PLAN, directory)


GONE = {"libraries": {"findings": [finding("library-gone")]}}
CHANGED = {"headers": {"findings": [finding("macro-changed", "MAX", "w.h: 1 -> 2")]}}
STUCK = {"others": {"unfinished": ["It failed."]}}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "PASS"),
        ({"metadata": {"findings": [finding("file-added")]}}, "PASS"),
        ({"metadata": {"existing": [finding("file-gone")]}}, "PASS"),
        (CHANGED, "REVIEW"),
        (CHANGED | STUCK, "INCONCLUSIVE"),
        (CHANGED | STUCK | GONE, "FAIL"),
        ({"self_test": {"unfinished": ["The sample led to nothing."]}}, "INCONCLUSIVE"),
        ({"builds": {"before": {}, "after": {"wget2": {"status": "failed", "log": "error"}}}}, "INCONCLUSIVE"),
        ({"builds": {"before": {}, "after": {"wget2": {"status": "missing"}}}}, "INCONCLUSIVE"),
        # Without this build, the comparison only loses its control.
        ({"builds": {"before": {"wget2": {"status": "failed"}}, "after": {"wget2": {"status": "built"}}}}, "PASS"),
    ],
)
def test_worst_result_counts(tmp_path: Path, changes: dict[str, Any], expected: str) -> None:
    """One architecture is enough, and an unfinished check never hides what is proven."""
    result = decide(tmp_path, comparison(), comparison(**changes))
    assert result["result"] == expected


@pytest.mark.parametrize("content", [None, "", "[]", '{"checks": 1}', "[" * 100000])
def test_unusable_results_are_no_result(tmp_path: Path, content: str | None) -> None:
    """A job that crashed, or a file that something else wrote, must not look like a compatible change."""
    path = tmp_path / "comparison-x86_64"
    path.mkdir()
    if content is not None:
        (path / "result.json").write_text(content, encoding="utf-8")
    result = verdict.decide(PLAN, tmp_path)
    assert result["result"] == "INCONCLUSIVE"
    assert result["reason"] == "The comparison did not run on x86_64 and aarch64."
    assert all(row["unfinished"] for rows in result["checks"].values() for row in rows.values())


@pytest.mark.parametrize(
    ("fields", "is_usable"),
    [
        ({"unlinked": ["x"]}, True),
        ({"unlinked": ["x", "x", 1], "users": {"x": ["a_open"]}}, True),
        ({"unlinked": 1, "users": {"x": ["a_open"]}}, False),
        ({"unchecked": 7}, True),
        ({"unchecked": -7}, False),
        ({"unchecked": 10**4000}, False),
        ({"unchecked": float("inf")}, False),
        ({"unchecked": float("nan")}, False),
        ({"unchecked": "7"}, False),
        ({"unchecked": [7]}, False),
        ({"users": {"x": 1}}, False),
        ({"today": {"x": float("inf")}}, True),
        ({"items": [["a"]]}, False),
        ({"kind": []}, False),
    ],
)
@pytest.mark.parametrize("kind", ["install-failed", "symbol-gone", "macro-changed"])
def test_every_file_leads_to_a_report(tmp_path: Path, kind: str, fields: dict[str, Any], *, is_usable: bool) -> None:
    """Scripts of the packages run next to the file with the transactions, so they can write anything into it."""
    result = decide(tmp_path, comparison(transactions={"findings": [finding(kind, "a") | fields]}))
    level = "REVIEW" if kind == "macro-changed" else "FAIL"
    assert result["result"] == (level if is_usable else "INCONCLUSIVE")
    assert report.write(json.loads(json.dumps(result)), RUN, RUN)


@pytest.mark.parametrize(
    ("checks", "expected"), [(["headers"], "C headers: It broke on aarch64."), ([*CHECKS], "It broke on aarch64.")]
)
def test_reason_for_an_unfinished_check(tmp_path: Path, checks: list[str], expected: str) -> None:
    """What stops all of them, such as a failed download, is no problem of the first one."""
    broken = comparison(**{name: {"unfinished": ["It broke."]} for name in checks})
    result = decide(tmp_path, comparison(), broken)
    assert (result["result"], result["reason"]) == ("INCONCLUSIVE", expected)


@pytest.mark.parametrize(
    ("change", "expected"),
    [("changed", "nothing | no build | no build"), ("added", "nothing | not there | no build")],
)
def test_nothing_to_compare(tmp_path: Path, change: str, expected: str) -> None:
    """The comparison has read the repositories, so it is certain that there is nothing."""
    empty = comparison() | {"versions": {}}
    decide(tmp_path, empty, empty | {"evidence": {"tools": {}, "repositories": [], "packages": []}})
    result = verdict.decide(PLAN | {"components": {"wget2": change}}, tmp_path)
    text = report.write(result, RUN, RUN)
    assert f"| `wget2` | {expected} |\n" in text
    assert "not known" not in text


def test_architectures_are_combined(tmp_path: Path) -> None:
    """The same finding appears once, and what only one architecture has is marked."""
    both = finding("symbol-gone", "a_open", subject="liba.so.1", users={"curl": ["a_open"]})
    more = finding("symbol-gone", "a_open", subject="liba.so.1", users={"git": ["a_open"]})
    more["items"].append(["a_arm", ""])
    result = decide(
        tmp_path,
        comparison(libraries={"findings": [both]}),
        comparison(libraries={"findings": [more, finding("abi-changed", subject="liba.so.1")]}),
    )
    assert [(f["kind"], f["architectures"]) for f in result["findings"]] == [
        ("symbol-gone", ["x86_64", "aarch64"]),
        ("abi-changed", ["aarch64"]),
    ]
    assert result["findings"][0]["users"] == {"curl": ["a_open"], "git": ["a_open"]}
    text = report.write(result, RUN, RUN)
    assert "- `a_arm` (aarch64 only)\n- `a_open`\n" in text


def test_report_has_all_parts_in_order(tmp_path: Path) -> None:
    """A reader gets the result first and the evidence last."""
    build_problem = {"before": {"wget2": {"status": "failed"}}, "after": {"wget2": {"status": "built"}}}
    old = {"metadata": {"existing": [finding("file-gone", "/usr/bin/wget")]}}
    result = decide(tmp_path, comparison(**GONE, **CHANGED, **old, builds=build_problem))
    text = report.write(result, RUN, f"{RUN}/artifacts/2")
    parts = [
        "# Compatibility of PR 20048 (`wget2 2.3.0`): FAIL\n",
        "**FAIL: proven incompatibility.** The public library `libwget.so.4` is gone",
        "An AI explains the cause and the smallest fix in a comment below, ",
        "A script decided this result, not an AI. It checked [PR 20048](",
        "`chore: update wget2`, on 20",
        "This PR is already merged, and a later build, `wget2` `2.3.0-8.azl4`, is published.\n",
        "| Component | Published at the merge | 4.0 without this PR | 4.0 with this PR |",
        "| `wget2` | `2.2.1-4.azl4` | no build | `2.3.0-7.azl4` |",
        "**Published at the merge:** the highest version of each package in the production repositories that was ",
        "built before this PR was merged (2026-11-07 20:06 UTC).",
        "`wget2` does not build without this PR",
        "### 1. FAIL: ",
        "**Where:** `wget2-libs`, x86_64 and aarch64.",
        "**Used by:** No other published Azure Linux package is linked to it. Customers' own programs may use it, and ",
        "### 2. REVIEW: ",
        "## Differences that 4.0 already has without this PR",
        "`/usr/bin/wget`",
        "| Builds | PASS<br>1 component with this PR | PASS<br>1 component with this PR |",
        "| Shared libraries | **FAIL**<br>3 things | **FAIL**<br>3 things |",
        "| Install, update, downgrade, remove | PASS<br>3 things | PASS<br>3 things |",
        "## What this does not cover",
        "<summary>Evidence</summary>",
        f"[The result as JSON]({RUN}/artifacts/2) (until {datetime.now(UTC) + timedelta(days=90):%Y-%m-%d}), complete",
        "the number of packages in it that were built before this PR was merged, with all their old versions:",
        "34  after/wget2.rpm",
    ]
    positions = [text.find(part) for part in parts]
    assert -1 not in positions
    assert positions == sorted(positions)


def test_what_4_0_already_has(tmp_path: Path) -> None:
    """Nobody looks for the users of that, so the report must not say that there are none."""
    result = decide(tmp_path, comparison(libraries={"existing": [finding("library-gone")]}))
    text = report.write(result, RUN, RUN)
    assert result["result"] == "PASS"
    assert "### The public library `libwget.so.4` is gone" in text
    assert "Used by" not in text


def test_result_without_findings(tmp_path: Path) -> None:
    """Nobody has to wait for an explanation then, and an open PR was not published."""
    result = decide(tmp_path, comparison(**STUCK))
    result["pull_request"]["state"] = "open"
    text = report.write(result, RUN, RUN)
    assert "An AI explains" not in text
    assert "already merged" not in text
    assert "at the merge" not in text
    assert "| Component | Published | 4.0 without this PR | 4.0 with this PR |" in text
    assert "that was built before this check started (2026-11-07 20:06 UTC)." in text


def test_report_without_an_explanation(tmp_path: Path) -> None:
    """Whoever starts the workflow can do without the AI. The report says how to get an explanation later."""
    result = decide(tmp_path, comparison(**GONE))
    texts = [report.write(result, RUN, RUN, *place).splitlines() for place in ([""], [])]
    assert [line for line in texts[0] if line not in texts[1]] == [
        "No AI has explained these findings. To get that, start the check again with `explain` switched on."
    ]
    assert [line for line in texts[1] if line not in texts[0]] == [
        "An AI explains the cause and the smallest fix in a comment below, usually a few minutes after this report."
    ]
    assert "No AI" not in report.write(result | {"findings": []}, RUN, RUN, "")


BUILD = "`wget2` `2.3.0-7.azl4`"


@pytest.mark.parametrize(
    ("versions", "expected"),
    [
        ({"now": "2.3.0-7.azl4"}, f", and its build {BUILD} is published."),
        ({"now": "2.3.0-8.azl4"}, ", and a later build, `wget2` `2.3.0-8.azl4`, is published."),
        (
            {"now": "2.2.1-4.azl4", "is_older": True},
            ", but its build is not published yet. Customers still get `wget2` `2.2.1-4.azl4`.",
        ),
        ({"now": None}, ", but its build is not published yet."),
        # The build failed, or the PR removes the component.
        ({"now": "2.2.1-4.azl4", "after": None}, ", and customers get `wget2` `2.2.1-4.azl4` today."),
        ({"now": None, "after": None}, "."),
    ],
)
def test_builds_of_a_merged_pull_request(tmp_path: Path, versions: dict[str, Any], expected: str) -> None:
    """Whether customers have its packages by now decides what helps them."""
    known = {side: {"version": version} for side, version in (VERSIONS | versions).items() if side != "is_older"}
    known["now"]["is_older"] = versions.get("is_older", False)
    known = {side: entry for side, entry in known.items() if entry["version"]}
    text = report.write(decide(tmp_path, comparison() | {"versions": {"wget2": known}}), RUN, RUN)
    assert f"This PR is already merged{expected}\n" in text


OLD, NEW = {"published": "1-1", "before": "1-1", "after": "1-2", "now": "1-1"}, {"now": "1-2"}


OWN, LATER = (
    f"{text} is published for x86_64." for text in ("and its build `wget2` `1-2`", "a later build, `wget2` `1-3`,")
)


@pytest.mark.parametrize(
    ("x86_64", "aarch64", "expected"),
    [
        # As for python-jupytext 1.19.6-3.
        (NEW, {}, f"{OWN} Customers with aarch64 still get `wget2` `1-1`."),
        ({}, NEW, f"{OWN} Customers with x86_64 still get `wget2` `1-1`.".replace("for x86_64", "for aarch64")),
        ({"now": "1-3"}, NEW, f"{OWN.replace('x86_64', 'aarch64')} A{LATER[1:]}"),
        ({"now": "1-3"}, {}, f"and {LATER} Customers with aarch64 still get `wget2` `1-1`."),
        (NEW, {"now": None}, f"{OWN} Its build is not published yet for aarch64."),
        # The build failed there.
        (NEW, {"after": None}, f"{OWN} Customers with aarch64 get `wget2` `1-1` today."),
        # The component is not meant for the other architecture.
        (NEW, dict.fromkeys(OLD), OWN),
        (
            dict.fromkeys(OLD),
            {},
            "but its build is not published yet for aarch64. Customers with aarch64 still get `wget2` `1-1`.",
        ),
        # Nobody knows what is there, because the comparison did not run.
        (NEW, None, OWN),
    ],
)
def test_builds_that_differ_between_the_architectures(
    tmp_path: Path, x86_64: dict[str, Any], aarch64: dict[str, Any] | None, expected: str
) -> None:
    """What is published for one of them helps nobody with the other one."""
    jobs = []
    for changes in (x86_64, aarch64):
        known = {side: {"version": version} for side, version in (OLD | (changes or {})).items() if version}
        if known.get("now", {}).get("version") == "1-1" and "after" in known:
            known["now"]["is_older"] = True
        jobs.append(comparison() | {"versions": {"wget2": known} if changes is not None else {}})
    text = report.write(decide(tmp_path, *jobs), RUN, RUN)
    assert f"This PR is already merged, {expected}\n" in text


def test_published_versions_that_differ(tmp_path: Path) -> None:
    """The table names both, and each other version only once."""
    other = comparison() | {
        "versions": {"wget2": {"published": {"version": "2.1-1"}, "after": {"version": "2.3.0-7.azl4"}}}
    }
    text = report.write(decide(tmp_path, comparison(), other), RUN, RUN)
    assert "| `wget2` | `2.2.1-4.azl4` on x86_64, `2.1-1` on aarch64 | no build | `2.3.0-7.azl4` |\n" in text


def test_builds_of_several_components(tmp_path: Path) -> None:
    """Each of them has its own build, and these can be published at different times."""
    states = {"a": ("2", "2"), "b": ("2", "2"), "c": ("2", "3"), "d": ("2", "1"), "e": ("2", None)}
    result = decide(tmp_path, comparison())
    result["components"] = {
        name: {
            "change": "changed",
            "versions": {
                arch: {"after": after, "pending": now in {"1", None}} | ({"now": now} if now else {})
                for arch in verdict.ARCHITECTURES
            },
        }
        for name, (after, now) in states.items()
    }
    assert (
        "This PR is already merged, and its builds `a` `2`, `b` `2` are published. A later build, `c` `3`, is "
        "published. Its builds of `d`, `e` are not published yet. Customers still get `d` `1`.\n"
    ) in report.write(result, RUN, RUN)


MODULES = "- **Imported by modules that are not linked to it:**"
LOADED = "They get these from the program that loads them, and that usually has the library.\n"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"users": {"curl": ["a_open"]}}, "`curl` (`a_open`).\n"),
        ({"unknown": "a tool failed"}, "not known, because a tool failed. Customers' own programs may use "),
        ({"users": {"curl": ["a_open"]}, "unknown": "x"}, "`curl` (`a_open`), and maybe others, because x."),
        ({"users": {"curl": ["a_open"]}, "is_ambiguous": True}, "`curl` (`a_open`). But they may use other functions "),
        # Others can be linked to the library, but use none of these functions.
        ({"is_ambiguous": True}, "None of the other published Azure Linux packages that are linked to it. Customers' "),
        # Somebody looked for modules and plugins that use it without being linked to it.
        ({"unlinked": []}, "None of the other published Azure Linux packages. Customers' own programs may use "),
        (
            {"unlinked": ["b"], "users": {"b": ["a_open"]}},
            f"None of the other published Azure Linux packages that are linked to it.\n{MODULES} `b` (`a_open`). They ",
        ),
        (
            {"unlinked": ["b"], "users": {"b": ["a_open"], "curl": ["a_open"]}},
            f"`curl` (`a_open`).\n{MODULES} `b` (`a_open`). {LOADED}",
        ),
        ({"unchecked": 600}, "None of the other published Azure Linux packages that are linked to it. Customers' "),
    ],
)
def test_users_that_are_not_known(tmp_path: Path, fields: dict[str, Any], expected: str) -> None:
    """The report must not say that nobody uses a function if nobody knows."""
    changed = finding("abi-incompatible", "function int a_open(int)", "x", subject="liba.so.1", **fields)
    changed["symbols"] = ["a_open"]
    text = report.write(decide(tmp_path, comparison(libraries={"findings": [changed]})), RUN, RUN)
    assert f"- **Used by:** {expected}" in text
    assert ("**Affected functions and variables:** at least `a_open`" in text) == ("unknown" in fields)
    not_known = f"{MODULES} not known. 600 packages need this component without being linked to the library, which "
    assert (not_known in text) == ("unchecked" in fields)


def test_package_that_is_linked_on_one_architecture(tmp_path: Path) -> None:
    """Then it is a user like any other."""
    jobs = [
        comparison(libraries={"findings": [finding("symbol-gone", unlinked=names, users={"b": ["a"], "c": ["a"]})]})
        for names in (["c"], ["b", "c"])
    ]
    [found] = decide(tmp_path, *jobs)["findings"]
    assert found["unlinked"] == ["c"]


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [(["b"], ["c"], ["b", "c"]), ([], None, []), (None, None, None)],
)
def test_modules_on_both_architectures(
    tmp_path: Path, first: list[str] | None, second: list[str] | None, expected: list[str] | None
) -> None:
    """The report names everything that one of them has."""
    jobs = [
        comparison(libraries={"findings": [finding("symbol-gone", unlinked=names, unchecked=number, users=used)]})
        for names, number in ((first, 0), (second, 600))
        for used in [{name: ["a_open"] for name in names or ()}]
    ]
    [found] = decide(tmp_path, *jobs)["findings"]
    assert (found["unlinked"], found["unchecked"]) == (expected, 600)


@pytest.mark.parametrize("other", [["a_open@LIBA_0"], []])
def test_change_that_only_reaches_old_versions(tmp_path: Path, other: list[str]) -> None:
    """Programs that were built with the published package use another one. It has to be so on both architectures.

    Then a changed type is no proven break any more.
    """
    changed = [
        finding("abi-incompatible", "function int a_open(int)", "x", symbols=["a_open"], outdated=outdated)
        for outdated in (["a_open@LIBA_0"], other)
    ]
    jobs = [comparison(libraries={"findings": [one]}) for one in changed]
    result = decide(tmp_path, *jobs)
    text = report.write(result, RUN, RUN)
    assert result["result"] == result["findings"][0]["level"].upper() == ("REVIEW" if other else "FAIL")
    assert result["checks"]["libraries"]["x86_64"]["result"] == "REVIEW"
    assert (f"### 1. {result['result']}: The public library ` ` changed in an incompatible way" in text) != bool(other)
    assert ("` ` changed, but only for programs that were built with an older version" in text) == bool(other)
    assert ("Programs that were built with an older version of the library may exchange wrong" in text) == bool(other)
    assert ("Those that were built with the published package are not affected" in text) == bool(other)
    assert ("own programs only use it if they were built with an older version" in text) == bool(other)
    assert ("Programs that were built with the published headers exchange wrong data" in text) != bool(other)
    assert ("**Affected functions and variables:** `a_open@LIBA_0`." in text) == bool(other)


@pytest.mark.parametrize(
    ("fields", "level"),
    [
        ([{}, {}], "review"),
        ([{"users": {"curl": ["a_open"]}}, {}], "fail"),
        ([{}, {"users": {"curl": ["a_open"]}}], "fail"),
        ([{"users": {"b": ["a_open"]}, "unlinked": ["b"]}] * 2, "fail"),
    ],
)
def test_package_that_uses_an_old_version(tmp_path: Path, fields: list[dict[str, Any]], level: str) -> None:
    """It was built with an older version of the library, so the PR breaks it, on whichever architecture that is."""
    old = {"symbols": ["a_open"], "outdated": ["a_open@LIBA_0"], "subject": "liba.so.1"}
    changed = [finding("abi-incompatible", "function int a_open(int)", "x", **old, **more) for more in fields]
    result = decide(tmp_path, *(comparison(libraries={"findings": [one]}) for one in changed))
    [found] = result["findings"]
    assert (found["level"], result["result"]) == (level, level.upper())
    assert found["title"].removeprefix("The public library `liba.so.1` changed") == (
        " in an incompatible way"
        if level == "fail"
        else ", but only for programs that were built with an older version"
    )
    # Programs that were built with the published package are not affected in any case.
    assert found["effect"].startswith("Programs that were built with an older version of the library may exchange ")
    rows = [row["result"].lower() for row in result["checks"]["libraries"].values()]
    assert rows == ["fail" if more else "review" for more in fields]


def test_lost_symbol_with_an_old_version(tmp_path: Path) -> None:
    """Older programs no longer start, so this stays a proven break."""
    lost = finding("symbol-gone", "a_open@LIBA_0", symbols=["a_open"], outdated=["a_open@LIBA_0"])
    result = decide(tmp_path, comparison(libraries={"findings": [lost]}))
    assert (result["result"], result["findings"][0]["level"]) == ("FAIL", "fail")


def test_worst_finding_comes_first(tmp_path: Path) -> None:
    """The level of a changed type depends on what it reaches, and not only on its kind."""
    old = finding("abi-incompatible", "function f()", "x", subject="liba.so.1", symbols=["f"], outdated=["f@A_0"])
    gone = finding("package-gone")
    result = decide(tmp_path, comparison(libraries={"findings": [old]}, metadata={"findings": [gone]}))
    assert [entry["kind"] for entry in result["findings"]] == ["package-gone", "abi-incompatible"]
    assert result["reason"].startswith("The package `wget2-libs` disappears from its channel")
    assert result["reason"].endswith(" (and 1 more finding).")


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"symbols": ["f", "g"]}, "2 functions of the public library `liba.so.1` use a type that changed: `f`, `g`"),
        ({"symbols": ["f"]}, "1 function of the public library `liba.so.1` uses a type that changed: `f`"),
        ({"symbols": ["v"], "variables": ["v"]}, "1 variable of the public library `liba.so.1` uses a type that "),
        ({"symbols": ["f", "v"], "variables": ["v"]}, "1 function and 1 variable of the public library `liba.so.1` "),
        (
            {"symbols": [*"abcde"]},
            "5 functions of the public library `liba.so.1` use a type that changed: `a`, `b`, `c` and 2 more",
        ),
        # Nobody can read these names.
        ({"symbols": ["_ZN1a3getEv"]}, "1 function of the public library `liba.so.1` uses a type that changed (x"),
        # Or nobody knows all of them for certain.
        ({"symbols": ["f"], "unknown": "a tool failed"}, "The public library `liba.so.1` uses types that changed"),
        ({"symbols": ["f"], "is_ambiguous": True}, "The public library `liba.so.1` uses types that changed"),
        ({}, "The public library `liba.so.1` uses types that changed"),
    ],
)
def test_title_of_a_changed_type(tmp_path: Path, fields: dict[str, Any], expected: str) -> None:
    """It says what is affected, as far as that is known."""
    changed = finding("abi-changed", "function int f()", "x", subject="liba.so.1", **fields)
    result = decide(tmp_path, comparison(libraries={"findings": [changed]}))
    [found] = result["findings"]
    assert f"{found['title']} (x86_64 and aarch64)".startswith(expected)
    assert result["reason"] == f"{found['title']}."
    assert f"### 1. REVIEW: {found['title']}\n" in report.write(result, RUN, RUN)


@pytest.mark.parametrize(
    ("items", "described", "expected"),
    [
        (["f"], ["f"], "\nThe same change also affects `g`, `h`.\n"),
        (["f", "g"], ["f", "g"], "\nEach change is only shown once. Some also affect `h`.\n"),
        (["f", "g", "h"], ["f", "g", "h"], ""),
        # libabigail does not say what this is about.
        (["int level"], [], ""),
    ],
)
def test_functions_without_details(tmp_path: Path, items: list[str], described: list[str], expected: str) -> None:
    """The report of libabigail shows a changed type only at the first function that uses it."""
    changed = finding("abi-changed", items=[[name, "parameter 1 changed"] for name in items], described=described)
    changed["symbols"] = ["f", "g", "h"]
    text = report.write(decide(tmp_path, comparison(libraries={"findings": [changed]})), RUN, RUN)
    assert ("also affect" in text) == bool(expected)
    assert expected in text.partition("Details:\n")[2]


@pytest.mark.parametrize(
    ("detail", "title", "has_details"),
    [
        (
            "now libwget.so.5",
            "`libwget.so.5` replaced the public library `libwget.so.4`, which no current package provides any more",
            False,
        ),
        (
            "now libwget.so.5, libwget.so.6",
            "The public library `libwget.so.4` is gone, and no current package provides it",
            True,
        ),
        (
            "other new libraries: libget.so.1",
            "The public library `libwget.so.4` is gone, and no current package provides it",
            True,
        ),
    ],
)
def test_library_with_a_new_version(tmp_path: Path, detail: str, title: str, *, has_details: bool) -> None:
    """The title names it if there is only one, and then the details have nothing to add."""
    result = decide(tmp_path, comparison(libraries={"findings": [finding("library-gone", detail=detail)]}))
    text = report.write(result, RUN, RUN)
    assert result["reason"] == f"{title}."
    assert f"### 1. FAIL: {title}\n" in text
    assert (f"- `libwget.so.4`: `{detail}`\n" in text) == ("Details:" in text) == has_details


def test_reason_for_a_pass(tmp_path: Path) -> None:
    """There is nothing to do, unless a note asks for something."""
    first, second = tmp_path / "1", tmp_path / "2"
    first.mkdir()
    second.mkdir()
    text = report.write(decide(first, comparison()), RUN, RUN)
    assert "> **PASS: no compatibility problem found.** No check found a problem, so there is nothing to do.\n" in text
    built = {"libpsl": {"status": "built"}, "wget2": {"status": "built", "needs": ["libpsl"]}}
    result = decide(second, comparison(builds={"before": {}, "after": built}))
    assert result["reason"] == "No check found a problem, but read the notes in the report."


@pytest.mark.parametrize("notes", [[], ["Something."]])
def test_pass_with_old_problems(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, notes: list[str]) -> None:
    """If an update could not be tried, not all checks passed, and the first sentence must not hide that."""
    monkeypatch.setitem(PLAN, "notes", notes)
    result = decide(tmp_path, comparison(transactions={"existing": [finding("update-untested", "wget2")]}))
    more = ", and the report has notes to read" if notes else ""
    assert result["result"] == "PASS"
    assert result["reason"] == f"No check found a new problem, but 4.0 already has some without this PR{more}."
    assert "nothing to do" not in report.write(result, RUN, RUN)


@pytest.mark.parametrize(
    ("users", "expected"),
    [
        ({}, "None of the other published Azure Linux packages.\n"),
        ({"curl": [], "git": []}, "`curl`, `git`. Whether they use what changed is not checked.\n"),
    ],
)
def test_packages_that_need_the_headers(tmp_path: Path, users: dict[str, list[str]], expected: str) -> None:
    """Nobody looks into their source code."""
    changed = CHANGED["headers"]["findings"][0] | {"users": users}
    text = report.write(decide(tmp_path, comparison(headers={"findings": [changed]})), RUN, RUN)
    assert f"- **Packages that need `wget2-libs` to build:** {expected}" in text
    assert "Used by" not in text


@pytest.mark.parametrize(
    ("kind", "today", "elsewhere", "expected"),
    [
        ("package-broken", {}, {}, ""),
        ("package-broken", {"a": True}, {"a": True}, "With the packages of today, it can be installed again."),
        ("package-broken", {"a": True}, {"a": False}, "It still cannot be installed today."),
        ("source-broken", {"a": True}, {}, "With the packages of today, it can be built again."),
        (
            "source-broken",
            {"a": True, "b": False, "c": True},
            {"a": True, "b": True, "c": True},
            "With the packages of today, these can be built again: `a`, `c`. These still cannot be built today: `b`.",
        ),
        ("package-broken", {"a": False, "b": False}, {}, "These still cannot be installed today: `a`, `b`."),
    ],
)
def test_packages_that_work_again(
    tmp_path: Path, kind: str, today: dict[str, bool], elsewhere: dict[str, bool], expected: str
) -> None:
    """For a merged PR, a later build can have repaired what it broke. That has to be so on both architectures."""
    jobs = [comparison(others={"findings": [finding(kind, "a", today=works)]}) for works in (today, elsewhere)]
    text = report.write(decide(tmp_path, *jobs), RUN, RUN)
    assert re.findall(r"^- \*\*Today:\*\* (.*)$", text, re.MULTILINE) == ([expected] if expected else [])


@pytest.mark.parametrize(
    ("origin", "packages", "successor", "expected"),
    [
        ("butane", ["a"], "wget2", "So far, customers have `a`{}. The new one from `wget2` will replace it, so the"),
        ("butane", ["a", "b"], "wget2", "So far, customers have `a`, `b`{}. The new ones from `wget2` will replace"),
        ("butane", ["a"], "", "Customers have `a`{}, because that is the highest one.\n"),
        ("microsoft/a", ["a"], "a", "So far, customers have `a`{}. The new one from this PR will replace it, so the"),
    ],
)
def test_packages_from_another_component(
    tmp_path: Path, origin: str, packages: list[str], successor: str, expected: str
) -> None:
    """The table only has the changed components, so the report says where these come from."""
    entry = {"component": origin, "version": "0.29", "successor": successor, "packages": packages}
    text = report.write(decide(tmp_path, comparison() | {"takeovers": [entry]}), RUN, RUN)
    place = "component `butane`" if origin == "butane" else "repository `microsoft`"
    assert f"- **Note:** {expected.format(f' from the {place}, version `0.29`')}" in text


def test_component_for_one_architecture(tmp_path: Path) -> None:
    """It is not built for the other one, and that changes nothing."""
    skipped = {name: {"examined": "not built for aarch64", "skipped": True} for name in CHECKS}
    builds = {side: {"wget2": {"status": "foreign"}} for side in ("before", "after")}
    result = decide(tmp_path, comparison(), comparison(**skipped, builds=builds))
    assert result["result"] == "PASS"
    text = report.write(result, RUN, RUN)
    assert "| Shared libraries | PASS<br>3 things | Skipped<br>not built for aarch64 |" in text
    assert "| Skipped<br>not built for aarch64: `wget2` |" in text


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (["built"], ["built"], "1 component without and with this PR"),
        (["absent"], ["built"], "1 component with this PR"),
        (["built"], ["absent"], "1 component without this PR"),
        (["built", "absent"], ["built", "built"], "1 component without and 2 with this PR"),
        (["failed", "built"], ["built", "built"], "1 component without and 2 with this PR"),
        (["built", "foreign"], ["built", "foreign"], "1 component without and with this PR; not built for x86_64: `b`"),
    ],
)
def test_what_was_built(tmp_path: Path, before: list[str], after: list[str], expected: str) -> None:
    """A new component has no build without the PR."""
    sides = {"before": before, "after": after}
    builds = {side: {name: {"status": s} for name, s in zip("ab", sides[side], strict=False)} for side in sides}
    result = decide(tmp_path, comparison(builds=builds))
    assert result["checks"]["builds"]["x86_64"]["examined"] == expected


def test_server_that_is_down(tmp_path: Path) -> None:
    """The report must not blame the PR for that."""
    builds = {side: {"wget2": {"status": "unreachable", "log": "Curl error"}} for side in ("before", "after")}
    result = decide(tmp_path, comparison(builds=builds))
    assert result["result"] == "INCONCLUSIVE"
    sentence = "The packages that `wget2` needs to build could not be downloaded"
    assert result["reason"] == f"{sentence} on x86_64 and aarch64."
    assert result["notes"][0].startswith(f"{sentence}. So differences that 4.0 already has count")


@pytest.mark.parametrize(("changes", "expected"), [({}, "PASS"), (CHANGED, "REVIEW"), (GONE, "FAIL")])
def test_note_from_the_preparation(tmp_path: Path, changes: dict[str, Any], expected: str) -> None:
    """It does not change the result. But after a PASS, somebody has to read it."""
    built = {"libpsl": {"status": "built"}, "wget2": {"status": "built", "needs": ["libpsl"]}}
    decide(tmp_path, comparison(builds={"before": {}, "after": built}, **changes))
    result = verdict.decide(PLAN | {"notes": ["This PR changes files of `foo`, but nothing else."]}, tmp_path)
    assert result["result"] == expected
    assert ("read the notes in the report" in result["reason"]) == (expected == "PASS")
    notes = re.findall(r"^- \*\*Note:\*\* (.*?)[.,]", report.write(result, RUN, RUN), re.MULTILINE)
    assert notes == ["This PR changes files of `foo`", "`wget2` was built with the new packages of `libpsl`"]


def test_build_order_is_a_note(tmp_path: Path) -> None:
    """Production builds the components of a PR at the same time, and so against the old packages."""
    built = {"libpsl": {"status": "built"}, "wget2": {"status": "built", "needs": ["libpsl"]}}
    result = decide(tmp_path, comparison(builds={"before": {}, "after": built}))
    assert result["result"] == "PASS"
    assert "- **Note:** `wget2` was built with the new packages of `libpsl`." in report.write(result, RUN, RUN)


def test_new_version_of_azldev_is_a_note(tmp_path: Path) -> None:
    """Then not only the changes of the PR can make a difference between the packages."""
    result = verdict.decide(PLAN | {"changes_azldev": True}, tmp_path)
    assert "- **Note:** This PR also changes the version of azldev" in report.write(result, RUN, RUN)
    assert verdict.decide(PLAN | {"changes_azldev": False}, tmp_path)["notes"] == []


@pytest.mark.parametrize(
    ("known", "expected"),
    [
        ({}, ["Nothing."]),
        ({"title": "chore: x", "head": "c" * 40, "before": "a" * 40}, ["`chore: x`", "Nothing.", "a" * 10, "c" * 10]),
    ],
)
def test_unfinished_preparation(tmp_path: Path, known: dict[str, str], expected: list[str]) -> None:
    """A PR that conflicts with 4.0 has a report without a comparison, with what is known."""
    plan = {"repository": "christopherco/CBL-Mariner", "number": 15, "state": "open", "problem": "It conflicts."}
    result = verdict.decide(plan | known, tmp_path)
    text = report.write(result, RUN, RUN)
    assert text.startswith("# Compatibility of christopherco/CBL-Mariner PR 15: INCONCLUSIVE\n")
    positions = [text.find(part) for part in ["It conflicts.", *expected]]
    assert -1 not in positions
    assert positions == sorted(positions)
    assert "merged into" not in text


def test_copy_of_the_report(tmp_path: Path) -> None:
    """The page of the run leads to the comment, and the comment does not lead to itself."""
    result = decide(tmp_path, comparison(**GONE))
    link = f"This report is also [a comment on the issue about this PR]({RUN}#7)."
    assert link in report.write(result, RUN, RUN, "", f"{RUN}#7")
    assert "This report is also" not in report.write(result, RUN, RUN)


EVIL = "x` @octocat #1 [a](https://github.com/o/r/pull/1) <img src=x> ``` | \n# Title\n```\n@octocat o/r#1"


def outside_code(text: str) -> str:
    """Remove all code from Markdown, the way GitHub finds it."""
    text = re.sub(r"(?ms)^(`{3,})[^\n`]*\n.*?^\1`*$", "", text)
    return re.sub(r"(?<!`)(`+)(?!`)(.*?)(?<!`)\1(?!`)", "", text)


def test_text_from_packages_stays_code(tmp_path: Path) -> None:
    """Nothing in names, details, logs and errors can mention people, link, or add Markdown."""
    evil = finding("symbol-gone", EVIL, EVIL, package=EVIL, subject=EVIL, symbols=[EVIL], users={EVIL: [EVIL]})
    builds = {"before": {}, "after": {EVIL: {"status": "failed", "log": EVIL}}}
    noisy = {"libraries": {"findings": [evil], "existing": [evil], "unfinished": [EVIL], "examined": EVIL}}
    result = decide(tmp_path, comparison(**noisy, builds=builds))
    text = outside_code(report.write(result, RUN, RUN))
    for part in ("octocat", "#1", "<img", "# Title", "pull/1)", "o/r"):
        assert part not in text.replace("pull/20048)", "")


def test_links_do_not_mention_the_pull_request(tmp_path: Path) -> None:
    """GitHub adds an event to a PR that a link on github.com leads to."""
    text = report.write(decide(tmp_path, comparison(**GONE)), RUN, RUN)
    assert "https://redirect.github.com/microsoft/azurelinux/pull/20048" in text
    assert not re.search(r"https://github\.com/(?!christopherco/CBL-Mariner/actions/)", text)


def test_long_report_fits_into_an_issue(tmp_path: Path) -> None:
    """Lists get shorter, but every finding stays."""
    many = [
        finding("scriptlet", f"%post{number}", f"-{'x' * 200}\n" * 50, package=f"wget2-{part}")
        for part in range(20)
        for number in range(1)
    ]
    text = report.write(decide(tmp_path, comparison(metadata={"findings": many})), RUN, RUN)
    assert len(text) <= report.MAX_LENGTH
    assert text.count(": The scriptlet `%post0` of `wget2-") == len(many)


@pytest.mark.parametrize("number", [30, 260])
def test_differences_that_need_no_attention_are_grouped(tmp_path: Path, number: int) -> None:
    """Samba has hundreds of private libraries. The report still has every finding and check."""
    listed = [
        finding(kind, f"a_symbol_{symbol}", package=f"samba-{library}", subject=f"libsamba-{library}-private.so.0")
        for kind in ("private-library", "symbol-added")
        for library in range(number)
        for symbol in range(1)
    ]
    added = finding("library-added", items=[["liba.so", ""], ["libb.so", ""]])
    libraries = {"findings": [finding("library-gone"), *listed, added]}
    text = report.write(decide(tmp_path, comparison(libraries=libraries, **CHANGED)), RUN, RUN)
    assert len(text) <= report.MAX_LENGTH
    assert f"<summary>{2 * number + 1} other differences, which need no attention</summary>" in text
    assert f"- {number} private libraries changed: `libsamba-0-private.so.0`, " in text
    assert "- `wget2-libs` contains another library: `liba.so`, `libb.so`\n" in text
    for part in ("### 1. FAIL: ", "### 2. REVIEW: ", "Customers' own programs", "| `wget2` |", "| Package metadata |"):
        assert part in text


@pytest.mark.parametrize(("number", "fits"), [(360, True), (5000, False)])
def test_every_finding_stays_in_a_huge_report(tmp_path: Path, number: int, *, fits: bool) -> None:
    """Each of them only has one line then. If even that is too long, the last ones are counted."""
    many = [finding("abi-changed", "function f()", "x\n" * 90, subject=f"lib{n}.so.1") for n in range(number)]
    stuck = [f"Tool {n} failed." for n in range(number)]
    changes = {"libraries": {"findings": [finding("library-gone"), *many], "unfinished": stuck, "existing": many}}
    log = "\n".join(["x" * 300] * 60)
    builds = {"before": {}, "after": {name: {"status": "failed", "log": log} for name in "abcde"}}
    text = report.write(decide(tmp_path, comparison(**changes, builds=builds)), RUN, RUN)
    assert len(text) <= report.MAX_LENGTH
    shown = text.count("**REVIEW:** The public library `lib")
    if fits:
        assert shown == number
    else:
        assert f"\nThere are {number - shown} more.\n" in text
        assert len(text) > 0.99 * report.MAX_LENGTH, "There is space for more"
    for part in ("1. **FAIL:** The public library `libwget.so.4` is gone", "| `wget2` |", "| Package metadata |"):
        assert part in text


def test_code() -> None:
    """Backticks in a text cannot end the code around it."""
    assert code("a`b") == "``a`b``"
    assert code("`") == "`` ` ``"
    assert code("a\nb") == "`a b`"
    assert code_block("a\n````\nb")[0] == "`````text"
    assert sentence("The library `lib@x` is gone, see #1 (it's @me).") == (
        "The library `lib@x` is gone, see `#1` (it's `@me).`"
    )
    assert sentence("`a``b` @me") == "``` `a``b` @me ```", "Adjacent code would let the rest out"
    assert cell("a|b\\|c") == "a\u00a6b\u00a6c"
