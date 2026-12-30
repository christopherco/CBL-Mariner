# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test the rules for C headers."""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import TYPE_CHECKING

import declarations
import headers
import preprocessor
import pytest
from packages import Package
from preprocessor import Macro, constants, evaluate
from rules import KINDS, group

if TYPE_CHECKING:
    from pathlib import Path

OLD = """
#ifndef WIDGET_H
#define WIDGET_H
#define WIDGET_VERSION "1.0"
#define WIDGET_BINARY_AGE 1
#define WidgetReleaseDate "1"
#define WIDGET_MAX 16
#define WIDGET_MASK 0xff
#define WIDGET_TWICE(x) ((x) * 2)
/* A widget. */
typedef struct widget { int id; void (*done)(int); } widget_t;
typedef int (filter_t)(int);
enum color { RED, GREEN };
#ifdef WIDGET_LARGE
#define WIDGET_ALIGN 8
#else
#define WIDGET_ALIGN 4
#endif
extern int widget_debug;
int widget_open(const char *name, int flags);
int widget_helper(int);
static inline int widget_id(const widget_t *w) { return w->id; }
#endif
"""
EXPORTED = {"widget_open", "widget_debug"}
NOTHING = set().__contains__
SAME = (Package("widget-devel", "9.7", "5"), Package("widget-devel", "9.7", "6"))
INLINE_GONE = ("review", "inline-gone", "widget_id")


def compare(old: str, new: str) -> set[tuple[str, str, str]]:
    """Compare two versions of a header. Return the level, kind and item of each change."""
    changes = headers.compare(SAME, {"widget.h": old}, {"widget.h": new}, EXPORTED.__contains__)
    return {(KINDS[change.kind].level, change.kind, change.item) for change in changes}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("/* A widget. */", "// Something else entirely"),
        ("((x) * 2)", "( ( x )   *\\\n 2 )"),
        ("int widget_open(const char *name, int flags);", "int\nwidget_open (const char *file, int flags);"),
        ("WIDGET_MASK 0xff", "WIDGET_MASK 0xFF"),
    ],
)
def test_formatting_is_no_difference(old: str, new: str) -> None:
    """Comments, spaces and the parameter names of exported functions do not matter."""
    assert old in OLD
    assert compare(OLD, OLD.replace(old, new)) == set()


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("WIDGET_MAX 16", "WIDGET_MAX 32", ("review", "macro-changed", "WIDGET_MAX")),
        ("((x) * 2)", "((x) * 3)", ("review", "macro-changed", "WIDGET_TWICE")),
        ("#define WIDGET_MAX 16", "", ("review", "macro-gone", "WIDGET_MAX")),
        ("return w->id;", "return w->id + 1;", ("review", "inline-changed", "widget_id")),
        ("static inline int widget_id(const widget_t *w) { return w->id; }", "", INLINE_GONE),
        ("int id;", "long id;", ("review", "declaration-changed", "widget_t")),
        ("int (filter_t)(int);", "int (filter_t)(long);", ("review", "declaration-changed", "filter_t")),
        ("#define WIDGET_ALIGN 8\n", "", ("review", "macro-changed", "WIDGET_ALIGN")),
        ("RED, GREEN", "RED, BLUE, GREEN", ("review", "declaration-changed", "color")),
        ("int widget_helper(int);", "", ("review", "declaration-gone", "widget_helper")),
        ('"1.0"', '"2.0"', ("listed", "version-macro", "WIDGET_VERSION")),
        ("BINARY_AGE 1", "BINARY_AGE 2", ("listed", "version-macro", "WIDGET_BINARY_AGE")),
        ('WidgetReleaseDate "1"', 'WidgetReleaseDate "2"', ("listed", "version-macro", "WidgetReleaseDate")),
        ('#define WIDGET_VERSION "1.0"', "", ("review", "macro-gone", "WIDGET_VERSION")),
        ("RED, GREEN", "RED, GREEN, BLUE", ("listed", "header-added", "BLUE")),
        ("#endif", "int widget_close(void);\n#endif", ("listed", "header-added", "widget_close")),
    ],
)
def test_definitions(old: str, new: str, expected: tuple[str, str, str] | None) -> None:
    """What programs copy when they are compiled needs a person. Additions and versions do not."""
    assert old in OLD
    assert compare(OLD, OLD.replace(old, new)) == ({expected} if expected else set())


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("PG_MINORVERSION_NUM", True),
        ("MagickLibVersionText", True),
        ("CurrentAPIVersion", True),
        ("XXH_versionNumber", True),
        ("LIBPNG_VER_1_6", True),
        ("DIVERSIONSFILE", False),
        ("RDPGFX_CAPVERSION_8", False),
        ("Conversion", False),
        ("VERSION_AT_LEAST(a)", False),
    ],
)
def test_version_macros(name: str, *, expected: bool) -> None:
    """A new value is only listed. VERSION can also be a part of another word, or of a macro that compares versions."""
    kind = "version-macro" if expected else "macro-changed"
    assert {entry[1] for entry in compare(f"#define {name} 1", f"#define {name} 2")} == {kind}


@pytest.mark.parametrize(
    ("text", "user"),
    [
        ("typedef struct _Widget Widget; struct _Widget { int id; };", "Widget"),
        ("#define __SIZE(x) (int) sizeof(x)\n#define __TWICE(x) (2 * __SIZE(x))\n#define TWICE(x) __TWICE(x)", "TWICE"),
        ("static inline int _get(void) { return 1; } static inline int get(void) { return _get(); }", "get"),
        ("struct _Widget { int id; };\n#define __SIZE(x) (int) sizeof(x)\n#define _size(x) (int) sizeof(x)", ""),
    ],
)
def test_names_with_an_underscore(text: str, user: str) -> None:
    """They are private, unless something public consists of them."""
    changes = headers.compare(SAME, {"w.h": text}, {"w.h": text.replace("int", "long")}, NOTHING)
    found = {change.item: change.detail for change in changes if change.item.startswith("_")}
    assert len(found) == (1 if user else 0)
    assert all(detail.startswith(f"w.h, used by {user}: ") for detail in found.values())


@pytest.mark.parametrize(
    ("name", "is_public"),
    [
        ("_XOPEN_VERSION", True),
        ("_PATH_BSHELL", True),
        ("_POSIX", True),
        ("_WIDGET_H", False),
        ("_WIDGET_H_", False),
        ("_WIDGET_HPP__", False),
        ("_WIDGET_H_INCLUDED", False),
        ("_WIDGET_INCLUDED", False),
        ("_path_shell", False),
        ("__PATH_SHELL", False),
    ],
)
def test_macros_of_the_system(name: str, *, is_public: bool) -> None:
    """Those with one underscore and a capital letter are for programs, except for include guards."""
    assert {entry[1] for entry in compare(f"#define {name} 1", "")} == ({"macro-gone"} if is_public else set())
    changed = "macro-changed" if name != "_XOPEN_VERSION" else "version-macro"
    assert {entry[1] for entry in compare(f"#define {name} 1", f"#define {name} 9")} == (
        {changed} if is_public else set()
    )


@pytest.mark.parametrize(
    ("old", "new", "is_addition"),
    [
        ("A, B", "A, B, C", True),
        ("A, B", "A, C, B", False),
        ("A, B", "B, A", False),
        ("A, B, MAX", "A, B, C, MAX", False),
        ("A, B", "A", False),
        # The next one has a number of its own, or gets the same one.
        ("A = 1, B = 5, C", "A = 1, X, Y, B = 5, C, Z", True),
        ("A = 1, B = 5, C", "A = 1, X, Y, B = 5, Z, C", False),
        ("A, B, C", "A, B = 1, C = 0x2, D", True),
        ("A = -1, B", "A = -1, X = 7, B = 0", True),
        ("A = 1, B", "X = 0, A = 1, B", True),
        ("A, B", "X, A, B", False),
        ("A = 0x10u, B", "A = 0x10u, X = 4UL, B = 17", True),
        ("A = 010, B = 8", "A = 010, X, B = 8", True),
        ("A, B, LAST = B", "A, B, C, LAST = C", False),
        ("A = 4, B = 7, LAST = B", "A = 4, LAST = 7, B = 7", True),
        ("A = 1, B = 2, C = A | B, D = C & ~A", "A = 1, B = 2, C = (int) A | B, D = 3 & (~static_cast<int>(A))", True),
        ("A = -1, B = 1 << 3, C", "A = -1, B = size_t(8), C = A + 10", True),
        ("A = 300", "A = (char) 300", False),
        # Nobody can compute this, but the words are the same.
        ("A = F(1, 2), B", "X, A = F(1, 2), B", True),
        ("A = N & (~M), B", "A = (int) N & static_cast<int>(~M), B", True),
        ("A = N & M", "A = (char) N & M", False),
        ("A = F(1, 2), B", "A = F(1, 2), X, B", False),
        ("#define N 5\nA = N, B", "#define N 5\nA = 5, X = 7, B = N + 1", True),
        ("#define N 5\nA = N", "#define N 5\nA = N + 1", False),
        (
            "#ifdef X\nA = 1, C = 2,\n#else\nA = 1,\n#endif\nB = 5",
            "#ifdef X\nC = 2,\n#else\nA = 1,\n#endif\nB = 5",
            False,
        ),
        # If programs can get different values, only the words count.
        ("#ifdef X\nA = 1,\n#else\nA = 2,\n#endif\nB", "#ifdef X\nA = 1,\n#else\nA = 3,\n#endif\nB", False),
        ("#ifdef X\nA = 1,\n#else\nA = 2,\n#endif\nB = A", "#ifdef X\nA = 1,\n#else\nA = 2,\n#endif\nB = 2", False),
        (
            "#ifdef X\n#define N 1\n#else\n#define N 2\n#endif\nA = N",
            "#ifdef X\n#define N 1\n#else\n#define N 2\n#endif\nA = 2",
            False,
        ),
    ],
)
@pytest.mark.parametrize(
    "text",
    [
        "enum color {{\n{} }};",
        "typedef enum {{\n{} }} color;",
        "enum class color : int {{\n{} }};",
        "typedef enum SIZED_ENUM(int) {{\n{} }} color;",
        "class item {{ public: enum color {{\n{} }}; int get(enum color a) {{ return 1; }} private: int b; }};",
        "class item {{ public: enum {{\n{} }}; private: enum {{ OTHER }}; struct inner {{ enum {{ LAST }}; }}; }};",
        "struct item {{ enum class level {{ A }}; enum class color {{\n{} }}; }};",
    ],
)
def test_new_values_of_an_enum(text: str, old: str, new: str, *, is_addition: bool) -> None:
    """They change nothing if the old ones are still worth the same, wherever the new ones stand."""
    changes = compare(text.format(old), text.format(new))
    assert ("review" in {level for level, _, _ in changes}) != is_addition
    if is_addition:
        names = [set(re.findall(r"(?:^|, )([A-Z]+)(?= =|,|$)", values, re.MULTILINE)) for values in (old, new)]
        assert changes == {("listed", "header-added", name) for name in names[1] - names[0]}


@pytest.mark.parametrize(
    ("text", "is_listed"),
    [
        ("struct item {{ enum {{ {} }}; }};", True),
        ("class item {{ enum {{ {} }}; }};", False),
        ("class item : public base {{ enum {{ {} }}; }};", False),
        ("template <class T> struct item {{ enum {{ {} }}; }};", True),
        ("template <class T> class item {{ enum {{ {} }}; }};", False),
        ("class item {{ int a; public: enum {{ {} }}; }};", True),
        ("class item {{ protected: enum {{ {} }}; }};", True),
        ("struct item {{ int a; private: enum {{ {} }}; }};", False),
        ("class item {{ public: int a; private Q_SLOTS: void b(); enum {{ {} }}; }};", False),
        # What counts is the access to every type around it.
        ("class item {{ public: struct part {{ private: int a; }}; enum {{ {} }}; }};", True),
        ("class item {{ public: struct part {{ private: enum {{ {} }}; }}; }};", False),
        ("class item {{ struct part {{ enum {{ {} }}; }}; }};", False),
    ],
)
def test_new_value_of_a_private_enum(text: str, *, is_listed: bool) -> None:
    """Only the class itself can use it, so it is no addition for programs."""
    changes = compare(text.format("A"), text.format("A, B"))
    assert changes == ({("listed", "header-added", "B")} if is_listed else set())


def test_names_of_new_values() -> None:
    """The report shows what programs can write, and says where it is."""
    old = "enum color { RED DEPRECATED = 1 };\nstruct item { enum { A }; };\nenum _hidden { B };"
    new = old.replace("= 1", "= 1, BLUE SINCE(2) = 2, MORE(X, Y)").replace("A }", "A, C }").replace("B }", "B, D }")
    changes = headers.compare(SAME, {"w.h": old}, {"w.h": new}, NOTHING)
    assert {(change.kind, change.item, change.detail) for change in changes} == {
        ("header-added", "BLUE", "a new value in color"),
        ("header-added", "MORE ( X , Y )", "a new value in color"),
        ("header-added", "C", "a new value in item"),
    }


@pytest.mark.parametrize(
    ("old", "new", "is_addition"),
    [
        # If all bits of a number are set, it depends on how many there are.
        ("A, ALL = ~0U", "A, ALL = ~0ULL", False),
        ("A, ALL = ~0U", "A, ALL = ~0UL", False),
        ("A, ALL = ~0U", "A, ALL = 0xffffffff", True),
        ("A, ALL = ~0", "A, ALL = ~0U", False),
        ("A, ALL = ~0", "A, ALL = -1L", True),
        ("A, ALL = (unsigned) ~0", "A, ALL = (guint) -1", True),
        ("A, ALL = (unsigned) ~0", "A, ALL = (uint64_t) ~0", False),
        ("A, ALL = ~0", "A, ALL = (unsigned) ~0", False),
        ("A = 1, B = 2", "A = 1U, B = 1UL << 1", True),
        # What fits into an int is one, and everything else keeps its type.
        ("A = 1u, B = A - 2", "A = 1u, B = -1", True),
        ("A = 1u << 31, B = A", "A = 1u << 31, B = 0x80000000", True),
        # With a larger number, the enum itself gets larger.
        ("A", "A, B = 1U << 31", True),
        ("A", "A, B = 1ULL << 32", False),
        ("A", "A, B = 0xffffffff", True),
        ("A", "A, B = 0xffffffff, C", False),
        ("A", "A, B = ~0ULL", False),
        ("A", "A, B = -0x80000000L", True),
        ("A", "A, B = -0x80000001L", False),
        ("A = -1", "A = -1, B = 0x7fffffff", True),
        ("A = -1", "A = -1, B = 0x80000000", False),
        ("A = -1", "A = -1, B = 1 << 31", True),
        ("A = -1", "A = -1, B = 1u << 31", False),
        ("#define N 1u\nA", "#define N 1u\nA, B = ~N", True),
        ("#define N 1ull\nA", "#define N 1ull\nA, B = ~N", False),
        # It is that large already.
        ("A = 1ULL << 40", "A = 1ULL << 40, B = 1ULL << 41, C = N", True),
        # The usual headers have names for large numbers.
        ("A = 1, B = 2", "A = (UINT32_C(1) << 0), B = INT64_C(2), C = UINT32_MAX, D = CHAR_BIT", True),
        ("A", "A, B = UINT64_C(1) << 40", False),
        ("A", "A, B = UINT64_MAX", False),
        ("A", "A, B = INT64_MAX", False),
        ("A", "A, B = LONG_MIN", False),
        ("A = INT_MIN", "A = INT_MIN, B = INT8_C(1), C = INT_MAX", True),
        ("A = INT_MIN", "A = INT_MIN, B = ~UINT32_C(0)", False),
        # If nobody can compute a new value, it could be larger. Characters are never that large.
        ("A", "A, B = 1 << N", False),
        ("A = N", "A = N, B = 1 << N, C", True),
        ("A = N", "A = N, B = UINT64_MAX", False),
        ("#define N(x) 5\nA", "#define N(x) 5\nA, B = N", False),
        ("A = 'a', B = 'RIFF'", r"A = 97, B = 0x52494646, C = ' ', D = '\'', E = '\0', F = '\x7f'", True),
        ("A = 'a'", "A = 'b'", False),
        ("A = 1000000", "A = 1'000'000, B", True),
    ],
)
@pytest.mark.parametrize(
    "text", ["enum color {{\n{} }};", "typedef enum {{\n{} }} color;", "struct item {{ enum color {{\n{} }}; }};"]
)
def test_size_of_an_enum(text: str, old: str, new: str, *, is_addition: bool) -> None:
    """Programs that use it have less space for it."""
    levels = {level for level, _, _ in compare(text.format(old), text.format(new))}
    assert ("review" in levels) != is_addition


def test_macro_in_an_enum_that_nobody_can_compute_any_more() -> None:
    """The enum has the same words. What changed is the macro, and that is a finding of its own."""
    old = "#define N 5\nenum color { A = N };"
    assert details(old, "#define N F(5)\nenum color { A = N, B = 1 };").keys() == {"N"}


@pytest.mark.parametrize("text", ["enum color : uint64_t {{ {} }};", "struct item {{ enum color : T {{ {} }}; }};"])
def test_enum_that_says_its_size(text: str) -> None:
    """Then it stays the same with every number."""
    for new in ("A, B = 1ULL << 40", "A, B = N"):
        assert "review" not in {level for level, _, _ in compare(text.format("A"), text.format(new))}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("void set(enum color a) { x = a; }", "void set(enum color a) { x = a, y = a; }"),
        ("enum color set() { x = 1; }", "enum color set() { x = 1, y = 1; }"),
        ("item(enum color a) : x{a} {}", "item(enum color a) : x{a, 1} {}"),
    ],
)
def test_functions_of_a_class_that_use_an_enum(old: str, new: str) -> None:
    """What is in their brackets are no values."""
    assert "review" in {level for level, _, _ in compare(f"struct item {{ {old} }};", f"struct item {{ {new} }};")}


NUMBERS = r"""
0xffffffff + 1; 4294967295 + 1; ~0u == 0xffffffff; ~0ul; -1 < 0u; -1l < 0u; -1l < 0ul; 1 << 31l < 0; 1u << 31 < 0;
0x80000000 * 2; -7u / 2; (7 - 8u) % 5; 010 - 9; ~!5ul; 3 == 3ull; ONE - 2 > 0; ~ONE + 0l; 2147483648 | -1; -ONE >> 31;
0x7fffffff + 1u; ~0 + 1u; (1ul == 1ul) - 2 < 0; 18446744073709551615 > 0; 'a' == 97; '\0' - 1; '\'' * ' ';
'\x41' + 'ab'; SUM * 3; 3 * SUM; -SUM; ~SUM << SUM; !SUM; (SUM) * 3; SUM == 3;
(ONE MORE) & 4; ONE MORE + 1; SUM MORE == 3; 3 TIMES SUM; SUM TIMES (3); OPEN SUM) * 3; NOTHING + 0; -+ONE < +0
"""
CASTS = """
-(unsigned) 1; (uint64_t) ~0 >> 1; (int64_t) ~0u; (int) 0xffffffff; (unsigned long) -1 / 2; UINT64_C(1) << 40;
~UINT32_C(0); ~UINT8_C(0); -INT64_C(1) < 0u; UINTMAX_C(0) - 1; UINT64_MAX; INT64_MIN; LONG_MAX + 1ul; UINT_MAX + 1;
CHAR_BIT
"""


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a compiler")
def test_numbers_are_those_of_the_compiler(tmp_path: Path) -> None:
    """They have 32 or 64 bits, and some have no sign. In a condition, all have 64 bits, and there are no casts."""
    texts, casts = ([text.strip() for text in table.split(";")] for table in (NUMBERS, CASTS))
    macros = {"ONE": "1u", "SUM": "ONE + 2", "MORE": "| 2", "TIMES": "*", "OPEN": "(", "NOTHING": ""}
    lines = [f"#include <{name}.h>" for name in ("limits", "stdint", "stdio")]
    lines += [*(f"#define {name} {value}" for name, value in macros.items()), "int main(void) {"]
    for text in (*texts, *casts):
        lines.append(f'printf("%d %llu", ({text}) < 0, (unsigned long long) ({text}));')
        condition = [f"#if {text}", 'puts(" True");', "#else", 'puts(" False");', "#endif"]
        lines += condition if text in texts else ['puts("");']
    (tmp_path / "a.c").write_text("\n".join([*lines, "}"]))
    subprocess.run(["gcc", "-w", "-o", tmp_path / "a", tmp_path / "a.c"], check=True)
    printed = subprocess.run([tmp_path / "a"], check=True, capture_output=True, encoding="utf-8").stdout.splitlines()
    names = constants() | {name: Macro(1, value.split()) for name, value in macros.items()}
    for text, line in zip((*texts, *casts), printed, strict=True):
        words = declarations.read(f"#if {text}", "").lines[0].words[1:]
        number, condition = (evaluate(words, names.__getitem__, is_condition=which) for which in (False, True))
        assert number is not None, text
        assert f"{number < 0:d} {number % (1 << 64)}{f' {bool(condition)}' * (text in texts)}" == line, text


@pytest.mark.parametrize(
    ("condition", "value"),
    [
        ("SUM * 3 == 7", 1),
        ("defined SUM && defined(SUM)", 1),
        ("NOTHING SUM == 3", 1),
        # They can also bring an operator or a bracket.
        ("(1 MORE) & 4", 0),
        ("defined(SUM) AND (SUM == 3)", 1),
        ("OPEN + 2) * 3 == 9", 1),
        # What a macro with parameters brings is unknown, but it does not always matter.
        ("CALL(1, (2)) == 3", None),
        ("0 && CALL(1, (2))", 0),
        # A macro does not replace itself again. The next time, it does.
        ("SELF == 1", 1),
        ("SELF + SELF == 2", 1),
        ("LOOP", 0),
        ("A0", None),
    ],
)
def test_macros_bring_their_words(condition: str, value: int | None) -> None:
    """What is next to them can bind stronger than what is in them. If they bring too many others, nobody knows."""
    texts = {"SUM": "1 + 2", "NOTHING": "", "SELF": "SELF + 1", "LOOP": "BACK", "BACK": "LOOP"}
    texts |= {"MORE": "| 2", "AND": "&&", "OPEN": "( 1"}
    texts |= {f"A{number}": f"A{number + 1} + A{number + 1}" for number in range(40)}
    words = declarations.read(f"#if {condition}", "").lines[0].words[1:]
    assert evaluate(words, lambda name: Macro(1, texts[name].split()) if name in texts else Macro(0)) == value


CLASS = "class item { public: item(int); int get() const; private: int a; };"
GET = "int get() const;"


@pytest.mark.parametrize(
    ("old", "new", "compatible"),
    [
        ("private: int a;", "private: void check(); int a;", True),
        ("int get() const;", "int get() const; int size() { return 4; }", True),
        ("private: int a;", "private: int b; int a;", False),
        (GET, f"protected: {GET}", False),
        ("int get() const;", "virtual int get() const;", False),
        ("private: int a;", "virtual int size(); private: int a;", False),
        ("private: int a;", "virtual int size() override; private: int a;", True),
        # Functions get an object in another way if these exist, and existing programs do not know that.
        (GET, f"{GET} ~item();", False),
        (GET, f"{GET} item(const item &other) : a(other.a) {{}}", False),
        ("private: int a;", "private: item(item &&) noexcept; int a;", False),
        (GET, f"{GET} item &operator=(const item &) = delete;", False),
        (GET, f"{GET} item &operator=(item &&other) noexcept = default;", False),
        # These only look similar.
        (GET, f"{GET} template <class T> item(const item<T> &other);", True),
        (GET, f"{GET} item copy() const {{ return item(*this); }}", True),
        (GET, f"{GET} void add(const item &other); item &operator=(int) {{ return *this; }}", True),
        # Data does not always look like that, and not everything without brackets is data.
        ("private: int a;", "private: std::function<void(int)> done; int a;", False),
        ("private: int a;", "private: int *b = find(1); int a;", False),
        ("private: int a;", "private: struct part { int b; } c; int a;", False),
        ("private: int a;", "private: union { int b; long c; }; int a;", False),
        ("private: int a;", "private: struct part { int b; }; static int c; int a;", True),
        ("private: int a;", "private: enum { ONE }; using part = int; friend class other; int a;", True),
        ("private: int a;", "private: typedef int part; friend other; int a;", True),
        ("private: int a;", "private: typedef struct { int b; void (*c)(int); } part; int a;", True),
        (GET, f"{GET} std::map<int, int> all(int) const; bool operator<(const item &) const;", True),
        # Brackets can be about the size, the type or the place of data.
        ("private: int a;", "private: _Alignas(16) char b[16]; int a;", False),
        ("private: int a;", "private: __attribute__((aligned(16))) int b; int a;", False),
        ("private: int a;", "private: int b __attribute__((aligned(16))) = max(1, 2); int a;", False),
        ("private: int a;", "private: int b[sizeof(long)]; int a;", False),
        ("private: int a;", "private: char b[(4)]; int a;", False),
        ("private: int a;", "private: __typeof__(int) b; int a;", False),
        ("private: int a;", "private: _Atomic(int) b; int a;", False),
        ("private: int a;", "private: int b : (3); int a;", False),
        ("private: int a;", "private: int b : sizeof(int) * 2; int a;", False),
        ("private: int a;", "private: void (API *b)(int); int a;", False),
        ("private: int a;", "private: void (item::*b)(int) const; int a;", False),
        ("private: int a;", "private: void (&b)(int); int a;", False),
        ("private: int a;", "private: ALIGNED(16) int b; int a;", False),
        ("private: int a;", "private: int b[2] ALIGNED(16), c; int a;", False),
        ("private: int a;", "private: struct part *b __counted_by(a); int a;", False),
        ("private: int a;", "private: struct API(1) *b[2]; int a;", False),
        ("private: int a;", "private: TAILQ_ENTRY(item) b, c; int a;", False),
        ("private: int a;", "private: ALIGNED(8) const TAILQ_ENTRY(item) b[2] SINCE(2); int a;", False),
        ("private: int a;", "private: alignas(long) ATOMIC(int) b; int a;", False),
        ("private: int a;", "private: int item_aligned(16) b; int a;", False),
        ("private: int a;", 'private: Item_DEPRECATED("no") int b; int a;', False),
        ("private: int a;", "private: item_attribute(first, second) part b; int a;", False),
        ("private: int a;", "private: int PRIVATE(b); int a;", False),
        ("private: int a;", "private: part PRIVATE(b[A * 2]); int a;", False),
        ("private: int a;", "private: int PRIVATE(B)[2]; int a;", False),
        ("private: int a;", "private: int (*PRIVATE(b))(int); int a;", False),
        ("private: int a;", "private: int (ItemCall *b)(int); int a;", False),
        ("private: int a;", "private: void CALLBACK(b)(int); int a;", False),
        ("private: int a;", "private: int DEFINE_b((*b)); int a;", False),
        ("private: int a;", "private: int b SIZED_BY(a * 2); int a;", False),
        ("private: int a;", "private: ALIGNED(16) int b [[maybe_unused]]; int a;", False),
        ("private: int a;", "private: _BitInt(12) b; int a;", False),
        ("private: int a;", "private: decltype(a) b; int a;", False),
        (GET, f"{GET} void each(void (*done)(int)); explicit(true) item(long a) : a(a) {{}}", True),
        (GET, f'{GET} API(int) size() const; int width(int a = (1)) DEPRECATED("no");', True),
        (GET, f"{GET} int SIZE(int) NOEXCEPT; item *ITEM(int) SINCE(2); std::string NAME(int) const;", True),
        (GET, f"{GET} API BOOL READY(int) const; item copy() const & noexcept;", True),
        (GET, f"{GET} explicit ITEM(part);", True),
        (
            GET,
            f"{GET} int (*find(int))(int); const int (&find() const)[3]; enum class part : int; enum class color;",
            True,
        ),
        (
            GET,
            f"{GET} void SHOW(part); int COUNT(int); void __check(part) noexcept; [[nodiscard]] int a_() [[a(1)]];",
            True,
        ),
        (
            GET,
            f"{GET} auto find(int) -> int (*)(int); template <class T> requires requires {{ T(); }} void add(T) {{ }}",
            True,
        ),
        (GET, f"{GET} item(int a, long b) noexcept : first{{a}}, second{{b}} {{}} void add() {{ }};", True),
        # A part of a constructor or of a function can look like data, and hide data behind it.
        (GET, f"{GET} item(int a, long b) : first{{a}}, second{{b}} {{}} int c;", False),
        (GET, f"{GET} void add() requires (A > 1) {{ }} int c;", False),
        (GET, f"{GET} void add() requires requires {{ A(); }} {{ }} int c;", False),
        ("public: item(int);", "Q_OBJECT PROPERTY(int a READ a) public Q_SLOTS: void run(); public: item(int);", True),
        ("private: int a;", "private: int a; Q_OBJECT signals:", True),
        ("public: item(int);", "Q_OBJECT public Q_SLOTS: void run(); public: item(int);", True),
        ("public: item(int);", "Q_OBJECT PROPERTY(int a READ a) private: int c; public: item(int);", False),
    ],
)
def test_members_of_a_class(old: str, new: str, *, compatible: bool) -> None:
    """New functions leave the others where they are. But everybody must still be allowed to use those."""
    changes = {("review", "declaration-changed", "item")} if not compatible else set()
    assert old in CLASS
    assert compare(CLASS, CLASS.replace(old, new)) == changes


@pytest.mark.parametrize(
    ("old", "new", "level"),
    [
        # A semicolon behind the body of a function makes no difference.
        ("int get() const { return a; };", "int get() const { return a; }", None),
        # The braces of a constructor do not end it.
        ("item(int b) : a{b} {}", "item(int b) : a{b}, c{0} {}", "review"),
        ("item(int b) : base<int>{b} {}", "item(int b) : base<int>{b}, c{0} {}", "review"),
    ],
)
def test_functions_in_a_class(old: str, new: str, level: str | None) -> None:
    """Programs copy their bodies, so each one has to stay as it is."""
    text = "class item : base<int> {{ public: item(); {} int c; }};"
    changes = compare(text.format(old), text.format(new))
    assert {entry[0] for entry in changes} == ({level} if level else set())


@pytest.mark.parametrize(
    ("condition", "hidden"),
    [
        ("#if 0", True),
        ("#ifdef WIDGET_OLD_API", True),
        ("#if WIDGET_OLD_API", True),
        ("#if defined(WIDGET_OLD_API) && WIDGET_OLD_API", True),
        ("#ifndef WIDGET_MAX", True),
        ("#if WIDGET_MAX > 0x10", True),
        ("#if defined(_WIN32) || defined(WIDGET_OLD_API)", True),
        ("#if 1\n#else", True),
        ("#ifdef _WIN32", True),
        ("#ifdef WIDGET_MAX", False),
        ("#if WIDGET_MAX >= 020 && !(WIDGET_MAX % 8)", False),
        ("#ifndef WIDGET_NO_OLD_API", False),
        ("#ifdef WIDGET_OLD_API\n#else", False),
        # Programs in one of the languages lose it.
        ("#ifdef __cplusplus", True),
        ("#if __cplusplus\n#else", True),
        ("#if defined(__cplusplus) && __cplusplus > 201103L", True),
        # Whatever else depends on the compiler, or is too complicated, could be true.
        ("#if defined(__cplusplus) || defined(__OPTIMIZE__)", False),
        ("#if __GNUC__ > 4 || WIDGET_OLD_API", False),
        ("#if __has_include(<widget.h>)", False),
        ("#if WIDGET_TWICE(1) == 3", False),
        ("#if 08", False),
        ("#if (1 << 4 | 3) == 19 && 256 >> 4 == WIDGET_MAX", False),
        ("#if 1 << 4 > 16", True),
        ("#if 256 >> 4 > 16", True),
        ("#if 1 << 64", False),
        ("#define _sum 1 + 2\n#if _sum * 3 == 9", True),
        ("#define _sum 1 + 2\n#if _sum * 3 == 7", False),
        ("#define _more | 2\n#if (1 _more) & 4", True),
        ("#if -7 / 2 == -3", False),
        ("#if ~0u == 0xffffffffffffffff", False),
        ("#if 0\n#elifdef WIDGET_MAX", False),
        ("#if 0\n#elifndef WIDGET_MAX", True),
    ],
)
@pytest.mark.parametrize(
    ("line", "kind"),
    [
        ("#define WIDGET_TWICE(x) ((x) * 2)", "macro-changed"),
        ("int widget_open(const char *name, int flags);", "declaration-changed"),
        ("static inline int widget_id(const widget_t *w) { return w->id; }", "inline-changed"),
    ],
)
def test_condition_in_front_of_a_definition(line: str, kind: str, condition: str, *, hidden: bool) -> None:
    """If it is false by default, the definition is gone for all programs that do not know about it."""
    new = OLD.replace(line, f"{condition}\n{line}\n#endif")
    assert {entry[1] for entry in compare(OLD, new)} == ({kind} if hidden else set())
    assert {level for level, *_ in compare(new, OLD)} <= {"listed"}, "Without the condition, more programs see it."


def test_definition_for_one_language() -> None:
    """If it is in both branches, or only its first words are different, nobody loses it."""
    both = "#ifdef __cplusplus\n{}\n#else\n{}\n#endif"
    for text in ("#define LEVEL 1", "typedef int level;", "int get(void);"):
        assert details(text, both.format(text, text)) == {}
    assert details("extern int get(void);", f"{both.format('extern "C"', 'extern')}\nint get(void);") == {}
    [header] = preprocessor.follow([declarations.read("int get(int a\n#ifdef __cplusplus\n= 1);\n#endif", "w.h")])
    [item] = declarations.definitions(header)
    assert item.conditions
    assert not item.around
    # What C++ programs get in addition is no loss for the others.
    old = "struct item { int a;\n};"
    assert details(old, old.replace("\n", "\n#ifdef __cplusplus\nint size() const { return a; }\n#endif\n")) == {}
    # Another order of the branches changes nothing.
    old = "#if __STDC_VERSION__ >= 201112L\n#define A 1\n#elif defined(__cplusplus)\n#define A 2\n#endif"
    new = "#ifdef __cplusplus\n#define A 2\n#elif __STDC_VERSION__ >= 201112L\n#define A 1\n#endif"
    assert details(old, new) == {}
    expected = {"LEVEL": "w.h: only behind #ifndef __cplusplus #else now"}
    assert details("#define LEVEL 1", "#define LEVEL 1\n#ifndef __cplusplus\n#undef LEVEL\n#endif") == expected


@pytest.mark.parametrize(
    ("name", "text", "part"),
    [
        ("item", "typedef struct item {{\nint a;\n{}\n}} item;", "int b;"),
        ("item", "struct item {{\n{}\nint b; }};", "int a;"),
        ("color", "enum color {{ RED,\n{}\n}};", "BLUE"),
        ("get", "static inline int get(void) {{ int a = 1;\n{}\nreturn a; }}", "a = 2;"),
    ],
)
def test_part_for_one_language(name: str, text: str, part: str) -> None:
    """Programs in the other one lose a member or a statement."""
    for condition in ("#ifdef __cplusplus", "#ifndef __cplusplus"):
        expected = {name: f"w.h: a part is only behind {condition} now"}
        assert details(text.format(part), text.format(f"{condition}\n{part}\n#endif")) == expected
        # Sometimes there is nothing in it but a comment, or the other language gets something in addition.
        assert details(text.format(part), text.format(f"{condition}\n/* {part} */\n#endif\n{part}")) == {}


def test_condition_in_front_of_a_member() -> None:
    """The type is still there, but no longer the same for a program."""
    for condition in ("#if 0", "#ifdef WIDGET_OLD_API"):
        new = OLD.replace("int id;", f"\n{condition}\nint id;\n#endif\n")
        changed = {("review", "declaration-changed", "widget_t")}
        assert compare(OLD, new) == changed
        assert compare(new, new.replace("int id;", "long id;")) == (set() if condition == "#if 0" else changed)


@pytest.mark.parametrize(
    ("config", "hidden"),
    [
        ("#define WIDGET_LEVEL 2", True),
        ("#define WIDGET_LEVEL 3", False),
        ("#define WIDGET_LEVEL 4\n#undef WIDGET_LEVEL\n#define WIDGET_LEVEL 2", True),
        ("#define WIDGET_LEVEL 4\n#undef WIDGET_LEVEL", True),
        ("#define WIDGET_LEVEL WIDGET_LEVEL", True),
        ("#ifdef __linux__\n#define WIDGET_LEVEL 2\n#endif", True),
        ("#ifdef __OPTIMIZE__\n#define WIDGET_LEVEL 2\n#endif", False),
        ("", True),
    ],
)
def test_macros_come_from_included_headers(config: str, *, hidden: bool) -> None:
    """A header only knows what it includes. What another one defines can be there or not."""
    old = {"/usr/include/w/config.h": config, "/usr/include/w/w.h": "#include <w/config.h>\nint get(void);"}
    new = old | {"/usr/include/w/w.h": "#include <w/config.h>\n#if WIDGET_LEVEL >= 3\nint get(void);\n#endif"}
    changes = headers.compare(SAME, old, new, {"get"}.__contains__)
    assert [(change.kind, change.item) for change in changes] == ([("declaration-changed", "get")] if hidden else [])
    if config and hidden:
        alone = {path: text.replace("#include", "// ") for path, text in new.items()}
        assert headers.compare(SAME, old, alone, {"get"}.__contains__) == set()


def details(old: str, new: str) -> dict[str, str]:
    """Compare two versions of a header that nothing exports. Return what the report says about each finding."""
    changes = headers.compare(SAME, {"w.h": old}, {"w.h": new}, NOTHING)
    return {change.item: change.detail for change in changes if KINDS[change.kind].level != "listed"}


@pytest.mark.parametrize(
    ("condition", "is_public"),
    [
        ("#ifdef _WIN32", False),
        ("#if defined(WIN32) && !defined(WIDGET_STATIC)", False),
        ("#if defined(i386) || defined(__i386__) || defined(__i686__)", False),
        ("#if defined(_MSC_VER) && _MSC_VER > 1200", False),
        ("#ifndef __LP64__", False),
        ("#if __GNUC__ < 3", False),
        ("#if 0", False),
        # A program can define these names, or somebody uses another compiler or option.
        ("#ifdef FOR_MSW", True),
        ("#if defined(_WIN32) || defined(FOR_MSW)", True),
        ("#ifdef __cplusplus", True),
        ("#ifdef __AVX2__", True),
        ("#ifdef __clang__", True),
        ("#if __GNUC__ < 5", True),
        ("#if __clang_major__ < 10", True),
    ],
)
def test_code_that_no_program_here_can_see(condition: str, *, is_public: bool) -> None:
    """It is not public, neither around a definition nor in one."""
    old = f"{condition}\n#define restrict __restrict\n#endif\nstruct item {{\n{condition}\nint a;\n#endif\nint b;\n}};"
    assert details(old, "struct item { int b; };").keys() == ({"restrict", "item"} if is_public else set())
    new = old.replace("#define restrict", "#define restrict volatile").replace("int a", "long a")
    assert details(old, new).keys() == ({"restrict", "item"} if is_public else set())


def test_foreign_name_that_the_header_defines() -> None:
    """Some headers use the names of other compilers for themselves."""
    old = (
        "#ifdef __LP64__\n#define _M_AMD64 1\n#endif\n#ifdef _M_AMD64\n#define LEVEL 1\n#else\n#define LEVEL 2\n#endif"
    )
    assert details(old, old.replace("LEVEL 1", "LEVEL 3")) == {"LEVEL": "w.h: 1 -> 3"}


def test_include_guard() -> None:
    """It is no macro that somebody uses. Other names that a header only defines once are."""
    guard = "#ifndef W_H\n#define W_H\n#ifndef HAVE_A\n#define HAVE_A\n#endif\nint get(void);\n#endif"
    for start in ("", "#pragma once\n", "#ifdef _MSC_VER\n#pragma once\n#endif\n"):
        for text in (guard, guard.replace("define W_H", "define W_H 1")):
            assert [item.name for item in declarations.parse(start + text, "w.h")] == ["HAVE_A", "get"]
    other = "#include <a.h>\n#ifndef HAVE_A\n#define HAVE_A\n#endif\nint get(void);"
    assert [item.name for item in declarations.parse(other, "w.h")] == ["HAVE_A", "get"]
    # A program can set this before it includes the header.
    default = "#ifndef LEVEL\n#define LEVEL 1\n#endif"
    assert [item.name for item in declarations.parse(default, "w.h")] == ["LEVEL"]
    more = default.replace("\n#endif", "\n#define MORE 2\n#endif\n#define LAST 3")
    assert [item.name for item in declarations.parse(more, "w.h")] == ["LEVEL", "MORE", "LAST"]


@pytest.mark.parametrize(
    ("condition", "remark"),
    [
        ("#ifdef __LP64__", "the old one is behind {} ... #else now"),
        ("#if WIDGET_HAS(x) || (defined(__GNUC__) && __GNUC__ >= 5)", "the old one is behind {} ... #else now"),
        ("#ifndef __s390x__", "the old one is behind {} ... #else now"),
        ("#ifndef _WIN32", "the old one is behind {} ... #else now"),
        # Only some programs see the new variant.
        ("#ifdef __cplusplus", "only behind {}"),
        ("#if __STDC_VERSION__ >= 201112L", "only behind {}"),
        ("#ifdef __OPTIMIZE__", "only behind {}"),
        ("#ifdef WIDGET_OLD_SWITCH", "only behind {}"),
        # Programs could always set this one, whether a header mentions it or not.
        ("#ifdef NDEBUG", "only behind {}"),
        ("#ifndef __cplusplus\n#elifdef __EXCEPTIONS", "only behind #elifdef __EXCEPTIONS"),
        # No program sees it, or at least none that exists already.
        ("#ifdef __s390x__", ""),
        ("#ifdef WIDGET_NEW_API", ""),
        ("#if 0", ""),
    ],
)
@pytest.mark.parametrize(
    ("old", "new"), [("#define level() 4", "#define level() 8"), ("typedef int level;", "typedef long level;")]
)
def test_new_variant_in_front_of_the_old_one(old: str, new: str, condition: str, remark: str) -> None:
    """The old words are still there, but programs get something else."""
    before = f"{old}\n#ifdef WIDGET_OLD_SWITCH\nint more;\n#endif\n"
    after = before.replace(old, f"{condition}\n{new}\n#else\n{old}\n#endif")
    words = [declarations.parse(line, "w.h")[0].text for line in (old, new)]
    condition = " ".join(declarations.read(condition, "w.h").lines[0].words)
    expected = f"w.h: {' -> '.join(words)} ({remark.format(f'#{condition}')})"
    assert details(before, after) == ({"level": expected} if remark else {})
    assert details(after, after) == {}


@pytest.mark.parametrize(
    ("condition", "is_known"),
    [
        ("", True),
        ("#if __has_attribute(cold)", True),
        ("#ifdef __cplusplus", True),
        ("#ifdef OLD_SWITCH", True),
        ("#ifdef NDEBUG", True),
        ("#ifdef NEW_SWITCH", False),
        ("#if defined(__GNUC__) && defined(NEW_SWITCH)", False),
        ("#ifdef __cplusplus\n#ifdef NEW_SWITCH", False),
        ("#if 0", False),
    ],
)
def test_macro_that_the_new_header_derives(condition: str, *, is_known: bool) -> None:
    """Its name is new, but programs get the new variant if they or the compiler define what it comes from."""
    old = "#define get(x) old_get(x)\n#ifdef OLD_SWITCH\nint more;\n#endif\n"
    end = "\n#endif" * condition.count("#if")
    derived = f"{condition}\n#define HAS_MORE 1{end}\n#ifdef HAS_MORE\n#define HAS_NEW 1\n#endif\n"
    new = old.replace("#define", "#ifdef HAS_NEW\n#define get(x) new_get(x)\n#else\n#define").replace(
        "old_get(x)", "old_get(x)\n#endif"
    )
    in_front = new.replace("#else\n", "#endif\n#ifndef get\n")
    for text in (new, in_front):
        assert details(old, derived + text).keys() == ({"get"} if is_known else set())


def test_suffix_of_a_number() -> None:
    """It is no name, so programs cannot change this condition with a macro that is called L."""
    old = "#define L 1\n#define A 1"
    assert (
        details(old, old.replace("#define A 1", "#if NEW_SWITCH > 1L\n#define A 2\n#else\n#define A 1\n#endif")) == {}
    )


def test_macro_with_a_value_that_nobody_can_compute() -> None:
    """The new header defines it for all programs, so any of them can get the new variant."""
    old = "#define get(x) old_get(x)"
    new = f"#define LEVEL WIDGET_LEVEL(1)\n#if LEVEL > 1\n#define get(x) new_get(x)\n#else\n{old}\n#endif"
    assert details(old, new).keys() == {"get"}


@pytest.mark.parametrize("condition", ["#ifdef __cplusplus", "#ifdef OLD_API"])
def test_variants_that_both_change(condition: str) -> None:
    """Each one is compared with the new one that takes its place, and not with the first one that is there."""
    old = f"{condition}\n#define NONE nullptr\n#else\n#define NONE ((void*)0)\n#endif"
    new = old.replace("nullptr", "0L").replace("((void*)0)", "0")
    changes = headers.compare(SAME, {"w.h": old}, {"w.h": new}, NOTHING)
    assert {change.detail for change in changes} == {"w.h: nullptr -> 0L", "w.h: ( ( void * ) 0 ) -> 0"}


def test_several_variants_of_a_type() -> None:
    """Each of them has to fit programs that know the old one."""
    old = "struct item { int a; item(int); };"
    more, other = old.replace("int a;", "int a; int get();"), old.replace("int a;", "long a;")
    both = "#ifdef __cplusplus\n{}\n#else\n{}\n#endif"
    assert details(old, both.format(more, old)) == {}
    for variants in ((more, other), (other, more), (old, other)):
        assert details(old, both.format(*variants)).keys() == {"item"}
    assert details(old, f"struct item;\n{more}") == {}, "The first one only announces it"
    part = "struct item {{ int a; item(int);\n#ifdef OLD_SWITCH\nint b;\n#endif\n{}}};"
    assert details(part.format(""), part.format("int get();")) == {}


def test_same_member_in_two_branches() -> None:
    """If only one of them disappears, programs that use this branch lose it."""
    level = "static const int level = 1;\n"
    old = f"struct item {{\n#ifdef OLD_SWITCH\n{level}#elif defined(OTHER_SWITCH)\n{level}#else\n{level}#endif\n}};"
    assert details(old, old.replace(level, "", 1)).keys() == {"item"}


def test_attribute_behind_a_type() -> None:
    """It can change where the members are."""
    old = "struct item { int a; } __attribute__((packed));"
    assert details(old, old.replace("packed", "aligned(16)")).keys() == {"item"}
    assert details(old, old.replace("int a;", "int a; int get();")) == {}


def test_first_constructor() -> None:
    """Without one, a class can be created without arguments, or with a list of its members."""
    old = "struct item { int a; ~item(); };"
    for constructor in ("item(int);", "template <class T> explicit item(T other) : a(other) {}"):
        assert details(old, old.replace("int a;", f"int a; {constructor}")).keys() == {"item"}
    assert details(old, old.replace("int a;", "int a; int size(); void add(item);")) == {}


def test_macro_with_the_name_of_a_function() -> None:
    """Programs get what it stands for, although the function is still there."""
    old = "int get(int);"
    expected = {"get": "w.h: there is a macro with the same name now: (x) get_more ( x , 0 )"}
    assert details(old, f"{old}\n#define get(x) get_more(x, 0)") == expected
    for harmless in ("#define get get", "#ifdef NEW_SWITCH\n#define get(x) get_more(x, 0)\n#endif"):
        assert details(old, f"{old}\n{harmless}") == {}


def test_new_variant_behind_the_old_one() -> None:
    """Then the old one is only there for some programs."""
    after = "#ifdef __cplusplus\n#define A 1\n#else\n#define A 2\n#endif"
    assert details("#define A 1", after) == {"A": "w.h: 1 -> 2 (the old one is only behind #ifdef __cplusplus now)"}
    both = "#ifdef __cplusplus\nvoid get(int);\n#endif\nvoid get(long);"
    assert details("#ifdef __cplusplus\nvoid get(int);\n#endif", both) == {}, "This is only one more"


@pytest.mark.parametrize(
    ("condition", "count"),
    [("#ifdef __cplusplus", 1), ("#ifdef OLD_SWITCH", 1), ("#ifdef NEW_SWITCH", 0), ("#if 0", 0)],
)
def test_new_member_for_some_programs(condition: str, count: int) -> None:
    """The type has another size for them. But nobody has defined a name that did not exist."""
    old = "struct item { int a;\n};\n#ifdef OLD_SWITCH\nint get(void);\n#endif"
    assert len(details(old, old.replace("int a;", f"int a;\n{condition}\nint b;\n#endif"))) == count
    assert len(details(old, old.replace("int a;", f"\n{condition}\nlong a;\n#else\nint a;\n#endif"))) == count


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        # These numbers are the same, but nobody knew the second one before.
        ("((1 << 16) | (5 << 8))", "0x10500", {}),
        ("WIDGET_MAKE(1, 5)", "0x10500", {}),
        ("0x10500", "0x10400", {"a": "w.h: now behind #if WIDGET_VERSION > 0x10400"}),
    ],
)
def test_condition_that_can_be_computed_now(old: str, new: str, expected: dict[str, str]) -> None:
    """Something only counts as hidden if programs could see it before."""
    text = "#define WIDGET_VERSION {}\n#if WIDGET_VERSION > 0x10400\nint a(void);\n#else\nint b(void);\n#endif"
    assert details(text.format(old), text.format(new)) == expected


def test_other_condition_for_programs_that_saw_it() -> None:
    """If nobody knows whether programs saw something, it still counts if now none of them can."""
    old = "#ifdef __OPTIMIZE__\nint get(void);\n#endif"
    assert details(old, old.replace("__OPTIMIZE__", "OLD_API")) == {"get": "w.h: now behind #ifdef OLD_API"}
    old = "#ifndef NO_OLD_API\nint get(void);\n#endif"
    assert details(old, f"#define NO_OLD_API\n{old}") == {"get": "w.h: now behind #ifndef NO_OLD_API"}


@pytest.mark.parametrize(
    ("new", "expected"),
    [
        ("#define A 1\n#undef A", {"A": "w.h: #undef follows it now"}),
        ("#define A 1\n#undef A\n#define A 2", {"A": "w.h: 1 -> 2"}),
        (
            "#define A 1\n#undef A\n#ifdef __cplusplus\n#define A 1\n#else\n#define A 2\n#endif",
            {"A": "w.h: 1 -> 2 (the old one is only behind #ifdef __cplusplus now)"},
        ),
        ("#define A 1\n#ifdef __LP64__\n#undef A\n#endif", {"A": "w.h: #undef follows it now"}),
        ("#undef A\n#define A 1", {}),
        ("#ifdef OLD_API\n#define A 3\n#endif\n#undef A\n#define A 1", {}),
        ("#define A 1\n#ifdef OLD_API\n#undef A\n#endif", {}),
        ("#ifdef OLD_API\n#define A 3\n#undef A\n#endif\n#define A 1", {}),
    ],
)
def test_macro_that_is_undefined_again(new: str, expected: dict[str, str]) -> None:
    """Programs cannot use it, although its definition is still there."""
    assert details("#define A 1", new) == expected


@pytest.mark.parametrize(
    ("condition", "remark"),
    [
        ("", ""),
        ("#ifdef __LP64__", ""),
        # Only some programs get the new value.
        ("#ifdef __cplusplus", " (only behind #ifdef __cplusplus)"),
        ("#ifdef OLD_SWITCH", " (only behind #ifdef OLD_SWITCH)"),
        # None of those that exist does.
        ("#ifdef NEW_SWITCH", None),
        ("#ifdef __cplusplus\n#ifdef NEW_SWITCH", None),
        ("#ifndef A", None),
        ("#if LEVEL > 5", None),
        ("#if 0", None),
    ],
)
@pytest.mark.parametrize("undef", ["", "#undef A\n"])
def test_macro_that_gets_another_value(condition: str, undef: str, remark: str | None) -> None:
    """Without #undef, the compiler only warns about that."""
    old = "#define LEVEL 3\n#define A 1\n#ifdef OLD_SWITCH\nint get(void);\n#endif\n"
    new = f"{condition}\n{undef}#define A 2\n{'#endif' * condition.count('#')}".replace("#endif#", "#endif\n#")
    assert details(old, old + new) == ({} if remark is None else {"A": f"w.h: 1 -> 2{remark}"})


@pytest.mark.parametrize(
    ("condition", "is_known"),
    [
        ("#ifdef __cplusplus", True),
        ("#if __STDC_VERSION__ >= 202311L", True),
        ("#ifdef OLD_SWITCH", True),
        ("#ifdef NEW_SWITCH", False),
        ("#ifdef __cplusplus\n#ifdef NEW_SWITCH", False),
        ("#if 0", False),
    ],
)
@pytest.mark.parametrize("guard", ["#ifndef A", "#if !defined(A) && 1"])
def test_new_variant_in_front_of_a_default(guard: str, condition: str, *, is_known: bool) -> None:
    """The old one is only for programs that have none yet, and some of them get the new one first."""
    start = "#ifdef OLD_SWITCH\nint get(void);\n#endif\n"
    old = f"{start}{guard}\n#define A 1\n#endif"
    variant = f"{condition}\n#define A 2{'\n#endif' * condition.count('#if')}\n"
    words = " ".join(declarations.read(condition, "w.h").lines[0].words)
    expected = {"A": f"w.h: 1 -> 2 (only behind #{words})"} if is_known else {}
    assert details(old, variant + old) == expected
    # The same applies if the condition around the old one is new.
    assert details(f"{start}#define A 1", variant + old) == expected
    # Without the condition, the old one takes the place of the new one again.
    assert details("#define A 1", f"{variant}#define A 1") == {}
    # If the variant was there before, only its own value changes.
    changes = headers.compare(SAME, {"w.h": variant + old}, {"w.h": variant.replace("A 2", "A 3") + old}, NOTHING)
    assert [change.detail for change in changes] == (["w.h: 2 -> 3"] if condition != "#if 0" else [])
    # It can be in a header that this one includes, but not in any other one.
    files = {"/usr/include/w/w.h": f"#include <w/config.h>\n{old}", "/usr/include/w/config.h": "int level;"}
    for start, is_found in (("", is_known and "OLD" not in condition), ("//", False)):
        before = files | {"/usr/include/w/w.h": start + files["/usr/include/w/w.h"]}
        changes = headers.compare(SAME, before, before | {"/usr/include/w/config.h": f"{variant}int level;"}, NOTHING)
        assert {change.item for change in changes if KINDS[change.kind].level == "review"} == (
            {"A"} if is_found else set()
        )


def test_macro_that_gets_another_value_elsewhere() -> None:
    """Programs can come to another #if too, but not to another branch of the same one."""
    old = "#ifdef OLD_SWITCH\n#define A 1\n#endif"
    expected = {"A": "w.h: 1 -> 2 (only behind #ifdef __cplusplus)"}
    assert details(old, f"{old}\n#ifdef __cplusplus\n#undef A\n#define A 2\n#endif") == expected
    assert details(old, old.replace("#endif", "#elif defined(__cplusplus)\n#undef A\n#define A 2\n#endif")) == {}
    # This is only for programs that have no value yet.
    default = f"{old}\n#ifndef A\n#define A 2\n#endif"
    assert details(old, default) == {}
    assert details(default, default.replace("A 1", "A 3")) == {"A": "w.h: 1 -> 3"}
    # Another value can come back.
    assert details("#define A 2\n#undef A\n#define A 1", "#define A 1\n#undef A\n#define A 2") == {"A": "w.h: 1 -> 2"}
    # A macro can have different values for two lists in other files.
    lists = '#define A(name) name,\n#include "list.h"\n#define A(name) #name,\n#include "list.h"'
    assert details(lists, lists.replace("name,", "WIDGET_##name,", 1)).keys() == {"A"}


def test_value_that_was_undefined_again() -> None:
    """It is new for programs, also in another header."""
    old = {"a.h": "#define A 2\n#undef A\n#define A 1", "b.h": ""}
    changes = headers.compare(SAME, old, {"a.h": "", "b.h": "#define A 2"}, NOTHING)
    assert [change.detail for change in changes if change.kind == "macro-changed"] == ["a.h: 1 -> 2"]


def test_macro_for_the_header_itself() -> None:
    """If the header undefines it at the end, only what the header declares with it matters."""
    old = "#define GET(name) int get_##name(void);\nGET(a)\n#undef GET\n#define LEVEL 1\n#undef LEVEL"
    assert details(old, old.replace("LEVEL 1", "LEVEL 2")) == {}
    expected = "w.h, used by GET(a): "
    assert details(old, old.replace("int", "long"))["GET"].startswith(expected)
    assert details(old, old.replace("#undef GET", "")) == {}
    # What it declares is public, even if its own name is not.
    old = old.replace("GET", "_GET")
    assert details(old, old.replace("_GET(a)\n", "")).keys() == {"_GET(a)"}
    assert details(old, old.replace("int", "long"))["_GET"].startswith("w.h, used by _GET(a): ")


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("namespace v1 {}", "namespace v2 {}", "namespace v1 -> namespace v2"),
        ("{}", "namespace v1 {{ namespace v2 {} }}", "no namespace -> namespace v1::v2"),
        ("namespace v1::v2 {}", "namespace v1 {{ namespace v2 {} }}", ""),
        ("namespace v1 [[deprecated]] {}", "namespace v1 {}", ""),
        # Programs do not have to know about these.
        ("namespace v1 {}", "namespace v1 {{ inline namespace abi2 {} }}", ""),
        ("{}", "#pragma pack(push, 1)\n{}\n#pragma pack(pop)", "no #pragma pack -> #pragma pack(1)"),
        ("#pragma pack(4)\n{}", "#pragma pack(1)\n{}", "#pragma pack(4) -> #pragma pack(1)"),
        ("{}", "#pragma pack(push, 1)\n#pragma pack(pop)\n{}", ""),
        ("{}", "#pragma pack(1)\n#pragma pack()\n{}", ""),
        ("{}", "#ifdef OLD_API\n#pragma pack(1)\n#endif\n{}", ""),
    ],
)
def test_surroundings_of_a_type(old: str, new: str, expected: str) -> None:
    """Its name and its size depend on them, although its own words are the same."""
    texts = [
        text.replace("{}", "{{ struct item {{ int a; }}; }}" if "namespace" in text else "{}") for text in (old, new)
    ]
    before, after = (text.format("struct item { int a; };") for text in texts)
    assert details(before, after) == ({"item": f"w.h: {expected}"} if expected else {})


def test_names_in_two_namespaces() -> None:
    """If one of them disappears, the other one does not take its place."""
    old = "namespace a { struct item { int a; }; } namespace b { struct item { int b; }; }"
    new = "namespace b { struct item { long b; }; }"
    changes = headers.compare(SAME, {"w.h": old}, {"w.h": new}, NOTHING)
    assert {(change.kind, change.detail) for change in changes} == {
        ("declaration-gone", "w.h"),
        ("declaration-changed", "w.h: struct item { int b ; } ; -> struct item { long b ; } ;"),
    }


@pytest.mark.parametrize(
    ("before", "after", "is_same"),
    [
        ("#define A 2", "#define A 2", True),
        ("#ifdef OLD\n#define A 1\n#endif", "#ifdef OLD_API\n#define A 1\n#endif", True),
        ("#define A 1\n#undef A", "", False),
        # The pull request changes it once more, or for some programs.
        ("#define A 2", "#define A 3", False),
        ("#define A 2", "#ifdef __cplusplus\n#define A 3\n#else\n#define A 2\n#endif", False),
        ("#define A 2", "#ifdef __cplusplus\n#define A 2\n#else\n#define A 3\n#endif", False),
    ],
)
def test_difference_that_4_0_already_has(before: str, after: str, *, is_same: bool) -> None:
    """It is the same one if programs get the same, however the report describes it."""
    changes = [headers.compare(SAME, {"w.h": "#define A 1"}, {"w.h": text}, NOTHING) for text in (before, after)]
    assert changes[1]
    assert (changes[1] <= changes[0]) == is_same


def test_words_around_a_difference() -> None:
    """Each line shows what is around the change in its own header. What is close to each other is one change."""
    words = [f"int member_{number};" for number in range(30)]
    old = " ".join(["struct item {", *words, "};"])
    new = old.replace("member_9;", "other_9;").replace("member_10;", "other_10;").replace("int member_20;", "")
    [change] = headers.compare(SAME, {"w.h": old}, {"w.h": new}, NOTHING)
    lines = change.detail.splitlines()[1:]
    assert lines == [
        "- int member_8 ; int member_9 ; int member_10 ; int member_11 ;",
        "+ int member_8 ; int other_9 ; int other_10 ; int member_11 ;",
        "- member_18 ; int member_19 ; int member_20 ; int member_21 ;",
        "+ member_18 ; int member_19 ; int member_21 ;",
    ]
    for line in lines:
        assert line[2:] in " ".join({"-": old, "+": new}[line[0]].replace(";", " ;").split())


def test_difference_in_two_versions() -> None:
    """The version of the package can be a part of the new words. It does not make another difference."""
    published, *builds = (Package("w-devel", version, "1") for version in ("1.5.2", "1.6.3", "1.7.0"))
    old = {"w.h": '#define DIR "w-1.5.2"'}
    changes = [
        headers.compare((published, build), old, {"w.h": f'#define DIR "x-{build.version}"'}, NOTHING)
        for build in builds
    ]
    assert changes[0] == changes[1] != set()


def test_default_of_a_macro() -> None:
    """If two headers have one, it does not matter which of them a program includes."""
    default = "#ifndef LEVEL\n#ifdef EXPERIMENTAL\n#define LEVEL 99\n#else\n#define LEVEL 8\n#endif\n#endif\n"
    old = {"a.h": f"{default}#if LEVEL >= 10\nint get(void);\n#endif", "b.h": default}
    new = {"a.h": '#include "c.h"\n#if LEVEL >= 10\nint get(void);\n#endif', "b.h": default, "c.h": default}
    assert headers.compare(SAME, old, new, NOTHING) == set()


def test_macro_with_or_without_parameters() -> None:
    """Only the space behind its name tells them apart."""
    new = OLD.replace("WIDGET_TWICE(x)", "WIDGET_TWICE (x)")
    assert compare(OLD, new) == {("review", "macro-changed", "WIDGET_TWICE")}


@pytest.mark.parametrize(
    ("block", "end", "names"),
    [
        ("#ifdef A\nunion __align(16) __item {\n#else\nunion __item {\n#endif\nint a;\n};", "", ["__item"]),
        (
            "#ifdef A\n#ifdef B\nstruct item {\n#else\nstruct item {\n#endif\n#else\nstruct item {\n#endif",
            "\n};",
            ["item"],
        ),
        ("inline int get(void) {\n#ifdef A\nreturn 1; }\n#else\nreturn 2; }\n#endif", "", ["get", "get"]),
        ("int get(void)\n#ifdef A\n;\n#else\n{ return 1; }\n#endif", "", ["get", "get"]),
        ("#ifdef A\nstruct item {\n#endif\nint a;\n#ifdef A\n};\n#endif", "", ["item"]),
    ],
)
def test_block_that_several_branches_open(block: str, end: str, names: list[str]) -> None:
    """It is still one block, and what follows is not a part of it."""
    text = f"{block}{end}\nint last(void);\n"
    assert [item.name for item in declarations.parse(text, "w.h")] == [*names, "last"]
    assert compare("int last(void);\n", text) == {("listed", "header-added", name) for name in names if name[0] != "_"}
    assert compare(text, text.replace("last", "final")) == {
        ("review", "declaration-gone", "last"),
        ("listed", "header-added", "final"),
    }


def test_bracket_that_both_branches_close() -> None:
    """If programs do not see one of them, what follows is still outside of the bracket."""
    start = "#define HAVE_T 1\nstruct item {\nint (*start)(void *context,\n"
    old = f"{start}#ifdef HAVE_T\nint (*done)(void *));\n#else\nvoid *(*done)(void *));\n#endif\n}};\nint get(int a);\n"
    plain = f"{start}int (*done)(void *));\n}};\nint get(int a);\n"
    assert compare(plain, old) == set()
    assert compare(old, old.replace("get", "put")) == {
        ("review", "declaration-gone", "get"),
        ("listed", "header-added", "put"),
    }


def test_brackets_do_not_add_up() -> None:
    """Nobody knows what is in the rest of such a header, so any change in it counts, and the report says so."""
    old = "int get(void);\nstruct __item {\nint a;\nint last(void);\n"
    [change] = headers.compare(SAME, {"w.h": old}, {"w.h": old.replace("last", "final")}, {"last"}.__contains__)
    assert (change.kind, change.item) == ("declaration-changed", "struct __item { int a ; int last ( void ) ;")
    assert headers.count({"w.h": old}).endswith("1 other declaration, and the end of 1 header only as a whole")
    extra = [item.name for item in declarations.parse("int a);\nint get(void) { exit(1); }\nint put(void);", "w.h")]
    assert extra == ["a", "get", "put"]


@pytest.mark.parametrize(
    "macro",
    ["G_BEGIN_DECLS", "_XFUNCPROTOBEGIN", "SEC_BEGIN_PROTOS /* C++ */", 'WARNING_DISABLE("-Wall")', "MODE_START()"],
)
def test_macro_in_front_of_a_declaration(macro: str) -> None:
    """If it stands alone in its line, it has nothing to do with the declaration behind it."""
    old = f"{macro}\nint get(void);\n"
    assert compare(old, old.replace("int get", "int put(int);\nint get")) == {("listed", "header-added", "put")}
    is_c = "PROTO" in macro or "DECLS" in macro
    assert compare(old, "int get(void);\n") == ({("review", "linkage-lost", "get")} if is_c else set())
    block = f"{macro}\nnamespace a {{\nint get(void);\nint put(void);\n}}"
    assert [item.name for item in declarations.parse(block, "w.h")][-2:] == ["get", "put"]


BLOCK = '#ifdef __cplusplus\nextern "C" {\n#endif\n%s\n#ifdef __cplusplus\n}\n#endif\n'
C_MACROS = """
#ifdef __cplusplus
#define DEMO_BEGIN extern "C" {
#define DEMO_END }
#define DEMO_EXTERN extern "C"
#else
#define DEMO_BEGIN
#define DEMO_END
#define DEMO_EXTERN extern
#endif
#define DEMO_API DEMO_EXTERN __attribute__((visibility("default")))
#define DEMO_PLAIN __attribute__((visibility("default")))
"""
LOST = {("review", "linkage-lost", "demo")}
CHANGED = {("review", "declaration-changed", "demo")}


@pytest.mark.parametrize(
    ("new", "is_lost"),
    [
        ("int demo(int);", True),
        ("extern int demo(int);", True),
        (BLOCK % "int other(int);" + "int demo(int);", True),
        (BLOCK % "int other(int);\nstruct demo;" + "int demo(int);", True),
        (BLOCK % 'extern "C++" int demo(int);', True),
        ("G_BEGIN_DECLS\nint other(int);\nG_END_DECLS\nint demo(int);", True),
        ('G_BEGIN_DECLS\nextern "C++" int demo(int);\nG_END_DECLS', True),
        ('G_BEGIN_DECLS\nextern "C++" {\nint demo(int);\n}\nG_END_DECLS', True),
        (C_MACROS + "DEMO_PLAIN int demo(int);", True),
        ((BLOCK % "int demo(int);").replace("ifdef __cplusplus", "ifdef DEMO_FOR_CPP"), True),
        ((BLOCK % "int demo(int);").replace("ifdef __cplusplus", "if defined(__cplusplus) && defined(DEMO_CPP)"), True),
        ('extern "C" int demo(int);', False),
        ('#ifdef __cplusplus\nextern "C" int demo(int);\n#else\nint demo(int);\n#endif', False),
        ('#ifdef __cplusplus\nextern "C"\n#else\nextern\n#endif\nint demo(int);', False),
        ('#ifndef __cplusplus\nextern\n#else\nextern "C"\n#endif\nint demo(int);', False),
        ('extern "C" {\nnamespace demos {}\nint demo(int);\n}', False),
        ((BLOCK % "int demo(int);").replace("{\n", "{\n#else\n#include <stdbool.h>\n", 1), False),
        ((BLOCK % "int demo(int);").replace("ifdef __cplusplus", "if defined(__cplusplus) && !defined(NO_C)"), False),
        ("__BEGIN_DECLS\nint demo(int);\n__END_DECLS", False),
        ("G_BEGIN_DECLS\nG_GNUC_BEGIN_IGNORE\nint other(int);\nG_GNUC_END_IGNORE\nint demo(int);", False),
        (C_MACROS + "DEMO_BEGIN\nint demo(int);\nDEMO_END", False),
        (C_MACROS + "DEMO_EXTERN int demo(int);", False),
        (C_MACROS + "DEMO_API int demo(int);", False),
        (C_MACROS + "#define demo_public DEMO_API\ndemo_public int demo(int);", False),
    ],
)
def test_function_loses_its_c_linkage(new: str, *, is_lost: bool) -> None:
    """C++ programs then look for another symbol. The library is the same, so its export does not matter."""
    old = {"w.h": BLOCK % "int demo(int);"}
    for is_compared in ({"demo"}.__contains__, NOTHING):
        changes = headers.compare(SAME, old, {"w.h": new}, is_compared)
        found = {(KINDS[change.kind].level, change.kind, change.item) for change in changes}
        assert {entry for entry in found if entry[0] != "listed"} == (LOST if is_lost else set())


@pytest.mark.parametrize(
    "new",
    ["OTHER_API int demo(int);", BLOCK % "DEMO_EXPORT(int, demo, (int));", BLOCK % "DEMO_EXPORT(int, demo, (int))"],
)
def test_c_linkage_that_nobody_can_see(new: str) -> None:
    """Macros of other packages can contain it, and others can declare a function."""
    assert ("review", "linkage-lost", "demo") not in compare(BLOCK % "int demo(int);", new)


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        # This macro was there before, so it does not take the place of the block.
        (BLOCK % "OTHER_API int demo(int);", "OTHER_API int demo(int);", LOST),
        (BLOCK % "namespace a { int demo(int); }", "namespace a { int demo(int); }", LOST),
        ('#ifdef __cplusplus\nextern "C"\n#else\nextern\n#endif\nint demo(int);', "extern int demo(int);", LOST),
        ('#ifndef __cplusplus\nextern\n#else\nextern "C"\n#endif\nint demo(int);', "extern int demo(int);", LOST),
        (BLOCK % "DEMO_EXPORT(int, demo, (int));", "DEMO_EXPORT(int, demo, (int));", LOST),
        # Then it is no function of the library any more, which is a difference of its own.
        (BLOCK % "int demo(int);", "static inline int demo(int a) { return a; }", CHANGED),
        # Such a function gets its body somewhere else in the header, and only with extern the library has it too.
        ("extern inline int demo(int);", "inline int demo(int);", CHANGED),
        (BLOCK % "int demo(int);", "#define demo(a) (a)", CHANGED),
        # Not every macro is about the linkage, and some have the name of a keyword for very old compilers.
        (
            "#ifdef DEMO_OLD_COMPILER\n#define const\n#endif\nconst char *demo(int);",
            "#ifdef DEMO_OLD_COMPILER\n#define const\n#endif\nchar *demo(int);",
            CHANGED,
        ),
        (
            "#define COLD __attribute__((cold))\nint demo(int);",
            "#define COLD __attribute__((cold))\nCOLD int demo(int);",
            CHANGED,
        ),
    ],
)
def test_other_changes_of_a_c_function(old: str, new: str, expected: set[tuple[str, str, str]]) -> None:
    """Each change counts once, and as what it is."""
    assert compare(old, new) == expected


@pytest.mark.parametrize(
    "text",
    [
        "struct demo;",
        "struct demo { int a; };",
        "extern int demo;",
        "extern int (*demo)(int);",
        "int _demo(int);",
        "typedef int demo(int);",
        "static inline int demo(int a) { return a; }",
        "#ifndef __cplusplus\nint demo(int);\n#endif",
        "#ifdef __cplusplus\nint other(int);\n#else\nint demo(int);\n#endif",
    ],
)
def test_c_linkage_does_not_matter(text: str) -> None:
    """Only functions have other names in C++, and not all of them are for C++ programs."""
    assert compare(BLOCK % text, text) - {("review", "linkage-lost", "other")} == set()
    assert compare(text, text) == set()


def test_macro_loses_the_c_linkage() -> None:
    """All functions behind it lose it too."""
    old = C_MACROS + "DEMO_API int demo(int);\nDEMO_PLAIN int other(int);"
    new = old.replace('EXTERN extern "C"', "EXTERN extern")
    assert compare(old, new) == LOST | {("review", "macro-changed", "DEMO_EXTERN")}


def test_c_linkage_in_two_headers() -> None:
    """Each header counts for itself, unless a function moves."""
    kept, lost = BLOCK % "int demo(int);", "int demo(int);"
    packages = (SAME[0], Package("widget-devel", "9.8", "1"))

    def find(old: tuple[str, str], new: tuple[str, str]) -> list[tuple[str, str]]:
        before, after = (
            {f"/usr/include/w-{version}/{name}.h": text for name, text in zip("ab", texts, strict=True)}
            for version, texts in (("9.7", old), ("9.8", new))
        )
        return sorted((change.kind, change.detail) for change in headers.compare(packages, before, after, NOTHING))

    assert find((kept, kept), (lost, kept)) == [("linkage-lost", "/usr/include/w-9.7/a.h")]
    assert find((kept, lost), (kept, lost)) == []
    assert find((kept, ""), ("", kept)) == []
    assert find((kept, ""), ("", lost)) == [("linkage-lost", "/usr/include/w-9.7/a.h")]


def test_macro_as_the_type_of_a_function() -> None:
    """The name can be in the next line. Then it is as if both were in one line."""
    old = "API(int)\nget(int a);\nAPI(int *)\n*put(void);\nAPI(int)\nsize(void);\nAPI(long)\ncount(void);\n"
    assert [item.name for item in declarations.parse(old, "w.h")] == ["get", "put", "size", "count"]
    assert compare(old, old.replace(")\n", ") ")) == set()
    assert details(old, old.replace("API(int)", "API(long)", 1)).keys() == {"get"}
    other = 'DECLARE(Item)\n__attribute__((cold)) void get(void);\nDECLARE(Other)\nSTART(x)\nstatic_assert(1, "");\n'
    assert [item.name for item in declarations.parse(other, "w.h")][:4] == [
        "DECLARE(Item)",
        "get",
        "DECLARE(Other)",
        "START(x)",
    ]


def test_macro_that_declares_something() -> None:
    """It counts like any other declaration, but an annotation in front of it does not."""
    old = "DEFINE_CLEANUP (Widget,\n  widget_free)\nWIDGET_API\nDECLARE_TYPE(Item)\nint get(void);\n"
    names = ["DEFINE_CLEANUP(Widget, widget_free)", "DECLARE_TYPE(Item)", "get"]
    assert [item.name for item in declarations.parse(old, "w.h")] == names
    assert compare(old, old.partition("widget_free)")[2]) == {("review", "declaration-gone", names[0])}
    assert compare(old, old.replace("WIDGET_API", "WIDGET_NEW_API")) == set()
    event = "EVENT_BEGIN(Click)\nint x;\nEVENT_END(Click)\nEVENT_BEGIN(Move)\nint x;\nEVENT_END(Move)\n"
    gone = {("review", "declaration-gone", f"EVENT_{end}(Click)") for end in ("BEGIN", "END")}
    assert compare(event, event.partition("EVENT_END(Click)\n")[2]) == gone


def test_semicolon_behind_a_macro() -> None:
    """It makes no difference, unless the macro is a type."""
    old = "WIDGET_API(int, get, (int a))\n"
    assert compare(old, old.replace("))", "));")) == set()
    old = "LONG (*HANDLER)(INT);\nBOOL READ(INT a);\nextern ALIGNED(8) level;\n"
    assert [item.name for item in declarations.parse(old, "w.h")] == ["HANDLER", "READ", "level"]
    assert details(old, old.replace("BOOL", "LONG")).keys() == {"READ"}


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ('DEPRECATED_VAR("since 3", API int get(int a));', "get"),
        ("DEPRECATED(API int get(int a));", "get"),
        ("static inline NORETURN(void get(int a)) { exit(a); }", "get"),
        ("EXPORT(17, int, get, (int a, int b));", "get"),
        ("FUNC(get, int, (int a))", "get"),
        ("FUNC(get, char *, (int a))", "get"),
        ("extern int get PARAMS((int a));", "get"),
        ("static struct item get = INIT(int a);", "get"),
        (
            "ASSERT(aligned, sizeof(int a) == (2 * sizeof(int)));",
            "ASSERT(aligned, sizeof (int a) == (2 * sizeof (int)))",
        ),
        ("AUTOPTR(int a, get)", "AUTOPTR(int a, get)"),
    ],
)
def test_function_that_a_macro_declares(text: str, name: str) -> None:
    """It goes by its own name. If a library exports it, another check compares it."""
    new = text.replace("int a", "long a")
    assert [item.name for item in declarations.parse(f"{text}\nint put(void);", "w.h")] == [name, "put"]
    assert details(text, new).keys() == {name}
    is_reported = bool(headers.compare(SAME, {"w.h": text}, {"w.h": new}, {"get"}.__contains__))
    assert is_reported == (name != "get" or "{" in text)


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("inline void name(int a = 3) { use(a); }", "inline"),
        ("template <typename T, typename = enable_if_t<(sizeof(T) > 3)>> void name(T a) { use(a); }", "inline"),
        ("bool name(const item& a, bool b = a == 3) { return b; }", "inline"),
        ("inline name::name(int a) : base<int>{a}, a_{a}, b_(a) { use(a); }", "inline"),
        ("inline name::name(int a) noexcept : a_(a), b_{} {}", "inline"),
        ("inline int item::name() const { return item{1}.get(); }", "inline"),
        ("inline auto name(int a) -> item<int> { return a; }", "inline"),
        ("static inline const char (*name(int a))[8] { return items[a]; }", "other"),
        ("BOOL NAME(int a) NOTHROW { return a; }", "inline"),
        ("ALIGNED(8) struct name { int a; };", "type"),
        ("typedef ARRAY(int) name;", "type"),
        ("struct item name(int a) { return items[a]; }", "inline"),
        ("struct ALIGNED(8) name { int a; };", "type"),
        ("virtual int name(int a) = 0;", "other"),
        ("constexpr auto name = [](int a) { return a; };", "other"),
        ("static const struct option name[] = { { 1, 2 } };", "other"),
        ("static UNUSED(const) item name = make(1, 2);", "other"),
        ("extern struct item name;", "other"),
        ("int name(const char *a, ...) _printf_(2, 3);", "other"),
        ("extern API(int) name(int a) nonnull(1);", "other"),
        ("Old(3.7) Api(int) name(int a);", "other"),
        ("void name(int a) never_returns();", "other"),
        ("NAME { first, _last };", "other"),
        ("extern uint64_t name __aligned(8);", "other"),
        ("EXT const char *const name[] INIT({1, 2});", "other"),
        ("ALIGNED_BEGIN(8) typedef struct _name { int a; } name ALIGNED_END(8);", "type"),
        ("typedef struct _name { int a; } name, *name_pointer;", "type"),
        ("typedef std::map<const char *, struct item> name;", "type"),
        ("item name(int a, item b = {});", "other"),
        ("template <typename T, bool B = (sizeof(T) > 8)> struct name { int a = 1; };", "type"),
        ("extern item *name __used;", "other"),
        ("typedef struct { int a; } name __aligned(8);", "type"),
        ("typedef uint64_t name __used;", "type"),
        ("struct item *name;", "other"),
        ("using name = struct item;", "other"),
        ("struct API name;", "type"),
        ("extern template class API name<int *>;", "type"),
        ("template <> struct name<item *> : base<item *> { int a = 3; };", "type"),
    ],
)
def test_where_a_declaration_ends(text: str, kind: str) -> None:
    """A default argument is no value. A function that is new behind it does not change the one before."""
    names = [(item.kind, item.name.lower()) for item in declarations.parse(f"{text}\nint more(void);", "w.h")]
    assert names == [(kind, "name"), ("other", "more")]
    assert details(text, f"{text}\nint more(void);") == {}


def test_lines_that_declare_something() -> None:
    """A macro without a semicolon does not belong to the next one, even if that is not all in capitals."""
    old = "DECLARE_STACK(item)\nDECLARE_FUNCTIONS_only(item)\nint get(void);"
    names = ["DECLARE_STACK(item)", "DECLARE_FUNCTIONS_only(item)", "get"]
    assert [item.name for item in declarations.parse(old, "w.h")] == names
    assert details(old, old.replace("DECLARE_FUNCTIONS_only(item)", "")).keys() == {names[1]}
    assert details("DEPRECATED_FOR(set() and put())\nint get(void);", "int get(void);") == {}
    assert details("ATTR_FORMAT(printf, 1, 2)\nint get(void);", "int get(void);") == {}
    for line in ("STD_ATTRIBUTE_DEF(width, float)", 'DEPRECATED("since 3", inline int width() { return 1; })'):
        assert len(details(f"{line}\nint get(void);", "int get(void);")) == 1


def test_type_that_a_macro_names() -> None:
    """The name that programs know can be in the arguments of a macro."""
    old = "typedef enum _AS_LONG(level) {\nLOW = 1,\n} level;\nint get(level a);"
    assert [item.name for item in declarations.parse(old, "w.h")] == ["level", "get"]
    assert details(old, old.replace("LOW = 1", "LOW = 2")).keys() == {"level"}
    old = "struct _ItemClass { int (*get)(void); };\nG_DECLARE_DERIVABLE_TYPE(Item, item, WIDGET, ITEM, GObject)"
    user = "used by G_DECLARE_DERIVABLE_TYPE(Item, item, WIDGET, ITEM, GObject)"
    assert details(old, old.replace("int", "long"))["_ItemClass"].startswith(f"w.h, {user}: ")
    assert details(old.replace("_Item", "_Other"), old.replace("_Item", "_Other").replace("int", "long")) == {}


def test_type_of_a_function_on_its_own_line() -> None:
    """It belongs to the function, also if a macro surrounds the parameters."""
    old = "LDAP_F( int )\nldap_get LDAP_P((\nint a));\nLDAP_F( int )\nldap_put LDAP_P((int a));"
    assert [item.name for item in declarations.parse(old, "w.h")] == ["ldap_get", "ldap_put"]
    assert details(old, old.replace("LDAP_F( int )", "LDAP_F( long )", 1)).keys() == {"ldap_get"}


def test_several_names_in_one_declaration() -> None:
    """Each of them counts on its own."""
    old = "extern API const item *get(int a), put(int a) PURE, *all[4];\ntypedef struct _item item, *item_ref;"
    found = [(item.name, item.text) for item in declarations.parse(old, "w.h")]
    assert found == [
        ("get", "API const item * get ( int a ) ;"),
        ("put", "API const item put ( int a ) PURE ;"),
        ("all", "extern API const item * all [ 4 ] ;"),
        ("item", "typedef struct _item item ;"),
        ("item_ref", "typedef struct _item * item_ref ;"),
    ]
    assert details(old, old.replace("*all[4]", "more(void), *all[4]")) == {}
    without = headers.compare(
        SAME, {"w.h": old}, {"w.h": old.replace(" put(int a) PURE,", "")}, {"get", "put"}.__contains__
    )
    assert {(change.kind, change.item) for change in without} == {("declaration-gone", "put")}
    values = "A = 1, B = 2, C = 3"
    assert [item.text for item in declarations.parse(values, "w.h")] == ["A = 1", "B = 2", "C = 3"]
    assert [item.text for item in declarations.parse("A, B, (A | B),", "w.h")] == ["A , B , ( A | B ) ,"]


def test_type_that_a_macro_starts() -> None:
    """It has no name in front of its body. A word in the body is none."""
    old = "CATALOG(item) ROW {\nint a;\n#ifdef OLD_SWITCH\nint b[1] VALUE(_null_);\n#endif\n} FormData_item;"
    assert [item.name for item in declarations.parse(old, "w.h")] == ["CATALOG", "FormData_item"]
    assert details(old, old.replace("int b[1] VALUE(_null_);", "")).keys() == {"CATALOG"}


def test_rest_of_a_block() -> None:
    """What has no end of its own ends with the block, and does not disappear."""
    old = "namespace a {\nint get(void);\nLAST_LINE\n}\nint put(void);"
    found = [(item.name, item.namespace) for item in declarations.parse(old, "w.h")]
    assert found == [("get", "a"), ("LAST_LINE", "a"), ("put", "")]
    assert details(old, old.replace("LAST_LINE", "")).keys() == {"LAST_LINE"}


def test_macro_that_starts_a_function() -> None:
    """Its body can be in the next line. What follows is not a part of it."""
    text = "DEFINE_FUNCTION(get)\n{\nreturn 1;\n}\nint last(void);\n"
    assert [(item.kind, item.name) for item in declarations.parse(text, "w.h")] == [
        ("inline", "DEFINE_FUNCTION"),
        ("other", "last"),
    ]


@pytest.mark.parametrize("macro", ["PACK_BEGIN(4)", "ALIGNED(8)", "WIDGET_API"])
def test_macro_that_belongs_to_a_declaration(macro: str) -> None:
    """It can change how the type behind it is stored. A bare word can also be the type of a function."""
    old = f"{macro}\nstruct item {{ int a; }};\n"
    assert compare(old, old.replace(macro, "")) == {("review", "declaration-changed", "item")}


def test_header_disappears() -> None:
    """A definition may move to another header, but not the header that programs include."""
    changes = headers.compare(SAME, {"old.h": OLD}, {"new.h": OLD}, EXPORTED.__contains__)
    assert {(change.kind, change.item) for change in changes} == {("header-gone", "old.h")}


def test_header_that_is_a_link() -> None:
    """It has no text of its own, but programs include it by this name."""
    file, link = "/usr/include/w.h", "/usr/include/w/w.h"
    old = {file: "int get(void);", link: None}
    assert headers.compare(SAME, old, old, NOTHING) == set()
    assert headers.compare(SAME, old, {file: old[file], link: old[file]}, NOTHING) == set()
    changes = headers.compare(SAME, old, {file: old[file]}, NOTHING)
    assert {(change.kind, change.item) for change in changes} == {("header-gone", link)}
    assert headers.count(old) == headers.count({file: old[file]}).replace("1 header ", "2 headers ")


PLACES = ("/usr/include/w-9.7/a.h", "/usr/include/w-9.7/b.h")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("#define LEVEL 6", "#define LEVEL 10"),
        ("typedef int level;", "typedef long level;"),
        ("struct level { int a; };", "struct level { long a; };"),
        ("static inline int level(int a) { return a; }", "static inline int level(int a) { return -a; }"),
    ],
)
def test_same_definition_in_two_headers(old: str, new: str) -> None:
    """If only one of them changes, the old words are still in the other one. A program can include either."""
    packages = (Package("w-devel", "9.7", "5"), Package("w-devel", "9.8", "1"))
    first, second = PLACES

    def changed(*texts: str) -> set[str]:
        """Compare with the next version of both headers. Return the headers with a finding."""
        after = {path.replace("9.7", "9.8"): text for path, text in zip(PLACES, texts, strict=True)}
        changes = headers.compare(packages, dict.fromkeys(PLACES, old), after, NOTHING)
        return {change.detail.partition(":")[0] for change in changes if KINDS[change.kind].level != "listed"}

    assert changed(old, new) == {second}
    assert changed(new, old) == {first}
    assert changed(new, new) == {first, second}
    assert changed(old, "") == changed(old, old) == set(), "It may also only be in one of them"
    # What the other header had is new here too.
    before = {first: old, second: new}
    changes = headers.compare(SAME, before, dict.fromkeys(PLACES, new), NOTHING)
    words = [declarations.parse(text, "a.h")[0].text for text in (old, new)]
    assert [change.detail for change in changes] == [f"{first}: {' -> '.join(words)}"]


def test_variant_that_moves_to_another_header() -> None:
    """Its name is still there, but only as something that was there before too."""
    a, b = "void get(int);", "void get(long);"
    first, second = PLACES
    assert headers.compare(SAME, {first: f"{a}\n{b}", second: ""}, {first: a, second: b}, NOTHING) == set()


def test_names_in_cpp() -> None:
    """Each declaration ends where it should and gets the name that people know it by."""
    text = """
    template <> inline int get<char>() { return 1; }
    template <> inline int get<std::vector<int>>() noexcept(true) { return 2; }
    class API item : public base { int a; };
    inline item::item(int x) : base(x), a(x) { }
    extern void (*hook)(int);
    int (*handler(int number))(int);
    bool operator==(const item &, const item &);
    void old() throw();
    unsigned int NUMBER_OF_CODES = 5;
    template <class T> constexpr bool is_small = false;
    extern char names[5] API;
    extern int level API;
    extern "C" int (print)(const char *, ...) throw();
    template <> struct hash<unsigned int> final : public base<int> { int a; };
    struct ALIGNED(16) __attribute__((packed)) table { int a; };
    struct item (*table_new)(int);
    struct item table_get(int) NOTHROW { return first; }
    extern template class stream<char>;
    extern "C++" { struct inner { int a; }; }
    typedef void __handler(int);
    typedef item (API *item_new)(int);
    typedef void (item::*method)(int);
    int (API *callback)(void);
    int API print_to(FILE *stream);
    typedef int API reader(FILE *stream);
    typedef void (API_ENTRY_PTR loader)(int number);
    """
    names = [definition.name for definition in declarations.parse(text, "a.h")]
    functions = ["get", "get", "item", "item", "hook", "handler", "operator==", "old"]
    variables = ["NUMBER_OF_CODES", "is_small", "names", "level"]
    types = [
        "hash",
        "table",
        "table_new",
        "table_get",
        "stream",
        "inner",
        "__handler",
        "item_new",
        "method",
        "callback",
        "print_to",
        "reader",
        "loader",
    ]
    assert names == [*functions, *variables, "print", *types]


@pytest.mark.parametrize(
    "helper",
    [
        "static inline int __helper(int __x) { return __x; }",
        "static inline __attribute__((__always_inline__)) int __helper(int __x) { return __x; }",
        "static inline int HELPER(int __x) { return __x; }",
        "__inline double __NTH(helper(const char *__x)) { return 0; }",
        "template <class T> T __helper(T, T) noexcept;",
    ],
)
def test_internal_function_ends_before_the_next_one(helper: str) -> None:
    """Otherwise, a change in the public function behind it could count as internal."""
    old = f"{helper}\nstatic inline int widget_ok(int __x) {{ return __x > 0; }}"
    assert compare(old, old.replace("> 0", ">= 0")) == {("review", "inline-changed", "widget_ok")}


def test_function_becomes_a_macro() -> None:
    """The words of both have nothing in common, so the report only says what happened."""
    new = OLD.replace("int widget_helper(int);", "#define widget_helper(x) _Generic((x), int: helper_int)(x)")
    changes = headers.compare(SAME, {"w.h": OLD}, {"w.h": new}, NOTHING)
    found = {change.item: change.detail for change in changes if change.kind == "declaration-changed"}
    assert found == {"widget_helper": "w.h: was a declaration and is a macro now"}


def test_two_variants_that_change_in_the_same_way() -> None:
    """Both count for what 4.0 already has, but the report says it only once."""
    old = "#ifdef __cplusplus\n#define same(a, b) equal(&a, &b)\n#else\n#define same(a, b) equal(a, b)\n#endif"
    changes = headers.compare(SAME, {"w.h": old}, {"w.h": "inline int same(int a, int b) { return a == b; }"}, NOTHING)
    assert [change.kind for change in changes] == ["macro-changed", "macro-changed"]
    [finding] = group(changes)
    assert finding.items == [("same", "w.h: was a macro and is an inline function now")]


def test_same_name_in_two_headers() -> None:
    """C++ namespaces allow that. Each one has to be compared with its own successor."""
    old = {"a.h": "namespace a { struct item { int a; }; }", "b.h": "namespace b { struct item { int b; }; }"}
    new = {path: text.replace("int", "long") for path, text in old.items()}
    found = {change.detail for change in headers.compare(SAME, old, new, NOTHING)}
    assert found == {
        "a.h: struct item { int a ; } ; -> struct item { long a ; } ;",
        "b.h: struct item { int b ; } ; -> struct item { long b ; } ;",
    }


def test_version_of_the_package_is_no_difference() -> None:
    """Paths, texts and names may contain it. libpng declares a type like the one here."""

    def header(version: str) -> dict[str, str]:
        name = version.replace(".", "_")
        return {f"/usr/include/w-{version}/w.h": f'#define DIR "w-{version}"\ntypedef char *w_version_{name};'}

    packages = (Package("w-devel", "1.6.58", "1"), Package("w-devel", "1.6.59", "1"))
    assert headers.compare(packages, header("1.6.58"), header("1.6.59"), NOTHING) == set()


def test_number_that_only_looks_like_the_version() -> None:
    """If nothing changed, it is no difference, whatever the version is."""
    packages = (Package("w-devel", "83", "1"), Package("w-devel", "85", "1"))
    old = {"/usr/include/w-83/w.h": "#define LIMIT 83\n#define VERSION 83\ntypedef char w_83[83];"}
    old["/usr/include/w-85/w.h"] = ""
    new = {path: text.replace("VERSION 83", "VERSION 85") for path, text in old.items()}
    assert headers.compare(packages, old, new, NOTHING) == set()


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        # A part of the version, and all of it in one number.
        ("130", "133", True),
        ("(3 << 16) | (130 << 8)", "(3 << 16) | (133 << 8)", True),
        ("0x038200", "0x038500", True),
        ("43000", "43300", True),
        ("3130000L", "3133000L", True),
        # Something else changes, or not in the same way.
        ("130", "131", False),
        ("130", "133 + 1", False),
        ("(130 << 2)", "(133 << 3)", False),
        ("133", "130", False),
        # A single digit can be a coincidence.
        ("5", "6", False),
        ("(130)", "(133)", True),
    ],
)
def test_value_that_follows_the_version(old: str, new: str, *, expected: bool) -> None:
    """The name of a macro does not always tell that it has a version. nss has NSS_VMINOR, for example."""
    packages = (Package("nss-devel", "3.130.0.5", "1"), Package("nss-devel", "3.133.0.6", "1"))
    texts = [{"a.h": f"#define LEVEL {value}"} for value in (old, new)]
    [change] = headers.compare(packages, texts[0], texts[1], NOTHING)
    assert change.kind == ("version-macro" if expected else "macro-changed")
