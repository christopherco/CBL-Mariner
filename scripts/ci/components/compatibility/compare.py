# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Compare the published packages of some components with builds of them, on one architecture.

This runs in a container without credentials and never runs anything from the packages. The
result is written after each check, so that a crash cannot hide what is already proven.
"""

from __future__ import annotations

import argparse
import copy
import functools
import itertools
import json
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

import dependencies
import headers
import inputs
import internal
import libraries
import metadata
import repositories
import rpms
import selftest
from dependencies import PUBLISHED
from libraries import Outcome, Side
from packages import counted
from problems import describe
from rules import CHECKS, LISTED, Change, Finding, group
from users import Users

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from inputs import Inputs
    from packages import Package

TOOLS = ("libabigail", "libsolv", "rpm", "dnf5", "createrepo_c", "binutils", "gcc")


class Surroundings:
    """Answers what the checks have to know about other packages, once a build is published."""

    def __init__(self, solver: dependencies.Dependencies, side: str) -> None:
        """Remember which build the questions are about."""
        self.solver = solver
        self.side = side
        self.brought: dict[str, set[str]] = {}

    def heirs(self, package: Package) -> list[str]:
        """List what an update installs in place of a published package: its new version, or what obsoletes it."""
        self.solver.look_from(self.side, package.repository)
        return self.solver.heirs(package)

    def brings(self, package: Package) -> set[str]:
        """List everything that an update installs because of a published package."""
        if package.name not in self.brought:
            self.brought[package.name] = self.solver.brings(self.heirs(package))
        return self.brought[package.name]

    def providers(self, package: Package, library: str) -> list[str]:
        """List the packages with a library that somebody can install who has this published package."""
        self.solver.look_from(self.side, package.repository)
        return self.solver.providers(library)

    def users(self, library: str) -> dict[str, set[str]]:
        """List the published packages of other components that need a library, with the symbol versions they need."""
        return self.solver.users(library)


def check_metadata(data: Inputs, side: str) -> Outcome:
    """Compare names, versions, Provides, file lists and scriptlets."""
    published, build = data.pair(side)
    surroundings = Surroundings(data.solver, side)
    changes = metadata.compare(published.packages, build.packages, rpms.is_newer, surroundings)
    changes |= metadata.broken_links(published.packages, build.packages, functools.partial(_elsewhere, data, side))
    return Outcome(changes | _shadowed(data, side, build), metadata.count(published.packages))


def _elsewhere(data: Inputs, side: str, places: set[str]) -> set[str]:
    """Find out which of these places the packages have that a build does not replace."""

    def entries() -> Iterator[tuple[str, bool]]:
        for package in data.others:
            # The metadata of a repository does not say which files are links.
            yield from ((f"{directory}{name}", kind != "dir") for kind, directory, name in package.files)
        for package in data.sides[PUBLISHED].packages:
            if package.component not in data.built[side]:
                yield from ((path, file.may_be_link) for path, file in package.files.items())

    found = set()
    for path, may_be_link in entries():
        other = metadata.location(path)
        found |= {place for place in places if metadata.is_at(place, other, may_be_link=may_be_link)}
    return found


def _shadowed(data: Inputs, side: str, build: Side) -> set[Change]:
    """List packages that nobody gets, because another component has a version that is not lower.

    That is normal for the gems of ruby, because some of them have a component of their own too. But
    if it applies to all packages of a component, the whole build is for nobody. If a separate
    repository has the higher version, those who switched that off still get the new one.
    """
    others = {package.component for package in build.packages}
    changes = {
        Change(
            "package-shadowed" if rival.ours.component in others else "version-not-higher",
            rival.ours.name,
            "",
            f"{rival.version} from {rival.component} -> {rival.ours.evr}",
        )
        for rival in data.shadowed[side]
        if rival.ours.component in data.built[side]
    }
    for rival in data.outranked[side]:
        if rival.ours.component in data.built[side]:
            repository, detail = rival.component.partition("/")[0], f"{rival.version} instead of {rival.ours.evr}"
            changes.add(Change("update-hidden", rival.ours.name, repository, rival.ours.name, detail, ""))
    return changes


def check_headers(data: Inputs, side: str) -> Outcome:
    """Compare what the public headers define."""
    published, build = data.pair(side)
    surroundings = Surroundings(data.solver, side)
    coverage = libraries.Coverage(published, build, surroundings)
    new = {package.name: package for package in build.packages}
    everything: dict[str, str | None] = {}
    changes = set()
    for package in published.packages:
        if not (before := published.headers(package)):
            continue
        everything |= before
        successor = next((new[name] for name in surroundings.heirs(package) if name in new), None)
        if successor is None:
            continue  # The whole package is gone, which is a finding of another check.
        after = build.headers(successor)
        if missing := before.keys() - after.keys():
            # Headers can move to a package that this one brings along.
            brought = [build.headers(new[name]) for name in sorted(surroundings.brings(package) & new.keys())]
            after |= {path: texts[path] for texts in brought for path in missing & texts.keys()}
        is_compared = functools.partial(coverage.includes, package.component)
        changes |= headers.compare((package, successor), before, after, is_compared)
    examined = headers.count(everything) if everything else "no public headers"
    return Outcome(changes, examined, coverage.problems)


def check_libraries(data: Inputs, side: str) -> Outcome:
    """Compare names, symbols and types of the shared libraries."""
    only = data.suspects if side == "before" else None
    return libraries.compare(*data.pair(side), Surroundings(data.solver, side), only)


def check_others(data: Inputs, side: str) -> Outcome:
    """Find other packages that cannot be installed or rebuilt any more after a build is published."""
    broken, total = data.solver.broken_others(side)
    changes = dependencies.compare_others(broken, data.solver.exclusions(side))
    return Outcome(changes, f"{total} published binary and source packages")


def check_new(data: Inputs, side: str) -> Outcome:
    """Find missing dependencies of a build, and its conflicts with the files of other packages."""
    published, build = data.pair(side)
    old, new = (
        (data.solver.broken_builds(PUBLISHED), published.packages),
        (data.solver.broken_builds(side), build.packages),
    )
    outcome = Outcome(dependencies.compare_builds(old, new), counted(len(build.packages), "package"))
    try:
        conflicts, compared = _conflicts(data, build, side)
        if conflicts:
            conflicts -= _conflicts(data, published, PUBLISHED)[0]
    except Exception as error:  # noqa: BLE001 - What is missing is known already.
        traceback.print_exc()
        outcome.unfinished.append(f"Whether other packages have the same files is not clear: {describe(error)}.")
    else:
        outcome.changes |= conflicts
        others = f"{counted(compared, 'other package')} {'has' if compared == 1 else 'have'}"
        outcome.examined += f"; {others} files in the same places"
    return outcome


def _by_place(files: dict[str, Any]) -> dict[str, list[Any]]:
    """Sort the files of a package by the place where they end up. A package can name one place in several ways."""
    places: dict[str, list[Any]] = {}
    for path, file in files.items():
        places.setdefault(metadata.location(path), []).append(file)
    return places


def _conflicts(data: Inputs, side: Side, view: str) -> tuple[set[Change], int]:
    """Compare files that several packages contain, the way RPM does it before it installs them together.

    For RPM, files that a package only names (%ghost) match everything.
    """
    places = {
        metadata.location(path)
        for package in side.packages
        for path, file in package.files.items()
        # Every package with programs has the same directories for build IDs.
        if not file.ghost and not (file.is_directory and "/.build-id" in path)
    }
    neighbours = [p for p in data.others if any(metadata.location(f"{file[1]}{file[2]}") in places for file in p.files)]
    entries = {package.name: _by_place(rpms.file_entries(package.path)) for package in side.packages}
    ours = set(entries)
    others = repositories.file_entries(neighbours, data.work / "headers")
    entries |= {name: _by_place(files) for name, files in others.items()}
    changes = set()
    for package in side.packages:
        for other, files in entries.items():
            # Two packages of the same build only have to be compared once.
            if other == package.name or (other in ours and other < package.name):
                continue
            shared = places & entries[package.name].keys() & files.keys()
            different = {
                place
                for place in shared
                if not all(a.matches(b) for a, b in itertools.product(entries[package.name][place], files[place]))
            }
            if different:
                # Somebody who has the package can have everything from these repositories.
                repository = "nvidia" if package.repository == "nvidia" else "builddeps"
                data.solver.look_from(view, repository)
                if data.solver.excludes(package.name, other):
                    continue
                if other not in ours:
                    # If it needs something that is no longer published, nobody can have both.
                    data.solver.look_from(PUBLISHED, repository)
                    if not data.solver.fits([other]):
                        continue
                changes |= {Change("file-conflict", package.name, other, place) for place in different}
    return changes, len(neighbours)


CHECK_FUNCTIONS: dict[str, Callable[[Inputs, str], Outcome]] = {
    "metadata": check_metadata,
    "headers": check_headers,
    "new": check_new,
    "others": check_others,
    "libraries": check_libraries,
}


def run(data: Inputs, check: str) -> dict[str, Any]:
    """Run one check. Set apart what the build without the PR has too, because the PR does not cause it."""
    after = CHECK_FUNCTIONS[check](data, "after")
    before = Outcome()
    data.suspects = {change.subject for change in after.changes if change.kind in internal.TYPES}
    if after.changes and data.built.get("before"):
        try:
            before = CHECK_FUNCTIONS[check](data, "before")
        except Exception as error:  # noqa: BLE001 - What the PR changes is known, only not who caused it.
            traceback.print_exc()
            before = Outcome(unfinished=[f"It did not finish: {describe(error)}."])
    existing = {change for change in after.changes if change in before.changes and change.kind != "version-not-higher"}
    users = Users(data, before.changes)
    changes, older = users.set_apart(after.changes - existing)
    existing |= older
    caused = group(users.promote(changes))
    if check in {"libraries", "headers"}:
        users.add_to([finding for finding in caused if finding.rule.level != LISTED])
    problems = users.problems
    if check == "libraries":
        try:
            caused = _set_apart(data, copy.deepcopy(caused))
        except Exception as error:  # noqa: BLE001 - In doubt, everything counts.
            traceback.print_exc()
            problems.append(f"Whether programs can use what changed is not clear: {describe(error)}.")
    return {
        "examined": after.examined,
        "unfinished": after.unfinished
        + problems
        + _add_today(data, caused)
        + [f"For 4.0 without this PR: {text}" for text in before.unfinished],
        "findings": [asdict(finding) for finding in caused],
        "existing": [asdict(finding) for finding in group(existing) if finding.rule.level != LISTED],
    }


def _add_today(data: Inputs, findings: list[Finding]) -> list[str]:
    """Look up which broken packages work again with everything that is published by now. Return what went wrong."""
    prefixes = {"package-broken": "", "source-broken": dependencies.SOURCE}
    broken = [finding for finding in findings if finding.kind in prefixes]
    if not broken:
        return []
    try:
        works = data.works_today({f"{prefixes[finding.kind]}{item}" for finding in broken for item, _ in finding.items})
    except Exception as error:  # noqa: BLE001 - They are broken by the PR in any case.
        traceback.print_exc()
        return [f"Whether the broken packages work again today is not clear: {describe(error)}."]
    for finding in broken:
        names = {item: f"{prefixes[finding.kind]}{item}" for item, _ in finding.items}
        finding.today = {item: works[name] for item, name in names.items() if name in works}
    return []


def _set_apart(data: Inputs, findings: list[Finding]) -> list[Finding]:
    """Move what programs cannot use out of the findings, going by the headers of each component."""
    published, _ = data.pair("after")
    components = {package.name: package.component for package in published.packages}

    @functools.cache
    def vocabulary(component: str) -> internal.Vocabulary:
        packages = published.of(component).packages
        texts = [entry for package in packages for entry in published.near_headers(package).items()]
        return internal.vocabulary(texts, set().union(*(rpms.static_imports(package) for package in packages)))

    interfaces = {(library.package, library.name): library.elf for library in published.libraries}
    return internal.set_apart(findings, lambda package: vocabulary(components[package]), interfaces)


def plan_transactions(data: Inputs) -> dict[str, Any]:
    """Choose groups of packages that can be installed together, for each repository that they are in.

    Each task also has the versions that a system must have afterwards. They come from the
    solver, because dnf can prefer a package from elsewhere. Those that it therefore never
    installs are listed too.

    Packages for features that a Rust crate dropped are left out. They need the old version of the
    crate, so dnf would hold it back, but customers do not install them.
    """
    published, build = data.pair("after")
    views = {PUBLISHED: published, "after": build} | ({"before": build} if data.built.get("before") else {})
    names = {package.name for side in (published, build) for package in side.packages}
    dropped = metadata.dropped_features(published.packages, build.packages, Surroundings(data.solver, "after"))
    tasks = []
    for repository, enabled in repositories.ENABLED.items():
        versions = {}
        for view in views:
            data.solver.look_from(view, repository)
            versions[view] = data.solver.versions(names)
        for action, view in (("install", "after"), ("update", PUBLISHED)):
            data.solver.look_from(view, repository)
            here = [
                package.name
                for package in views[view].packages
                if package.repository == repository
                and versions[view].get(package.name) == package.evr
                and package.name not in dropped
            ]
            tasks += [
                {
                    "action": action,
                    "names": group,
                    "repositories": list(enabled),
                    "versions": versions,
                    "hidden": sorted({package.name for package in published.packages}),
                    "dropped": sorted(dropped),
                }
                for group in data.solver.groups(sorted(here))
            ]
    tried = {name for task in tasks if task["action"] == "install" for name in task["names"]}
    ours = {rival.ours.name for rival in data.shadowed["after"]} | {package.name for package in build.packages}
    return {"tasks": tasks, "untried": sorted(ours - tried), "dropped": sorted(dropped)}


def main() -> int:
    """Run all checks that do not install anything."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", required=True)
    parser.add_argument("--plan", type=Path, required=True, help="JSON with the components and the time to go back to")
    parser.add_argument("--builds", type=Path, required=True, help="directory with the results of the build jobs")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    missing = {"examined": "", "unfinished": ["The comparison stopped too early."], "findings": [], "existing": []}
    evidence = {"tools": rpms.versions(TOOLS), "repositories": [], "packages": []}
    # The report says what was built, even if nothing can be compared.
    builds = inputs.read_statuses(args.arch, plan["components"], args.builds)
    result: dict[str, Any] = {"versions": {}, "builds": builds, "evidence": evidence}
    result["checks"] = dict.fromkeys(("self-test", *CHECKS), missing)

    def save() -> None:
        args.output.write_text(json.dumps(result, indent=1, sort_keys=True), encoding="utf-8")

    save()
    result["checks"]["self-test"] = selftest.run(args.work / "self-test")
    save()
    try:
        data = inputs.collect(args.arch, plan, args.builds, args.work)
    except Exception as error:
        problem = {"unfinished": [f"The packages could not be read: {describe(error)}."]}
        result["checks"] |= dict.fromkeys(CHECKS, missing | problem)
        save()
        raise
    result |= {"versions": data.versions, "builds": data.builds, "evidence": result["evidence"] | data.evidence}
    result["takeovers"] = data.takeovers()
    if not any(side.packages for side in data.pair("after")) and not data.shadowed["after"]:
        statuses = {build["status"] for build in data.builds["after"].values()}
        nothing: dict[str, Any] = missing | {"unfinished": ["There is no new package to compare."]}
        if statuses <= {"absent", "foreign"}:
            is_published = any(PUBLISHED in versions for versions in data.versions.values())
            text = "customers get its packages from another component" if is_published else "never published"
            text = f"not built for {args.arch}" if "foreign" in statuses else text
            nothing |= {"skipped": True, "examined": text, "unfinished": []}
        result["checks"] |= dict.fromkeys(CHECKS, nothing)
        save()
        return 0
    for check in CHECK_FUNCTIONS:
        start = time.monotonic()
        try:
            result["checks"][check] = run(data, check)
        except Exception as error:  # noqa: BLE001 - A failure of one check must not lose the results of the others.
            traceback.print_exc()
            result["checks"][check] = missing | {"unfinished": [f"It did not finish: {describe(error)}."]}
        print(f"{CHECKS[check]}: {time.monotonic() - start:.0f} seconds", flush=True)
        save()
    (args.work / "transactions.json").write_text(json.dumps(plan_transactions(data)), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
