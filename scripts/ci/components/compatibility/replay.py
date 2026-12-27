# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Prepare the comparison of a build that is already published with what was published just before it.

This needs no build and no PR. It shows what the checks would have said about a past update,
which is a quick way to try a change of the checks on real packages.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import repositories
from packages import component_of


def main() -> int:
    """Store the packages and the plan in the way that the workflow hands them to the comparison."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("source", help="file name of the source RPM of the update, such as bind-9.18.50-6.azl4.src.rpm")
    args = parser.parse_args()

    after = args.output / "builds" / f"build-after-{args.arch}"
    times = []
    for channel, name in repositories.CHANNELS.items():
        paths = {channel: f"{name}/{args.arch}"}
        if name != "nvidia":
            paths["debuginfo"] = f"{name}/debuginfo/{args.arch}"
        for target, path in paths.items():
            repository = repositories.load(name, path, args.output / "cache", None, files=False)
            packages = [package for package in repository.packages if package.rpm_sourcerpm == args.source]
            repositories.download_packages(packages, after / "rpms" / target)
            times += [package.time_build for package in packages]
    if not times:
        parser.error(f"{args.source} is not published for {args.arch}")
    component = component_of(args.source)
    for arch in ("x86_64", "aarch64"):
        # The repositories already have the packages without machine code from both builds.
        directory = args.output / "builds" / f"build-after-{arch}"
        directory.mkdir(exist_ok=True)
        (directory / "status.json").write_text(json.dumps({component: {"status": "built"}}), encoding="utf-8")
    plan = {"components": [component], "as_of": min(times)}
    (args.output / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
