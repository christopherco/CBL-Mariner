# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Collect what the checks compare: the published packages and the builds without and with the PR."""

from __future__ import annotations

import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, NamedTuple

import repositories
import rpms
from dependencies import PUBLISHED, SOURCES, Dependencies
from libraries import Side, find_libraries, is_wanted, link_targets
from packages import component_of, evr_of, some_of, version_of
from repositories import CHANNELS, SEPARATE

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from packages import Package

# The repositories that have source packages and debug information.
COMPLETE = ("base", "builddeps")
COMPARABLE = {"built", "absent", "foreign"}
OTHER_ARCHITECTURE = {"x86_64": "aarch64", "aarch64": "x86_64"}
SIDES = ("before", "after")
# How many versions the table names if customers have the packages of a component from others.
MAX_VERSIONS = 3


class Rival(NamedTuple):
    """A package of a build, and the one with the same name that another component has."""

    ours: Package
    component: str
    version: str


@dataclass
class Inputs:
    """All packages, by the side that they are on: published, before or after the PR."""

    arch: str
    components: list[str]
    as_of: int | None
    work: Path
    solver: Dependencies
    sides: dict[str, Side] = field(default_factory=dict)
    # What the build jobs say about each component: its status, and more that build.py knows.
    builds: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    # The components that can be compared on a side: they were built, or are not meant to exist there.
    built: dict[str, set[str]] = field(default_factory=dict)
    # The packages of a build that take the place of one from another component, and those that nobody gets
    # because another component has a version that is not lower.
    taken: dict[str, list[Rival]] = field(default_factory=dict)
    shadowed: dict[str, list[Rival]] = field(default_factory=dict)
    # The packages of a build that customers do not get, because a separate repository has a version that is not lower.
    # All checks leave out those from there, like somebody who has switched that repository off.
    outranked: dict[str, list[Rival]] = field(default_factory=dict)
    left_out: dict[str, Any] = field(default_factory=dict)
    # The published repositories, first with packages and then with source packages.
    channels: list[repositories.Repository] = field(default_factory=list)
    sources: list[repositories.Repository] = field(default_factory=list)
    # The newest published packages of all other components.
    others: list[Any] = field(default_factory=list)
    # The libraries with changed types. Only these are compared again without the PR, because that takes long.
    suspects: set[str] = field(default_factory=set)
    versions: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    evidence: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: {"repositories": [], "packages": []})

    def load(self, name: str, path: str, *, files: bool = False) -> repositories.Repository:
        """Read a published repository and take a note of its state."""
        result = repositories.load(name, path, self.work / "cache", self.as_of, files=files)
        entry = {"url": result.url, "sha256": result.checksum, "packages": len(result.packages)}
        self.evidence["repositories"].append(entry)
        return result

    def pair(self, side: str) -> tuple[Side, Side]:
        """Return the published packages and a build, both without components that were not built."""
        parts = []
        taken = {rival.ours.name for rival in self.taken.get(side, ())}
        for source in (self.sides[PUBLISHED], self.sides[side]):
            packages = [
                package
                for package in source.packages
                if package.component in self.built[side] and (not package.successor or package.name in taken)
            ]
            names = {package.name for package in packages}
            libraries = [library for library in source.libraries if library.package in names]
            parts.append(Side(packages, source.root, source.debug, libraries))
        return parts[0], parts[1]

    def add_side(self, side: str, packages: list[Package], debug: list[Path]) -> None:
        """Unpack the packages of a side."""
        result = Side(packages, self.work / "unpacked" / side, self.work / "debug" / side)
        targets = link_targets(packages)

        def unpack(package: Package) -> None:
            rpms.unpack(package.path, result.root / package.name, is_wanted(package, targets))

        with ThreadPoolExecutor() as executor:
            list(executor.map(unpack, packages))
        result.libraries = find_libraries(result)
        rpms.unpack_debug(debug, result.debug, {library.elf.build_id for library in result.libraries})
        self.sides[side] = result
        for path in [package.path for package in packages] + debug:
            entry = {"side": side, "file": path.name, "sha256": repositories.sha256(path)}
            self.evidence["packages"].append(entry)

    def takeovers(self) -> list[dict[str, Any]]:
        """List what customers have from other components, and the component of this PR that replaces it.

        If they get nothing at all of a build, its packages are here without a successor.
        """
        used = {package.component for package in self.sides["after"].packages}
        rivals = [(rival, rival.ours.component) for rival in self.taken["after"]]
        rivals += [(rival, "") for rival in self.shadowed["after"] if rival.ours.component not in used]
        found: dict[tuple[str, str, str], list[str]] = {}
        for (ours, component, version), successor in rivals:
            if ours.component in self.built["after"]:
                found.setdefault((component, version, successor), []).append(ours.name)
        return [
            {"component": component, "version": version, "successor": successor, "packages": sorted(names)}
            for (component, version, successor), names in sorted(found.items())
        ]

    def works_today(self, names: Iterable[str]) -> dict[str, bool]:
        """Tell which packages can be installed or built with everything that is published by now.

        Without an answer, nothing of the changed components was published since the time that this looks at.
        """
        if not any(
            component_of(package.rpm_sourcerpm) in self.components for c in self.channels for package in c.later
        ):
            return {}
        solver = Dependencies(self.arch, set())
        self.add_repositories(solver, self.work / "today", today=True)
        return solver.works(names)

    def packages_in(self, repository: repositories.Repository, *, today: bool = False) -> list[Any]:
        """List the packages of a repository, without those that the checks leave out."""
        packages = repository.packages + (repository.later if today else [])
        return [p for p in packages if repository.name not in SEPARATE or p.name not in self.left_out]

    def add_repositories(self, solver: Dependencies, directory: Path, *, today: bool = False) -> None:
        """Tell a solver about everything that is published. Only the newest version of a package counts."""
        for name, group in (("", self.channels), (SOURCES, self.sources)):
            for repository in group:
                target = directory / name / repository.name
                repositories.write(repositories.newest(self.packages_in(repository, today=today)), target)
                if name:
                    solver.add_sources(repository.name, target)
                else:
                    solver.add(PUBLISHED, repository.name, target)


def read_statuses(arch: str, components: Iterable[str], builds: Path) -> dict[str, dict[str, dict[str, Any]]]:
    """Read what the build jobs of an architecture say about each component."""
    found = {side: _read_status(builds / f"build-{side}-{arch}") for side in SIDES}
    return {
        side: {name: status.get(name, {"status": "missing"}) for name in components} for side, status in found.items()
    }


def collect(arch: str, plan: dict[str, Any], builds: Path, work: Path) -> Inputs:
    """Read the published packages, and the builds that earlier jobs made."""
    components = sorted(plan["components"])
    inputs = Inputs(arch, components, plan["as_of"], work, Dependencies(arch, set(components)))
    inputs.builds = read_statuses(arch, components, builds)
    found = {side: _read_build(inputs, side, builds) for side in SIDES}
    _add_published(inputs, _find_published(inputs, {side: packages for side, (packages, _) in found.items()}))
    for side, (packages, debug) in found.items():
        _add_build(inputs, side, builds, packages, debug)
    return inputs


def _newest_by_name(channels: Iterable[repositories.Repository], names: set[str]) -> dict[str, tuple[str, Any]]:
    """Find the highest version of each of these packages in some repositories, with the name of its repository."""
    best: dict[str, tuple[str, Any]] = {}
    for channel in channels:
        for package in repositories.newest(package for package in channel.packages if package.name in names):
            if package.name not in best or rpms.is_newer(package, best[package.name][1]):
                best[package.name] = channel.name, package
    return best


def _what_customers_have(inputs: Inputs, names: set[str], build: list[Package]) -> dict[str, tuple[str, Any]]:
    """Find what dnf installs from production for each of these names, with its repository.

    That can be from a separate repository. If the build with the PR is not higher, it stays that way.
    So the checks leave that package out, and compare the build with what our repositories have.
    """
    ours, theirs = (
        _newest_by_name([c for c in inputs.channels if (c.name in SEPARATE) is is_separate], names)
        for is_separate in (False, True)
    )
    new = {package.name: package for package in repositories.newest(build)}
    for name, (repository, package) in theirs.items():
        if name in ours and not rpms.is_newer(package, ours[name][1]):
            continue
        if name in new and not rpms.is_newer(new[name], package):
            inputs.left_out[name] = package
        else:
            ours[name] = repository, package
    return ours


def _find_rivals(inputs: Inputs, side: str, build: list[Package], published: dict[str, tuple[str, Any]]) -> None:
    """Sort out which packages of a build take the place of one from another component, and which nobody gets."""
    inputs.taken[side], inputs.shadowed[side], inputs.outranked[side] = [], [], []
    best = {package.name: package for package in repositories.newest(build)}
    for ours in build:
        _, theirs = published.get(ours.name, ("", None))
        if best[ours.name] is not ours:
            # Another changed component has it too.
            inputs.shadowed[side].append(Rival(ours, best[ours.name].component, best[ours.name].evr))
            continue
        if theirs and (component := component_of(theirs.rpm_sourcerpm)) not in inputs.components:
            rivals = inputs.taken if rpms.is_newer(ours, theirs) else inputs.shadowed
            rivals[side].append(Rival(ours, component, evr_of(theirs)))
            if rivals is inputs.shadowed:
                continue
        higher = inputs.left_out.get(ours.name)
        if higher and not rpms.is_newer(ours, higher):
            inputs.outranked[side].append(Rival(ours, component_of(higher.rpm_sourcerpm), evr_of(higher)))


def _find_published(inputs: Inputs, builds: dict[str, list[Package]]) -> list[tuple[str, Any]]:
    """Read the published repositories. Return what customers have of the changed components, with its repository.

    That is the highest version of each package. If another component has that, it only matters
    if a build has a higher one. What a separate repository has belongs to other components too.
    """
    inputs.channels = [inputs.load(name, f"{name}/{inputs.arch}", files=True) for name in repositories.REPOSITORIES]
    inputs.sources = [inputs.load(name, f"{name}/srpms") for name in COMPLETE]
    # The names of the packages of each component.
    names: dict[str, set[str]] = defaultdict(set)
    for package in (package for packages in builds.values() for package in packages):
        names[package.component].add(package.name)
    for name in inputs.components:
        newest = [package for _, package in repositories.newest_build(name, inputs.channels)]
        names[name] |= {package.name for package in newest}
        for package in newest[:1]:
            entry = {"version": version_of(package.rpm_sourcerpm), "built": package.time_build}
            inputs.versions.setdefault(name, {})[PUBLISHED] = entry
        today = {package.name: package for _, package in repositories.newest_build(name, inputs.channels, today=True)}
        for package in [*today.values()][:1]:
            ours = [p for p in builds["after"] if p.component == name and p.name in today]
            is_older = any(rpms.is_newer(p, today[p.name]) for p in ours)
            entry = {"version": version_of(package.rpm_sourcerpm), "is_older": is_older}
            inputs.versions.setdefault(name, {})["now"] = entry
    published = _what_customers_have(inputs, set().union(*names.values()), builds["after"])
    for name in inputs.components:
        had = [published[package][1] for package in sorted(names[name] & published.keys())]
        origins = [component_of(package.rpm_sourcerpm) for package in had]
        if had and name not in origins:
            # Customers have nothing from the component itself, so its own version is not what counts.
            versions = [f"{evr_of(p)} from {o.partition('/')[0]}" for p, o in zip(had, origins, strict=True)]
            entry = {"version": some_of([*dict.fromkeys(versions)], MAX_VERSIONS)}
            inputs.versions.setdefault(name, {})[PUBLISHED] = entry
    inputs.add_repositories(inputs.solver, inputs.work / PUBLISHED)
    for side, packages in builds.items():
        _find_rivals(inputs, side, packages, published)
    inputs.solver.taken = taken = {rival.ours.name for rivals in inputs.taken.values() for rival in rivals}
    everything = repositories.newest(package for channel in inputs.channels for package in inputs.packages_in(channel))
    inputs.others = [
        p for p in everything if component_of(p.rpm_sourcerpm) not in inputs.components and p.name not in taken
    ]
    return [
        (repository, package)
        for repository, package in published.values()
        if component_of(package.rpm_sourcerpm) in inputs.components or package.name in taken
    ]


def _add_published(inputs: Inputs, packages: list[tuple[str, Any]]) -> None:
    """Download what customers have of the changed components, and its debug information."""
    sources = {package.rpm_sourcerpm for _, package in packages}
    symbols = [
        package
        for name in (*COMPLETE, *sorted(SEPARATE & {name for name, _ in packages}))
        for package in inputs.load(name, f"{name}/debuginfo/{inputs.arch}").packages
        if package.rpm_sourcerpm in sources and not package.name.endswith("-debugsource")
    ]
    # If a build takes the place of a package from another component, that one belongs to its component from now on.
    successors = {rival.ours.name: rival.ours for side in SIDES for rival in inputs.taken[side]}
    found = []
    for name in dict.fromkeys(name for name, _ in packages):
        wanted = [package for origin, package in packages if origin == name]
        for path in repositories.download_packages(wanted, inputs.work / "downloads" / name):
            package = rpms.read(path, name)
            if ours := successors.get(package.name):
                # Every system can use a separate repository, so what is there counts as being where the new one is.
                repository = ours.repository if name in SEPARATE else name
                package = replace(package, successor=ours.component, repository=repository)
            found.append(package)
    inputs.built[PUBLISHED] = set(inputs.components)
    debug = repositories.download_packages(symbols, inputs.work / "downloads" / "debug")
    inputs.add_side(PUBLISHED, found, debug)
    for path in debug:
        path.unlink()


def _read_status(directory: Path) -> dict[str, dict[str, Any]]:
    """Read what a build job says about each component. Without a usable file, it did not finish."""
    try:
        status = json.loads((directory / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return status if isinstance(status, dict) else {}


def _directories(inputs: Inputs, side: str, builds: Path) -> list[Path]:
    """Name what the build jobs of a side made, first for this architecture and then for the other one."""
    return [builds / f"build-{side}-{arch}" for arch in (inputs.arch, OTHER_ARCHITECTURE[inputs.arch])]


def _read_build(inputs: Inputs, side: str, builds: Path) -> tuple[list[Package], list[Path]]:
    """Read the packages of a build job, and list those with debug information."""
    directory, other = _directories(inputs, side, builds)
    paths = [path for path in sorted((directory / "rpms").glob("*/*.rpm")) if "-debugsource-" not in path.name]
    # Packages without machine code are built once and published for all architectures. Some of
    # them only come out of the build on the other one.
    here = {path.name for path in paths}
    paths += [path for path in sorted((other / "rpms").glob("*/*.noarch.rpm")) if path.name not in here]
    packages = [rpms.read(path, CHANNELS[path.parent.name]) for path in paths if path.parent.name in CHANNELS]
    return packages, [path for path in paths if path.parent.name not in CHANNELS]


def _add_build(inputs: Inputs, side: str, builds: Path, packages: list[Package], debug: list[Path]) -> None:
    """Compare the packages of a build job with what it says about each component, and unpack them."""
    elsewhere = _read_status(_directories(inputs, side, builds)[1])
    names = {package.name for package in packages}
    lost = {
        p.component
        for p in inputs.sides[PUBLISHED].packages
        if p.arch == "noarch" and p.name not in names and not p.successor
    }
    # Without that build, nobody knows whether they disappeared.
    unknown = {name for name in lost if elsewhere.get(name, {}).get("status") not in COMPARABLE}
    comparable = {name for name, build in inputs.builds[side].items() if build["status"] in COMPARABLE} - unknown
    inputs.built[side] = comparable
    inputs.solver.replaced[side] = comparable
    for repository in CHANNELS.values():
        if ours := [package.path for package in packages if package.repository == repository]:
            target = inputs.work / side / repository
            repositories.write(repositories.describe(ours), target)
            inputs.solver.add(side, repository, target)
    for package in packages:
        inputs.versions.setdefault(package.component, {})[side] = {"version": version_of(package.source)}
    hidden = [rival.ours for rival in inputs.shadowed[side]]
    inputs.add_side(side, [package for package in packages if not any(package is other for other in hidden)], debug)
