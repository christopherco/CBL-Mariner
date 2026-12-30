# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test for each check that only what the PR changes counts, if 4.0 already differs from the published packages.

Each check has a small world and a list of changes. For all pairs of these, 4.0 already has the first
change, and the PR adds the second one. This must give the same findings as the second change alone. And if
the PR adds nothing, there must be none.

This needs the tools of the comparison, so it only runs in its container.
"""

from __future__ import annotations

import shutil
import subprocess
from itertools import permutations
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import elf
import libraries
import pytest
from libraries import Library, Side
from packages import File, Package
from rules import KINDS, LISTED
from test_transactions import run as run_transactions

if TYPE_CHECKING:
    from collections.abc import Callable

compare = pytest.importorskip("compare")
users = pytest.importorskip("users")
dependencies = pytest.importorskip("dependencies")
repositories = pytest.importorskip("repositories")
test_dependencies = pytest.importorskip("test_dependencies")

# Everything that is there, each with its value. A change gives some of that other values, or None if it is gone.
World = dict[Any, Any]


def apply(world: World, *changes: World) -> World:
    """Return a world after some changes."""
    for change in changes:
        world = {key: value for key, value in (world | change).items() if value is not None}
    return world


def check(judge: Callable[[World, World], object], world: World, changes: dict[str, World]) -> None:
    """Try all pairs of changes, given what finds the differences for a build without the PR and one with it."""
    alone = {name: judge(world, apply(world, change)) for name, change in changes.items()}
    unnoticed = [name for name, found in alone.items() if not found]
    assert unnoticed == [], "The test is useless if a change has no findings"
    without = {name: judge(apply(world, change), apply(world, change)) for name, change in changes.items()}
    assert {name: found for name, found in without.items() if found} == {}
    wrong = {}
    for older, newer in permutations(changes, 2):
        before = apply(world, changes[older])
        found = judge(before, apply(before, changes[newer]))
        if found != alone[newer]:
            wrong[older, newer] = (found, alone[newer])
    assert wrong == {}


class Solver:
    """Knows which packages of a build take the place of the published ones, and who uses the libraries."""

    def __init__(self, builds: dict[str, Side]) -> None:
        """Start without a view."""
        self.builds = builds
        self.names: set[str] = set()

    def look_from(self, side: str, _repository: str) -> None:
        """Remember what is there."""
        self.names = {package.name for package in self.builds[side].packages}

    def heirs(self, package: Package) -> list[str]:
        """Only one package can get another name."""
        names = [package.name] if package.name in self.names else ["tool-new"]
        return [name for name in names if name in self.names and package.name != "tool-extra"]

    def brings(self, names: list[str]) -> set[str]:
        """No package needs another one of the same build."""
        return set(names)

    def builds_with(self, _package: str) -> list[str]:
        """Nobody needs the headers."""
        return []

    def users(self, _library: str) -> dict[str, set[str]]:
        """List the only program from elsewhere, which needs no version of any symbol."""
        return {"program": {""}}

    def dependents(self, _component: str) -> set[str]:
        """List everything that needs the component, which is only this program."""
        return {"program"}


def run(name: str, published: Side, solver: Any = None, **builds: Side) -> list[tuple[Any, ...]]:  # noqa: ANN401
    """Compare builds. Return the findings that count, without the words about the difference.

    If the second change is about the same type as the first, for example, the words are about both.
    """
    data = SimpleNamespace(
        pair=lambda side: (published, builds[side]),
        solver=solver or Solver(builds),
        others=[SimpleNamespace(name="program", files=[("", "/usr/bin/", "tool")])],
        built=builds,
        shadowed=dict.fromkeys(builds, ()),
        outranked=dict.fromkeys(builds, ()),
        works_today=lambda _: {},
        work=Path(),
    )
    result = compare.run(data, name)
    assert result["unfinished"] == []
    return [
        (f["kind"], f["package"], f["subject"], {name for name, _ in f["items"]}, f["symbols"], f["users"])
        for f in result["findings"]
        if KINDS[f["kind"]].level != LISTED
    ]


PATH, OTHER_PATH, LINK_PATH = "/usr/include/a.h", "/usr/include/b.h", "/usr/include/c.h"
HEADERS = {
    "macro": "#define LIMIT 10",
    "size": "#define SIZE 4",
    "system": "#define _XOPEN_VERSION 700",
    "none in C++": "#define NONE nullptr",
    "none in C": "#define NONE ((void*)0)",
    "level with a switch": "#define LEVEL 1",
    "level by default": "#define LEVEL 2",
    "inline": "static inline int twice(int x) { return x * 2; }",
    "function": "int api(int a);",
    "function of C": 'extern "C" int plain(int a);',
    "old function": "int old_api(int a);",
    "member": "int first;",
    "method": "int get() const;",
    "enum": "enum color { RED = 1, GREEN = 2 };",
    "type": "typedef int number;",
    OTHER_PATH: "int other(void);",
    LINK_PATH: "",
}
HEADER_CHANGES = {
    "macro is gone": {"macro": None},
    "macro is undefined again": {"macro": "#define LIMIT 10\n#undef LIMIT"},
    "macro changes": {"size": "#define SIZE 8"},
    "macro changes once more": {"size": "#define SIZE 16"},
    "macro of the system is gone": {"system": None},
    "variant for C": {"none in C": "#define NONE 0"},
    "variant for C++": {"none in C++": "#define NONE 0L"},
    "variant for C++ is gone": {"none in C++": None},
    "variant with a switch": {"level with a switch": "#define LEVEL 3"},
    "variant by default": {"level by default": "#define LEVEL 4"},
    "inline function": {"inline": "static inline int twice(int x) { return x + x; }"},
    "parameter": {"function": "int api(long a);"},
    "C linkage is gone": {"function of C": "int plain(int a);"},
    "function is gone": {"old function": None},
    "function is hidden": {"old function": "#ifdef KEEP_OLD_API\nint old_api(int a);\n#endif"},
    "new variant": {"old function": "#ifdef __LP64__\nint old_api(long a);\n#else\nint old_api(int a);\n#endif"},
    "member moves": {"member": "int zero; int first;"},
    "member that only C++ sees": {"method": "long get() const;"},
    "enumerator": {"enum": "enum color { RED = 1, GREEN = 3 };"},
    "type": {"type": "typedef long number;"},
    "header is gone": {OTHER_PATH: None},
    "link is gone": {LINK_PATH: None},
}


# Two of these have the same name, and a condition decides which one a program gets.
VARIANTS = {
    "#ifdef __cplusplus": ("none in C++", "none in C"),
    "#ifdef OLD_API": ("level with a switch", "level by default"),
}


class Texts(Side):
    """Packages whose headers are only here."""

    def __init__(self, world: World, version: str) -> None:
        """Write the headers."""
        super().__init__([Package("a-devel", version, "1", source=f"a-{version}-1.src.rpm")])
        parts = {name: world.get(name, "") for name in HEADERS}
        lines = ["struct item {", parts.pop("member"), "#ifdef __cplusplus", parts.pop("method"), "#endif", "};"]
        for condition, (first, second) in VARIANTS.items():
            lines += [condition, parts.pop(first), "#else", parts.pop(second), "#endif"]
        lines += [text for name, text in parts.items() if name[0] != "/"]
        self.texts = {PATH: "\n".join(lines)} | {name: world[name] or None for name in world if name[0] == "/"}

    def headers(self, package: Package) -> dict[str, str | None]:
        """Return them. There is only one package."""
        assert package == self.packages[0]
        return self.texts


def test_headers() -> None:
    """Different programs see different variants of the same name, and each one is a difference of its own."""

    def judge(before: World, after: World) -> object:
        return run("headers", Texts(HEADERS, "1.0"), before=Texts(before, "1.1"), after=Texts(after, "1.2"))

    check(judge, HEADERS, HEADER_CHANGES)


PROGRAM = File(0o100755)
CONFIG = File(0o100644, flags=frozenset({"%config", "noreplace"}))
HELPER = ("tool", "files", "/usr/bin/helper")
SETTINGS, MORE_SETTINGS = ("tool", "files", "/etc/tool.conf"), ("tool", "files", "/etc/more.conf")
API, SCRIPT = ("tool", "provides", "api"), ("tool", "scripts", "%post")
OLD, OLD_SCRIPT = ("tool-old", "files", "/usr/bin/old"), ("tool-old", "scripts", "%preun")
EXTRA = ("tool-extra", "files", "/usr/bin/extra")
PACKAGES = {
    ("tool", "files", "/usr/bin/tool"): PROGRAM,
    ("tool", "files", "/usr/lib/systemd/system/tool-1.0.service"): CONFIG,
    HELPER: PROGRAM,
    SETTINGS: CONFIG,
    MORE_SETTINGS: CONFIG,
    API: "1",
    SCRIPT: "/bin/sh\nldconfig\nuseradd tool",
    OLD: PROGRAM,
    OLD_SCRIPT: "/bin/sh\nstop old",
    EXTRA: PROGRAM,
}
METADATA_CHANGES = {
    "program is gone": {("tool", "files", "/usr/bin/tool"): None},
    "unit is gone": {("tool", "files", "/usr/lib/systemd/system/tool-1.0.service"): None},
    "program moves": {HELPER: None, ("tool-helper", *HELPER[1:]): PROGRAM},
    "mode": {HELPER: File(0o100700)},
    "mode changes once more": {HELPER: File(0o104755)},
    "owner": {HELPER: File(0o100755, "tool:tool")},
    "capabilities": {HELPER: File(0o100755, capabilities="cap_net_admin=ep")},
    "file is only named": {SETTINGS: File(0o100644, flags=CONFIG.flags, ghost=True)},
    "configuration can be replaced": {SETTINGS: File(0o100644, flags=frozenset({"%config"}))},
    "no longer a configuration": {MORE_SETTINGS: File(0o100644)},
    "name is gone": {API: None},
    "name lost its version": {API: ""},
    "scriptlet does more": {SCRIPT: "/bin/sh\nldconfig\nuseradd tool\nuseradd helper"},
    "scriptlet does less": {SCRIPT: "/bin/sh\nldconfig"},
    "new scriptlet": {("tool", "scripts", "%preun"): "/bin/sh\nuserdel tool"},
    "package is gone": {EXTRA: None},
    "package has another name": {OLD: None, OLD_SCRIPT: None, ("tool-new", "files", "/usr/bin/new"): PROGRAM},
}


def packages(world: World, version: str) -> Side:
    """Describe packages."""
    parts: dict[str, dict[str, World]] = {}
    for (name, kind, key), value in world.items():
        parts.setdefault(name, {"files": {}, "provides": {}, "scripts": {}})[kind][key] = value
    return Side(
        [
            Package(
                name,
                version,
                "1",
                source=f"tool-{version}-1.src.rpm",
                provides=frozenset(part["provides"]),
                versioned=frozenset(key for key, limit in part["provides"].items() if limit),
                files=part["files"],
                scripts=part["scripts"],
            )
            for name, part in parts.items()
        ]
    )


def test_metadata() -> None:
    """The version is an exception, because nobody can install a build with a lower one, whoever caused that."""

    def judge(before: World, after: World) -> object:
        builds = {"before": packages(before, "1.1"), "after": packages(after, "1.2")}
        return run("metadata", packages(PACKAGES, "1.0"), **builds)

    check(judge, PACKAGES, METADATA_CHANGES)


# The header names all functions, except for the last two.
CODE = {
    "types": "/* api old_api read_item write_item get paint level first */",
    "item": "struct item { int first; };",
    "point": "struct point { int x; };",
    "color": "enum color { RED = 1 };",
    "api": "int api(int x) { return x; }",
    "old api": "int old_api(int x) { return x - 1; }",
    "read": "int read_item(struct item *i, int x) { return i->first + x; }",
    "write": "void write_item(struct item *i) { i->first = 1; }",
    "get": "int get(struct point p) { return p.x; }",
    "paint": "int paint(enum color c) { return c; }",
    "level": "int level = 4;",
    "first": '__asm__(".symver first_impl,first@@V1"); int first_impl(void) { return 5; }',
    "helper": "int helper(int x) { return x + 2; }",
    "other helper": "int other_helper(int x) { return x + 3; }",
}
IN_HEADER = ("types", "item", "point", "color")
LIBRARY_CHANGES = {
    "function is gone": {"old api": None},
    "parameter": {"api": "int api(long x) { return x; }"},
    "parameter changes once more": {"api": "int api(char *x) { return *x; }"},
    "new member at the end": {"item": "struct item { int first; int second; };"},
    "new member in front": {"item": "struct item { int zero; int first; };"},
    # Another change of this function only needs a review, although programs already break because of this one.
    "parameter next to the new member": {"read": CODE["read"].replace("int x", "long x")},
    "argument grows": {"point": "struct point { int x; int more[9]; };"},
    "enumerator": {"color": "enum color { RED = 2 };"},
    "variable grows": {"level": "long level = 4;"},
    "no longer the default": {"first": CODE["first"].replace("@@", "@")},
    "internal function changes": {"helper": "int helper(long x) { return x + 2; }"},
    "internal function is gone": {"other helper": None},
}


class Compiler:
    """Compiles libraries and compares them, each only once."""

    def __init__(self, directory: Path) -> None:
        """Start with nothing."""
        self.directory = directory
        self.sides: dict[tuple[tuple[str, str], ...], Side] = {}
        self.reports: dict[tuple[object, ...], tuple[int, str]] = {}
        self.run_abidiff = libraries._run_abidiff  # noqa: SLF001 - The test replaces it.

    def build(self, world: World) -> Side:
        """Return the packages with the library and its header."""
        if (key := tuple(world.items())) not in self.sides:
            root = self.directory / str(len(self.sides))
            header, source, library = root / "a-devel/usr/include/a.h", root / "a.c", root / "liba.so.1"
            header.parent.mkdir(parents=True)
            header.write_text("\n".join(world[name] for name in IN_HEADER), encoding="utf-8")
            code = [f'#include "{header}"', *(text for name, text in world.items() if name not in IN_HEADER)]
            source.write_text("\n".join(code), encoding="utf-8")
            (root / "a.map").write_text("V1 { global: first; };", encoding="utf-8")
            options = ["-g", "-shared", "-fPIC", "-Wl,-soname,liba.so.1", f"-Wl,--version-script={root / 'a.map'}"]
            subprocess.run(["gcc", *options, "-o", library, source], check=True)
            interface = elf.read(library)
            assert interface
            files = {PATH: File(0o100644), "/usr/lib64/liba.so": File(0o120777, link="liba.so.1")}
            built = [
                Package("a-libs", "1", "1", source="a-1-1.src.rpm", files={"/usr/lib64/liba.so.1": PROGRAM}),
                Package("a-devel", "1", "1", source="a-1-1.src.rpm", files=files),
            ]
            library = Library("a-libs", "/usr/lib64/liba.so.1", interface, library, "a")
            self.sides[key] = Side(built, root, root, [library])
        return self.sides[key]

    def abidiff(self, old: tuple[Library, Side], new: tuple[Library, Side], *options: str, **more: str) -> Any:  # noqa: ANN401
        """Compare two libraries."""
        key = (old[0].file, new[0].file, options, more.get("filters"))
        if key not in self.reports:
            self.reports[key] = self.run_abidiff(old, new, *options, **more)
        return self.reports[key]


@pytest.mark.skipif(not shutil.which("abidiff"), reason="needs libabigail")
def test_libraries(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The level, the affected symbols and their users only depend on what the PR changes."""
    compiler = Compiler(tmp_path)
    monkeypatch.setattr(libraries, "_run_abidiff", compiler.abidiff)
    monkeypatch.setattr(users.repositories, "download_packages", lambda *_: [tmp_path / "program"])
    monkeypatch.setattr(users.rpms, "imports", lambda _: dict.fromkeys(("read_item", "get", "level"), False))

    def judge(before: World, after: World) -> object:
        (tmp_path / "program").touch()
        return run("libraries", compiler.build(CODE), before=compiler.build(before), after=compiler.build(after))

    check(judge, CODE, LIBRARY_CHANGES)
    for older, newer in (
        # If the PR changes a type once more, only programs that use that count, and not another break.
        (("parameter", "new member at the end"), LIBRARY_CHANGES["new member in front"]),
        # libabigail describes a type at the first function that uses it. Without that, it is another one.
        (("new member at the end",), {"read": None}),
    ):
        before = apply(CODE, *map(LIBRARY_CHANGES.__getitem__, older))
        assert judge(before, apply(before, newer)) == judge(CODE, apply(CODE, newer))


# What the packages of a component have, need and exclude, by package, kind and name.
REPOSITORY = {
    ("lib-libs", "has", "liblib.so.1()(64bit)"): True,
    ("lib-libs", "has", "feature-a"): True,
    ("lib-libs", "has", "feature-b"): True,
    ("lib-tool", "has", "command"): True,
}
OTHER_CHANGES = {
    "library is gone": {("lib-libs", "has", "liblib.so.1()(64bit)"): None},
    "feature is gone": {("lib-libs", "has", "feature-a"): None},
    "another feature is gone": {("lib-libs", "has", "feature-b"): None},
    "new conflict": {("lib-tool", "conflicts", "other"): True},
    "replaced package": {("lib-tool", "obsoletes", "rival"): True},
}
NEW_CHANGES = {
    "missing requirement": {("lib-libs", "needs", "nothing"): True},
    "another missing requirement": {("lib-libs", "needs", "nothing-else"): True},
    "missing requirement of another package": {("lib-tool", "needs", "nothing"): True},
    "same file as another package": {("lib-tool", "files", "/usr/bin/tool"): "mine"},
}


class Entry:
    """A file in the form that RPM compares."""

    def __init__(self, content: str) -> None:
        """Remember what is in it."""
        self.content = content

    def matches(self, other: Entry) -> bool:
        """Tell whether both have the same content."""
        return self.content == other.content


@pytest.mark.parametrize(("name", "changes"), [("others", OTHER_CHANGES), ("new", NEW_CHANGES)])
def test_dependencies_of_packages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, changes: dict[str, World]
) -> None:
    """Each requirement, conflict and file is a difference of its own."""
    # Without other processes, this takes seconds instead of minutes.
    monkeypatch.setattr(dependencies.Dependencies, "_try", lambda solver, numbers: solver.problems(sorted(numbers)))
    entry = test_dependencies.entry
    others = [
        entry("app", needs=("liblib.so.1()(64bit)",)),
        entry("plugin", needs=("feature-a", "feature-b")),
        entry("suite", needs=("app",)),
        *map(entry, ("other", "program", "rival")),
    ]
    sources = [entry("app", arch="src", needs=("feature-b",)), entry("suite", arch="src", needs=("app", "feature-a"))]
    files: dict[str, dict[str, Entry]] = {}
    monkeypatch.setattr(compare.rpms, "file_entries", lambda path: files[str(path)])
    monkeypatch.setattr(
        repositories, "file_entries", lambda packages, _: {p.name: {"/usr/bin/tool": Entry("theirs")} for p in packages}
    )

    def describe(world: World, side: str, release: str) -> tuple[Side, list[Any]]:
        """Return the packages of a side for the checks and for the solver."""
        parts: dict[str, dict[str, World]] = {}
        for (package, kind, key), value in world.items():
            parts.setdefault(package, {}).setdefault(kind, {})[key] = value
        packages, entries = [], []
        for package, part in parts.items():
            path = Path(side, package)
            files[str(path)] = {name: Entry(content) for name, content in part.get("files", {}).items()}
            paths = dict.fromkeys(part.get("files", {}), PROGRAM)
            packages.append(Package(package, "1", release, source=f"lib-1-{release}.src.rpm", files=paths, path=path))
            conflicts = [(other, None, None, None) for other in part.get("conflicts", {})]
            more = {"has": tuple(part.get("has", {})), "needs": tuple(part.get("needs", {})), "conflicts": conflicts}
            entries.append(entry(package, release, obsoletes=part.get("obsoletes", {}), **more))
        return Side(packages), entries

    def judge(before: World, after: World) -> object:
        solver = dependencies.Dependencies("x86_64", {"lib"})
        directory = tmp_path / str(len(list(tmp_path.iterdir())))
        sides = {}
        for side, world in ((dependencies.PUBLISHED, REPOSITORY), ("before", before), ("after", after)):
            solver.replaced[side] = {"lib"} if side != dependencies.PUBLISHED else set()
            sides[side], entries = describe(world, side, str(len(sides) + 1))
            repositories.write(entries + (others if side == dependencies.PUBLISHED else []), directory / side)
            solver.add(side, "base", directory / side)
        repositories.write(sources, directory / "sources")
        solver.add_sources("base", directory / "sources")
        return run(name, sides[dependencies.PUBLISHED], solver, before=sides["before"], after=sides["after"])

    check(judge, REPOSITORY, changes)


TRANSACTION_CHANGES = {
    "scriptlet after the files": {("%post", "tool"): True},
    "scriptlet before the files": {("%pre", "tool-libs"): True},
}
BOTH = ("tool", "tool-libs")


@pytest.mark.parametrize(
    ("action", "more"),
    [
        ("install", {"removal": {("%preun", "tool"): True}, "conflict": {("install", *BOTH): True}}),
        ("update", {"conflict": {("upgrade", *BOTH): True}}),
    ],
)
def test_transactions(monkeypatch: pytest.MonkeyPatch, action: str, more: dict[str, World]) -> None:
    """What fails for one package does not hide what fails for another one."""

    def judge(before: World, after: World) -> object:
        problems = [
            (what, side, *names) for side, world in (("before", before), ("after", after)) for what, *names in world
        ]
        caused, _, unfinished = run_transactions(monkeypatch, action, *problems)
        assert unfinished == []
        return caused

    check(judge, {}, TRANSACTION_CHANGES | more)
