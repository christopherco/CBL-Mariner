# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Describe binary packages in the way the checks need them."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from stat import S_ISDIR, S_ISLNK
from typing import Any, Protocol


def component_of(source: str | None) -> str:
    """Return the component that a source package belongs to."""
    return (source or "").rsplit("-", 2)[0]


def version_of(source: str) -> str:
    """Return the version and release of a source package, given by its file name."""
    return "-".join(source.removesuffix(".src.rpm").rsplit("-", 2)[1:])


def evr_of(package: Any) -> str:  # noqa: ANN401 - Some are from the metadata of a repository.
    """Write the version of a package as dnf shows it."""
    epoch = f"{package.epoch}:" if package.epoch and package.epoch != "0" else ""
    return f"{epoch}{package.version}-{package.release}"


def some_of(names: list[str], limit: int) -> str:
    """List names in one line. If there are too many, say how many are missing."""
    more = len(names) - limit
    return ", ".join(names[:limit]) + (f" and {more} more" if more > 0 else "")


def counted(number: int, noun: str) -> str:
    """Write a number with its noun."""
    return f"{number} {noun}{'s' * (number != 1)}"


@dataclass(frozen=True)
class File:
    """One entry of a package's file list."""

    mode: int
    owner: str = "root:root"
    capabilities: str = ""
    link: str = ""
    flags: frozenset[str] = frozenset()
    ghost: bool = False

    @property
    def is_directory(self) -> bool:
        """Whether this is a directory."""
        return S_ISDIR(self.mode)

    @property
    def is_link(self) -> bool:
        """Whether this is a symbolic link."""
        return S_ISLNK(self.mode)

    @property
    def may_be_link(self) -> bool:
        """Whether this is a symbolic link, or can be one, because something else creates it (%ghost)."""
        return self.is_link or self.ghost

    @property
    def is_executable(self) -> bool:
        """Whether somebody can start this."""
        return bool(self.mode & 0o111)


@dataclass(frozen=True)
class Package:
    """A binary package."""

    name: str
    version: str
    release: str
    epoch: str = "0"
    arch: str = "x86_64"
    source: str = ""  # The file name of the source package.
    repository: str = "base"
    provides: frozenset[str] = frozenset()
    # The Provides with a version. A dependency that asks for one only accepts these.
    versioned: frozenset[str] = frozenset()
    requires: frozenset[str] = frozenset()
    files: dict[str, File] = field(default_factory=dict)
    # What it runs, with the interpreter in the first line, by the name that a spec uses.
    scripts: dict[str, str] = field(default_factory=dict)
    path: Path = Path()
    # The component that has the package from now on, if a build takes the place of one from another component.
    successor: str = ""

    @property
    def component(self) -> str:
        """The component that the package belongs to."""
        return self.successor or component_of(self.source)

    @property
    def evr(self) -> str:
        """The version as dnf shows it."""
        return evr_of(self)

    @property
    def is_devel(self) -> bool:
        """Whether the package is made for building other software."""
        return bool(re.search(r"-devel(-|$)", self.name))


class Surroundings(Protocol):
    """What the checks have to know about other packages, once a build is published."""

    def heirs(self, package: Package, /) -> list[str]:
        """List what an update installs in place of a published package: its new version, or what obsoletes it."""
        ...

    def brings(self, package: Package, /) -> set[str]:
        """List everything that an update installs because of a published package."""
        ...

    def providers(self, package: Package, library: str, /) -> list[str]:
        """List the packages with a library that somebody can install who has this published package."""
        ...

    def users(self, library: str, /) -> dict[str, set[str]]:
        """List the published packages of other components that need a library, with the symbol versions they need."""
        ...
