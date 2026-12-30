# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Work out which parts of a header programs can see, and which they see if they ask for nothing special.

This follows the conditions like a compiler, but it only knows the headers of one package and
what the compiler defines itself. A name that none of them defines counts as undefined. What
depends on the options of the compiler, the system or a header that is not included is unknown,
and everything behind such a condition is visible.
"""

from __future__ import annotations

import functools
import operator
import os
import re
import subprocess
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import declarations
from declarations import FALSE, OFF, ON, UNKNOWN, Condition

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from typing import Self

    from declarations import Header, Line

# Names with an underscore in front belong to the compiler or the system. These belong to others
# than the ones here, unless the compiler defines them.
FOREIGN = re.compile(
    r"_*WIN(32|64|CE)|_*i386_*$|_+(MSC_|M_(IX86|X64|AMD64|ARM)|MSDOS|MINGW|CYGWIN|APPLE|MACH|OS2|BORLANDC|WATCOMC|SUNPRO"
    r"|HAIKU|VMS|(Free|Net|Open)BSD|DragonFly|ANDROID|EMSCRIPTEN|DJGPP|QNX|VXWORKS)"
    r"|_+(AIX|hpux|sgi|sun"
    r"|(aarch|arm|ppc|PPC|powerpc|POWERPC|mips|sparc|riscv|loongarch|wasm)(32|64)?(_?(eb|el|be|le))?"
    r"|(ARM|MIPS|AARCH64)E[BL]|ARM_ARCH_\w+|thumb2?|i[3-6]86|x86_64|amd64|s390x?|ia64|alpha|hppa(64)?|m68k)_*$"
)
# How clang describes itself. It claims to be an old version of gcc. What else depends on the version is unknown.
CLANG = {"__clang__": "1", "__GNUC__": "4", "__GNUC_MINOR__": "2", "__GNUC_PATCHLEVEL__": "1"}
VERSION = re.compile(r"__(GNUC_\w*|VERSION__|clang\w*)")
# The types of numbers in C: how many bits they have, and whether they have no sign. If an operator gets numbers of two
# types, both get the later one first.
RANKS = ((32, False), (32, True), (64, False), (64, True))
INT = RANKS[0]
# UINT64_C(1) does the same as uint64_t(1).
INTEGER = r"((?:(?:signed|unsigned|long|g?u?int|u?int(?:32|64|ptr)_t|size_t|_*U?INT(?:8|16|32|64|MAX)_C) )+)"
CAST = re.compile(rf"\( {INTEGER}\) |\bstatic_cast < {INTEGER}> |\b{INTEGER}(?=\()")
# In 1'000, this only makes a number easier to read.
CHARACTER = re.compile(r"(?<!\w)'(?:\\.|[^'\\])+'")
OPERATORS = {
    "|": operator.or_,
    "^": operator.xor,
    "&": operator.and_,
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "<<": operator.lshift,
    ">>": operator.rshift,
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": operator.floordiv,
    "%": operator.mod,
}
SIGNS = {"!": operator.not_, "+": operator.pos, "-": operator.neg, "~": operator.invert}
# From the weakest to the strongest. Anything else, such as a question mark, makes the result unknown.
PRECEDENCE = (
    ("||",),
    ("&&",),
    ("|",),
    ("^",),
    ("&",),
    ("==", "!="),
    ("<", "<=", ">", ">="),
    ("<<", ">>"),
    ("+", "-"),
    ("*", "/", "%"),
)
# What each of these asks for, in front of the words that follow it.
CONDITIONS = {"if": [], "ifdef": ["defined"], "ifndef": ["!", "defined"]}
NUMBER = re.compile(r"(0[xX][0-9a-fA-F']+|0[bB][01']+|[0-9']+)([uUlLzZ]*)")
NAME = re.compile(r"[A-Za-z_]\w*")
# How many macros can be part of an expression.
MAX_MACROS = 1000


class Number(int):
    """A number with its type in C."""

    rank: tuple[int, bool]

    def __new__(cls, value: int, rank: tuple[int, bool] = INT) -> Self:
        """Cut off what does not fit into the type, as the compiler does."""
        bits, is_unsigned = rank
        low = 0 if is_unsigned else -(1 << (bits - 1))
        number = super().__new__(cls, (value - low) % (1 << bits) + low)
        number.rank = rank
        return number

    @classmethod
    def fitting(cls, value: int, ranks: Iterable[tuple[int, bool]] = RANKS) -> Self:
        """Give a number the first of these types that is large enough."""
        return next((number for rank in ranks if (number := cls(value, rank)) == value), cls(value, RANKS[-1]))


@dataclass(frozen=True)
class Macro:
    """What is known about a name."""

    defined: int | None  # 1 if it is defined, 0 if not, and None if that is unknown.
    # Its words or its number, or None if they are unknown or if it has parameters.
    value: Sequence[str] | Number | None = None
    is_assumed: bool = False  # Whether it is only undefined as long as no program defines it.


@dataclass
class _Expression:
    """A condition or another expression without names, read from left to right. A value of None is unknown."""

    words: list[str | Number | None]
    is_condition: bool = True  # In a condition, all numbers have 64 bits.
    position: int = 0

    def value(self) -> Number | None:
        """Compute the whole expression."""
        result = self._binary()
        if self.position < len(self.words):
            raise ValueError(self.words[self.position])
        return result

    def _peek(self) -> str:
        word = self.words[self.position] if self.position < len(self.words) else ""
        return word if isinstance(word, str) else ""  # A value is no operator.

    def _next(self) -> str | Number | None:
        self.position += 1
        return self.words[self.position - 1]

    def _binary(self, level: int = 0) -> Number | None:
        if level == len(PRECEDENCE):
            return self._single()
        left = self._binary(level + 1)
        while (sign := self._peek()) in PRECEDENCE[level]:
            self.position += 1
            left = _combine(sign, left, self._binary(level + 1))
        return left

    def _single(self) -> Number | None:
        word = self._next()
        if word is None or isinstance(word, Number):
            return word
        if word in SIGNS:
            value = self._single()
            return None if value is None else Number(SIGNS[word](value), INT if word == "!" else value.rank)
        if word == "(":
            value = self._binary()
            if self._next() != ")":
                raise ValueError(word)
            return value
        if word.startswith("("):
            value = self._single()
            is_long = re.search(r"long|64|ptr|size_t|MAX", word)
            # Smaller numbers without a sign become an int.
            is_unsigned = re.search(r"unsigned|uint(?!8|16)|size_t", word, re.IGNORECASE)
            return None if value is None else Number(value, (64 if is_long else 32, bool(is_unsigned)))
        if number := NUMBER.fullmatch(word):
            return self._number(number[1].replace("'", ""), number[2].lower())
        raise ValueError(word)

    def _number(self, digits: str, suffix: str) -> Number:
        is_long = self.is_condition or not {"l", "z"}.isdisjoint(suffix)
        # Without a suffix, a decimal number always has a sign.
        signs = {True} if "u" in suffix else {False, digits[0] == "0"}
        ranks = [rank for rank in RANKS if rank[1] in signs and rank[0] >= (64 if is_long else 32)]
        return Number.fitting(int(digits, 8 if digits.isdigit() and digits[0] == "0" else 0), ranks)


def _replace_names(
    words: Sequence[str], find: Callable[[str], Macro], *, is_condition: bool
) -> tuple[list[str | Number | None], bool]:
    """Replace macros by their words, and other names by what they are worth, before anything is computed.

    C does it in this order too. So what is next to a macro can bind stronger than what is in it, and a macro can also
    bring an operator. Also tell whether a name is only undefined as long as no program defines it.
    """
    result: list[str | Number | None] = []
    is_assumed, macros = False, 0
    # Each word has the macros that it comes from, because none of these replaces itself again.
    waiting: list[tuple[str, frozenset[str]]] = [(word, frozenset()) for word in reversed(_simplify(words))]
    while waiting:
        word, origin = waiting.pop()
        if not NAME.fullmatch(word):
            result.append(word)
            continue
        if word == "defined":
            name, _ = waiting.pop()
            if name == "(":
                name, _ = waiting.pop()
                waiting.pop()
            macro = find(name)
            is_assumed |= macro.is_assumed
            result.append(None if macro.defined is None else Number(macro.defined))
            continue
        # In a condition, what is left of a macro in its own words is worth 0, like a name that is not defined.
        macro = Macro(0 if is_condition else None) if word in origin else find(word)
        if macro.value is not None and not isinstance(macro.value, Number):
            macros += 1
            if macros > MAX_MACROS:
                raise ValueError(word)
            waiting += [(other, origin | {word}) for other in reversed(_simplify(macro.value))]
        elif waiting and waiting[-1][0] == "(":
            # Nobody knows what a macro with parameters makes of the words in the brackets.
            depth = 1
            waiting.pop()
            while depth:
                other, _ = waiting.pop()
                depth += (other == "(") - (other == ")")
            result.append(None)
        else:
            is_assumed |= macro.is_assumed
            result.append(Number(0) if macro.defined == 0 else macro.value)
    return result, is_assumed


def _simplify(words: Sequence[str]) -> list[str]:
    """Make each character a number and each cast one word.

    Put the halves of >> together too: outside of conditions, each of them can end a template.
    """
    text = CHARACTER.sub(lambda match: str(_number_of(match[0][1:-1])), " ".join(words))
    text = CAST.sub(lambda match: f"({''.join(match.groups('')).replace(' ', '')}) ", text)
    return text.replace("> >", ">>").split()


def _number_of(characters: str) -> int:
    """Return what the compiler makes of one or up to four characters. That never needs more than 32 bits."""
    codes = characters.encode("utf-8", "replace").decode("unicode_escape").encode("latin-1", "replace")
    return int.from_bytes(codes[-4:], "big")


def _combine(sign: str, left: Number | None, right: Number | None) -> Number | None:
    """Apply an operator. Sometimes one side is enough to know the result."""
    if sign == "&&" and 0 in (left, right):
        return Number(0)
    if sign == "||" and (left or right):
        return Number(1)
    if left is None or right is None:
        return None
    if sign in {"&&", "||"}:
        return Number(sign == "&&")
    if sign in {"<<", ">>"}:
        if right >= left.rank[0]:
            raise ValueError(sign)
        return Number(OPERATORS[sign](left, right), left.rank)
    rank = max(left.rank, right.rank)
    left, right = Number(left, rank), Number(right, rank)
    if sign in {"/", "%"} and min(left, right) < 0:
        raise ValueError(sign)  # C rounds in another way.
    result = OPERATORS[sign](left, right)
    return Number(result, INT if isinstance(result, bool) else rank)


def _compute(words: Sequence[str], find: Callable[[str], Macro], *, is_condition: bool) -> tuple[Number | None, bool]:
    """Compute something, and tell whether that depends on a name that is only undefined until a program defines it."""
    is_assumed = False
    try:
        replaced, is_assumed = _replace_names(words, find, is_condition=is_condition)
        return _Expression(replaced, is_condition).value(), is_assumed
    except (IndexError, ValueError, ZeroDivisionError, RecursionError):
        return None, is_assumed


def evaluate(words: Sequence[str], find: Callable[[str], Macro], *, is_condition: bool = True) -> Number | None:
    """Compute a condition or another value. It is None if it is too complicated, or depends on something unknown."""
    return _compute(words, find, is_condition=is_condition)[0]


def _define(words: Sequence[str]) -> Macro:
    """Read what comes behind #define. A macro with parameters has an empty word in front of them."""
    return Macro(1, None if words[1:2] == [""] else words[1:])


def _one_of(first: Macro, second: Macro) -> Macro:
    """Combine what a name can be, if nobody knows which."""
    defined = first.defined if first.defined == second.defined else None
    return Macro(defined, first.value if first.value == second.value else None)


def _defined(text: str, *options: str) -> dict[str, Macro]:
    """List what is defined after the compiler has read a text."""
    command = ["gcc", "-E", "-dM", "-x", "c", *options, "-"]
    output = subprocess.run(command, input=text, check=True, capture_output=True, encoding="utf-8").stdout
    lines = [line.words[1:] for line in declarations.read(output, "").lines]
    return {words[0]: _define(words) for words in lines}


@functools.cache
def built_in() -> dict[str, Macro]:
    """List what the compiler defines itself on this architecture, unless its options change that."""
    other = _defined("", "-std=gnu89", "-O2", "-fPIC")
    return {name: macro for name, macro in _defined("").items() if other.get(name) == macro}


@functools.cache
def constants() -> dict[str, Macro]:
    """List what the usual headers define for the limits of numbers, such as INT64_MAX."""
    return _defined("#include <limits.h>\n#include <stdint.h>\n")


def _with_clang(name: str) -> Macro | None:
    """Look up what clang defines itself. Apart from its version, that is almost the same as with gcc."""
    if name in CLANG:
        return Macro(1, [CLANG[name]])
    return Macro(None) if VERSION.fullmatch(name) else built_in().get(name)


def _with_gcc(name: str) -> Macro | None:
    """Look up what gcc defines itself."""
    return Macro(0) if name in CLANG and name not in built_in() else built_in().get(name)


@dataclass
class _Block:
    """An #if with its branches."""

    start: int  # The number of its first line, and of the one that starts the current branch.
    line: int = 0
    text: str = ""
    earlier: int | None = 0  # Whether a program sees a branch before the current one. None if that is unknown.
    seen: str = ""  # The condition of that branch.
    hidden: str = ""  # Why programs certainly do not see the current one, if so.
    certain: bool = False  # Whether they certainly see it.
    assumed: bool = False  # Whether a program can change that by defining something.

    @property
    def condition(self) -> Condition:
        """What the current branch depends on."""
        by_default = (OFF if self.assumed else FALSE) if self.hidden else ON
        return Condition(self.text, by_default if self.hidden or self.certain else UNKNOWN)

    def branch(self, text: str, value: int | None, line: int, *, assumed: bool = False) -> None:
        """Go on with the next branch, given the value of its condition."""
        self.text = f"{self.text} {text}".strip()
        self.assumed |= assumed
        self.hidden = f"{self.seen} ... {text}" if self.earlier == 1 else text if value == 0 else ""
        self.certain = self.earlier == 0 and bool(value)
        self.line = line
        if value != 0 and self.earlier != 1:
            self.earlier, self.seen = 1 if value else None, text


def _step(blocks: list[_Block], number: int, words: list[str], find: Callable[[str], Macro]) -> bool:
    """Go into an #if, to its next branch or out of it. Return whether the line does that."""
    word, rest, text = "".join(words[:1]), words[1:], f"#{' '.join(words)}"
    kind = word if word in CONDITIONS else word[2:]  # Such as elif and elifdef.
    if kind in CONDITIONS:
        is_new = word == kind
        value, is_assumed = None, False
        if not is_new or not any(block.hidden for block in blocks):
            value, is_assumed = _compute([*CONDITIONS[kind], *rest], find, is_condition=True)
        blocks += [_Block(number)] if is_new or not blocks else []
        blocks[-1].branch(text, value, number, assumed=is_assumed)
    elif word == "else" and blocks:
        blocks[-1].branch(text, 1, number)
    elif word == "endif" and blocks:
        blocks.pop()
    else:
        return False
    return True


def _behind(line: Line, blocks: list[_Block]) -> Line:
    """Note the conditions around a line."""
    hidden = next((block.hidden for block in blocks if block.hidden), "")
    conditions = tuple(block.condition for block in blocks if block.assumed or not block.certain)
    return replace(line, hidden=hidden, conditions=conditions)


def _rate(header: Header, own: set[str]) -> Header:
    """Find the parts that no program here can see, given names that the headers define although they look foreign."""

    def find(name: str, compiler: Callable[[str], Macro | None]) -> Macro:
        # Everything else depends on what a program defines or includes.
        return compiler(name) or Macro(0 if FOREIGN.match(name) and name not in own else None)

    compilers = [(functools.partial(find, compiler=compiler), []) for compiler in (_with_gcc, _with_clang)]
    lines = []
    for number, line in enumerate(header.lines):
        seen = []
        for look_up, blocks in compilers:
            _step(blocks, number, line.words, look_up)
            seen.append(_behind(line, blocks))
        lines.append(min(seen, key=lambda line: bool(line.hidden)))
    return replace(header, lines=lines)


def rate(headers: Iterable[Header]) -> list[Header]:
    """Find the parts of headers that no program here can see, whatever it defines, such as those for Windows."""
    files = list(headers)
    result = [_rate(file, set()) for file in files]
    lines = [line for file in result for line in file.lines if line.words[:1] == ["define"] and not line.hidden]
    own = {line.words[1] for line in lines if len(line.words) > 1 and FOREIGN.match(line.words[1])}
    return [_rate(file, own) for file in files] if own else result


class _Branch(NamedTuple):
    """A branch of an #if."""

    start: int  # The number of the line with the #if.
    line: int
    condition: Condition


class _Reader:
    """Goes through a header and keeps track of what is defined. Sets of headers are numbers with one bit for each."""

    def __init__(self, package: _Package, header: Header) -> None:
        """Start with nothing."""
        self.package = package
        self.header = header
        self.guard = declarations.guard(header)
        self.blocks: list[_Block] = []
        # What this header defines or undefines, and the headers included before, which no longer matter for that.
        self.own: dict[str, tuple[Macro, int]] = {}
        # The headers that are included for certain, and perhaps.
        self.certain = self.possible = 0
        # The lines that define a macro, and what is around them. For some, a later line takes that back,
        # for all programs or only for some.
        self.defines: dict[str, dict[int, list[_Branch]]] = defaultdict(dict)
        self.undone: set[int] = set()
        self.limits: dict[int, list[Condition]] = defaultdict(list)
        self.last_include = -1

    def read(self) -> Header:
        """Follow all lines, and return them with what is known about them."""
        lines = []
        for number, line in enumerate(self.header.lines):
            if not _step(self.blocks, number, line.words, self._find) and len(line.words) > 1:
                self._follow(number, line.words)
            lines.append(_behind(line, self.blocks))
        for number, limits in self.limits.items():
            lines[number] = replace(lines[number], conditions=(*lines[number].conditions, *limits))
        for number in self.undone:
            lines[number] = replace(lines[number], undone=True)
        return replace(self.header, lines=lines)

    def _follow(self, number: int, words: list[str]) -> None:
        """Follow any other line."""
        word, name = words[:2]
        around = [_Branch(block.start, block.line, block.condition) for block in self.blocks]
        if word == "include":
            self.last_include = number
        is_default = any(name in branch.condition.text.split(" ") for branch in around)
        for line, place in self.defines[name].items() if word in {"define", "undef"} else ():
            # An included header can use a macro before it gets another value. And with #ifndef, the value is only
            # for programs that have none.
            if word == "undef" or (line > self.last_include and not is_default):
                self._take_back(line, place, around)
        if word == "define":
            self.defines[name][number] = around
        if any(block.hidden for block in self.blocks):
            return
        is_certain = all(block.certain for block in self.blocks)
        if word in {"define", "undef"}:
            macro = _define(words[1:]) if word == "define" else Macro(0)
            macro = macro if is_certain else _one_of(self._find(name), macro)
            self.own[name] = macro, self.certain | self.possible
        elif word == "include" and (target := self.package.resolve(self.header.path, "".join(words[1:]).strip('<>"'))):
            for_sure, perhaps = self.package.follow(target)
            self.certain |= for_sure if is_certain else 0
            self.possible |= perhaps if is_certain else for_sure | perhaps

    def _take_back(self, line: int, place: list[_Branch], around: list[_Branch]) -> None:
        """Note that what an earlier line defines is over for all programs that come to the current one."""
        while place and place[:1] == around[:1]:
            place, around = place[1:], around[1:]
        if place and around and place[0].start == around[0].start:
            return  # No program comes to both lines.
        conditions = [branch.condition for branch in around if branch.condition.state != ON]
        if not conditions:
            self.undone.add(line)
        elif all(condition.state != FALSE for condition in conditions):
            # Who comes here depends most on something that no program asks for by default.
            text, state = min(conditions, key=lambda condition: condition.state != OFF)
            self.limits[line].append(Condition(f"{text} #else", ON if state == OFF else UNKNOWN))

    def _find(self, name: str) -> Macro:
        """Look up a name in the lines and headers so far."""
        macro, before = self.own.get(name, (None, 0))
        found = [macro] if macro else []
        for bit, other in self.package.macros.get(name, {}).items():
            if bit & (self.certain | self.possible) & ~before:
                found.append(other if bit & self.certain else Macro(None))
        if found:
            states = {macro.defined for macro in found}
            if 0 in states:
                return Macro(0 if states == {0} else None)
            same = None not in states and all(macro.value == found[0].value for macro in found)
            return Macro(1 if 1 in states else None, found[0].value if same else None)
        if name in built_in():
            return built_in()[name]
        # Another header can define it, and a program may include that one first. But if this
        # header has a definition too, it is for the case that nobody else has done that.
        mentioned = self.package.mentioned.get(name, 0)
        if name == self.guard or (FOREIGN.match(name) and not mentioned):
            return Macro(0)
        is_missing = mentioned & self.package.bits[self.header.path] or not (mentioned or name.startswith("_"))
        return Macro(0, is_assumed=True) if is_missing else Macro(None)


class _Package:
    """The headers of a package and what they define."""

    def __init__(self, headers: Iterable[Header]) -> None:
        """Note who defines what, before following anything."""
        self.headers = {header.path: header for header in headers}
        self.bits = {path: 1 << number for number, path in enumerate(self.headers)}
        self.places: dict[str, list[str]] = defaultdict(list)
        self.mentioned: dict[str, int] = defaultdict(int)
        for path, header in self.headers.items():
            self.places[Path(path).name].append(path)
            for line in header.lines:
                if line.words[:1] == ["define"] and len(line.words) > 1:
                    self.mentioned[line.words[1]] |= self.bits[path]
        # What each header defines, and which headers it includes for certain and perhaps.
        self.macros: dict[str, dict[int, Macro]] = defaultdict(dict)
        self.reach: dict[str, tuple[int, int]] = {}

    def follow(self, path: str) -> tuple[int, int]:
        """Go through a header if that has not happened yet. Return the headers that somebody gets with it."""
        if path not in self.reach:
            self.reach[path] = (self.bits[path], 0)  # In case that headers include each other.
            reader = _Reader(self, self.headers[path])
            self.headers[path] = reader.read()
            for name, (macro, _) in reader.own.items():
                self.macros[name][self.bits[path]] = macro
            self.reach[path] = (reader.certain | self.bits[path], reader.possible)
        return self.reach[path]

    def resolve(self, path: str, name: str) -> str | None:
        """Find the header that another one includes, if it is in this package."""
        near = os.path.normpath(Path(path).parent / name)
        if near in self.headers:
            return near
        matches = [place for place in self.places.get(Path(name).name, []) if place.endswith(f"/{name}")]
        return min(matches, key=lambda place: (len(place), place), default=None)


def follow(headers: Iterable[Header]) -> list[Header]:
    """Add to each line for the preprocessor what is known about it, given all headers of a package."""
    package = _Package(headers)
    for path in list(package.headers):
        package.follow(path)
    return list(package.headers.values())
