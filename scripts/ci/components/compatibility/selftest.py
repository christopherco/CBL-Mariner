# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Compare small sample libraries with known answers, the same way as real ones.

If libabigail, binutils or the code around them stopped noticing a kind of change, a real
comparison would look just like a compatible one. So every run starts with this.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import elf
import headers
import libraries
from libraries import Side
from packages import File, Package

if TYPE_CHECKING:
    from pathlib import Path

HEADER = """
#include <stddef.h>
#include <stdint.h>
#define WIDGET_LIMIT 64
enum color { RED, GREEN, BLUE };
struct hidden;
struct secret;
extern struct secret secret_default;
struct widget { int id; char *name; };
struct point { int x, y; };
struct hidden *hidden_new(void);
int widget_init(struct widget *);
int widget_fill(size_t);
struct point point_make(int, int);
int paint(enum color);
long sum(int, int);
static inline int widget_ok(struct widget *w) { return w->id > 0; }
"""
SOURCE = """
#include "widget.h"
#include <stdlib.h>
struct hidden { int a; };
struct secret { int a; };
struct secret secret_default = { 1 };
struct hidden *hidden_new(void) { return calloc(1, sizeof(struct hidden)); }
int widget_init(struct widget *w) { w->id = 1; w->name = 0; return 0; }
int widget_fill(size_t size) { return size > 9; }
struct point point_make(int x, int y) { struct point p = { .x = x, .y = y }; return p; }
int paint(enum color c) { return c; }
long sum(int a, int b) { return a + b; }
int helper(void) { return 1; }
"""
VERSIONS = """
SAMPLE_1 { global: hidden_*; secret_*; widget_*; point_*; paint; sum; extra; local: *; };
SAMPLE_PRIVATE { global: helper; };
"""


@dataclass(frozen=True)
class Sample:
    """A change of the sample library and the findings that it must lead to."""

    name: str
    expected: set[str] = field(default_factory=set)
    # Pairs of texts to replace in the header and in the source.
    header: tuple[tuple[str, str], ...] = ()
    source: tuple[tuple[str, str], ...] = ()
    versions: tuple[str, str] = ("", "")
    soname: str = "libwidget.so.1"
    debug: bool = True
    # What to compare it with, if that is not the first sample.
    before: Sample | None = None


REMOVE_SUM = (("long sum(int, int);", ""),), (("long sum(int a, int b) { return a + b; }", ""),)
WIDEN_SUM = (("sum(int, int)", "sum(long, int)"),), (("sum(int a", "sum(long a"),)
NO_VERSIONS = Sample("no versions", versions=(VERSIONS, "{ global: *; };"))
SAMPLES = (
    Sample("an identical rebuild"),
    Sample("a new comment", header=(("struct point {", "/* A place. */ struct   point {"),)),
    Sample(
        "another function",
        {"symbol-added", "header-added"},
        (("int paint", "int extra(void); int paint"),),
        (("int paint", "int extra(void) { return 2; } int paint"),),
    ),
    Sample(
        "a changed private type",
        {"abi-internal"},
        source=(("struct hidden { int a; }", "struct hidden { long b[8]; int a; }"),),
    ),
    Sample(
        "a removed private symbol",
        {"private-symbol-gone"},
        source=(("int helper(void) { return 1; }", ""),),
        versions=("helper;", "nothing;"),
    ),
    Sample(
        "a changed private symbol",
        {"abi-internal"},
        source=(("int helper(void) { return 1; }", "long helper(long a) { return a; }"),),
    ),
    Sample(
        "a private version with another name",
        {"private-symbol-gone", "symbol-added"},
        versions=("SAMPLE_PRIVATE", "SAMPLE_PRIVATE_2"),
    ),
    Sample("a removed function", {"symbol-gone", "declaration-gone"}, *REMOVE_SUM),
    Sample(
        "a function that is a variable now",
        {"symbol-gone"},
        (("int paint(enum color);", "extern int (*paint)(enum color);"),),
        (("int paint(", "static int brush("), ("long sum", "int (*paint)(enum color) = brush; long sum")),
    ),
    Sample("another library name", {"library-gone", "library-added"}, soname="libwidget.so.2"),
    Sample(
        "a larger type passed by value",
        {"abi-incompatible", "declaration-changed"},
        (("{ int x, y; }", "{ int x, y, z; }"),),
    ),
    Sample(
        "a larger type behind a pointer",
        {"abi-changed", "declaration-changed"},
        (("char *name; }", "char *name; long flags; }"),),
    ),
    Sample(
        "reordered members",
        {"abi-changed", "declaration-changed"},
        (("int id; char *name;", "char *name; int id;"),),
    ),
    Sample("shifted enumerators", {"abi-changed", "declaration-changed"}, (("RED, GREEN", "RED, YELLOW, GREEN"),)),
    Sample("a wider parameter", {"abi-incompatible"}, *WIDEN_SUM),
    Sample("a version for the first time", {"symbol-added"}, before=NO_VERSIONS),
    Sample(
        "a version for the first time and a wider parameter",
        {"symbol-added", "abi-incompatible"},
        *WIDEN_SUM,
        before=NO_VERSIONS,
    ),
    Sample(
        "a wider parameter in a version that is no longer the default",
        {"symbol-added", "abi-incompatible"},
        source=(
            (
                "long sum(int a, int b)",
                """__attribute__((symver("sum@@SAMPLE_2"))) long sum_2(int a, int b) { return b + a; }
__attribute__((symver("sum@SAMPLE_1"))) long sum_1(long a, int b)""",
            ),
        ),
        versions=("SAMPLE_PRIVATE {", "SAMPLE_2 { global: sum; };\nSAMPLE_PRIVATE {"),
    ),
    Sample(
        "a narrower type from a system header",
        {"abi-incompatible"},
        (("widget_fill(size_t)", "widget_fill(uint32_t)"),),
        (("widget_fill(size_t", "widget_fill(uint32_t"),),
    ),
    Sample(
        "a larger variable of a private type",
        {"abi-incompatible"},
        source=(("struct secret { int a; }", "struct secret { int a; long b[8]; }"),),
    ),
    Sample("another macro value", {"macro-changed"}, (("LIMIT 64", "LIMIT 128"),)),
    Sample("another inline function body", {"inline-changed"}, (("w->id > 0", "w->id >= 0"),)),
    Sample("missing debug information", {"unfinished"}, debug=False),
)


def _build(sample: Sample, directory: Path) -> Side:
    """Compile a sample and describe it like an unpacked package."""
    texts = {"widget.h": HEADER, "widget.c": SOURCE, "widget.map": VERSIONS}
    changes = {"widget.h": sample.header, "widget.c": sample.source, "widget.map": (sample.versions,)}
    root = directory / "root"
    library, header = "usr/lib64/libwidget.so.1.0", "usr/include/widget.h"
    (root / "widget/usr/lib64").mkdir(parents=True)
    (root / "widget-devel/usr/include").mkdir(parents=True)
    for name, text in texts.items():
        for old, new in changes[name]:
            if old not in text:
                raise ValueError(f"The sample with {sample.name} changes a text that does not exist")
            text = text.replace(old, new, 1) if old else text  # noqa: PLW2901 - Each change builds on the one before.
        (directory / name).write_text(text, encoding="utf-8")
    output = root / "widget" / library
    options = ["-g", "-O2", "-fPIC", "-shared", "-Wl,--build-id", f"-Wl,-soname,{sample.soname}"]
    script = f"-Wl,--version-script={directory / 'widget.map'}"
    subprocess.run(["gcc", *options, script, "-o", output, directory / "widget.c"], check=True)
    interface = elf.read(output)
    if interface is None:
        raise ValueError("The sample library has no dynamic symbols")
    if sample.debug:
        target = elf.debug_file(directory / "debug", interface.build_id)
        target.parent.mkdir(parents=True)
        subprocess.run(["objcopy", "--only-keep-debug", output, target], check=True)
    subprocess.run(["strip", "--strip-debug", output], check=True)
    (root / "widget-devel" / header).write_text((directory / "widget.h").read_text(encoding="utf-8"), encoding="utf-8")
    link = File(0o120777, link="libwidget.so.1.0")
    packages = [
        Package("widget", "1.0", "1", files={f"/{library}": File(0o100755)}),
        Package("widget-devel", "1.0", "1", files={"/usr/lib64/libwidget.so": link, f"/{header}": File(0o100644)}),
    ]
    side = Side(packages, root, directory / "debug")
    side.libraries = libraries.find_libraries(side)
    return side


class Alone:
    """The sample is the only software in the world."""

    def heirs(self, package: Package) -> list[str]:
        """Return the package itself."""
        return [package.name]

    def brings(self, package: Package) -> set[str]:
        """Return the package itself."""
        return {package.name}

    def providers(self, _package: Package, _library: str) -> list[str]:
        """Return nothing."""
        return []

    def users(self, _library: str) -> dict[str, set[str]]:
        """Return nothing."""
        return {}


def judge(old: Side, new: Side) -> set[str]:
    """Run the comparisons of a library and its headers and return the kinds of findings."""
    outcome = libraries.compare(old, new, Alone())
    packages = (old.packages[1], new.packages[1])
    texts = (old.headers(packages[0]), new.headers(packages[1]))
    changes = outcome.changes | headers.compare(packages, *texts, old.libraries[0].exports)
    return {change.kind for change in changes} | ({"unfinished"} if outcome.unfinished else set())


def run(directory: Path) -> dict[str, Any]:
    """Compare all samples. Every wrong answer makes the whole result unusable."""
    problems = []
    bases: dict[str, Side] = {}
    for number, sample in enumerate(SAMPLES):
        base = sample.before or SAMPLES[0]
        if base.name not in bases:
            bases[base.name] = _build(base, directory / f"before-{number}")
        found = judge(bases[base.name], _build(sample, directory / str(number)))
        if found != sample.expected:
            texts = [", ".join(sorted(kinds)) or "nothing" for kinds in (found, sample.expected)]
            problems.append(f"The sample with {sample.name} led to {texts[0]}, but {texts[1]} is right.")
    return {"examined": f"{len(SAMPLES)} sample libraries", "unfinished": problems, "findings": [], "existing": []}
