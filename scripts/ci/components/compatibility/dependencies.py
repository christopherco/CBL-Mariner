# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Ask libsolv, the solver behind dnf, what can be installed before and after a change."""

from __future__ import annotations

import multiprocessing
import os
import re
from typing import TYPE_CHECKING, Any

import solv  # pyright: ignore[reportMissingImports]  # Native module is absent from the Pyright environment.
from metadata import normalizer
from packages import component_of
from repositories import ENABLED
from rules import Change

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path

    from packages import Package

PUBLISHED = "published"
SOURCES = "sources"
# The solver can only try to install packages. So a package without content stands in for each
# source package and each requirement, and needs the same.
SOURCE = "source:"
# Somebody who uses a package has one of these enabled, with what goes with it. Builds have all but the second one.
PLACES = ("base", "nvidia", "builddeps")
CHUNKS = 64
# What follows the name of a package in the words of the solver.
BUILD = re.compile(r"-[^\s-]+-[^\s-]+\.(?:x86_64|aarch64|noarch|src)\b")


class Dependencies:
    """All published packages and the builds of the changed components, seen from one side at a time."""

    def __init__(self, arch: str, components: set[str]) -> None:
        """Start without any packages."""
        self.pool = solv.Pool()
        self.pool.setdisttype(solv.Pool.DISTTYPE_RPM)
        self.pool.setarch(arch)
        self.components = components
        self.origin: dict[int, tuple[str, str]] = {}
        self.view: dict[str, Any] = {}
        self.built: list[Any] = []  # The packages of a build in the current view.
        self.position: tuple[str, str] | None = None
        self.requirements: dict[int, int] = {}
        # The components that a side replaces. One that was not built there stays as it is published.
        self.replaced: dict[str, set[str]] = {PUBLISHED: set()}
        # The packages of other components that a build takes the place of.
        self.taken: set[str] = set()
        self.library_users: dict[str, dict[str, set[str]]] = {}

    def _new_repository(self, name: str) -> Any:  # noqa: ANN401 - A native class without type information.
        """Add an empty repository. libsolv would write beyond its memory if this came after the first question."""
        if self.position:
            raise RuntimeError("All repositories have to be added before the first question")
        return self.pool.add_repo(name)

    def add(self, side: str, repository: str, directory: Path) -> None:
        """Load the metadata of a repository."""
        target = self._new_repository(f"{side}-{repository}")
        for kind, language, flags in (("primary", None, 0), ("filelists", "FL", solv.Repo.REPO_EXTEND_SOLVABLES)):
            for path in directory.glob(f"repodata/*{kind}.xml.*"):
                stream = solv.xfopen(str(path))
                if not target.add_rpmmd(stream, language, flags):
                    raise ValueError(f"libsolv cannot read {path}: {self.pool.errstr}")
                stream.close()
        for solvable in target.solvables:
            self.origin[solvable.id] = (side, repository)

    def add_sources(self, repository: str, directory: Path) -> None:
        """Load source packages. Each becomes a package that needs what the build needs."""
        originals = self._new_repository(f"original-{repository}")
        for path in directory.glob("repodata/*primary.xml.*"):
            stream = solv.xfopen(str(path))
            originals.add_rpmmd(stream, None, 0)
            stream.close()
        target = self._new_repository(f"{SOURCES}-{repository}")
        for original in originals.solvables:
            stand_in = target.add_solvable()
            stand_in.name, stand_in.evr, stand_in.arch = f"{SOURCE}{original.name}", original.evr, "noarch"
            for need in original.lookup_deparray(solv.SOLVABLE_REQUIRES):
                stand_in.add_requires(need)
            self.origin[stand_in.id] = (SOURCES, repository)

    def _add_requirements(self) -> None:
        """Let a package stand in for each requirement of all packages."""
        target = self._new_repository("requirements")
        for number in self.origin:
            for need in self.pool.id2solvable(number).lookup_deparray(solv.SOLVABLE_REQUIRES):
                if need.id not in self.requirements:
                    stand_in = target.add_solvable()
                    stand_in.name, stand_in.evr, stand_in.arch = f"requirement:{need.id}", "0", "noarch"
                    stand_in.add_requires(need)
                    self.requirements[need.id] = stand_in.id

    def component(self, solvable: Any) -> str:  # noqa: ANN401 - A native class without type information.
        """Return the component that a package is built from, or that a source package belongs to."""
        name = solvable.name
        return name.removeprefix(SOURCE) if name.startswith(SOURCE) else component_of(solvable.lookup_sourcepkg())

    def _is_ours(self, solvable: Any) -> bool:  # noqa: ANN401 - A native class without type information.
        """Tell whether a package belongs to a changed component, or will from now on."""
        return self.component(solvable) in self.components or solvable.name in self.taken

    def look_from(self, side: str, repository: str) -> None:
        """Only show what a system can install that uses a repository, after a side is published."""
        if self.position == (side, repository):
            return
        if self.position is None:
            self._add_requirements()
        self.position = (side, repository)
        candidates = []
        for number, (origin, name) in self.origin.items():
            solvable = self.pool.id2solvable(number)
            current = side if self.component(solvable) in self.replaced[side] else PUBLISHED
            if origin == SOURCES or (name in ENABLED[repository] and origin == current):
                candidates.append(solvable)
        self.view = {}
        for solvable in candidates:
            other = self.view.get(solvable.name)
            if other is None or solvable.evrcmp(other) > 0:
                self.view[solvable.name] = solvable
        self.built = [s for s in self.view.values() if self.origin[s.id][0] not in {PUBLISHED, SOURCES}]
        self.pool.set_considered_list([*(s.id for s in self.view.values()), *self.requirements.values()])
        self.pool.addfileprovides()
        self.pool.createwhatprovides()

    def _solve(self, numbers: Iterable[int]) -> tuple[Any, list[Any]]:
        """Try to install packages together on an empty system."""
        solver = self.pool.Solver()
        solver.set_flag(solver.SOLVER_FLAG_IGNORE_RECOMMENDED, 1)
        action = solv.Job.SOLVER_SOLVABLE | solv.Job.SOLVER_INSTALL
        return solver, solver.solve([self.pool.Job(action, number) for number in numbers])

    def problems(self, numbers: list[int]) -> dict[int, str]:
        """Find out which packages cannot be installed on their own, and what the solver says about them."""
        result = {}
        for number in numbers:
            solver, problems = self._solve([number])
            if problems:
                rules = (rule for problem in problems for rule in problem.findallproblemrules())
                infos = (info for rule in rules for info in rule.allinfos() if info.type != solver.SOLVER_RULE_JOB)
                result[number] = "\n".join(sorted({info.problemstr() for info in infos}))
        return result

    def _try(self, numbers: Iterable[int]) -> dict[int, str]:
        """Try to install packages, each on its own. Return what the solver says about those that fail."""
        ordered = sorted(numbers)
        # A libsolv pool cannot be sent to other processes, but forked ones inherit it.
        _INHERITED["solver"] = self
        with multiprocessing.get_context("fork").Pool(os.cpu_count()) as workers:
            parts = workers.map(_find_problems, [ordered[start::CHUNKS] for start in range(CHUNKS)])
        return {number: text for part in parts for number, text in part.items()}

    def _broken(self, wanted: Callable[[str, str, Any], bool]) -> tuple[dict[str, str], int]:
        """Find the wanted packages of the current view that cannot be installed, and count all wanted ones."""
        numbers = [solvable.id for solvable in self.view.values() if wanted(*self.origin[solvable.id], solvable)]
        found = self._try(numbers)
        return {self.pool.id2solvable(number).name: found[number] for number in sorted(found)}, len(numbers)

    def _needs(self, names: Iterable[str]) -> dict[str, dict[str, int]]:
        """List the requirements of packages in the current view, each with the package that stands in for it.

        Many packages also ask for something that they have themselves, such as their own pkg-config file.
        """

        def is_met(package: Any, need: Any) -> bool:  # noqa: ANN401 - Native classes without type information.
            # A package can have only a part of something like (a and b).
            return not str(need).startswith("(") and any(p.id == package.id for p in self.pool.whatprovides(need))

        return {
            name: {
                str(need): self.requirements[need.id]
                for need in self.view[name].lookup_deparray(solv.SOLVABLE_REQUIRES)
                if not is_met(self.view[name], need)
            }
            for name in names
        }

    def _unmet(self, side: str, repository: str, needs: dict[str, dict[str, int]]) -> set[int]:
        """Return the requirements that nothing meets, or only packages that cannot be installed themselves.

        Each one is tried alone. The solver stops at the first problem of a package, so its
        other problems would go unnoticed.
        """
        self.look_from(side, repository)
        return set(self._try({number for requirements in needs.values() for number in requirements.values()}))

    def broken_others(self, side: str) -> tuple[dict[str, set[str]], int]:
        """Find published packages of other components that lose something when a side is published.

        Return what they lose, and how many packages there are. A package that already lacks
        something can lose more. One that dnf replaces with a new package is not broken, but
        everything that needs it can be.
        """
        result: dict[str, set[str]] = {}
        total = 0
        for repository in PLACES:

            def wanted(origin: str, name: str, solvable: Any, place: str = repository) -> bool:  # noqa: ANN401
                is_published = origin in {PUBLISHED, SOURCES}
                return is_published and _place(origin, name) == place and not self._is_ours(solvable)

            self.look_from(side, repository)
            broken, count = self._broken(wanted)
            total += count
            broken = {name: text for name, text in broken.items() if not self._is_replaced(self.view[name])}
            needs = self._needs(broken)
            unmet = self._unmet(side, repository, needs) - self._unmet(PUBLISHED, repository, needs)
            self.look_from(PUBLISHED, repository)
            known, _ = self._broken(lambda _origin, _, solvable, names=broken: solvable.name in names)
            for name, text in broken.items():
                lost = {f"needs {need}" for need, number in needs[name].items() if number in unmet}
                if lost:
                    result[name] = lost
                elif name not in known:
                    result[name] = set(text.splitlines())
        return result, total

    def works(self, names: Iterable[str]) -> dict[str, bool]:
        """Tell which published packages can be installed, and which source packages can be built."""
        wanted = set(names)
        result: dict[str, bool] = {}
        for repository in PLACES:
            self.look_from(PUBLISHED, repository)
            here = {
                name for name in wanted & self.view.keys() if _place(*self.origin[self.view[name].id]) == repository
            }
            broken, _ = self._broken(lambda _origin, _, solvable, here=here: solvable.name in here)
            result |= {name: name not in broken or result.get(name, False) for name in here}
        return result

    def broken_builds(self, side: str) -> dict[str, set[str]]:
        """Find packages of a build that customers cannot install, and what they lack or what gets in the way."""
        result = {}
        for repository in ENABLED:
            self.look_from(side, repository)
            broken, _ = self._broken(
                lambda origin, name, solvable, r=repository: (
                    origin == side and _place(origin, name) == r and self._is_ours(solvable)
                )
            )
            needs = self._needs(broken)
            unmet = self._unmet(side, repository, needs)
            for name, text in broken.items():
                lost = {f"needs {need}" for need, number in needs[name].items() if number in unmet}
                result[name] = lost or set(text.splitlines())
        return result

    def fits(self, names: Iterable[str]) -> bool:
        """Tell whether packages can be installed together in the current view."""
        names = list(names)
        known = all(name in self.view for name in names)
        return known and not self._solve([self.view[name].id for name in names])[1]

    def excludes(self, one: str, other: str) -> bool:
        """Tell whether nobody can have two packages, because the current view lacks one or they exclude each other.

        If one of them cannot be installed at all, only the Conflicts and Obsoletes between them count.
        """
        if one not in self.view or other not in self.view:
            return True
        if self.fits([one, other]):
            return False
        is_certain = self.fits([one]) and self.fits([other])
        return is_certain or any(package.name == other for _, package, _ in self._entries(self.view[one]))

    def groups(self, names: list[str]) -> list[list[str]]:
        """Split packages into sets that can each be installed together."""
        if len(names) <= 1 or self.fits(names):
            return [names] if names else []
        middle = len(names) // 2
        groups: list[list[str]] = []
        for part in self.groups(names[:middle]) + self.groups(names[middle:]):
            home = next((group for group in groups if self.fits(group + part)), None)
            if home is None:
                groups.append(part)
            else:
                home.extend(part)
        return groups

    def brings(self, names: Iterable[str]) -> set[str]:
        """List everything that gets installed with some packages of the current view, each on its own."""
        result = set()
        for name in names:
            solver, problems = self._solve([self.view[name].id])
            if not problems:
                result |= {solvable.name for solvable in solver.transaction().newsolvables()}
        return result

    def versions(self, names: Iterable[str]) -> dict[str, str]:
        """List the versions of packages in the current view. Those that a new package obsoletes have none."""
        result = {name: self.view[name].evr for name in names if name in self.view}
        published = {s.name: s for s in self._everything(PUBLISHED) if s.name in names and s.name not in result}
        return result | {name: "" for name, old in published.items() if self._obsoleting(old)}

    def _obsoleting(self, old: Any) -> list[str]:  # noqa: ANN401 - A native class without type information.
        """List the new packages in the current view that obsolete a package."""
        return sorted(
            new.name
            for new in self.built
            if any(old.matchesdep(solv.SOLVABLE_NAME, need) for need in new.lookup_deparray(solv.SOLVABLE_OBSOLETES))
        )

    def _is_replaced(self, old: Any) -> bool:  # noqa: ANN401 - A native class without type information.
        """Tell whether a new package obsoletes another one and can be installed in its place."""
        return any(self.fits([name]) for name in self._obsoleting(old))

    def heirs(self, package: Package) -> list[str]:
        """List what the current view has in place of a published package.

        The one with its name can also be from another component, if that is not older.
        """
        old = next(s for s in self._everything(PUBLISHED) if (s.name, s.evr) == (package.name, package.evr))
        same = self.view.get(package.name)
        if same is not None and (self.origin[same.id][0] != PUBLISHED or same.evrcmp(old) >= 0):
            return [package.name]
        return self._obsoleting(old)

    def _everything(self, side: str) -> Iterator[Any]:
        """Go through all packages of a side, even if the current view hides them."""
        return (self.pool.id2solvable(number) for number, (origin, _) in self.origin.items() if origin == side)

    def _entries(self, package: Any) -> Iterator[tuple[str, Any, str]]:  # noqa: ANN401 - A native class.
        """Go through the Conflicts and Obsoletes between a package and others, in both directions.

        Return what the entry does, the other package and the entry in words.
        """
        for need in package.lookup_deparray(solv.SOLVABLE_OBSOLETES):
            for other in self.pool.whatmatchesdep(solv.SOLVABLE_NAME, need):
                yield "obsoletes", other, f"{package.name} has Obsoletes: {need}"
        for need in package.lookup_deparray(solv.SOLVABLE_CONFLICTS):
            for other in self.pool.whatprovides(need):
                yield "excludes", other, f"{package.name} has Conflicts: {need}"
        for kind, word, key in (
            (solv.SOLVABLE_CONFLICTS, "Conflicts", solv.SOLVABLE_PROVIDES),
            (solv.SOLVABLE_OBSOLETES, "Obsoletes", solv.SOLVABLE_NAME),
        ):
            for other in self.pool.whatmatchessolvable(kind, package):
                for need in other.lookup_deparray(kind):
                    if package.matchesdep(key, need):
                        yield "excludes", other, f"{other.name} has {word}: {need}"

    def _relations(self, side: str, repository: str) -> dict[tuple[str, str, str], str]:
        """List the packages of other components that ours obsolete or exclude, with the entry behind it."""
        self.look_from(side, repository)
        return {
            (kind, package.name, other.name): text
            for package in list(self.view.values())
            if self._is_ours(package)
            for kind, other, text in self._entries(package)
            if not self._is_ours(other) and other.name in self.view and self.view[other.name].id == other.id
        }

    def exclusions(self, side: str) -> dict[tuple[str, str, str], str]:
        """Find published packages that a build obsoletes, or can no longer be installed together with.

        Conflicts of a completely new package do not count, because nobody has it yet.
        """
        result = {}
        for repository in ("builddeps", "nvidia"):
            now = self._relations(side, repository)
            apart = {
                (package, other)
                for kind, package, other in now
                if kind == "excludes" and ("obsoletes", package, other) not in now and not self.fits([package, other])
            }
            before = self._relations(PUBLISHED, repository)
            for (kind, package, other), text in now.items():
                together = (package, other) in apart and self.fits([package, other])
                if together or (kind == "obsoletes" and (kind, package, other) not in before):
                    result[kind, package, other] = text
        return result

    def providers(self, soname: str) -> list[str]:
        """List the packages in the current view that contain a library."""
        need = self.pool.Dep(f"{soname}()(64bit)")
        return sorted(solvable.name for solvable in self.pool.whatprovides(need))

    def builds_with(self, package: str) -> list[str]:
        """List the published source packages of other components that ask for a published package to build."""
        self.look_from(PUBLISHED, "builddeps")
        wanted = self.view[package]
        result = set()
        for solvable in self._everything(SOURCES):
            name = solvable.name.removeprefix(SOURCE)
            needs = solvable.lookup_deparray(solv.SOLVABLE_REQUIRES)
            if name not in self.components and any(wanted.matchesdep(solv.SOLVABLE_PROVIDES, n) for n in needs):
                result.add(name)
        return sorted(result)

    def _needing(self, package: Any) -> Iterator[Any]:  # noqa: ANN401 - A native class without type information.
        """Go through the published packages that need a package of the current view."""
        # Without the last argument, it leaves out what only a scriptlet needs.
        found = self.pool.whatmatchessolvable(solv.SOLVABLE_REQUIRES, package, 0)
        return (other for other in found if self.origin.get(other.id, ("",))[0] == PUBLISHED)

    def _needed(self, package: Any) -> Iterator[Any]:  # noqa: ANN401 - A native class without type information.
        """Go through the packages of the current view that a package needs."""
        return (o for need in package.lookup_deparray(solv.SOLVABLE_REQUIRES) for o in self.pool.whatprovides(need))

    def dependents(self, package: str) -> set[str]:
        """List the published packages of other components that need this one, or what belongs to it.

        In its own component, that is what needs it, such as python3 for python3-libs, and what it needs,
        such as php-common for php-embedded. Another variant of Python has nothing to do with these.
        """
        result: set[str] = set()
        for repository in ("builddeps", "nvidia"):
            self.look_from(PUBLISHED, repository)
            related: set[str] = set()
            for follow in (self._needing, self._needed):
                seen, waiting = set(), [package]
                while waiting:
                    name = waiting.pop()
                    if name in self.view and name not in seen:
                        seen.add(name)
                        near = follow(self.view[name])
                        waiting += [o.name for o in near if self.component(o) == self.component(self.view[package])]
                related |= seen
            needing = (other for name in related for other in self._needing(self.view[name]))
            result |= {other.name for other in needing if not self._is_ours(other)}
        return result

    def users(self, soname: str) -> dict[str, set[str]]:
        """List the published packages of other components that need a library, with the symbol versions they need.

        RPM writes such a requirement as libc.so.6(GLIBC_2.38)(64bit), or with () for the library itself.
        """
        if not self.library_users:
            for solvable in self._everything(PUBLISHED):
                if not self._is_ours(solvable):
                    for need in solvable.lookup_deparray(solv.SOLVABLE_REQUIRES):
                        name, bracket, rest = str(need).partition("(")
                        if bracket:
                            versions = self.library_users.setdefault(name, {}).setdefault(solvable.name, set())
                            versions.add(rest.partition(")")[0])
        return self.library_users.get(soname, {})


_INHERITED: dict[str, Dependencies] = {}


def _find_problems(numbers: list[int]) -> dict[int, str]:
    """Work on a part of the packages in another process."""
    return _INHERITED["solver"].problems(numbers)


def _without_builds(reason: str) -> str:
    """Leave out which builds of packages the solver writes about, because each side has its own."""
    return BUILD.sub("", reason)


def _place(origin: str, repository: str) -> str:
    """Tell what somebody has enabled who uses a package from a repository, or who builds a source package."""
    if origin == SOURCES:
        return "builddeps"
    return repository if repository in PLACES else "base"


def compare_others(broken: dict[str, set[str]], exclusions: dict[tuple[str, str, str], str]) -> set[Change]:
    """Describe the packages that lose something, and those that a new package excludes."""
    changes = {
        Change("package-excluded" if kind == "excludes" else "package-obsoleted", package, "", other, text, "")
        for (kind, package, other), text in exclusions.items()
    }
    for name, reasons in broken.items():
        package = name.removeprefix(SOURCE)
        kind = "package-broken" if package == name else "source-broken"
        changes |= {Change(kind, "", "", package, reason, _without_builds(reason)) for reason in reasons}
    return changes


def compare_builds(
    old: tuple[dict[str, set[str]], list[Package]], new: tuple[dict[str, set[str]], list[Package]]
) -> set[Change]:
    """List what new packages lack and the published ones do not, given what is broken on each side and its packages."""

    def describe(broken: dict[str, set[str]], packages: list[Package]) -> set[Change]:
        return {
            Change("dependency-missing", package.name, "", package.name, reason, identity)
            for package in packages
            for reason in broken.get(package.name, ())
            # A package often needs another one in exactly its own version.
            for identity in [normalizer(package)(_without_builds(reason))]
        }

    return describe(*new) - describe(*old)
