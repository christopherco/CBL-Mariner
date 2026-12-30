# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
# ruff: noqa: INP001 - This is started directly and not part of a package.
"""Which published packages can only be installed if the repositories of other teams are switched on?

DATA: metadata

This asks the solver of the check about all packages of Base, Build Dependencies and NVIDIA that are published now,
once with the repositories cloud-native and microsoft and once without them, for both architectures. The data of the
updates is not used for that.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, "/tests")
sys.path.insert(0, "/code")

import createrepo_c as cr  # pyright: ignore[reportMissingImports] - It is in the image.
import dependencies  # pyright: ignore[reportMissingImports] - The same applies to these.
import repositories  # pyright: ignore[reportMissingImports]
from collect import patiently  # pyright: ignore[reportMissingImports]

ARCHITECTURES = ("x86_64", "aarch64")
SEPARATE = {"cloud-native", "microsoft"}
MAX_REASON = 300


def ask(arch: str, channels: dict[str, list[Any]]) -> tuple[dict[str, dict[str, str]], dict[str, set[str]]]:
    """List the packages that cannot be installed, with the reason, and all packages, by the repository of ours."""
    solver = dependencies.Dependencies(arch, set())
    broken: dict[str, dict[str, str]] = {}
    known: dict[str, set[str]] = {}
    with tempfile.TemporaryDirectory() as directory:
        for name, packages in channels.items():
            repositories.write(repositories.newest(packages), Path(directory) / name)
            solver.add(dependencies.PUBLISHED, name, Path(directory) / name)
        # Who uses a package from one of these has everything switched on that goes with it.
        for place in dependencies.PLACES:
            solver.look_from(dependencies.PUBLISHED, place)
            known[place] = {s.name for s in solver.view.values() if solver.origin[s.id][1] == place}
            broken[place], _ = solver._broken(  # noqa: SLF001 - It is what the check uses.
                lambda _origin, repository, _solvable, place=place: repository == place
            )
    return broken, known


def compare(arch: str, channels: dict[str, list[Any]]) -> tuple[dict[str, int], list[dict[str, str]]]:
    """Count the packages of our repositories, and list those that only work with the repositories of others."""
    ours = {name: packages for name, packages in channels.items() if name not in SEPARATE}
    (broken, known), (alone, _) = ask(arch, channels), ask(arch, ours)
    hits = [
        {"architecture": arch, "repository": place, "package": name, "reason": alone[place][name][:MAX_REASON]}
        for place in dependencies.PLACES
        for name in sorted((alone[place].keys() & known[place]) - broken[place].keys())
    ]
    numbers = {
        "packages": sum(map(len, known.values())),
        "cannot be installed in any case": sum(map(len, broken.values())),
        "can only be installed with cloud-native or microsoft": len(hits),
    }
    return numbers, hits


def entry(name: str, needs: tuple[str, ...] = ()) -> Any:  # noqa: ANN401 - It is a class in the image.
    """Describe a package."""
    package = cr.Package()
    package.name, package.epoch, package.version, package.release, package.arch = name, "0", "1", "1", "x86_64"
    package.pkgId, package.checksum_type = hashlib.sha256(name.encode()).hexdigest(), "sha256"
    package.rpm_sourcerpm, package.location_href = f"{name}-1-1.src.rpm", f"{name}.rpm"
    package.requires = [(need, None, None, None, None, False) for need in needs]
    package.provides = [(name, "EQ", "0", "1", "1", False)]
    return package


def try_examples() -> None:
    """Make sure that this finds something if there is something, also if it is only needed indirectly."""
    channels = {
        "base": [entry("tool", ("extra",)), entry("alone"), entry("broken", ("nothing",))],
        "builddeps": [entry("suite", ("tool",))],
        "cloud-native": [entry("extra")],
        "nvidia": [entry("driver", ("alone",))],
    }
    numbers, hits = compare("x86_64", channels)
    found = [(hit["repository"], hit["package"]) for hit in hits]
    if [*numbers.values()] != [5, 1, 2] or found != [("base", "tool"), ("builddeps", "suite")]:
        raise ValueError(f"the example led to {numbers} and {found}")
    print("the example is right", flush=True)


def published(arch: str) -> dict[str, list[Any]]:
    """List the packages of all repositories, with their files, because a package can need one of these."""
    result = {}
    for name in repositories.REPOSITORIES:
        with tempfile.TemporaryDirectory() as cache:

            def load(name: str = name, cache: str = cache) -> Any:  # noqa: ANN401 - It is a class in the image.
                return repositories.load(name, f"{name}/{arch}", Path(cache), None, files=True)

            result[name] = patiently(load).packages
    return result


def main() -> int:
    """Look at both architectures and write the answer."""
    try_examples()
    numbers: dict[str, int] = {}
    hits: list[dict[str, str]] = []
    for arch in ARCHITECTURES:
        counts, found = compare(arch, published(arch))
        numbers |= {f"{arch}: {text}": number for text, number in counts.items()}
        hits += found
        print(arch, counts, flush=True)
    answer = {"numbers": numbers, "hits": hits, "problems": []}
    Path(sys.argv[1]).write_text(json.dumps(answer, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
