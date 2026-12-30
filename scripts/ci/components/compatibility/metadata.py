# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Compare the metadata of packages: names, versions, Provides, file lists and scriptlets."""

from __future__ import annotations

import difflib
import itertools
import operator
import os
import re
from pathlib import Path
from stat import filemode
from typing import TYPE_CHECKING

from packages import counted
from rules import Change

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from packages import File, Package, Surroundings

# These are not names that something else can ask for, or the library check covers them.
INTERNAL = re.compile(r"(bundled|config|debuginfo|rpmlib|rtld)\(|[^()\s]+\.so(\.[^()\s]*)?\(")
VERSION_LIMIT = re.compile(r" (<|>|=|<=|>=) [^\s)]+")
# Where the modules of these languages are. Only programs in the same language load them.
LANGUAGES = "python|perl5|ruby|gems|R|erlang|ghc|ocaml|lua|node_modules|guile|rustlib"
# What software outside of a package looks for.
RELIED_ON = re.compile(
    rf"""
    ^/usr/s?bin/[^/]+$ | ^/(etc|boot)/
    # What other parts of the system read.
    | ^/usr/lib/(
        systemd/(system|user|network|system-preset|user-preset|system-generators|user-generators|[a-z]+\.conf\.d)
        | udev/(rules|hwdb)\.d | (tmpfiles|sysusers|sysctl|modules-load|modprobe|binfmt|environment)\.d
        | dracut/(modules|dracut\.conf)\.d | kernel/install\.d | NetworkManager | pam\.d | firewalld | firmware
      )/
    | ^/usr/share/(dbus-1|polkit-1|pam\.d)/
    # Modules that a program loads because its configuration names them.
    | ^/usr/lib(64)?/libnss_[^/]+\.so\.2$ | ^/usr/lib(64)?/(?!({LANGUAGES})[^/]*/).+/[^/]+\.so$
    # What builds use.
    | /pkgconfig/[^/]+\.pc$ | \.cmake$ | /share/aclocal[^/]*/[^/]+\.m4$
    | ^(?!/usr/lib(64)?/({LANGUAGES})[^/]*/).*/lib[^/]+\.a$
    | ^/usr/lib/rpm/(macros\.d/|.*/macros[^/]*$|fileattrs/)
    | /girepository-1\.0/[^/]+\.typelib$ | /gir-1\.0/[^/]+\.gir$ | /vala/vapi/[^/]+\.vapi$
    """,
    re.VERBOSE,
)
# Programs that only other programs start, and those with a directory of their own in /opt. There is also a lot of data
# in these places, and packages with tests.
HELPER = re.compile(r"^/usr/libexec/|^/opt/(.+/)?bin/[^/]+$")
TESTS = re.compile(r"(tests|-test)$")
# The same kinds of files are also in documentation, in the sources of Rust crates, in examples and in tests.
UNUSED = re.compile(r"^/(usr|opt)/(share/(cargo|doc)/|.*/(examples|demos|tests?|installed-tests)/)")
# Who can read or change these does not matter: other documentation, and what Python knows about its packages.
TEXT = re.compile(
    r"^/usr/(share/(gtk-doc|help|info|licenses|man)/|.*\.(dist|egg)-info(/|$)"
    r"|.*/(AUTHORS|CHANGE(S|LOG)|Change(s|[Ll]og)|CONTRIBUTING|COPYING|COPYRIGHT|HISTORY|LICEN[CS]E|NEWS|NOTICE|README"
    r"|THANKS|TODO)(?![A-Za-z])[^/]*$|.*/tox\.ini$)"
)
# A -devel package has these for the linker. In other packages, they are libraries, which have a check of their own.
LINKER_NAME = re.compile(r"/lib[^/]+\.so$")
# The top-level directories and /usr/sbin are links in Azure Linux.
MERGED = re.compile(r"^/(?=s?bin/|lib(64)?/)")
SBIN = re.compile(r"^/usr/sbin/")
IGNORED = re.compile(r"/\.build-id(/|$)")
# A package for an optional feature of a Rust crate, with the name of the package of the crate in front.
FEATURE = re.compile(r"(rust-[^+]+)\+.+(-devel)")
# How many lines of a scriptlet the report shows around a change.
CONTEXT = 2
# How many links the system follows until it gives up.
MAX_LINKS = 40
# The number in the name of such a file changes often, and the library check looks at what matters.
LIBRARY = re.compile(r"/[^/]+\.so\.[\w.]+$")


def normalizer(package: Package) -> Callable[[str], str]:
    """Replace the version of a package, so that a new version alone makes no difference."""
    replacements = [(f"{package.version}-{package.release}", "<release>")]
    # A single digit is too often something else.
    replacements += [(package.version, "<version>")] if len(package.version) > 1 else []
    parts = package.version.split(".")
    replacements += [(".".join(parts[:end]), f"<version {end}>") for end in range(len(parts) - 1, 1, -1)]
    if "." in package.version:
        # Names in C code cannot contain dots.
        replacements.append((package.version.replace(".", "_"), "<version>"))
    patterns = [(re.compile(rf"(?<![\d.]){re.escape(text)}(?!\d|\.\d)"), name) for text, name in replacements if text]

    def normalize(text: str) -> str:
        for pattern, name in patterns:
            text = pattern.sub(name, text)
        return text

    return normalize


class Names:
    """Names in a package that can contain its version. Another version of the package has the same ones."""

    def __init__(self, package: Package, names: Iterable[str]) -> None:
        """Prepare the names for a comparison."""
        normalize = normalizer(package)
        self.keys = {name: normalize(name) for name in names}
        self.names = {key: name for name, key in self.keys.items()}

    def find(self, name: str, key: str) -> str | None:
        """Find a name of another package here, or else the one that only has another version in it."""
        return name if name in self.keys else self.names.get(key)

    def missing_in(self, other: Names) -> list[str]:
        """List the names that another package does not have."""
        return [name for name, key in self.keys.items() if other.find(name, key) is None]


def location(path: str) -> str:
    """Give files that are reachable by several names only one."""
    return SBIN.sub("/usr/bin/", MERGED.sub("/usr/", path))


def _files(package: Package) -> dict[str, tuple[str, File]]:
    """List the paths and files of a package by the place where they are."""
    return {location(path): (path, file) for path, file in package.files.items() if not IGNORED.search(path)}


def _access(file: File) -> dict[str, str]:
    """Say who can do what with a file."""
    return {"mode": filemode(file.mode), "owner": file.owner, "capabilities": file.capabilities or "none"}


def _behind_link(path: str, file: File, package: Package) -> File:
    """Return the file that a link leads to, maybe through others. If that is not in the package, the last link is."""
    seen = {path}
    while file.is_link:
        path = os.path.normpath(Path(path).parent / file.link)
        if path in seen or path not in package.files:
            break
        seen.add(path)
        file = package.files[path]
    return file


def _is_relied_on(place: str, file: File, package: Package) -> bool:
    """Tell whether software outside of a package can need one of its files."""
    is_helper = HELPER.search(place) and file.is_executable and not TESTS.search(package.name)
    is_known = RELIED_ON.search(place) or is_helper or (package.is_devel and LINKER_NAME.search(place))
    return bool(is_known) and not UNUSED.search(place)


def compare_files(old: Package, new: Package, build: list[Package], surroundings: Surroundings) -> set[Change]:
    """Compare the file list of a published package with the build."""
    packages = {package.name: package for package in build}
    files = {package.name: _files(package) for package in build}
    names = {package.name: Names(package, files[package.name]) for package in build}
    published = _files(old)
    known = Names(old, published)
    changes = set()
    for place, key in known.keys.items():
        path, file = published[place]
        found = {owner: files[owner][now] for owner in sorted(names) if (now := names[owner].find(place, key))}
        # A package can also name a file that it does not contain, because something else creates it.
        present = {owner: entry for owner, entry in found.items() if file.ghost or not entry[1].ghost}
        brought = [] if new.name in present else [owner for owner in present if owner in surroundings.brings(old)]
        if new.name in present or brought:
            owner = brought[0] if brought else new.name
            changes |= _compare_file(old, (path, file), packages[owner], present[owner])
            if brought:
                changes.add(Change("file-moved", old.name, "", path, f"now in {', '.join(brought)}"))
        elif _is_relied_on(place, _behind_link(path, file, old), old) and not file.is_directory and not file.ghost:
            detail = f"now in {', '.join(present)}, which the update does not install" if present else ""
            if new.name in found:
                detail = "the package only names it now (%ghost), but no longer contains it"
            changes.add(Change("file-gone", old.name, "", path, detail, ""))
        elif not LIBRARY.search(path):
            changes.add(Change("file-removed", old.name, "", path))
    added = (files[new.name][place][0] for place in names[new.name].missing_in(known))
    return changes | {Change("file-added", old.name, "", path) for path in added if not LIBRARY.search(path)}


def _compare_file(old: Package, before: tuple[str, File], new: Package, after: tuple[str, File]) -> set[Change]:
    """Compare a published file with the one that takes its place, given with their paths."""
    (path, file), (new_path, new_file) = before, after
    changes = set()
    if location(new_path) != location(path) and not LIBRARY.search(path):
        changes.add(Change("file-renamed", old.name, "", path, f"now {new_path}"))
    if file.ghost:
        return changes
    targets = _behind_link(path, file, old), _behind_link(new_path, new_file, new)
    is_unimportant = UNUSED.search(path) or TEXT.search(path) or TESTS.search(old.name)
    # The mode of a link says nothing. If both are links, the files behind them are compared at their own places.
    is_known = not (file.is_link and new_file.is_link) and not any(target.is_link for target in targets)
    if is_known and not is_unimportant:
        access, now = map(_access, targets)
        for what, value in access.items():
            if now[what] != value:
                changes.add(Change("file-access", old.name, "", path, f"{what} {value} -> {now[what]}"))
    lost = file.flags - new_file.flags
    return changes | {Change("config-flag", old.name, "", path, f"no longer {flag}") for flag in lost}


def _by_place(packages: list[Package]) -> dict[str, File]:
    """List files by the place where they end up.

    A package can have a program and also a link to it in another directory that is the same one in Azure Linux. Such a
    link would lead to itself there, so the program counts.
    """
    result: dict[str, File] = {}
    for package in packages:
        for path, file in package.files.items():
            place = location(path)
            if place not in result or result[place].is_link:
                result[place] = file
    return result


def _follow(path: str, files: Mapping[str, File]) -> list[str]:
    """Follow a path like the system does. List the places that have to exist: its end, and all that .. leads up from.

    The system takes one part of the path after the other. So .. is about the place that the links before it lead to.
    If links lead in a circle, there is only an empty place.
    """
    needed, place, parts, links = [], "", path.split("/"), 0
    while parts:
        part = parts.pop(0)
        if part == "..":
            if place in files and not files[place].is_directory:
                # Only a directory leads up. But if a package only names this (%ghost), it can become a link to one.
                return [*needed, f"{place}/.."]
            needed.append(place or "/")
            place = place.rpartition("/")[0]
        elif part not in ("", "."):
            # The slash is for directories that are links in Azure Linux, such as /lib.
            entry = location(f"{place}/{part}/").rstrip("/")
            file = files.get(entry)
            # Something else creates a file that a package only names, so it can be anything.
            if not file or not file.is_link or file.ghost:
                place = entry
                continue
            links += 1
            if links > MAX_LINKS:
                return [""]
            parts = file.link.split("/") + parts
            place = "" if file.link.startswith("/") else place
    return [*needed, place or "/"]


def is_at(place: str, path: str, *, may_be_link: bool) -> bool:
    """Tell whether something in a package is at a place, or may be, because a link on the way there can lead anywhere.

    A package does not have to list the directories that its files are in.
    """
    return f"{path}/".startswith(f"{place}/") or (place.startswith(f"{path}/") and may_be_link)


def broken_links(published: list[Package], build: list[Package], find: Callable[[set[str]], set[str]]) -> set[Change]:
    """List links that others can rely on and that now lead in a circle, or to a place below /usr that no package has.

    Something on the system can create a place elsewhere. The function tells which places other packages have.
    """

    def is_lost(place: str, files: Mapping[str, File]) -> bool:
        if place in files or (place and not place.startswith("/usr/")):
            return False
        return not place or not any(is_at(place, path, may_be_link=f.may_be_link) for path, f in files.items())

    old, new = _by_place(published), _by_place(build)
    lost = {}
    for package in build:
        for path, file in package.files.items():
            place = location(path)
            if file.is_link and not file.ghost and place in old and _is_relied_on(place, file, package):
                # Two packages can have different files in the same place, so the first link does not come from there.
                ends = _follow(str(Path(place).parent / file.link), new)
                if missing := [end for end in ends if is_lost(end, new)]:
                    lost[package.name, path] = missing, _follow(place, old)
    asked = {end for sides in lost.values() for ends in sides for end in ends if end}
    found = find(asked) if asked else set()
    changes = set()
    for (name, path), (missing, before) in lost.items():
        gone = [end for end in missing if end not in found]
        if gone and all(end in found or not is_lost(end, old) for end in before):
            detail = f"to {gone[0]}, which no package has" if gone[0] else "in a circle"
            changes.add(Change("link-broken", name, "", path, detail, ""))
    return changes


def compare_provides(old: Package, new: Package, build: list[Package]) -> set[Change]:
    """Compare the names that a package provides. A name is only gone if no new package has it."""

    def names(package: Package) -> Names:
        own = {package.name, f"{package.name}({package.arch.replace('_', '-')})"} if old.name == new.name else set()
        return Names(package, (name for name in package.provides - own if not INTERNAL.match(name)))

    before, after = names(old), names(new)
    available = {name for package in build for name in package.provides}
    versioned = {name for package in build for name in package.versioned}
    changes = {Change("provides-added", old.name, "", name) for name in after.missing_in(before)}
    for name, key in before.keys.items():
        now = after.find(name, key) or name
        if now not in available:
            changes.add(Change("provides-gone", old.name, "", name))
        elif name in old.versioned and now not in versioned:
            changes.add(Change("provides-gone", old.name, "", name, "is still there, but no longer has a version"))
    return changes


def compare_requires(old: Package, new: Package) -> set[Change]:
    """List the dependencies that a package gained or lost. Whether they can be met is for another check."""

    def names(package: Package) -> dict[str, str]:
        return {VERSION_LIMIT.sub("", name): name for name in package.requires if not INTERNAL.match(name)}

    shown = names(old), names(new)
    before, after = Names(old, shown[0]), Names(new, shown[1])
    changes = {Change("requires-gone", old.name, "", shown[0][name]) for name in before.missing_in(after)}
    return changes | {Change("requires-added", old.name, "", shown[1][name]) for name in after.missing_in(before)}


def compare_scripts(old: Package, new: Package) -> set[Change]:
    """Compare what packages run when they are installed, updated or removed, one place at a time."""
    changes = set()
    for name in old.scripts.keys() | new.scripts.keys():
        texts = [package.scripts.get(name, "").splitlines() for package in (old, new)]
        same = set(texts[0]) & set(texts[1])
        before, after = (
            [line if line in same else normalize(line) for line in lines]
            for normalize, lines in zip(map(normalizer, (old, new)), texts, strict=True)
        )
        for operation, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
            if operation != "equal":
                difference = [f"-{line}" for line in before[i1:i2]] + [f"+{line}" for line in after[j1:j2]]
                around = [
                    [f" {line}" for line in lines]
                    for lines in (before[max(0, i1 - CONTEXT) : i1], before[i2:][:CONTEXT])
                ]
                detail = "\n".join([*around[0], *difference, *around[1]])
                changes.add(Change("scriptlet", old.name, "", name, detail, "\n".join(difference)))
    return changes


def lost_commands(old: Package, heirs: list[Package]) -> set[Change]:
    """List what a package runs, but none of those does that take its place under another name."""
    changes = set()
    for name, text in old.scripts.items():
        texts = [(package, package.scripts.get(name, "").splitlines()) for package in heirs]
        kept = {line for package, lines in texts for line in (*lines, *map(normalizer(package), lines))}
        lines = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        found = [(line, kept.isdisjoint({line, normalizer(old)(line)})) for line in lines]
        for is_lost, group in itertools.groupby(found, operator.itemgetter(1)):
            if is_lost:
                changes.add(Change("scriptlet", old.name, "", name, "\n".join(f"-{line}" for line, _ in group)))
    return changes


def dropped_features(published: list[Package], build: list[Package], surroundings: Surroundings) -> set[str]:
    """List the packages that are gone, but were for an optional feature of a Rust crate, which is still there."""
    new = {package.name: package for package in build}
    result = set()
    for old in published:
        match = FEATURE.fullmatch(old.name) if old.name not in new else None
        crate = new.get("".join(match.groups())) if match else None
        if crate and crate.repository in {old.repository, "base"} and not surroundings.heirs(old):
            result.add(old.name)
    return result


def compare(
    published: list[Package],
    build: list[Package],
    is_newer: Callable[[Package, Package], bool],
    surroundings: Surroundings,
) -> set[Change]:
    """Compare the published packages of the changed components with a build of them."""
    new = {package.name: package for package in build}
    changes = {Change("package-added", name) for name in new.keys() - {package.name for package in published}}
    dropped = dropped_features(published, build, surroundings)
    changes |= {Change("feature-gone", name) for name in dropped}
    for old in published:
        if old.name in dropped:
            continue
        successor = new.get(old.name)
        if successor is None or successor.repository not in {old.repository, "base"}:
            heirs = surroundings.heirs(old)
            if not heirs:
                detail = f"now in the {successor.repository} repository" if successor else ""
                changes.add(Change("package-gone", old.name, "", old.name, detail, ""))
            elif old.name not in heirs:
                # A new name. What others know about the old package still has to be there.
                changes |= {Change("package-renamed", old.name, "", name) for name in heirs}
                changes |= compare_provides(old, new[heirs[0]], build)
                changes |= compare_files(old, new[heirs[0]], build, surroundings)
                changes |= lost_commands(old, [new[name] for name in heirs])
            continue
        if successor.repository != old.repository:
            changes.add(Change("package-promoted", old.name))
        if not is_newer(successor, old):
            changes.add(Change("version-not-higher", old.name, "", f"{old.evr} -> {successor.evr}"))
        changes |= compare_provides(old, successor, build)
        changes |= compare_requires(old, successor)
        changes |= compare_files(old, successor, build, surroundings)
        changes |= compare_scripts(old, successor)
    return changes


def count(packages: list[Package]) -> str:
    """Tell how much there is to compare."""
    files = sum(len(package.files) for package in packages)
    provides = sum(not INTERNAL.match(name) for package in packages for name in package.provides)
    scripts = sum(len(package.scripts) for package in packages)
    parts = [counted(files, "file"), f"{provides} Provides", counted(scripts, "scriptlet")]
    return f"{counted(len(packages), 'package')} with {', '.join(parts)}"
