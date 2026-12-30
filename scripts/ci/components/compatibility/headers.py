# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Compare what public headers define.

Programs copy macros and inline functions when they are compiled, so no tool can see a
change of these in the library. This finds everything that is no longer defined in the same
words, and leaves the judgement to a person.
"""

from __future__ import annotations

import functools
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import TYPE_CHECKING

import declarations
import preprocessor
from declarations import ACCESS, CLOSE, FALSE, OFF, ON, OPEN, TYPE_WORDS, UNKNOWN, Condition, Definition, ends_member
from metadata import normalizer
from packages import counted
from preprocessor import CAST, INT, RANKS, Macro, Number, constants, evaluate
from rules import KINDS, LISTED, Change

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
    from collections.abc import Set as AbstractSet

    from declarations import Header
    from packages import Package

# These have to be whole words in the name of a macro, also in camel case. Some have another word
# in front, as in PG_MINORVERSION_NUM.
VERSION_WORDS = re.compile(
    r"(?<![A-Z])(API|LIB|MAJOR|MIN|MINOR|PKG|SO|SUB)?VERSION(INFO|NUM|NUMBER|STR|STRING|TEXT)?(?![A-Z])"
    r"|(?-i:Version(?![a-z]))|PACKAGE_STRING$|(REVISION|ADDENDUM|RELEASEDATE)$"
    r"|(^|_)(VERS?|V?(MAJOR|MINOR|MICRO|SUBMINOR|PATCH|BUILD)|PATCHLEVEL|REV|REVISION|RELEASE|BUILDLEVEL|DATE|RELDATE|AGE)"
    r"(_|$)",
    re.IGNORECASE,
)
NUMBER = re.compile(r"0[xX][\da-fA-F]+|\d+")
NAME = re.compile(r"(?<!\w)[A-Za-z_]\w*")
# Macros such as _XOPEN_VERSION are public. What looks like the second only keeps a header from being included twice.
SYSTEM = re.compile(r"_[A-Z]")
GUARD = re.compile(r"_(H|HH|HPP|HXX|INL|TCC|INCLUDED?)_*$|_H_[A-Z0-9_]*$")
# What programs define without any header that mentions it.
COMMON = {"NDEBUG"}
# What only one of the languages C and C++ defines.
LANGUAGE = re.compile(r"\b__(?:cplusplus|STDC_VERSION__)\b")
# These are no names in a condition.
WORDS = {"if", "ifdef", "ifndef", "elif", "elifdef", "elifndef", "else", "defined"}
# How many values there are for each part of a version, if a macro puts three parts into one number.
BASES = (100, 256, 1000)
# A smaller number can change like a part of the version by coincidence.
CERTAIN = 10
# How the report calls the kinds of definitions.
NOUNS = {"macro": "a macro", "inline": "an inline function", "type": "a type", "other": "a declaration"}
# How others call their macros that contain extern "C".
LINKAGE = re.compile(r"(?:^|_)(?:DECLS|PROTOS|EXTERN_C|X?FUNCPROTOBEGIN|CDECL_BEGIN)(?:_|$)")
# What says how a function is linked, and nothing about how programs call it.
LINKING = {"extern", '"C"', "(", ")", "__attribute__", "visibility", "__visibility__", '"default"'}
# What GObject has for each type besides its objects.
CLASS = re.compile(r"(Class|Interface|Iface)$")
CONTEXT = 4
SHORT = 120
# With so many words, ignoring frequent ones such as commas makes the difference between seconds and minutes.
LONG = 2000


def _numbers(version: str) -> list[int]:
    """List the three parts of a version as one number, in all usual ways, and then each part alone."""
    parts = [int(part) for part in re.findall(r"\d+", version)]
    major, minor, micro = [*parts, 0, 0, 0][:3]
    return [*((major * base + minor) * base + micro for base in BASES), *parts]


def _follows_version(old: str, new: str, packages: tuple[Package, Package]) -> bool:
    """Tell whether only numbers changed, and each of them like the version of the package or a part of it."""
    if NUMBER.split(old) != NUMBER.split(new):
        return False
    known = set(zip(*(_numbers(package.version) for package in packages), strict=False))
    before, after = ([int(n, 16 if n[:2] in {"0x", "0X"} else 10) for n in NUMBER.findall(text)] for text in (old, new))
    changed = [pair for pair in zip(before, after, strict=True) if pair[0] != pair[1]]
    return bool(changed) and all(pair in known and max(pair) >= CERTAIN for pair in changed)


def _has_parameters(macro: Definition) -> bool:
    """Tell whether a macro has parameters. Unlike other brackets, theirs have no spaces inside."""
    return bool(re.match(r"\(\S", macro.text))


def _is_new_version(old: Definition, changed: list[Definition], packages: tuple[Package, Package]) -> bool:
    """Tell whether a macro only has another version now. One with parameters calculates with versions instead."""
    if old.kind != "macro" or _has_parameters(old):
        return False
    return bool(VERSION_WORDS.search(old.name)) or any(_follows_version(old.text, n.text, packages) for n in changed)


def joined_parts(items: Iterable[Definition]) -> list[set[str]]:
    """List for each ## in a macro what it always puts into a name. If there is nothing, it can build any name."""
    result = []
    for item in items:
        for before, word, after in zip(item.tokens, item.tokens[1:], item.tokens[2:], strict=False):
            # With a comma in front, it only makes the last argument of a macro optional.
            if word == "##" and before != ",":
                parts = {part for part in (before, after) if re.fullmatch(r"\w+", part)}
                result.append(parts - {"__VA_ARGS__"} - item.parameters)
    return result


def handed_words(items: Collection[Definition]) -> set[str]:
    """List what headers hand to macros of other packages, as in DECLARE_ASN1_FUNCTIONS(ITEM).

    Their own macros can also pass it on to one of these.
    """
    handed = [(item, item.handed()) for item in items]
    macros: dict[str, set[str]] = defaultdict(set)
    for item, calls in handed:
        if item.kind == "macro":
            macros[item.name] |= calls.keys()
    return {
        word
        for item, calls in handed
        for name, words in calls.items()
        if _reach([name], macros)
        for word in words - item.parameters
    }


def open_classes(items: Collection[Definition]) -> set[str]:
    """List the classes in which a macro of another package can declare something, as Q_OBJECT does."""
    macros: dict[str, set[str]] = defaultdict(set)
    for item in items:
        if item.kind == "macro":
            macros[item.name].update(item.tokens)
    classes: set[str] = set()
    for item in items:
        if item.kind == "type" and any(map(declarations.MACRO.fullmatch, _reach(item.tokens, macros))):
            classes |= item.classes
    return classes


def _all_words(item: Definition) -> set[str]:
    """List what a definition consists of, apart from the variable that it declares."""
    tokens = item.tokens
    # The name of a variable can be the last word of something else, as in PyAPI_DATA(type) _name;
    if item.kind == "other" and "=" not in tokens and NAME.fullmatch("".join(tokens[-2:-1])):
        tokens = tokens[:-2]
    # The name of a symbol can be in a text, as in __asm__("_name").
    return set(re.findall(r"\w+", " ".join(tokens).replace('" "', "")))


def used_words(public: Iterable[Definition], private: Iterable[Definition]) -> set[str]:
    """List all words that something public without an underscore in front consists of, also through other definitions.

    Those in private headers only count if something public uses them, and has no definition of its own for that.
    """
    bodies: dict[str, set[str]] = defaultdict(set)
    for item in public:
        bodies[item.name] |= _all_words(item)
    known = {*bodies}
    for item in private:
        if item.name not in known:
            bodies[item.name] |= _all_words(item)
    result: set[str] = set()
    waiting = [name for name in known if not name.startswith("_")]
    while waiting:
        fresh = bodies.pop(waiting.pop(), set()) - result
        result |= fresh
        waiting += fresh
    return result


def _members(tokens: tuple[str, ...]) -> tuple[list[str], tuple[str, ...]]:
    """Split the body of a type into its members, each with the access that it has. Return what is behind it too."""
    start = tokens.index("{")
    separator = "," if "enum" in tokens[:start] else ";"
    members: list[str] = []
    current: list[str] = []
    access = ""
    depth = 0
    behind: tuple[str, ...] = ()
    for index, word in enumerate(tokens[start + 1 :], start + 1):
        if word == "}" and depth == 0:
            behind = tokens[index:]
            break
        current.append(word)
        depth += (word in OPEN) - (word in CLOSE)
        if depth == 0 and word == ":" and current[0] in ACCESS:
            access, current = " ".join(current), []
        elif depth == 0 and (word == separator or (word == "}" and separator == ";" and ends_member(current))):
            if text := " ".join(current).rstrip(" ,;"):
                members.append(f"{access} {text}".strip())
            current = []
    return [member for member in [*members, " ".join(current)] if member], behind


def _special(name: str, members: list[str]) -> set[str]:
    """Find the members of a class that change what programs can do with its objects.

    If one says how they are copied, moved or destroyed, functions get and return them in another
    way than without it, or programs can no longer copy them. And with the first constructor, those
    that every class has are gone.
    """
    own = rf"{re.escape(name.rpartition('::')[2])}(?: <[^()]*>)?"
    qualifier = r"(?:(?:const|volatile) )*"
    # A template is never used for a copy. What comes behind { is the body of another function.
    special = re.compile(
        rf"(?!(?:[\w ]+: )?template )[^{{]*"
        rf"(~ {own} \(|(?<!\S){own} \( {qualifier}{own} {qualifier}&|\boperator = \( {own} &&)|.*= delete$"
    )
    constructor = re.compile(rf"[^{{]*(?<!\S)(?<!~ ){own} \(")
    found = {member for member in members if special.match(member)}
    return found | ({"a constructor"} if any(map(constructor.match, members)) else set())


def _enums(tokens: tuple[str, ...]) -> Iterator[tuple[int, int, tuple[str, ...]]]:
    """Find all enums in a type. Return where the body of each starts and ends, and the words in front of it."""
    begin = 0
    for index, word in enumerate(tokens):
        if word == "{" and "enum" in (head := tokens[begin:index]) and "}" in tokens[index:]:
            head, end = head[head.index("enum") :], tokens.index("}", index)
            # Otherwise, this is a function that gets or returns an enum.
            if head.count("(") == head.count(")") and ";" not in tokens[index:end]:
                yield index, end, head
        if word in {"{", "}", ";"}:
            begin = index + 1


def _is_reachable(tokens: tuple[str, ...], position: int) -> bool:
    """Tell whether programs can use what is at a position in a type, and not only the class around it."""
    hidden: list[bool] = []
    begin = 0
    for index, word in enumerate(tokens[:position]):
        if word == "{":
            # Without a word for the access, all of a class is private. A template can have that word in front too.
            kinds = [word for word in tokens[begin:index] if word in TYPE_WORDS]
            hidden.append(kinds[-1:] == ["class"])
        elif word == "}" and hidden:
            hidden.pop()
        elif word == ":" and hidden and (access := ACCESS & {*tokens[max(begin, index - 2) : index]}):
            hidden[-1] = "private" in access
        if word in {"{", "}", ";"}:
            begin = index + 1
    return not any(hidden)


def enumerators(tokens: tuple[str, ...]) -> set[str]:
    """List all values of the enums in a type that programs can use, without the attributes behind their names."""
    bodies = [tokens[start + 1 : end] for start, end, _ in _enums(tokens) if _is_reachable(tokens, start)]
    members = (member.split(" ") for body in bodies for member in _members(("enum", "{", *body, "}"))[0])
    # A macro can make several values, so all of it counts.
    return {" ".join(words) if words[1:2] == ["("] else words[0] for words in members}


# The macros in the headers of a package, by name.
Macros = dict[str, Macro]
# The names in an enum, each with what it is worth: a number if that can be computed, and the last expression with the
# distance to it. Two branches of an #if can have the same name.
Values = dict[str, list[set[int | tuple[str, int]]]]


def _macros(items: Iterable[Definition]) -> Macros:
    """Collect macros. What has different values in several headers, or in the branches of an #if, is unknown."""
    result: Macros = {}
    for item in items:
        if item.kind == "macro":
            macro = Macro(1, None if _has_parameters(item) else item.tokens)
            result[item.name] = macro if result.get(item.name, macro) == macro else Macro(None)
    return result


def _values(body: tuple[str, ...], macros: Macros) -> Values:
    """List what the names in an enum are worth."""
    result: Values = defaultdict(list)
    known: Macros = {}

    def find(name: str) -> Macro:
        return known.get(name) or constants().get(name) or macros.get(name) or Macro(None)

    number: Number | None = Number(-1)
    expression, distance = "", 0
    for member in _members(("enum", "{", *body, "}"))[0]:
        name, equals, words = member.partition(" = ")
        if equals:
            number = evaluate(words.split(" "), find, is_condition=False)
            expression, distance = CAST.sub("", words), 0
            # Making something an integer with at least 32 bits does not change most numbers.
            if expression != words and number != evaluate(expression.split(" "), find, is_condition=False):
                expression = words
        else:
            distance += 1
            # If the next one does not fit, it gets a larger type with or without a sign, like the one before.
            number = None if number is None else Number.fitting(number + 1, RANKS[RANKS.index(number.rank) :: 2])
        if number is None or name in known:
            known[name] = Macro(None)
        else:
            known[name] = Macro(1, Number.fitting(number, (INT, number.rank)))
        result[name].append({(expression, distance)} | ({number} if number is not None else set()))
    return result


def _is_wide(values: Values) -> bool:
    """Tell whether an enum needs more than 32 bits, going by the numbers that are known."""
    numbers = [number for worths in values.values() for worth in worths for number in worth if isinstance(number, int)]
    low, high = min(numbers, default=0), max(numbers, default=0)
    return low < -(1 << 31) or high >= 1 << (31 if low < 0 else 32)


def _unknown(values: Values) -> set[str]:
    """List the names in an enum with a value that nobody can compute."""
    return {
        name for name, worths in values.items() if any(not any(isinstance(n, int) for n in worth) for worth in worths)
    }


def _has_all(old: Values, new: Values, *, has_type: bool) -> bool:
    """Tell whether all names in an old enum are still in the new one and worth the same, and it has the same size.

    One that says of which type it is always has that size. What nobody can compute could need more
    than 32 bits.
    """
    may_grow = _is_wide(new) or (_unknown(new) - old.keys() and not _unknown(old))
    if not has_type and may_grow and not _is_wide(old):
        return False
    for name, values in old.items():
        others = new.get(name, [])[:]
        for worth in values:
            same = next((other for other in others if not worth.isdisjoint(other)), None)
            if same is None:
                return False
            others.remove(same)
    return True


def _with_old_enums(old: tuple[str, ...], new: tuple[str, ...], macros: tuple[Macros, Macros]) -> tuple[str, ...]:
    """Write each enum in a new type like the old one if it has all names of that, and they are worth the same."""
    known = [(head, old[start + 1 : end]) for start, end, head in _enums(old)]
    values = [_values(body, macros[0]) for _, body in known]
    for start, end, head in reversed(list(_enums(new))):
        body = new[start + 1 : end]
        found = _values(body, macros[1])
        # Several enums without a name can be in one class.
        pairs = zip(known, values, strict=True)
        has_type = ":" in head
        same = (text for (other, text), worth in pairs if other == head and _has_all(worth, found, has_type=has_type))
        new = (*new[: start + 1], *next(same, body), *new[end:])
    return new


def only_adds(old: Definition, new: Definition, macros: tuple[Macros, Macros]) -> bool:
    """Tell whether a type only got new members or values that leave the others where they are."""
    if "{" not in old.tokens or "{" not in new.tokens:
        return False
    tokens = _with_old_enums(old.tokens, new.tokens, macros)
    (before, *behind), (after, *others) = _members(old.tokens), _members(tokens)
    head = old.tokens[: old.tokens.index("{")]
    # Attributes can be in front of the body or behind it.
    if (head, behind) != (tokens[: tokens.index("{")], others):
        return False
    if "enum" in head:
        return before == after
    placed = [
        [member for member in members if declarations.has_place(member.split(" "))] for members in (before, after)
    ]
    is_same = placed[0] == placed[1] and _special(old.name, before) == _special(old.name, after)
    # Two branches of an #if can have the same member, so it matters how often each one is there.
    return is_same and not Counter(before) - Counter(after)


def difference(old: tuple[str, ...], new: tuple[str, ...]) -> str:
    """Show the parts that differ, with a few words around them. Several or long ones look like a diff."""
    if old == new:
        return ""
    if len(" ".join(old + new)) < SHORT:
        return f"{' '.join(old) or '(empty)'} -> {' '.join(new) or '(empty)'}"
    parts = []
    for group in SequenceMatcher(None, old, new, autojunk=len(new) > LONG).get_grouped_opcodes(CONTEXT):
        (_, i1, _, j1, _), (_, _, i2, _, j2) = group[0], group[-1]
        parts.append((" ".join(old[i1:i2]) or "(empty)", " ".join(new[j1:j2]) or "(empty)"))
    if len(parts) == 1 and len("".join(parts[0])) < SHORT:
        return " -> ".join(parts[0])
    return "".join(f"\n- {before}\n+ {after}" for before, after in parts)


def _describe(old: Definition, new: Definition) -> str:
    """Say what is different, around a definition and in it."""
    if old.kind != new.kind and {old.kind, new.kind} <= NOUNS.keys():
        return f"was {NOUNS[old.kind]} and is {NOUNS[new.kind]} now"
    lines = []
    for name, before, after in (
        ("namespace", old.namespace, new.namespace),
        ("#pragma pack", old.packing and f"({old.packing})", new.packing and f"({new.packing})"),
    ):
        if before != after:
            space = " " if name == "namespace" else ""
            lines.append(" -> ".join(f"{name}{space}{value}" if value else f"no {name}" for value in (before, after)))
    if words := difference(old.tokens, new.tokens):
        lines.append(words)
    return "\n".join(lines)


def _is_private(item: Definition) -> bool:
    """Tell whether programs cannot or should not use a name, unless something public consists of it."""
    if item.undone or not item.name.startswith("_"):
        return item.undone
    if item.kind == "macro" and SYSTEM.match(item.name):
        return bool(GUARD.search(item.name))
    return "(" not in item.name  # If a macro declares something, that has another name.


def _used_by_public(items: Iterable[Definition]) -> dict[str, str]:
    """Find the private names that public definitions use, and name one of these for each.

    GtkWidget is just another name for struct _GtkWidget, for example. And some headers define a
    macro, declare several functions with it, and undefine it again.
    """
    private: dict[str, list[Definition]] = defaultdict(list)
    # A macro can add the underscore, as in G_DECLARE_DERIVABLE_TYPE(Item, item, ...) for struct _ItemClass.
    aliases: dict[str, list[str]] = defaultdict(list)
    waiting = []
    for item in items:
        if _is_private(item):
            private[item.name].append(item)
            if item.kind == "type":
                aliases[CLASS.sub("", item.name[1:])].append(item.name)
        else:
            waiting.append((item, item.name))
    users = {}
    while waiting:
        item, user = waiting.pop()
        others = [name for word in item.tokens for name in aliases.get(word, [])] if "(" in item.name else []
        for word in (*item.tokens, *others):
            if word in private:
                users[word] = user
                waiting += [(definition, user) for definition in private.pop(word)]
    return users


# The name of a definition, its namespace, what #pragma pack says, and its words.
Key = tuple[str, str, str, str]


@dataclass(frozen=True)
class Entry:
    """A definition and what identifies it."""

    item: Definition
    header: str  # Its header, without the version of the package.
    exact: Key
    key: Key  # Without the version too.
    # The conditions around it, as they are and without the version, each with its state.
    conditions: list[tuple[str, str, str]]

    @property
    def place(self) -> tuple[str, str]:
        """Its name and its namespace."""
        return self.key[:2]

    @property
    def behind(self) -> list[str]:
        """The conditions around it, in words."""
        return [text for _, text, _ in self.conditions]

    @property
    def name(self) -> str:
        """What the report calls it. That can be a macro with many arguments, or a part that has no name."""
        name = self.item.name or self.item.text
        return name if len(name) <= SHORT else f"{name[: SHORT - 3]}..."

    def is_in(self, keys: AbstractSet[Key]) -> bool:
        """Tell whether the other version has it too. What looks like the old version there can be another number."""
        return self.key in keys or self.exact in keys

    def more_conditions(self, old: Entry, here: AbstractSet[str], there: AbstractSet[str]) -> list[Condition]:
        """List the conditions around it that were not around an old one, given the states that count for both."""
        known = {text for texts in old.conditions if texts[2] in there for text in texts[:2]}
        return [
            Condition(exact, state)
            for exact, text, state in self.conditions
            if state in here and not {exact, text} & known
        ]


def _entry(item: Definition, normalize: Callable[[str], str]) -> Entry:
    """Identify a definition."""
    words = NUMBER.sub(lambda match: match[0].lower(), normalize(item.text))
    return Entry(
        item,
        normalize(item.header),
        (item.name, item.namespace, item.packing, item.text),
        (normalize(item.name), normalize(item.namespace), item.packing, words),
        [(text, normalize(text), state) for text, state in item.conditions],
    )


def _keys(entries: Iterable[Entry], *, undone: bool = True) -> set[Key]:
    """List everything by which entries can be recognized, without macros that are undefined again if told so."""
    return {key for entry in entries if undone or not entry.item.undone for key in (entry.key, entry.exact)}


# Definitions by their header, with its path as it is and without the version, and by their name and namespace.
Places = dict[tuple[str, tuple[str, str]], list["Entry"]]


def _by_header(entries: Iterable[Entry]) -> Places:
    """Sort definitions by the places where they are."""
    result: Places = defaultdict(list)
    for entry in entries:
        for path in {entry.item.header, entry.header}:
            result[path, entry.place].append(entry)
    return result


@dataclass
class _Side:
    """What the headers of a package define."""

    everything: list[Entry] = field(default_factory=list)  # As long as some program can see it.
    default: list[Entry] = field(default_factory=list)  # What programs see that ask for nothing special.
    never: list[Entry] = field(default_factory=list)  # What no program here can see.
    names: set[str] = field(default_factory=set)  # All names in lines for the preprocessor.
    macros: Macros = field(default_factory=dict)  # Those that some program can see.
    words: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # All words in each of them.


def _read(texts: Mapping[str, str | None], normalize: Callable[[str], str]) -> _Side:
    """List what headers define."""

    def entries(header: Header) -> list[Entry]:
        return [_entry(item, normalize) for item in declarations.definitions(header)]

    side = _Side()
    files = preprocessor.rate(declarations.read(text, path) for path, text in texts.items() if text is not None)
    for file in files:
        side.never += entries(file.part(hidden=True))
        side.names |= {word for line in file.lines for word in line.words}
    for file in preprocessor.follow(file.part(hidden=False) for file in files):
        found, visible = entries(file), file.part(hidden=False)
        side.everything += found
        side.default += found if visible is file else entries(visible)
    side.macros = _macros(entry.item for entry in side.everything)
    for entry in side.everything:
        if entry.item.kind == "macro":
            side.words[entry.item.name].update(entry.item.tokens)
    return side


class _Comparison:
    """Compares definitions in the published headers of a package with those in the ones that take their place."""

    def __init__(
        self,
        packages: tuple[Package, Package],
        sides: tuple[_Side, _Side],
        is_compared: Callable[[str], bool],
        *,
        by_default: bool,
    ) -> None:
        """Look at what programs see by default, or at everything."""
        old, new = sides
        self.by_default = by_default
        self.packages = packages
        self.is_compared = is_compared
        self.before = old.default if by_default else old.everything
        self.declared = new.default if by_default else new.everything
        # A part of a type can be hidden, so programs may see a type in other words than those in the header.
        self.after = new.default if by_default else new.everything + new.default
        # What programs can define that were written before the new headers.
        self.names = old.names | COMMON
        self.macros = (old.macros, new.macros)
        self.words = (old.words, new.words)
        self.defined = [entry.item for entry in new.everything if entry.item.kind == "macro"]
        self.users = _used_by_public(entry.item for entry in self.before)
        self.published = {entry.place for entry in self.before}
        # For a macro that the old headers undefine again, the new ones can do that too.
        self.known = {undone: _keys(self.after, undone=undone) for undone in (True, False)}
        self.places = {entry.place for entry in self.after if not entry.item.undone}
        # What the old ones undefine again is new if the new ones do not do that.
        seen = self.before if by_default else old.everything + old.default
        published = {undone: _keys(seen, undone=undone) for undone in (True, False)}
        self.own, self.there, self.declared_there = map(_by_header, (seen, self.after, self.declared))
        self.looked: dict[tuple[str, tuple[str, str], bool], tuple[set[Key], list[Entry]]] = {}
        self.same: dict[Key, list[Entry]] = defaultdict(list)
        self.changed: dict[str, list[Entry]] = defaultdict(list)
        for entry in self.after:
            if entry.is_in(published[True]):
                self.same[entry.key].append(entry)
        for entry in self.declared:
            others = self.changed[entry.key[0]]
            if not entry.is_in(published[entry.item.undone]) and all(entry.key != other.key for other in others):
                others.append(entry)
        self.added: set[Change] = set()  # What is new in types that are otherwise the same.
        self.hidden: dict[Key, list[Entry]] = defaultdict(list)
        for entry in new.never + [entry for entry in new.everything if by_default and entry.item.hidden]:
            self.hidden[entry.key].append(entry)

    def run(self) -> set[Change]:
        """List what changed and what is new."""
        changes = {change for entry in self.before if (change := self._judge(entry))}
        names = {name for entry in self.before for name in (entry.key[0], entry.exact[0])}
        added = {
            entry.name
            for entry in self.declared
            if entry.item.name and not names & {entry.key[0], entry.exact[0]} and not _is_private(entry.item)
        }
        changes |= {Change("header-added", self.packages[0].name, "", name) for name in added}
        return changes | self.added | self._compare_linkage()

    def _compare_linkage(self) -> set[Change]:
        """Find functions that are no longer declared as C code. A library does not show that, only its users do."""
        functions = [entry for entry in self.declared if entry.item.linkage is not None]
        there = _by_header(functions)
        anywhere: dict[str, list[Entry]] = defaultdict(list)
        for entry in functions:
            anywhere[entry.key[0]].append(entry)
        changes = set()
        for old in self.before:
            words = _reach(old.item.linkage or (), self.words[0])
            if _is_private(old.item) or not _is_c(words):
                continue
            here = there.get((old.item.header, old.place)) or there.get((old.header, old.place))
            others = here or anywhere[old.key[0]]
            now = _reach({mark for other in others for mark in other.item.linkage or ()}, self.words[1])
            # A macro of another package that is new here can do the same.
            if others and not _is_c(now) and not any(map(declarations.MACRO.fullmatch, now - words)):
                changes.add(Change("linkage-lost", self.packages[0].name, "", old.name, old.item.header))
        return changes

    def _judge(self, old: Entry) -> Change | None:
        """Compare a published definition with the new headers."""
        item, package = old.item, self.packages[0].name
        user = self.users.get(item.name, "") if _is_private(item) else ""
        if _is_private(item) and not user:
            return None
        there, fresh = self._look_at(old)
        others = self._successors(old, fresh)
        # Two headers can define the same. So the one at the same place decides, unless it has nothing new to say.
        if old.is_in(there) or (not fresh and old.is_in(self.known[item.undone])):
            verdict = self._compare_variants(old, others)
        else:
            hidden = self.hidden.get(old.key, [])
            if any(not entry.more_conditions(old, {FALSE, OFF, UNKNOWN}, {UNKNOWN}) for entry in hidden):
                return None  # Programs could not see it before either, but nobody could compute that.
            is_there = old.place in self.places and not hidden
            if is_there and _is_new_version(item, [other.item for other in others], self.packages):
                return Change("version-macro", package, "", item.name)
            verdict = self._compare(old, others, hidden[0].item.hidden if hidden else "")
        if verdict is None:
            return None
        end, detail, same = verdict
        category = item.kind if item.kind in {"macro", "inline"} else "declaration"
        header = f"{item.header}, used by {user}" if user else item.header
        # Another version of the package has the same difference if this is the same. That does not depend on
        # how the report describes it.
        identity = str((item.header, old.key, same))
        return Change(f"{category}-{end}", package, "", old.name, f"{header}: {detail}".strip(": "), identity)

    def _look_at(self, old: Entry) -> tuple[set[Key], list[Entry]]:
        """Look for a name in the new version of the same header. Return what it is there, and what of that is new."""
        question = (old.item.header, old.place, old.item.undone)
        if question not in self.looked:
            found = []
            for places in (self.there, self.declared_there):
                entries = places.get((old.item.header, old.place)) or places.get((old.header, old.place), [])
                found.append([entry for entry in entries if old.item.undone or not entry.item.undone])
            own = {
                undone: _keys(self.own.get((old.item.header, old.place), []), undone=undone) for undone in (True, False)
            }
            fresh = [entry for entry in found[1] if not entry.is_in(own[entry.item.undone])]
            self.looked[question] = _keys(found[0]), fresh
        return self.looked[question]

    def _successors(self, old: Entry, fresh: list[Entry]) -> list[Entry]:
        """List what is new or changed and has the same name, if possible in the same header, best first.

        If something is behind the same conditions as the old one, only that takes its place.
        """
        others = [other for other in self.changed.get(old.key[0], []) if old.item.undone or not other.item.undone]
        others = [other for other in others if other.key != old.key]
        here = fresh or [other for other in others if other.place == old.place]
        found = here or [other for other in others if other.place not in self.published]
        found = [other for other in found if other.behind == old.behind] or found
        return sorted(found, key=lambda o: (o.item.kind != old.item.kind, o.item.header != old.item.header))

    def _is_compatible(self, old: Definition, new: Definition) -> bool:
        """Tell whether existing programs can use another definition of a type or a function like the old one."""
        if (old.kind, old.namespace, old.packing) != (new.kind, new.namespace, new.packing):
            return False
        if old.kind == "type":
            return only_adds(old, new, self.macros)
        return old.kind == "other" and _plain(old, self.words[0]) == _plain(new, self.words[1])

    def _compare(self, old: Entry, others: list[Entry], behind: str) -> tuple[str, str, object] | None:
        """Judge a definition that programs do not find in the same words any more.

        Return how its kind of change ends, the details, and what identifies the change apart from the old words.
        """
        item = old.item
        if not others:
            if behind:
                return "changed", f"now behind {behind}", "hidden"
            if old.is_in(self.known[True]):
                return "gone", "#undef follows it now", "undone"
            # Several conditions can lead to different variants.
            is_variant = old.place in self.places
            return ("changed", f"without the variant {item.text}", "variant") if is_variant else ("gone", "", "")
        # libabigail compares what a library exports, and does not mind other names of parameters.
        if item.kind == others[0].item.kind == "other" and self.is_compared(item.name):
            return None
        # The same header can have several variants for different programs. One without a body only announces a type.
        variants = [other.item for other in others if other.item.header == others[0].item.header]
        variants = [variant for variant in variants if ("{" in variant.tokens) == ("{" in item.tokens)] or variants
        new = next((variant for variant in variants if not self._is_compatible(item, variant)), None)
        if new is None:
            names = {name for variant in variants for name in enumerators(variant.tokens)} - enumerators(item.tokens)
            text = f"a new value in {old.name}"
            self.added |= {Change("header-added", self.packages[0].name, "", name, text) for name in names}
            return None
        detail = _describe(item, new)
        if behind:
            detail += _remark(f"the old one is behind {behind} now", detail)
        return "changed", detail, sorted(other.key for other in others)

    def _compare_variants(self, old: Entry, others: list[Entry]) -> tuple[str, str, object] | None:
        """Judge a definition that is still there, next to new ones with the same name.

        Some programs can get another one instead. That does not matter if they only do that by
        defining something that no old header knows.
        """
        if self.by_default and old.item.kind != "macro":
            macros = [other for other in others if other.item.kind == "macro" and other.item.text != old.item.name]
            if macros:
                return "changed", f"there is a macro with the same name now: {macros[0].item.text}", macros[0].key
        same = [entry for entry in self.same.get(old.key, []) if old.item.undone or not entry.item.undone]
        same = [entry for entry in same if entry.header == old.header] or same
        if not others and (text := _for_one_language(old, same)):
            return "changed", text, "language"
        if not all(self._affects(entry, old) for entry in same):
            others = self._in_front(old, same, others) if all(map(_is_default, same)) else []
        if not others or not same:
            return None
        verdict = self._compare(old, others, "")
        if verdict is None:
            return None
        end, detail, keys = verdict
        remark = "only for some programs"
        for entry, text in ((same[0], "the old one is only behind {} now"), (others[0], "only behind {}")):
            branch = "".join(condition.text for condition in _switches(entry, old)[-1:]).rpartition("#")[2]
            remark = text.format(f"#{branch}") if branch not in {"", "else"} else remark
        return end, detail + _remark(remark, detail), keys

    @functools.cached_property
    def reachable(self) -> set[str]:
        """List what these programs can define, and what the new headers define because of that, such as HAS_COLD here.

        #if __has_attribute(cold)
        #define HAS_COLD 1
        #endif
        """
        found = {*self.names}
        waiting = [macro for macro in self.defined if macro.name not in found]
        while more := {macro.name for macro in waiting if _can_be_true(found, macro.conditions)}:
            found |= more
            waiting = [macro for macro in waiting if macro.name not in found]
        return found

    def _affects(self, entry: Entry, old: Entry) -> bool:
        """Tell whether the new conditions around something make a difference for a program that was written before.

        Its own name is no switch: #ifndef only matters if such a program gets another variant first.
        """
        return any(_depends_on(self.reachable, condition, old.item.name) for condition in _switches(entry, old))

    def _in_front(self, old: Entry, same: list[Entry], others: list[Entry]) -> list[Entry]:
        """List the new variants of a macro that some of these programs get before they come to an old one.

        #ifdef __cplusplus
        #define DEMO_NULL nullptr
        #endif
        #ifndef DEMO_NULL
        #define DEMO_NULL 0
        #endif
        """
        # What only takes the place of another variant is for programs that did not get this one before either.
        known = [entry.behind for entry in self.own.get((old.item.header, old.place), [])]
        # Another header only matters if this one includes it. Then #ifndef has another value for some programs.
        is_included = any(entry.conditions != old.conditions for entry in same)
        return [
            other
            for other in others
            if (is_included or other.header == old.header)
            and other.behind not in known
            and _can_be_true(self.reachable, other.item.conditions)
        ]


def _depends_on(names: AbstractSet[str], condition: Condition, own: str = "") -> bool:
    """Tell whether programs can change the value of a condition with the options of the compiler or one of the names.

    If its value is known, what the compiler defines makes no difference, as in #if defined(__GNUC__) && defined(NEW).
    """
    found = set(NAME.findall(condition.text)) - WORDS - {own}
    of_compiler = condition.state == UNKNOWN and any(name.startswith("_") for name in found)
    return condition.state != FALSE and (of_compiler or not names.isdisjoint(found))


def _can_be_true(names: AbstractSet[str], conditions: Iterable[Condition]) -> bool:
    """Tell whether all conditions are true for a program that only knows these names, or can be."""
    return all(condition.state == ON or _depends_on(names, condition) for condition in conditions)


def _is_language(condition: Condition) -> bool:
    """Tell whether a condition only asks whether this is C or C++, or which version of C++."""
    return condition.state == UNKNOWN and set(NAME.findall(condition.text)) - WORDS == {"__cplusplus"}


def _for_one_language(old: Entry, same: list[Entry]) -> str:
    """Say what programs in C or in C++ lose of something that both had before."""
    if any(map(LANGUAGE.search, old.behind)):
        return ""
    texts = set()
    for entry in same:
        switches = [switch for switch in _switches(entry, old) if _is_language(switch)]
        around = [f"only behind {switch.text} now" for switch in switches if switch in entry.item.around]
        inside = [f"a part is only behind {switch.text} now" for switch in switches if switch in entry.item.inside]
        texts.add(next(iter(around + inside), ""))
    # If it is in several branches, each of the languages may get one.
    return texts.pop() if len(texts) == 1 else ""


def _is_default(entry: Entry) -> bool:
    """Tell whether this is only for programs that have no such macro yet, as behind #ifndef with its name."""
    return entry.item.kind == "macro" and entry.item.name in " ".join(entry.behind).split(" ")


def _switches(entry: Entry, old: Entry) -> list[Condition]:
    """List the conditions that decide which programs see something, and that were not there before."""
    return entry.more_conditions(old, {OFF, UNKNOWN, ON}, {FALSE, OFF, UNKNOWN, ON})


def _remark(text: str, detail: str) -> str:
    """Add something to the details, in the same line if they have only one."""
    return f"\n({text})" if "\n" in detail else f" ({text})"


def _reach(names: Iterable[str], macros: Mapping[str, AbstractSet[str]]) -> set[str]:
    """List what macros consist of, also through other macros. Those of other packages stay as they are."""
    seen: set[str] = set()
    waiting = [*names]
    while waiting:
        if (word := waiting.pop()) not in seen:
            seen.add(word)
            waiting += macros.get(word, ())
    return {word for word in seen if word not in macros}


def _plain(item: Definition, macros: Mapping[str, AbstractSet[str]]) -> tuple[str, ...]:
    """Leave out the macros in front of a function that only say how it is linked, such as DEMO_API."""
    names = {name for name in item.linkage or () if name in macros and _reach([name], macros) <= LINKING}
    start = item.tokens.index(item.name) if names else 0
    return (*(word for word in item.tokens[:start] if word not in names), *item.tokens[start:])


def _is_c(words: AbstractSet[str]) -> bool:
    """Tell whether one of these gives a function C linkage."""
    return '"C"' in words or any(map(LINKAGE.search, words))


def compare(
    packages: tuple[Package, Package],
    old: Mapping[str, str | None],
    new: Mapping[str, str | None],
    is_compared: Callable[[str], bool],
) -> set[Change]:
    """Compare the public headers of a package with those of the one that takes its place, given as texts by path.

    A link has no text. Programs lose it like any other header if its path disappears. Another check
    compares some exported functions and variables. It is only asked about those that changed.
    """
    normalizers = [normalizer(package) for package in packages]
    remaining = {normalizers[1](path) for path in new} | new.keys()
    lost = [path for path in old if path not in remaining and normalizers[0](path) not in remaining]
    changes = {Change("header-gone", packages[0].name, "", path) for path in lost}
    before, after = (_read(texts, normalize) for texts, normalize in zip((old, new), normalizers, strict=True))
    # What a program no longer sees by default is as good as gone, even if it is still there.
    by_default, everything = (
        _Comparison(packages, (before, after), is_compared, by_default=which).run() for which in (True, False)
    )
    return changes | {change for change in by_default if KINDS[change.kind].level != LISTED} | everything


def count(headers: Mapping[str, str | None]) -> str:
    """Tell how much there is to compare."""
    texts = {path: text for path, text in headers.items() if text is not None}
    files = preprocessor.rate(declarations.read(text, path) for path, text in texts.items())
    kinds = Counter(item.kind for file in files for item in declarations.definitions(file.part(hidden=False)))
    others = kinds["type"] + kinds["other"]
    parts = [counted(kinds["macro"], "macro"), counted(kinds["inline"], "inline function")]
    parts.append(counted(others, "other declaration"))
    if kinds["rest"]:
        parts.append(f"and the end of {counted(kinds['rest'], 'header')} only as a whole")
    return f"{counted(len(headers), 'header')} with {', '.join(parts)}"
