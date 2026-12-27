# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test how the results of the checks become one result and one report."""

from __future__ import annotations

import json
import re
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
    assert report.title(result) == "Compatibility of PR 20048 (wget2 2.3.0): FAIL"
    parts = [
        "**FAIL: proven incompatibility.** The public library `libwget.so.4` is gone",
        "An AI explains the cause and the smallest fix in a comment below, ",
        "A script decided this result, not an AI. It checked [PR 20048](",
        "`chore: update wget2`, on 20",
        "This PR is already merged. Published today: `wget2` `2.3.0-8.azl4`.\n",
        "| `wget2` | `2.2.1-4.azl4` | no build | `2.3.0-7.azl4` |",
        "2026-11-07 20:06 UTC, when this PR was merged",
        "`wget2` does not build without this PR",
        "### 1. FAIL: ",
        "**Where:** `wget2-libs`, x86_64 and aarch64.",
        "other published Azure Linux package that is linked to it. Customers' own programs may use it, and those ",
        "### 2. REVIEW: ",
        "## Differences that 4.0 already has without this PR",
        "`/usr/bin/wget`",
        "| Builds | PASS<br>1 component with this PR | PASS<br>1 component with this PR |",
        "| Shared libraries | **FAIL**<br>3 things | **FAIL**<br>3 things |",
        "| Install, update, downgrade, remove | PASS<br>3 things | PASS<br>3 things |",
        "## What this does not cover",
        "<summary>Evidence</summary>",
        f"{RUN}/artifacts/2",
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
    assert "Published today" not in text


MODULES = "- **Imported by modules that are not linked to it:**"
LOADED = "They get these from the program that loads them, and that usually has the library.\n"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"users": {"curl": ["a_open"]}}, "`curl` (`a_open`)."),
        ({"unknown": "a tool failed"}, "not known, because a tool failed. Customers' own programs may use "),
        ({"users": {"curl": ["a_open"]}, "unknown": "x"}, "`curl` (`a_open`), and maybe others, because x."),
        ({"users": {"curl": ["a_open"]}, "is_ambiguous": True}, "`curl` (`a_open`). But they may use other functions "),
        ({"is_ambiguous": True}, "no other published Azure Linux package that is linked to it. Customers' own "),
        # Somebody looked for modules and plugins that use it without being linked to it.
        ({"unlinked": []}, "no other published Azure Linux package. Customers' own programs may use "),
        (
            {"unlinked": ["b"], "users": {"b": ["a_open"]}},
            f"no other published Azure Linux package that is linked to it.\n{MODULES} `b` (`a_open`). {LOADED}",
        ),
        (
            {"unlinked": ["b"], "users": {"b": ["a_open"], "curl": ["a_open"]}},
            f"`curl` (`a_open`).\n{MODULES} `b` (`a_open`). {LOADED}",
        ),
        ({"unchecked": 600}, "no other published Azure Linux package that is linked to it. Customers' own programs "),
    ],
)
def test_users_that_are_not_known(tmp_path: Path, fields: dict[str, Any], expected: str) -> None:
    """The report must not say that nobody uses a function if nobody knows."""
    changed = finding("abi-incompatible", "function int a_open(int)", "x", subject="liba.so.1", **fields)
    changed["symbols"] = ["a_open"]
    text = report.write(decide(tmp_path, comparison(libraries={"findings": [changed]})), RUN, RUN)
    assert f"- **Used by:** {expected}" in text
    assert ("reaches:** at least `a_open`" in text) == ("unknown" in fields)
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
    """Programs that were built with the published package use another one. It has to be so on both architectures."""
    changed = [
        finding("abi-incompatible", "function int a_open(int)", "x", symbols=["a_open"], outdated=outdated)
        for outdated in (["a_open@LIBA_0"], other)
    ]
    jobs = [comparison(libraries={"findings": [one]}) for one in changed]
    text = report.write(decide(tmp_path, *jobs), RUN, RUN)
    assert "### 1. FAIL: " in text
    assert ("Programs that were built with an older version of the library exchange wrong data" in text) == bool(other)
    assert ("Those that were built with the published package are not affected" in text) == bool(other)
    assert ("own programs only use it if they were built with an older version" in text) == bool(other)
    assert ("Programs that were built with the published headers exchange wrong data" in text) != bool(other)
    assert ("**Exported symbols that this reaches:** `a_open@LIBA_0`." in text) == bool(other)


@pytest.mark.parametrize(
    ("users", "expected"),
    [
        ({}, "no other published Azure Linux package.\n"),
        ({"curl": [], "git": []}, "`curl`, `git`. Whether they use what changed is not checked.\n"),
    ],
)
def test_packages_that_need_the_headers(tmp_path: Path, users: dict[str, list[str]], expected: str) -> None:
    """Nobody looks into their source code."""
    changed = CHANGED["headers"]["findings"][0] | {"users": users}
    text = report.write(decide(tmp_path, comparison(headers={"findings": [changed]})), RUN, RUN)
    assert f"- **Needed to build:** {expected}" in text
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
    ("packages", "successor", "expected"),
    [
        (["a"], "wget2", "So far, customers have `a`{}. The new one from `wget2` will replace it, so the"),
        (["a", "b"], "wget2", "So far, customers have `a`, `b`{}. The new ones from `wget2` will replace them, so"),
        (["a"], "", "Customers have `a`{}, because that is the highest one.\n"),
    ],
)
def test_packages_from_another_component(tmp_path: Path, packages: list[str], successor: str, expected: str) -> None:
    """The table only has the changed components, so the report says where these come from."""
    entry = {"component": "butane", "version": "0.29", "successor": successor, "packages": packages}
    text = report.write(decide(tmp_path, comparison() | {"takeovers": [entry]}), RUN, RUN)
    assert f"- **Note:** {expected.format(' from the component `butane`, version `0.29`')}" in text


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
    assert report.title(result) == "Compatibility of christopherco/CBL-Mariner PR 15: INCONCLUSIVE"
    text = report.write(result, RUN, RUN)
    positions = [text.find(part) for part in ["It conflicts.", *expected]]
    assert -1 not in positions
    assert positions == sorted(positions)
    assert "merged into" not in text


def test_title_fits_into_an_issue(tmp_path: Path) -> None:
    """GitHub refuses longer ones."""
    result = decide(tmp_path, comparison())
    result["components"] = {f"python-{number}-{'x' * 60}": {"change": "changed"} for number in range(5)}
    title = report.title(result)
    assert len(title) == report.MAX_TITLE
    assert title.endswith("\u2026: PASS")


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
