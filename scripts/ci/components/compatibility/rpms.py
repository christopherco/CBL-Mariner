# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Read and unpack RPM packages."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import elf
import rpm  # pyright: ignore[reportMissingImports]  # Native module is absent from the Pyright environment.
from packages import File, Package

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

SCRIPTLETS = {
    "prein": "%pre",
    "postin": "%post",
    "preun": "%preun",
    "postun": "%postun",
    "pretrans": "%pretrans",
    "posttrans": "%posttrans",
    "preuntrans": "%preuntrans",
    "postuntrans": "%postuntrans",
}
TRIGGERS = ("trigger", "filetrigger", "transfiletrigger")
CONFIG_FLAGS = {"%config": 1, "noreplace": 16}
GHOST_FLAG = 64
PADDING = 1 << 16
# Machine code that a program can load. Libraries have such names too.
MODULE = re.compile(r"\.(so|cmxs)(\.|$)")


def is_newer(new: Any, old: Any) -> bool:  # noqa: ANN401 - Some are from the metadata of a repository.
    """Compare the versions of two packages the way RPM does."""
    return rpm.labelCompare(*((package.epoch or "0", package.version, package.release) for package in (new, old))) > 0


def _header(path: Path) -> rpm.hdr:
    """Read the header at the start of a package, which may be cut off after it."""
    transaction = rpm.TransactionSet()
    transaction.setVSFlags(-1)  # The caller has checked the file. If it is cut off, its digests are wrong.
    with path.open("rb") as stream:
        return transaction.hdrFromFdno(stream.fileno())


def _scripts(header: rpm.hdr) -> dict[str, str]:
    """Collect everything that a package runs."""
    scripts = {}
    for tag, name in SCRIPTLETS.items():
        program, text = " ".join(header[f"{tag}prog"] or ()), (header[tag] or "").strip()
        if text or program not in {"", "/bin/sh"}:
            scripts[name] = f"{program}\n{text}"
    for tag in TRIGGERS:
        parts = (header[f"{tag}{field}"] or () for field in ("type", "conds", "scriptprog", "scripts"))
        for kind, condition, program, text in zip(*parts, strict=True):
            scripts[f"%{tag}{kind} -- {condition}"] = f"{program}\n{text.strip()}"
    return scripts


def read(path: Path, repository: str = "") -> Package:
    """Read the metadata of a package."""
    header = _header(path)
    files = {
        entry.name: File(
            mode=entry.mode,
            owner=f"{entry.user}:{entry.group}",
            capabilities=entry.caps or "",
            link=entry.linkto or "",
            flags=frozenset(name for name, bit in CONFIG_FLAGS.items() if entry.fflags & bit),
            ghost=bool(entry.fflags & GHOST_FLAG),
        )
        for entry in rpm.files(header)
    }
    return Package(
        name=header["name"],
        version=header["version"],
        release=header["release"],
        epoch=str(header["epoch"] or 0),
        arch=header["arch"],
        source=header["sourcerpm"],
        repository=repository,
        provides=frozenset(header["providename"]),
        versioned=frozenset(n for n, v in zip(header["providename"], header["provideversion"], strict=True) if v),
        requires=frozenset(header["requirename"]),
        files=files,
        scripts=_scripts(header),
        path=path,
    )


def file_entries(path: Path) -> dict[str, rpm.file]:
    """Read the file list of a package in the form that RPM itself checks for conflicts."""
    return {entry.name: entry for entry in rpm.files(_header(path))}


def _place(target: Path, name: str) -> Path:
    """Return where to write a file, which is always below the target."""
    return target / os.path.normpath(f"/{name}").lstrip("/")


def _write(archive: tarfile.TarFile, member: tarfile.TarInfo, path: Path, *, always: bool) -> None:
    """Write a regular file from an archive, always or only if it is an ELF file."""
    content = archive.extractfile(member)
    if content is None:
        return
    start = content.read(len(elf.MAGIC))
    if always or start == elf.MAGIC:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as output:
            output.write(start)
            shutil.copyfileobj(content, output)


def unpack(
    package: Path, target: Path, wanted: Callable[[str], bool] = lambda _: False, *, programs: bool = True
) -> None:
    """Write the wanted files of a package below a directory, and all programs and libraries unless told otherwise.

    Symbolic links are left out and names are normalized, so no package can write elsewhere.
    """
    command = ["rpm2archive", "--nocompression", "-"]
    with (
        package.open("rb") as source,
        subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE) as process,
        tarfile.open(fileobj=process.stdout, mode="r|") as archive,
    ):
        for member in archive:
            path = _place(target, member.name)
            is_wanted = wanted(f"/{path.relative_to(target)}")
            if member.isreg() and (is_wanted or programs):
                _write(archive, member, path, always=is_wanted)
            elif member.islnk() and (original := _place(target, member.linkname)).is_file():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.hardlink_to(original)
        # The end of the archive is padded. rpm2archive would fail if nobody read that.
        while process.stdout and process.stdout.read(PADDING):
            pass
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, [*command, str(package)])


def unpack_debug(packages: list[Path], target: Path, build_ids: Iterable[str]) -> None:
    """Unpack the debug information of some builds, and link it from the places where debuggers look for it.

    That of all programs in a large component would not fit on the disk of a runner.
    """
    entries = {name: entry for package in packages for name, entry in file_entries(package).items()}
    places = {str(elf.debug_file(Path("/"), build_id)) for build_id in build_ids if build_id} & entries.keys()
    links = {name: os.path.normpath(Path(name).parent / entries[name].linkto) for name in places}
    # If the file has hard links, any of them can be the one with the content.
    needed = {file.name for original in links.values() if original in entries for file in entries[original].links}
    for package in packages:
        # What several files have in common is in another one.
        unpack(package, target, lambda path: path in needed or "/.dwz/" in path, programs=False)
    for name, original in links.items():
        path, file = _place(target, name), _place(target, original)
        if file.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(os.path.relpath(file, path.parent))


def imports(package: Path) -> dict[str, bool]:
    """List the symbols that the ELF files in a package need.

    Each has whether a module can get it from the program that loads it: a program needs a link to a
    library for that, and a module does not have to look elsewhere if its own package has the symbol.
    """
    with tempfile.TemporaryDirectory(dir=package.parent) as directory:
        unpack(package, Path(directory))
        files = [path for path in Path(directory).rglob("*") if path.is_file()]
        needed = [(elf.imports([path]), MODULE.search(path.name)) for path in files]
        own = elf.exports(files)
        loose = {
            symbol for symbols, is_module in needed if is_module for symbol in symbols if elf.plain(symbol) not in own
        }
        return {symbol: symbol in loose for symbols, _ in needed for symbol in symbols}


def static_imports(package: Package) -> set[str]:
    """List the symbols that the static libraries in a package need from others."""
    names = {name for name in package.files if name.endswith(".a")}
    if not names:
        return set()
    with tempfile.TemporaryDirectory(dir=package.path.parent) as directory:
        unpack(package.path, Path(directory), names.__contains__, programs=False)
        return set().union(*map(elf.static_imports, Path(directory).rglob("*.a")))


def versions(names: Iterable[str]) -> dict[str, str]:
    """Look up the installed versions of tools."""
    command = ["rpm", "--query", "--queryformat", "%{name} %{evr}\n", *names]
    text = subprocess.run(command, check=True, capture_output=True, encoding="utf-8").stdout
    return dict(line.split(" ", 1) for line in text.splitlines())
