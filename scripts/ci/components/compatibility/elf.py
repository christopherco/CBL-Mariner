# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Read programs and libraries with binutils."""

from __future__ import annotations

import re
import signal
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from markup import code
from problems import UnfinishedError

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

MAGIC = b"\x7fELF"
# Static libraries start with one of these. Some files with such a name are a text for the linker instead.
ARCHIVES = (b"!<arch>\n", b"!<thin>\n")
BUILD_IDS = "usr/lib/debug/.build-id"
# The linker adds these to every library.
LINKER_SYMBOLS = {"_init", "_fini", "_edata", "_end", "__bss_start"}
KINDS = {"FUNC": "function", "OBJECT": "variable", "TLS": "thread-local variable"}
# What the name of a version says if its symbols are not for others.
PRIVATE = re.compile(r"private|internal", re.IGNORECASE)
# How readelf shows that a program has a copy of a variable.
COPY = re.compile(r" R_(?:X86_64|AARCH64)_COPY +[\da-f]+ (\S+)")


@dataclass(frozen=True)
class Elf:
    """The dynamic interface of a library."""

    soname: str
    build_id: str
    symbols: frozenset[str]
    # The version of each symbol that the linker chooses. Programs that were linked before the
    # library had versions find it too.
    defaults: dict[str, str] = field(default_factory=dict)
    # Whether a symbol is a function or a variable. Some written in assembler do not say so.
    kinds: dict[str, str] = field(default_factory=dict)

    @property
    def versioned(self) -> set[str]:
        """The names of the symbols that have a version."""
        return {name for name, at, _ in (symbol.partition("@") for symbol in self.symbols) if at}

    @property
    def private(self) -> set[str]:
        """The names of the symbols that only have a private version."""
        return {plain(symbol) for symbol in self.symbols if is_private(symbol)} - {
            plain(symbol) for symbol in self.symbols if not is_private(symbol)
        }

    def is_outdated(self, symbol: str) -> bool:
        """Tell whether the linker never chooses this version of a symbol, so that only older programs use it."""
        return bool(version(symbol)) and self.defaults.get(plain(symbol)) != version(symbol)


def plain(symbol: str) -> str:
    """Return the name of a symbol without its version."""
    return symbol.partition("@")[0]


def version(symbol: str) -> str:
    """Return the version of a symbol, or nothing if it has none."""
    return symbol.partition("@")[2]


def is_private(symbol: str) -> bool:
    """Tell whether the version of a symbol says that it is not for others."""
    return bool(PRIVATE.search(version(symbol)))


def _output(*command: str, check: bool = True) -> str:
    """Run a tool, which has to succeed unless told otherwise, and return what it prints."""
    return subprocess.run(command, check=check, capture_output=True, encoding="utf-8", errors="replace").stdout


def _starts_with(path: Path, *starts: bytes) -> bool:
    """Tell whether this is an existing file that starts with one of these."""
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(max(map(len, starts))).startswith(starts)


def is_elf(path: Path) -> bool:
    """Tell whether this is an existing program, library or debug file."""
    return _starts_with(path, MAGIC)


def read(path: Path) -> Elf | None:
    """Read the interface of a library, or return nothing if the file has none."""
    text = _output("readelf", "--wide", "--dynamic", str(path))
    if "(SYMTAB)" not in text:
        return None
    soname = re.search(r"\(SONAME\).*\[(.*)\]", text)
    # This fails if any note looks odd, as in some builds of Qt, but still shows the others.
    build_id = re.search(r"Build ID: ([0-9a-f]+)", _output("readelf", "--wide", "--notes", str(path), check=False))
    symbols: set[str] = set()
    defaults, kinds = {}, {}
    for line in _output("nm", "--dynamic", "--defined-only", "--format=sysv", str(path)).splitlines():
        fields = [text.strip() for text in line.rsplit("|", 6)]
        if len(fields) == 1:
            continue  # A heading.
        text, address, letter, kind = fields[:4]
        name, _, version = text.partition("@")
        # The name of each version is a symbol too, with nothing behind it.
        if (letter == "A" and not int(address, 16)) or name in LINKER_SYMBOLS:
            continue
        symbol = text.replace("@@", "@")
        symbols.add(symbol)
        if version.startswith("@"):
            defaults[name] = version[1:]
        # A function can choose between several variants of itself when it is loaded.
        if known := KINDS.get("FUNC" if letter == "i" else kind):
            kinds[symbol] = known
    return Elf(
        soname=soname[1] if soname else "",
        build_id=build_id[1] if build_id else "",
        symbols=frozenset(symbols),
        defaults=defaults,
        kinds=kinds,
    )


def imports(paths: Iterable[Path]) -> set[str]:
    """List the symbols that ELF files need from libraries, with their versions if they have any.

    A program that uses a variable usually has a copy of it, which the loader fills. So the symbol is not undefined.
    """
    symbols = set()
    for path in filter(is_elf, paths):
        symbols |= {line.split()[-1] for line in _lines("nm", "--dynamic", "--undefined-only", str(path))}
        symbols |= {match[1] for match in map(COPY.search, _lines("readelf", "--wide", "--relocs", str(path))) if match}
    return {symbol.replace("@@", "@") for symbol in symbols}


def exports(paths: Iterable[Path]) -> set[str]:
    """List the names that ELF files have for others, without versions."""
    lines = (line for path in filter(is_elf, paths) for line in _lines("nm", "--dynamic", "--defined-only", str(path)))
    return {plain(line.split()[-1]) for line in lines}


def static_imports(library: Path) -> set[str]:
    """List the symbols that a static library needs, apart from those that it has itself."""
    if not _starts_with(library, *ARCHIVES):
        return set()
    needed, own = (
        # The other lines name the parts of the library, or are empty.
        {line.split()[-1] for line in _lines("nm", f"--{kind}-only", str(library)) if len(line.split()) > 1}
        for kind in ("undefined", "defined")
    )
    return needed - own


def _lines(*command: str) -> Iterator[str]:
    """Run a tool on a file, which comes last, and go through its output, which can be very long.

    If the tool fails, symbols can be missing, so that ends the check. The loader does not read everything that these
    tools need, so it can still start a damaged program.
    """
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as complaints:
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=complaints, encoding="utf-8", errors="replace"
        ) as process:
            yield from process.stdout or ()
        complaints.seek(0)
        text = complaints.read().strip()
    status = process.returncode
    # Some versions of nm fail if a file uses no shared library. If it was killed, it may not have read everything.
    is_harmless = status > 0 and text and all(line.endswith(": no symbols") for line in text.splitlines())
    if status and not is_harmless:
        reason = f"exit code {status}" + (f", {code(text[-300:])}" if text else "")
        if status == -signal.SIGKILL:
            reason = "it probably needed too much memory"
        raise UnfinishedError(f"{code(command[0])} could not read {code(Path(command[-1]).name)}: {reason}")


def demangle(symbols: Iterable[str], language: str = "auto") -> dict[str, str]:
    """Translate symbols into the names that programmers know. Those from other languages stay as they are."""
    ordered = sorted(symbols)
    command = ["c++filt", f"--format={language}"]
    result = subprocess.run(command, input="\n".join(ordered), check=True, capture_output=True, encoding="utf-8")
    return dict(zip(ordered, result.stdout.splitlines(), strict=True))


def rust_names(symbols: Iterable[str]) -> set[str]:
    """Return the symbols that a Rust compiler has made."""
    return {symbol for symbol, name in demangle(symbols, "rust").items() if name != symbol}


def debug_file(directory: Path, build_id: str) -> Path:
    """Name the place where debuggers look for the debug information of a build."""
    return directory / BUILD_IDS / build_id[:2] / f"{build_id[2:]}.debug"


def has_types(path: Path) -> bool:
    """Tell whether a file has type information, including the file that it shares common parts with."""
    if not is_elf(path):
        return False
    sections = _output("readelf", "--wide", "--section-headers", str(path))
    if " .debug_info " not in sections:
        return False
    if " .gnu_debugaltlink " not in sections:
        return True
    text = _output("readelf", "--string-dump=.gnu_debugaltlink", str(path))
    shared = re.search(r"\]\s+(\S+)", text)
    return shared is not None and (path.resolve().parent / shared[1]).is_file()
