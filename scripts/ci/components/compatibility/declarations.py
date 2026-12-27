# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Read what C and C++ headers define.

This is a tokenizer and not a compiler. It splits a header into macros and declarations and
finds out what each of them is called.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator

TOKEN = re.compile(
    r"""
      (?P<skip> \\\r?\n | //[^\n]* | /\*.*?\*/ | [^\S\n]+ )     # A continued line, a comment or a space
    | (?:u8|[uUL])? R"(?P<mark>[^()\\\s]*)\( .*? \)(?P=mark)"   # A raw string
    | "(?:\\.|[^"\\\n])*" | '(?:\\.|[^'\\\n])*'
    | [A-Za-z_$][\w$]*
    | \.?\d(?:[eEpP][+-]|[\w.]|'\w)*
    | \n
    | <<=? | -> | :: | [-+*/%&|^=!<>]= | && | \|\| | \+\+ | -- | \.\.\. | \#\#
    | .
    """,
    re.VERBOSE | re.DOTALL,
)
WORD = re.compile(r"[A-Za-z_]\w*")
TYPE_WORDS = {"struct", "union", "enum", "class"}
# How a class says who can use what follows. Qt has its own words for that too.
ACCESS = {"public", "protected", "private", "signals", "Q_SIGNALS"}
# These have brackets like a function, but only say more about one.
SPECIFIERS = {"explicit", "noexcept", "requires", "throw", "_Alignas", "alignas", "_Atomic", "_BitInt"}
SPECIFIERS |= {"decltype", "typeof", "typeof_unqual"}
SPECIFIERS |= {f"__{name}{end}" for name in ("asm", "attribute", "declspec", "nonnull", "typeof") for end in ("", "__")}
# These have brackets too, and nothing in front of them.
STATEMENTS = {"asm", "static_assert", "_Static_assert"}
# These are only in front of a type.
QUALIFIERS = {
    "extern",
    "static",
    "inline",
    "constexpr",
    "virtual",
    "explicit",
    "friend",
    "typedef",
    "const",
    "volatile",
}
# These are no names.
KEYWORDS = {
    "void",
    "bool",
    "char",
    "short",
    "int",
    "long",
    "float",
    "double",
    "signed",
    "unsigned",
    "sizeof",
    "alignof",
}
RESERVED = KEYWORDS | QUALIFIERS | TYPE_WORDS
OPEN, CLOSE = set("([{"), set(")]}")
SPOKEN = {'"C"', '"C++"'}
LANGUAGES = [["extern", language] for language in SPOKEN]
# Macros are in capitals. One with arguments can stand alone in its line, without a semicolon, and
# declare something itself. Others start or end a part of the header, or only say more about the
# next declaration. That does not matter, unless it is about how something is stored.
MACRO = re.compile(r"[A-Z_][A-Z0-9_]*|(?:DECLARE|DEFINE)_\w+")
REGION = re.compile(r"(?:^|_)(?:[A-Z]*BEGIN|START|ENTER|(?:[A-Z]*PROTO)?END|STOP|EXIT|PUSH|POP)(?:_|$)")
REGION_END = re.compile(r"(?:^|_)(?:(?:[A-Z]*PROTO)?END|STOP|EXIT|POP)(?:_|$)")
ANNOTATION = re.compile(r"(?:^|_)(?:PRAGMA|WARNING|ATTR|ATTRIBUTE|AVAILABLE|DEPRECATED)(?:_|$)")
STORAGE = re.compile(r"PACK|ALIGN")
# How a header asks whether it is read as C.
ONLY_C = re.compile(
    r"#(?:ifndef __cplusplus|if ! (?:defined )?(?:\( )?(?:defined )?__cplusplus(?: \))?)$"
    r"|#(?:ifdef __cplusplus|if (?:defined )?(?:\( )?__cplusplus(?: \))?) #else$"
)
# A pointer to a function, and its name. A macro can say how to call it, as in (WINAPI *name)(int).
# The parameters of a function look the same, except for what follows them.
POINTER = re.compile(r"\( (?:[A-Z_][A-Z0-9_]* )*(?:\w+ :: )*(?:\* )+(\w+)")
WHOLE_POINTER = re.compile(r"\( (?:\w+ )*(?:\w+ :: )*(?:\* )+(\w+) \) [(\[]")
# The name of a new type can be in brackets without an asterisk too, or a macro has that, as in (APIENTRYP name)(int).
ENCLOSED = re.compile(r"\( (?:[A-Z_][A-Z0-9_]* )*(\w+) \) [(\[]")
# A function that returns a pointer to another one, as in int (*get(void))(int), or a reference to an array. The name of
# a pointer can be in a macro, as in int (*PRIVATE(get))(int).
RETURNS_POINTER = re.compile(r"\( (?:(?:\*|&&?) )+(?![A-Z_][A-Z0-9_]* )\w+ \(")
# In what is outside of brackets: what can only follow the parameters of a function, a macro with arguments, and a
# member that has such a one as its type, as in TAILQ_ENTRY(item) next.
FUNCTION_END = re.compile(
    r"\) (?:(?:const|volatile|[A-Z_][A-Z0-9_]*) )*"
    r"(?:(?:const|volatile)$|(?:final|noexcept|override|requires|&&?)(?: |$))"
)
MACRO_TYPE = re.compile(
    r"(?:(?:const|mutable|volatile|_?[Aa]lignas \( \)|[A-Z_][A-Z0-9_]*(?: \( \))?) )*[A-Z_][A-Z0-9_]* \( \) (?:\* )*\w+"
    r"(?: \[ \])*(?: (?:[A-Z_][A-Z0-9_]*|__\w+) \( \))*"
)
# A pointer to a function that a macro declares, as in int CALLBACK(get)(int) or int DEFINE_GET((*get)).
NAMED_POINTER = re.compile(r"(?<!\S)[A-Z_][A-Z0-9_]* \( [a-z_]\w* \) \(|\( \( \* \w+ \) \)$")
# How many words around a name say what it is. Some declarations are lists with thousands of names.
NEAR = 20


# What is known about a condition. By default, the first two are false, and the last one is true.
# Only for the first one, nothing that a program defines makes a difference.
FALSE, OFF, UNKNOWN, ON = "false", "off", "unknown", "on"


class Condition(NamedTuple):
    """A condition that decides whether a program sees a part of a header."""

    text: str  # All branches of the #if up to the one with this part.
    state: str


Conditions = tuple[Condition, ...]


@dataclass(frozen=True)
class Definition:
    """One macro or declaration."""

    kind: str  # macro, inline, type, other, or the rest of a header that could not be split up
    name: str
    tokens: tuple[str, ...]
    header: str
    namespace: str = ""
    packing: str = ""  # What #pragma pack says about a type.
    hidden: str = ""  # Why programs do not see it by default, or a part of it, if so.
    conditions: Conditions = ()  # Those around and in it, unless they are true for every program.
    around: Conditions = ()  # Those that are around all of it.
    inside: Conditions = ()  # Those that are only around a part of its body.
    undone: bool = False  # Whether it is a macro that the same header undefines again.
    # What can say that a function is written in C: a language, macros around it, and what is in front of its name.
    # Everything that is no function for C++ programs has none.
    linkage: tuple[str, ...] | None = None

    @property
    def text(self) -> str:
        """The definition without comments and formatting."""
        return " ".join(self.tokens)

    @property
    def classes(self) -> set[str]:
        """The names of the classes that this defines, also inside of others. A macro in front of a name counts too."""
        heads = re.findall(r"\b(?:class|struct|union) ([^;{}]*?)(?: : [^;{}]*)?\{", self.text)
        return {word for head in heads for word in WORD.findall(head)}

    @property
    def parameters(self) -> set[str]:
        """The names of the parameters, if this is a macro that has some."""
        return set(re.findall(r"\w+", "".join(word for word in self.tokens[:1] if word[:1] == "(")))

    def handed(self) -> dict[str, set[str]]:
        """List the macros that get words here, each with these words.

        In a macro or a function, one that is in other places too can be a variable, so it does not count.
        """
        result: dict[str, set[str]] = defaultdict(set)
        inside: dict[str, set[str]] = defaultdict(set)
        elsewhere: set[str] = set()
        # The name of a type or a function can be in capitals too, and so can the parameters of a macro.
        others = {self.name, *self.parameters}
        # For each open bracket: the macro in front of it, a brace if this is the body of a function, or nothing.
        opened = ["{"] if self.kind in {"macro", "inline"} else []
        for index, word in enumerate(self.tokens):
            before = self.tokens[index - 1] if index else ""
            if word in OPEN:
                is_macro = word == "(" and MACRO.fullmatch(before) and before not in others
                # It can also be the type of a pointer to a function.
                is_macro = is_macro and not POINTER.match(" ".join(self.tokens[index : index + NEAR]))
                is_body = word == "{" and before in {")", "const", "noexcept", "override"}
                opened.append(before if is_macro else "{" if is_body else "")
            elif word in CLOSE:
                opened = opened[:-1]
            elif WORD.fullmatch(word) and word not in RESERVED:
                macros = {macro for macro in opened if macro not in {"", "{"}}
                # The name of a namespace or class cannot be a part of another name.
                for macro in macros if self.tokens[index + 1 : index + 2] != ("::",) else ():
                    (inside if "{" in opened else result)[macro].add(word)
                elsewhere |= {word} - {self.name} if not macros else set()
        for macro, words in inside.items():
            result[macro] |= words - elsewhere
        return result


@dataclass(frozen=True)
class Line:
    """A line for the preprocessor, and what is known about it and about what follows."""

    position: int  # How many words of the code are in front of it.
    words: list[str]
    hidden: str = ""  # Why programs do not see what follows by default, if so.
    conditions: Conditions = ()  # Those around it, unless they are true for every program.
    undone: bool = False  # Whether it defines a macro that the same header undefines again.


@dataclass(frozen=True)
class Header:
    """The words of a header."""

    path: str
    lines: list[Line]  # Those for the preprocessor.
    code: list[str]

    def part(self, *, hidden: bool) -> Header:
        """Take only what is hidden, or only what is not."""
        if not any(line.hidden for line in self.lines):
            return Header(self.path, [], []) if hidden else self
        code = [] if hidden else self.code[: self.lines[0].position]
        lines = []
        ends = [line.position for line in self.lines[1:]] + [len(self.code)]
        for line, end in zip(self.lines, ends, strict=True):
            word = "".join(line.words[:1])
            if bool(line.hidden) == hidden:
                lines.append(replace(line, position=len(code)))
                code += self.code[line.position : end]
            elif word.startswith(("if", "el", "end")):
                # The start and the end of an #if belong together. A branch that is not here only leaves
                # its condition, because the next one has to start from the same point as the first.
                words = line.words if word.startswith(("if", "end")) else []
                lines.append(replace(line, position=len(code), words=words, hidden=""))
        return Header(self.path, lines, code)


def _without_semicolon(words: list[str]) -> list[str]:
    """Leave out the semicolon behind a macro with arguments. For programs, it makes no difference."""
    # With another word in front, it can be a function and its type, as in BOOL FOO(INT).
    if words[1:2] == ["("] and words[-1] == ";" and MACRO.fullmatch(words[0]):
        arguments = [word for _, word in _outside(words[1:-1])]
        return words[:-1] if arguments == ["(", ")"] else words
    return words


def _lone_macro(words: list[str]) -> list[str]:
    """Return a macro with its arguments, without bare ones in front, if it does not belong to the next declaration."""
    words = _without_semicolon(words)
    names = []
    for index, word in _outside(words):
        if word not in {"(", ")"}:
            if not MACRO.fullmatch(word) or STORAGE.search(word):
                return []  # Most declarations end this quickly, and some are very long.
            names.append((index, word))
    if not names or names[0][0]:
        return []
    index, name = next((entry for entry in names if words[entry[0] + 1 : entry[0] + 2] == ["("]), names[-1])
    return words[index:] if words[-1] == ")" or REGION.search(name) or ANNOTATION.search(name) else []


def _declares_nothing(macro: list[str], *, is_statement: bool) -> bool:
    """Tell whether this is only an annotation, or the start or end of something that it does not name."""
    arguments = macro[2:-1]
    # Some declare something, as in DEPRECATED("Do not use it", int get(void)); or ATTRIBUTE_DEF(name, int). An
    # annotation has no semicolon, and only numbers and texts behind a comma.
    others = [arguments[index + 1] for index, word in _outside(arguments[:-1]) if word == ","]
    is_annotation = ANNOTATION.search(macro[0]) and not is_statement and not any(map(WORD.fullmatch, others))
    return bool(is_annotation or (REGION.search(macro[0]) and not arguments))


def _starts_with_name(words: list[str]) -> bool:
    """Tell whether these are the first words of a function without a type. Then a macro in front of it is its type."""
    name, *rest = [word for word in words if word != "*"] or [""]
    is_name = WORD.fullmatch(name) and not MACRO.fullmatch(name) and name not in SPECIFIERS | STATEMENTS
    # There can be a macro for the parameters, as in get PARAMS((int a)).
    has_parameters = rest[:1] == ["("] or (MACRO.fullmatch("".join(rest[:1])) and rest[1:3] == ["(", "("])
    return bool(is_name and has_parameters)


def read(text: str, path: str) -> Header:
    """Separate the lines for the preprocessor from the rest."""
    lines: list[Line] = []
    code: list[str] = []
    target, line_start, end, first = code, True, 0, 0
    for match in TOKEN.finditer(text):
        word = match[0]
        if match["skip"]:
            continue
        if word == "\n":
            line = code[first:]
            if target is code and _lone_macro(line):
                code.append("")  # The next declaration probably starts behind this line.
            # The arguments of a macro can go on in the next line.
            first = first if line.count("(") > line.count(")") else len(code)
            target, line_start = code, True
            continue
        if line_start and word == "#":
            lines.append(Line(len(code), []))
            target = lines[-1].words
        else:
            # Only a bracket right behind the name of a macro starts its parameters. An empty word marks that.
            if word == "(" and target is not code and target[:-1] == ["define"] and match.start() == end:
                target.append("")
            if word == "{" and target is code and code[-1:] == [""] and first == len(code):
                code.pop()  # The macro was the start of a function.
            target.append(word)
        line_start, end = False, match.end()
    return Header(path, lines, code)


def _outside(tokens: list[str]) -> Iterator[tuple[int, str]]:
    """Go through the tokens that are not in brackets, with their positions."""
    depth = 0
    for index, word in enumerate(tokens):
        depth -= word in CLOSE
        if depth == 0:
            yield index, word
        depth += word in OPEN


def _without_arguments(words: list[str]) -> list[str]:
    """Leave out the arguments of templates. They can contain brackets, as in function<void(int)>."""
    result: list[str] = []
    opened: list[str] = []
    for before, word in pairwise(["", *words]):
        if word in OPEN or (word == "<" and before != "operator"):
            opened.append(word)
        if "<" not in opened:
            result.append(word)
        if word in CLOSE:
            while opened and opened.pop() == "<":
                pass
        elif word == ">" and opened[-1:] == ["<"]:
            opened.pop()
    return result if "<" not in opened else words


def _value(words: list[str]) -> int | None:
    """Return where the value of a declaration starts, if it has one. Those of parameters are in brackets."""
    return next((index for index, word in _outside(words) if word == "=" and words[index - 1] != "operator"), None)


def _labels(words: list[str]) -> list[int]:
    """List where labels end. One can have macros around it, as in Q_OBJECT public Q_SLOTS: void run()."""
    return [index for index, word in _outside(words) if word == ":" and ACCESS & set(words[max(0, index - 2) : index])]


def ends_member(words: list[str]) -> bool:
    """Tell whether the brace at the end of a part of a class ends a function, or a requirement in front of its body.

    It does not if a constructor has it for the value of a member, as in item(int a) : a_{a}, b_(a) {}.
    """
    start = max((index for index, word in _outside(words) if word == "{"), default=0)
    colons = [index for index, word in _outside(words[:start]) if word == ":"]
    is_value = (WORD.fullmatch(words[start - 1]) or words[start - 1] == ">") and colons != _labels(words[:start])
    has_parameters = "(" in [word for _, word in _outside(words[:start])]
    return words[0] == "{" or (has_parameters and not is_value)


def has_place(member: list[str]) -> bool:
    """Tell whether every object of a class contains this member: data, or a virtual function in a table."""
    member = member[: _value(member)]
    words = _without_arguments(_head(member))
    if "virtual" in words:
        return "override" not in words
    if "operator" in words or {"static", "using", "typedef", "friend"} & set(words):
        return False
    start = max(_labels(words), default=-1) + 1
    if words[start : start + 1] == ["template"]:
        return False
    # Behind the name, there can be the width of a bit field, another name, or the type of a function.
    ends = {":", ",", "->"}
    end = next((index for index, word in _outside(words) if word in ends and index >= start), len(words))
    kinds = [index for index, word in enumerate(words) if word in TYPE_WORDS]
    if kinds and (member[-1] == "}" if "{" in member else end == kinds[-1] + 2):
        # This only defines or announces a type. Without a name, its members belong to the class.
        return "enum" not in words and words[-1] in TYPE_WORDS
    words = words[start:end]
    if candidates := _candidates(words):
        return _has_macros(words, candidates)
    return bool(words) and not RETURNS_POINTER.search(" ".join(words))


def _has_macros(words: list[str], candidates: list[_Candidate]) -> bool:
    """Tell whether what looks like the parameters of a function belongs to macros."""
    outside = _without_annotations(words)
    text = " ".join(outside)
    if FUNCTION_END.search(text):
        return False
    # In front of the member, as in ALIGNED(8) int level, or behind it, as in int level COUNTED_BY(size).
    behind = outside[len(outside) - outside[::-1].index(")") :] if ")" in outside else outside
    if (
        text.endswith("]")
        or _is_data(behind)
        or any(_is_macro(e.name) and _name_of_other(e.before) for e in candidates)
    ):
        return True
    # Its type, as in TAILQ_ENTRY(item) next, or around its name, as in int PRIVATE(level) or int CALLBACK(get)(int).
    return bool(MACRO_TYPE.fullmatch(text) or NAMED_POINTER.search(" ".join(words))) or any(
        _is_macro(e.name) and e.after[1:2] in ([")"], ["["]) and _is_data([*e.before, e.after[0]]) for e in candidates
    )


def _without_annotations(words: list[str]) -> list[str]:
    """List the words outside of brackets, without macros and attributes whose arguments cannot be parameters."""
    result: list[str] = []
    is_annotation = False
    for index, word in _outside(words):
        result.append(word)
        if word in OPEN:
            inside = " ".join(words[index : index + 3])
            is_annotation = bool(re.match(r"\( [\d\"(]|\[ \[", inside))
        elif word in CLOSE and is_annotation:
            del result[-3 if word == ")" else -2 :]
    return result


def _is_macro(name: str) -> bool:
    """Tell whether a name with brackets behind it is probably not the name of a function."""
    return bool(MACRO.fullmatch(name)) or name[:2] == "__"


def _is_data(words: list[str]) -> bool:
    """Tell whether these words end with a type and a name."""
    kind, name = ["", "", *words][-2:]
    is_type = WORD.fullmatch(kind) and kind != "void" and kind not in QUALIFIERS | TYPE_WORDS
    return bool(is_type or kind in {"*", "&"}) and _is_type(name) and name not in KEYWORDS


def _name_before(tokens: list[str], index: int) -> str:
    """Return the name in front of a bracket. It can have template arguments, as in get<int>()."""
    depth = 0
    for position in range(index - 1, -1, -1):
        word = tokens[position]
        depth += (word == ">") - (word == "<")
        if depth == 0 and word != "<":
            return word if WORD.fullmatch(word) else ""
    return ""


def _inside(words: list[str]) -> str:
    """Return the name of a function that a macro declares, as in OLD(int get(void)) or API(int, get, (void))."""

    def is_name(word: str) -> bool:
        return _is_type(word) and word not in SPECIFIERS | KEYWORDS

    for index in (index for index, word in enumerate(words[3:], 3) if word == "("):
        before, name = words[index - 2 : index]
        if is_name(name) and (WORD.fullmatch(before) or before in {"*", "&"}):
            return name
        # Some have the type first, and some the name.
        arguments = " ".join(words[max(2, index - NEAR) : index - 1]).split(" , ") if name == "," else []
        names = [argument for argument in arguments[-2:] if is_name(argument)]
        if len(arguments) > 1 and names:
            return names[-1]
    return ""


def _is_type(word: str) -> bool:
    """Tell whether a word can be a type in front of a name. Macros and internal names can be anything."""
    is_word = WORD.fullmatch(word) and not MACRO.fullmatch(word) and word[:2] != "__"
    return bool(is_word) and word not in QUALIFIERS | TYPE_WORDS


def _name_of_other(before: list[str]) -> str:
    """Return the name in front of an attribute, as in int level __aligned(8), or nothing if there is only a type."""
    if before[-1:] == ["]"] and "[" in before:
        return "".join(before[: before.index("[")][-1:])
    kind, name = ["", "", *before][-2:]
    is_name = _is_type(name) and name not in KEYWORDS
    return name if is_name and (kind in {"*", "&", ">", "}"} or _is_type(kind)) else ""


def _function(head: list[str], *, has_body: bool = False) -> str:
    """Return the name of a function, or nothing if this declares something else."""
    if "operator" in head:
        start = head.index("operator")
        end = start + 3 if head[start + 1 : start + 3] == ["(", ")"] else start
        # Something like [[nodiscard]] can follow the sign.
        return "".join(head[start : head.index("(", end)]).split("[[")[0] if "(" in head[end:] else ""
    head = _without_arguments(head)
    head = head[: _value(head)]
    candidates = _candidates(head)
    usual = [entry for entry in candidates if entry.name != entry.name.upper() and entry.name[:2] != "__"]
    # Macros can surround the name, as in OLD(3.7) API(int) get(void) nonnull(1). The arguments of some cannot be
    # parameters, and the name is the first one behind a type, if there is any.
    usual = [entry for entry in usual if not re.match(r"[\d\"(]", "".join(entry.after))] or usual
    if usual:
        ends = {"*", "&", ">", "::"}
        with_type = (name for name, before, _ in usual if before and (before[-1] in ends or _is_type(before[-1])))
        return next(with_type, usual[-1].name)
    others = filter(None, (_name_of_other(entry.before) for entry in candidates))
    return next(others, "") or (_unusual_function(head, candidates[0], has_body=has_body) if candidates else "")


def _unusual_function(head: list[str], candidate: _Candidate, *, has_body: bool) -> str:
    """Return the name of a function that looks like a macro or an internal one."""
    name, _, after = candidate
    if name != name.upper():
        return name
    # The macro can surround the whole function, as in __NTH(atof(...)).
    inside = after[0] if after[1:2] == ["("] and WORD.fullmatch(after[0]) else _inside(head)
    # A function has a type in front of it, or a body. What follows a macro can be the name of something else.
    ends = head[-2:] if head[-1:] == [";"] else head[-1:]
    is_function = has_body or head[0] != name if ends[:1] == [")"] else has_body and not TYPE_WORDS & set(head)
    return inside or (name if is_function else "")


class _Candidate(NamedTuple):
    """A word with brackets behind it."""

    name: str
    before: list[str]  # The words in front of it, if they are near.
    after: list[str]  # The first words in the brackets.


def _candidates(head: list[str]) -> list[_Candidate]:
    """List what can be the name of a function. A pointer or reference to a function is none."""
    candidates: list[_Candidate] = []
    for index, word in _outside(head):
        if word == ":" and candidates:
            break  # What follows initializes the members of a new object.
        if word == "(":
            after = head[index + 1 : index + 4]
            if "".join(after[:1]) in {"*", "&", "&&"} or WHOLE_POINTER.match(" ".join(head[index : index + NEAR])):
                return []
            # Brackets around the name keep it from being replaced by a macro.
            is_enclosed = after[1:] == [")", "("]
            name = after[0] if is_enclosed else _name_before(head, index)
            before = head[max(0, index - NEAR) : index - (not is_enclosed)]
            # Some headers have a macro for the parameters, as in int get PARAMS((void)).
            if after[:1] == ["("] and MACRO.fullmatch(name) and WORD.fullmatch("".join(before[-1:])):
                name, before = before[-1], before[:-1]
            if name and name not in SPECIFIERS:
                candidates.append(_Candidate(name, before, after))
    return candidates


def _head(item: list[str]) -> list[str]:
    """Return the part of a declaration before its body."""
    return item[: next((index for index, word in _outside(item) if word == "{"), len(item))]


def _without_bodies(item: list[str]) -> list[str]:
    """Leave out everything between braces."""
    result: list[str] = []
    depth = 0
    for word in item:
        depth -= word == "}"
        if depth == 0:
            result.append(word)
        depth += word == "{"
    return result


def _namespace(head: list[str]) -> str:
    """Return the name of a namespace, or nothing if programs do not have to write it."""
    text = " ".join(word for _, word in _outside(head))
    name = re.match(r"namespace (?:\w+ \( \) |\[ \] )*(\w+(?: :: (?!inline )\w+)*)", text)
    return name[1].replace(" ", "") if name else ""


def _packings(lines: list[Line]) -> list[str]:
    """Follow #pragma pack. Return what is set after each line."""
    current, result = "", []
    earlier: list[str] = []
    for line in lines:
        if line.words[:3] == ["pragma", "pack", "("]:
            arguments = [word for word in line.words[3:] if word not in {",", ")"}]
            if "push" in arguments:
                earlier.append(current)
            elif "pop" in arguments and earlier:
                current = earlier.pop()
            elif not arguments:
                current = ""
            current = next((word for word in arguments if word.isdigit()), current)
        result.append(current)
    return result


class _Splitter:
    """Splits code into declarations. It looks into namespaces and extern "C" blocks.

    Every branch of an #if goes on from the same point. Otherwise, two branches that open the
    same block would count twice, and swallow everything behind them.
    """

    def __init__(self) -> None:
        """Start outside of everything."""
        self.item: list[str] = []
        self.place: tuple[int, list[str]] = (0, [])  # Where the item starts, and the blocks around it.
        self.depth = 0
        # The blocks around the current word: the name of a namespace, nothing if that is inline, or a language.
        self.blocks: list[str] = []
        # The macros that started something and did not end it yet.
        self.regions: list[str] = []
        # At each open #if: the item, how much of it was there, its place, its depth, and the blocks. And then the
        # blocks at the end of each branch.
        self.states: list[tuple[list[str], int, tuple[int, list[str]], int, list[str], list[list[str]]]] = []

    def go_to(self, line: list[str]) -> None:
        """Follow a line for the preprocessor."""
        word = "".join(line[:1])
        if word.startswith("if"):
            self.states.append((self.item, len(self.item), self.place, self.depth, self.blocks, []))
        elif word.startswith("el") and self.states:
            item, length, self.place, self.depth, blocks, ends = self.states[-1]
            ends.append(self.blocks)
            self.blocks = blocks
            # If the branch before did not end the item, this one can go on in it. So both are compared.
            self.item = item if item is self.item else item[:length]
        elif word == "endif" and self.states:
            *_, blocks, ends = self.states.pop()
            # Often only the branch for C++ starts or ends a block.
            self.blocks = next((end for end in (self.blocks, *ends) if end != blocks), blocks)

    def add(self, position: int, word: str) -> bool:
        """Add a word. Return whether it completes a declaration."""
        if not word:
            return self.depth == 0 and bool(_lone_macro(self.item))
        if self.depth == 0 and word == "}":
            # This ends a block. What is left in front of it has no end of its own.
            self.blocks = self.blocks[:-1]
            return bool(self.item)
        if self.depth == 0 and word == "{" and (self.item[-2:] in LANGUAGES or "namespace" in self.item[:2]):
            self.blocks = [*self.blocks, self.item[-1] if self.item[-2:] in LANGUAGES else _namespace(self.item)]
            self.item = []
            return False
        if not self.item:
            self.place = position, self.blocks
        self.item.append(word)
        self.depth = max(0, self.depth + (word in OPEN) - (word in CLOSE))
        # The body of a function ends it. A type or a value goes on until the semicolon.
        return self.depth == 0 and (word == ";" or (word == "}" and self._ends_function()))

    def _ends_function(self) -> bool:
        """Tell whether a brace is the end of a function."""
        head = _without_arguments(_head(self.item))
        outside = {word for _, word in _outside(head)}
        if "(" not in outside or "typedef" in outside or _value(head) is not None:
            return False
        # A constructor can have other braces before its body, as in item(int a) : a_{a}, b_(a) {}.
        start = max((index for index, word in _outside(self.item) if word == "{"), default=0)
        is_member = WORD.fullmatch(self.item[start - 1]) or self.item[start - 1] == ">"
        return not is_member or ":" not in outside

    def take(self) -> tuple[int, list[str], list[str]]:
        """Return the declaration, with its position and the blocks around it, and start with the next one."""
        item, self.item = self.item, []
        return *self.place, item


class Item(NamedTuple):
    """The words of a declaration, and where they are."""

    start: int
    end: int
    namespace: str
    language: str  # What the innermost extern block names, in quotes.
    regions: list[str]  # The macros that started something and did not end it yet.
    words: list[str]
    is_complete: bool  # Whether its brackets add up.


def _items(header: Header) -> Iterator[Item]:
    """List the declarations."""
    splitter = _Splitter()
    lines = deque(header.lines)

    def complete(position: int) -> Iterator[Item]:
        is_complete = splitter.depth == 0
        start, blocks, words = splitter.take()
        macro = _lone_macro(words)
        namespace = "::".join(name for name in blocks if WORD.match(name))
        language = "".join([name for name in blocks if name[:1] == '"'][-1:])
        regions = splitter.regions
        if macro and REGION.search(macro[0]):
            splitter.regions = splitter.regions[:-1] if REGION_END.search(macro[0]) else [*splitter.regions, macro[0]]
        if words != [";"] and not (macro and _declares_nothing(macro, is_statement=words[-1] == ";")):
            for part in [macro or words] if macro or not is_complete else _separate(words):
                yield Item(start, position, namespace, language, regions, part, is_complete)

    for position, word in enumerate(header.code):
        while lines and lines[0].position <= position:
            splitter.go_to(lines.popleft().words)
        if not word and _starts_with_name(header.code[position + 1 : position + 6]):
            continue
        if splitter.add(position, word):
            yield from complete(position)
    if splitter.item:
        yield from complete(len(header.code))


def _type_names(head: list[str]) -> list[str]:
    """List the words up to the name of a type, without its template arguments and what it is derived from."""
    names: list[str] = []
    depth = 0
    for word in head:
        if depth == 0 and word in {":", ";"}:
            break
        depth += word == "<"
        if depth == 0 and word != "final" and WORD.fullmatch(word):
            names.append(word)
        depth -= word == ">"
    return names


def _last_name(words: list[str]) -> str:
    """Return the last name, unless that is an internal one behind another."""
    index = max((index for index, word in enumerate(words) if WORD.fullmatch(word)), default=None)
    if index is None:
        return ""
    return (_name_of_other(words[:index]) if words[index][:2] == "__" else "") or words[index]


def _variable(item: list[str]) -> str:
    """Return the name of what is not a type or a function."""
    if pointer := POINTER.search(" ".join(_head(item))):
        return pointer[1]
    end = next((index for index, word in _outside(item) if word in {"=", "["}), 0)
    if name := _name_before(item, end):
        return name
    # An attribute in capitals can come last.
    words = [word for word in _without_bodies(item) if WORD.fullmatch(word)]
    return _last_name([word for word in words if word != word.upper()] or words)


def _without_template(item: list[str]) -> list[str]:
    """Leave out the template parameters in front of a declaration."""
    depth = 0
    for index, word in _outside(item if item[:1] == ["template"] else []):
        depth += (word == "<") - (word == ">")
        if depth == 0 and word == ">":
            return _without_template(item[index + 1 :])
    return item


def _without_attributes(item: list[str]) -> list[str]:
    """Leave out what is between the word for a type and its name, as in struct ALIGNED(16) item."""
    result = list(item)
    for index in reversed(range(len(_head(item)))):
        while result[index] in TYPE_WORDS and result[index + 2 : index + 3] == ["("]:
            rest = result[index + 1 :]
            end = next((place for place, word in _outside(rest) if place > 1 and word == ")"), len(rest))
            if not WORD.fullmatch("".join(rest[end + 1 : end + 2])):
                break
            del result[index + 1 : index + end + 2]
    return result


def _is_variable(item: list[str]) -> bool:
    """Tell whether something has a type such as struct item, and is not the type itself."""
    words = _without_arguments(_head(item))
    outside = {word for _, word in _outside(words)}
    has_storage = "{" not in item and "template" not in outside and bool({"extern", "static"} & outside)
    return _value(words) is not None or "*" in outside or has_storage


def _separate(words: list[str]) -> list[list[str]]:
    """Split a list such as int a, *b(void); or A = 1, B = 2 into declarations of their own."""
    commas = [index for index, word in _outside(words) if word == ","]
    end = [";"] if words[-1] == ";" else []
    parts = [words[start + 1 : stop] for start, stop in pairwise([-1, *commas, len(words) - len(end)])]
    is_list = commas and not {"{", "<"} & set(words) and (end or all("=" in part for part in parts if part))
    if not is_list:
        return [words]
    first, *others = parts
    _, name = _describe(first)
    # The type of all of them is in front of the first name and its asterisks.
    start = max((index for index, word in _outside(first) if word == name), default=0)
    kind = first[: next((index for index, word in enumerate(first[:start]) if word in {"*", "&"}), start)]
    return [[*first, *end], *([*kind, *part, *end] for part in others if part)]


def _describe(tokens: list[str]) -> tuple[str, str]:
    """Find out what a declaration declares. Return its kind and its name."""
    if _lone_macro(tokens):
        return "other", _inside(tokens) or f"{tokens[0]}{_arguments(tokens[1:])}"
    item = _without_attributes(_without_template(tokens))
    head = _head(item)
    outside = [word for _, word in _outside(head)]
    words = [word for word in item if WORD.fullmatch(word)]
    if "typedef" in outside:
        # The new name is the last word, unless it is a function or a pointer to something. If there are several,
        # the others are usually pointers to the first.
        rest = _without_arguments(_without_bodies(item))
        rest = rest[: next((index for index, word in _outside(rest) if word == ","), len(rest))]
        text = " ".join(rest)
        enclosed = WHOLE_POINTER.search(text) or ENCLOSED.search(text)
        return "type", enclosed[1] if enclosed else _function(rest) or _last_name(rest)
    has_body = len(head) < len(item)
    if name := _function(head, has_body=has_body):
        return "inline" if has_body else "other", name
    if TYPE_WORDS & set(outside) and not POINTER.search(" ".join(head)) and not _is_variable(item):
        # A type without a name goes by its first member.
        names = [*reversed(_type_names(outside)), *words]
        return "type", next((word for word in names if word not in TYPE_WORDS), "")
    return "other", _variable(item)


def _arguments(words: list[str]) -> str:
    """Write the arguments of a macro in the usual way."""
    return " ".join(words).replace("( ", "(").replace(" )", ")").replace(" ,", ",")


def _with_linkage(item: Item, name: str) -> tuple[list[str], tuple[str, ...] | None]:
    """Return the words of a function without extern, which makes no difference, and what can say that it is C code."""
    words = item.words
    # A macro can declare a function too, as in DEMO_EXPORT(int, get, (void)).
    if name not in words or not (_lone_macro(words) or any(entry.name == name for entry in _candidates(_head(words)))):
        return words, None
    start = words.index(name)
    front = words[:start]
    language = next((word for word in front if word in SPOKEN), item.language)
    if "inline" not in front:
        # Two branches of an #if can both have it.
        front = [word for word in front if word != "extern" and word not in SPOKEN]
    macros = [word for word in front if WORD.fullmatch(word) and word not in RESERVED]
    marks = [] if language == '"C++"' else filter(None, [language, *item.regions, *macros])
    return [*front, *words[start:]], tuple(dict.fromkeys(marks))


def _macro(line: Line, header: str) -> Definition:
    """Read the definition of a macro. Its parameters become one word."""
    name, value = line.words[1], line.words[2:]
    if value[:1] == [""] and ")" in value:
        end = value.index(")") + 1
        value = [_arguments(value[1:end]), *value[end:]]
    return Definition(
        "macro",
        name,
        tuple(value),
        header,
        hidden=line.hidden,
        conditions=line.conditions,
        around=line.conditions,
        undone=line.undone,
    )


def guard(header: Header) -> str:
    """Return the name that keeps a header from being included twice, if there is one."""
    start = next((number for number, line in enumerate(header.lines) if line.words[:1] == ["ifndef"]), 0)
    first, *rest = header.lines[start:] or [Line(0, [])]
    name = "".join(first.words[1:])
    if first.words[:1] != ["ifndef"] or not rest or rest[0].words not in (["define", name], ["define", name, "1"]):
        return ""
    # Something like #pragma once can come before it. But then nothing may follow its end. If it has a value, it
    # could also be the default for a macro that programs can set, unless there is more inside of the #ifndef.
    is_certain = start == 0 and len(rest[0].words) < len(["define", name, "1"])
    depth = 1
    for number, line in enumerate(rest):
        word = "".join(line.words[:1])
        depth += word.startswith("if") - (word == "endif")
        if depth == 0:
            has_more = number > 1 or line.position > first.position
            is_last = line.position == len(header.code) and line is rest[-1]
            return name if is_certain or (is_last and has_more) else ""
    return name if is_certain else ""


def definitions(header: Header) -> list[Definition]:
    """List everything that a header defines, except for its include guard."""
    own = guard(header)
    lines = [line for line in header.lines if line.words[:1] == ["define"] and len(line.words) > 1]
    result = [_macro(line, header.path) for line in lines if line.words[1] != own]
    positions = [line.position for line in header.lines]
    packings = _packings(header.lines)
    for item in _items(header):
        # If the brackets do not add up, nobody knows what is in the rest. Without a name, no change in it is ignored.
        kind, name = _describe(item.words) if item.is_complete else ("rest", "")
        before, inside = bisect_right(positions, item.start), bisect_right(positions, item.end)
        lines = header.lines[before - 1 : inside] if before else [Line(0, []), *header.lines[:inside]]
        packing = packings[before - 1] if before and kind == "type" and "{" in item.words else ""
        hidden = next((line.hidden for line in lines if line.hidden), "")
        words, linkage = _with_linkage(item, name) if kind == "other" and name else (item.words, None)
        # Conditions in front of the name can say what is in front of it. Only the last one decides who sees it.
        if any(ONLY_C.search(text) for text, _ in lines[-1].conditions):
            linkage = None
        seen = _conditions(header.code, item, lines, has_body=kind in {"type", "inline"})
        found = Definition(kind, name, tuple(words), header.path, item.namespace, packing, hidden, *seen)
        result.append(replace(found, linkage=linkage))
    return result


def _conditions(
    code: list[str], item: Item, lines: list[Line], *, has_body: bool
) -> tuple[Conditions, Conditions, Conditions]:
    """List all conditions around and in a definition, those around all of it, and those around a part of its body.

    What is in front of the body can depend on a condition without a difference for programs, such as extern "C".
    """
    every = tuple(dict.fromkeys(condition for line in lines for condition in line.conditions))
    ends = [line.position for line in lines[1:]] + [item.end + 1]
    # Between two lines, there can be nothing.
    parts = [(line, end) for line, end in zip(lines, ends, strict=True) if end > max(line.position, item.start)]
    start = next((index for index in range(item.start, item.end) if has_body and code[index] == "{"), item.end)
    body = [line for line, end in parts if end > start + 1]
    around = tuple(condition for condition in every if all(condition in line.conditions for line, _ in parts))
    inside = tuple(condition for condition in every if any(condition in line.conditions for line in body))
    return every, around, tuple(condition for condition in inside if condition not in around)


def parse(text: str, path: str) -> list[Definition]:
    """List everything that the text of a header defines."""
    return definitions(read(text, path))
