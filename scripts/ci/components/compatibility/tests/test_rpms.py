# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test how packages are unpacked, with an archive in place of a package.

This needs RPM, so it only runs in the container of the comparison.
"""

from __future__ import annotations

import io
import os
import tarfile
from typing import TYPE_CHECKING

import pytest
from packages import File, Package

if TYPE_CHECKING:
    from pathlib import Path

rpms = pytest.importorskip("rpms")
CONTENT = b"\x7fELF and more"


@pytest.fixture
def package(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Write an archive with some files, and a tool that takes it for a package."""
    path = tmp_path / "a.rpm"
    names = ("./usr/lib64/liba.so.1", "../outside.so", "./usr/share/readme", "./usr/include/a.h", "./usr/lib64/liba.a")
    with tarfile.open(path, "w") as archive:
        for name in (*names, "./usr/bin/tool"):
            entry = tarfile.TarInfo(name)
            content = CONTENT if ".so" in name or "tool" in name else b"some text"
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    with path.open("ab") as stream:
        stream.write(bytes(1 << 20))
    tool = tmp_path / "bin/rpm2archive"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\nexec cat\n", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent}:{os.environ['PATH']}")
    return path


@pytest.mark.parametrize(("name", "expected"), [("/usr/lib64/liba.a", {"some", "text"}), ("/usr/lib64/liba.so", set())])
def test_static_libraries(monkeypatch: pytest.MonkeyPatch, package: Path, name: str, expected: set[str]) -> None:
    """They are only unpacked to look at them. The check has no other use for them."""
    monkeypatch.setattr(rpms.elf, "static_imports", lambda path: set(path.read_text(encoding="utf-8").split()))
    content = Package("a", "1", "1", files={name: File(0o100644)}, path=package)
    assert rpms.static_imports(content) == expected
    assert {path.name for path in package.parent.iterdir()} == {"a.rpm", "bin"}


def test_imports_of_a_package(monkeypatch: pytest.MonkeyPatch, package: Path) -> None:
    """Only a module can get something from the program that loads it, unless its own package has that."""
    needed = {"liba.so.1": {"get", "log", "own@V1"}, "outside.so": {"get"}, "tool": {"get", "main", "log"}}
    seen: dict[str, list[str]] = {"imports": [], "exports": []}

    def read(kind: str, paths: list[Path]) -> set[str]:
        seen[kind] += [path.name for path in paths]
        return {"log", "own"} if kind == "exports" else needed[paths[0].name]

    monkeypatch.setattr(rpms.elf, "exports", lambda paths: read("exports", paths))
    monkeypatch.setattr(rpms.elf, "imports", lambda paths: read("imports", paths))
    assert rpms.imports(package) == {"get": True, "main": False, "log": False, "own@V1": False}
    assert [sorted(names) for names in seen.values()] == [["liba.so.1", "outside.so", "tool"]] * 2
    assert {path.name for path in package.parent.iterdir()} == {"a.rpm", "bin"}


def test_unpacking_reads_the_whole_archive(package: Path, tmp_path: Path) -> None:
    """The tool is still writing when Python has seen the end, and nothing gets out of the target."""
    target = tmp_path / "target"
    rpms.unpack(package, target, lambda path: path.endswith(".h"))
    files = {str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*") if path.is_file()}
    assert files - {"a.rpm", "bin/rpm2archive"} == {
        "target/usr/lib64/liba.so.1",
        "target/usr/bin/tool",
        "target/outside.so",
        "target/usr/include/a.h",
    }
    assert (target / "usr/lib64/liba.so.1").read_bytes() == CONTENT
