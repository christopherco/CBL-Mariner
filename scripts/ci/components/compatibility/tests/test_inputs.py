# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test which packages the comparison gets: from the build jobs, and what customers have so far.

This needs the tools of the comparison, so it only runs in its container.
"""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import metadata
import pytest
from libraries import Side
from packages import File, Package

if TYPE_CHECKING:
    from pathlib import Path

inputs = pytest.importorskip("inputs")
test_dependencies = pytest.importorskip("test_dependencies")
PUBLISHED = ("bios-data", "tool-doc", "tool-firmware")
# Most tests replace this.
ADD_SIDE = inputs.Inputs.add_side


def read(path: Path, repository: str) -> Package:
    """Describe a package by its path. The component is the name of its directory, or the start of its own name."""
    stem, _, arch = path.name.removesuffix(".rpm").rpartition(".")
    name, version, release = stem.rsplit("-", 2)
    component = path.parent.name.removeprefix("from-") if "from-" in path.parent.name else name.partition("-")[0]
    source = f"{component}-{version}-{release}.src.rpm"
    return Package(name, version, release, arch=arch, source=source, repository=repository, path=path)


@pytest.fixture(autouse=True)
def _without_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the names of the files matter here."""
    monkeypatch.setattr(inputs.rpms, "read", read)
    monkeypatch.setattr(inputs.repositories, "describe", list)
    monkeypatch.setattr(inputs.repositories, "write", lambda *_: None)

    def add_side(data: Any, side: str, packages: list[Package], debug: list[Path]) -> None:  # noqa: ANN401
        data.sides[side] = Side(packages)
        data.evidence["debug"] = debug

    monkeypatch.setattr(inputs.Inputs, "add_side", add_side)


def collect(builds: Path, arch: str) -> tuple[set[str], list[str]]:
    """Read the builds with the PR. Return the components that can be compared, and the packages."""
    solver = SimpleNamespace(replaced={}, add=lambda *_: None)
    published = [
        Package(name, "1", "1", arch="noarch", source=f"{name.partition('-')[0]}-1-1.src.rpm") for name in PUBLISHED
    ]
    # Only the build without the PR takes this one from another component, so it does not have to be here.
    published.append(Package("fonts", "1", "1", arch="noarch", source="fonts-1-1.src.rpm", successor="tool"))
    data = inputs.Inputs(arch, ["bios", "tool"], None, builds, solver, {inputs.PUBLISHED: Side(published)})
    data.shadowed["after"] = []
    data.builds = inputs.read_statuses(arch, data.components, builds)
    inputs._add_build(data, "after", builds, *inputs._read_build(data, "after", builds))  # noqa: SLF001
    names = [f"{package.repository}/{package.path.name}" for package in data.sides["after"].packages]
    return data.built["after"], sorted(names + [path.name for path in data.evidence["debug"]])


def job(builds: Path, arch: str, status: dict[str, str], *files: str) -> None:
    """Store what a build job hands over."""
    directory = builds / f"build-after-{arch}"
    for name in files:
        path = directory / "rpms" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    directory.mkdir(exist_ok=True)
    text = json.dumps({name: {"status": value} for name, value in status.items()})
    (directory / "status.json").write_text(text, encoding="utf-8")


def test_packages_without_machine_code_come_from_the_other_architecture(tmp_path: Path) -> None:
    """Production publishes them for both, so they do not disappear. One that both builds have only counts once."""
    job(
        tmp_path,
        "x86_64",
        {"bios": "built", "tool": "built"},
        "rpm-base/bios-1-1.x86_64.rpm",
        "rpm-base/bios-data-1-1.noarch.rpm",
        "rpm-base/tool-doc-1-1.noarch.rpm",
        "rpm-base/tool-firmware-1-1.noarch.rpm",
    )
    ours = [f"debug/tool-{kind}-1-1.aarch64.rpm" for kind in ("debuginfo", "debugsource")]
    ours += ["rpm-sdk/tool-1-1.aarch64.rpm", "rpm-base/tool-doc-1-1.noarch.rpm"]
    job(tmp_path, "aarch64", {"bios": "foreign", "tool": "built"}, *ours)
    components, packages = collect(tmp_path, "aarch64")
    assert components == {"bios", "tool"}
    assert packages == [
        "base/bios-data-1-1.noarch.rpm",
        "base/tool-doc-1-1.noarch.rpm",
        "base/tool-firmware-1-1.noarch.rpm",
        "builddeps/tool-1-1.aarch64.rpm",
        "tool-debuginfo-1-1.aarch64.rpm",
    ]


def test_components_without_a_build_are_left_out(tmp_path: Path) -> None:
    """Their packages did not disappear."""
    job(tmp_path, "x86_64", {"bios": "failed", "tool": "built"})
    job(tmp_path, "aarch64", {"bios": "foreign", "tool": "timeout"})
    assert collect(tmp_path, "aarch64")[0] == set()
    assert collect(tmp_path / "nothing", "aarch64") == (set(), [])
    for text in ("", "[]"):
        (tmp_path / "build-after-x86_64/status.json").write_text(text, encoding="utf-8")
        assert collect(tmp_path, "x86_64")[0] == set()


@pytest.mark.parametrize(("missing", "expected"), [("tool-firmware", {"bios"}), ("tool-1", {"bios", "tool"})])
def test_other_build_failed(tmp_path: Path, missing: str, expected: set[str]) -> None:
    """Without it, a missing package without machine code could still come from there. Others really are gone."""
    ours = [
        "bios-data-1-1.noarch.rpm",
        "tool-1-1.x86_64.rpm",
        "tool-doc-1-1.noarch.rpm",
        "tool-firmware-1-1.noarch.rpm",
    ]
    files = [f"rpm-base/{name}" for name in ours if not name.startswith(missing)]
    job(tmp_path, "x86_64", {"bios": "built", "tool": "built"}, *files)
    job(tmp_path, "aarch64", {"bios": "foreign", "tool": "failed"})
    assert collect(tmp_path, "x86_64")[0] == expected


def published(text: str) -> Any:  # noqa: ANN401 - A native class.
    """Describe a published package, given as COMPONENT/NAME-VERSION.

    Behind an @ can be the repository, and behind an = the version of the source, if that is another one.
    """
    text = text.partition("@")[0]
    component, _, file = text.partition("/")
    component, _, source = component.partition("=")
    name, _, version = file.rpartition("-")
    package = test_dependencies.entry(name)
    package.version, package.rpm_sourcerpm = version, f"{component}-{source or version}-1.src.rpm"
    return package


@pytest.mark.parametrize(
    ("customers", "builds", "expected"),
    [
        # Nothing special: the highest version of each package, also if it is from an earlier build.
        (
            ["ruby/ruby-3", "ruby/ruby-2", "ruby/ruby-gem-9", "ruby/old-1"],
            ([], ["ruby/ruby-4", "ruby/ruby-gem-4"]),
            {"published": ["ruby-3", "ruby-gem-9"], "build": ["ruby-4", "ruby-gem-4"]},
        ),
        # It can be in any of the repositories that builds go to.
        (
            ["ruby/ruby-3", "ruby/ruby-2@builddeps", "ruby/gem-1", "ruby/gem-2@builddeps"],
            ([], ["ruby/ruby-4", "ruby/gem-3"]),
            {"published": ["ruby-3", "gem-2"], "build": ["ruby-4", "gem-3"]},
        ),
        # What a separate repository has belongs to another component, whatever its source is called.
        (
            ["ruby/ruby-3", "ruby/ruby-5@cloud-native", "ruby/extra-1@cloud-native"],
            (["ruby/ruby-4"], ["ruby/ruby-6"]),
            {
                "published": ["ruby-5"],
                "build": ["ruby-6"],
                "taken": ["ruby"],
                "others": ["extra"],
                "version": ["5-1 from cloud-native"],
            },
        ),
        # If the build is not higher, it is compared with ours. The other one is left out.
        (
            ["ruby/ruby-3", "ruby/ruby-5@cloud-native", "ruby/gem-3@microsoft", "gem/gem-1"],
            (["ruby/ruby-4"], ["ruby/ruby-5", "ruby/gem-2"]),
            {
                "published": ["ruby-3", "gem-1"],
                "build": ["ruby-5", "gem-2"],
                "taken": ["gem"],
                "outranked": ["ruby-5-1 from cloud-native/ruby", "gem-3-1 from microsoft/ruby"],
                "version": ["3-1"],
            },
        ),
        # Nobody gets the other one either.
        (
            ["ruby/ruby-5", "ruby/ruby-5@cloud-native", "gem/gem-3", "ruby/gem-4@cloud-native"],
            ([], ["ruby/ruby-6", "ruby/gem-2"]),
            {"published": ["ruby-5"], "build": ["ruby-6"], "shadowed": ["gem-3-1 from gem"], "others": ["gem"]},
        ),
        # Customers keep it if the PR removes ours.
        (
            ["ruby/ruby-3", "ruby/ruby-5@cloud-native"],
            (["ruby/ruby-4"], []),
            {"others": ["ruby"], "version": ["5-1 from cloud-native"]},
        ),
        # A build takes the place of a package from another component.
        (
            ["ruby/ruby-3", "gem/gem-1", "gem/gem-doc-1"],
            (["ruby/ruby-4"], ["ruby/ruby-4", "ruby/gem-2"]),
            {"published": ["ruby-3", "gem-1"], "build": ["ruby-4", "gem-2"], "taken": ["gem"], "others": ["gem-doc"]},
        ),
        # The component itself is new.
        (
            ["gem/gem-1"],
            ([], ["ruby/gem-2"]),
            {"published": ["gem-1"], "build": ["gem-2"], "taken": ["gem"], "version": ["1-1 from gem"]},
        ),
        # Another component has a version that is not lower, so nobody gets one package, or none at all.
        (
            ["ruby/ruby-3", "ruby/gem-1", "gem/gem-2"],
            ([], ["ruby/ruby-4", "ruby/gem-2"]),
            {
                "published": ["ruby-3"],
                "build": ["ruby-4"],
                "shadowed": ["gem-2-1 from gem"],
                "others": ["gem"],
                "version": ["3-1"],
            },
        ),
        (
            ["gem=8/gem-5", "ruby/gem-1", "docs/gem-doc-6", "ruby/gem-doc-1"],
            ([], ["ruby/gem-2", "ruby/gem-doc-2"]),
            {
                "shadowed": ["gem-5-1 from gem", "gem-doc-6-1 from docs"],
                "others": ["gem", "gem-doc"],
                "version": ["5-1 from gem, 6-1 from docs"],
            },
        ),
        # The other component is part of the same PR.
        (
            ["ruby/ruby-3", "json/json-1"],
            ([], ["ruby/ruby-4", "ruby/json-2", "json/json-3"]),
            {"published": ["ruby-3", "json-1"], "build": ["ruby-4", "json-3"], "shadowed": ["json-3-1 from json"]},
        ),
    ],
)
def test_what_customers_have(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    customers: list[str],
    builds: tuple[list[str], list[str]],
    expected: dict[str, list[str]],
) -> None:
    """They get the highest version of a package, whatever component it is from."""

    def load(_: object, name: str, path: str, **_options: bool) -> Any:  # noqa: ANN401 - Like the original.
        packages = [published(text) for text in customers if (text.partition("@")[2] or "base") == name]
        return inputs.repositories.Repository(name, "", "", packages if path == f"{name}/x86_64" else [])

    def download(wanted: list[Any], directory: Path) -> list[Path]:
        return [
            directory / f"from-{inputs.component_of(p.rpm_sourcerpm)}/{p.name}-{p.version}-1.x86_64.rpm" for p in wanted
        ]

    def build(files: list[str]) -> tuple[list[Package], list[Path]]:
        parts = (text.partition("/") for text in files)
        return [read(tmp_path / f"from-{component}/{file}-1.x86_64.rpm", "base") for component, _, file in parts], []

    def names(side: Side) -> set[str]:
        return {f"{package.name}-{package.version}" for package in side.packages}

    monkeypatch.setattr(inputs.Inputs, "load", load)
    monkeypatch.setattr(inputs.repositories, "download_packages", download)
    sides = dict(zip(inputs.SIDES, map(build, builds), strict=True))
    monkeypatch.setattr(inputs, "_read_build", lambda _data, side, _builds: sides[side])
    monkeypatch.setattr(inputs, "_read_status", lambda _: {name: {"status": "built"} for name in ("ruby", "json")})
    data = inputs.collect("x86_64", {"components": {"ruby": "", "json": ""}, "as_of": 1}, tmp_path, tmp_path / "work")

    old, new = data.pair("after")
    taken, shadowed = data.taken["after"], data.shadowed["after"]
    assert names(old) == set(expected.get("published", []))
    assert names(new) == set(expected.get("build", []))
    assert [rival.ours.name for rival in taken] == expected.get("taken", [])
    assert [f"{rival.ours.name}-{rival.version} from {rival.component}" for rival in shadowed] == expected.get(
        "shadowed", []
    )
    assert [f"{rival.ours.name}-{rival.version} from {rival.component}" for rival in data.outranked["after"]] == (
        expected.get("outranked", [])
    )
    if version := expected.get("version"):
        assert data.versions["ruby"]["published"]["version"] == version[0]
    # Everything belongs to a changed component now. The others keep the rest.
    assert {package.component for package in old.packages} <= {"ruby", "json"}
    assert {package.name for package in data.others} == set(expected.get("others", []))
    assert data.solver.taken == {rival.ours.name for rival in taken}
    # What only the PR takes does not count without it.
    assert names(data.pair("before")[0]) == names(Side([p for p in old.packages if p.name not in data.solver.taken]))


@pytest.mark.parametrize(
    ("later", "expected"),
    [([], ("3-1", True)), (["3.5"], ("3.5-1", True)), (["4"], ("4-1", False)), (["4", "5"], ("5-1", False))],
)
def test_build_that_is_not_published_yet(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, later: list[str], expected: tuple[str, bool]
) -> None:
    """What customers get today can still be older than a merged PR, also if there was another build since."""
    packages = [published(f"ruby/ruby-{version}") for version in ("3", *later)]
    base = inputs.repositories.Repository("base", "", "", packages[:1], packages[1:])
    empty = inputs.repositories.Repository("", "", "", [])
    monkeypatch.setattr(inputs.Inputs, "load", lambda _, name, *_path, **_files: base if name == "base" else empty)
    solver = SimpleNamespace(add=lambda *_: None, add_sources=lambda *_: None)
    data = inputs.Inputs("x86_64", ["ruby"], 1, tmp_path, solver)
    build = [Package("ruby", "4", "1", source="ruby-4-1.src.rpm")]
    inputs._find_published(data, {"before": [], "after": build})  # noqa: SLF001 - The rest needs real packages.
    now = data.versions["ruby"]["now"]
    assert (now["version"], now["is_older"]) == expected


def test_packages_from_other_components_are_named() -> None:
    """The report says where customers have them from, without those that were not built."""

    def rivals(*names: str) -> list[Any]:
        parts = (name.partition("/") for name in names)
        return [
            inputs.Rival(Package(n, "2", "1", source=f"{owner}-2-1.src.rpm"), "old", "1-1") for owner, _, n in parts
        ]

    data = inputs.Inputs("x86_64", ["a", "b", "c"], None, None, None, built={"after": {"a", "c"}})
    data.sides["after"] = Side([Package("a", "2", "1", source="a-2-1.src.rpm")])
    # Customers get something of the first component, and nothing of the last one.
    data.taken["after"], data.shadowed["after"] = rivals("a/y", "a/x", "b/z"), rivals("a/v", "c/w", "b/u")
    fixed = {"component": "old", "version": "1-1"}
    assert data.takeovers() == [
        fixed | {"successor": "", "packages": ["w"]},
        fixed | {"successor": "a", "packages": ["x", "y"]},
    ]


@pytest.mark.parametrize(("origin", "expected"), [("cloud-native", {"file-gone"}), ("base", set())])
def test_new_package_that_is_not_in_base(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, origin: str, expected: set[str]
) -> None:
    """Every system can use a separate repository, so this one is compared with what builds get from now on.

    Whoever only uses Base keeps the package from there.
    """
    old = Package("tool", "1", "1", source="lib-1-1.src.rpm", files={"/usr/bin/tool": File(0o100755)})
    ours = Package("tool", "2", "1", source="ruby-2-1.src.rpm", repository="builddeps")
    monkeypatch.setattr(inputs.rpms, "read", lambda _, repository: replace(old, repository=repository))
    monkeypatch.setattr(inputs.repositories, "download_packages", lambda packages, _: [tmp_path for _ in packages])
    monkeypatch.setattr(inputs.Inputs, "load", lambda *_, **_files: inputs.repositories.Repository("", "", "", []))
    data = inputs.Inputs("x86_64", ["ruby"], None, tmp_path, None)
    data.taken = {"before": [], "after": [inputs.Rival(ours, "lib", "1-1")]}
    inputs._add_published(data, [(origin, published("lib/tool-1"))])  # noqa: SLF001 - The rest needs real packages.
    around: Any = SimpleNamespace(heirs=lambda package: [package.name], brings=lambda package: {package.name})
    changes = metadata.compare(data.sides["published"].packages, [ours], lambda *_: True, around)
    assert {change.kind for change in changes} == expected


@pytest.mark.parametrize("later", ["ruby/ruby-4", "gem/gem-2"])
def test_question_about_today(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, later: str) -> None:
    """Before the packages of the PR are published, today says nothing about it."""
    written: dict[str, list[str]] = {}
    monkeypatch.setattr(
        inputs.repositories,
        "write",
        lambda packages, path: written.update(
            {str(path.relative_to(tmp_path)): [f"{p.name}-{p.version}" for p in packages]}
        ),
    )
    solver = SimpleNamespace(
        add=lambda *_: None, add_sources=lambda *_: None, works=lambda names: dict.fromkeys(names, True)
    )
    monkeypatch.setattr(inputs, "Dependencies", lambda *_: solver)
    channel = inputs.repositories.Repository("base", "", "", [published("ruby/ruby-3"), published("gem/gem-1")])
    channel.later = [published(later)]
    separate = inputs.repositories.Repository("microsoft", "", "", [published("gem/gem-9"), published("ruby/app-1")])
    separate.later = [published("gem/gem-10")]
    data = inputs.Inputs("x86_64", ["ruby"], 1, tmp_path, None, channels=[channel, separate], sources=[channel])
    data.left_out = {"gem": separate.packages[0]}
    is_published = later.startswith("ruby")
    assert data.works_today({"app"}) == ({"app": True} if is_published else {})
    assert written.pop("today/microsoft", ["app-1"]) == ["app-1"]
    assert set(written) == ({"today/base", "today/sources/base"} if is_published else set())
    assert all(names == ["gem-1", "ruby-4"] for names in written.values())
    data.add_repositories(solver, tmp_path / "then")
    assert written["then/base"] == written["then/sources/base"] == ["gem-1", "ruby-3"]


def test_linker_script_behind_a_link(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """It can have any name and be in another package. Without its content, the library in it would not be public."""
    unpacked: dict[str, list[str]] = {}

    def unpack(package: Path, _target: Path, wanted: Any) -> None:  # noqa: ANN401 - A function.
        unpacked[package.name] = [path for path in ("/usr/lib64/a.ld", "/usr/lib64/b.ld") if wanted(path)]

    monkeypatch.setattr(inputs.rpms, "unpack", unpack)
    monkeypatch.setattr(inputs.rpms, "unpack_debug", lambda *_: None)
    monkeypatch.setattr(inputs, "find_libraries", lambda _: [])
    packages = [
        Package(
            "a-devel", "1", "1", files={"/usr/lib64/liba.so": File(0o120777, link="a.ld")}, path=tmp_path / "devel"
        ),
        Package("a-libs", "1", "1", files={"/usr/lib64/a.ld": File(0o100644)}, path=tmp_path / "libs"),
    ]
    for package in packages:
        package.path.touch()
    ADD_SIDE(inputs.Inputs("x86_64", ["a"], None, tmp_path, None), "after", packages, [])
    assert unpacked == {"devel": ["/usr/lib64/a.ld"], "libs": ["/usr/lib64/a.ld"]}
