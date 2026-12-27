# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Build the changed components of a checkout with azldev and collect the packages.

This runs on the GitHub runner and starts a container for each build. What comes out of the
containers is untrusted, so this only takes regular files, and logs from the standard output.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

CONTAINER = Path(__file__).resolve().parent.parent / "check-reenablement/container.sh"
# GitHub ends a job after six hours, and the packages must be uploaded before that.
MINUTES = 300
TIMED_OUT = 124  # The exit code of timeout.
LOG_LINES = 30
# The name of a publish channel, and how RPM names files.
FILE = re.compile(r"[\w.+-]+/[\w.+~^-]+\.rpm", re.ASCII)
# What mock says if it cannot get the packages that a build needs, and how many seconds to wait before each new try.
UNREACHABLE = re.compile(r"Librepo error|Failed to download (?:metadata|packages)|mirrors were already tried")
PAUSES = (60, 180, 600)
# The side of the comparison that a component is absent from, by how the PR changes it.
ABSENT = {"added": "before", "deleted": "after"}


def build_all(components: list[str], build: Callable[[str], str], is_outdated: Callable[[str], bool]) -> dict[str, str]:
    """Build components that can need each other, in an order that nobody knows beforehand.

    A component is built again if it failed while others succeeded, or if it was built with
    a package that another component has replaced since.
    """
    results: dict[str, str] = {}
    waiting = components
    for _ in components:
        for name in waiting:
            results[name] = build(name)
        progress = any(results[name] == "built" for name in waiting)
        failed = {name for name in components if results[name] in {"failed", "unreachable"} and progress}
        waiting = [name for name in components if name in failed or (results[name] == "built" and is_outdated(name))]
    return results


def is_foreign(exclusive: str, excluded: str, arch: str) -> bool:
    """Tell whether a component is not meant for an architecture, given the two lists in its source package.

    The entry noarch does not make it so: its packages without machine code still come from
    a build on one of the other architectures.
    """
    only, never = set(exclusive.split()) - {"noarch"}, set(excluded.split())
    return arch in never or (bool(only) and arch not in only)


def _name(package: str) -> str:
    """Return the name of a package that is given with its version, release and architecture."""
    return package.rsplit("-", 2)[0]


class Checkout:
    """A checkout of 4.0 that packages are built in."""

    def __init__(self, path: Path, commit: str) -> None:
        """Start the clock for all builds together."""
        self.path = path
        self.commit = commit
        self.end = time.monotonic() + MINUTES * 60
        self.logs: dict[str, str] = {}
        # The component that each of our packages comes from.
        self.owners: dict[str, str] = {}

    def _run(self, component: str, *command: str) -> tuple[int, list[str]]:
        """Run a command in the build container. Return its exit code and the end of its output."""
        task = ["bash", str(CONTAINER), "run", str(self.path), *command]
        environment = os.environ | {"COMPONENT": component, "BASE_SHA": self.commit}
        lines: deque[str] = deque(maxlen=LOG_LINES)
        output = subprocess.PIPE
        with subprocess.Popen(task, env=environment, stdout=output, stderr=subprocess.STDOUT) as process:
            for line in process.stdout or ():
                text = line.decode(errors="replace").rstrip()
                print(text, flush=True)
                lines.append(text)
        return process.returncode, list(lines)

    def _ours(self) -> dict[str, str]:
        """List the packages that we have built so far, by name."""
        return {_name(path.stem): path.stem for path in (self.path / "base/out").glob("*.rpm")}

    def _newest(self, component: str, pattern: str) -> Path | None:
        """Find a file that the last build of a component left behind."""
        files = (self.path / "base/build/work" / component).glob(f"*/{pattern}")
        return max((path for path in files if path.is_file()), default=None)

    def _build_root(self, component: str) -> set[str]:
        """List the packages that a component was built with, named like their files, so without an epoch."""
        log = self._newest(component, "rpm-build-*/installed_pkgs.log")
        text = log.read_text("utf-8", errors="replace") if log else ""
        return {re.sub(r"-\d+:", "-", line.partition(" ")[0]) for line in text.splitlines()}

    def build(self, component: str) -> str:
        """Build a component. If the packages for that cannot be downloaded, wait and try again."""
        result = self._try(component)
        for pause in PAUSES:
            if result == "unreachable":
                print(f"{component}: the packages for the build could not be downloaded. Waiting {pause} seconds.")
                time.sleep(pause)
                result = self._try(component)
        return result

    def _try(self, component: str) -> str:
        """Build a component without running its tests, and offer its packages to later builds."""
        minutes = int((self.end - time.monotonic()) / 60)
        if minutes <= 0:
            return "timeout"
        limit = ["timeout", "--kill-after=1m", f"{minutes}m"]
        command = ["azldev", "comp", "build", "-p", component, "--no-check", "--local-repo-with-publish", "./base/out"]
        status, lines = self._run(component, *limit, *command)
        if status == 0:
            self.owners |= {name: component for name in self._ours() if name not in self.owners}
            return "built"
        if status != TIMED_OUT and any(map(UNREACHABLE.search, lines)):
            self.logs[component] = "\n".join(filter(None, lines))
            return "unreachable"
        if status != TIMED_OUT and self._is_foreign(component):
            return "foreign"
        # The container reads the log, because a build could leave a link to a file of the runner there.
        log = self._newest(component, "rpm-build-*/build.log")
        tail = ["tail", f"--lines={LOG_LINES}", str(log.relative_to(self.path))] if log else []
        details = self._run(component, *tail)[1] if tail else []
        self.logs[component] = "\n".join(line for line in [*details, *lines] if line)
        return "timeout" if status == TIMED_OUT else "failed"

    def _is_foreign(self, component: str) -> bool:
        """Look into the source package of a failed build for the architectures that it is meant for."""
        source = self._newest(component, "srpm-build-*/*.src.rpm")
        if source is None:
            return False
        query = ["rpm", "--query", "--package", "--nosignature", "--queryformat"]
        lists = "[%{EXCLUSIVEARCH} ]\n[%{EXCLUDEARCH} ]\n"
        status, lines = self._run(component, *query, lists, str(source.relative_to(self.path)))
        return status == 0 and len(lines) > 1 and is_foreign(lines[-2], lines[-1], platform.machine())

    def is_outdated(self, component: str) -> bool:
        """Tell whether a component was built with another version of a package than the one we have now."""
        ours = self._ours()
        return any(ours.get(_name(package), package) != package for package in self._build_root(component))

    def needs(self, component: str) -> list[str]:
        """List the other components whose new packages a component was built with."""
        used = self._build_root(component) & set(self._ours().values())
        return sorted({self.owners.get(_name(package), component) for package in used} - {component})

    def collect(self, output: Path) -> None:
        """Move the packages to another directory, sorted by publish channel.

        The action that uploads them prints some of their names, and the runner would obey commands in there.
        """
        for path in sorted((self.path / "base/out/rpms").glob("*/*.rpm")):
            if not FILE.fullmatch(f"{path.parent.name}/{path.name}"):
                raise ValueError("The build left a package with a name that RPM does not use")
            if path.is_file() and not path.is_symlink() and "-debugsource-" not in path.name:
                target = output / "rpms" / path.parent.name / path.name
                target.parent.mkdir(parents=True, exist_ok=True)
                path.rename(target)


def main() -> int:
    """Build one side of the comparison. A failed build is a result and not an error."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True, help="plan.json")
    parser.add_argument("--side", choices=("before", "after"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    present = [name for name, change in plan["components"].items() if ABSENT.get(change) != args.side]
    checkout = Checkout(args.checkout.resolve(), plan[args.side])
    results = dict.fromkeys(plan["components"], "absent") | build_all(present, checkout.build, checkout.is_outdated)
    status: dict[str, dict[str, Any]] = {name: {"status": result} for name, result in results.items()}
    for name, result in results.items():
        if result == "built":
            status[name]["needs"] = checkout.needs(name)
        elif result in {"failed", "timeout", "unreachable"}:
            status[name]["log"] = checkout.logs.get(name, "")
    args.output.mkdir(parents=True, exist_ok=True)
    checkout.collect(args.output)
    (args.output / "status.json").write_text(json.dumps(status, indent=1), encoding="utf-8")
    print("\n".join(f"{name}: {result}" for name, result in results.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
