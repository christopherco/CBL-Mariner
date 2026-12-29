# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
# ruff: noqa: INP001 - This is started directly and not part of a package.
"""Which links for the linker lead to /lib or /lib64, and where do the packages say that the library is?

DATA: metadata

This looks at the newest build of all x86_64 packages with a name for the linker, and at all packages
of published version updates. Only the start of the former is downloaded.
"""

from __future__ import annotations

import concurrent.futures
import json
import multiprocessing
import os
import re
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, "/tests")
sys.path.insert(0, "/code")

import repositories  # pyright: ignore[reportMissingImports] - It is in the image.
import rpms  # pyright: ignore[reportMissingImports] - The same applies to these.
from collect import BATCH, is_package, patiently  # pyright: ignore[reportMissingImports]
from packages import File, Package  # pyright: ignore[reportMissingImports]

DATA = Path("/data")
LINKER_NAME = re.compile(r"/lib(64)?/.*\.so$")
OLD_PLACE = re.compile(r"/lib(64)?/")
CHUNK = 200


def links_of(package: Any) -> tuple[int, list[dict[str, str]]]:  # noqa: ANN401 - It is a class in the image.
    """Count the links for the linker in a package, and list those that lead to /lib or /lib64."""
    links = {name: entry.link for name, entry in package.files.items() if entry.is_link and LINKER_NAME.search(name)}
    names = {"package": package.name, "version": package.evr, "source": package.source}
    found = []
    for name, link in sorted(links.items()):
        target = os.path.normpath(Path(name).parent / link)
        if OLD_PLACE.match(target):
            found.append(names | {"link": name, "target": link, "leads_to": target})
    return len(links), found


def try_examples() -> None:
    """Make sure that this finds something if there is something."""
    cases = [
        ("/usr/lib64/liba.so", "liba.so.1", False),
        ("/usr/lib64/liba.so", "/usr/lib64/liba.so.1", False),
        ("/usr/lib64/liba.so", "../../lib64/liba.so.1", True),
        ("/usr/lib64/liba.so", "/lib64/liba.so.1", True),
        ("/usr/lib64/liba.so", "/lib/liba.so.1", True),
        ("/usr/lib64/a/liba.so", "../../../lib64/liba.so.1", True),
        ("/usr/lib64/a/liba.so", "../../lib64/liba.so.1", False),
        ("/lib64/liba.so", "liba.so.1", True),
    ]
    for name, link, expected in cases:
        number, found = links_of(Package("a-devel", "1", "1", files={name: File(0o120777, link=link)}))
        if number != 1 or bool(found) != expected:
            raise ValueError(f"the example {name} -> {link} led to {found}")
    print(f"{len(cases)} examples are right", flush=True)


def read(paths: list[Path]) -> tuple[int, list[dict[str, str]], list[str]]:
    """Look at some packages."""
    total, found, problems = 0, [], []
    for path in paths:
        try:
            number, hits = links_of(rpms.read(path))
        except Exception as error:  # noqa: BLE001 - The summary says that this did not finish.
            problems.append(f"{path.name}: {error!r}"[:300])
            continue
        total += number
        found += hits
    return total, found, problems


def published() -> list[list[Any]]:
    """List all packages of each repository, with their files."""
    result = []
    for name in repositories.REPOSITORIES:
        with tempfile.TemporaryDirectory() as cache:

            def load(name: str = name, cache: str = cache) -> Any:  # noqa: ANN401 - It is a class in the image.
                return repositories.load(name, f"{name}/x86_64", Path(cache), None, files=True)

            result.append(patiently(load).packages)
    return result


def owners(packages: list[Any], names: set[str]) -> dict[str, list[tuple[str, str, str]]]:
    """Find all packages with files of these names. Return their sources, their names and the paths."""
    result = defaultdict(list)
    for package in packages:
        for entry in package.files:
            if entry[2] in names:
                result[entry[2]].append((package.rpm_sourcerpm, package.name, f"{entry[1]}{entry[2]}"))
    return result


def main() -> int:
    """Look at all packages and write the answer."""
    try_examples()
    channels = published()
    packages = [package for channel in channels for package in channel]
    latest = {package.pkgId: package for channel in channels for package in repositories.newest(channel)}
    newest = [p for p in latest.values() if any(LINKER_NAME.search(f"{f[1]}{f[2]}") for f in p.files)]
    print(f"{len(newest)} newest packages with a name for the linker", flush=True)
    with tempfile.TemporaryDirectory() as directory:
        paths = {p.pkgId: DATA / "packages" / f"{p.pkgId}.rpm" for p in newest}
        missing = [p for p in newest if not paths[p.pkgId].exists()]
        for start in range(0, len(missing), BATCH):
            files = []
            for package in missing[start : start + BATCH]:
                paths[package.pkgId] = Path(directory) / f"{package.pkgId}.rpm"
                url = f"{package.location_base}/{repositories.quote(package.location_href)}"
                files.append((url, paths[package.pkgId], package.rpm_header_end))
            patiently(lambda files=files: repositories.download(files, is_package))
        groups = {"newest": sorted(paths.values()), "updates": sorted((DATA / "packages").glob("*.rpm"))}
        numbers, problems, hits = {}, [], []
        with concurrent.futures.ProcessPoolExecutor(os.cpu_count(), multiprocessing.get_context("fork")) as pool:
            for group, files in groups.items():
                rows = list(pool.map(read, [files[start : start + CHUNK] for start in range(0, len(files), CHUNK)]))
                found = [hit for row in rows for hit in row[1]]
                numbers[f"{group}: packages"] = len(files)
                numbers[f"{group}: links for the linker"] = sum(row[0] for row in rows)
                numbers[f"{group}: links to /lib or /lib64"] = len(found)
                problems += [problem for row in rows for problem in row[2]]
                hits += [{"group": group} | hit for hit in found]
    places = owners(packages, {Path(hit["leads_to"]).name for hit in hits})
    for hit in hits:
        known = places[Path(hit["leads_to"]).name]
        own = [entry for entry in known if entry[0] == hit["source"]] or known
        hit["library_is_in"] = sorted({f"{name}: {path}" for _, name, path in own})
    names = sorted(package.name for package in newest)
    answer = {"numbers": numbers, "hits": hits, "problems": problems, "newest_packages": names}
    Path(sys.argv[1]).write_text(json.dumps(answer, indent=1), encoding="utf-8")
    print(numbers, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
