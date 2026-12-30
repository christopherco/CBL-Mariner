# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Combine what the checks found on each architecture, and decide about the pull request (PR).

The files from the comparison jobs are untrusted: scripts in the packages of the PR ran in
one of their containers. If a file is missing or has another form than expected, its checks
did not finish.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from markup import code, sentence
from packages import counted
from rules import CHECKS, KINDS, LEVELS, LISTED, Finding

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

ARCHITECTURES = ("x86_64", "aarch64")
# The first one that applies counts, so an unfinished check never hides something that is proven broken.
RESULTS = ("FAIL", "INCONCLUSIVE", "REVIEW", "PASS")
# There was nothing to look at, so this does not count.
SKIPPED = "SKIPPED"
TITLES = {"builds": "Builds", "self-test": "Self-test of the tools", **CHECKS}
BUILD_PROBLEMS = {
    "failed": "{name} does not build {side} this PR.",
    "timeout": "The build of {name} {side} this PR took too long.",
    "unreachable": "The packages that {name} needs to build could not be downloaded.",
    "missing": "The job that builds {name} {side} this PR did not finish.",
}
# What the report says about each repository and package.
EVIDENCE = {"repositories": ("url", "sha256", "packages"), "packages": ("side", "file", "sha256")}
# No repository has so many packages.
MAX_PACKAGES = 1_000_000


@dataclass
class Check:
    """What one check says about one architecture."""

    examined: str = ""
    unfinished: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    existing: list[Finding] = field(default_factory=list)
    skipped: bool = False

    @property
    def result(self) -> str:
        """The result of this check alone."""
        if self.skipped:
            return SKIPPED
        reached = {finding.level.upper() for finding in self.findings} | {"PASS"}
        reached |= {"INCONCLUSIVE"} if self.unfinished else set()
        return next(result for result in RESULTS if result in reached)


@dataclass
class Architecture:
    """Everything that the comparison job of one architecture handed over."""

    checks: dict[str, Check] = field(
        default_factory=lambda: {name: Check(unfinished=["The comparison did not run."]) for name in TITLES}
    )
    versions: dict[str, dict[str, Any]] = field(default_factory=dict)
    logs: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)


def _finding(raw: dict[str, Any]) -> Finding:
    """Read a finding."""
    if raw["kind"] not in KINDS or raw["unchecked"] not in range(MAX_PACKAGES):
        raise ValueError("a finding has another form than expected")
    users = {str(name): [str(item) for item in used] for name, used in raw["users"].items()}
    return Finding(
        kind=raw["kind"],
        package=str(raw["package"]),
        subject=str(raw["subject"]),
        items=[(str(item), str(detail)) for item, detail in raw["items"]],
        symbols=[str(symbol) for symbol in raw["symbols"]],
        outdated=[str(symbol) for symbol in raw["outdated"]],
        today={str(name): works is True for name, works in raw["today"].items()},
        users=users,
        unlinked=None if raw["unlinked"] is None else [name for name in users if name in raw["unlinked"]],
        unchecked=int(raw["unchecked"]),
        unknown=sentence(raw["unknown"]),
        is_ambiguous=raw["is_ambiguous"] is True,
        variables=[str(symbol) for symbol in raw.get("variables", ())],
        described=[str(symbol) for symbol in raw.get("described", ())],
    )


def _check(raw: dict[str, Any]) -> Check:
    """Read the result of a check."""
    findings, existing = ([_finding(entry) for entry in raw[name]] for name in ("findings", "existing"))
    unfinished = [sentence(text) for text in raw["unfinished"]]
    return Check(sentence(raw["examined"]), unfinished, findings, existing, skipped=raw.get("skipped") is True)


def _build_problems(builds: dict[str, dict[str, Any]], preposition: str) -> list[str]:
    """Say which components have no build."""
    return [
        BUILD_PROBLEMS[build["status"]].format(name=code(str(name)), side=preposition)
        for name, build in builds.items()
        if build["status"] in BUILD_PROBLEMS
    ]


def _build_check(builds: dict[str, dict[str, dict[str, Any]]], arch: str) -> Check:
    """Say what was built. If something is missing without the PR, there is a note about that."""
    foreign = [code(str(name)) for name, build in builds["after"].items() if build["status"] == "foreign"]
    before, after = (sum(b["status"] == "built" for b in builds[side].values()) for side in ("before", "after"))
    sides = [text for text, number in (("without", before), ("with", after)) if number]
    if before != after and len(sides) > 1:
        sides[1] = f"{after} with"
    texts = [f"{counted(before or after, 'component')} {' and '.join(sides)} this PR"] if sides else []
    texts += [f"not built for {arch}: {', '.join(foreign)}"] if foreign else []
    is_skipped = len(foreign) == len(builds["after"])
    return Check("; ".join(texts), _build_problems(builds["after"], "with"), skipped=is_skipped)


def _build_notes(builds: dict[str, dict[str, dict[str, Any]]]) -> list[str]:
    """Say what a reader has to know about how the packages were built. None of it changes the result."""
    lost = "So differences that 4.0 already has count as differences of this PR."
    notes = [f"{text} {lost}" for text in _build_problems(builds["before"], "without")]
    for name, build in builds["after"].items():
        if needs := " and ".join(code(str(other)) for other in build.get("needs", ())):
            notes.append(
                f"{code(str(name))} was built with the new packages of {needs}. Production starts all builds of a PR "
                f"at the same time, so {needs} must be built and published there before {code(str(name))}."
            )
    return notes


def _takeover_notes(takeovers: list[dict[str, Any]]) -> list[str]:
    """Say which packages customers have from other components."""
    notes = []
    for entry in takeovers:
        names = ", ".join(code(str(name)) for name in entry["packages"])
        # In a separate repository, the component often has the same name.
        repository, _, component = str(entry["component"]).rpartition("/")
        origin = f"repository {code(repository)}" if repository else f"component {code(component)}"
        text = f"{names} from the {origin}, version {code(str(entry['version']))}"
        one, it = ("one", "it") if len(entry["packages"]) == 1 else ("ones", "them")
        if entry["successor"]:
            place = "this PR" if repository else code(str(entry["successor"]))
            source = f"The new {one} from {place} will replace {it}"
            notes.append(f"So far, customers have {text}. {source}, so the comparison starts from there.")
        else:
            notes.append(f"Customers have {text}, because that is the highest one.")
    return notes


def _comparison(data: dict[str, Any], arch: str) -> Architecture:
    """Read the result of the checks that install nothing."""
    checks = {name: _check(data["checks"][name]) for name in TITLES if name in data["checks"]}
    result = Architecture(
        versions={
            str(name): {str(side): str(entry["version"]) for side, entry in sides.items()}
            # Whether the build with a merged PR is not published yet.
            | {"pending": "after" in sides and ("now" not in sides or sides["now"].get("is_older") is True)}
            for name, sides in data["versions"].items()
        },
        evidence={
            "tools": {str(name): str(version) for name, version in data["evidence"]["tools"].items()},
            **{
                kind: [{key: str(entry[key]) for key in keys} for entry in data["evidence"][kind]]
                for kind, keys in EVIDENCE.items()
            },
        },
    )
    result.checks |= checks
    if builds := data["builds"]:
        result.checks["builds"] = _build_check(builds, arch)
        result.notes = _takeover_notes(data.get("takeovers", [])) + _build_notes(builds)
        result.logs = {str(name): str(build["log"]) for name, build in builds["after"].items() if build.get("log")}
    return result


def read_architecture(directory: Path, arch: str) -> Architecture:
    """Read the files of a comparison job. What cannot be read did not finish."""
    result = Architecture()
    try:
        result = _comparison(json.loads((directory / "result.json").read_text(encoding="utf-8")), arch)
    except Exception as error:  # noqa: BLE001 - It can have anything in it, and there has to be a report.
        print(f"{directory.name}: no result of the comparison: {error!r}")
    if not result.checks["transactions"].skipped:
        try:
            result.checks["transactions"] = _check(json.loads((directory / "transactions.json").read_text("utf-8")))
        except Exception as error:  # noqa: BLE001 - The same applies here.
            print(f"{directory.name}: no result of the transactions: {error!r}")
    return result


def _merge(findings: Iterable[tuple[str, Finding]]) -> list[dict[str, Any]]:
    """Combine the findings of all architectures, and sort them by how serious they are."""
    merged: dict[tuple[str, str, str], list[tuple[str, Finding]]] = {}
    for arch, finding in findings:
        merged.setdefault((finding.kind, finding.package, finding.subject), []).append((arch, finding))
    kinds = list(KINDS)
    result = []
    for key in sorted(merged, key=lambda k: (kinds.index(k[0]), k)):
        items: dict[tuple[str, str], list[str]] = {}
        users: dict[str, set[str]] = {}
        for arch, finding in merged[key]:
            for item in finding.items:
                items.setdefault(item, []).append(arch)
            for name, used in finding.users.items():
                users.setdefault(name, set()).update(used)
        today: dict[str, list[bool]] = {}
        for name, works in ((name, works) for _, finding in merged[key] for name, works in finding.today.items()):
            today.setdefault(name, []).append(works)
        unlinked = [set(finding.unlinked) for _, finding in merged[key] if finding.unlinked is not None]
        linked = set().union(*(finding.users.keys() - {*(finding.unlinked or ())} for _, finding in merged[key]))
        outdated = [set(finding.outdated) for _, finding in merged[key]]
        symbols, variables, described = (
            sorted({symbol for _, finding in merged[key] for symbol in getattr(finding, name)})
            for name in ("symbols", "variables", "described")
        )
        total = Finding(
            *key,
            items=sorted(items),
            symbols=symbols,
            variables=variables,
            described=described,
            users={name: sorted(used) for name, used in sorted(users.items())},
            outdated=sorted(set().union(*outdated)) if all(outdated) else [],
            unknown=next((finding.unknown for _, finding in merged[key] if finding.unknown), ""),
            is_ambiguous=any(finding.is_ambiguous for _, finding in merged[key]),
        )
        result.append(
            {
                "level": total.level,
                "check": total.rule.check,
                "kind": total.kind,
                "title": total.title,
                "effect": total.effect,
                "package": total.package,
                "subject": total.subject,
                "architectures": [arch for arch, _ in merged[key]],
                "items": [
                    {"name": name, "detail": detail, "architectures": items[name, detail]}
                    for name, detail in total.items
                ],
                "symbols": total.symbols,
                "variables": total.variables,
                "described": total.described,
                "outdated": total.outdated,
                "users": total.users,
                "unlinked": sorted(set().union(*unlinked) - linked) if unlinked else None,
                "unchecked": max(finding.unchecked for _, finding in merged[key]),
                "customers": total.customers,
                "today": {name: all(works) for name, works in sorted(today.items())},
                "unknown": total.unknown,
                "is_ambiguous": total.is_ambiguous,
            }
        )
    return sorted(result, key=lambda finding: LEVELS.index(finding["level"]))


def _reason(result: dict[str, Any], problems: list[tuple[str, str, str]]) -> str:
    """Say in one sentence why this is the result."""
    findings, has_notes = result["findings"], bool(result["notes"])
    if result["result"] == "PASS":
        if result["existing"]:
            ending = ", and the report has notes to read" if has_notes else ""
            return f"No check found a new problem, but 4.0 already has some without this PR{ending}."
        # A note can ask for something, such as an order for the builds.
        ending = "but read the notes in the report" if has_notes else "so there is nothing to do"
        return f"No check found a problem, {ending}."
    if result["result"] == "INCONCLUSIVE":
        first, text, _ = problems[0]
        checks, architectures = (dict.fromkeys(p[part] for p in problems if p[1] == text) for part in (0, 2))
        # What stops all of them is no problem of the first one.
        title = "" if first == "builds" or CHECKS.keys() <= checks.keys() else f"{TITLES[first]}: "
        return f"{title}{text.removesuffix('.')} on {' and '.join(architectures)}."
    more = len(findings) - 1
    others = f" (and {counted(more, 'more finding')})" if more else ""
    return f"{findings[0]['title']}{others}."


def decide(plan: dict[str, Any], comparisons: Path) -> dict[str, Any]:
    """Combine the plan and the comparisons into the final result."""
    components: dict[str, dict[str, Any]] = {
        name: {"change": change, "versions": {}} for name, change in plan.get("components", {}).items()
    }
    result: dict[str, Any] = {
        "pull_request": {key: plan.get(key) for key in ("repository", "number", "title", "state", "head")},
        "commits": {key: plan.get(key) for key in ("before", "after")},
        "published_as_of": datetime.fromtimestamp(plan["as_of"], UTC).isoformat() if "as_of" in plan else None,
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "components": components,
        "checks": {},
        "logs": [],
        "notes": [*plan.get("notes", ())],
        "evidence": {},
    }
    if problem := plan.get("problem"):
        return result | {"result": "INCONCLUSIVE", "reason": problem, "findings": [], "existing": [], "listed": []}

    findings: list[tuple[str, Finding]] = []
    existing: list[tuple[str, Finding]] = []
    problems: list[tuple[str, str, str]] = []
    notes: dict[str, list[str]] = {}
    for name in ARCHITECTURES:
        arch = read_architecture(comparisons / f"comparison-{name}", name)
        for key, check in arch.checks.items():
            findings += [(name, finding) for finding in check.findings]
            existing += [(name, finding) for finding in check.existing]
            problems += [(key, text, name) for text in check.unfinished]
            row = {"result": check.result, "examined": check.examined, "unfinished": check.unfinished}
            result["checks"].setdefault(key, {})[name] = row
        for text in arch.notes:
            notes.setdefault(text, []).append(name)
        for component in components.keys() & arch.versions.keys():
            # Not everything gets published for both architectures at the same time.
            components[component]["versions"][name] = arch.versions[component]
        result["logs"] += [{"component": key, "architecture": name, "text": log} for key, log in arch.logs.items()]
        result["evidence"][name] = arch.evidence

    merged = _merge(findings)
    result["listed"] = [finding for finding in merged if finding["level"] == LISTED]
    result["findings"] = [finding for finding in merged if finding["level"] != LISTED]
    result["existing"] = _merge(existing)
    result["notes"] += [
        text if len(names) == len(ARCHITECTURES) else f"On {names[0]}: {text}" for text, names in notes.items()
    ]
    if plan.get("changes_azldev"):
        result["notes"].append(
            "This PR also changes the version of azldev, which builds the packages. The new version built those with "
            "this PR."
        )
    reached = {row["result"] for rows in result["checks"].values() for row in rows.values()}
    result["result"] = next(name for name in RESULTS if name in reached)
    result["reason"] = _reason(result, problems)
    return result
