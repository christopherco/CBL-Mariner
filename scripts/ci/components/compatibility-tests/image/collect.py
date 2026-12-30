# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Collect the headers or the metadata of all published version updates on x86_64.

collect.py headers|metadata

This runs in the image, with the code of a fixed commit in /code. What an earlier run collected is
in /data. Only what is missing there gets downloaded:

updates.json     the updates to examine
builds/          for the headers: all of a build, by the name of its source package. A package without any is
                 there too, because it can have lost them
packages/        for the metadata: the start of each package, by its checksum
collected.json   how much is new, and what could not be downloaded
"""

from __future__ import annotations

import concurrent.futures
import functools
import gzip
import itertools
import json
import re
import sys
import tempfile
import threading
import time
import traceback
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.insert(0, "/code")

import repositories  # pyright: ignore[reportMissingImports] - It is in the image.
import rpm  # pyright: ignore[reportMissingImports] - The same applies to these.
import rpms  # pyright: ignore[reportMissingImports]
from packages import Package, component_of  # pyright: ignore[reportMissingImports]

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    Builds = dict[str, dict[str, list[tuple[str, Any]]]]

DATA = Path("/data")
ARCH = "x86_64"
# Everything that the check could take for a header. This is written down here again, because the data must not
# depend on the code that collects it.
INCLUDES = "/usr/include/"
OTHER_HEADER = re.compile(r"^/usr/lib(64)?/.*\.(h|hh|hpp|hxx)$")
# How many seconds to wait before each new try. Several downloads that fail at the same time wait together.
PAUSES = (60, 60, 300, 600)
GIVEN_UP = threading.Event()
BATCH = 48
MAGIC = b"\xed\xab\xee\xdb"


def patiently[T](action: Callable[[], T]) -> T:
    """Try something again if it fails, because the server with the packages can be down for a while.

    Once that did not help, nothing else waits for it any more.
    """
    for pause in PAUSES:
        if GIVEN_UP.is_set():
            break
        # The code gives up for good once it has used up its own pauses.
        repositories.PAUSES[:] = [10, 60, 240]
        try:
            return action()
        except Exception as error:  # noqa: BLE001 - The last try does not catch anything.
            print(f"Trying again in {pause} seconds: {error!r}"[:500], flush=True)
            time.sleep(pause)
    try:
        return action()
    except Exception:
        GIVEN_UP.set()
        raise


def label(source: str) -> tuple[str, ...]:
    """Return the version and the release of a source package."""
    return tuple(source.removesuffix(".src.rpm").rsplit("-", 2)[1:])


def is_header(package: str, path: str) -> bool:
    """Tell whether any version of the check could take this file for a header."""
    is_devel = Package(package, "", "").is_devel
    return path.startswith(INCLUDES) or bool(is_devel and OTHER_HEADER.search(path))


def published(*, headers: bool) -> tuple[Builds, set[str]]:
    """List the packages of all builds that were ever published, by component and source package.

    If asked for headers, also return the checksums of the packages that have some.
    """
    builds: Builds = defaultdict(lambda: defaultdict(list))
    found = set()
    for name in ("base", "builddeps"):
        with tempfile.TemporaryDirectory() as cache:
            load = functools.partial(repositories.load, name, f"{name}/{ARCH}", Path(cache), None, files=headers)
            packages = patiently(load).packages
        for package in packages:
            if not package.rpm_sourcerpm:
                continue  # Nobody knows what it is an update of.
            if headers:
                paths = (f"{entry[1]}{entry[2]}" for entry in package.files if entry[0] not in {"dir", "ghost"})
                if any(is_header(package.name, path) for path in paths):
                    found.add(package.pkgId)
                # The file lists of everything need a lot of memory.
                package.files = []
            builds[component_of(package.rpm_sourcerpm)][package.rpm_sourcerpm].append((name, package))
    return builds, found


def version_updates(builds: Builds) -> list[tuple[str, str, str]]:
    """List the component and both source packages of all updates that changed the version."""
    result = []
    for component, by_source in sorted(builds.items()):
        # The name of a source package has no epoch, but that decides first. The highest one counts, as in the check.
        labels = {
            source: (str(max(int(package.epoch or 0) for _, package in packages)), *label(source))
            for source, packages in by_source.items()
        }
        in_order = functools.cmp_to_key(rpm.labelCompare)
        ordered = [source for source, _ in sorted(labels.items(), key=lambda entry: in_order(entry[1]))]
        result += [(component, a, b) for a, b in itertools.pairwise(ordered) if label(a)[0] != label(b)[0]]
    return result


def read_headers(package: Any, work: Path) -> dict[str, Any]:  # noqa: ANN401 - It is from a native module.
    """Download a package and read its headers. A link has no text."""
    path = repositories.download_packages([package], work)[0]
    data = rpms.read(path)
    target = work / "unpacked"
    rpms.unpack(path, target, lambda name: is_header(data.name, name), programs=False)
    names = [name for name, entry in data.files.items() if not (entry.is_directory or entry.ghost)]
    files = {name: target / name.lstrip("/") for name in names if is_header(data.name, name)}
    texts = {n: f.read_text("utf-8", errors="replace") if f.is_file() else None for n, f in files.items()}
    return {"version": data.version, "release": data.release, "texts": texts}


def header_updates(builds: Builds, with_headers: set[str]) -> list[tuple[str, str, str]]:
    """List the updates of builds with headers. The new build can have lost all of them."""
    return [
        (component, old, new)
        for component, old, new in version_updates(builds)
        if any(package.pkgId in with_headers for _, package in builds[component][old])
    ]


def collect_build(source: str, packages: Iterable[Any], with_headers: set[str]) -> None:
    """Store the headers of a build, and which of its packages have none."""
    result = {}
    for package in packages:
        if package.pkgId not in with_headers:
            result[package.name] = {"version": package.version, "release": package.release, "texts": {}}
            continue

        def read(package: Any = package) -> dict[str, Any]:  # noqa: ANN401 - It is from a native module.
            with tempfile.TemporaryDirectory() as work:
                return read_headers(package, Path(work))

        result[package.name] = patiently(read)
    target = DATA / "builds" / f"{source}.json.gz"
    part = target.with_suffix(".part")
    with gzip.open(part, "wt", encoding="utf-8", compresslevel=6) as stream:
        json.dump(result, stream)
    part.rename(target)


def collect_headers() -> dict[str, Any]:
    """Store the headers of all builds that are part of an update."""
    (DATA / "builds").mkdir(exist_ok=True)
    builds, with_headers = published(headers=True)
    updates = header_updates(builds, with_headers)
    wanted = {source: builds[component][source] for component, *sources in updates for source in sources}
    missing = [source for source in sorted(wanted) if not (DATA / "builds" / f"{source}.json.gz").exists()]
    print(f"{len(updates)} updates, {len(wanted)} builds, {len(missing)} to download", flush=True)
    problems = []
    with concurrent.futures.ThreadPoolExecutor(8) as executor:
        futures = {
            executor.submit(collect_build, source, [package for _, package in wanted[source]], with_headers): source
            for source in missing
        }
        for future in concurrent.futures.as_completed(futures):
            if error := future.exception():
                traceback.print_exception(error)
                problems.append(f"The headers of {futures[future]} could not be collected: {error}"[:300])
    (DATA / "updates.json").write_text(json.dumps(updates), encoding="utf-8")
    return {"updates": len(updates), "new": len(missing) - len(problems), "problems": sorted(problems)}


def is_package(path: Path) -> bool:
    """Tell whether a file starts like a package."""
    with path.open("rb") as stream:
        return stream.read(len(MAGIC)) == MAGIC


def collect_metadata() -> dict[str, Any]:
    """Store the start of all packages that are part of an update. The kernel has too many to compare."""
    (DATA / "packages").mkdir(exist_ok=True)
    builds, _ = published(headers=False)
    builds.pop("kernel", None)
    updates, wanted = [], {}
    for component, old, new in version_updates(builds):
        sides = []
        for source in (old, new):
            packages = builds[component][source]
            wanted |= {package.pkgId: package for _, package in packages}
            names = [
                [repository, p.pkgId, p.name, [o[0] for o in p.obsoletes], [r[0] for r in p.requires]]
                for repository, p in packages
            ]
            sides.append(names)
        updates.append([component, old, new, *sides])
    missing = [p for key, p in sorted(wanted.items()) if not (DATA / "packages" / f"{key}.rpm").exists()]
    print(f"{len(updates)} updates, {len(wanted)} packages, {len(missing)} to download", flush=True)
    problems = []
    for start in range(0, len(missing), BATCH):
        batch = {DATA / "packages" / f"{package.pkgId}.part": package for package in missing[start : start + BATCH]}
        files = [
            (f"{p.location_base}/{repositories.quote(p.location_href)}", path, p.rpm_header_end)
            for path, p in batch.items()
        ]
        try:
            patiently(functools.partial(repositories.download, files, is_package))
        except Exception as error:  # noqa: BLE001 - The others may still work.
            traceback.print_exc()
            problems.append(f"The metadata of {len(batch)} packages could not be downloaded: {error}"[:300])
            for path in batch:
                path.unlink(missing_ok=True)
            # The server is down. Waiting as long for each batch would take days.
            break
        for path in batch:
            path.rename(path.with_suffix(".rpm"))
    (DATA / "updates.json").write_text(json.dumps(updates), encoding="utf-8")
    return {"updates": len(updates), "new": len(missing), "problems": problems}


def main() -> int:
    """Collect one kind of data."""
    result = {"headers": collect_headers, "metadata": collect_metadata}[sys.argv[1]]()
    if not result["updates"]:
        raise ValueError("there is no update at all, so something is wrong with the list of packages")
    (DATA / "collected.json").write_text(json.dumps(result), encoding="utf-8")
    print(result, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
