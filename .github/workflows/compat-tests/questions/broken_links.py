# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
# ruff: noqa: INP001 - This is started directly and not part of a package.
"""After which published updates does a link lead nowhere that others can rely on, going by the metadata check?

DATA: metadata

This runs metadata.broken_links() on all published version updates for x86_64. What other packages have
is taken from everything that was published just before each update. It also counts all links in a circle, whether
they are new or not, and files that a package has in two directories that are the same one, such as /usr/sbin.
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
    """Run the check. Return what it finds and the places that it asks for. Without others, nobody has these."""
    asked: set[str] = set()

    def find(places: set[str]) -> set[str]:
        asked.update(places)
        if others is None:
            return set()
        data = SimpleNamespace(others=others, sides={compare.PUBLISHED: Side([])}, built={"after": set()})
        return compare._elsewhere(data, "after", places)  # noqa: SLF001 - It is what this is about.

    return sorted(metadata.broken_links(before, after, find), key=lambda change: change.item), asked


def count(packages: list[Any]) -> tuple[int, int, int]:
    """Count the links that others can rely on, those of them in a circle, and the files that are there twice."""
    # The names of the places are internal, but this is about exactly what the check does.
    files = metadata._by_place(packages)  # noqa: SLF001
    links = [
        metadata._follow(str(Path(metadata.location(path)).parent / file.link), files)[-1]  # noqa: SLF001
        for package in packages
        for path, file in package.files.items()
        if file.is_link and metadata._is_relied_on(metadata.location(path), file, package)  # noqa: SLF001
    ]
    twice = sum(len(package.files) - len(set(map(metadata.location, package.files))) for package in packages)
    return len(links), links.count(""), twice


def try_examples() -> None:
    """Make sure that this finds something if there is something."""
    program = File(0o100755)
    before = [Package("a", "1", "1", files={"/usr/bin/a": program})]
    other = SimpleNamespace(files=[(None, "/lib/", "b")])
    examples = [("../lib/b", [], 1), ("../lib/b", [other], 0), ("../bin/a", [other], 1), ("../lib/c/../b", [other], 1)]
    for link, others, expected in examples:
        after = [Package("a", "2", "1", files={"/usr/bin/a": File(0o120777, link=link)})]
        found, _ = compare_links(before, after, others)
        if len(found) != expected or count(after)[1:] != (int(link == "../bin/a"), 0):
            raise ValueError(f"the example with {link} led to {found} and {count(after)}")
    both = [Package("a", "2", "1", files={"/usr/bin/a": program, "/usr/sbin/a": File(0o120777, link="../bin/a")})]
    if compare_links(before, both, [])[0] or count(both) != (1, 0, 1):
        raise ValueError(f"the example with two directories led to {count(both)}")
    print("5 examples are right", flush=True)


def read(update: list[Any]) -> tuple[list[Any], list[Any]]:
    """Read the packages of both builds."""
    before, after = (
        [rpms.read(DATA / "packages" / f"{key}.rpm", repository) for repository, key, *_ in side]
        for side in update[3:5]
    )
    return before, after


def look(update: list[Any]) -> tuple[tuple[int, int, int], bool, str]:
    """Count the links in an update, and tell whether it is worth asking other packages."""
    try:
        before, after = read(update)
        return count(after), any(compare_links(before, after, None)), ""
    except Exception as error:  # noqa: BLE001 - The summary says that this did not finish.
        return (0, 0, 0), False, f"{update[0]} {update[2]}: {error!r}"[:300]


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
    links, circles, twice = (sum(row[0][part] for row in rows) for part in range(3))
    numbers = {
        "updates": len(updates),
        "links that others can rely on": links,
        "links in a circle, new or old": circles,
        "files in two directories that are the same one": twice,
        "updates with links that lead out of their packages": len(open_ones),
        "places that other packages were asked for": places,
        "links that lead nowhere now": len(hits),
        "links that lead in a circle now": sum(hit["leads"] == "in a circle" for hit in hits),
    }
    answer = {"numbers": numbers, "hits": hits, "problems": [row[2] for row in rows if row[2]]}
    Path(sys.argv[1]).write_text(json.dumps(answer, indent=1), encoding="utf-8")
    print(numbers, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
