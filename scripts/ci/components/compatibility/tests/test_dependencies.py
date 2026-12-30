# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test the rules for other packages and for the dependencies of the new ones, with small repositories.

This needs libsolv, RPM and createrepo_c, so it only runs in the container of the comparison.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from markup import sentence
from packages import File, Package, version_of
from problems import UnfinishedError
from rules import KINDS, Change

cr = pytest.importorskip("createrepo_c")
dependencies = pytest.importorskip("dependencies")
repositories = pytest.importorskip("repositories")
compare = pytest.importorskip("compare")
Side = pytest.importorskip("libraries").Side
PUBLISHED = dependencies.PUBLISHED


def entry(name: str, release: str = "1", *, needs: tuple[str, ...] = (), has: tuple[str, ...] = (), **more: Any) -> Any:  # noqa: ANN401
    """Describe a package in a repository. Its component has the same name up to the first dash."""
    package = cr.Package()
    package.name, package.epoch, package.version, package.release = name, "0", "1", release
    package.arch = more.get("arch", "x86_64")
    component = name.partition("-")[0]
    package.rpm_sourcerpm = f"{component}-1-{release}.src.rpm"
    package.pkgId = hashlib.sha256(package.nevra().encode()).hexdigest()
    package.checksum_type, package.location_href = "sha256", f"{name}.rpm"
    package.requires = [(need, None, None, None, None, False) for need in needs]
    # What a scriptlet needs before the installation.
    package.requires += [(need, None, None, None, None, True) for need in more.get("before", ())]
    package.provides = [(name, "EQ", "0", "1", release, False)] + [(n, None, None, None, None, False) for n in has]
    package.obsoletes = [(n, None, None, None, None, False) for n in more.get("obsoletes", ())]
    package.conflicts = [(n, *limit, None, False) for n, *limit in more.get("conflicts", ())]
    return package


OLD_LIBRARY = entry("lib-libs", has=("liblib.so.1()(64bit)",))
NEW_LIBRARY = entry("lib-libs", "2", has=("liblib.so.2()(64bit)",))


@pytest.fixture
def solve(tmp_path: Path) -> Any:  # noqa: ANN401 - A function that returns a loaded solver.
    """Return a function that loads published and new packages, given by repository."""

    def load(published: dict[str, list[Any]], new: dict[str, list[Any]]) -> Any:  # noqa: ANN401 - A native class.
        solver = dependencies.Dependencies("x86_64", {"lib"})
        solver.replaced["after"] = {"lib"}
        place = tmp_path / str(len(list(tmp_path.iterdir())))
        for side, repositories_of_side in ((PUBLISHED, published), ("after", new)):
            for name, packages in repositories_of_side.items():
                repositories.write(packages, place / side / name)
                if name == "sources":
                    solver.add_sources("base", place / side / name)
                else:
                    solver.add(side, name, place / side / name)
        return solver

    return load


def others(solver: Any) -> set[tuple[str, str, str]]:  # noqa: ANN401 - See the fixture.
    """Return the level, name and reason for packages that break with the new ones."""
    changes = dependencies.compare_others(solver.broken_others("after")[0], solver.exclusions("after"))
    return {(KINDS[change.kind].level, change.item, change.detail) for change in changes}


def test_published_packages_that_no_longer_resolve(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """A package that lacks something breaks, and so does everything that needs it."""
    published = {
        "base": [
            OLD_LIBRARY,
            entry("tool", needs=("liblib.so.1()(64bit)",)),
            entry("suite", needs=("tool", "lib-libs")),
            # What it has itself is not missing.
            entry("devel", needs=("liblib.so.1()(64bit)", "pkgconfig(tool)"), has=("pkgconfig(tool)",)),
            entry("part", needs=("(tool and own)",), has=("own",)),
        ],
        "sources": [entry("app", arch="src", needs=("tool",)), entry("other", arch="src")],
    }
    assert others(solve(published, {"base": [NEW_LIBRARY]})) == {
        ("fail", "tool", "needs liblib.so.1()(64bit)"),
        ("fail", "suite", "needs tool"),
        ("fail", "devel", "needs liblib.so.1()(64bit)"),
        ("fail", "part", "needs (tool and own)"),
        ("review", "app", "needs tool"),
    }


def test_package_that_already_lacked_something(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """It counts if it loses more, directly or through another package, but not for what it never had."""
    published = {
        "base": [
            OLD_LIBRARY,
            entry("tool", needs=("liblib.so.1()(64bit)",)),
            entry("broken", needs=("nothing",)),
            entry("broken-too", needs=("nothing", "liblib.so.1()(64bit)")),
            entry("broken-suite", needs=("broken", "(tool or something)")),
        ]
    }
    assert others(solve(published, {"base": [NEW_LIBRARY]})) == {
        ("fail", "tool", "needs liblib.so.1()(64bit)"),
        ("fail", "broken-too", "needs liblib.so.1()(64bit)"),
        ("fail", "broken-suite", "needs (tool or something)"),
    }


def test_requirements_that_a_build_gives_back(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """Each one is a difference of its own. So what the PR repairs does not make the rest its fault."""
    needs = tuple(f"lib{letter}" for letter in "abc")
    published = {"base": [entry("lib-libs", has=needs), entry("app", needs=needs), entry("suite", needs=("app",))]}
    lost = []
    for has in (("liba",), ("liba", "libb")):
        broken, _ = solve(published, {"base": [entry("lib-libs", "2", has=has)]}).broken_others("after")
        lost.append(dependencies.compare_others(broken, {}))
    before, after = ({(change.item, change.detail) for change in changes} for changes in lost)
    assert before == {("app", "needs libb"), ("app", "needs libc"), ("suite", "needs app")}
    assert after == {("app", "needs libc"), ("suite", "needs app")}
    assert lost[1] <= lost[0]


def test_what_works_today(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """For a merged PR, the report says what customers can install or build by now."""
    published = {
        "base": [
            NEW_LIBRARY,
            entry("tool", needs=("liblib.so.1()(64bit)",)),
            entry("old"),
            entry("app", needs=("helper",)),
        ],
        "builddeps": [entry("tool", "2", needs=("helper",)), entry("old", "2", needs=("nothing",)), entry("helper")],
        "sources": [entry("tool", arch="src", needs=("old",)), entry("app", arch="src", needs=("tool", "app"))],
    }
    solver = solve(published, {})
    names = ["tool", "old", "app", "source:tool", "source:app", "gone"]
    # If two repositories have a package, one of them is enough. But it has to work with what goes with that one.
    works = {"tool", "old", "source:app"}
    assert solver.works(names) == {name: name in works for name in names if name != "gone"}


def test_separate_repository_keeps_its_packages(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """An update from 4.0 removes nothing there, even if the source of a package has the name of our component."""
    packages = [entry("lib-libs", "0"), entry("lib-extra", has=("extra",)), entry("tool", needs=("extra",))]
    separate = repositories.Repository("cloud-native", "", "", packages)
    published = {"base": [OLD_LIBRARY], "cloud-native": separate.packages}
    assert others(solve(published, {"base": [NEW_LIBRARY]})) == set()


def test_package_from_a_separate_repository_already_lacks_something(solve: Any) -> None:  # noqa: ANN401
    """The new package that takes its place can lack the same without being to blame."""
    separate = repositories.Repository("microsoft", "", "", [entry("lib-libs", "2", needs=("nothing",))])
    published = {"base": [OLD_LIBRARY], "microsoft": separate.packages}
    solver = solve(published, {"base": [entry("lib-libs", "3", needs=("nothing",))]})
    solver.taken = {"lib-libs"}
    assert solver.broken_builds(PUBLISHED) == solver.broken_builds("after") == {"lib-libs": {"needs nothing"}}


def test_same_problem_with_another_build(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """The solver names the builds of the packages in it. That does not make it another problem."""
    published = {"base": [OLD_LIBRARY, entry("other"), entry("suite", needs=("lib-libs", "other"))]}
    found = []
    for release in ("2", "3"):
        solver = solve(published, {"base": [entry("lib-libs", release, conflicts=[("other", None, None, None)])]})
        broken = dependencies.compare_others(solver.broken_others("after")[0], solver.exclusions("after"))
        found.append(broken)
    assert found[0] == found[1]
    assert len(found[0]) > 1
    details = [{change.detail for change in changes} for changes in found]
    assert details[0] != details[1], "The report still names the build"


def test_packages_that_can_no_longer_be_installed_together(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """All requirements are there, but they exclude each other now."""
    published = {"base": [OLD_LIBRARY, entry("other"), entry("suite", needs=("lib-libs", "other"))]}
    broken = others(solve(published, {"base": [entry("lib-libs", "2", conflicts=[("other", None, None, None)])]}))
    assert {found[:2] for found in broken} == {("fail", "suite"), ("review", "other")}
    assert any("conflicts with other" in text for level, _, text in broken if level == "fail")


def test_another_package_can_keep_the_others_working(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """A new compatibility package is as good as the old library."""
    published = {"base": [OLD_LIBRARY, entry("tool", needs=("liblib.so.1()(64bit)",))]}
    compat = entry("lib-compat", "2", has=("liblib.so.1()(64bit)",))
    assert others(solve(published, {"base": [NEW_LIBRARY, compat]})) == set()


ANY = ("other", None, None, None)
TWO_OR_MORE = ("lib-libs", "GE", "0", "2")


@pytest.mark.parametrize(
    ("old", "new", "other", "expected"),
    [
        ({}, {"conflicts": [ANY]}, {}, "lib-libs has Conflicts: other"),
        ({}, {"conflicts": [("other", "GE", "0", "5")]}, {}, None),
        ({"conflicts": [ANY]}, {"conflicts": [ANY]}, {}, None),
        # The entry can also be in the other package, and only match the new version.
        ({}, {}, {"conflicts": [TWO_OR_MORE]}, "other has Conflicts: lib-libs >= 2"),
        ({}, {"obsoletes": ["other"]}, {}, "lib-libs has Obsoletes: other"),
        ({"obsoletes": ["other"]}, {"obsoletes": ["other"]}, {}, None),
        # They did not work together before either, for another reason.
        ({"needs": ("nothing",)}, {"conflicts": [ANY]}, {}, None),
        # The new version cannot be installed at all, because it needs something that only the other package has.
        ({"needs": ("a",)}, {"needs": ("a",), "conflicts": [ANY]}, {"has": ("a",)}, "lib-libs has Conflicts: other"),
    ],
)
def test_packages_that_exclude_each_other(
    solve: Any,  # noqa: ANN401 - See the fixture.
    old: dict[str, Any],
    new: dict[str, Any],
    other: dict[str, Any],
    expected: str | None,
) -> None:
    """A new version must not stop working together with a package of another component, or remove it."""
    published, build = entry("lib-libs", **old), entry("lib-libs", "2", **new)
    build.version = "2"
    solver = solve({"base": [published], "builddeps": [entry("other", **other)]}, {"base": [build]})
    assert others(solver) == ({("review", "other", expected)} if expected else set())


@pytest.mark.parametrize(
    ("ours", "theirs", "expected"),
    [
        ({}, {}, False),
        ({"conflicts": [ANY]}, {}, True),
        ({}, {"conflicts": [("lib-libs", None, None, None)]}, True),
        # What they need can exclude each other too.
        ({"needs": ("a",)}, {"needs": ("b",)}, True),
        # Then nobody can have ours, but that is no answer to the question.
        ({"needs": ("nothing",)}, {}, False),
        ({"needs": ("nothing",), "conflicts": [ANY]}, {}, True),
    ],
)
def test_packages_that_nobody_can_have_together(
    solve: Any,  # noqa: ANN401 - See the fixture.
    ours: dict[str, Any],
    theirs: dict[str, Any],
    *,
    expected: bool,
) -> None:
    """If they have different versions of a file, that only matters if somebody could install both."""
    rivals = [entry("rival-a", has=("a",), conflicts=[("rival-b", None, None, None)]), entry("rival-b", has=("b",))]
    solver = solve({"base": [entry("other", **theirs), *rivals]}, {"base": [entry("lib-libs", "2", **ours)]})
    solver.look_from("after", "base")
    assert solver.excludes("lib-libs", "other") == solver.excludes("other", "lib-libs") == expected
    assert solver.excludes("lib-libs", "missing")


def conflicts(monkeypatch: pytest.MonkeyPatch, solver: Any, names: list[str], *others: Any) -> set[tuple[str, str]]:  # noqa: ANN401
    """List the packages with a conflict, if new packages and some other ones have different files at the same place."""
    for other in others:
        other.files = [(None, "/usr/bin/", "tool")]
    file = {"/usr/bin/tool": SimpleNamespace(matches=lambda _: False)}
    monkeypatch.setattr(compare.rpms, "file_entries", lambda _: file)
    monkeypatch.setattr(compare.repositories, "file_entries", lambda packages, _: {p.name: file for p in packages})
    build = Side([Package(name, "2", "1", files={"/usr/bin/tool": File(0o100755)}, path=Path(name)) for name in names])
    data: Any = SimpleNamespace(solver=solver, others=[*others], work=Path())
    found, _ = compare._conflicts(data, build, "after")  # noqa: SLF001 - This needs no real packages.
    return {(change.package, change.subject) for change in found}


@pytest.mark.parametrize(
    ("ours", "theirs", "is_conflict"),
    [
        ((), (), True),
        # The new package can be repaired. The other one is not from this PR.
        (("nothing",), (), True),
        (("b",), ("nothing",), False),
        (("b",), ("lib-libs",), True),
        # The PR breaks it, and that can be repaired too.
        (("b",), ("liblib.so.1()(64bit)",), True),
    ],
)
def test_other_package_with_the_same_file(
    solve: Any,  # noqa: ANN401 - See the fixture.
    monkeypatch: pytest.MonkeyPatch,
    ours: tuple[str, ...],
    theirs: tuple[str, ...],
    *,
    is_conflict: bool,
) -> None:
    """If the other one needs something that is no longer published, nobody can have both."""
    other = entry("other", needs=theirs)
    solver = solve({"base": [OLD_LIBRARY, other, entry("b")]}, {"base": [entry("lib-libs", "2", needs=ours)]})
    expected = {("lib-libs", "other")} if is_conflict else set()
    assert conflicts(monkeypatch, solver, ["lib-libs"], other) == expected


@pytest.mark.parametrize("is_new", [False, True])
@pytest.mark.parametrize(
    ("files", "expected"),
    [
        (({"/usr/bin/a": "1"}, {"/usr/sbin/a": "2"}), {"/usr/bin/a"}),
        (({"/usr/sbin/a": "1"}, {"/bin/a": "2"}), {"/usr/bin/a"}),
        (({"/lib64/a": "1"}, {"/usr/lib64/a": "2", "/usr/lib/a": "3"}), {"/usr/lib64/a"}),
        (({"/usr/bin/a": "1"}, {"/usr/sbin/a": "1"}), set()),
        (({"/usr/bin/a": "1"}, {"/opt/bin/a": "2"}), set()),
        # Only the start of a path counts.
        (({"/usr/share/a/usr/sbin/a": "1"}, {"/usr/share/a/usr/bin/a": "2"}), set()),
        # A package can name the same place twice, and only have the file at one of them.
        (({"/usr/bin/a": "1", "/usr/sbin/a": ""}, {"/usr/sbin/a": "2"}), {"/usr/bin/a"}),
        (({"/usr/bin/a": "1"}, {"/usr/sbin/a": "", "/usr/bin/a": "2"}), {"/usr/bin/a"}),
        (({"/usr/sbin/a": ""}, {"/usr/bin/a": "2"}), set()),
        (({"/usr/bin/a": "1"}, {"/usr/sbin/a": ""}), set()),
    ],
)
def test_directories_that_are_links(
    solve: Any,  # noqa: ANN401 - See the fixture.
    monkeypatch: pytest.MonkeyPatch,
    files: tuple[dict[str, str], dict[str, str]],
    expected: set[str],
    *,
    is_new: bool,
) -> None:
    """What counts is where a file ends up. One that a package only names (%ghost) conflicts with nothing."""
    ours, theirs = files

    def entries(content_of: dict[str, str]) -> dict[str, Any]:
        return {
            path: SimpleNamespace(
                content=content,
                matches=lambda other, content=content: not content or other.content in {"", content},
            )
            for path, content in content_of.items()
        }

    def package(name: str, content_of: dict[str, str]) -> Package:
        content = {path: File(0o100755, ghost=not text) for path, text in content_of.items()}
        return Package(name, "2", "1", files=content, path=Path(name))

    other = entry("lib-other" if is_new else "other")
    other.files = [(None, f"{path.rpartition('/')[0]}/", path.rpartition("/")[2]) for path in theirs]
    new = [entry("lib-libs", "2"), *([other] if is_new else [])]
    solver = solve({"base": [OLD_LIBRARY, *([] if is_new else [other])]}, {"base": new})
    listed = {"lib-libs": entries(ours), other.name: entries(theirs)}
    monkeypatch.setattr(compare.rpms, "file_entries", lambda path: listed[str(path)])
    monkeypatch.setattr(
        compare.repositories, "file_entries", lambda packages, _: {p.name: listed[p.name] for p in packages}
    )
    build = Side([package("lib-libs", ours), *([package("lib-other", theirs)] if is_new else [])])
    data: Any = SimpleNamespace(solver=solver, others=[] if is_new else [other], work=Path())
    found, _ = compare._conflicts(data, build, "after")  # noqa: SLF001 - This needs no real packages.
    assert found == {Change("file-conflict", "lib-libs", other.name, place) for place in expected}


def test_new_packages_with_the_same_file(solve: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    """It does not matter that one of them was not published so far."""
    solver = solve({"base": [OLD_LIBRARY]}, {"base": [entry("lib-libs", "2"), entry("lib-new", "2")]})
    assert conflicts(monkeypatch, solver, ["lib-libs", "lib-new"]) == {("lib-libs", "lib-new")}


def test_exclusions_of_a_completely_new_package(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """Nobody has it yet, so its Conflicts hurt nobody. But it can still replace other packages."""
    published = {"base": [entry("lib-libs"), entry("other"), entry("rival")]}
    new = entry("lib-new", "2", conflicts=[("rival", None, None, None)], obsoletes=["other"])
    broken = others(solve(published, {"base": [entry("lib-libs", "2"), new]}))
    assert broken == {("review", "other", "lib-new has Obsoletes: other")}


@pytest.mark.parametrize(
    ("repository", "needs", "is_replaced"),
    [("base", (), True), ("base", ("nothing",), False), ("base", ("other",), False), ("builddeps", (), False)],
)
def test_package_that_the_build_replaces(
    solve: Any,  # noqa: ANN401 - See the fixture.
    repository: str,
    needs: tuple[str, ...],
    *,
    is_replaced: bool,
) -> None:
    """It is not broken as well, if customers can install the new one. But everything that needs it is."""
    published = {
        "base": [OLD_LIBRARY, entry("other", needs=("liblib.so.1()(64bit)",)), entry("suite", needs=("other",))]
    }
    build: dict[str, list[Any]] = {"base": [NEW_LIBRARY], "builddeps": []}
    build[repository].append(entry("lib-new", "2", needs=needs, obsoletes=("other",)))
    expected = {("review", "other", "lib-new has Obsoletes: other"), ("fail", "suite", "needs other")}
    expected |= set() if is_replaced else {("fail", "other", "needs liblib.so.1()(64bit)")}
    assert others(solve(published, build)) == expected


def test_customers_of_base_do_not_have_build_dependencies(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """A package that moves to Build Dependencies is out of reach for packages in Base."""
    published = {
        "base": [OLD_LIBRARY, entry("tool", needs=("lib-libs",))],
        "builddeps": [entry("extra", needs=("lib-libs",))],
    }
    assert others(solve(published, {"builddeps": [NEW_LIBRARY]})) == {("fail", "tool", "needs lib-libs")}


def test_new_package_without_its_dependency(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """A dependency that nobody can meet counts, unless the published package has the same problem."""
    published = {"base": [entry("lib-libs", needs=("broken",)), entry("broken", needs=("nothing",))]}
    solver = solve(published, {"base": [entry("lib-libs", "2", needs=("broken", "new-problem"))]})
    old, new = ((solver.broken_builds(side), [Package("lib-libs", "1", "1")]) for side in (PUBLISHED, "after"))
    changes = dependencies.compare_builds(old, new)
    assert {(KINDS[c.kind].level, c.package, c.detail) for c in changes} == {("fail", "lib-libs", "needs new-problem")}


def test_new_package_that_excludes_what_it_needs(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """Nothing is missing, so the reason has to name the conflict."""
    published = {"base": [entry("lib-libs", needs=("a",)), entry("other", has=("a",))]}
    solver = solve(published, {"base": [entry("lib-libs", "2", needs=("a",), conflicts=[ANY])]})
    assert solver.broken_builds("after") == {
        "lib-libs": {
            "package lib-libs-1-2.x86_64 conflicts with other provided by other-1-1.x86_64",
            "package lib-libs-1-2.x86_64 requires a, but none of the providers can be installed",
        }
    }


def test_obsoletes_and_providers(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """The other checks ask which new package replaces another one, and who still has a library."""
    compat = entry("compat", has=("liblib.so.1()(64bit)",), obsoletes=("lib-tool",))
    published = {"base": [entry("lib-old"), entry("lib-tool"), compat]}
    solver = solve(published, {"base": [entry("lib-new", "2", obsoletes=("lib-old",))]})
    solver.look_from("after", "base")
    assert solver.heirs(Package("lib-old", "1", "1")) == ["lib-new"]
    assert solver.heirs(Package("lib-tool", "1", "1")) == []
    versions = solver.versions({"lib-old", "lib-tool", "lib-new", "compat"})
    assert versions == {"lib-old": "", "lib-new": "1-2", "compat": "1-1"}, "lib-tool just disappears"
    assert solver.providers("liblib.so.1") == ["compat"]
    assert solver.providers("liblib.so.2") == []


def test_users_of_a_library(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """RPM knows which symbol versions they need. Packages of the same component do not count."""
    needs = ("liblib.so.1()(64bit)", "liblib.so.1(LIB_PRIVATE)(64bit)")
    solver = solve({"base": [OLD_LIBRARY, entry("tool", needs=needs), entry("lib-tool", needs=needs)]}, {"base": []})
    assert solver.users("liblib.so.1") == {"tool": {"", "LIB_PRIVATE"}}
    assert solver.users("liblib.so.2") == {}


def test_packages_that_need_a_component(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """A module often only needs the program that loads it, and maybe only in a scriptlet."""
    published = {
        "base": [
            OLD_LIBRARY,
            entry("lib-tool", needs=("liblib.so.1()(64bit)",), has=("lib(abi)", "/usr/bin/lib")),
            # The program with the library in it needs the package that the modules need.
            entry("lib-embedded", needs=("lib-common",)),
            entry("lib-common"),
            # Another variant has its own modules, although it needs that package too.
            entry("lib-variant", needs=("lib-common",), has=("lib(abi-2)",)),
            entry("linked", needs=("liblib.so.1()(64bit)",)),
            entry("module", needs=("lib(abi)",)),
            entry("script", needs=("/usr/bin/lib",)),
            entry("plugin", before=("lib-tool",)),
            entry("suite", needs=("module",)),
            entry("common-module", needs=("lib-common",)),
            entry("other-module", needs=("lib(abi-2)",)),
        ],
        "builddeps": [entry("lib-extra", needs=("lib-tool",)), entry("devel", needs=("lib-extra",))],
        "nvidia": [entry("driver", needs=("lib(abi)",))],
        "sources": [entry("app", arch="src", needs=("lib-tool",))],
    }
    solver = solve(published, {"base": [NEW_LIBRARY]})
    assert solver.dependents("lib-libs") == {"linked", "module", "script", "plugin", "devel", "driver"}
    assert solver.dependents("lib-embedded") == {"common-module"}
    assert solver.dependents("lib-variant") == {"other-module", "common-module"}
    assert solver.dependents("lib-gone") == set()


def test_package_of_the_same_name_from_another_component(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """If that one is not older, dnf never offered ours, and nothing disappears without it."""
    theirs = entry("lib-tool", "5")
    theirs.rpm_sourcerpm = "other-1-5.src.rpm"
    solver = solve({"base": [theirs, entry("lib-tool", "3"), entry("lib-tool", "7")]}, {"base": []})
    solver.look_from("after", "base")
    assert solver.versions({"lib-tool"}) == {"lib-tool": "1-5"}
    assert solver.heirs(Package("lib-tool", "1", "3")) == ["lib-tool"]
    assert solver.heirs(Package("lib-tool", "1", "7")) == []


@pytest.mark.parametrize("taken", [True, False])
def test_package_that_a_build_takes_from_another_component(solve: Any, *, taken: bool) -> None:  # noqa: ANN401
    """From now on, it is ours, and so is what it replaces and needs."""
    theirs = entry("tool", needs=("liblib.so.1()(64bit)",), has=("old-tool",), obsoletes=["rival"])
    ours = entry("tool", "2", obsoletes=["rival"])
    ours.rpm_sourcerpm = "lib-1-2.src.rpm"
    broken = entry("tool-extra", needs=("nothing",))
    published = {"base": [OLD_LIBRARY, theirs, broken, entry("rival"), entry("suite", needs=("old-tool",))]}
    solver = solve(published, {"base": [entry("lib-libs", "2", has=("liblib.so.1()(64bit)",)), ours]})
    solver.taken = {"tool", "tool-extra"} if taken else set()
    assert solver.users("liblib.so.1") == ({} if taken else {"tool": {""}})
    assert solver.broken_builds(PUBLISHED) == ({"tool-extra": {"needs nothing"}} if taken else {})
    # What needs the old one still belongs to another component. The entry is only new if the old one was not ours.
    obsoleted = set() if taken else {("review", "rival", "tool has Obsoletes: rival")}
    assert others(solver) == {("fail", "suite", "needs old-tool")} | obsoleted


def test_what_an_update_installs(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """A new version of our own takes the place of the old one even if its number is too low."""
    build = [entry("lib-libs", "1", needs=("lib-data",)), entry("lib-data", "1"), entry("lib-other", "1")]
    solver = solve({"base": [entry("lib-libs", "2")]}, {"base": build})
    solver.look_from("after", "base")
    assert solver.heirs(Package("lib-libs", "1", "2")) == ["lib-libs"]
    assert solver.brings(["lib-libs"]) == {"lib-libs", "lib-data"}
    assert solver.brings([]) == set()


def test_groups(solve: Any) -> None:  # noqa: ANN401 - See the fixture.
    """Packages that exclude each other are not in the same transaction, and there are few of these."""
    names = [f"lib-{letter}" for letter in "abcdef"]
    build = [entry(name, "2", conflicts=[("lib-b", None, None, None)] if name == "lib-e" else ()) for name in names]
    solver = solve({"base": []}, {"base": build})
    solver.look_from("after", "base")
    assert solver.groups(names) == [names[:3], names[3:]]
    assert solver.groups(names[:4]) == [names[:4]]
    assert solver.groups([]) == []


@pytest.mark.parametrize(
    ("answers", "error"),
    [
        # Without any content, curl writes no file, but it does not fail either.
        ([None, "good"], ""),
        (["broken", None, "good"], ""),
        ([22, "good"], ""),
        ([None, None, None], "`https://a/b.rpm` is empty or broken"),
        ([None, 22, 22], "`curl: exit code 22`"),
    ],
)
def test_answers_of_the_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answers: list[str | int | None], error: str
) -> None:
    """An empty or broken file is as bad as none, so everything that is not good is downloaded again after a pause."""
    requests: list[int] = []
    slept: list[int] = []

    def run(*_: object, **options: str) -> subprocess.CompletedProcess[str]:
        requests.append(options["input"].count("url = "))
        answer = answers[len(requests) - 1]
        for name, content in (("a", "good"), ("b", answer)):
            if isinstance(content, str) and f"{name}.rpm" in options["input"]:
                (tmp_path / name).write_text(content, encoding="utf-8")
        return subprocess.CompletedProcess([], answer if isinstance(answer, int) else 0, stderr="")

    monkeypatch.setattr(repositories, "PAUSES", [1, 2])
    monkeypatch.setattr(repositories.time, "sleep", slept.append)
    monkeypatch.setattr(repositories.subprocess, "run", run)
    files = [(f"https://a/{name}.rpm", tmp_path / name, 4) for name in "ab"]
    with pytest.raises(UnfinishedError, match=re.escape(error)) if error else nullcontext():
        repositories.download(files, lambda path: path.read_text("utf-8") == "good")
    assert requests == [2, *[1] * (len(answers) - 1)]
    assert slept == [1, 2][: len(answers) - 1]


LATE = "curl: (28) Failed to connect to a port 443 after {} ms: Timeout was reached"
REFUSED = "curl: (22) The requested URL returned error: {}"


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        ([LATE.format(number) for number in range(30000, 30016)], [LATE.format(30000)]),
        ([REFUSED.format(404), LATE.format(1), REFUSED.format(404)], [REFUSED.format(404), LATE.format(1)]),
        ([REFUSED.format(number) for number in (404, 500, 503)], [REFUSED.format(n) for n in (404, 500, 503)]),
        ([], ["curl: exit code 28"]),
    ],
)
def test_messages_of_curl(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, lines: list[str], expected: list[str]
) -> None:
    """It writes one for each file. Each different one appears once, as a whole."""
    answer = subprocess.CompletedProcess([], 28, stderr="".join(f"{line}\n" for line in lines))
    monkeypatch.setattr(repositories, "PAUSES", [])
    monkeypatch.setattr(repositories.subprocess, "run", lambda *_, **__: answer)
    with pytest.raises(UnfinishedError) as error:
        repositories.download([("https://a/a.rpm", tmp_path / "a", 0)], lambda _: True)
    text = f"a download failed, {', '.join(f'`{message}`' for message in expected)}"
    assert str(error.value) == text
    assert sentence(text) == text


def test_file_that_is_cut_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Only the start of a package is needed for its header, but all of that."""
    monkeypatch.setattr(repositories, "PAUSES", [])
    monkeypatch.setattr(repositories, "_fetch", lambda files: files[0][1].write_text("good", encoding="utf-8") and "")
    repositories.download([("https://a/a.rpm", tmp_path / "a", 4)], lambda _: True)
    with pytest.raises(UnfinishedError):
        repositories.download([("https://a/a.rpm", tmp_path / "a", 5)], lambda _: True)


@pytest.mark.parametrize("text", ["", "<html>Sorry</html>", "<html>", "nothing"])
def test_index_that_is_no_index(tmp_path: Path, text: str) -> None:
    """The server can also answer with something else."""
    repositories.write([entry("a")], tmp_path / "right")
    assert repositories._is_index(tmp_path / "right/repodata/repomd.xml")  # noqa: SLF001 - The rest needs a server.
    (tmp_path / "repomd.xml").write_text(text, encoding="utf-8")
    assert not repositories._is_index(tmp_path / "repomd.xml")  # noqa: SLF001


@pytest.mark.parametrize("broken", ["repomd.xml", "primary.xml.gz", "filelists.xml.gz", "a.rpm"])
def test_broken_file_in_a_repository(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: str) -> None:
    """The index names the checksums of everything else. What does not match is downloaded again."""
    package = entry("a")
    package.pkgId = hashlib.sha256(b"content").hexdigest()
    repositories.write([package], tmp_path / "base/x86_64")
    (tmp_path / "base/x86_64/a.rpm").write_bytes(b"content")
    names: list[str] = []

    def fetch(files: list[tuple[str, Path, int]]) -> str:
        for url, path, _ in files:
            names.append(path.name)
            path.parent.mkdir(parents=True, exist_ok=True)
            content = (tmp_path / url.removeprefix(f"{repositories.SERVER}/")).read_bytes()
            path.write_bytes(b"broken" if path.name == broken and names.count(broken) == 1 else content)
        return ""

    monkeypatch.setattr(repositories, "PAUSES", [0])
    monkeypatch.setattr(repositories, "_fetch", fetch)
    base = repositories.load("base", "base/x86_64", tmp_path / "cache", None, files=True)
    [path] = repositories.download_packages(base.packages, tmp_path / "packages")
    assert path.read_bytes() == b"content"
    assert sorted(names) == sorted(["repomd.xml", "primary.xml.gz", "filelists.xml.gz", "a.rpm", broken])


def test_newest_build() -> None:
    """Only the newest build of a component counts, wherever its packages are, and later ones only if asked for."""
    base = repositories.Repository("base", "", "", [entry("lib-libs", "9"), entry("lib-libs", "10")])
    base.later = [entry("lib-libs", "11")]
    extra = repositories.Repository("builddeps", "", "", [entry("lib-devel", "10"), entry("lib-gone", "9")])
    build = repositories.newest_build("lib", [base, extra])
    assert [(name, package.name, package.release) for name, package in build] == [
        ("base", "lib-libs", "10"),
        ("builddeps", "lib-devel", "10"),
    ]
    [(_, today)] = repositories.newest_build("lib", [base, extra], today=True)
    assert version_of(today.rpm_sourcerpm) == "1-11"
