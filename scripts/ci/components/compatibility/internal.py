# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Set apart what a library exports, but programs cannot use.

Many libraries export internal functions too. Nobody knows these: no public header mentions
them, and no other package imports them. A program could only use one by declaring it itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import elf
import headers
from declarations import parse
from libraries import C_FILE
from rules import Finding

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping

    from declarations import Definition

# Some components install headers that are not for programs, as in /usr/include/python3.14/internal.
PRIVATE_HEADER = re.compile(r"/(?:internal|private)/")
# What a Fortran compiler makes of names: open_ for a procedure, and __items_MOD_open for one in a module.
FORTRAN = re.compile(r"_MOD_|_$")
# The words in a name such as TLSWrap or get_item.
PART = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
SHORT = 3
BROKEN = {"symbol-gone", "abi-incompatible"}
TYPES = {"abi-incompatible", "abi-changed"}


def path_of(name: str) -> list[str]:
    """Split the name of a function or variable into its namespaces and classes and its own name.

    Parameters and template arguments are left out.
    """
    # The sign of an operator can look like a bracket.
    name = re.sub(r"\boperator\b.*", "operator", re.sub(r"\[abi:\w+\]", "", name))
    while (shorter := re.sub(r"<[^<>]*>|\([^()]*\)", "", name)) != name:
        name = shorter
    # Something like "vtable for" or the type that a template returns can be in front, and const behind.
    words = [word for word in name.split() if word not in {"const", "volatile"}]
    return re.findall(r"\w+", words[-1]) if words else []


def _has_part(name: str, part: str) -> bool:
    """Tell whether a macro can have built a name out of this part. Many have a short one by coincidence, as in add."""
    return part in name and (len(part) > SHORT or not part.isalpha() or part in PART.findall(name))


@dataclass(frozen=True)
class Vocabulary:
    """What the public headers of a component have to say about names, and what its static libraries need."""

    words: set[str]
    # The words that something public consists of: it has no underscore in front, and is not in a private header.
    used: set[str]
    # Some headers build names out of parts, such as X(execute) for fftw_execute. This has the fixed ones for each ##.
    joined: list[set[str]]
    # What the headers hand to macros of other packages, as in DECLARE_ASN1_FUNCTIONS(ITEM). These can build names too.
    handed: set[str]
    # The classes that have a macro of another package. Q_OBJECT, for example, declares functions in them.
    opened: set[str]
    # A program that is linked to a static library needs the same symbols.
    needed: set[str]

    def lacks(self, name: str, *, is_variable: bool = False) -> bool:
        """Tell whether a function or variable is not for programs, because nothing public here can be about it."""
        if name.startswith("."):
            return True  # The locks of OpenMP have such names, and no program can write one.
        path = path_of(name)
        own, is_c = {*path[-2:]}, path == [name]
        # No header can have the names from Fortran as they are.
        is_doubtful = (is_c and FORTRAN.search(name)) or any(_has_part(word, p) for word in own for p in self.handed)
        if not self.words or not own or is_doubtful:
            return False
        # Many modules of Python use private functions, and customers have more of them. So these stay in doubt.
        if is_variable and is_c and name.startswith("_"):
            is_built = any(not parts or any(part in name for part in parts) for parts in self.joined)
            return name not in self.used and not is_built
        # If the headers define its class, a member is always there. Without its name, it comes from a macro.
        if self.opened.intersection(path[-2:-1]):
            return False
        # Otherwise, it needs both names. If one of them could be built, only two different ones are certain.
        missing = own - self.words
        return len(missing) > 1 if self.joined else bool(missing)


def vocabulary(texts: Collection[tuple[str, str]], needed: Iterable[str] = ()) -> Vocabulary:
    """Read everything next to the headers of a component, each with its path."""
    items = [item for path, text in texts if C_FILE.search(path) for item in parse(text, path)]
    words = {word for _, text in texts for word in re.findall(r"\w+", text)}
    parts: dict[bool, list[Definition]] = {True: [], False: []}
    for item in items:
        parts[PRIVATE_HEADER.search(item.header) is not None].append(item)
    return Vocabulary(
        words,
        headers.used_words(parts[False], parts[True]),
        headers.joined_parts(items),
        headers.handed_words(items),
        headers.open_classes(items),
        {*needed},
    )


def set_apart(
    findings: list[Finding], vocabulary: Callable[[str], Vocabulary], interfaces: Mapping[tuple[str, str], elf.Elf]
) -> list[Finding]:
    """Move what programs cannot use out of the findings about changed libraries.

    A change of a type does not count if it only reaches private symbols that no other package
    imports. Internal functions get a finding of their own: the headers for a package do not have
    their names. Symbols with a version are never internal, because the library lists them on
    purpose. All of that is only certain if all users of the symbols are known.
    """
    result = {(finding.kind, finding.package, finding.subject): finding for finding in findings}

    def move(finding: Finding, items: list[tuple[str, str]], kind: str) -> None:
        if not items:
            return
        key = (kind, finding.package, finding.subject)
        target = result.setdefault(key, Finding(*key, items=[]))
        target.items += [(name, detail or "no longer exported") for name, detail in items]
        finding.items = [item for item in finding.items if item not in items]
        if not finding.items:
            del result[finding.kind, finding.package, finding.subject]

    for finding in findings:
        interface = interfaces.get((finding.package, finding.subject))
        if interface is None or finding.unknown or finding.unchecked:
            continue
        reached = set(finding.symbols)
        if finding.kind in TYPES and reached and reached <= interface.private and not finding.users:
            move(finding, finding.items, "abi-internal")
        elif finding.kind in BROKEN:
            items = _internal_items(finding, vocabulary(finding.package), interface)
            move(finding, items, "internal-changed")
    return list(result.values())


def _internal_items(finding: Finding, vocabulary: Vocabulary, interface: elf.Elf) -> list[tuple[str, str]]:
    """List the items of a finding that are about internal functions."""
    users = {symbol for symbols in finding.users.values() for symbol in symbols}
    known = users | interface.versioned | vocabulary.needed
    names = elf.demangle(finding.symbols)
    variables = {symbol for symbol, kind in interface.kinds.items() if kind.endswith("variable")}
    internal = {
        symbol
        for symbol, name in names.items()
        if symbol not in known and vocabulary.lacks(name, is_variable=symbol in variables)
    }
    if finding.kind == "symbol-gone":
        return [item for item in finding.items if item[0] in internal]
    # A changed type only appears once, at any of the functions that it reaches. So all of them have to be internal.
    return finding.items if internal and internal == names.keys() else []
