# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
# ruff: noqa: INP001 - This is started directly and not part of a package.
"""Does the metadata check follow all published links to the same place as the system?

DATA: metadata

The check removes "dir/.." from the text of a link before it looks whether dir is a link itself. The system follows dir
first. This compares both for every link in the packages of all published version updates for x86_64, old and new.
"""

from __future__ import annotations

import concurrent.futures
import itertools
import json
import multiprocessing
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, "/tests")
sys.path.insert(0, "/code")

import metadata  # pyright: ignore[reportMissingImports] - It is in the image.
from packages import File, Package  # pyright: ignore[reportMissingImports] - The same applies to these.

DATA = Path("/data")
TOP = {"/bin", "/sbin", "/lib", "/lib64"}


def follow_like_the_system(place: str, files: dict[str, Any]) -> str:
    """Follow the link at a place, one part of the path after the other. Return nothing if it leads in a circle."""
    done: list[str] = []
    todo, links = place.split("/"), 0
    while todo:
        part = todo.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            done = done[:-1]
            continue
        here = metadata.location("/" + "/".join([*done, part]))
        here = f"/usr{here}" if here in TOP else here
        file = files.get(here)
        if file and file.is_link and not file.ghost:
            links += 1
            if links > metadata.MAX_LINKS:
                return ""
            todo = file.link.split("/") + todo
            done = [] if file.link.startswith("/") else here.split("/")[1:-1]
            continue
        done = here.split("/")[1:]
    return "/" + "/".join(done)


def is_mixed(link: str) -> bool:
    """Tell whether a link goes up again after it went into a directory."""
    parts = [part for part in link.split("/") if part not in ("", ".")]
    return any(part == ".." and before != ".." for before, part in itertools.pairwise(parts))


def only_directory(place: str, link: str, files: dict[str, Any]) -> str:
    """Tell what a link leads to that only works with a directory, because it ends with a slash or a dot."""
    if not link.endswith(("/", "/.")):
        return ""
    end = follow_like_the_system(place, files)
    if end in files:
        return "directory" if files[end].is_directory else "file"
    return "directory" if any(path.startswith(f"{end}/") for path in files) else "elsewhere"


def compare(packages: list[Any]) -> tuple[int, list[dict[str, str]], list[dict[str, str]]]:
    """Count the links, and list those that go up again, and those that the check follows to another place."""
    files = metadata._by_place(packages)  # noqa: SLF001 - This is about exactly what the check does.
    # The first version of the check had another function for this.
    end_of = getattr(metadata, "_end_of", None) or (lambda place, files: metadata._follow(place, files)[-1])  # noqa: SLF001
    number, mixed, hits = 0, [], []
    for place, file in files.items():
        if not file.is_link or file.ghost:
            continue
        number += 1
        if is_mixed(file.link):
            mixed.append({"place": place, "link": file.link})
        if kind := only_directory(place, file.link, files):
            mixed.append({"place": place, "link": file.link, "slash": kind})
        ours, real = end_of(place, files), follow_like_the_system(place, files)
        if ours != real:
            hits.append({"place": place, "link": file.link, "check": ours, "system": real})
    return number, mixed, hits


def try_examples() -> None:
    """Make sure that this finds such a link, and follows it to the right place."""
    plain = File(0o100755)
    ends = {"../lib/dir/../b": "/usr/lib/other/b", "../lib/b": "/usr/lib/b", "a": ""}
    ends["../lib/dir/b"] = "/usr/lib/other/sub/b"
    for link, end in ends.items():
        files = {"/usr/bin/a": File(0o120777, link=link), "/usr/lib/dir": File(0o120777, link="other/sub")}
        files |= {"/usr/lib/b": plain, "/usr/lib/other/sub/b": plain}
        number, mixed, _ = compare([Package("a", "1", "1", files=files)])
        real = follow_like_the_system("/usr/bin/a", files)
        if (number, len(mixed), real) != (2, int("/dir/.." in link), end):
            raise ValueError(f"the example with {link} led to {number}, {mixed}, {real}")
    files = {"/usr/lib/file": plain, "/usr/lib/dir/file": plain}
    kinds = {"../lib/file/": "file", "../lib/dir/": "directory", "../lib/dir/.": "directory", "/etc/a/": "elsewhere"}
    for link, kind in {**kinds, "../lib/file": ""}.items():
        found = only_directory("/usr/bin/a", link, files | {"/usr/bin/a": File(0o120777, link=link)})
        if found != kind:
            raise ValueError(f"the example with {link} led to {found}")
    print("9 examples are right", flush=True)


def look(update: list[Any]) -> tuple[int, list[dict[str, str]], list[dict[str, str]], str]:
    """Compare all links in both builds of an update."""
    import rpms  # noqa: PLC0415 # pyright: ignore[reportMissingImports] - The examples do not need it.

    try:
        number, mixed, hits = 0, [], []
        for side, source in zip(update[3:5], update[1:3], strict=True):
            packages = [rpms.read(DATA / "packages" / f"{key}.rpm", repository) for repository, key, *_ in side]
            more, more_mixed, found = compare(packages)
            number += more
            mixed += [{"build": str(source)} | link for link in more_mixed]
            hits += [{"build": str(source)} | hit for hit in found]
    except Exception as error:  # noqa: BLE001 - The summary says that this did not finish.
        return 0, [], [], f"{update[0]} {update[2]}: {error!r}"[:300]
    return number, mixed, hits, ""


def main() -> int:
    """Look at all updates and write the answer."""
    try_examples()
    updates = json.loads((DATA / "updates.json").read_text(encoding="utf-8"))
    with concurrent.futures.ProcessPoolExecutor(os.cpu_count(), multiprocessing.get_context("fork")) as pool:
        rows = list(pool.map(look, updates, chunksize=8))
    hits = [hit for row in rows for hit in row[2]]
    numbers = {
        "updates": len(updates),
        "links in both builds of all updates": sum(row[0] for row in rows),
        "links with .. behind a name": sum("slash" not in link for row in rows for link in row[1]),
        "links with a slash or a dot at the end": sum("slash" in link for row in rows for link in row[1]),
        "of these, to a normal file": sum(link.get("slash") == "file" for row in rows for link in row[1]),
        "links that the check follows to another place than the system": len(hits),
    }
    answer = {"numbers": numbers, "hits": hits, "problems": [row[3] for row in rows if row[3]]}
    answer["links with .. behind a name or a slash at the end"] = [link for row in rows for link in row[1]]
    Path(sys.argv[1]).write_text(json.dumps(answer, indent=1), encoding="utf-8")
    print(numbers, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
