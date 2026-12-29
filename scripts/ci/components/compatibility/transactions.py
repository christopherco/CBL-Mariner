# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Install, update, remove and downgrade packages with dnf in empty directories.

This is the only part of the comparison that runs something from the packages: their
scriptlets, as root. So it gets a container of its own, which cannot change what the other
checks found.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from markup import code
from packages import counted, some_of
from problems import UnfinishedError
from rules import Change, group

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

TIMEOUT = 45 * 60
# The container is new, so there is nothing at this place. A random name would end up in messages.
SCRATCH = Path("/var/tmp/compatibility")  # noqa: S108 - Nobody else is in the container.
# What dnf says if a scriptlet or the files of one package fail, with that package and more about it. This does
# not stop the others, so there can be several of these.
FAILED = re.compile(
    r"^>>> ((?:Non-critical error|Error) in \S+ scriptlet|(?:Unpack|Cpio) error): (\S+)-\d+:\S+\n"
    r"((?:>>>(?! (?:Running|Non-critical error in|Error in|Unpack error:|Cpio error:) ).*\n)*)",
    re.MULTILINE,
)
# These words around its output are different every time, or only repeat which package it is.
AROUND = re.compile(
    r"^>>>(?: ?\n| Scriptlet output:\n| (?:\[RPM\] \S+ scriptlet failed, )?)|(?<=rpm-tmp)\.\w+", re.MULTILINE
)
# dnf cuts its lines unless they fit into this width.
WIDTH = "1000"
# Failures that say nothing about the packages: dnf did not get them, or had no space for them.
UNRELATED = re.compile(
    r"^.*(?:Librepo error|Failed to download|needs \S+ more (?:space|inodes) on|No space left on device).*$",
    re.MULTILINE,
)
# What dnf says about its progress, which is different every time, and hints for its command line.
NOISE = re.compile(
    r"\|\s+\S+ [KMG]?i?B(/s)?\s+\||^(\[\s*\d+/|Updating and loading|Repositories loaded|You can try|\s+--|-*$|\s*$)"
)
PUBLISHED = "published"
# How the report calls what did not finish.
ABOUT = {"after": "", "before": "For 4.0 without this PR: ", PUBLISHED: "For the published packages alone: "}
ACTIONS = {"install": "installation", "update": "update"}
MAX_NAMES = 5


class System:
    """An empty system in a directory that has some repositories enabled."""

    # How many seconds to wait before dnf tries again if a failure says nothing about the packages. This is for all
    # transactions together, because the server can be down for hours.
    pauses: ClassVar[list[int]] = [60, 240, 600]

    def __init__(self, work: Path, scratch: Path, repositories: list[str], hidden: list[str]) -> None:
        """Remember the repositories, and the published packages to hide from fresh installations."""
        self.work = work
        self.scratch = scratch
        self.repositories = repositories
        self.hidden = hidden
        self.root = scratch / "root"
        shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir()

    def _configure(self, sides: tuple[str, ...], *, hide: bool) -> Path:
        """Write the configuration of dnf."""
        lines = ["[main]", "gpgcheck=0", "keepcache=1", "install_weak_deps=0", "protected_packages="]
        lines += ["clean_requirements_on_remove=0", f"cachedir={self.scratch / 'cache'}", "reposdir=/nowhere"]
        for side in dict.fromkeys(sides):
            for name in self.repositories:
                directory = self.work / side / name
                if (directory / "repodata").is_dir():
                    lines += [f"[{side}-{name}]", f"baseurl={directory.as_uri()}", "metadata_expire=never"]
                    lines += [f"excludepkgs={','.join(self.hidden)}"] if hide and side == PUBLISHED else []
        path = self.scratch / "dnf.conf"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def dnf(self, command: str, packages: list[str], *sides: str, hide: bool = False) -> str:
        """Run a transaction. Return the end of its output if it fails because of the packages, or nothing."""
        arguments = ["dnf", "--assumeyes", f"--config={self._configure(sides, hide=hide)}", "--releasever=4.0"]
        arguments += [f"--installroot={self.root}", "--use-host-config", *command.split(), *packages]
        status, text = self._run(arguments)
        while status and UNRELATED.search(text) and self.pauses:
            time.sleep(self.pauses.pop(0))
            status, text = self._run(arguments)
        if status and (reasons := UNRELATED.findall(text)):
            raise UnfinishedError(code(reasons[-1]))
        if failed := [match[0] for match in FAILED.finditer(text)]:
            return "".join(failed)
        lines = [line for line in text.splitlines() if not NOISE.search(line)] if status else []
        return "\n".join(lines)[-3000:]

    def _run(self, arguments: list[str]) -> tuple[int, str]:
        """Run dnf. Return its exit code and what it prints."""
        output = subprocess.PIPE
        try:
            result = subprocess.run(
                arguments,
                check=False,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=TIMEOUT,
                encoding="utf-8",
                env=os.environ | {"FORCE_COLUMNS": WIDTH},
            )
        except subprocess.TimeoutExpired:
            raise UnfinishedError(f"it took more than {TIMEOUT // 60} minutes") from None
        text = "".join(f"{line.rstrip()}\n" for line in result.stdout.splitlines())
        print(f"$ {' '.join(arguments)}\n{text}", flush=True)
        if result.returncode < 0:
            raise UnfinishedError(f"it was stopped by {signal.Signals(-result.returncode).name}")
        return result.returncode, text

    def erase(self, names: Iterable[str]) -> None:
        """Remove packages, but nothing that needs them."""
        command = ["rpm", f"--root={self.root}", "--erase", "--nodeps", *names]
        result = subprocess.run(
            command, check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8"
        )
        if result.returncode:
            raise UnfinishedError(f"rpm could not remove a package, {code(result.stdout.strip()[-300:])}")

    def versions(self, names: Iterable[str]) -> dict[str, str]:
        """Look up the installed versions of packages. Those that are not installed have none.

        If its database is broken, rpm says that nothing is installed. Only its error messages are different then.
        """
        wanted = [*names]
        command = ["rpm", f"--root={self.root}", "--query", "--queryformat", "%{name} %{evr}\n", *wanted]
        result = subprocess.run(command, check=False, capture_output=True, encoding="utf-8")
        absent = re.findall(r"^package (\S+) is not installed$", result.stdout, re.MULTILINE)
        found = dict(re.findall(r"^(\S+) (\S+)$", result.stdout, re.MULTILINE))
        problems = [code(line) for line in result.stderr.splitlines() if "error:" in line]
        problems += [f"no answer for {code(name)}" for name in wanted if name not in {*absent, *found}]
        if result.returncode < 0:
            problems = [f"it was stopped by {signal.Signals(-result.returncode).name}"]
        if problems:
            raise UnfinishedError(f"rpm cannot tell what is installed, {problems[0]}")
        return {name: evr.removeprefix("0:") for name, evr in found.items()}


def _outcome(
    system: System,
    kind: str,
    problem: str,
    expected: dict[str, str],
    old: dict[str, str] | None = None,
) -> set[Change]:
    """Describe what went wrong in a transaction, given what dnf says and the versions that should be installed now.

    An empty version means none. What identifies a failure is only the package and what fails there,
    because each build has other words about it.
    """
    changes = {
        Change(kind, "", "", package, f"{what}\n{AROUND.sub('', more).strip()}".strip(), what)
        for what, package, more in FAILED.findall(problem)
    }
    if problem and not changes:
        return {Change(kind, "", "", " ".join(sorted(expected)), problem, "")}
    found, known = system.versions(expected), {change.item for change in changes}
    for name, evr in expected.items():
        if (now := found.get(name, "")) != evr and name not in known:
            detail = f"{now or 'not installed'} instead of {evr or 'not installed'}"
            changes.add(Change("stays-old" if old and now == old.get(name) else kind, "", "", name, detail, ""))
    return changes


def install(system: System, side: str, packages: dict[str, str]) -> Iterator[set[Change]]:
    """Install packages on an empty system and remove them again. Return what goes wrong step by step."""
    problem = system.dnf("install", sorted(packages), PUBLISHED, side, hide=side != PUBLISHED)
    yield _outcome(system, "install-failed", problem, packages)
    if present := system.versions(packages):
        problem = system.dnf("remove", sorted(present), PUBLISHED, side)
        yield _outcome(system, "removal-failed", problem, dict.fromkeys(present, ""))


def update(
    system: System, side: str, old: dict[str, str], new: dict[str, str], dropped: Sequence[str] = ()
) -> Iterator[set[Change]]:
    """Update a system from the published to the new packages, and go back. Return what goes wrong step by step.

    A package without a new version disappeared, which is a finding of another check. Some of these are left out,
    even if another published package brings them along.
    """
    broken = _outcome(system, "update-untested", system.dnf("install", sorted(old), PUBLISHED), old)
    present = system.versions(old)
    yield {change for change in broken if set(change.item.split(" ")) & (old.keys() - present.keys())}
    if not present:
        return
    if dropped and (brought := system.versions(dropped)):
        system.erase(brought)
    # A scriptlet that already fails when the published package is installed is no difference.
    known = {(change.item, change.identity) for change in broken if change.identity}
    expected = {name: new[name] for name in present if name in new}
    failed = _outcome(system, "upgrade-failed", system.dnf("upgrade", [], PUBLISHED, side), expected, present)
    yield {change for change in failed if (change.item, change.identity) not in known}
    now = system.versions(present)
    if updated := {name: evr for name, evr in present.items() if name in now and new.get(name) == now[name] != evr}:
        problem = system.dnf("downgrade --allowerasing", sorted(updated), PUBLISHED)
        failed = _outcome(system, "downgrade-failed", problem, updated)
        yield {change for change in failed if (change.item, change.identity) not in known}


def _try(system: System, task: dict[str, Any], side: str) -> Iterator[set[Change]]:
    """Install a group of packages in the versions of a side, or update the published ones to these."""
    versions, names = task["versions"], task["names"]
    if task["action"] == "update":
        old = {name: versions[PUBLISHED][name] for name in names}
        yield from update(system, side, old, versions[side], task["dropped"])
    elif packages := {name: versions[side][name] for name in names if versions[side].get(name)}:
        yield from install(system, side, packages)


def run(work: Path, scratch: Path, task: dict[str, Any]) -> tuple[set[Change], set[Change], list[str]]:
    """Try one group of packages. Return what the PR breaks, what fails without it too, and what did not finish."""
    names, unfinished = task["names"], []

    def attempt(side: str) -> set[Change]:
        found: set[Change] = set()
        try:
            for changes in _try(System(work, scratch, task["repositories"], task["hidden"]), task, side):
                found |= changes
        except UnfinishedError as error:
            # What it found until then still counts.
            packages = code(names[0]) + (f" and {len(names) - 1} more" if len(names) > 1 else "")
            unfinished.append(f"{ABOUT[side]}The {ACTIONS[task['action']]} of {packages} did not finish: {error}.")
        return found

    changes = attempt("after")
    if not changes:
        return set(), set(), unfinished
    known = attempt("before") if "before" in task["versions"] else set()
    # What fails in the same way for the packages that are already published is not a difference.
    known |= attempt(PUBLISHED) if task["action"] == "install" else set()
    existing = {change for change in changes if change in known or change.kind == "update-untested"}
    caused = changes - existing
    if any(" " in change.item for change in existing):
        # They already failed all together. That can hide what else goes wrong, so try fewer at a time.
        middle = len(names) // 2
        parts = [run(work, scratch, task | {"names": part}) for part in (names[:middle], names[middle:])]
        caused = caused.union(*(part[0] for part in parts))
        existing = set().union(*(part[1] for part in parts)) or existing
        unfinished += [text for part in parts for text in part[2]]
    return caused, existing, unfinished


def changing(task: dict[str, Any]) -> set[str]:
    """List the packages for which dnf has something to do. An update does nothing with one that keeps its version."""
    old, new = (task["versions"][side] for side in (PUBLISHED, "after"))
    names = {name for name in task["names"] if new.get(name)}
    return names if task["action"] == "install" else {name for name in names if new[name] != old.get(name)}


def describe(attempts: list[tuple[str, int, int]], untried: list[str], dropped: Sequence[str] = ()) -> str:
    """Say how many packages were tried, how many of them worked if that is not the same, and what was not tried."""
    texts = []
    for action, words in (("install", "installed and removed"), ("update", "updated and downgraded")):
        tried, worked = (sum(numbers[part] for kind, *numbers in attempts if kind == action) for part in (0, 1))
        text = f"{counted(tried, 'package')} {words}" if worked == tried else f"{worked} of {tried} {words}"
        texts.append(text if tried else f"nothing to {action}")
    result = ", ".join(texts) if any(tried for _, tried, _ in attempts) else "no packages"
    if untried:
        names = some_of(list(map(code, untried)), MAX_NAMES)
        result += f"; {names} not tried, because dnf prefers another package with the same name"
    if dropped:
        which = "it is for a feature" if len(dropped) == 1 else "they are for features"
        result += f"; {counted(len(dropped), 'package')} left out, because {which} that a Rust crate dropped"
    return result


def main() -> int:
    """Run all transactions that the comparison planned."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True, help="directory of the comparison")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    plan = json.loads((args.work / "transactions.json").read_text(encoding="utf-8"))
    caused: set[Change] = set()
    existing: set[Change] = set()
    unfinished: list[str] = []
    SCRATCH.mkdir(parents=True, exist_ok=True)
    attempts = []
    for task in plan["tasks"]:
        results = run(args.work, SCRATCH, task)
        caused |= results[0]
        existing |= results[1]
        unfinished += results[2]
        tried = changing(task)
        failed = {name for change in results[0] | results[1] for name in change.item.split(" ")}
        # A scriptlet can also fail in a package that these need.
        is_certain = not results[2] and failed <= set(task["names"])
        attempts.append((task["action"], len(tried), len(tried - failed) if is_certain else 0))
    result = {
        "examined": describe(attempts, plan["untried"], plan["dropped"]),
        "unfinished": unfinished,
        "findings": [asdict(finding) for finding in group(caused)],
        "existing": [asdict(finding) for finding in group(existing)],
    }
    args.output.write_text(json.dumps(result, indent=1, sort_keys=True), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
