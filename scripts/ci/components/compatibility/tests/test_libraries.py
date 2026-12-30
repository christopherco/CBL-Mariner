# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test the rules for shared libraries, with invented results of the tools.

The samples in selftest.py have real libraries and tools, and every run of the check compares them.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path

import elf
import libraries
import pytest
from libraries import Library, Outcome, Side
from packages import File, Package
from problems import UnfinishedError
from rules import KINDS

LINK, LIBRARY = 0o120777, 0o100755
SYMBOLS = frozenset({"a_open@LIBA_1", "a_close@LIBA_1", "a_test@LIBA_PRIVATE"})
INCOMPATIBLE = """Functions changes summary: 0 Removed, 1 Changed, 0 Added function

1 function with incompatible sub-type changes:

  [C] 'function int a_open(point)' at a.c:7:1 has some sub-type changes:
    parameter 1 of type 'struct point' has sub-type changes:
      type size changed from 64 to 96 (in bits)
"""
OTHER = """
1 function with some sub-type change:

  [C] 'function void a_close(state*)' at a.c:9:1 has some sub-type changes:
    parameter 1 of type 'state*' has sub-type changes:
"""


def side(
    soname: str = "liba.so.1", symbols: frozenset[str] = SYMBOLS, *, devel: bool = True, debug: str = "new"
) -> Side:
    """Describe a build with one library."""
    path = f"/usr/lib64/{soname}.0"
    packages = [Package("a-libs", "1", "1", files={path: File(LIBRARY)})]
    if devel:
        packages.append(Package("a-devel", "1", "1", files={"/usr/lib64/liba.so": File(LINK, link=f"{soname}.0")}))
    library = Library("a-libs", path, elf.Elf(soname, "ab12", symbols), Path("/none"))
    return Side(packages, Path("/none"), Path(debug), [library])


@dataclass
class Surroundings:
    """What the packages of other components have and need."""

    others: list[str] = field(default_factory=list)
    needed: str = ""
    versions: set[str] = field(default_factory=set)
    brought: str = ""

    def heirs(self, package: Package) -> list[str]:
        """Return the package itself."""
        return [package.name]

    def brings(self, package: Package) -> set[str]:
        """List what the package requires."""
        return {package.name, self.brought}

    def providers(self, _package: Package, _library: str) -> list[str]:
        """List who else has a library."""
        return self.others

    def users(self, library: str) -> dict[str, set[str]]:
        """List the package that needs the library, if there is one."""
        return {"b": {"", *self.versions}} if library == self.needed else {}


def run(old: Side, new: Side, surroundings: Surroundings | None = None) -> Outcome:
    """Compare two builds."""
    return libraries.compare(old, new, surroundings or Surroundings())


def compare(old: Side, new: Side, surroundings: Surroundings | None = None) -> set[tuple[str, str, str]]:
    """Compare two builds. Return the level, kind and item of each change."""
    changes = run(old, new, surroundings).changes
    return {(KINDS[change.kind].level, change.kind, change.item) for change in changes}


@pytest.fixture
def _same_types(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(elf, "has_types", lambda _: True)
    monkeypatch.setattr(libraries, "_run_abidiff", lambda *_, **__: (0, ""))


@pytest.mark.usefixtures("_same_types")
def test_library_name_is_gone() -> None:
    """A public library may only go if another available package has it."""
    added = ("listed", "library-added", "liba.so.2")
    assert compare(side(), side("liba.so.2")) == {("fail", "library-gone", "liba.so.1"), added}
    details = {change.item: change.detail for change in run(side(), side("liba.so.2")).changes}
    assert details == {"liba.so.1": "now liba.so.2", "liba.so.2": ""}
    details = {change.item: change.detail for change in run(side(), side("libother.so.2")).changes}
    assert details["liba.so.1"] == "other new libraries: libother.so.2"
    many = side()
    many.libraries = [side(f"lib{name}.so.1").libraries[0] for name in "bcdefgh"]
    details = {change.item: change.detail for change in run(side(), many).changes}
    expected = "libb.so.1, libc.so.1, libd.so.1, libe.so.1, libf.so.1 and 2 more"
    assert details["liba.so.1"] == f"other new libraries: {expected}"
    other = Surroundings(["compat-a"])
    assert compare(side(), side("liba.so.2"), other) == {("review", "library-elsewhere", "liba.so.1"), added}


@pytest.mark.usefixtures("_same_types")
def test_library_that_4_0_already_lost() -> None:
    """It is the same loss if the PR brings yet another version."""
    builds = [run(side(), side(name)).changes for name in ("liba.so.2", "liba.so.3")]
    assert {change.item for change in builds[1] - builds[0]} == {"liba.so.3"}


@pytest.mark.usefixtures("_same_types")
@pytest.mark.parametrize(
    ("package", "brought", "expected"),
    [
        ("a-common", "", {("review", "library-elsewhere", "liba.so.1")}),
        ("a-common", "a-common", set()),
        ("a-libs", "", set()),
    ],
)
def test_library_in_another_package(package: str, brought: str, expected: set[tuple[str, str, str]]) -> None:
    """Programs only find it if the update installs the package with it."""
    new = side()
    new.libraries = [replace(new.libraries[0], package=package)]
    assert compare(side(), new, Surroundings(brought=brought)) == expected


@pytest.mark.usefixtures("_same_types")
@pytest.mark.parametrize(
    ("old", "new", "found"),
    [
        (("/usr/lib64", ""), ("/lib64", ""), True),
        (("/usr/lib64", ""), ("/usr/lib64/a", ""), False),
        (("/usr/lib64", ""), ("/usr/lib64/a", "# For a.\n/usr/lib64/a/ # and b\n"), True),
        (("/usr/lib64", ""), ("/usr/lib64/a", "/usr/lib64/b\n# /usr/lib64/a\n"), False),
        (("/usr/lib64/a", "/usr/lib64/a"), ("/usr/lib64/a", ""), False),
        # The loader never looked there, so programs find it in another way.
        (("/usr/lib64/a", ""), ("/usr/lib64/b", ""), True),
    ],
)
def test_library_in_another_directory(
    tmp_path: Path, old: tuple[str, str], new: tuple[str, str], *, found: bool
) -> None:
    """The loader only looks into the usual directories and those that its configuration names."""
    config, builds = "/etc/ld.so.conf.d/a.conf", []
    for name, (directory, text) in (("old", old), ("new", new)):
        build = replace(side(), root=tmp_path / name)
        build.libraries = [replace(build.libraries[0], path=f"{directory}/liba.so.1.0")]
        build.packages.append(Package("a-config", "1", "1", files={config: File(LIBRARY)}))
        file = build.file(build.packages[-1], config)
        file.parent.mkdir(parents=True)
        file.write_text(text, encoding="utf-8")
        builds.append(build)
    changes = compare(builds[0], builds[1], Surroundings(needed="liba.so.1"))
    assert changes == (set() if found else {("fail", "library-hidden", "liba.so.1")})
    assert libraries.is_wanted(Package("a-config", "1", "1"))(config)


@pytest.mark.usefixtures("_same_types")
@pytest.mark.parametrize("name", ["a.conf.example", "a.conf.d/a.conf", ".a.conf", "README"])
def test_configuration_that_the_loader_does_not_read(tmp_path: Path, name: str) -> None:
    """The main configuration only includes the files that are directly in that directory and end in .conf."""
    new = replace(side(), root=tmp_path)
    new.libraries = [replace(new.libraries[0], path="/usr/lib64/a/liba.so.1.0")]
    config = f"/etc/ld.so.conf.d/{name}"
    new.packages.append(Package("a-config", "1", "1", files={config: File(LIBRARY)}))
    file = new.file(new.packages[-1], config)
    file.parent.mkdir(parents=True)
    file.write_text("/usr/lib64/a\n", encoding="utf-8")
    assert ("fail", "library-hidden", "liba.so.1") in compare(side(), new, Surroundings(needed="liba.so.1"))


@pytest.mark.usefixtures("_same_types")
def test_variants_of_a_library() -> None:
    """Each one is compared with the variant in the same directory, or else in the same package."""
    library = side().libraries[0]
    small = replace(library, package="a-small")
    fast = replace(library, path="/usr/lib64/glibc-hwcaps/x86-64-v3/liba.so.1.0")
    build = replace(side(), libraries=[small, fast, library])
    assert [libraries.successor(old, build) for old in build.libraries] == build.libraries
    moved = replace(library, path="/usr/lib64/a-2/liba.so.1.0")
    assert libraries.successor(moved, build) == fast


@pytest.mark.usefixtures("_same_types")
def test_symbol_is_gone() -> None:
    """Every exported symbol counts, unless its version says that it is private."""
    assert compare(side(), side(symbols=SYMBOLS - {"a_open@LIBA_1"})) == {("fail", "symbol-gone", "a_open@LIBA_1")}
    private = "a_test@LIBA_PRIVATE"
    assert compare(side(), side(symbols=SYMBOLS - {private})) == {("listed", "private-symbol-gone", private)}
    assert compare(side(), side(symbols=SYMBOLS | {"a_new@LIBA_2"})) == {("listed", "symbol-added", "a_new@LIBA_2")}


@pytest.mark.usefixtures("_same_types")
@pytest.mark.parametrize(
    ("symbols", "defaults", "expected"),
    [
        ({"a_open@LIBA_1"}, {}, {("review", "symbol-not-default", "a_open@LIBA_1")}),
        ({"a_open@LIBA_1"}, {"a_open": "LIBA_1"}, set()),
        # Another version takes over, or none is needed any more.
        ({"a_open@LIBA_1", "a_open@LIBA_2"}, {"a_open": "LIBA_2"}, {("listed", "symbol-added", "a_open@LIBA_2")}),
        ({"a_open@LIBA_1", "a_open"}, {}, {("listed", "symbol-added", "a_open")}),
        # If the symbol is gone, that is the finding.
        (
            {"a_open@LIBA_0"},
            {},
            {("fail", "symbol-gone", "a_open@LIBA_1"), ("listed", "symbol-added", "a_open@LIBA_0")},
        ),
    ],
)
def test_symbol_is_no_longer_the_default(
    symbols: set[str], defaults: dict[str, str], expected: set[tuple[str, str, str]]
) -> None:
    """Programs keep working, but nobody can build them any more."""

    def build(symbols: set[str], defaults: dict[str, str]) -> Side:
        result = side()
        interface = elf.Elf("liba.so.1", "ab12", frozenset(symbols), defaults)
        result.libraries = [replace(result.libraries[0], elf=interface)]
        return result

    assert compare(build({"a_open@LIBA_1"}, {"a_open": "LIBA_1"}), build(symbols, defaults)) == expected
    private = build({"a_test@LIBA_PRIVATE"}, {"a_test": "LIBA_PRIVATE"})
    assert compare(private, build({"a_test@LIBA_PRIVATE"}, {})) == set(), "Nobody builds programs with it."


@pytest.mark.usefixtures("_same_types")
def test_rust_functions_do_not_count() -> None:
    """Their names have a hash that changes with the compiler. A name in C can start in the same way."""
    names = {"_RNvCs1234_7mycrate3foo", "_ZN4core3fmt5write17h0123456789abcdefE"}
    old = side(symbols=SYMBOLS | names | {"_RESULT"})
    listed = {("listed", "rust-symbol-gone", name) for name in names}
    assert compare(old, side()) == listed | {("fail", "symbol-gone", "_RESULT")}


@pytest.mark.usefixtures("_same_types")
def test_symbol_becomes_something_else() -> None:
    """A program that calls a function cannot use a variable of the same name. In assembler, the kind can be unknown."""

    def build(kinds: dict[str, str]) -> Side:
        result = side()
        result.libraries = [replace(result.libraries[0], elf=elf.Elf("liba.so.1", "ab12", SYMBOLS, kinds=kinds))]
        return result

    old = build({"a_open@LIBA_1": "function"})
    assert compare(old, build({"a_open@LIBA_1": "variable"})) == {("fail", "symbol-gone", "a_open@LIBA_1")}
    assert compare(old, build({})) == compare(build({}), old) == set()


@pytest.mark.usefixtures("_same_types")
def test_library_starts_to_use_symbol_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Programs that name no version find the default one. The other way around, RPM and the loader complain."""
    rows = ("LIBA_1|00|A|OBJECT", "a_open@@LIBA_2|1c|T|FUNC", "a_open@LIBA_1|1a|i|<OS specific>: 10")
    rows += ("a_old@LIBA_1|1b|D|OBJECT", "_init|1d|T|FUNC", "a_asm|1e|T|NOTYPE")
    listing = "\n".join(["Symbols from liba.so.1:", "", "Name  Value", *(f"{row}|04|  |.text" for row in rows)])
    texts = {"readelf": "0x05 (SYMTAB) 0x1\n0x0e (SONAME) Library soname: [liba.so.1]", "nm": listing}
    monkeypatch.setattr(elf, "_output", lambda tool, *_, **__: texts[tool])
    versioned = elf.read(Path("liba.so.1"))
    assert versioned
    assert versioned.symbols == {"a_open@LIBA_1", "a_open@LIBA_2", "a_old@LIBA_1", "a_asm"}
    assert versioned.defaults == {"a_open": "LIBA_2"}
    functions = dict.fromkeys(("a_open@LIBA_1", "a_open@LIBA_2"), "function")
    assert versioned.kinds == functions | {"a_old@LIBA_1": "variable"}

    old, new = side(symbols=frozenset({"a_open", "a_old", "a_asm"})), side()
    new.libraries = [Library("a-libs", "/usr/lib64/liba.so.1.0", versioned, Path("/none"))]
    assert {entry for entry in compare(old, new) if entry[0] != "listed"} == {("fail", "symbol-gone", "a_old")}
    assert ("fail", "symbol-gone", "a_open@LIBA_2") in compare(new, old)


def compile_library(directory: Path, *sources: str, options: tuple[str, ...] = ()) -> Path:
    """Compile a library with the types of the first source, but not of the others."""
    objects = []
    for number, text in enumerate(sources):
        source = directory / f"{number}.c"
        source.write_text(text, encoding="utf-8")
        objects.append(source.with_suffix(".o"))
        debug = [] if number else ["-g"]
        subprocess.run(["gcc", "-O2", "-fPIC", *debug, "-c", "-o", objects[-1], source], check=True)
    library = directory / "liba.so.1"
    subprocess.run(["gcc", "-shared", "-Wl,-soname,liba.so.1", *options, "-o", library, *objects], check=True)
    return library


@pytest.mark.skipif(not shutil.which("abidw"), reason="needs libabigail")
def test_functions_without_a_known_type(tmp_path: Path) -> None:
    """The compiler only describes one of two functions with the same code, and nothing without being asked."""
    first = """
    static int helper(int x) { return x + 1; }
    int other_name(int x) __attribute__((alias("helper")));
    int known(int x) { return x - 1; }
    int level = 4;
    """
    file = compile_library(tmp_path, first, "int undescribed(int x) { return x * 2; }")
    interface = elf.read(file)
    assert interface
    build = side()
    build.libraries = [Library("a-libs", "/usr/lib64/liba.so.1.0", interface, file)]
    coverage = libraries.Coverage(build, build, Surroundings())
    names = {"other_name", "known", "level", "undescribed"}
    assert names <= build.libraries[0].names
    assert {name for name in names if coverage.includes("", name)} == {"known", "level"}
    assert not coverage.includes("another", "known")
    assert coverage.problems == []


@pytest.mark.skipif(not shutil.which("abidw"), reason="needs libabigail")
@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("", "", set()),
        ("int api(int x)", "int api(double x)", {("fail", "abi-incompatible", "function int api(int)")}),
        ("int level", "long level", {("fail", "abi-incompatible", "int level")}),
        ("int origin(int x)", "int origin(double x)", {("fail", "abi-incompatible", "function int origin(int)")}),
        ("int old(int x)", "int old(double x)", {("fail", "abi-incompatible", "function int old(int)")}),
    ],
)
def test_symbols_that_get_a_version(
    tmp_path: Path, before: str, after: str, expected: set[tuple[str, str, str]]
) -> None:
    """Programs still find them, so their types matter. libabigail alone would take them for other symbols."""
    source = """
    int api(int x) { return (int) x; }
    int origin(int x) { return (int) x + 1; }
    int alias(int x) __attribute__((alias("origin")));
    int old(int x) { return (int) x + 2; }
    int level = 1;
    """
    sides = []
    for name, versions in (("old", "A_1 { global: old; };"), ("new", "A_1 { global: old; }; A_2 { global: *; };")):
        directory = tmp_path / name
        directory.mkdir()
        (directory / "a.map").write_text(versions, encoding="utf-8")
        text = source.replace(before, after) if name == "new" else source
        file = compile_library(directory, text, options=(f"-Wl,--version-script={directory / 'a.map'}",))
        interface = elf.read(file)
        assert interface
        build = side()
        build.libraries = [Library("a-libs", "/usr/lib64/liba.so.1.0", interface, file)]
        sides.append(build)
    assert {"api", "old@A_1"} <= sides[0].libraries[0].elf.symbols
    assert {"api@A_2", "old@A_1"} <= sides[1].libraries[0].elf.symbols
    outcome = run(*sides)
    assert outcome.unfinished == []
    found = {(KINDS[change.kind].level, change.kind, change.item) for change in outcome.changes}
    assert {entry for entry in found if entry[0] != "listed"} == expected


ONE_VERSION = "int api({} x) {{ return (int) x; }}"
TWO_VERSIONS = """
__attribute__((symver("api@A_1"))) int api_1({} x) {{ return (int) x; }}
__attribute__((symver("api@@A_2"))) int api_2({} x) {{ return (int) x + 1; }}
"""
FIRST = "A_1 { global: api; local: *; };"
BOTH = f"{FIRST} A_2 {{ global: api; }};"


@pytest.mark.skipif(not shutil.which("abidw"), reason="needs libabigail")
@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ((ONE_VERSION.format("int"), FIRST), (TWO_VERSIONS.format("int", "int"), BOTH), None),
        # No existing program uses the new version.
        ((ONE_VERSION.format("int"), FIRST), (TWO_VERSIONS.format("int", "double"), BOTH), None),
        # All of them use the old one, whatever the linker chooses from now on.
        ((ONE_VERSION.format("int"), FIRST), (TWO_VERSIONS.format("double", "int"), BOTH), "function int api(int)"),
        # The other way round: the old version is the default again.
        (
            (TWO_VERSIONS.format("int", "int"), BOTH),
            (TWO_VERSIONS.format("int", "int").replace("@@", "@").replace("@A_1", "@@A_1"), BOTH),
            None,
        ),
        (
            (TWO_VERSIONS.format("int", "int"), BOTH),
            (TWO_VERSIONS.format("double", "int").replace("@@", "@").replace("@A_1", "@@A_1"), BOTH),
            "function int api_1(int)",
        ),
    ],
)
def test_version_that_is_the_default_on_one_side(
    tmp_path: Path, before: tuple[str, str], after: tuple[str, str], expected: str | None
) -> None:
    """Existing programs keep using it, so its type matters. libabigail alone would take it for another symbol."""
    sides = []
    for name, (source, versions) in (("old", before), ("new", after)):
        directory = tmp_path / name
        directory.mkdir()
        (directory / "a.map").write_text(versions, encoding="utf-8")
        file = compile_library(directory, source, options=(f"-Wl,--version-script={directory / 'a.map'}",))
        interface = elf.read(file)
        assert interface
        build = side()
        build.libraries = [Library("a-libs", "/usr/lib64/liba.so.1.0", interface, file)]
        sides.append(build)
    assert "api@A_1" in sides[0].libraries[0].elf.symbols & sides[1].libraries[0].elf.symbols
    assert [build.libraries[0].elf.is_outdated("api@A_1") for build in sides] in ([False, True], [True, False])
    outcome = run(*sides)
    assert outcome.unfinished == []
    found = {(KINDS[change.kind].level, change.kind, change.item) for change in outcome.changes}
    assert {entry for entry in found if entry[0] != "listed"} == (
        {("fail", "abi-incompatible", expected)} if expected else set()
    )


@pytest.mark.parametrize(
    ("status", "reason"),
    [(1, "exit code 1, `no memory`"), (4, "exit code 3, `no memory`"), (-1, "it took too long")],
)
def test_library_that_nobody_can_describe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int, reason: str
) -> None:
    """Without a description of both builds, nobody knows whether a symbol with a new version has the same type."""
    sides = side(symbols=frozenset({"api"})), side(symbols=frozenset({"api@A_1"}))
    library = replace(sides[1].libraries[0], elf=elf.Elf("liba.so.1", "ab12", frozenset({"api@A_1"}), {"api": "A_1"}))
    tools = {"abidw": (status, "", "no memory"), "abidiff": (0, "", "")}
    monkeypatch.setattr(libraries, "_run_libabigail", lambda command, *_: tools[command[0]])
    old, new = ((replace(entry, file=tmp_path / "a.so"), sides[0]) for entry in (sides[0].libraries[0], library))
    changes, problem = libraries.compare_types(old, new, set())
    assert changes == set()
    assert problem == f"libabigail could not compare `liba.so.1`: {reason}."


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a compiler")
@pytest.mark.parametrize("options", [(), ("-no-pie",)])
def test_what_a_program_imports(tmp_path: Path, options: tuple[str, ...]) -> None:
    """A library can have the same symbol in several versions. A program has a copy of each variable that it uses."""
    names = "PUBLIC { global: api; level; local: *; }; INTERNAL { global: helper; secret; unused; } PUBLIC;"
    (tmp_path / "a.map").write_text(names, encoding="utf-8")
    source = "int level, secret, unused; int api(void) { return 1; } int helper(void) { return 2; }"
    library = compile_library(tmp_path, source, options=(f"-Wl,--version-script={tmp_path / 'a.map'}",))
    program = """
    extern int level, secret; int api(void); int helper(void); int own;
    int main(void) { return api() + helper() + level + secret + own; }
    """
    (tmp_path / "b.c").write_text(program, encoding="utf-8")
    subprocess.run(["gcc", *options, "-o", tmp_path / "b", tmp_path / "b.c", library], check=True)
    found = elf.imports([tmp_path / "b", tmp_path / "b.c"])
    expected = {"api@PUBLIC", "level@PUBLIC", "helper@INTERNAL", "secret@INTERNAL"}
    assert {symbol for symbol in found if symbol.endswith(("@PUBLIC", "@INTERNAL"))} == expected
    assert "own" not in {elf.plain(symbol) for symbol in found}
    assert {"api", "level", "helper", "secret", "unused"} <= elf.exports([library, tmp_path / "b.c"])
    assert "api" not in elf.exports([tmp_path / "b"])


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a compiler")
def test_what_a_static_library_needs(tmp_path: Path) -> None:
    """One part of it can have what another one needs."""
    for name, source in {
        "a": "int own(void); int api(void); extern int level; int run(void) { return own() + api() + level; }",
        "b": "int own(void) { return 1; }",
    }.items():
        (tmp_path / f"{name}.c").write_text(source, encoding="utf-8")
        subprocess.run(["gcc", "-c", "-o", tmp_path / f"{name}.o", tmp_path / f"{name}.c"], check=True)
    subprocess.run(["ar", "rc", tmp_path / "liba.a", tmp_path / "a.o", tmp_path / "b.o"], check=True)
    assert elf.static_imports(tmp_path / "liba.a") == {"api", "level"}


@pytest.mark.parametrize("tool", ["nm", "readelf"])
@pytest.mark.parametrize(
    ("script", "reason"),
    [
        ("echo ' U api'; kill -KILL $$", "it probably needed too much memory"),
        ("echo ' U api'; kill -SEGV $$", "exit code -11"),
        ("echo ' U api'; echo 'memory exhausted' >&2; exit 1", "exit code 1, `memory exhausted`"),
        ("echo 'no symbols: file format not recognized' >&2; exit 1", "exit code 1, `no symbols: file format not"),
        ("echo 'a: no symbols' >&2; exit 1", ""),
        # It said that about one part of an archive, and never got to the others.
        ("echo ' U api'; echo 'a.a(b.o): no symbols' >&2; kill -KILL $$", "it probably needed too much memory"),
        # An archive can have parts for other machines. The rest is read.
        ("echo 'a.a(b.o): file format not recognized' >&2", ""),
        ("exit 0", ""),
    ],
)
def test_tool_that_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tool: str, script: str, reason: str) -> None:
    """Then a list of symbols is too short, and nobody would see who uses a lost one."""
    for name in ("nm", "readelf"):
        (tmp_path / name).write_text(f"#!/bin/sh\n{script if name == tool else ''}\n", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    program = tmp_path / "program"
    program.write_bytes(elf.MAGIC)
    if reason:
        with pytest.raises(UnfinishedError, match=re.escape(f"`{tool}` could not read `program`: {reason}")):
            elf.imports([program])
    else:
        assert elf.imports([program]) == set()


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a compiler")
def test_files_that_use_no_library(tmp_path: Path) -> None:
    """The real tools complain about them, or even fail."""
    (tmp_path / "a.c").write_text("void _start(void) {}", encoding="utf-8")
    static = ["gcc", "-static", "-nostdlib", "-o", tmp_path / "static", tmp_path / "a.c"]
    subprocess.run(static, check=True)
    files = {"empty": b"", "script": b"INPUT(-lm)\n"}
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
    paths = [tmp_path / name for name in ("static", *files)]
    assert elf.imports(paths) == elf.exports(paths) == set()
    assert {name: elf.static_imports(tmp_path / name) for name in files} == {name: set() for name in files}


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a compiler")
def test_damaged_files(tmp_path: Path) -> None:
    """The loader does not read the section headers, so such a program still starts. But the tools need them."""
    (tmp_path / "a.c").write_text("int api(void); int main(void) { return !&api; }", encoding="utf-8")
    subprocess.run(["gcc", "-Wl,--unresolved-symbols=ignore-all", "-o", tmp_path / "a", tmp_path / "a.c"], check=True)
    content = bytearray((tmp_path / "a").read_bytes())
    # Where the section headers start.
    content[40:48] = (1 << 40).to_bytes(8, "little")
    (tmp_path / "a").write_bytes(content)
    assert subprocess.run([tmp_path / "a"], check=False).returncode in {0, 1}
    (tmp_path / "a.a").write_bytes(b"!<arch>\ngarbage")
    for read, name in ((lambda path: elf.imports([path]), "a"), (elf.static_imports, "a.a")):
        with pytest.raises(UnfinishedError, match=f"`nm` could not read `{name}`: exit code 1"):
            read(tmp_path / name)


@pytest.mark.parametrize(
    "line",
    [
        "0000000000003020  0000000700000005 R_X86_64_COPY          0000000000003020 level@A_1 + 0",
        "000000020010  000300000400 R_AARCH64_COPY    0000000000020010 level@A_1 + 0",
    ],
)
def test_copy_of_a_variable_on_both_architectures(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, line: str) -> None:
    """The tests only have a compiler for one of them."""
    output = {"nm": [], "readelf": [line, line.replace("COPY", "GLOB_DAT").replace("level", "other")]}
    monkeypatch.setattr(elf, "_lines", lambda tool, *_: output[tool])
    (tmp_path / "a").write_bytes(elf.MAGIC)
    assert elf.imports([tmp_path / "a"]) == {"level@A_1"}


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a compiler")
def test_library_with_an_odd_note(tmp_path: Path) -> None:
    """Its alignment makes readelf fail, but the library is fine. Some builds of Qt are like that."""
    source = """
    int a_open;
    asm(".section .note.odd, \\"a\\", %note; .balign 16; .long 4, 4, 1; .asciz \\"Odd\\"; .long 0");
    """
    (tmp_path / "a.c").write_text(source, encoding="utf-8")
    library = tmp_path / "liba.so.1"
    options = ["-shared", "-fPIC", "-Wl,--build-id", "-Wl,-soname,liba.so.1"]
    subprocess.run(["gcc", *options, "-o", library, tmp_path / "a.c"], check=True)
    interface = elf.read(library)
    assert interface
    assert interface.build_id
    assert interface.symbols == {"a_open"}


PLAIN, VERSIONED, PLUGIN = "/usr/lib64/liba.so", "/usr/lib64/liba.so.1", "/usr/lib64/a/plugin.so"
LINKED, OWN = "/usr/lib64/a.so", "/usr/lib64/own/liba.so"
HEADER, CONFIG = "/usr/include/a.h", "/usr/lib64/pkgconfig/a.pc"
SCRIPT = f"GROUP ( {VERSIONED} AS_NEEDED ( libother.a ) )"


@pytest.mark.usefixtures("_same_types")
@pytest.mark.parametrize(
    ("packages", "needed", "level"),
    [
        # A -devel package has a link or a linker script.
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: "-> liba.so.1"}}, "", "fail"),
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: SCRIPT}}, "", "fail"),
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: "GROUP(AS_NEEDED(liba.so.1))"}}, "", "fail"),
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: "GROUP ( AS_NEEDED ( libb.so.1 ) liba.so.1 )"}}, "", "fail"),
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: 'INPUT ( "liba.so.1" )'}}, "", "fail"),
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: "INPUT ( -l:liba.so.1 )"}}, "", "fail"),
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: "INPUT(libb.so.1) GROUP(/lib64/liba.so.1)"}}, "", "fail"),
        ({"a-libs": {PLAIN: ""}, "a-devel": {"/usr/lib64/own/libb.so": "INPUT(-la)"}}, "", "fail"),
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: "/* liba.so.1 */ INPUT ( libb.so.1 )"}}, "", "listed"),
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: "INPUT ( /* liba.so.1 */ libb.so.1 )"}}, "", "listed"),
        # The script can have another name than the link, be in another package, and name a further script.
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: "-> a.ld", "/usr/lib64/a.ld": SCRIPT}}, "", "fail"),
        ({"a-libs": {VERSIONED: "", "/usr/lib64/a.ld": SCRIPT}, "a-devel": {PLAIN: "-> a.ld"}}, "", "fail"),
        (
            {
                "a-libs": {VERSIONED: "", LINKED: "INPUT(a.ld)", "/usr/lib64/a.ld": SCRIPT},
                "a-devel": {PLAIN: "-> a.so"},
            },
            "",
            "fail",
        ),
        ({"a-libs": {VERSIONED: ""}, "a-devel": {PLAIN: "-> b.so.1", "/usr/lib64/a.ld": SCRIPT}}, "", "listed"),
        # Two packages can have different links at the same place, and links can lead nowhere.
        (
            {"a": {LINKED: "-> gone.so"}, "b": {LINKED: "-> liba.so.1", VERSIONED: ""}, "a-devel": {PLAIN: "-> a.so"}},
            "",
            "fail",
        ),
        ({"a": {LINKED: "-> liba.so", VERSIONED: ""}, "a-devel": {PLAIN: "-> a.so"}}, "", "listed"),
        # pkg-config names it, for all other software and not only for static linking.
        ({"a-libs": {PLAIN: ""}, "a-devel": {HEADER: "", CONFIG: "Name: a\nLibs: -L${libdir} -la"}}, "", "fail"),
        ({"a-libs": {PLAIN: ""}, "a-devel": {HEADER: "", CONFIG: "Libs: -lb\nLibs.private: -la"}}, "", "listed"),
        # The library can be in a directory of its own, and then pkg-config has to name that too.
        ({"a": {OWN: "", CONFIG: "libdir=/usr/lib64\nown = ${libdir}/own\nLibs: -L${own} -la"}}, "", "fail"),
        ({"a": {OWN: "", CONFIG: 'Libs: -lb \\\n "-L${pcfiledir}/../own" -la'}}, "", "fail"),
        ({"a": {OWN: "", CONFIG: "libdir=/usr/lib64\nLibs: -L${libdir} -la"}}, "", "listed"),
        # It can also name the file, with or without its directory.
        ({"a": {VERSIONED: "", CONFIG: "Libs: -l:liba.so.1"}}, "", "fail"),
        ({"a": {VERSIONED: "", CONFIG: "Libs: -l:liba.so.2"}}, "", "listed"),
        ({"a": {OWN: "", CONFIG: "Libs: -L/usr/lib64/own -l:liba.so"}}, "", "fail"),
        ({"a": {VERSIONED: "", CONFIG: "libdir=/usr/lib64\nLibs: -lm ${libdir}/liba.so.1 -lb"}}, "", "fail"),
        ({"a": {VERSIONED: "", CONFIG: "libdir=/usr/lib64/own\nLibs: ${libdir}/liba.so.1"}}, "", "listed"),
        # The compiler can hand all of that to the linker.
        ({"a": {VERSIONED: "", CONFIG: "Libs: -Wl,-l:liba.so.1"}}, "", "fail"),
        ({"a": {PLAIN: "", CONFIG: "Libs: -lm -Wl,--push-state,--as-needed,-la,--pop-state"}}, "", "fail"),
        ({"a": {OWN: "", CONFIG: "own=/usr/lib64/own\nLibs: -Wl,-L${own} -Wl,-z,now,-la"}}, "", "fail"),
        ({"a": {OWN: "", CONFIG: "Libs: -Wl,-L,/usr/lib64/own,-l,a"}}, "", "fail"),
        ({"a": {VERSIONED: "", CONFIG: "libdir=/usr/lib64\nLibs: -Wl,--no-as-needed,${libdir}/liba.so.1"}}, "", "fail"),
        ({"a": {OWN: "", CONFIG: "Libs: -Wl,-rpath,/usr/lib64/own -la"}}, "", "listed"),
        # The headers are in the same package. That counts for libraries in any directory, but not for plugins.
        ({"a": {VERSIONED: "", PLAIN: "-> liba.so.1", HEADER: ""}}, "", "fail"),
        ({"a": {VERSIONED: "", HEADER: ""}}, "", "fail"),
        ({"a": {"/usr/lib64/vendor/liba.so.1": "", HEADER: ""}}, "", "fail"),
        ({"a": {PLUGIN: "", HEADER: ""}}, "", "listed"),
        # Another component needs it. For Haskell, that does not count.
        ({"a": {VERSIONED: ""}}, "liba.so.1", "fail"),
        ({"a": {VERSIONED: ""}}, "", "listed"),
        ({"a": {"/usr/lib64/libHSa.so": ""}}, "libHSa.so", "listed"),
    ],
)
def test_public_libraries(tmp_path: Path, packages: dict[str, dict[str, str]], needed: str, level: str) -> None:
    """A library is public if others can or do link to it. What it loses is only listed otherwise."""
    found: list[Package] = []
    old, new = Side(found, tmp_path), Side(found, tmp_path)
    for name, texts in packages.items():
        files = {}
        for path, text in texts.items():
            link = text.removeprefix("-> ") if text.startswith("-> ") else ""
            files[path] = File(LINK if link else LIBRARY, link=link)
            if ".so" in path and not text:
                for build, symbols in ((old, SYMBOLS), (new, SYMBOLS - {"a_open@LIBA_1"})):
                    build.libraries.append(Library(name, path, elf.Elf("", "ab12", symbols), Path("/none")))
            elif not link:
                target = tmp_path / name / path.lstrip("/")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
        found.append(Package(name, "1", "1", files=files))
    changes = compare(old, new, Surroundings(needed=needed))
    assert {(entry[0], entry[2]) for entry in changes} == {(level, "a_open@LIBA_1")}


CROSS, SMALL = "/usr/arm-linux/sys-root/usr/lib64/liba.so.1", "/usr/lib/liba.so.1"
FIRST, SECOND = "/usr/lib64/first/liba.so.1", "/usr/lib64/second/liba.so.1"


@pytest.mark.usefixtures("_same_types")
@pytest.mark.parametrize(
    ("paths", "others", "expected"),
    [
        # Only a cross compiler uses this copy, and 32-bit programs have a loader of their own.
        ([VERSIONED, CROSS, SMALL], {}, [VERSIONED, SMALL]),
        # The loader or the linker knows one of the directories.
        ([FIRST, SECOND], {"/etc/ld.so.conf.d/a.conf": "/usr/lib64/second"}, [SECOND]),
        ([FIRST, SECOND], {"/usr/lib64/pkgconfig/a.pc": "Libs: -L/usr/lib64/first -l:liba.so.1"}, [FIRST]),
        # Programs find these through a path of their own.
        ([FIRST, SECOND], {}, [FIRST, SECOND]),
        ([CROSS], {}, [CROSS]),
    ],
)
def test_copies_of_a_library_that_others_need(
    tmp_path: Path, paths: list[str], others: dict[str, str], expected: list[str]
) -> None:
    """Others only ask for a name. A copy that no program loads is private, and may have no debug information."""
    for path, text in others.items():
        (tmp_path / "a" / path.lstrip("/")).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "a" / path.lstrip("/")).write_text(text, encoding="utf-8")
    package = Package("a", "1", "1", files=dict.fromkeys([*paths, *others], File(LIBRARY)))
    copies = [
        Library("a", path, elf.Elf("liba.so.1", "", SYMBOLS | {f"a_{number}"}), Path("/none"))
        for number, path in enumerate(paths)
    ]
    build = Side([package], tmp_path, libraries=copies)
    found = libraries.public_libraries(build, Surroundings(needed="liba.so.1"))
    assert [library.path for library in found] == expected
    # Another component of the same PR has a library with this name in the usual place.
    build.libraries = [*copies, replace(copies[0], path=VERSIONED, component="b")]
    rest = [library.path for library in libraries.public_libraries(build, Surroundings(needed="liba.so.1"))]
    assert rest == [*expected, VERSIONED]
    # What only one of the copies exports is not new in it.
    assert compare(build, build) == set()


@pytest.mark.parametrize(
    ("package", "path", "expected"),
    [
        ("SymCrypt", "/usr/include/symcrypt.h", True),
        ("libstdc++-devel", "/usr/include/c++/15/vector", True),
        ("glib2-devel", "/usr/lib64/glib-2.0/include/glibconfig.h", True),
        ("nodejs-devel", "/usr/include/node/config.gypi", False),
        ("krb5-tests-devel", "/usr/share/krb5-tests/x86_64/patchlevel.h", False),
        ("tool", "/usr/lib64/tool/plugin.h", False),
    ],
)
def test_public_headers(package: str, path: str, *, expected: bool) -> None:
    """They are in the usual place, in any package. A -devel package can have some for one architecture elsewhere."""
    assert libraries.is_header(Package(package, "1", "1"), path) == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/usr/lib64/llvm/include/clang/Attr.h", True),
        ("/usr/lib64/llvm/include/clang/AttrImpl.inc", True),
        ("/usr/lib64/llvm/include/c++/v1/stdexcept", True),
        ("/usr/lib64/llvm/include/c++/v1/experimental/memory", True),
        ("/usr/lib64/llvm/include/clang-c.txt", False),
        ("/usr/lib64/llvm/lib/plugin.inc", False),
        ("/usr/share/llvm/AttrImpl.inc", False),
    ],
)
def test_files_next_to_headers(path: str, *, expected: bool) -> None:
    """Some names are only in files that do not look like headers."""
    headers = ("/usr/lib64/llvm/include/clang/Attr.h", "/usr/lib64/llvm/include/c++/v1/stdio.h")
    package = Package("llvm-devel", "1", "1", files=dict.fromkeys((*headers, path), File(LIBRARY)))
    assert libraries.near_headers(package)(path) == expected
    assert libraries.is_wanted(package)(path) == expected


def test_targets_of_links() -> None:
    """Only links for the linker count, but these can lead to further links, also in a circle."""
    links = {"/usr/lib64/liba.so": "../lib/a", "/usr/lib/a": "/usr/lib64/a.ld", "/usr/bin/a": "b"}
    circle = {"/usr/lib64/libb.so": "libc.so", "/usr/lib64/libc.so": "libb.so"}
    # Another package has a different link at the same place.
    other = {"/usr/lib64/liba.so": "b.ld"}
    packages = [
        Package("a", "1", "1", files={p: File(LINK, link=to) for p, to in part.items()})
        for part in (links, circle, other)
    ]
    targets = libraries.link_targets(packages)
    assert targets == {"/usr/lib/a", "/usr/lib64/a.ld", "/usr/lib64/b.ld", *circle}
    assert libraries.is_wanted(packages[0], targets)("/usr/lib64/a.ld")
    assert not libraries.is_wanted(packages[0], targets)("/usr/bin/b")


def test_texts_next_to_headers(tmp_path: Path) -> None:
    """A library contains the names of all its symbols, so it must not count as a text."""
    contents = {"a.h": b"int a;", "a.inc": b"int b; // \xe4", "liba.so": b"\x7fELF\2\1\1\0init_list\0", "gone.h": None}
    package = Package("a", "1", "1", files={f"/usr/include/{name}": File(LIBRARY) for name in contents})
    for name, content in contents.items():
        path = tmp_path / "a/usr/include" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if content is not None:
            path.write_bytes(content)
    found = Side([package], tmp_path).near_headers(package)
    assert found == {"/usr/include/a.h": "int a;", "/usr/include/a.inc": "int b; // \ufffd"}


def test_headers_of_a_package(tmp_path: Path) -> None:
    """Links are not unpacked, but programs can include them too. A package that only names a header has none."""
    entries = {
        "a.h": File(LIBRARY),
        "a/a.h": File(LINK, link="../a.h"),
        "a": File(0o040755),
        "b.h": File(LIBRARY, ghost=True),
    }
    package = Package("a-devel", "1", "1", files={f"/usr/include/{path}": file for path, file in entries.items()})
    file = tmp_path / "a-devel/usr/include/a.h"
    file.parent.mkdir(parents=True)
    file.write_text("int a;", encoding="utf-8")
    assert Side([package], tmp_path).headers(package) == {"/usr/include/a.h": "int a;", "/usr/include/a/a.h": None}


@pytest.mark.usefixtures("_same_types")
def test_library_without_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    """One like libpython3.so only loads another library. It has no types that could be compared."""
    monkeypatch.setattr(elf, "has_types", lambda _: False)
    empty = side(symbols=frozenset())
    assert run(empty, empty).unfinished == []
    assert run(side(), side()).unfinished


@pytest.mark.parametrize(
    ("status", "report", "expected"),
    [
        (0, "", set()),
        (4, OTHER, {("review", "abi-changed")}),
        (12, INCOMPATIBLE + OTHER, {("fail", "abi-incompatible"), ("review", "abi-changed")}),
        (4, INCOMPATIBLE, {("review", "abi-changed")}),
        (12, "something that nobody foresaw", {("fail", "abi-incompatible")}),
        (12, "1 Removed function:\n\n  [D] 'function int a_what()'", {("fail", "abi-incompatible")}),
        (4, "something that nobody foresaw", {("review", "abi-changed")}),
    ],
)
def test_exit_code_of_abidiff_decides(
    monkeypatch: pytest.MonkeyPatch, status: int, report: str, expected: set[tuple[str, str]]
) -> None:
    """Bit 8 is an incompatible change and bit 4 any other, whatever the report looks like."""
    monkeypatch.setattr(elf, "has_types", lambda _: True)
    monkeypatch.setattr(libraries, "_run_abidiff", lambda *_, **__: (status, report))
    assert {entry[:2] for entry in compare(side(), side())} == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [("a_open", ("fail", "abi-incompatible", "int a_open")), ("a_test", ("listed", "abi-internal", "int a_test"))],
)
def test_variable_of_a_hidden_type_grows(
    monkeypatch: pytest.MonkeyPatch, name: str, expected: tuple[str, str, str]
) -> None:
    """Programs have a copy of it in the old size, even if no header shows its type. Private ones do not count."""
    heading = "1 variable with incompatible sub-type changes:"
    report = f"{heading}\n\n  [C] 'int {name}' was changed at a.c:1:1:\n    size of symbol changed from 4 to 8"
    monkeypatch.setattr(elf, "has_types", lambda _: True)
    monkeypatch.setattr(libraries, "_run_abidiff", lambda *_, filters="": (0, "") if filters else (12, report))
    assert compare(side(), side()) == {expected}


NOTE = "Please note that the {} of this function is {}"


@pytest.mark.parametrize(
    ("what", "details", "expected"),
    [
        ("function int a_open(point)", "a parameter changed", {"a_open@LIBA_1", "a_open@LIBA_2"}),
        # The source has another name for it, or the library has several.
        ("function int a_open_impl(int)", NOTE.format("exported symbol", "a_open@@LIBA_1"), {"a_open@LIBA_1"}),
        (
            "function int a_impl(int)",
            NOTE.format("symbol", "a_open@@LIBA_1")
            + "\n     and it aliases symbols: a_close@@LIBA_1, a_test@LIBA_PRIVATE",
            {"a_open@LIBA_1", "a_close@LIBA_1", "a_test@LIBA_PRIVATE"},
        ),
        ("const char a_open[105]", "size of symbol changed from 105 to 106", {"a_open@LIBA_1", "a_open@LIBA_2"}),
        ("int a_open_too", "size of symbol changed from 4 to 8", set()),
        ("method virtual bool a::list<int>::operator<<(a::item&) const", "", {"_ZNK1a4listIiElsERNS_4itemE"}),
        ("method std::string a::item::name() const", "", {"_ZNK1a4item4nameB5cxx11Ev"}),
        ("method a::item::item(int)", "", {"_ZN1a4itemC1Ei", "_ZN1a4itemC2Ei"}),
        ("method b::a::item::item(int)", "", set()),
    ],
)
def test_symbols_of_a_change(what: str, details: str, expected: set[str]) -> None:
    """They are needed to find users, so what has no exported name must not look like an unused function."""
    cpp = {"_ZNK1a4listIiElsERNS_4itemE", "_ZNK1a4item4nameB5cxx11Ev", "_ZN1a4itemC1Ei", "_ZN1a4itemC2Ei"}
    library = side(symbols=SYMBOLS | cpp | {"a_open@LIBA_2"}).libraries[0]
    assert libraries.symbols_in(library, [(what, details)]) == [libraries.Named(expected)]


GET = ("_ZNK3box3getEi", "_ZNK3box3getEl", "_ZN3box3getEl", "_ZNK3box3getEPK4item", "_ZNK3box3getEiPFviE")
TEXTS = ("_ZNK3box3getERKNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEEE", "_ZNK3box3getESt6vectorI4itemSaIS1_EE")


@pytest.mark.parametrize(
    ("parameters", "expected"),
    [
        ("(int) const", GET[:1]),
        ("(long int) const", GET[1:2]),
        ("(long int)", GET[2:3]),
        ("(const item*) const", GET[3:4]),
        ("(int, void (int)*) const", GET[4:5]),
        ("(const std::string&) const", TEXTS[:1]),
        ("(std::vector<item,std::allocator<item>>) const", TEXTS[1:]),
        # An alias of a type, so it can be any function with one parameter.
        ("(size_t) const", (*GET[:4], *TEXTS)),
        ("(size_t, handler) const", GET[4:5]),
        ("(size_t, size_t, size_t)", (*GET, *TEXTS)),
    ],
)
def test_function_with_several_variants(parameters: str, expected: tuple[str, ...]) -> None:
    """The report must not blame those that did not change, or say that it does not know."""
    library = side(symbols=frozenset({*GET, *TEXTS, "_ZNK3box8get_moreEi"})).libraries[0]
    [found] = libraries.symbols_in(library, [(f"method int box::get{parameters}", "")])
    assert found == libraries.Named(set(expected), is_certain=len(expected) == 1)


STATIC = """Functions changes summary: 0 Removed, 2 Changed, 0 Added functions

2 functions with incompatible sub-type changes:

  [C] 'method {0}' at a.cpp:7:1 has some sub-type changes:
    'method {0}'  at a.cpp:7:1 became non-static
    parameter 0 of type 'a::item*' was added
{1}
  [C] 'function a::item* a_open()' at a.cpp:9:1 has some sub-type changes:
    return type changed:
      in pointed to type 'class a::item' at a.h:2:1:
        1 member function changes (3 filtered):
          'method {0}' has some sub-type changes:
            'method {0}'  at a.cpp:7:1 became non-static
            parameter 0 of type 'a::item*' was added
"""
SECOND = "    parameter 2 of type 'int' was removed"


@pytest.mark.parametrize(
    ("method", "more", "name"),
    [
        ("virtual a::item::~item(void)", "", "a..item...item"),
        ("a::item::item(int)", "", "a..item..item"),
        ("a::list<int, b>::~list(void)", "", "a..list.int..b....list"),
        # The symbol names all parameters except for the object, so it would be another one with an int more.
        ("void a::item::open(int, int)", SECOND, "a..item..open"),
        # This can be true, and the symbol does not show it.
        ("void a::item::open(int)", "", None),
    ],
)
def test_method_that_libabigail_misread(
    monkeypatch: pytest.MonkeyPatch, method: str, more: str, name: str | None
) -> None:
    """A destructor is never static. Such an entry is left out, but the check looks at everything else again."""
    found: list[str] = []

    def run_abidiff(*_: object, filters: str = "") -> tuple[int, str]:
        found.append(filters)
        return (4, OTHER) if "change_kind" in filters else (12, STATIC.format(method, more))

    monkeypatch.setattr(elf, "has_types", lambda _: True)
    monkeypatch.setattr(libraries, "_run_abidiff", run_abidiff)
    changes = {(change.kind, change.item) for change in run(side(), side()).changes}
    if name:
        assert changes == {("abi-changed", "function void a_close(state*)")}
        assert f"name_regexp = ^({name})$\n" in found[1]
        pair = (side().libraries[0], side())
        assert libraries.affected_symbols(pair, pair, set())["abi-incompatible"] == []
    else:
        assert ("abi-incompatible", f"method {method}") in changes
        assert not any("change_kind" in filters for filters in found)


LEAVES = """Leaf changes summary: 1 artifact changed

'struct item at a.cpp:3:1' changed:
  type size changed from 32 to 128 (in bits)
  2 impacted interfaces:
    function void a_open(item*)
    function int a_close(const item*)

"""


def test_crash_while_looking_for_everything_that_a_change_reaches(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other mode of abidiff finds the same functions, but not what is wrong with each of them."""
    answers = {"--redundant": (-6, ""), "--leaf-changes-only": (4, LEAVES)}
    monkeypatch.setattr(libraries, "_run_abidiff", lambda _old, _new, option, *_, **__: answers[option])
    build = side(symbols=frozenset({"a_open", "a_close", "a_test"}))
    pair = (build.libraries[0], build)
    expected = [libraries.Named({"a_open"}), libraries.Named({"a_close"})]
    assert libraries.affected_symbols(pair, pair, set()) == {"abi-incompatible": expected, "abi-changed": expected}


@pytest.mark.usefixtures("_same_types")
def test_components_are_kept_apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two components of one PR have nothing to do with each other: the headers and pkg-config files are their own."""
    found: list[str] = []
    monkeypatch.setattr(libraries, "_run_abidiff", lambda *_, filters="": found.append(filters) or (4, OTHER))
    b = Package("b-devel", "1", "1", source="b-1-1.src.rpm", files={HEADER: File(LIBRARY), CONFIG: File(LIBRARY)})
    config = tmp_path / b.name / CONFIG.lstrip("/")
    config.parent.mkdir(parents=True)
    config.write_text("Libs: -la", encoding="utf-8")
    old, new = (replace(side(symbols=frozenset({"a_open"}), devel=devel), root=tmp_path) for devel in (True, True))
    for build in (old, new):
        build.packages.append(b)
    run(old, new)
    assert found == [""], "Without headers, every type of the first component is public."
    alone = replace(side(devel=False), root=tmp_path)
    alone.packages.append(b)
    alone.libraries[0] = replace(alone.libraries[0], path=PLAIN)
    alone.packages[0].files[PLAIN] = File(LIBRARY)
    assert libraries.public_libraries(alone, Surroundings()) == []


def test_filters_for_abidiff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Private versions are left out, unless another component needs them. So are types that no header defines."""
    found: list[str] = []
    monkeypatch.setattr(elf, "has_types", lambda _: True)
    monkeypatch.setattr(libraries, "_run_abidiff", lambda *_, filters="": found.append(filters) or (4, OTHER))
    old, new = side(), side(symbols=SYMBOLS | {"a_new@liba_internal_1.2"})
    run(old, new)
    assert found[0] == ""
    assert "^(LIBA_PRIVATE|liba_internal_1.2)$" in found[1]
    assert "source_location" not in found[1]
    for build in (old, new):
        build.packages[1].files["/usr/include/a.h"] = File(LIBRARY)
    run(old, new, Surroundings(needed="liba.so.1", versions={"LIBA_PRIVATE"}))
    assert "^(liba_internal_1.2)$" in found[3]
    assert "source_location_not_in = a.h\n" in found[3]


@pytest.mark.parametrize("status", [-1, 1, 2, 5, -11])
def test_failing_abidiff_is_no_result(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    """A tool that fails, crashes or takes too long must not look like a compatible library."""
    monkeypatch.setattr(elf, "has_types", lambda _: True)
    monkeypatch.setattr(libraries, "_run_abidiff", lambda *_, **__: (status, "a problem"))
    outcome = run(side(), side())
    assert not outcome.changes
    assert len(outcome.unfinished) == 1


@pytest.mark.parametrize("present", ["old", "new"])
def test_missing_debug_information_is_no_result(monkeypatch: pytest.MonkeyPatch, present: str) -> None:
    """Without types on either side, abidiff would miss changes and still report success."""
    monkeypatch.setattr(elf, "has_types", lambda path: path.is_relative_to(present))
    monkeypatch.setattr(libraries, "_run_abidiff", lambda *_, **__: (0, ""))
    outcome = run(side(debug="old"), side(debug="new"))
    assert len(outcome.unfinished) == 1
