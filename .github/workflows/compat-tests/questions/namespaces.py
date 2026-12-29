# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
# ruff: noqa: INP001 - This is started directly and not part of a package.
"""Which C functions are in another namespace after a published version update?

DATA: headers

A function has C linkage if the tested code says so, also because of a macro such as G_BEGIN_DECLS.
If a macro of another package is around it, nobody knows, and it counts as "maybe C".

A 0 can also mean that this does not work on real headers. So there are two controls. One puts a
real header of each update into a namespace and counts whether that is found. The other one lists all names
of functions with other namespaces than before, in a simpler way that looks at each header alone.
"""

from __future__ import annotations

import concurrent.futures
import json
import multiprocessing
import os
import sys
import traceback
from collections import defaultdict
from pathlib import Path
from typing import Any, NamedTuple

sys.path.insert(0, "/tests")
sys.path.insert(0, "/code")

import declarations  # pyright: ignore[reportMissingImports] - It is in the image.
import headers  # pyright: ignore[reportMissingImports] - The same applies to these.
from metadata import normalizer  # pyright: ignore[reportMissingImports]
from packages import Package  # pyright: ignore[reportMissingImports]

DATA = Path("/data")
Build = dict[str, tuple[Any, dict[str, str | None]]]


class Function(NamedTuple):
    """One declaration of a function that C++ programs see."""

    name: str
    namespace: str
    plain: str  # The namespace without the version of the package.
    path: str
    header: str  # The path without that version.
    linkage: str


def functions(package: Any, texts: dict[str, str | None]) -> list[Function]:  # noqa: ANN401 - It is in the image.
    """List the functions in the headers of a package."""
    side = headers._read(texts, normalizer(package))  # noqa: SLF001 - It has to see what the check sees.
    result = []
    for entry in side.everything:
        if entry.item.linkage is None:
            continue
        words = headers._reach(entry.item.linkage, side.words)  # noqa: SLF001 - The same applies here.
        is_open = any(map(declarations.MACRO.fullmatch, words))
        linkage = "C" if headers._is_c(words) else "maybe C" if is_open else "C++"  # noqa: SLF001 - And here.
        item = entry.item
        result.append(Function(item.name, item.namespace, entry.key[1], item.header, entry.header, linkage))
    return result


def moves(before: Build, after: Build) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """List the functions that are in another namespace in the new build, and count all old ones by linkage."""
    new = {name: functions(*entry) for name, entry in after.items()}
    here: dict[tuple[str, str], list[Function]] = defaultdict(list)
    anywhere: dict[str, list[Function]] = defaultdict(list)
    for name, found in new.items():
        for function in found:
            here[name, function.name].append(function)
            anywhere[function.name].append(function)
    hits, counts = {}, defaultdict(int)
    for name, entry in before.items():
        old = functions(*entry)
        spaces = defaultdict(set)
        for function in old:
            spaces[function.name].add(function.namespace)
        for function in dict.fromkeys(old):
            counts[function.linkage] += 1
            others = here.get((name, function.name)) or anywhere.get(function.name, [])
            near = [other for other in others if other.header == function.header] or others
            now = {other.namespace for other in near}
            if not near or function.namespace in now:
                continue
            is_new = bool(now - spaces[function.name])
            # That one of several C++ functions with the same name is gone is no move.
            if not is_new and function.linkage != "C":
                continue
            hits[name, function] = {
                "package": name,
                "header": function.path,
                "function": function.name,
                "from_namespace": function.namespace,
                "to_namespaces": sorted(now),
                "linkage": function.linkage,
                "new_linkage": sorted({other.linkage for other in near}),
                "only_the_version_differs": function.plain in {other.plain for other in near},
                "had_the_new_one_before": not is_new,
                "old_one_is_elsewhere": function.namespace in {other.namespace for other in others},
            }
    return list(hits.values()), dict(counts)


def plant(after: Build, before: Build) -> tuple[Build, set[tuple[str, str]]]:
    """Put a header into a namespace that has C functions in both builds. Return their names too."""
    for name in sorted(before.keys() & after.keys()):
        old = {(f.path, f.name) for f in functions(*before[name]) if f.linkage == "C"}
        package, texts = after[name]
        found = [f for f in functions(package, texts) if f.linkage == "C" and (f.path, f.name) in old]
        # A function that is in another header too did not move for sure.
        places = defaultdict(set)
        for function in found:
            places[function.name].add(function.path)
        for path in sorted({f.path for f in found}):
            moved = {(name, f.name) for f in found if f.path == path and places[f.name] == {path}}
            if moved:
                text = f"namespace planted {{\n{texts[path]}\n}}\n"
                return after | {name: (package, texts | {path: text})}, moved
    return after, set()


def simple(before: Build, after: Build) -> list[dict[str, Any]]:
    """List functions with other namespaces than before in the same header."""

    def spaces(text: str, path: str) -> dict[str, set[str]]:
        result = defaultdict(set)
        for item in declarations.parse(text, path):
            if item.kind == "other" and item.name and item.linkage is not None:
                result[item.name].add(item.namespace)
        return result

    result = []
    for name in sorted(before.keys() & after.keys()):
        old, new = before[name][1], after[name][1]
        for path in sorted(old.keys() & new.keys()):
            if old[path] == new[path] or not old[path] or not new[path] or "namespace" not in old[path] + new[path]:
                continue
            a, b = spaces(old[path], path), spaces(new[path], path)
            result += [
                {"package": name, "header": path, "function": f, "before": sorted(a[f]), "after": sorted(b[f])}
                for f in sorted(a.keys() & b.keys())
                if a[f] != b[f]
            ]
    return result


def try_examples() -> None:
    """Make sure that this finds something if there is something."""

    def build(version: str, text: str) -> Build:
        return {
            "a-devel": (Package("a-devel", version, "1", source=f"a-{version}-1.src.rpm"), {"/usr/include/a.h": text})
        }

    start, end = '#ifdef __cplusplus\n{}extern "C" {{\n#endif\n', "#ifdef __cplusplus\n}}{}\n#endif\n"
    plain = start.format("") + "int widget_open(void);\n" + end.format("")
    inside = start.format("namespace widget {\n") + "int widget_open(void);\n" + end.format("\n}")
    macros = '#ifdef __cplusplus\n#define A_BEGIN extern "C" {\n#define A_END }\n'
    macros += "#else\n#define A_BEGIN\n#define A_END\n#endif\n"
    macro = macros + "A_BEGIN\nint widget_open(void);\nA_END\n"
    macro_inside = macros + "namespace widget {\nA_BEGIN\nint widget_open(void);\nA_END\n}\n"
    foreign = "G_BEGIN_DECLS\nint widget_open(void);\nG_END_DECLS\n"
    foreign_inside = f"namespace widget {{\n{foreign}}}\n"
    single, single_inside = 'extern "C" int f(int);\n', 'namespace a { namespace b { extern "C" int f(int); } }\n'
    cases = [
        ("a block", plain, inside, ["C"]),
        ("a block, back", inside, plain, ["C"]),
        ("a macro", macro, macro_inside, ["C"]),
        ("a macro of another package", foreign, foreign_inside, ["C"]),
        ("a single function", single, single_inside, ["C"]),
        ("C++", "int f(int);\n", "namespace a { int f(int); }\n", ["C++"]),
        ("no move", inside, inside + "int other(void);\n", []),
        ("a new function", plain, plain + "namespace a { int g(int); }\n", []),
    ]
    for name, old, new, expected in cases:
        found = [hit["linkage"] for hit in moves(build("1", old), build("2", new))[0]]
        if found != expected:
            raise ValueError(f"the example with {name} led to {found}, but {expected} is right")
    print(f"{len(cases)} examples are right", flush=True)


def examine(update: list[str]) -> dict[str, Any]:
    """Examine one update."""
    from examine import read_build  # noqa: PLC0415 - The examples also work without the image.

    row: dict[str, Any] = {"hits": [], "counts": {}, "problem": "", "planted": 0, "found": 0, "simple": []}
    try:
        before, after = map(read_build, update[1:3])
        hits, row["counts"] = moves(before, after)
        changed, planted = plant(after, before)
        found = {(hit["package"], hit["function"]) for hit in moves(before, changed)[0]} if planted else set()
        row |= {"planted": len(planted), "found": len(planted & found), "simple": simple(before, after)}
    except Exception as error:  # noqa: BLE001 - The summary says that this did not finish.
        traceback.print_exc()
        return row | {"problem": f"{update[1]} to {update[2]}: {error!r}"[:300]}
    names = {"component": update[0], "from": update[1], "to": update[2]}
    return row | {key: [names | hit for hit in found] for key, found in (("hits", hits), ("simple", row["simple"]))}


def main() -> int:
    """Examine all updates and write the answer."""
    try_examples()
    updates = json.loads((DATA / "updates.json").read_text(encoding="utf-8"))
    with concurrent.futures.ProcessPoolExecutor(os.cpu_count(), multiprocessing.get_context("fork")) as pool:
        rows = list(pool.map(examine, updates))
    numbers = {"updates": len(updates)}
    hits = [hit for row in rows for hit in row["hits"]]
    for linkage in ("C", "maybe C", "C++"):
        numbers[f"old functions, {linkage}"] = sum(row["counts"].get(linkage, 0) for row in rows)
        numbers[f"in another namespace, {linkage}"] = sum(hit["linkage"] == linkage for hit in hits)
    numbers |= {
        "control: updates with a planted move": sum(row["planted"] > 0 for row in rows),
        "control: C functions that were moved": sum(row["planted"] for row in rows),
        "control: of them found": sum(row["found"] for row in rows),
        "control: functions with other namespaces in the same header": sum(len(row["simple"]) for row in rows),
    }
    answer = {
        "not_found": [updates[i][:3] for i, row in enumerate(rows) if row["planted"] > row["found"]],
        "simple": [hit for row in rows for hit in row["simple"]],
        "numbers": numbers,
        "hits": [hit for hit in hits if hit["linkage"] == "C"],
        "other_hits": [hit for hit in hits if hit["linkage"] != "C"],
        "problems": [row["problem"] for row in rows if row["problem"]],
    }
    Path(sys.argv[1]).write_text(json.dumps(answer, indent=1), encoding="utf-8")
    print(numbers, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
