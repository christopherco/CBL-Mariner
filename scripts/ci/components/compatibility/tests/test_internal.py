# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test which broken functions count as internal. If there is any doubt, they do not."""

from __future__ import annotations

import internal
import pytest
from elf import Elf
from rules import Finding

HEADER = 'int a_open(int);\n#define a_log(...) a_print("a", ##__VA_ARGS__)\n'
PASTES = "#define A(name) a_ ## name\nint A(open)(int);\n"
CLASS = "namespace a { class Tool { void run(); }; void help(); }\n"
# These are methods of classes in the namespace a: run() and stop() of Tool and of Part.
TOOL_RUN, TOOL_STOP, PART_RUN, PART_STOP = (
    "_ZN1a4Tool3runEv",
    "_ZN1a4Tool4stopEv",
    "_ZN1a4Part3runEv",
    "_ZN1a4Part4stopEv",
)
PART_START, PART_END = "_ZN1a4PartC1Ev", "_ZN1a4PartD1Ev"
LOCK = ".gomp_critical_user_a_open"
LIBRARY: tuple[str, str] = ("a-libs", "liba.so.1")
GONE, CHANGED, INTERNAL = "symbol-gone", "abi-incompatible", "internal-changed"


def finding(kind: str, *symbols: str, users: dict[str, list[str]] | None = None) -> Finding:
    """Describe a broken library. A change of a type is only reported once, at the first function that it reaches."""
    items = [(symbol, "") for symbol in symbols] if kind == GONE else [(f"function int {symbols[0]}(a*)", "a grew")]
    return Finding(kind, *LIBRARY, items, sorted(symbol.partition("@")[0] for symbol in symbols), users or {})


@pytest.mark.parametrize(
    ("found", "header", "versioned", "expected"),
    [
        (finding(GONE, "a_open"), HEADER, set(), {GONE: 1}),
        (finding(GONE, "init_list"), HEADER, set(), {INTERNAL: 1}),
        (finding(GONE, "a_open", "init_list", "init_map"), HEADER, set(), {GONE: 1, INTERNAL: 2}),
        # Another package imports it.
        (finding(GONE, "init_list", users={"b": ["init_list"]}), HEADER, set(), {GONE: 1}),
        # The library lists what it exports.
        (finding(GONE, "init_list@LIBA_1"), HEADER, {"init_list"}, {GONE: 1}),
        # The name can be there in parts, or there is nothing to look at.
        (finding(GONE, "init_list"), HEADER + PASTES, set(), {GONE: 1}),
        (finding(GONE, "init_list"), "", set(), {GONE: 1}),
        # For a method, the class has to be there too. If names are built out of parts, only both together are certain.
        (finding(GONE, TOOL_RUN, TOOL_STOP, PART_RUN, PART_STOP), CLASS, set(), {GONE: 1, INTERNAL: 3}),
        (finding(GONE, TOOL_RUN, TOOL_STOP, PART_RUN, PART_STOP), CLASS + PASTES, set(), {GONE: 3, INTERNAL: 1}),
        (finding(GONE, PART_RUN), CLASS + "class Part;", set(), {GONE: 1}),
        (finding(CHANGED, PART_RUN, TOOL_STOP), CLASS, set(), {INTERNAL: 1}),
        (finding(CHANGED, PART_RUN, TOOL_RUN), CLASS, set(), {CHANGED: 1}),
        # No program can write such a name.
        (finding(GONE, LOCK), HEADER + PASTES, set(), {INTERNAL: 1}),
        (finding(GONE, LOCK), "", set(), {INTERNAL: 1}),
        # The name of a constructor is only another proof if it is not the name of the class.
        (finding(GONE, PART_START, PART_END), CLASS, set(), {INTERNAL: 2}),
        (finding(GONE, PART_START, PART_END), CLASS + PASTES, set(), {GONE: 2}),
        # A Fortran compiler makes other names than those in the source.
        (finding(GONE, "init_list_", "__init_MOD_list", "init_map"), HEADER, set(), {GONE: 2, INTERNAL: 1}),
        # A C++ name can end like that too.
        (finding(GONE, "_ZN1a4Part6count_E"), CLASS, set(), {INTERNAL: 1}),
        # A changed type has to stay out of reach of all public functions.
        (finding(CHANGED, "init_list", "init_map"), HEADER, set(), {INTERNAL: 1}),
        (finding(CHANGED, "init_list", "a_open"), HEADER, set(), {CHANGED: 1}),
        (finding(CHANGED, "init_list", "init_map"), HEADER, {"init_map"}, {CHANGED: 1}),
        (finding("abi-changed", "init_list"), HEADER, set(), {"abi-changed": 1}),
    ],
)
def test_internal_functions(found: Finding, header: str, versioned: set[str], expected: dict[str, int]) -> None:
    """A function is internal if no header mentions it, nobody uses it and it has no version."""
    interface = Elf("liba.so.1", "", frozenset(f"{name}@LIBA_1" for name in versioned))
    vocabulary = internal.vocabulary([("a.h", header)] if header else [])
    result = internal.set_apart([found], lambda _: vocabulary, {LIBRARY: interface})
    assert {entry.kind: len(entry.items) for entry in result} == expected


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        (finding(CHANGED, "a_test"), "abi-internal"),
        (finding("abi-changed", "a_test"), "abi-internal"),
        (finding(CHANGED, "a_test", users={"b": ["a_test"]}), CHANGED),
        (finding(CHANGED, "a_test", "a_open"), CHANGED),
        (finding(CHANGED, "a_both"), CHANGED),
    ],
)
def test_changed_types_of_private_symbols(found: Finding, expected: str) -> None:
    """They only count if another package imports one of the symbols that the change reaches."""
    symbols = {"a_test@LIBA_INTERNAL", "a_open@LIBA_1", "a_both@LIBA_1", "a_both@LIBA_PRIVATE"}
    interfaces = {LIBRARY: Elf("liba.so.1", "", frozenset(symbols))}
    result = internal.set_apart([found], lambda _: internal.vocabulary([("a.h", "a_open")]), interfaces)
    assert [entry.kind for entry in result] == [expected]


@pytest.mark.parametrize(
    ("header", "name", "expected"),
    [
        # A macro of another package can build a name with the words that it gets.
        ("DECLARE_ASN1_FUNCTIONS(A_ITEM)", "A_ITEM_new", False),
        ("DECLARE_ASN1_FUNCTIONS(A_ITEM);", "d2i_A_ITEM", False),
        ("DECLARE_ASN1_FUNCTIONS(A_ITEM)", "init_list", True),
        ("G_DECLARE_FINAL_TYPE(AItem, a_item, A, ITEM, GObject)\nint a_open(int);", "a_item_get_type", False),
        ("int a_open(int) A_DEPRECATED_FOR(a_item_open);", "a_item_open_all", False),
        ("struct a { A_ENTRY(a_item) next; };", "a_item_first", False),
        ("typedef A_LIST(a_item, struct part) a_list;", "a_item_first", False),
        # One of their own macros can hand them on.
        ("#define A_DECLARE(name) A_FUNCTIONS(name)\nA_DECLARE(a_item)", "a_item_new", False),
        ("#define A_DECLARE(name) int name(void);\nA_DECLARE(a_item)", "a_item_new", True),
        ("#define A_DECLARE(TYPE, NAME) TYPE NAME(a_type value);\nA_DECLARE(int, a_item)", "a_item_new", True),
        ("#define A_DECLARE A_FUNCTIONS(a_type)\nA_DECLARE(a_item)", "a_item_new", False),
        # These are no macros, or no part of the name can come from them.
        ("typedef int A_CALLBACK(int init_code);", "init_code_all", True),
        ("typedef A_BOOL (*init_code)(int);", "init_code_all", True),
        ("typedef A_BOOL (A_CALL *init_code)(int);", "init_code_all", True),
        ("struct a { A_BOOL (*init_code)(int); };", "init_code_all", True),
        # In a function or a macro, it can also be a variable.
        ("static inline int a_get(int init_code) { return A_CHECK(init_code); }", "init_code_all", True),
        ("struct a { int get(int init_code) { return A_CHECK(init_code); } };", "init_code_all", True),
        ("struct a { int get() const { int init_code = 1; return A_CHECK(init_code); } };", "init_code_all", True),
        ("#define A_GET(init_code) A_CHECK(init_code)", "init_code_all", True),
        ("#define A_GET() ({ int init_code = 1; A_CHECK(init_code); })", "init_code_all", True),
        ("static inline int a_get(void) { return A_CALL(init_code)(1); }", "init_code_all", False),
        ("static inline int init_code(void) { return A_CALL(init_code)(1); }", "init_code_all", False),
        ("struct a { int get() { return A_CALL(init_code)(1); } };", "init_code_all", False),
        ("#define A_ITEMS A_FUNCTIONS(a_item)\nA_ITEMS", "a_item_new", False),
        ("struct a_item { A_ENTRY(a_item) next; struct a_item *last; };", "a_item_first", False),
        ("struct a { A_ENTRY(a_item) next; struct a_item *last; };", "a_item_first", False),
        ("A_TYPE(init::item)", "init_code", True),
        ("A_TYPE(init::item)", "item_code", False),
        ("A_TYPE(const int, struct item)", "intern_const_struct", True),
        # A short word is in many names, but it can be a whole part of one.
        ("A_TYPE(d)", "add_list", True),
        ("A_TYPE(d)", "init_d", False),
        ("A_TYPE(map)", "bitmapList", True),
        ("A_TYPE(Map)", "initMapList", False),
        ("A_TYPE(T)", "initTLSList", True),
        ("A_TYPE(TLS)", "initTLSList", False),
        ("A_TYPE(s_1)", "items_10", False),
    ],
)
def test_words_that_a_macro_of_another_package_gets(header: str, name: str, *, expected: bool) -> None:
    """Nobody knows here which names it builds with them."""
    interface = Elf("liba.so.1", "", frozenset({name}))
    vocabulary = internal.vocabulary([("/usr/include/a.h", header)])
    result = internal.set_apart([finding(GONE, name)], lambda _: vocabulary, {LIBRARY: interface})
    assert [entry.kind for entry in result] == [INTERNAL if expected else GONE]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        # The headers have the whole class, so a function that is not there by its name comes from the macro.
        ("class A_EXPORT Part : public Tool { Q_OBJECT public: void run(); };", GONE),
        ("template <typename Item> class Part { A_MEMBERS(Item) void run(); };", GONE),
        ("class Tool { Q_OBJECT class Part { void run(); }; };", GONE),
        ("class Tool { class Part { Q_OBJECT void run(); }; };", GONE),
        ("#define A_OBJECT Q_OBJECT\nclass Part { A_OBJECT void run(); };", GONE),
        # Without such a macro, or if the headers only announce the class or have another one, it is internal.
        ("class Part { void run(); };", INTERNAL),
        ("#define A_OBJECT void help();\nclass Part { A_OBJECT void run(); };", INTERNAL),
        ("class Part; class Tool { Q_OBJECT class Part; Part *part; void run(Part *part); };", INTERNAL),
        ("class Tool : public Part { Q_OBJECT void run(); };", INTERNAL),
        ("namespace a { void run(); } class Tool { Q_OBJECT };", INTERNAL),
    ],
)
def test_functions_that_a_macro_declares_in_a_class(header: str, expected: str) -> None:
    """Every class of a library that uses Qt has some of them, such as qt_metacast()."""
    interfaces = {LIBRARY: Elf("liba.so.1", "", frozenset({PART_STOP}))}
    vocabulary = internal.vocabulary([("/usr/include/a.h", header)])
    result = internal.set_apart([finding(GONE, PART_STOP)], lambda _: vocabulary, interfaces)
    assert [entry.kind for entry in result] == [expected]


@pytest.mark.parametrize(
    ("path", "text", "expected"),
    [
        ("/usr/include/a/names.txt", "init_list", GONE),
        ("/usr/include/a/names.txt", "#define A(name) init_ ## name", INTERNAL),
        ("/usr/include/a/names.inc", "#define A(name) init_ ## name", GONE),
    ],
)
def test_files_next_to_headers(path: str, text: str, expected: str) -> None:
    """All of them can name a function. But only what looks like C has macros."""
    vocabulary = internal.vocabulary([("/usr/include/a.h", HEADER), (path, text)])
    interfaces = {LIBRARY: Elf("liba.so.1", "", frozenset({"init_list"}))}
    result = internal.set_apart([finding(GONE, "init_list")], lambda _: vocabulary, interfaces)
    assert [entry.kind for entry in result] == [expected]


@pytest.mark.parametrize("kind", [GONE, CHANGED])
def test_function_that_a_static_library_needs(kind: str) -> None:
    """Programs that are linked to the static library need it too."""
    vocabulary = internal.vocabulary([("/usr/include/a.h", HEADER)], needed=["init_list"])
    interfaces = {LIBRARY: Elf("liba.so.1", "", frozenset({"init_list", "init_map"}))}
    result = internal.set_apart([finding(kind, "init_list", "init_map")], lambda _: vocabulary, interfaces)
    assert {entry.kind for entry in result} == ({GONE, INTERNAL} if kind == GONE else {CHANGED})


@pytest.mark.parametrize(
    ("symbols", "unknown", "unchecked"), [([], "", 0), (["init_list"], "a tool failed", 0), (["init_list"], "", 600)]
)
def test_unknown_reach_is_no_internal_function(symbols: list[str], unknown: str, unchecked: int) -> None:
    """If nobody knows which functions a change reaches, or who uses them, it can be a public one."""
    found = Finding(CHANGED, *LIBRARY, [("something", "changed")], symbols, unknown=unknown, unchecked=unchecked)
    interfaces = {LIBRARY: Elf("liba.so.1", "", frozenset({"init_list"}))}
    assert internal.set_apart([found], lambda _: internal.vocabulary([("a.h", "a_open")]), interfaces) == [found]


UNDERSCORES = """
Api_DATA(int) _a_state;
extern int _a_none, _a_level;
int _a_init(void);
#define A_NONE (&_a_none)
static inline int _a_peek(void) { return _a_state; }
static inline int _a_get(void) { return _a_level; }
#define A_LEVEL() _a_get()
"""
USES_STATE = "static inline int a_state(void) { return _a_state; }"


@pytest.mark.parametrize(
    ("name", "header", "expected"),
    [
        ("_a_state", "", True),
        ("_a_missing", "", True),
        # Something public uses it, maybe through something private.
        ("_a_none", "", False),
        ("_a_level", "", False),
        ("_a_state", USES_STATE, False),
        ("_a_state", "static int *const a_state = &_a_state;", False),
        ("_a_state", 'extern int a_state __asm__("_a_state");', False),
        ("_a_state", 'extern int a_state __asm__("_a_" "state");', False),
        # Other packages can use a private function, and nobody would know.
        ("_a_init", "", False),
        # A macro can build the name, or nobody can rule that out.
        ("_a_state", "#define B(name) b_ ## name", True),
        ("_a_missing", "#define B(name) b_ ## name", True),
        ("_a_state", "#define A(name) _a_ ## name", False),
        ("_a_state", "#define A(name) name ## 1 ## _state", False),
        ("_a_state", "#define JOIN(x, y) x ## y", False),
        ("_a_state", "#define JOIN(x, ...) x ## __VA_ARGS__", False),
        ("_a_state", "#define LOG(...) log(1, ## __VA_ARGS__)", True),
    ],
)
@pytest.mark.parametrize("kind", [GONE, CHANGED])
def test_variables_with_an_underscore(kind: str, name: str, header: str, *, expected: bool) -> None:
    """The headers mention some of them, but only something public would make them public."""
    kinds = {name: "function" if name == "_a_init" else "variable"}
    interface = Elf("liba.so.1", "", frozenset(kinds), kinds=kinds)
    vocabulary = internal.vocabulary([("/usr/include/a/a.h", UNDERSCORES + header)])
    result = internal.set_apart([finding(kind, name)], lambda _: vocabulary, {LIBRARY: interface})
    assert [entry.kind for entry in result] == [INTERNAL if expected else kind]


@pytest.mark.parametrize(
    ("path", "expected"),
    [("a/internal/b.h", True), ("a/private/b.h", True), ("a/b.h", False), ("internals/b.h", False)],
)
def test_headers_that_are_not_for_programs(path: str, *, expected: bool) -> None:
    """Python installs such headers too. What they use is still private."""
    interface = Elf("liba.so.1", "", frozenset({"_a_state"}), kinds={"_a_state": "variable"})
    headers = [("/usr/include/a/a.h", UNDERSCORES), (f"/usr/include/{path}", USES_STATE)]
    result = internal.set_apart(
        [finding(GONE, "_a_state")], lambda _: internal.vocabulary(headers), {LIBRARY: interface}
    )
    assert [entry.kind for entry in result] == [INTERNAL if expected else GONE]


@pytest.mark.parametrize(
    ("public", "private", "expected"),
    [
        ("#define A_STATE() _a_peek()", "static inline int _a_peek(void) { return _a_state; }", GONE),
        ("#define A_STATE() _a_peek()", "#define _a_peek() _a_more()\n#define _a_more() _a_state", GONE),
        # Programs get the public one, or nothing public leads there.
        (
            "int _a_peek(void);\n#define A_STATE() _a_peek()",
            "static inline int _a_peek(void) { return _a_state; }",
            INTERNAL,
        ),
        ("", "static inline int _a_peek(void) { return _a_state; }", INTERNAL),
        ("", "static inline int a_peek(void) { return _a_state; }", INTERNAL),
    ],
)
def test_private_headers_that_public_ones_need(public: str, private: str, expected: str) -> None:
    """What a public macro uses in there is as good as public."""
    interface = Elf("liba.so.1", "", frozenset({"_a_state"}), kinds={"_a_state": "variable"})
    texts = [("/usr/include/a/a.h", f"int a_open(int);\n{public}"), ("/usr/include/a/internal/b.h", private)]
    result = internal.set_apart([finding(GONE, "_a_state")], lambda _: internal.vocabulary(texts), {LIBRARY: interface})
    assert [entry.kind for entry in result] == [expected]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a_open", "a_open"),
        ("zypp::PluginFrame::ackCommand[abi:cxx11]()", "zypp PluginFrame ackCommand"),
        ("KWin::Activities::setCurrent(QString const&, KWin::VirtualDesktop*) const", "KWin Activities setCurrent"),
        ("void std::sort<int*, std::less<int> >(int*, int*, std::less<int>)", "std sort"),
        ("unsigned long a::map<b::Key, int>::find<b::Key>(b::Key const&) const", "a map find"),
        ("vtable for KWin::Compositor", "KWin Compositor"),
        ("non-virtual thunk to a::item::~item()", "a item item"),
        ("guard variable for a::frame()::empty", "a frame empty"),
        ("a::(anonymous namespace)::run(int)", "a run"),
        ("a::operator<<(std::ostream&, a::item const&)", "a operator"),
        ("a::item::operator()(int) const", "a item operator"),
        ("a::item::operator bool() const", "a item operator"),
    ],
)
def test_parts_of_a_name(name: str, expected: str) -> None:
    """This is how a header names a method and its class."""
    assert " ".join(internal.path_of(name)) == expected
