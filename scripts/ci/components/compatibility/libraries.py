# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Compare shared libraries: their names, their symbols and, with libabigail, their types."""

from __future__ import annotations

import functools
import os
import re
import signal
import subprocess
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import elf
from markup import code
from packages import counted, some_of
from problems import UnfinishedError
from rules import REPLACED, Change

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator
    from typing import IO

    from packages import Package, Surroundings

# Most libraries take less than a second, but some in C++ take half an hour. The other limit is for
# all of them together, because the job has to end in time with the results of the other checks.
TIMEOUT = 60 * 60
END = time.monotonic() + 3 * TIMEOUT
# abidiff's exit code is a set of bits. The lower two mean that it did not work. It is
# negative if the tool was stopped: by us after the timeout, or by the system.
TOOL_ERROR, CHANGED, INCOMPATIBLE = 3, 4, 8
STOPPED = {-1: "it took too long", -signal.SIGKILL: "it probably needed too much memory"}
CRASHED = {-signal.SIGABRT, -signal.SIGSEGV}
# These filters leave out what programs cannot use. The option of abidiff for public headers is not
# good enough: it would take size_t for private, because none of our headers defines that.
PRIVATE_VERSIONS = """[suppress_function]
  symbol_version_regexp = ^({versions})$
[suppress_variable]
  symbol_version_regexp = ^({versions})$
"""
PRIVATE_TYPES = """[suppress_type]
  label = libabigail::OPAQUE_TYPE_LABEL
  source_location_not_regexp = ^/usr/(include|lib|lib64|share)/
  source_location_not_in = {headers}
"""
# This one leaves out what abidiff says about some functions themselves, but not what else uses the same types.
MISREAD = """[suppress_function]
  name_regexp = ^({names})$
  change_kind = function-subtype-change
"""
# What it says if it does not find the object of a method in the debug information of one build. That is impossible
# for a constructor or destructor. And the symbol of a C++ function names its parameters, so it has no others now.
STATIC = re.compile(r"^( *)'(.*)'(?: +at \S+)? became (?:non-)?static\n((?:\1parameter .*\n)*)", re.MULTILINE)
NEVER_STATIC = re.compile(r"\b(\w+)(?:<.*>)?::~?\1(?:<.*>)?\(")
OTHER_PARAMETER = re.compile(r"^ *parameter [1-9]\d* of type .* was (?:added|removed)$", re.MULTILINE)
FUNCTION_NAME = re.compile(r" ((?:[^\s<>(]|<[^()]*>)+)\(")
# What abidiff says about a variable. Programs have a copy of it, in the size that it had when they were linked.
RESIZED = "size of symbol changed"
# How it lists everything that uses a changed type. That can also be in the details about a variable.
REACHED = re.compile(r"^( +)\d+ impacted interfaces?:\n((?:\1  .*\n?)+)", re.MULTILINE)
# What it says about a function that the library exports by other names than the one in the source.
EXPORTED_AS = re.compile(r"(?:symbol of this function is|it aliases symbols?:) (.*)")
# How both tools can write the same type from the standard library, without spaces.
STANDARD = re.compile(r"\bstd::(?:__cxx11::)?basic_(\w+)<char,std::char_traits<char>(?:,std::allocator<char>)?>")
ABI_TAG = re.compile(r"\[abi:\w+\]")
# How abidw refers to the symbol of a function or variable whose type it knows.
KNOWN = re.compile(r" elf-symbol-id='([^'@]+)")
# How it writes the version of a symbol, in the entry of the symbol and where something refers to that.
VERSIONED_ENTRY = re.compile(r"(<elf-symbol name='([^']+)'.*?) version='([^']*)' is-default-version='yes'")
VERSIONED_NAME = re.compile(r"([^\s',@]+)@@([^\s',@]+)")
# A -devel package can have links in any library directory. A library that is next to public headers
# can be there too. Without either, such a file is often a plugin, so only the place where the linker
# looks counts.
LINKER_NAME = re.compile(r"/lib(64)?/(.*/)?[^/]+\.so$")
LINKER_PLACE = re.compile(r"^(/usr)?/lib64/lib[^/]+\.so$")
SHARED_NAME = re.compile(r"/lib(64)?/(.*/)?lib[^/]+\.so(\.[\w.]+)?$")
LINKER_SCRIPT = re.compile(r"\b(?:INPUT|GROUP)\s*\(")
PKG_CONFIG = re.compile(r"/pkgconfig/[^/]+\.pc$")
INCLUDES = "/usr/include/"
# What C and C++ include. There are also files for other languages and tools in that directory.
C_FILE = re.compile(r"(/[^./]+|\.(c|cc|cpp|cxx|def|h|h\+\+|H|hh|hpp|hpp11|hxx|inc|inl|ipp|tcc|tpp|txx|x))$")
# Some -devel packages have headers for one architecture here. Those in /usr/share are examples and tests.
OTHER_HEADER = re.compile(r"^/usr/lib(64)?/.*\.(h|hh|hpp|hxx)$")
HASKELL = "libHS"
# The loader looks here without being told to. The files in the other directory name more places.
LOADER_PLACES = {"/lib64", "/usr/lib64"}
# This is where the loader of 32-bit programs looks. glibc has libraries for these too.
OTHER_PLACES = {"/lib", "/usr/lib"}
LOADER_CONFIG = "/etc/ld.so.conf.d/"
# glibc includes *.conf from there, so it reads no samples, no hidden files and nothing further below.
LOADER_FILE = re.compile(re.escape(LOADER_CONFIG) + r"[^/.][^/]*\.conf")
MAX_NAMES = 5
REMOVED = re.compile(r"^\d+ Removed ", re.MULTILINE)


@dataclass(frozen=True)
class Library:
    """A shared library in one of the packages."""

    package: str
    path: str
    elf: elf.Elf
    file: Path
    component: str = ""

    @property
    def name(self) -> str:
        """The name that programs load it by."""
        return self.elf.soname or Path(self.path).name

    @property
    def directory(self) -> str:
        """Where it is."""
        return str(Path(self.path).parent)

    def exports(self, name: str) -> bool:
        """Tell whether it has a symbol with this name, in any version."""
        return name in self.names

    @functools.cached_property
    def names(self) -> set[str]:
        """The names of its symbols without their versions."""
        return set(map(elf.plain, self.elf.symbols))


@dataclass
class Side:
    """The packages of the changed components in one state: published, before or after the PR."""

    packages: list[Package]
    root: Path = Path()  # Unpacked, with one directory for each package.
    debug: Path = Path()  # The unpacked debug information of all packages.
    libraries: list[Library] = field(default_factory=list)

    def file(self, package: Package, path: str) -> Path:
        """Return the unpacked version of a file."""
        return self.root / package.name / path.lstrip("/")

    def of(self, component: str) -> Side:
        """Return the same without the packages of other components."""
        packages = [package for package in self.packages if package.component == component]
        libraries = [library for library in self.libraries if library.component == component]
        return Side(packages, self.root, self.debug, libraries)

    def header_names(self) -> set[str]:
        """List the names of all files that other software includes, without their directories."""
        return {Path(path).name for package in self.packages for path in package.files if is_header(package, path)}

    def headers(self, package: Package) -> dict[str, str | None]:
        """Read the files in a package that other software includes. A link has no text, its target has that."""
        paths = [path for path, entry in package.files.items() if is_header(package, path) and not entry.is_directory]
        files = {path: self.file(package, path) for path in paths if not package.files[path].ghost}
        return {
            path: file.read_text("utf-8", errors="replace") if file.is_file() else None for path, file in files.items()
        }

    def near_headers(self, package: Package) -> dict[str, str]:
        """Read all texts next to headers. Some names are only in files such as AttrImpl.inc, or stdexcept of C++."""
        files = {path: self.file(package, path) for path in filter(near_headers(package), package.files)}
        contents = {path: file.read_bytes() for path, file in files.items() if file.is_file()}
        return {path: text.decode("utf-8", errors="replace") for path, text in contents.items() if b"\0" not in text}


@dataclass
class Outcome:
    """What a check found, how much it looked at and what it could not do."""

    changes: set[Change] = field(default_factory=set)
    examined: str = ""
    unfinished: list[str] = field(default_factory=list)


def is_header(package: Package, path: str) -> bool:
    """Tell whether software is compiled with this file."""
    public = path.startswith(INCLUDES) and C_FILE.search(path)
    return bool(public or (package.is_devel and OTHER_HEADER.search(path)))


def near_headers(package: Package) -> Callable[[str], bool]:
    """Return a function that tells whether a file is in a directory with headers, or anywhere below one."""
    places = {str(Path(path).parent) for path in package.files if is_header(package, path)}
    return lambda path: any(str(parent) in places for parent in Path(path).parents)


def link_targets(packages: Iterable[Package]) -> set[str]:
    """List where the links for the linker lead to. That can be a linker script, and it can have any name."""
    # Two packages can have different links at the same place.
    links = defaultdict(set)
    for package in packages:
        for path, entry in package.files.items():
            if entry.is_link:
                links[path].add(os.path.normpath(Path(path).parent / entry.link))
    targets: set[str] = set()
    waiting = set(filter(LINKER_NAME.search, links))
    while waiting:
        new = links.get(waiting.pop(), set()) - targets
        targets |= new
        waiting |= new
    return targets


def is_wanted(package: Package, targets: Collection[str] = ()) -> Callable[[str], bool]:
    """Return a function that tells whether a check reads the content of a file in a package."""
    is_near = near_headers(package)
    patterns = LINKER_NAME.search, PKG_CONFIG.search, LOADER_FILE.fullmatch, is_near, targets.__contains__
    return lambda path: any(known(path) for known in patterns)


def find_libraries(side: Side) -> list[Library]:
    """Read all libraries. Without a name of its own, only one that the linker can find is not just a plugin."""
    libraries = []
    linked = linkable_files(side)
    for package in side.packages:
        for path, entry in sorted(package.files.items()):
            file = side.file(package, path)
            if entry.is_link or not re.search(r"\.so(\.|$)", path) or not elf.is_elf(file):
                continue
            interface = elf.read(file)
            if interface and (interface.soname or (package.name, path) in linked or LINKER_PLACE.search(path)):
                libraries.append(Library(package.name, path, interface, file, package.component))
    return libraries


def linkable_files(side: Side) -> set[tuple[str, str]]:
    """List the package and path of all files that a component offers to the linker."""
    entries = defaultdict(list)
    for package in side.packages:
        for path, entry in package.files.items():
            entries[path].append((package, entry))
    result = set()
    # Two packages can have different links at the same place.
    seen, waiting = set(), set(_linker_names(side))
    while waiting:
        seen.add(path := waiting.pop())
        for package, entry in entries.get(path, ()):
            if entry.is_link:
                waiting |= {os.path.normpath(Path(path).parent / entry.link)} - seen
            else:
                result.add((package.name, path))
                waiting |= {*_linker_script(side.file(package, path), Path(path).parent)} - seen
    return result


def _linker_names(side: Side) -> Iterator[str]:
    """List the paths of links and libraries that other software is supposed to link to.

    They are in a -devel package or next to public headers, or a pkg-config file names them.
    Some libraries have no version in their name, such as libnss3.so. Then the -devel
    package has headers and a pkg-config file, but no link.
    """
    for package in side.packages:
        has_headers = any(path.startswith(INCLUDES) for path in package.files)
        for path in package.files:
            if (package.is_devel and LINKER_NAME.search(path)) or (has_headers and SHARED_NAME.search(path)):
                yield path
            elif PKG_CONFIG.search(path):
                yield from _linker_flags(side.file(package, path), str(Path(path).parent))


def _linker_script(file: Path, directory: Path) -> list[str]:
    """List where the files can be that a linker script names. Some packages have such a text in place of a link."""
    if not file.is_file() or elf.is_elf(file):
        return []
    text = re.sub(r"/\*.*?\*/", " ", file.read_text("utf-8", errors="replace"), flags=re.DOTALL)
    # Some of these words are no files, such as AS_NEEDED. That does no harm.
    names = re.split(r"[\s(),;\"]+", " ".join(LINKER_SCRIPT.split(text)[1:]))
    files = [_library_file(name[2:]) if name.startswith("-l") else name for name in names if name]
    files += [f"/usr{name}" for name in files if name.startswith("/lib")]
    return [os.path.normpath(place / name) for name in files for place in (directory, Path("/usr/lib64"))]


def _library_file(name: str) -> str:
    """Return the name of the file that the linker looks for with -l. Behind a colon, it is there as it is."""
    return name[1:] if name.startswith(":") else f"lib{name}.so"


def _linker_flags(file: Path, directory: str) -> list[str]:
    """List where the libraries can be that a pkg-config file in a directory tells other software to link to."""
    text = file.read_text("utf-8", errors="replace").replace("\\\n", " ") if file.is_file() else ""
    variables = {"pcfiledir": directory}

    def expand(value: str) -> str:
        return re.sub(r"\$\{([^}]+)\}", lambda match: variables.get(match[1], ""), value).strip()

    for name, value in re.findall(r"^\s*([\w.]+)\s*=(.*)", text, re.MULTILINE):
        variables[name] = expand(value)
    flags = expand(" ".join(re.findall(r"^Libs:(.*)", text, re.MULTILINE))).replace('"', "")
    # The compiler hands these to the linker.
    flags = re.sub(r"(?<!\S)-Wl,(\S+)", lambda match: match[1].replace(",", " "), flags)
    # The linker looks into its own directory last.
    places = [*re.findall(r"(?<!\S)-L\s*(/\S*)", flags), "/usr/lib64"]
    # Some give the whole path of a file instead.
    paths = [f"{place}/{_library_file(name)}" for name in re.findall(r"(?<!\S)-l\s*(\S+)", flags) for place in places]
    return [os.path.normpath(path) for path in [*paths, *re.findall(r"(?<!\S)/\S+\.so[\w.]*", flags)]]


def _run_libabigail(command: list[str], output: IO[str] | int = subprocess.PIPE) -> tuple[int, str, str]:
    """Run one of its tools. Return the exit code, what it printed and its complaints."""
    limit = max(1, min(TIMEOUT, END - time.monotonic()))
    try:
        result = subprocess.run(
            command,
            check=False,
            stdout=output,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=limit,
        )
    except subprocess.TimeoutExpired:
        return -1, "", ""
    return result.returncode, result.stdout, result.stderr


def _debug_directory(library: Library, side: Side) -> str:
    """Tell libabigail where to look for the debug information of a library."""
    return str(elf.debug_file(side.debug, library.elf.build_id).parents[2])


@functools.cache
def _describe(file: Path, debug: str, bare: frozenset[str], former: frozenset[str]) -> tuple[int, str]:
    """Describe a library as if some symbols had no version, and some versions were not the default ones.

    Return the exit code, and the file or the complaints.
    """

    def entry(match: re.Match[str]) -> str:
        if f"{match[2]}@{match[3]}" in former:
            return match[0].replace("is-default-version='yes'", "is-default-version='no'")
        return match[1] if match[2] in bare else match[0]

    def name(match: re.Match[str]) -> str:
        symbol = f"{match[1]}@{match[2]}"
        return match[1] if match[1] in bare else symbol if symbol in former else match[0]

    with (
        tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as output,
        tempfile.NamedTemporaryFile("w", dir=file.parent, suffix=".abi", encoding="utf-8", delete=False) as result,
    ):
        status, _, complaints = _run_libabigail(["abidw", "--debug-info-dir", debug, str(file)], output)
        if status:
            return status, complaints
        output.seek(0)
        for line in output:
            result.write(VERSIONED_NAME.sub(name, VERSIONED_ENTRY.sub(entry, line)))
    return 0, result.name


def _run_abidiff(
    old: tuple[Library, Side], new: tuple[Library, Side], *options: str, filters: str = ""
) -> tuple[int, str]:
    """Compare two builds of a library. Return the exit code and the report, or the reason if it did not work."""
    # The option --exported-interfaces-only would be much faster, but it misses changes in some C++ libraries.
    command = ["abidiff", "--no-default-suppression", "--no-added-syms", *options]
    files = [str(library.file) for library, _ in (old, new)]
    # Programs still find a symbol that gets a version for the first time, but abidiff takes it for another one.
    before, after = old[0].elf, new[0].elf
    bare = frozenset(before.symbols - after.symbols & after.defaults.keys())
    # The same applies to a version that is no longer the default, or that is the default now.
    both = before.symbols & after.symbols
    former = frozenset(symbol for symbol in both if before.is_outdated(symbol) != after.is_outdated(symbol))
    if bare or former:
        described = [
            _describe(library.file, _debug_directory(library, side), bare, former) for library, side in (old, new)
        ]
        for status, text in described:
            if status:
                # This must not look like a difference.
                return status if status < 0 or status & TOOL_ERROR else TOOL_ERROR, text
        files = [text for _, text in described]
    for number, one in enumerate((old, new), start=1):
        command += [f"--debug-info-dir{number}", _debug_directory(*one)]
    with tempfile.NamedTemporaryFile("w", suffix=".abignore", encoding="utf-8") as suppressions:
        suppressions.write(filters)
        suppressions.flush()
        command += ["--suppressions", suppressions.name, *files]
        status, report, complaints = _run_libabigail(command)
    return status, complaints if status < 0 or status & TOOL_ERROR else report


def _misread(report: str) -> set[str]:
    """List the functions about which abidiff says something impossible."""
    names = (
        FUNCTION_NAME.search(what)
        for _, what, parameters in STATIC.findall(report)
        if NEVER_STATIC.search(what) or OTHER_PARAMETER.search(parameters)
    )
    return {name[1] for name in names if name}


def _compare_builds(
    old: tuple[Library, Side], new: tuple[Library, Side], *options: str, filters: str = "", misread: set[str]
) -> tuple[int, str]:
    """Run abidiff without the functions that it misread. If it did that with others too, run it once more."""
    while True:
        more = MISREAD.format(names=_any_of(misread)) if misread else ""
        status, report = _run_abidiff(old, new, *options, filters=filters + more)
        found = _misread(report) - misread if status > 0 and not status & TOOL_ERROR else set()
        if not found:
            return status, report
        misread |= found


def _known_symbols(library: Library, side: Side) -> set[str]:
    """List the exported functions and variables whose types libabigail knows, by their names without versions."""
    # The description of a large C++ library has several hundred megabytes.
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as output:
        command = ["abidw", "--no-show-locs", "--debug-info-dir", _debug_directory(library, side), str(library.file)]
        status, _, complaints = _run_libabigail(command, output)
        if status:
            raise UnfinishedError(f"libabigail could not read {code(library.name)}: {_reason(status, complaints)}")
        output.seek(0)
        return {match[1] for line in output if (match := KNOWN.search(line))}


def _any_of(names: Iterable[str]) -> str:
    """Write names as a pattern for a filter, where a backslash would have another meaning."""
    return "|".join(sorted(re.sub(r"\W", ".", name) for name in names))


def _filters(old: tuple[Library, Side], new: tuple[Library, Side], needed: set[str]) -> str:
    """Leave out what programs cannot use: private symbols that nobody needs, and types that no header defines."""
    symbols = old[0].elf.symbols | new[0].elf.symbols
    versions = _any_of({elf.version(symbol) for symbol in symbols if elf.is_private(symbol)} - needed)
    headers = [side.of(library.component).header_names() for library, side in (old, new)]
    text = PRIVATE_VERSIONS.format(versions=versions) if versions else ""
    return text + (PRIVATE_TYPES.format(headers=", ".join(sorted(set().union(*headers)))) if all(headers) else "")


def parse_report(report: str) -> list[tuple[str, str, str]]:
    """Split abidiff's report into the kind of change, what changed and how."""
    entries: list[tuple[str, str, list[str]]] = []
    kind = ""
    for line in report.splitlines():
        if re.match(r"\S.*:$", line):
            kind = "abi-incompatible" if "incompatible" in line else "abi-changed" if "hange" in line else ""
        elif (match := re.match(r"  \[C\] '(.*?)'(?: at \S+)? (?:has|was) ", line)) and kind:
            entries.append((kind, match[1], []))
        elif line.startswith("    ") and entries and kind:
            # Positions in the source differ between builds with the same types.
            entries[-1][2].append(re.sub(r"(at [^\s:]+):\d+:\d+", r"\1", line[4:].rstrip()))
    return [(kind, what, "\n".join(details)) for kind, what, details in entries]


def _reason(status: int, report: str) -> str:
    """Say why libabigail did not work."""
    return STOPPED.get(status) or f"exit code {status}, {code(report.strip()[:300])}"


def _read(status: int, report: str) -> list[tuple[str, str, str]]:
    """Read what changed. The exit code decides whether something is incompatible, and the report explains it."""
    return [
        (kind if status & INCOMPATIBLE else "abi-changed", what, details)
        for kind, what, details in parse_report(report)
    ]


def compare_types(old: tuple[Library, Side], new: tuple[Library, Side], needed: set[str]) -> tuple[set[Change], str]:
    """Compare the types of a public library. Return the changes, or why that failed.

    Other components need some versions of its symbols, so these are public whatever their name says.
    """
    library = old[0]
    misread: set[str] = set()
    status, report = _compare_builds(old, new, misread=misread)
    everything = []
    if status > 0 and not status & TOOL_ERROR and (filters := _filters(old, new, needed)):
        # Something changed. Look again without what programs cannot use.
        everything = _read(status, report)
        status, report = _compare_builds(old, new, filters=filters, misread=misread)
    if status < 0 or status & TOOL_ERROR:
        return set(), f"libabigail could not compare {code(library.name)}: {_reason(status, report)}."
    entries = _read(status, report)
    kinds = {kind for kind, _, _ in entries}
    if REMOVED.search(report) and (library.elf.symbols - new[0].elf.symbols or _lost(library.elf, new[0].elf)):
        kinds.add("abi-incompatible")  # Lost symbols are findings of their own.
    for bit, kind in ((INCOMPATIBLE, "abi-incompatible"), (CHANGED, "abi-changed")):
        if status & bit and not kinds & {kind, "abi-incompatible"}:
            kinds.add(kind)
            entries.append((kind, "The report of libabigail", report.strip()))
    shown = {what for _, what, _ in entries}
    private = {s for s in library.elf.symbols if elf.is_private(s) and elf.version(s) not in needed}
    resized = [
        entry
        for entry in everything
        if RESIZED in entry[2] and entry[1] not in shown and not symbols_in(library, [entry[1:]])[0].symbols & private
    ]
    if not status:
        entries = [("abi-internal", *entry[1:]) for entry in everything if entry not in resized]
    return {Change(kind, library.package, library.name, *texts) for kind, *texts in entries + resized}, ""


class Named(NamedTuple):
    """The exported symbols that an entry of a report by abidiff is about."""

    symbols: set[str]
    is_certain: bool = True  # Or whether some of them can be other functions with the same name.


def _parameters(text: str) -> list[list[str]]:
    """List the words of each parameter of a function, and those behind them all, in a fixed order.

    abidiff and c++filt write the same types in different ways, such as const item* and item const*.
    """
    compact = re.sub(r"\s*([^\w\s])\s*", r"\1", ABI_TAG.sub("", text))
    parts: list[list[str]] = [[]]
    depth = 0
    for word in re.findall(r"\w+|\W", STANDARD.sub(r"std::\1 ", compact)):
        depth += (word in {"(", "<"}) - (word in {")", ">"})
        if (word == "," and depth == 1) or (word == ")" and depth == 0):
            parts.append([])
        elif word not in {"(", ")", " "}:
            parts[-1].append(word)
    # Only one of the tools writes long int.
    return [sorted(word for word in part if word != "int" or not {"long", "short"} & set(part)) for part in parts]


def _overloads(what: str, candidates: Iterable[tuple[str, str, str]]) -> Named:
    """Choose from the functions with the same name the ones that an entry means, going by their parameters."""
    found = []
    wanted: list[list[str]] = []
    text = ABI_TAG.sub("", what)
    for name, rest, symbol in candidates:
        if match := re.search(rf"(?<![\w:]){re.escape(name)}(?=[(\[']|$)", text):
            wanted = _parameters(text[match.end() :].partition("'")[0])
            found.append((_parameters(rest), symbol))
    # A name for another type hides the original, so the number of parameters is all that is certain then.
    exact = [entry for entry in found if entry[0] == wanted]
    similar = [entry for entry in found if len(entry[0]) == len(wanted)]
    chosen = exact or similar or found
    return Named({symbol for _, symbol in chosen}, is_certain=all(entry[0] == chosen[0][0] for entry in chosen))


def symbols_in(library: Library, entries: Collection[tuple[str, str]]) -> list[Named]:
    """Find the exported symbols that each entry of a report by abidiff is about.

    An entry names them as the source does. For a function, it says so if the library has another
    name. For a variable it does not, so nothing is found for that.
    """
    names: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    versions: dict[str, set[str]] = defaultdict(set)
    for symbol in library.elf.symbols if entries else ():
        versions[elf.plain(symbol)].add(symbol)
    if versions:
        for symbol, text in elf.demangle(versions).items():
            name, bracket, rest = ABI_TAG.sub("", text).partition("(")
            # The last word is enough to find the few names that can be the one in an entry.
            for word in re.findall(r"\w+", name)[-1:]:
                names[word].add((name, bracket + rest, symbol))
    result = []
    for what, details in entries:
        exported = {symbol.replace("@@", "@") for line in EXPORTED_AS.findall(details) for symbol in line.split(", ")}
        found = _overloads(what, set().union(*(names.get(word, ()) for word in re.findall(r"\w+", what))))
        symbols = exported.union(*(versions[symbol] for symbol in found.symbols))
        result.append(Named(symbols, found.is_certain))
    return result


def affected_symbols(old: tuple[Library, Side], new: tuple[Library, Side], needed: set[str]) -> dict[str, list[Named]]:
    """List the exported functions and variables that type changes reach, for each kind of change.

    As above, an empty set stands for something that abidiff does not name as the library does.
    """
    filters, misread = _filters(old, new, needed), set()
    status, report = _compare_builds(old, new, "--redundant", filters=filters, misread=misread)
    if status in CRASHED:
        # libabigail 2.10 can stumble over types that the filters leave out. In its other mode, it does not,
        # and says for each changed type what that reaches, but not how bad it is.
        options = ("--leaf-changes-only", "--impacted-interfaces")
        status, report = _compare_builds(old, new, *options, filters=filters, misread=misread)
    if status < 0 or status & TOOL_ERROR:
        # This can fail although the comparison worked, because it is more work.
        raise UnfinishedError(
            f"libabigail could not list all symbols that the change reaches, {_reason(status, report)}"
        )
    reached = [(line.strip(), "") for _, lines in REACHED.findall(report) for line in lines.splitlines()]
    entries: dict[str, list[tuple[str, str]]] = {"abi-incompatible": reached[:], "abi-changed": reached[:]}
    for kind, what, details in _read(status, report):
        if details:
            entries[kind].append((what, details))
    return {kind: symbols_in(old[0], found) for kind, found in entries.items()}


def _lost(old: elf.Elf, new: elf.Elf) -> dict[str, str]:
    """List the symbols that programs no longer find in a new build, or find as something else, and what they are."""
    gone = dict.fromkeys(old.symbols - new.symbols - new.defaults.keys(), "")
    return gone | {
        symbol: f"was a {kind} and is a {new.kinds[symbol]} now"
        for symbol, kind in old.kinds.items()
        if new.kinds.get(symbol, kind) != kind
    }


def _lost_symbols(old: Library, new: Library, *, public: bool) -> set[Change]:
    """Compare what two builds of a library export."""
    lost = _lost(old.elf, new.elf)
    if not public:
        return {Change("private-library", old.package, old.name, symbol, detail) for symbol, detail in lost.items()}
    # The names of Rust functions contain a hash, so every compiler has others.
    rust = elf.rust_names(map(elf.plain, lost))
    changes = set()
    for symbol, detail in lost.items():
        kind = "rust-symbol-gone" if elf.plain(symbol) in rust else "symbol-gone"
        kind = "private-symbol-gone" if elf.is_private(symbol) else kind
        changes.add(Change(kind, old.package, old.name, symbol, detail, ""))
    for name, version in old.elf.defaults.items():
        symbol = f"{name}@{version}"
        is_linkable = name in new.elf.defaults or name in new.elf.symbols
        if symbol in new.elf.symbols and not is_linkable and not elf.is_private(symbol):
            changes.add(Change("symbol-not-default", old.package, old.name, symbol))
    return changes


def successor(library: Library, build: Side) -> Library | None:
    """Find a library in a build. Two packages can contain the same one, such as a full and a small variant."""

    def distance(other: Library) -> tuple[bool, bool, str]:
        return other.directory != library.directory, other.package != library.package, other.path

    return min((other for other in build.libraries if other.name == library.name), key=distance, default=None)


def _loader_places(side: Side) -> set[str]:
    """List the directories that the loader looks into, with those that the packages add to its configuration."""
    places = set(LOADER_PLACES)
    for package in side.packages:
        for path in package.files:
            file = side.file(package, path)
            if LOADER_FILE.fullmatch(path) and file.is_file():
                lines = (
                    line.partition("#")[0].strip() for line in file.read_text("utf-8", errors="replace").splitlines()
                )
                places |= {os.path.normpath(line) for line in lines if line.startswith("/")}
    return places


def _move(before: tuple[Library, Side], after: tuple[Library, Side], brought: set[str]) -> set[Change]:
    """Check that programs still find a public library that is somewhere else now."""
    (old, published), (new, build) = before, after
    if old.directory in _loader_places(published) and new.directory not in _loader_places(build):
        moved = new.directory != old.directory
        detail = f"now {new.path}" if moved else f"{LOADER_CONFIG} no longer names {new.directory}"
        return {Change("library-hidden", old.package, "", old.name, detail, "")}
    if new.package != old.package and new.package not in brought:
        detail = f"now in {new.package}, which the update does not install"
        return {Change("library-elsewhere", old.package, "", old.name, detail, "")}
    return set()


def public_libraries(published: Side, surroundings: Surroundings) -> list[Library]:
    """List the libraries that others can rely on: they can link to them, or another component already does.

    Such a component only asks for a name. If there are several libraries with it, those count that the loader or the
    linker finds. glibc, for example, also has a copy of libc.so.6 for cross compilers, which no program loads. But a
    program can know the directory of a library itself. So if none of them is in such a place, all of them count.

    Haskell is left out, because its libraries have no debug information. The report says so.
    """
    components = {package.component for package in published.packages}
    linkable = set().union(*(linkable_files(published.of(component)) for component in components))
    places = _loader_places(published) | OTHER_PLACES
    found = {
        (library.component, library.name)
        for library in published.libraries
        if library.directory in places or (library.package, library.path) in linkable
    }

    def is_needed(library: Library) -> bool:
        is_first_choice = library.directory in places or (library.component, library.name) not in found
        return is_first_choice and bool(surroundings.users(library.name))

    return [
        library
        for library in published.libraries
        if not library.name.startswith(HASKELL) and ((library.package, library.path) in linkable or is_needed(library))
    ]


def has_types(library: Library, side: Side) -> bool:
    """Tell whether the types of a library are known, from the library itself or its debug information."""
    return elf.has_types(library.file) or elf.has_types(elf.debug_file(side.debug, library.elf.build_id))


def _compare_types(tasks: list[tuple[tuple[Library, Side], tuple[Library, Side], set[str]]]) -> Outcome:
    """Compare the types of public libraries, two at a time."""
    outcome = Outcome()
    for old, new, _ in tasks:
        for state, (library, side) in (("published", old), ("new", new)):
            if not has_types(library, side):
                name = code(library.name)
                outcome.unfinished.append(f"There is no debug information for the {state} {name}.")
    with ThreadPoolExecutor(max_workers=2) as executor:
        for changes, problem in executor.map(lambda task: compare_types(*task), tasks):
            outcome.changes |= changes
            outcome.unfinished += [problem] if problem else []
    return outcome


class Coverage:
    """Knows for which exported functions and variables the types are compared.

    That is not possible if the library is gone, or if there is no debug information. And if the
    compiler finds two functions with the same code, it often describes only one of them.
    """

    def __init__(self, published: Side, build: Side, surroundings: Surroundings) -> None:
        """Find the libraries that both sides have."""
        self.pairs = [
            ((old, published), (new, build))
            for old in public_libraries(published, surroundings)
            if (new := successor(old, build))
        ]
        self.known: dict[Path, set[str]] = {}
        self.problems: list[str] = []

    def includes(self, component: str, name: str) -> bool:
        """Tell whether the types of everything that a component exports by this name are compared."""
        pairs = [pair for pair in self.pairs if pair[0][0].component == component and pair[0][0].exports(name)]
        return bool(pairs) and all(name in self._known(*one) for pair in pairs for one in pair)

    def _known(self, library: Library, side: Side) -> set[str]:
        """Ask libabigail what it knows. For some libraries that takes long, so nobody should ask without a reason."""
        if library.file not in self.known:
            try:
                self.known[library.file] = _known_symbols(library, side)
            except UnfinishedError as error:
                self.known[library.file] = set()
                self.problems.append(f"{error}.")
        return self.known[library.file]


def _instead(library: Library, published: Side, build: Side) -> str:
    """Name the new libraries of a component that lost one. Usually only the number is another one."""

    def plain(name: str) -> str:
        return re.sub(r"[\d.]", "", name)

    known = {other.name for other in published.libraries}
    new = {other.name for other in build.libraries if other.component == library.component} - known
    same = {name for name in new if plain(name) == plain(library.name)}
    names = some_of(sorted(same or new), MAX_NAMES)
    return f"{REPLACED}{names}" if same else f"other new libraries: {names}" if new else ""


def compare(published: Side, build: Side, surroundings: Surroundings, only: set[str] | None = None) -> Outcome:
    """Compare all libraries of the published packages with the same ones in a build.

    Types take the most time. They are only compared for some libraries if these are named.
    """
    packages = {package.name: package for package in published.packages}
    public = public_libraries(published, surroundings)
    changes = _additions(published.libraries, build.libraries)
    tasks = []
    for library in published.libraries:
        package, new = packages[library.package], successor(library, build)
        if new is not None:
            changes |= _lost_symbols(library, new, public=library in public)
            if library in public:
                changes |= _move((library, published), (new, build), surroundings.brings(package))
            # One without symbols only loads other libraries, so it has no types.
            if library in public and library.elf.symbols and (only is None or library.name in only):
                needed = set().union(*surroundings.users(library.name).values())
                tasks.append(((library, published), (new, build), needed))
        elif library not in public:
            changes.add(Change("private-library", library.package, library.name, "the whole library is gone"))
        elif others := surroundings.providers(package, library.name):
            detail = f"still in {', '.join(others)}"
            changes.add(Change("library-elsewhere", library.package, "", library.name, detail, ""))
        else:
            detail = _instead(library, published, build)
            changes.add(Change("library-gone", library.package, "", library.name, detail, ""))

    outcome = _compare_types(tasks)
    outcome.changes |= changes
    symbols = sum(len(library.elf.symbols) for library in public)
    private = len(published.libraries) - len(public)
    outcome.examined = f"{len(public)} public with {counted(symbols, 'symbol')}, {private} private"
    return outcome


def _additions(old: Iterable[Library], new: Iterable[Library]) -> set[Change]:
    """List new libraries and symbols, which are always compatible."""
    # Several packages can have a library with the same name, for example one for 32-bit programs.
    known: dict[str, set[str]] = defaultdict(set)
    for library in old:
        known[library.name] |= library.elf.symbols
    changes = set()
    for library in new:
        if library.name not in known:
            changes.add(Change("library-added", library.package, "", library.name))
        elif added := library.elf.symbols - known[library.name]:
            changes |= {Change("symbol-added", library.package, library.name, symbol) for symbol in added}
    return changes
