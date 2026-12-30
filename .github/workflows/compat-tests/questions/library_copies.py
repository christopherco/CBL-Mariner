# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
# ruff: noqa: INP001 - This is started directly and not part of a package.
"""Which libraries count as public only because others need their name, and are where the loader does not look?

DATA: metadata

This looks at the newest packages of all components in Base and Build Dependencies for x86_64. The metadata of the
repositories shows which components can have such a library. Only their packages are downloaded, and the functions of
the check decide about them. The data of the updates is not used for that.

It also lists all public libraries of these components. So the answers for two versions of the check show what each of
them judges differently.
"""

from __future__ import annotations

import concurrent.futures
import gc
import json
import multiprocessing
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, "/tests")
sys.path.insert(0, "/code")

import elf  # pyright: ignore[reportMissingImports] - It is in the image.
import inputs  # pyright: ignore[reportMissingImports] - The same applies to these.
import libraries  # pyright: ignore[reportMissingImports]
import repositories  # pyright: ignore[reportMissingImports]
import rpms  # pyright: ignore[reportMissingImports]
from collect import patiently  # pyright: ignore[reportMissingImports]
from packages import File, Package, component_of  # pyright: ignore[reportMissingImports]

ARCH = "x86_64"
OURS = ("base", "builddeps")
USUAL = {"/lib64", "/usr/lib64", "/lib", "/usr/lib"}
SHARED = re.compile(r"\.so(\.|$)")
# What decides whether a library is public: the library, links and scripts for the linker, headers and configuration.
INTERESTING = re.compile(r"\.so(\.|$)|\.pc$|\.ld$|^/usr/include/|^/etc/ld\.so\.conf\.d/")
VERSIONED = re.compile(r"(.*?\.so)((?:\.[^.]+)*)")

Row = dict[str, Any]
# For each component: its packages, the names that others need, and the packages with its debug information. Other
# processes inherit this, because such packages cannot be sent to them.
TASKS: dict[str, tuple[list[Any], set[str], list[Any]]] = {}


def paths_of(package: Any) -> list[str]:  # noqa: ANN401 - It is a class in the image.
    """List the files of a package."""
    return [f"{directory}{name}" for kind, directory, name in package.files if kind != "dir"]


def names_of(path: str) -> set[str]:
    """List the names that programs may load a file by: libfoo.so.1.2 can be libfoo.so.1.2, libfoo.so.1 or libfoo.so."""
    match = VERSIONED.fullmatch(Path(path).name)
    parts = match[2].split(".") if match else []
    return {f"{match[1]}{'.'.join(parts[:end])}" for end in range(1, len(parts) + 1)} if match else set()


def judge(side: Any, needed: set[str]) -> tuple[list[Row], list[str]]:  # noqa: ANN401 - The same applies here.
    """List the libraries of a component that this is about, given the names that others need, and all public ones."""

    def public(names: set[str]) -> set[tuple[str, str]]:
        surroundings = SimpleNamespace(users=lambda name: {"other": {""}} if name in names else {})
        return {(library.package, library.path) for library in libraries.public_libraries(side, surroundings)}

    linked, now = public(set()), public(needed)
    places = libraries._loader_places(side) | USUAL  # noqa: SLF001 - It is what the check uses.
    rows = []
    for library in side.libraries:
        key = library.package, library.path
        if library.name in needed and key not in linked and library.directory not in places:
            twins = [
                other.path
                for other in side.libraries
                if other.name == library.name and (other.directory in places or (other.package, other.path) in linked)
            ]
            row = {"package": library.package, "path": library.path, "name": library.name}
            row |= {"twins": sorted(twins), "is_public": key in now, "has_types": elf.has_types(library.file)}
            rows.append(row | {"build_id": library.elf.build_id})
    return rows, sorted(map(" ".join, now))


def try_examples() -> None:
    """Make sure that this finds something if there is something."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        paths = {
            "/usr/lib64/liba.so.1": "liba.so.1",
            "/usr/arm-linux/sys-root/usr/lib64/liba.so.1": "liba.so.1",
            "/usr/lib64/own/libb.so.1": "libb.so.1",
            "/usr/lib64/own/libc.so.1": "libc.so.1",
        }
        for path, name in paths.items():
            file = root / "a" / path.lstrip("/")
            file.parent.mkdir(parents=True, exist_ok=True)
            command = ["gcc", "-shared", "-nostdlib", f"-Wl,-soname,{name}", "-x", "c", "-", "-o", str(file)]
            subprocess.run(command, input="int a(void) { return 1; }", check=True, encoding="utf-8")
        side = libraries.Side([Package("a", "1", "1", files=dict.fromkeys(paths, File(0o100755)))], root)
        side.libraries = libraries.find_libraries(side)
        rows, public = judge(side, {"liba.so.1", "libb.so.1"})
    found = {row["path"]: bool(row["twins"]) for row in rows}
    expected = {"/usr/arm-linux/sys-root/usr/lib64/liba.so.1": True, "/usr/lib64/own/libb.so.1": False}
    if found != expected or names_of("/usr/lib64/libx.so.1.2") != {"libx.so", "libx.so.1", "libx.so.1.2"}:
        raise ValueError(f"the example led to {found}")
    # Whether the copy for a cross compiler is public depends on the version of the check.
    if {"a /usr/lib64/liba.so.1", "a /usr/lib64/own/libb.so.1"} - {*public} or "a /usr/lib64/own/libc.so.1" in public:
        raise ValueError(f"these libraries of the example are public: {public}")
    print("the examples are right", flush=True)


def load(name: str, path: str) -> list[Any]:
    """List all packages of a repository, with their files."""
    with tempfile.TemporaryDirectory() as cache:
        return patiently(lambda: repositories.load(name, path, Path(cache), None, files=True)).packages


def candidates(components: dict[str, list[Any]], users: dict[str, set[str]]) -> dict[str, set[str]]:
    """Find the components that can have such a library, with the names in them that other components need."""
    result = {}
    for component, packages in components.items():
        paths = [path for package in packages for path in paths_of(package) if SHARED.search(path)]
        usual = set().union(*(names_of(path) for path in paths if str(Path(path).parent) in USUAL))
        elsewhere = set().union(*(names_of(path) for path in paths if str(Path(path).parent) not in USUAL))
        # The name in a library can differ from the name of its file. RPM reads the former.
        provided = {name.partition("(")[0] for package in packages for name, *_ in package.provides if "(" in name}
        needed = {name for name in elsewhere | usual | provided if users.get(name, set()) - {component}}
        if needed & elsewhere or (needed & provided) - usual:
            result[component] = needed
    return result


def examine(component: str) -> tuple[list[Row], list[str]]:
    """Download the packages of a component and judge its libraries."""
    packages, needed, debug = TASKS[component]
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        paths = patiently(lambda: repositories.download_packages(packages, work / "packages"))
        data = inputs.Inputs(ARCH, [component], None, work, None)
        data.add_side("published", [rpms.read(path, "base") for path in paths], [])
        side = data.sides["published"]
        rows, public = judge(side, needed)
        wanted = {row["build_id"] for row in rows if row["build_id"] and not row["has_types"]}
        links = {str(elf.debug_file(Path("/"), build_id)) for build_id in wanted}
        found = [p for p in debug if any(path in links or "/.dwz/" in path for path in paths_of(p))] if links else []
        if found:
            files = patiently(lambda: repositories.download_packages(found, work / "debug-packages"))
            rpms.unpack_debug(files, side.debug, wanted)
        for row in rows:
            if build_id := row.pop("build_id"):
                row["has_types"] |= elf.has_types(elf.debug_file(side.debug, build_id))
        return [{"component": component, **row} for row in rows], public


def main() -> int:
    """Look at all components and write the answer."""
    try_examples()
    everything = [package for name in repositories.REPOSITORIES for package in load(name, f"{name}/{ARCH}")]
    components: dict[str, list[Any]] = defaultdict(list)
    users: dict[str, set[str]] = defaultdict(set)
    urls = tuple(f"{repositories.SERVER}/{name}/" for name in OURS)
    for package in repositories.newest(everything):
        component = component_of(package.rpm_sourcerpm)
        if package.location_base.startswith(urls):
            components[component].append(package)
        for name, *_ in package.requires:
            if "(" in name:
                users[name.partition("(")[0]].add(component)
    known = candidates(components, users)
    print(f"{len(components)} components, {len(known)} of them can have such a library", flush=True)
    debug: dict[str, list[Any]] = defaultdict(list)
    for name in OURS:
        for package in load(name, f"{name}/debuginfo/{ARCH}"):
            debug[package.rpm_sourcerpm].append(package)
    for component, needed in sorted(known.items()):
        packages = [p for p in components[component] if any(map(INTERESTING.search, paths_of(p)))]
        sources = {package.rpm_sourcerpm for package in packages}
        TASKS[component] = packages, needed, [package for source in sources for package in debug[source]]
    number = len(components)
    del everything, components, debug, users
    gc.collect()
    rows, problems, public = [], [], {}
    context = multiprocessing.get_context("fork")
    with concurrent.futures.ProcessPoolExecutor(os.cpu_count(), context, max_tasks_per_child=None) as pool:
        futures = {pool.submit(examine, component): component for component in TASKS}
        for future in concurrent.futures.as_completed(futures):
            try:
                found, public[futures[future]] = future.result()
            except Exception as error:  # noqa: BLE001 - The summary says that this did not finish.
                problems.append(f"{futures[future]}: {error!r}"[:300])
                continue
            rows += found
            print(f"{futures[future]}: {len(found)}", flush=True)
    twins, alone = ([row for row in rows if bool(row["twins"]) is has_twins] for has_twins in (True, False))
    numbers = {
        "components": number,
        "components that can have such a library": len(known),
        "such libraries": len(rows),
        "with a twin in a usual place": len(twins),
        "with a twin, and public": sum(row["is_public"] for row in twins),
        "with a twin, and without debug information": sum(not row["has_types"] for row in twins),
        "without a twin": len(alone),
        "without a twin, and public": sum(row["is_public"] for row in alone),
        "without a twin, and without debug information": sum(not row["has_types"] for row in alone),
    }
    hits = sorted(rows, key=lambda row: (not row["twins"], row["has_types"], row["component"], row["path"]))
    numbers["public libraries in these components"] = sum(map(len, public.values()))
    answer = {"numbers": numbers, "hits": hits, "problems": sorted(problems), "public": dict(sorted(public.items()))}
    Path(sys.argv[1]).write_text(json.dumps(answer, indent=1), encoding="utf-8")
    print(numbers, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
