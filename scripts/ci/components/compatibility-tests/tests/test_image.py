# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that no update and no difference gets lost between the packages and the comparison.

The scripts run in an image with the tools of Azure Linux. Here, stand-ins take the place of these.
"""

from __future__ import annotations

import gzip
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

TESTS = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _image(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Make the scripts importable, and start with fresh ones that work in an empty directory."""
    monkeypatch.syspath_prepend(str(TESTS.parent / "compatibility"))
    monkeypatch.syspath_prepend(str(TESTS / "image"))
    rules = importlib.import_module("rules")

    def compare(pair: Any, old: dict[str, str], new: dict[str, str], _: object) -> set[Any]:  # noqa: ANN401
        gone = {rules.Change("header-gone", pair[0].name, "", path) for path in old.keys() - new.keys()}
        both = [path for path in old.keys() & new.keys() if old[path] != new[path]]
        return gone | {rules.Change("macro-changed", pair[0].name, "", path, new[path]) for path in both}

    stands_in: dict[str, dict[str, Any]] = {
        "headers": {"compare": compare},
        "libraries": {"is_header": lambda _, path: path.endswith(".h")},
        "metadata": {},
        "repositories": {"ENABLED": {"base": ("base",), "builddeps": ("base", "builddeps")}, "PAUSES": []},
        "rpm": {"labelCompare": lambda old, new: (old > new) - (old < new)},
        "rpms": {},
    }
    for name, content in stands_in.items():
        module = ModuleType(name)
        module.__dict__.update(content)
        monkeypatch.setitem(sys.modules, name, module)
    for name in ("collect", "examine"):
        monkeypatch.delitem(sys.modules, name, raising=False)
        monkeypatch.setattr(importlib.import_module(name), "DATA", tmp_path)
    (tmp_path / "builds").mkdir()


def _package(version: str, epoch: str = "0") -> tuple[str, Any]:
    """Describe a published package."""
    return "base", SimpleNamespace(name="a-devel", epoch=epoch, version=version, release="1", pkgId=version)


def _store(tmp_path: Path, version: str, texts: dict[str, str]) -> None:
    """Store a build with one package."""
    with gzip.open(tmp_path / "builds" / f"a-{version}-1.src.rpm.json.gz", "wt", encoding="utf-8") as stream:
        json.dump({"a-devel": {"version": version, "release": "1", "texts": texts}}, stream)


UPDATE = ["a", "a-1-1.src.rpm", "a-2-1.src.rpm"]


def test_a_build_that_lost_all_headers_is_not_skipped() -> None:
    """Otherwise, the build before it would be compared with a later one, and nobody would see what happened."""
    collect = importlib.import_module("collect")
    builds = {"a": {f"a-{version}-1.src.rpm": [_package(version)] for version in "123"}}
    assert collect.header_updates(builds, {"1", "3"}) == [("a", "a-1-1.src.rpm", "a-2-1.src.rpm")], "it is there"


def test_packages_without_a_source_package_are_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """There are some in the repositories. They must not stop the others from being compared."""
    collect = importlib.import_module("collect")
    packages = [_package(version)[1] for version in "123"]
    for package, source in zip(packages, ("a-1-1.src.rpm", None, "a-3-1.src.rpm"), strict=True):
        package.rpm_sourcerpm = source
    found = SimpleNamespace(packages=packages)
    monkeypatch.setattr(collect.repositories, "load", lambda *_, **__: found, raising=False)
    builds, _ = collect.published(headers=False)
    assert collect.version_updates(builds) == [("a", "a-1-1.src.rpm", "a-3-1.src.rpm")], "the others are there"


def test_the_epoch_decides_which_build_is_newer() -> None:
    """If the numbers of a project start again, its packages get a higher epoch. One package that has it is enough."""
    collect = importlib.import_module("collect")
    builds = {"a": {"a-2-1.src.rpm": [_package("2")], "a-1-1.src.rpm": [_package("1"), _package("1", "1")]}}
    assert collect.version_updates(builds) == [("a", "a-2-1.src.rpm", "a-1-1.src.rpm")], "from 2 to 1:1"


def test_a_package_that_lost_all_headers_is_a_finding(tmp_path: Path) -> None:
    """It is stored without headers and without a download, and the comparison sees it."""
    _store(tmp_path, "1", {"/usr/include/a.h": ""})
    importlib.import_module("collect").collect_build("a-2-1.src.rpm", [_package("2")[1]], set())
    found = importlib.import_module("examine").compare_headers(UPDATE)
    assert found == {"a-devel": [["review", "header-gone", "/usr/include/a.h", ""]]}, "its header is gone"


def test_other_files_do_not_count_as_headers(tmp_path: Path) -> None:
    """What is collected is more than what the check takes for a header."""
    _store(tmp_path, "1", {"/usr/include/a.h": "", "/usr/include/a.txt": ""})
    _store(tmp_path, "2", {"/usr/include/b.txt": ""})
    examine = importlib.import_module("examine")
    assert list(examine.compare_headers(UPDATE)["a-devel"][0]) == ["review", "header-gone", "/usr/include/a.h", ""], (
        "only the header"
    )
    _store(tmp_path, "1", {"/usr/include/a.txt": ""})
    assert examine.compare_headers(UPDATE) is None, "without a header, there is nothing to compare"


def test_long_details_are_complete(tmp_path: Path) -> None:
    """Two versions of the check can differ at the end of a long one."""
    text = "x" * 5000 + "end"
    _store(tmp_path, "1", {"/usr/include/a.h": ""})
    _store(tmp_path, "2", {"/usr/include/a.h": text})
    found = importlib.import_module("examine").compare_headers(UPDATE)
    assert found["a-devel"][0][3] == text, "nothing is cut"


def _fail_times(number: int) -> Any:  # noqa: ANN401 - It is a function that counts.
    """Return an action that only works after it has failed some times."""
    waiting = [ConnectionError("down")] * number

    def action() -> str:
        if waiting:
            raise waiting.pop()
        return "done"

    return action


def test_only_failures_use_up_the_patience(monkeypatch: pytest.MonkeyPatch) -> None:
    """After any number of downloads that worked, a short outage is no problem, also if several notice it."""
    collect = importlib.import_module("collect")
    pauses: list[int] = []
    monkeypatch.setattr(collect.time, "sleep", pauses.append)
    assert [collect.patiently(_fail_times(0)) for _ in range(20)] == ["done"] * 20, "all work"
    assert pauses == [], "nothing waits"
    assert [collect.patiently(_fail_times(2)) for _ in range(8)] == ["done"] * 8, "each one is tried again"


def test_nothing_waits_any_more_if_the_server_stays_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hundreds of downloads that all wait would take days."""
    collect = importlib.import_module("collect")
    pauses: list[int] = []
    monkeypatch.setattr(collect.time, "sleep", pauses.append)
    for _ in range(3):
        with pytest.raises(ConnectionError):
            collect.patiently(_fail_times(100))
    assert pauses == list(collect.PAUSES), "only the first one waited"


def test_a_successor_has_to_be_where_customers_get_it() -> None:
    """If a package moves from Base to Build Dependencies, it is gone for a system that only has Base."""
    examine = importlib.import_module("examine")

    def package(name: str, repository: str, *requires: str) -> Any:  # noqa: ANN401 - It stands in for a class.
        return SimpleNamespace(name=name, repository=repository, requires=frozenset(requires), provides=frozenset())

    new = {"a": package("a", "builddeps", "b"), "b": package("b", "builddeps"), "heir": package("heir", "builddeps")}
    world = examine.World({"heir": ["old"]}, new)
    assert world.heirs(package("a", "base")) == [], "Base does not have it"
    assert world.heirs(package("old", "base")) == [], "the same applies to what obsoletes it"
    assert world.brings(package("a", "base")) == set(), "so it brings nothing"
    assert world.heirs(package("a", "builddeps")) == ["a"], "others still get it"
    assert world.heirs(package("old", "builddeps")) == ["heir"], "also under a new name"
    assert world.brings(package("a", "builddeps")) == {"a", "b"}, "with what it needs"
