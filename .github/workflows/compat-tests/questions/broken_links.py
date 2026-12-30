# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
# ruff: noqa: INP001 - This is started directly and not part of a package.
"""After which published updates does a link lead nowhere that others can rely on, going by the metadata check?

DATA: metadata

This runs metadata.broken_links() on all published version updates for x86_64. What other packages have
is taken from everything that was published just before each update.
"""

from __future__ import annotations

import concurrent.futures
import json
import multiprocessing
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, "/tests")
sys.path.insert(0, "/code")

import compare  # pyright: ignore[reportMissingImports] - It is in the image.
import metadata  # pyright: ignore[reportMissingImports] - The same applies to these.
import repositories  # pyright: ignore[reportMissingImports]
import rpms  # pyright: ignore[reportMissingImports]
from collect import patiently  # pyright: ignore[reportMissingImports]
from libraries import Side  # pyright: ignore[reportMissingImports]
from packages import File, Package, component_of  # pyright: ignore[reportMissingImports]

DATA = Path("/data")


def compare_links(before: list[Any], after: list[Any], others: list[Any] | None) -> tuple[list[Any], set[str]]:
    """Run the check. Return what it finds and the places that it asks for. Without other packages, they have nothing."""
    asked: set[str] = set()

    def find(places: set[str]) -> set[str]:
        asked.update(places)
        if others is None:
            return set()
        data = SimpleNamespace(others=others, sides={compare.PUBLISHED: Side([])}, built={"after": set()})
        return compare._elsewhere(data, "after", places)  # noqa: SLF001 - It is what this is about.

    return sorted(metadata.broken_links(before, after, find), key=lambda change: change.item), asked


def try_examples() -> None:
    """Make sure that this finds something if there is something."""
    program = [Package("a", "1", "1", files={"/usr/bin/a": File(0o100755)})]
    link = [Package("a", "2", "1", files={"/usr/bin/a": File(0o120777, link="../lib/b")})]
    other = SimpleNamespace(files=[(None, "/lib/", "b")])
    for others, expected in (([], 1), ([other], 0)):
        found, asked = compare_links(program, link, others)
        if len(found) != expected or not asked:
            raise ValueError(f"the example led to {found}")
    print("2 examples are right", flush=True)


def read(update: list[Any]) -> tuple[list[Any], list[Any]]:
    """Read the packages of both builds."""
    before, after = (
        [rpms.read(DATA / "packages" / f"{key}.rpm", repository) for repository, key, *_ in side]
        for side in update[3:5]
    )
    return before, after


def look(update: list[Any]) -> tuple[int, bool, str]:
    """Count the links that matter in an update, and tell whether other packages have to be asked."""
    try:
        before, after = read(update)
        number = sum(
            file.is_link and metadata._is_relied_on(metadata.location(path), file, package)  # noqa: SLF001
            for package in after
            for path, file in package.files.items()
        )
        return number, bool(compare_links(before, after, None)[1]), ""
    except Exception as error:  # noqa: BLE001 - The summary says that this did not finish.
        return 0, False, f"{update[0]} {update[2]}: {error!r}"[:300]


def published() -> list[Any]:
    """List the packages of all repositories, with their files."""
    result = []
    for name in repositories.REPOSITORIES:
        with tempfile.TemporaryDirectory() as cache:

            def load(name: str = name, cache: str = cache) -> Any:  # noqa: ANN401 - It is a class in the image.
                return repositories.load(name, f"{name}/x86_64", Path(cache), None, files=True)

            result += patiently(load).packages
    return result


def main() -> int:
    """Look at all updates and write the answer."""
    try_examples()
    updates = json.loads((DATA / "updates.json").read_text(encoding="utf-8"))
    with concurrent.futures.ProcessPoolExecutor(os.cpu_count(), multiprocessing.get_context("fork")) as pool:
        rows = list(pool.map(look, updates, chunksize=8))
    open_ones = [update for update, row in zip(updates, rows, strict=True) if row[1]]
    print(f"{len(open_ones)} of {len(updates)} updates have links that lead out of their packages", flush=True)
    packages = published()
    hits, places = [], 0
    for update in open_ones:
        component, old, new = update[:3]
        start = min(package.time_build for package in packages if package.rpm_sourcerpm == new)
        others = repositories.newest(
            package
            for package in packages
            if package.time_build < start and component_of(package.rpm_sourcerpm) != component
        )
        found, asked = compare_links(*read(update), others)
        places += len(asked)
        names = {"component": component, "from": old, "to": new}
        hits += [names | {"package": change.package, "link": change.item, "leads": change.detail} for change in found]
        print(f"{new}: {len(asked)} places, {len(found)} links that lead nowhere", flush=True)
    numbers = {
        "updates": len(updates),
        "links that others can rely on": sum(row[0] for row in rows),
        "updates with links that lead out of their packages": len(open_ones),
        "places that other packages were asked for": places,
        "links that lead nowhere": len(hits),
    }
    answer = {"numbers": numbers, "hits": hits, "problems": [row[2] for row in rows if row[2]]}
    Path(sys.argv[1]).write_text(json.dumps(answer, indent=1), encoding="utf-8")
    print(numbers, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())