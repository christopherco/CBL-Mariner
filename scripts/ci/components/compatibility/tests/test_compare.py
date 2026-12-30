# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test how differences are attributed to the pull request.

This needs the tools of the comparison, so it only runs in its container.
"""

from __future__ import annotations

import json
import shutil
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
import report
import verdict
from elf import Elf
from libraries import Library, Named, Outcome, Side
from packages import File, Package
from problems import UnfinishedError
from rules import Change, group

if TYPE_CHECKING:
    from pathlib import Path

compare = pytest.importorskip("compare")
inputs = pytest.importorskip("inputs")
selftest = pytest.importorskip("selftest")
users = pytest.importorskip("users")

OLD = Change("file-gone", "tool", "", "/usr/bin/tool")
NEW = Change("file-gone", "tool", "", "/usr/bin/tool-ng")
LOW = Change("version-not-higher", "tool", "", "1-2 -> 1-1")
LISTED = Change("file-added", "tool", "", "/usr/share/tool")


def run(
    monkeypatch: pytest.MonkeyPatch, before: Outcome | None, *after: Change
) -> tuple[list[str], list[str], list[str]]:
    """Run a check that finds these changes. Return the kinds that count, that 4.0 already has, and the problems."""
    outcomes = {"after": Outcome(set(after)), "before": before}
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "metadata", lambda _, side: outcomes[side])
    data = SimpleNamespace(built={"after": {"tool"}, "before": {"tool"} if before else set()}, others=[])
    result = compare.run(data, "metadata")
    findings, existing = ([item[0] for f in result[key] for item in f["items"]] for key in ("findings", "existing"))
    return findings, existing, result["unfinished"]


def test_differences_that_4_0_already_has(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only what the build without the pull request does not have counts."""
    without = Outcome({OLD, LISTED})
    assert run(monkeypatch, without, OLD, NEW, LISTED) == ([NEW.item], [OLD.item], [])


def test_version_always_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody can update to this build, whoever caused that."""
    assert run(monkeypatch, Outcome({LOW}), LOW) == ([LOW.item], [], [])


def test_without_control_everything_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """If 4.0 alone does not build, nothing can be told apart."""
    assert run(monkeypatch, None, OLD) == ([OLD.item], [], [])


IMPORTS = {"gdal": {"printbuf_memappend", "free"}, "ndctl": {"printbuf_new"}}
JSONC = "libjson-c.so.5"
PRIVATE = {
    Change("private-symbol-gone", "json-c", JSONC, f"{name}@JSONC_PRIVATE")
    for name in ("printbuf_memappend", "array_list_del_idx")
}


@pytest.fixture
def json_c(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """Describe json-c and what other packages need from it. Any other package must not be downloaded."""

    def download(packages: list[Any], directory: Path) -> list[Path]:
        paths = [directory / package.name for package in packages]
        for path in paths:
            path.touch()
        return paths

    monkeypatch.setattr(users.repositories, "download_packages", download)
    monkeypatch.setattr(users.rpms, "imports", lambda path: dict.fromkeys(IMPORTS[path.name], False))
    (tmp_path / "users").mkdir()
    needed = {"gdal": {"", "JSONC_PRIVATE"}, "ndctl": {"", "JSONC_PRIVATE"}, "bind": {"", "JSONC_0.15"}}
    package = Package("json-c", "0.18", "1", source="json-c-0.18-1.src.rpm")
    symbols = frozenset({"json_new@JSONC_0.15", *(change.item for change in PRIVATE)})
    library = Library("json-c", f"/usr/lib64/{JSONC}", Elf(JSONC, "", symbols), tmp_path, "json-c")
    sides = [Side([package], tmp_path / "unpacked", libraries=[library]) for _ in range(2)]
    return SimpleNamespace(
        solver=SimpleNamespace(users=lambda _: needed, dependents=lambda _: {*needed}),
        others=[SimpleNamespace(name=name) for name in needed],
        pair=lambda _: sides,
        work=tmp_path,
        built={"after": {"json-c"}},
    )


def test_private_symbol_that_another_component_uses(json_c: SimpleNamespace) -> None:
    """It counts like a public one. Packages that do not need its version are not even downloaded."""
    found = {(change.kind, change.item) for change in users.Users(json_c).promote(PRIVATE)}
    assert found == {
        ("symbol-gone", "printbuf_memappend@JSONC_PRIVATE"),
        ("private-symbol-gone", "array_list_del_idx@JSONC_PRIVATE"),
    }


@pytest.mark.parametrize(
    ("imported", "expected"),
    [
        ({"printbuf_memappend@JSONC_PRIVATE", "free@GLIBC_2.2.5"}, {"printbuf_memappend@JSONC_PRIVATE"}),
        ({"printbuf_memappend"}, {"printbuf_memappend@JSONC_PRIVATE"}),
        ({"printbuf_memappend@JSONC_0.15", "helper@JSONC_PRIVATE"}, set()),
    ],
)
def test_symbol_with_two_versions(
    json_c: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, imported: set[str], expected: set[str]
) -> None:
    """Who only uses the other version of a lost symbol is not affected."""
    # For a package that is linked to the library, it does not matter whether it has such a symbol itself.
    monkeypatch.setattr(users.rpms, "imports", lambda _: dict.fromkeys(imported, False))
    changes = users.Users(json_c).promote(PRIVATE)
    assert {change.item for change in changes if change.kind == "symbol-gone"} == expected


def described(name: str, *files: str, needs: str = "rtld(GNU_HASH)") -> SimpleNamespace:
    """Describe a published package like the metadata of a repository."""
    entries = [("", "/usr/lib64/dirsrv/", file) for file in files]
    return SimpleNamespace(name=name, files=entries, requires=[(needs, None, None, None, None, False)])


@pytest.fixture
def slapd(json_c: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """Describe a server with a library that has no versions, and packages with plugins for it."""
    used = {"tool": {"log"}, "plugin": {"log", "own"}, "module": {"get", "log@OTHER"}, "old": {"log@OTHER"}}
    # The first one of these gets the function from its own server, and the other one from a similar library.
    used |= {"rival": {"log"}, "wide": {"log", "get"}}
    monkeypatch.setattr(users.rpms, "imports", lambda path: dict.fromkeys(used[path.name], path.name != "rival"))
    [library] = json_c.pair("after")[0].libraries
    object.__setattr__(library, "elf", Elf(JSONC, "", frozenset({"log", "get", "new@V1"})))
    object.__setattr__(library, "component", "server")
    similar = Library("json-c", "/usr/lib64/libw.so.1", Elf("libw.so.1", "", frozenset({"log@W"})), tmp_path, "server")
    foreign = Library("json-c", "/usr/lib64/libf.so.1", Elf("libf.so.1", "", frozenset({"get"})), tmp_path, "other")
    json_c.pair("after")[0].libraries += [similar, foreign]
    linked = {JSONC: {"tool": {""}}, "libw.so.1": {"wide": {""}, "tool": {""}}, "libf.so.1": {"wide": {""}}}
    # Only the package of the library counts, because other parts of the component can have nothing to do with it.
    needing = {"json-c": lambda: {*used, *others}}
    json_c.solver = SimpleNamespace(users=linked.__getitem__, dependents=lambda name: needing[name]())
    others = {"script": described("script", "run.py"), "devel": described("devel", "a.so", needs="libjson-c.so.5")}
    others["noise"] = described("noise", "run.solution")
    json_c.others = [described("tool", "a.so"), *others.values(), described("plugin", "a.so")]
    json_c.others += [described("module", "a.cmxs", needs="libc.so.6()(64bit)"), described("old", "a.so.1")]
    json_c.others += [described("rival", "a.so"), described("wide", "a.so")]
    return json_c


@pytest.mark.parametrize(
    ("symbol", "found", "unlinked"),
    [
        ("log", {"tool": ["log"], "plugin": ["log"]}, ["plugin"]),
        ("get", {"module": ["get"], "wide": ["get"]}, ["module", "wide"]),
        ("own", {"plugin": ["own"]}, ["plugin"]),
        ("lost", {}, []),
        # A module that is not linked to the library does not know the versions.
        ("new@V1", {}, None),
    ],
)
def test_modules_that_are_not_linked_to_the_library(
    slapd: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    symbol: str,
    found: dict[str, list[str]],
    unlinked: list[str] | None,
) -> None:
    """They get its functions from the program that loads them. Packages without machine code are not downloaded."""
    lost = Change("symbol-gone", "json-c", JSONC, symbol)
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome({lost}))
    result = compare.run(slapd, "libraries")
    [finding] = result["findings"]
    assert (finding["users"], finding["unlinked"], finding["unchecked"]) == (found, unlinked, 0)
    assert result["unfinished"] == []


def test_too_many_packages_for_modules(slapd: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every other package needs bash, for example. Then an internal function is not certain either."""
    monkeypatch.setattr(users, "MAX_UNLINKED", 2)
    monkeypatch.setitem(
        compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome({Change("symbol-gone", "json-c", JSONC, "log")})
    )
    [finding] = compare.run(slapd, "libraries")["findings"]
    assert (finding["users"], finding["unlinked"], finding["unchecked"]) == ({"tool": ["log"]}, None, 5)


def test_failed_search_for_users_keeps_what_is_proven(json_c: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """A lost symbol stays a finding if its users are unknown, and the check did not finish."""

    def fail(*_: object) -> None:
        raise UnfinishedError("a download failed")

    monkeypatch.setattr(users.repositories, "download_packages", fail)
    lost = Change("symbol-gone", "json-c", JSONC, "json_new@JSONC_0.15")
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome(PRIVATE | {lost}))
    result = compare.run(json_c, "libraries")
    found = [(finding["kind"], finding["users"], bool(finding["unknown"])) for finding in result["findings"]]
    assert found == [("symbol-gone", {}, True), ("private-symbol-gone", {}, False)]
    assert [text.endswith("is not clear: a download failed.") for text in result["unfinished"]] == [True, True]


@pytest.mark.parametrize("broken", ["gdal", "ndctl"])
def test_package_that_cannot_be_read(json_c: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    """The others count nevertheless. The report says that there can be more."""

    def read(path: Path) -> dict[str, bool]:
        if path.name == broken:
            raise UnfinishedError("`readelf` could not read `tool`: exit code -11")
        return {"printbuf_memappend": False}

    monkeypatch.setattr(users.rpms, "imports", read)
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome({*PRIVATE}))
    result = compare.run(json_c, "libraries")
    found = [(finding["kind"], finding["users"], bool(finding["unknown"])) for finding in result["findings"]]
    [user] = {"gdal", "ndctl"} - {broken}
    assert found == [("symbol-gone", {user: ["printbuf_memappend"]}, True), ("private-symbol-gone", {}, False)]
    assert result["unfinished"] == [
        f"{text} `{JSONC}` is not clear: `readelf` could not read `tool`: exit code -11."
        for text in ("Whether packages use the lost private symbols of", "Who uses")
    ]


def test_module_that_cannot_be_read(slapd: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same applies to packages that are not linked to the library."""
    imports = users.rpms.imports

    def read(path: Path) -> dict[str, bool]:
        if path.name == "old":
            raise UnfinishedError("it is damaged")
        return imports(path)

    monkeypatch.setattr(users.rpms, "imports", read)
    lost = Change("symbol-gone", "json-c", JSONC, "log")
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome({lost}))
    result = compare.run(slapd, "libraries")
    [finding] = result["findings"]
    assert (finding["users"], finding["unlinked"]) == ({"tool": ["log"], "plugin": ["log"]}, ["plugin"])
    assert finding["unknown"]
    assert result["unfinished"] == [f"Who uses `{JSONC}` is not clear: it is damaged."]


@pytest.mark.parametrize("default", ["JSONC_0.15", "JSONC_0.18"])
def test_symbol_that_is_not_the_default(json_c: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, default: str) -> None:
    """The report says so, because programs only use such a version if they were built with an older library."""
    [library] = json_c.pair("after")[0].libraries
    object.__setattr__(library.elf, "defaults", {"json_new": default})
    lost = Change("symbol-gone", "json-c", JSONC, "json_new@JSONC_0.15")
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome({lost}))
    [finding] = compare.run(json_c, "libraries")["findings"]
    assert finding["outdated"] == ([] if default == "JSONC_0.15" else ["json_new@JSONC_0.15"])
    assert finding["symbols"] == ["json_new"]


@pytest.mark.parametrize(
    ("default", "imported", "level"),
    [
        ("JSONC_0.15", "", "fail"),
        ("JSONC_0.18", "", "review"),
        # A package that uses the old version breaks. One that uses the new version does not.
        ("JSONC_0.18", "json_new@JSONC_0.15", "fail"),
        ("JSONC_0.18", "json_new@JSONC_0.18", "review"),
    ],
)
def test_type_that_functions_and_variables_use(
    json_c: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, default: str, imported: str, level: str
) -> None:
    """The report names them all, but has no details for some. If only old versions use it, a person has to judge."""
    monkeypatch.setattr(users.rpms, "imports", lambda _: {imported: False})
    [library] = json_c.pair("after")[0].libraries
    names = ("json_level", "json_new")
    symbols = frozenset(f"{name}@JSONC_0.15" for name in names)
    kinds = {"json_level@JSONC_0.15": "variable", "json_new@JSONC_0.15": "function"}
    object.__setattr__(library, "elf", Elf(JSONC, "", symbols, dict.fromkeys(names, default), kinds))
    reached = {"abi-incompatible": [Named({"json_level@JSONC_0.15"})], "abi-changed": []}
    monkeypatch.setattr(users.libraries, "affected_symbols", lambda *_: reached)
    changed = Change("abi-incompatible", "json-c", JSONC, "function int json_new(json*)", "json grew")
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome({changed}))
    result = compare.run(json_c, "libraries")
    assert result["unfinished"] == []
    [raw] = result["findings"]
    finding = verdict._finding(json.loads(json.dumps(raw)))  # noqa: SLF001 - This is how it gets there.
    assert (finding.symbols, finding.variables, finding.described) == ([*names], ["json_level"], ["json_new"])
    assert finding.level == level


def test_failed_search_for_reached_functions(json_c: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the function that the change is reported at is certain, and not all that the library exports."""
    monkeypatch.setattr(users.libraries, "_run_abidiff", lambda *_, **__: (-1, ""))
    kinds = ("abi-incompatible", "abi-changed")
    changes = {Change(kind, "json-c", JSONC, "function int json_new(json*)", "json grew") for kind in kinds}
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome(changes))
    result = compare.run(json_c, "libraries")
    assert [(finding["kind"], finding["symbols"]) for finding in result["findings"]] == [
        (kind, ["json_new"]) for kind in kinds
    ]
    assert len(result["unfinished"]) == 1
    assert "it took too long" in result["unfinished"][0]


def test_change_without_an_exported_name(json_c: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """A variable goes by its name in the source. If the library has another name for it, nobody knows its users."""
    monkeypatch.setattr(users.libraries, "_run_abidiff", lambda *_, **__: (0, ""))
    changed = Change("abi-incompatible", "json-c", JSONC, "int level_impl", "size of symbol changed from 4 to 8")
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome({changed}))
    result = compare.run(json_c, "libraries")
    assert [finding["unknown"] for finding in result["findings"]] == [users.UNNAMED]
    assert result["unfinished"] == []


def test_control_only_compares_changed_types(monkeypatch: pytest.MonkeyPatch) -> None:
    """Comparing the types of all libraries again could take an hour."""
    kinds = ("abi-changed", "abi-incompatible", "abi-internal", "symbol-added")
    changes = {Change(kind, "a", f"lib{number}.so.1", "x") for number, kind in enumerate(kinds)}
    compared = {}
    data = SimpleNamespace(
        pair=lambda _: (Side([]), Side([])), solver=None, built={"before": {"a"}}, others=[], suspects=set()
    )

    def compare_libraries(*arguments: Any) -> Outcome:  # noqa: ANN401 - Like the original.
        *_, surroundings, only = arguments
        compared[surroundings.side] = only
        return Outcome(changes)

    monkeypatch.setattr(compare.libraries, "compare", compare_libraries)
    result = compare.run(data, "libraries")
    assert compared == {"after": None, "before": {"lib0.so.1", "lib1.so.1"}}
    assert result["findings"] == []


def test_failed_control_keeps_what_is_proven(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the control, everything counts, and the report says so."""

    def check(_: object, side: str) -> Outcome:
        if side == "before":
            raise UnfinishedError("a tool failed")
        return Outcome({OLD})

    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "metadata", check)
    result = compare.run(SimpleNamespace(built={"before": {"tool"}}, others=[]), "metadata")
    assert [finding["kind"] for finding in result["findings"]] == ["file-gone"]
    assert result["unfinished"] == ["For 4.0 without this PR: It did not finish: a tool failed."]


HEADER = "/usr/include/a.h"


def components(tmp_path: Path, owner: str, texts: tuple[str, str], *sonames: str) -> SimpleNamespace:
    """Describe an update of the components a and b, one of which has a header. The library of a can get a new name."""
    sides = []
    for name, text, soname in zip(("old", "new"), texts, sonames, strict=True):
        packages = [
            Package("a-libs", "1", "1", source="a-1-1.src.rpm", files={"/usr/lib64/liba.so.1": File(0o100755)}),
            Package(f"{owner}-devel", "1", "1", source=f"{owner}-1-1.src.rpm", files={HEADER: File(0o100644)}),
        ]
        symbols = frozenset({"a_open", "init_list"})
        library = Library("a-libs", "/usr/lib64/liba.so.1", Elf(soname, "", symbols), tmp_path / f"{name}.so", "a")
        side = Side(packages, tmp_path / name, libraries=[library])
        file = side.file(packages[1], HEADER)
        file.parent.mkdir(parents=True)
        file.write_text(text, encoding="utf-8")
        sides.append(side)
    solver = SimpleNamespace(
        users=lambda soname: {"c": {""}} if soname == "liba.so.1" else {},
        builds_with=lambda _: [],
        heirs=lambda package: [package.name],
        look_from=lambda *_: None,
        dependents=lambda _: set(),
    )
    return SimpleNamespace(built={}, others=[], solver=solver, pair=lambda _: sides, work=tmp_path)


@pytest.mark.parametrize(
    ("owner", "names", "expected"),
    [
        ("a", ("init_map", "init_map"), "internal-changed"),
        ("a", ("init_list", ""), "symbol-gone"),
        ("a", ("", "init_list"), "symbol-gone"),
        ("b", ("", ""), "symbol-gone"),
    ],
)
def test_what_a_component_says_about_a_function(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, owner: str, names: tuple[str, str], expected: str
) -> None:
    """Whether it is internal depends on what is next to its own headers, and on its own static libraries."""
    text, static = names
    data = components(tmp_path, owner, ("int a_open(int);", "int a_open(int);"), "liba.so.1", "liba.so.1")
    [published, _] = data.pair("after")
    published.packages[1].files["/usr/include/names.txt"] = File(0o100644)
    published.file(published.packages[1], "/usr/include/names.txt").write_text(text, encoding="utf-8")
    monkeypatch.setattr(compare.rpms, "static_imports", lambda package: {static} if package.name == "a-libs" else set())
    lost = Change("symbol-gone", "a-libs", "liba.so.1", "init_list")
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome({lost}))
    assert [finding["kind"] for finding in compare.run(data, "libraries")["findings"]] == [expected]


def test_static_library_that_cannot_be_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Then nobody knows whether a function is internal, so it stays a break."""

    def fail(package: Package) -> set[str]:
        raise OSError(28, "No space left on device", package.name)

    data = components(tmp_path, "a", ("int a_open(int);", "int a_open(int);"), "liba.so.1", "liba.so.1")
    monkeypatch.setattr(compare.rpms, "static_imports", fail)
    lost = Change("symbol-gone", "a-libs", "liba.so.1", "init_list")
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "libraries", lambda *_: Outcome({lost}))
    result = compare.run(data, "libraries")
    assert [(finding["kind"], finding["items"]) for finding in result["findings"]] == [
        ("symbol-gone", [("init_list", "")])
    ]
    [problem] = result["unfinished"]
    assert problem.startswith("Whether programs can use what changed is not clear: ")
    assert "No space left on device" in problem


@pytest.mark.parametrize(
    ("owner", "soname", "known", "expected"),
    [
        ("a", "liba.so.1", {"old.so": "a_open", "new.so": "a_open"}, []),
        ("a", "liba.so.1", {"old.so": "a_open", "new.so": ""}, ["a_open"]),
        ("a", "liba.so.1", {"old.so": "", "new.so": "a_open"}, ["a_open"]),
        ("a", "liba.so.2", {"old.so": "a_open", "new.so": "a_open"}, ["a_open"]),
        ("b", "liba.so.1", {"old.so": "a_open", "new.so": "a_open"}, ["a_open"]),
    ],
)
def test_changed_function(tmp_path: Path, owner: str, soname: str, known: dict[str, str], expected: list[str]) -> None:
    """The library check compares it, but only if the same component has the library, and if both know its type."""
    data = components(tmp_path, owner, ("int a_open(int);", "int a_open(long);"), "liba.so.1", soname)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(compare.libraries, "_known_symbols", lambda library, _: {known[library.file.name]})
        outcome = compare.check_headers(data, "after")
    assert ([change.item for change in outcome.changes], outcome.unfinished) == (expected, [])


def test_question_about_known_types(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """It can take minutes, so nobody asks without a changed function. Without an answer, the change counts."""
    monkeypatch.setattr(compare.libraries, "_run_libabigail", lambda *_: (-1, "", ""))
    texts = ("int a_open(int);\nint init_list(int);", "int a_open(int);\nint init_list(int);\nint a_new(void);")
    outcome = compare.check_headers(components(tmp_path / "1", "a", texts, "liba.so.1", "liba.so.1"), "after")
    assert ([change.kind for change in outcome.changes], outcome.unfinished) == (["header-added"], [])
    texts = (texts[0], texts[0].replace("(int)", "(long)"))
    outcome = compare.check_headers(components(tmp_path / "2", "a", texts, "liba.so.1", "liba.so.1"), "after")
    assert {change.item for change in outcome.changes} == {"a_open", "init_list"}
    assert outcome.unfinished == ["libabigail could not read `liba.so.1`: it took too long."]


def test_problem_that_the_published_package_already_has(monkeypatch: pytest.MonkeyPatch) -> None:
    """R needs exactly its own version of R-java, which cannot be installed. A new version does not change that."""
    broken = {
        side: {"R": {f"needs R-java(x86-64) = {version}-1.azl4"}}
        for side, version in ((compare.PUBLISHED, "4.5.2"), ("after", "4.5.3"))
    }
    sides = [Side([Package("R", version, "1.azl4")]) for version in ("4.5.2", "4.5.3")]
    data = SimpleNamespace(solver=SimpleNamespace(broken_builds=broken.get), pair=lambda _: sides)
    monkeypatch.setattr(compare, "_conflicts", lambda *_: (set(), 0))
    assert compare.check_new(data, "after").changes == set()
    broken["after"]["R"].add("needs R-new")
    assert {change.detail for change in compare.check_new(data, "after").changes} == {"needs R-new"}


def test_failed_comparison_of_files_keeps_what_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A package that nobody can install stays a finding if the files of other packages cannot be read."""

    def fail(*_: object) -> None:
        raise UnfinishedError("a download failed")

    monkeypatch.setattr(compare, "_conflicts", fail)
    sides = [Side([Package("tool", version, "1")]) for version in ("1", "2")]
    solver = SimpleNamespace(broken_builds={compare.PUBLISHED: {}, "after": {"tool": {"needs new"}}}.get)
    outcome = compare.check_new(SimpleNamespace(solver=solver, pair=lambda _: sides), "after")
    assert [change.detail for change in outcome.changes] == ["needs new"]
    assert outcome.unfinished == ["Whether other packages have the same files is not clear: a download failed."]


@pytest.mark.parametrize(("others", "kind"), [(["ruby"], "package-shadowed"), ([], "version-not-higher")])
def test_package_that_nobody_gets(others: list[str], kind: str) -> None:
    """That is normal for one of several packages. But a build that is for nobody at all is a mistake."""
    sides = Side([]), Side([Package(name, "1", "2", source="ruby-1-2.src.rpm") for name in others])
    rivals = [
        inputs.Rival(Package("gem", "1", "2", source=f"{component}-1-2.src.rpm"), "gem", "3-1")
        for component in ("ruby", "failed")
    ]
    data = inputs.Inputs("x86_64", ["ruby"], None, None, None, built={"after": {"ruby"}})
    data.shadowed, data.outranked, data.pair = {"after": rivals}, {"after": []}, lambda _: sides
    changes = {change for change in compare.check_metadata(data, "after").changes if change.package == "gem"}
    assert changes == {Change(kind, "gem", "", "3-1 from gem -> 1-2")}


def test_package_that_customers_have_from_a_separate_repository() -> None:
    """They get it if they switch that repository off, so this breaks nothing. 4.0 can have the same problem."""
    data = inputs.Inputs("x86_64", ["gem"], None, None, None, built={"before": {"gem"}, "after": {"gem"}})
    found = []
    for side, release in zip(inputs.SIDES, "23", strict=True):
        rival = inputs.Rival(Package("gem", "1", release, source="gem-1-1.src.rpm"), "microsoft/gem", "3-1")
        data.shadowed[side], data.outranked[side] = [], [rival]
        found.append(compare._shadowed(data, side, Side([])))  # noqa: SLF001 - The rest needs real packages.
    assert found[0] == found[1]
    [finding] = group(found[1])
    assert (finding.kind, finding.package, finding.subject) == ("update-hidden", "gem", "microsoft")
    assert finding.items == [("gem", "3-1 instead of 1-3")]


@pytest.mark.parametrize(
    ("kind", "path", "file", "in_metadata", "in_package"),
    [
        (None, "/usr/lib/tool/run", File(0o100755), True, True),
        ("ghost", "/lib/tool/run", File(0o100755, ghost=True), True, True),
        # A package does not have to list its directories.
        (None, "/usr/lib/tool/run/file", File(0o100755), True, True),
        # A link on the way can lead anywhere. The metadata of a repository does not say which files are links.
        (None, "/usr/lib/tool", File(0o120777, link="a"), True, True),
        (None, "/usr/lib/tool", File(0o100755), True, False),
        ("dir", "/usr/lib/tool", File(0o040755), False, False),
        (None, "/usr/lib/tool/run-2", File(0o100755), False, False),
    ],
)
def test_places_that_other_packages_have(
    kind: str | None, path: str, file: File, *, in_metadata: bool, in_package: bool
) -> None:
    """A link of the new package can lead there. A component that was not built keeps its packages too."""
    directory, _, name = path.rpartition("/")
    data = inputs.Inputs("x86_64", ["a", "b"], None, None, None, built={"after": {"a"}})
    data.others = [SimpleNamespace(files=[(kind, f"{directory}/", name)])]
    data.sides["published"] = Side([])
    place = {"/usr/lib/tool/run"}
    assert compare._elsewhere(data, "after", place) == (place if in_metadata else set())  # noqa: SLF001
    for component in "ab":
        kept = Package("tool", "1", "1", source=f"{component}-1-1.src.rpm", files={path: file})
        data.others, data.sides["published"] = [], Side([kept])
        is_kept = in_package and component == "b"
        assert compare._elsewhere(data, "after", place) == (place if is_kept else set())  # noqa: SLF001


@pytest.mark.parametrize("fails", [False, True])
def test_packages_that_work_again(monkeypatch: pytest.MonkeyPatch, *, fails: bool) -> None:
    """If nobody can say that, they are still broken by the PR."""

    def works_today(names: set[str]) -> dict[str, bool]:
        assert names == {"app", "source:app", "source:gone"}
        if fails:
            raise UnfinishedError("a tool failed")
        return {"app": True, "source:app": False}

    broken = {
        Change("package-broken", "", "", "app", "needs a"),
        Change("package-broken", "", "", "app", "needs b"),
        Change("source-broken", "", "", "app", "needs a"),
        Change("source-broken", "", "", "gone", "needs a"),
    }
    monkeypatch.setitem(compare.CHECK_FUNCTIONS, "others", lambda *_: Outcome(broken))
    data = SimpleNamespace(built={}, others=[], works_today=works_today)
    result = compare.run(data, "others")
    today = {finding["kind"]: finding["today"] for finding in result["findings"]}
    assert today == {"package-broken": {} if fails else {"app": True}, "source-broken": {} if fails else {"app": False}}
    assert result["unfinished"] == (
        ["Whether the broken packages work again today is not clear: a tool failed."] if fails else []
    )


def test_packages_that_cannot_be_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The report names the reason, and what was built nevertheless."""

    def fail(*_: object) -> None:
        raise UnfinishedError("a download failed")

    monkeypatch.setattr(inputs, "collect", fail)
    monkeypatch.setattr(selftest, "run", lambda _: {"examined": "", "unfinished": [], "findings": [], "existing": []})
    files = {
        "plan.json": {"repository": "o/r", "number": 1, "as_of": 1, "components": {"tool": "changed"}},
        "builds/build-after-x86_64/status.json": {"tool": {"status": "built"}},
        "comparison-x86_64/result.json": None,
    }
    for name, content in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(json.dumps(content), encoding="utf-8")
    plan, _, output = (str(tmp_path / name) for name in files)
    arguments = ["--arch", "x86_64", "--plan", plan, "--builds", str(tmp_path / "builds"), "--output", output]
    monkeypatch.setattr("sys.argv", ["compare.py", *arguments, "--work", str(tmp_path)])
    with pytest.raises(UnfinishedError):
        compare.main()
    result = verdict.decide(files["plan.json"], tmp_path)
    assert result["reason"] == "The packages could not be read: a download failed on x86_64."
    assert result["checks"]["builds"]["x86_64"]["examined"] == "1 component with this PR"
    text = report.write(result, "https://a", "https://a")
    assert "| `tool` | not known | not known | not known |\n" in text
    assert "- **Versions:** they are not known, because the packages could not be read.\n" in text


def test_packages_that_dnf_never_installs() -> None:
    """The report names them, because no transaction has them."""
    published, build = (Side([Package(name, version, "1") for name in "ab"]) for version in ("1", "2"))
    versions = {"published": {"a": "1-1", "b": "1-1"}, "after": {"a": "2-1", "b": "9-1"}}
    side = ""

    def look_from(view: str, _repository: str) -> None:
        nonlocal side
        side = view

    solver = SimpleNamespace(
        look_from=look_from, versions=lambda _: versions[side], groups=lambda names: [names] if names else []
    )
    shadowed = [inputs.Rival(Package("c", "1", "1"), "other", "3-1")]
    data = SimpleNamespace(
        built={"after": {""}}, solver=solver, pair=lambda _: (published, build), shadowed={"after": shadowed}
    )
    plan = compare.plan_transactions(data)
    assert [(task["action"], task["names"]) for task in plan["tasks"]] == [("install", ["a"]), ("update", ["a", "b"])]
    assert plan["untried"] == ["b", "c"]


def test_packages_for_dropped_features_are_not_updated() -> None:
    """They need the old version of their crate. A package that is gone for another reason is still tried."""
    names = ("rust-a+x-devel", "rust-a+y-devel", "rust-a-devel", "rust-b+z-devel")
    published = Side([Package(name, "1", "1") for name in names])
    build = Side([Package(name, "2", "1") for name in names[1:3]])
    versions = dict.fromkeys(names, "1-1")
    solver = SimpleNamespace(
        heirs=lambda _: [], look_from=lambda *_: None, versions=lambda _: versions, groups=lambda n: [n] if n else []
    )
    data = SimpleNamespace(built={}, solver=solver, pair=lambda _: (published, build), shadowed={"after": []})
    plan = compare.plan_transactions(data)
    assert plan["dropped"] == ["rust-a+x-devel"]
    [task] = [task for task in plan["tasks"] if task["action"] == "update"]
    assert task["names"] == ["rust-a+y-devel", "rust-a-devel", "rust-b+z-devel"]
    # Another package can bring it along.
    assert task["dropped"] == plan["dropped"]


def test_unfinished_control_is_no_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """Otherwise a difference that 4.0 already has could look like one of the pull request."""
    _, _, unfinished = run(monkeypatch, Outcome(unfinished=["A tool failed."]), OLD)
    assert unfinished == ["For 4.0 without this PR: A tool failed."]


@pytest.mark.skipif(not shutil.which("abidiff"), reason="needs libabigail")
def test_self_test(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The tools give the known answers, and a wrong answer is noticed."""
    assert selftest.run(tmp_path / "right")["unfinished"] == []
    judge: Any = selftest.judge
    monkeypatch.setattr(selftest, "judge", lambda old, new: judge(old, new) - {"abi-incompatible"})
    problems = selftest.run(tmp_path / "wrong")["unfinished"]
    assert len(problems) == sum("abi-incompatible" in sample.expected for sample in selftest.SAMPLES)
