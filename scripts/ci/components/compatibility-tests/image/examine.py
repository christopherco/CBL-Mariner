# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Run the header check or the metadata check of one commit on all published version updates.

examine.py headers|metadata OUTPUT

This runs in the image, with the code of the commit in /code and what collect.py stored in /data.
OUTPUT gets one line of JSON for each update. Differences that the rules only list are left out.
"""

from __future__ import annotations

import concurrent.futures
import gzip
import json
import multiprocessing
import os
import sys
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, "/code")

import headers  # pyright: ignore[reportMissingImports] - It is in the image.
import libraries  # pyright: ignore[reportMissingImports] - The same applies to these.
import metadata  # pyright: ignore[reportMissingImports]
import repositories  # pyright: ignore[reportMissingImports]
import rpms  # pyright: ignore[reportMissingImports]
from packages import Package  # pyright: ignore[reportMissingImports]
from rules import KINDS, LISTED  # pyright: ignore[reportMissingImports]

if TYPE_CHECKING:
    from collections.abc import Iterable

DATA = Path("/data")


class World:
    """What the solver would say, as far as the packages of the same build are concerned."""

    def __init__(self, obsoletes: dict[str, list[str]], packages: dict[str, Any]) -> None:
        """Remember the new packages."""
        self.obsoletes = obsoletes
        self.packages = packages

    def _available(self, package: Any) -> dict[str, Any]:  # noqa: ANN401 - It is a class of the tested code.
        """List the new packages in repositories that a system has enabled if it uses the one of a published package."""
        enabled = repositories.ENABLED[package.repository]
        return {name: other for name, other in self.packages.items() if other.repository in enabled}

    def heirs(self, package: Any) -> list[str]:  # noqa: ANN401 - The same applies here.
        """List what takes the place of a published package."""
        available = self._available(package)
        if package.name in available:
            return [package.name]
        return sorted(name for name in available if package.name in self.obsoletes.get(name, ()))

    def brings(self, package: Any) -> set[str]:  # noqa: ANN401 - The same applies here.
        """List everything that an update installs because of a published package."""
        found: set[str] = set()
        available = self._available(package)
        waiting = self.heirs(package)
        while waiting:
            name = waiting.pop()
            if name not in found:
                found.add(name)
                wanted = available[name].requires
                waiting += [o.name for o in available.values() if o.name in wanted or o.provides & wanted]
        return found


def entries(changes: Iterable[Any]) -> dict[str, list[list[str]]]:
    """Sort what a check says by package."""
    result: dict[str, list[list[str]]] = {}
    for change in changes:
        if (level := KINDS[change.kind].level) != LISTED:
            result.setdefault(change.package, []).append([level, change.kind, change.item, change.detail])
    return {package: sorted(found) for package, found in result.items()}


def read_build(source: str) -> dict[str, tuple[Any, dict[str, str | None]]]:
    """Read the packages of a build, each with what the tested code takes for headers."""
    with gzip.open(DATA / "builds" / f"{source}.json.gz", "rt", encoding="utf-8") as stream:
        content = json.load(stream)
    result = {}
    for name, entry in content.items():
        package = Package(name, entry["version"], entry["release"], source=source)
        texts = {path: text for path, text in entry["texts"].items() if libraries.is_header(package, path)}
        result[name] = package, texts
    return result


def compare_headers(update: list[Any]) -> dict[str, Any] | None:
    """Compare the headers of all packages that both builds have. Only this looks at functions and variables.

    A package that lost all of them counts too. If the whole package is gone, another check says so.
    """
    before, after = map(read_build, update[1:3])
    before = {name: entry for name, entry in before.items() if entry[1]}
    if not before:
        return None
    result = {}
    for name in sorted(before.keys() & after.keys()):
        (old, old_texts), (new, new_texts) = before[name], after[name]
        result |= entries(headers.compare((old, new), old_texts, new_texts, lambda _: False))
    return result


def compare_metadata(update: list[Any]) -> dict[str, Any]:
    """Compare the metadata of all packages."""
    before, after = (
        [rpms.read(DATA / "packages" / f"{key}.rpm", repository) for repository, key, *_ in side]
        for side in update[3:5]
    )
    world = World({name: obsoletes for _, _, name, obsoletes, _ in update[4]}, {p.name: p for p in after})
    return entries(metadata.compare(before, after, rpms.is_newer, world))


CHECKS = {"headers": compare_headers, "metadata": compare_metadata}


def examine(part: str, update: list[Any]) -> dict[str, Any] | None:
    """Examine one update. A failure must not stop the others."""
    row = {
        "update": [
            update[0],
            *(source.removesuffix(".src.rpm").removeprefix(f"{update[0]}-") for source in update[1:3]),
        ]
    }
    try:
        packages = CHECKS[part](update)
    except Exception as error:  # noqa: BLE001 - The summary says that this did not finish.
        traceback.print_exc()
        return row | {"error": repr(error)[:300]}
    return None if packages is None else row | {"packages": packages}


def main() -> int:
    """Examine all updates in parallel."""
    part, output = sys.argv[1], Path(sys.argv[2])
    updates = json.loads((DATA / "updates.json").read_text(encoding="utf-8"))
    context = multiprocessing.get_context("fork")
    with concurrent.futures.ProcessPoolExecutor(os.cpu_count(), context) as pool, output.open("w") as stream:
        futures = [pool.submit(examine, part, update) for update in updates]
        for future in concurrent.futures.as_completed(futures):
            if row := future.result():
                print(json.dumps(row), file=stream, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
