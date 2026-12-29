# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Find the published packages of other components that use what the PR changes.

This needs more downloads and other runs of libabigail. If something of that fails, the
findings stay, and the report says that there can be more users.
"""

from __future__ import annotations

import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import elf
import internal
import libraries
import repositories
import rpms
from dependencies import PUBLISHED
from markup import code
from problems import UnfinishedError, describe
from rules import LIBRARY_KINDS

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from inputs import Inputs
    from rules import Change, Finding

SYMBOL_KINDS = {"symbol-gone", "symbol-not-default", "abi-incompatible", "abi-changed"}
BATCH = 24
# How many packages are too many to look for modules and plugins in them.
MAX_UNLINKED = 500

UNNAMED = "libabigail does not say which of the exported symbols some of the changes are about"


# A library, given by its package and name.
Key = tuple[str, str]
# The symbols that a change of types is about, for each kind of change.
Reached = dict[str, list[libraries.Named]]
# The packages that use some symbols, with these, and why others could not be read.
Found = tuple[dict[str, set[str]], list[Exception]]


def _imports(path: Path) -> dict[str, bool] | Exception:
    """List the symbols that a package needs, or say why that did not work. The other packages count nevertheless."""
    try:
        return rpms.imports(path)
    except Exception as error:  # noqa: BLE001 - The callers handle it.
        return error


def _has_modules(package: Any) -> bool:  # noqa: ANN401 - Such a package is from the metadata of a repository.
    """Tell whether a package has machine code that a program can load. A link in a -devel package has none."""
    is_code = any(name.startswith(("rtld(", "libc.so.")) for name, *_ in package.requires)
    return is_code and any(rpms.MODULE.search(name) for _, _, name in package.files)


class Users:
    """Looks for users, and remembers what it had to download for that and what failed."""

    def __init__(self, data: Inputs, before: Iterable[Change] = ()) -> None:
        """Start without any packages, given what is different in 4.0 without the PR."""
        self.data = data
        self.packages = {package.name: package for package in data.others}
        self.imports: dict[str, dict[str, bool] | Exception] = {}
        self.reached: dict[tuple[str, Key], Reached | Exception] = {}
        # The libraries in which 4.0 already has other types than the published packages, and what is about these.
        self.older: dict[Key, dict[str, str]] = {}
        for change in before:
            if change.kind in internal.TYPES:
                self.older.setdefault((change.package, change.subject), {})[change.item] = change.detail
        self.problems: list[str] = []

    def set_apart(self, changes: set[Change]) -> tuple[set[Change], set[Change]]:
        """Separate the changes of types that the PR causes from those that 4.0 already has in other words.

        libabigail describes each type only once, at the first function that uses it. So another
        change can move that text. And if 4.0 has an incompatible change, the exit code does not
        say whether another one is. Comparing both builds with each other answers that.
        """
        caused, older = set(changes), set()
        for change in changes:
            key = (change.package, change.subject)
            if change.kind not in internal.TYPES or key not in self.older:
                continue
            try:
                own = self._reached_since("before", key)
                [named] = libraries.symbols_in(self._library(PUBLISHED, key), [(change.item, change.detail)])
                is_own = self._is_own(named, own, key)
                is_proven = bool(own["abi-incompatible"]) or self._is_changed_again(change)
            except Exception as error:  # noqa: BLE001 - In doubt, everything counts.
                traceback.print_exc()
                self._add_problem(f"What this PR changes in {code(change.subject)} is not clear", error)
                continue
            if not is_own:
                caused.remove(change)
                older.add(change)
            elif not is_proven:
                caused.remove(change)
                caused.add(replace(change, kind="abi-changed"))
        return caused, older

    def _is_own(self, named: libraries.Named, own: Reached, key: Key) -> bool:
        """Tell whether the PR changes something about these symbols, or whether nobody knows that."""
        ours = {elf.plain(symbol) for entries in own.values() for entry in entries for symbol in entry.symbols}
        names = set(map(elf.plain, named.symbols))
        return not names or not names.isdisjoint(ours) or not names <= self._library("before", key).names

    def _is_changed_again(self, change: Change) -> bool:
        """Tell whether the PR changes once more what 4.0 has changed about a function or variable.

        If the words about it from 4.0 are still there, the PR only adds something.
        """
        known = self.older[change.package, change.subject].get(change.item, "")
        return not set(known.splitlines()) <= set(change.detail.splitlines())

    def add_to(self, findings: list[Finding]) -> None:
        """Name the packages that need a lost library, one of the changed symbols in a library, or the headers."""
        for finding in findings:
            try:
                self._add_to(finding)
            except Exception as error:  # noqa: BLE001 - What is proven must not get lost with what it affects.
                traceback.print_exc()
                finding.unknown = "the search for users did not finish"
                self._add_problem(f"Who uses {code(finding.subject or finding.package)} is not clear", error)

    def _add_problem(self, text: str, error: Exception) -> None:
        """Note why something is not clear. Two findings about the same library can have the same problem."""
        problem = f"{text}: {describe(error)}."
        if problem not in self.problems:
            self.problems.append(problem)

    def _add_to(self, finding: Finding) -> None:
        solver = self.data.solver
        if finding.rule.check == "headers":
            finding.users = {name: [] for name in solver.builds_with(finding.package)}
        elif finding.kind in LIBRARY_KINDS:
            for library, _ in finding.items:
                for name in sorted(solver.users(library)):
                    finding.users.setdefault(name, []).append(library)
        elif finding.kind in SYMBOL_KINDS:
            symbols = {item for item, _ in finding.items}
            key = (finding.package, finding.subject)
            library = self._library(PUBLISHED, key)
            if finding.kind in internal.TYPES:
                found = libraries.symbols_in(library, finding.items)
                # If the next step fails, at least these are certain.
                finding.symbols = sorted(set(map(elf.plain, set().union(*(named.symbols for named in found)))))
                finding.described = finding.symbols
                found += self._reached_by(finding.kind, key)
                finding.unknown = "" if all(named.symbols for named in found) else UNNAMED
                finding.is_ambiguous = not all(named.is_certain for named in found)
                symbols = set().union(*(named.symbols for named in found))
            finding.symbols = sorted(set(map(elf.plain, symbols)))
            kinds = library.elf.kinds
            finding.variables = sorted({elf.plain(s) for s in symbols if kinds.get(s, "").endswith("variable")})
            if not finding.unknown and all(map(library.elf.is_outdated, symbols)):
                finding.outdated = sorted(symbols)
            users, errors = self._importers(finding.subject, symbols)
            finding.users = {name: sorted(set(map(elf.plain, used))) for name, used in users.items()}
            for error in errors:
                raise error
            if without_version := {symbol for symbol in symbols if not elf.version(symbol)}:
                self._add_unlinked(finding, library, without_version)

    def _add_unlinked(self, finding: Finding, library: libraries.Library, symbols: set[str]) -> None:
        """Add the packages that use a library without being linked to it, as modules and plugins often do.

        They get the symbols from the program that loads them. All that RPM knows is that their
        packages need the component for another reason, such as python(abi). A link to another
        library that has the same symbols is no such reason, as with libncurses and libncursesw.
        """
        solver = self.data.solver
        others = self.packages.keys() & solver.dependents(library.package) - solver.users(library.name).keys()
        names = {name for name in others if _has_modules(self.packages[name])}
        if len(names) > MAX_UNLINKED:
            finding.unchecked = len(names)
        else:
            found, errors = self._find(sorted(names), symbols, is_linked=False)
            published, _ = self.data.pair("after")
            for other in published.libraries:
                if other.component == library.component and other.name != library.name:
                    for name in found.keys() & solver.users(other.name).keys():
                        found[name] -= other.names
            finding.unlinked = sorted(name for name, used in found.items() if used)
            finding.users |= {name: sorted(found[name]) for name in finding.unlinked}
            for error in errors:
                raise error

    def _library(self, side: str, key: Key) -> libraries.Library:
        """Return a published library, or the one that a build has in its place."""
        published, build = self.data.pair("after" if side == PUBLISHED else side)
        old = next(library for library in published.libraries if (library.package, library.name) == key)
        new = old if side == PUBLISHED else libraries.successor(old, build)
        if new is None:
            raise UnfinishedError(f"{code(old.name)} is not in every build")
        return new

    def _sides(
        self, side: str, key: Key
    ) -> tuple[tuple[libraries.Library, libraries.Side], tuple[libraries.Library, libraries.Side], set[str]]:
        """Return a published library, or that of 4.0, the one with the PR, and the versions that others need of it."""
        published, build = self.data.pair("after" if side == PUBLISHED else side)
        old = (self._library(side, key), published if side == PUBLISHED else build)
        new = (self._library("after", key), self.data.pair("after")[1])
        return old, new, set().union(*self.data.solver.users(old[0].name).values())

    def _reached_by(self, kind: str, key: Key) -> list[libraries.Named]:
        """List the exported functions and variables of a library that the types reach which the PR changes."""
        reached = self._reached_since(PUBLISHED, key).get(kind, [])
        if key not in self.older:
            return reached
        own = self._reached_since("before", key)
        return [named for named in reached if self._is_own(named, own, key)]

    def _reached_since(self, side: str, key: Key) -> Reached:
        """List what all changes of types reach between the build with the PR and the published one, or that of 4.0."""
        if (side, key) not in self.reached:
            try:
                self.reached[side, key] = libraries.affected_symbols(*self._sides(side, key))
            except Exception as error:  # noqa: BLE001 - Another finding can be about the same library.
                self.reached[side, key] = error
        reached = self.reached[side, key]
        if isinstance(reached, Exception):
            raise reached
        return reached

    def _importers(self, library: str, symbols: set[str]) -> Found:
        """Look into the packages that need a library for the ones that import one of its symbols, and which.

        RPM knows which versions of symbols a package needs. For the private symbols of glibc,
        that leaves none of ten thousand packages to download.
        """
        versions = set(map(elf.version, symbols))
        users = [
            name
            for name, needed in sorted(self.data.solver.users(library).items())
            # A program that needs no version at all uses the default ones.
            if name in self.packages and symbols and ("" in versions or needed & versions or needed == {""})
        ]
        return self._find(users, symbols, is_linked=True)

    def _find(self, names: list[str], symbols: set[str], *, is_linked: bool) -> Found:
        """Look into packages for the ones that import one of the symbols, and which."""
        missing = [self.packages[name] for name in names if name not in self.imports]
        for start in range(0, len(missing), BATCH):
            batch = missing[start : start + BATCH]
            paths = repositories.download_packages(batch, self.data.work / "users")
            with ThreadPoolExecutor() as executor:
                for package, imported in zip(batch, executor.map(_imports, paths), strict=True):
                    self.imports[package.name] = imported
            for path in paths:
                path.unlink()
        found, errors = {}, []
        for name in names:
            known = self.imports[name]
            if isinstance(known, Exception):
                errors.append(known)
                continue
            imported = {symbol for symbol, is_loose in known.items() if is_linked or is_loose}
            found[name] = {symbol for symbol in symbols if imported & {symbol, elf.plain(symbol)}}
        return {name: imported for name, imported in found.items() if imported}, errors

    def promote(self, changes: set[Change]) -> set[Change]:
        """Count a lost private symbol like a public one if a package of another component imports it."""
        lost: dict[str, set[Change]] = {}
        for change in changes:
            if change.kind == "private-symbol-gone":
                lost.setdefault(change.subject, set()).add(change)
        result = set(changes)
        for library, private in sorted(lost.items()):
            try:
                users, errors = self._importers(library, {change.item for change in private})
            except Exception as error:  # noqa: BLE001 - The other libraries still have a result.
                users, errors = {}, [error]
            for error in errors:
                traceback.print_exception(error)
                self._add_problem(
                    f"Whether packages use the lost private symbols of {code(library)} is not clear", error
                )
            used = set().union(*users.values())
            for change in private:
                if change.item in used:
                    result.remove(change)
                    result.add(replace(change, kind="symbol-gone"))
        return result
