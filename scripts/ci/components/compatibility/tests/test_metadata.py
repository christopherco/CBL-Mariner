# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test the rules for package metadata."""

from __future__ import annotations

from dataclasses import dataclass, replace

import metadata
import pytest
from packages import File, Package
from rules import KINDS

FILE, PROGRAM, LINK, DIRECTORY = 0o100644, 0o100755, 0o120777, 0o040755
OLD = Package(
    "tool",
    "1.0.2",
    "1.azl4",
    source="tool-1.0.2-1.azl4.src.rpm",
    provides=frozenset({"tool", "tool(x86-64)", "mail-server", "config(tool)", "libtool.so.1()(64bit)"}),
    files={
        "/boot/tool.efi": File(FILE),
        "/etc/tool.conf": File(FILE, flags=frozenset({"%config", "noreplace"})),
        "/opt/tool/bin/tool": File(PROGRAM),
        "/opt/tool/bin/tool.conf": File(FILE),
        "/opt/tool/tests/bin/run": File(PROGRAM),
        "/usr/bin/tool": File(PROGRAM),
        "/usr/libexec/installed-tests/tool": File(PROGRAM),
        "/usr/libexec/tool/helper": File(PROGRAM),
        "/usr/libexec/tool/helper.conf": File(FILE),
        "/usr/lib/.build-id/ab": File(DIRECTORY),
        "/usr/lib/.build-id/ab/cdef": File(LINK, link="../../../../usr/bin/tool"),
        "/usr/lib/rpm/macros.d/macros.tool": File(FILE),
        "/usr/lib/systemd/system/tool.service": File(FILE),
        "/usr/lib/systemd/system/other.service.d/tool.conf": File(FILE),
        "/usr/lib/udev/rules.d/60-tool.rules": File(FILE),
        "/usr/lib64/cmake/tool/tool-config.cmake": File(FILE),
        "/usr/lib/firmware/tool.bin": File(FILE),
        "/usr/lib64/girepository-1.0/Tool-1.0.typelib": File(FILE),
        "/usr/lib64/libnss_tool.so.2": File(PROGRAM),
        "/usr/lib64/libtool.a": File(FILE),
        "/usr/lib64/python3.14/site-packages/tool.so": File(PROGRAM),
        "/usr/lib64/security/pam_tool.so": File(PROGRAM),
        "/usr/lib64/libtool.so.1.0.2": File(PROGRAM),
        "/usr/lib64/pkgconfig/tool.pc": File(FILE),
        "/usr/share/aclocal/tool.m4": File(FILE),
        "/usr/share/dbus-1/system.d/tool.conf": File(FILE),
        "/usr/share/doc/tool-1.0.2/README": File(FILE),
        "/usr/share/tool/etc/example.conf": File(FILE),
        "/var/log/tool.log": File(FILE, ghost=True),
    },
    scripts={"%post": "/bin/sh\necho updated to 1.0.2"},
)


@dataclass
class Surroundings:
    """What other packages do."""

    heir: str = ""
    brought: str = ""

    def heirs(self, _package: Package) -> list[str]:
        """List what replaces a package that is gone."""
        return [self.heir] if self.heir else []

    def brings(self, package: Package) -> set[str]:
        """List what the package requires."""
        return {package.name, self.brought}

    def providers(self, _package: Package, _library: str) -> list[str]:
        """Return nothing, because this check does not ask."""
        return []

    def users(self, _library: str) -> dict[str, set[str]]:
        """Return nothing, because this check does not ask."""
        return {}


def new(**fields: object) -> Package:
    """Return the next release of the package with some changes."""
    return replace(OLD, **({"release": "2.azl4"} | fields))


def files(path: str, file: File | None) -> Package:
    """Return the next release with another file, or without it."""
    rest = {name: entry for name, entry in OLD.files.items() if name != path}
    return new(files=rest | ({path: file} if file else {}))


def compare(*build: Package, surroundings: Surroundings | None = None, old: Package = OLD) -> set[tuple[str, str, str]]:
    """Compare a build with the published package. Return the level, kind and item of each change."""
    changes = metadata.compare(
        [old],
        list(build),
        lambda a, b: (a.version, a.release) > (b.version, b.release),
        surroundings or Surroundings(),
    )
    return {(KINDS[change.kind].level, change.kind, change.item) for change in changes}


def test_new_version_alone_is_no_difference() -> None:
    """File names, scriptlets and Provides may contain the version."""
    renamed = {path.replace("1.0.2", "1.1.0").replace("/ab", "/cd"): file for path, file in OLD.files.items()}
    build = new(version="1.1.0", files=renamed, scripts={"%post": "/bin/sh\necho updated to 1.1.0"})
    assert compare(build) == {("listed", "file-renamed", "/usr/share/doc/tool-1.0.2/README")}


@pytest.mark.parametrize("release", ["1.azl4", "0.azl4"])
def test_version_must_be_higher(release: str) -> None:
    """The same or a lower version never reaches customers."""
    assert [entry[:2] for entry in compare(new(release=release))] == [("fail", "version-not-higher")]


@pytest.mark.parametrize(
    "path",
    [
        "/boot/tool.efi",
        "/etc/tool.conf",
        "/opt/tool/bin/tool",
        "/usr/bin/tool",
        "/usr/libexec/tool/helper",
        "/usr/lib/rpm/macros.d/macros.tool",
        "/usr/lib/systemd/system/tool.service",
        "/usr/lib/systemd/system/other.service.d/tool.conf",
        "/usr/lib/udev/rules.d/60-tool.rules",
        "/usr/lib/firmware/tool.bin",
        "/usr/lib64/cmake/tool/tool-config.cmake",
        "/usr/lib64/girepository-1.0/Tool-1.0.typelib",
        "/usr/lib64/libnss_tool.so.2",
        "/usr/lib64/libtool.a",
        "/usr/lib64/pkgconfig/tool.pc",
        "/usr/lib64/security/pam_tool.so",
        "/usr/share/aclocal/tool.m4",
        "/usr/share/dbus-1/system.d/tool.conf",
    ],
)
def test_file_that_others_rely_on_is_gone(path: str) -> None:
    """Programs, configuration, what the system or builds read, and modules need a person. A name is not enough."""
    assert compare(files(path, None)) == {("review", "file-gone", path)}
    assert compare(files(path, replace(OLD.files[path], ghost=True))) == {("review", "file-gone", path)}


def tree(text: str) -> list[Package]:
    """Describe a package by what it has in /usr. A question mark stands for a file that it only names."""
    result = {}
    for entry in text.split(", "):
        path, is_link, target = entry.partition(" -> ")
        file = File(LINK if is_link else PROGRAM, link=target, ghost=path.endswith("?"))
        result[f"/usr/{path.rstrip('?')}"] = file
    return [Package("tool", "1", "1", files=result)]


@pytest.mark.parametrize(
    ("old", "new", "end"),
    [
        # It leads somewhere else now, it takes the place of a program, or its end is gone.
        ("bin/a -> ../libexec/a, libexec/a", "bin/a -> ../libexec/b, libexec/a", "/usr/libexec/b"),
        ("bin/a", "bin/a -> b, bin/b -> /lib/c", "/usr/lib/c"),
        ("bin/a -> ../share/a/run, share/a/run", "bin/a -> ../share/a/run", "/usr/share/a/run"),
        ("sbin/a", "bin/a -> ../lib/dir/a, lib/dir -> other, lib/other/b", "/usr/lib/other/a"),
        # What was a directory before is a normal file now.
        ("bin/a -> ../lib/a/run, lib/a/run", "bin/a -> ../lib/a/run, lib/a", "/usr/lib/a/run"),
        # It leads back to itself, directly, through another link, or through a directory.
        ("bin/a", "bin/a -> a", "circle"),
        ("bin/a", "bin/a -> ../lib/a, lib/a -> ../bin/a", "circle"),
        ("bin/a", "bin/a -> ../lib/b/a, lib/b -> c, lib/c -> b", "circle"),
        # What is above a directory depends on where the links to it lead. And there has to be one.
        ("bin/a", "bin/a -> ../lib/dir/../b, lib/dir -> other/sub, lib/other/sub/c, lib/b", "/usr/lib/other/b"),
        ("bin/a", "bin/a -> ../lib/dir/../b, lib/dir -> other/sub, lib/other/sub/c, lib/other/b", ""),
        ("bin/a", "bin/a -> /bin/../share/b", "/usr/share/b"),
        ("bin/a", "bin/a -> ../lib/dir/../b, lib/b", "/usr/lib/dir"),
        ("bin/a", "bin/a -> ../lib/dir/../b, lib/b, lib/dir", "/usr/lib/dir/.."),
        ("bin/a", "bin/a -> ../lib/dir/../b, lib/dir?", ""),
        ("bin/a", "bin/a -> ../lib/known/../b, lib/b", ""),
        ("bin/a", "bin/a -> ../lib/known/../b", "/usr/lib/b"),
        ("bin/a -> ../lib/dir/../b, lib/dir -> other/sub, lib/other/sub/c, lib/b", "bin/a -> b", ""),
        # Both directories are the same one. So this link only works together with the program.
        ("bin/a", "sbin/a -> ../bin/a", "circle"),
        ("bin/a", "bin/a, sbin/a -> ../bin/a", ""),
        ("bin/a", "sbin/a -> ../bin/a, bin/a", ""),
        # The build has it, maybe behind other links, or with only a file in it.
        ("bin/a", "bin/a -> /sbin/b, sbin/b -> ../lib/c, lib/c", ""),
        ("bin/a", "bin/a -> ../lib/dir/a, lib/dir -> other, lib/other/a", ""),
        ("bin/a", "bin/a -> ../lib/a, lib/a/b", ""),
        # Something else can create it.
        ("bin/a", "bin/a -> /etc/alternatives/a", ""),
        ("bin/a", "bin/a -> ../lib/a, lib/a?", ""),
        ("bin/a", "bin/a -> ../lib/a/b, lib/a?", ""),
        ("bin/a", "bin/a -> ../lib/a/b, lib/a? -> c", ""),
        ("bin/a", "bin/a? -> ../lib/a", ""),
        # Another package has it. And here, another one had what the old link leads to.
        ("bin/a", "bin/a -> ../lib/known", ""),
        ("bin/a -> ../lib/known", "bin/a -> ../lib/b", "/usr/lib/b"),
        # This one never led anywhere, nobody can rely on that one, and the last one is new.
        ("bin/a -> ../lib/b", "bin/a -> ../lib/c", ""),
        ("bin/a -> a", "bin/a -> ../lib/c", ""),
        ("share/a", "share/a -> b", ""),
        ("bin/b", "bin/b, bin/a -> c", ""),
    ],
)
def test_link_that_leads_nowhere(old: str, new: str, end: str) -> None:
    """What uses it no longer works, although the package still has the file and dnf can install it."""
    changes = metadata.broken_links(tree(old), tree(new), lambda places: places & {"/usr/lib/known"})
    detail = "in a circle" if end == "circle" else f"to {end}, which no package has"
    assert [(c.kind, c.item[-5:], c.detail) for c in changes] == ([("link-broken", "bin/a", detail)] if end else [])


def test_link_for_the_linker_is_gone() -> None:
    """It is in a -devel package. Elsewhere, such a file is a library, which has a check of its own."""
    for name, level in (("tool-devel", "review"), ("tool", "listed")):
        old = replace(OLD, name=name, files={"/usr/lib64/libtool.so": File(LINK, link="libtool.so.1")})
        kind = "file-gone" if level == "review" else "file-removed"
        assert compare(replace(old, release="2.azl4", files={}), old=old) == {(level, kind, "/usr/lib64/libtool.so")}


def test_other_files_are_only_listed() -> None:
    """Documentation can go. Libraries have a check of their own, and build IDs change with every build."""
    for path in (
        "/opt/tool/bin/tool.conf",
        "/opt/tool/tests/bin/run",
        "/usr/lib64/python3.14/site-packages/tool.so",
        "/usr/libexec/installed-tests/tool",
        "/usr/libexec/tool/helper.conf",
        "/usr/share/doc/tool-1.0.2/README",
        "/usr/share/tool/etc/example.conf",
    ):
        assert compare(files(path, None)) == {("listed", "file-removed", path)}
    assert compare(files("/usr/lib64/libtool.so.1.0.2", None)) == set()
    assert compare(files("/usr/lib/.build-id/ab/cdef", None)) == set()


def test_file_in_another_package_only_counts_if_the_update_installs_it() -> None:
    """A split package is fine as long as it requires its other half."""
    other = Package("tool-cli", "1.0.2", "2.azl4", files={"/usr/bin/tool": File(PROGRAM)})
    build = (files("/usr/bin/tool", None), other)
    added = ("listed", "package-added", "")
    assert compare(*build) == {added, ("review", "file-gone", "/usr/bin/tool")}
    moved = ("listed", "file-moved", "/usr/bin/tool")
    assert compare(*build, surroundings=Surroundings(brought="tool-cli")) == {added, moved}


def test_file_changes_while_it_moves_to_another_package() -> None:
    """What an update can do to a file is the same there."""
    config = "/etc/tool.conf"
    old = replace(OLD, files=OLD.files | {config: File(0o100600, flags=frozenset({"%config", "noreplace"}))})
    other = Package("tool-config", "1.0.2", "2.azl4", files={config: File(FILE, flags=frozenset({"%config"}))})
    build = new(files={path: file for path, file in OLD.files.items() if path != config})
    assert compare(build, other, surroundings=Surroundings(brought="tool-config"), old=old) == {
        ("listed", "package-added", ""),
        ("listed", "file-moved", config),
        ("review", "file-access", config),
        ("review", "config-flag", config),
    }


@pytest.mark.parametrize(
    "file",
    [
        File(0o104755),
        File(PROGRAM, owner="tool:root"),
        File(PROGRAM, owner="root:tool"),
        File(PROGRAM, capabilities="cap_net_raw=ep"),
    ],
)
def test_access_to_a_file_changed(file: File) -> None:
    """Owner, mode and capabilities need a person."""
    assert compare(files("/usr/bin/tool", file)) == {("review", "file-access", "/usr/bin/tool")}


@pytest.mark.parametrize(
    ("path", "matters"),
    [
        ("/usr/share/cargo/registry/tool-1.0.2/LICENSE-MIT", False),
        ("/usr/share/doc/tool/examples/run.sh", False),
        ("/usr/share/licenses/tool/other.txt", False),
        ("/usr/share/man/man1/tool.1.gz", False),
        ("/usr/share/tool/README.md", False),
        ("/usr/share/tool/ChangeLog", False),
        ("/usr/share/ansible/roles/tool/tox.ini", False),
        ("/usr/lib/python3.14/site-packages/tool-1.0.2.dist-info/METADATA", False),
        ("/usr/lib/python3.14/site-packages/tool-1.0.2-py3.14.egg-info", False),
        ("/usr/lib/tool/tests/run", False),
        ("/usr/share/tool/READMEs.db", True),
        ("/usr/share/tool/news", True),
        ("/etc/tool/README", True),
        ("/var/lib/tool/tests/run", True),
    ],
)
def test_access_to_an_unimportant_file(path: str, *, matters: bool) -> None:
    """Nobody has to look at the mode of documentation, licenses, examples, tests and lists of files."""
    old = replace(OLD, files={path: File(FILE)})
    changes = compare(replace(old, release="2.azl4", files={path: File(PROGRAM)}), old=old)
    assert changes == ({("review", "file-access", path)} if matters else set())
    tests = [
        replace(package, name="tool-tests")
        for package in (old, replace(old, release="2.azl4", files={path: File(PROGRAM)}))
    ]
    assert compare(tests[1], old=tests[0]) == set()


def test_each_aspect_of_a_file_is_a_difference() -> None:
    """If the PR repairs one that 4.0 broke before, the others are not its fault."""
    before, after = File(0o100600, owner="tool:tool"), File(PROGRAM, owner="tool:tool")
    config = "/etc/tool.conf"
    states = [
        new(files=OLD.files | {"/usr/bin/tool": file, config: File(FILE, flags=frozenset(flags))})
        for file, flags in ((before, set()), (after, {"%config"}))
    ]
    old, repaired = (metadata.compare_files(OLD, state, [state], Surroundings()) for state in states)
    assert repaired < old
    assert {(change.item, change.detail) for change in repaired} == {
        ("/usr/bin/tool", "owner root:root -> tool:tool"),
        (config, "no longer noreplace"),
    }


@pytest.mark.parametrize(("number", "expected"), [(83, set()), (5, {("review", "scriptlet", "%post")})])
def test_number_that_is_also_the_version(number: int, expected: set[tuple[str, str, str]]) -> None:
    """What does not change is the same, even if it looks like the old version. One digit alone is no version."""
    old = Package(
        "tool",
        str(number),
        "1",
        provides=frozenset({f"api({number})"}),
        requires=frozenset({f"base({number})"}),
        files={f"/usr/bin/tool-{number}": File(PROGRAM)},
        scripts={"%post": f"/bin/sh\nusermod -u {number} tool"},
    )
    build = replace(old, version=str(number + 1))
    assert compare(build, old=old) == set()
    changed = replace(build, scripts={"%post": f"/bin/sh\nusermod -u {number + 1} tool"})
    assert compare(changed, old=old) == expected


def test_file_becomes_a_link() -> None:
    """The file behind it counts, if the package has that."""
    link, target = File(LINK, link="tool-ng"), "/usr/bin/tool-ng"
    changed = new(files=OLD.files | {"/usr/bin/tool": link, target: File(PROGRAM)})
    assert compare(changed) == {("listed", "file-added", target)}
    changed = new(files=OLD.files | {"/usr/bin/tool": link, target: File(0o104755)})
    assert compare(changed) == {("listed", "file-added", target), ("review", "file-access", "/usr/bin/tool")}
    # The mode of a link itself says nothing.
    assert compare(files("/usr/bin/tool", link)) == set()
    # If it was one before, only the file at its own place counts.
    old = replace(OLD, files=OLD.files | {"/usr/bin/tool": link, target: File(PROGRAM)})
    changed = replace(old, release="2", files=old.files | {target: File(0o104755)})
    assert compare(changed, old=old) == {("review", "file-access", target)}


@pytest.mark.parametrize(
    ("links", "expected"),
    [
        ({"/usr/bin/a": "b", "/usr/bin/b": "../lib/tool"}, {("review", "file-access", "/usr/bin/a")}),
        ({"/usr/bin/a": "b", "/usr/bin/b": "gone"}, set()),
        ({"/usr/bin/a": "b", "/usr/bin/b": "a"}, set()),
    ],
)
def test_link_to_a_link_becomes_a_file(links: dict[str, str], expected: set[tuple[str, str, str]]) -> None:
    """The file at the end counts, if there is one."""
    others = {"/usr/lib/tool": File(PROGRAM)} | {path: File(LINK, link=link) for path, link in links.items()}
    old = replace(OLD, files=OLD.files | others)
    assert compare(replace(old, release="2", files=old.files | {"/usr/bin/a": File(PROGRAM)}), old=old) == set()
    changed = replace(old, release="2", files=old.files | {"/usr/bin/a": File(0o100700)})
    assert compare(changed, old=old) == expected


def test_text_about_an_older_version() -> None:
    """It stays the same in the new version, so it is no difference, not even next to one."""
    text = "/bin/sh\n# needed by 1.0.2 and older\ntrue"
    unit = {"/usr/lib/systemd/system/tool-1.0.2.service": File(FILE)}
    old = replace(OLD, provides=OLD.provides | {"api(1.0.2)"}, scripts={"%post": text}, files=OLD.files | unit)
    build = replace(old, version="1.0.3")
    assert compare(build, old=old) == set()
    changes = metadata.compare_scripts(old, replace(build, scripts={"%post": text.replace("true", "false")}))
    assert [change.detail for change in changes] == [" /bin/sh\n # needed by 1.0.2 and older\n-true\n+false"]


@pytest.mark.parametrize("flags", [{"%config"}, set()])
def test_config_flag_is_lost(flags: set[str]) -> None:
    """Without noreplace, or without any flag, an update replaces local changes."""
    changed = files("/etc/tool.conf", File(FILE, flags=frozenset(flags)))
    assert compare(changed) == {("review", "config-flag", "/etc/tool.conf")}


def test_scriptlets_changed() -> None:
    """Changed, new and removed scriptlets need a person."""
    assert compare(new(scripts={"%post": "/bin/sh\nrm -rf /var/lib/tool"})) == {("review", "scriptlet", "%post")}
    assert compare(new(scripts=OLD.scripts | {"%preun": "/bin/sh\ntrue"})) == {("review", "scriptlet", "%preun")}
    assert compare(new(scripts={})) == {("review", "scriptlet", "%post")}
    lines = ["/bin/sh", "umask 022", "first", "second"]
    states = [["/bin/sh", "umask 077", "first", "other"], ["/bin/sh", "umask 022", "first", "other"]]
    texts = ["\n".join(text) for text in (lines, *states)]
    old, changed, repaired = (new(scripts={"%post": text}) for text in texts)
    changes = metadata.compare_scripts(old, repaired)
    assert changes < metadata.compare_scripts(old, changed), "4.0 already has the other change"
    assert [change.detail for change in changes] == [" umask 022\n first\n-second\n+other"]


def test_virtual_provides_disappeared() -> None:
    """It does not matter which new package has the name. SONAMEs and config() are covered elsewhere."""
    fewer = new(provides=frozenset({"tool", "tool(x86-64)"}))
    assert compare(fewer) == {("review", "provides-gone", "mail-server")}
    other = Package("tool-server", "1.0.2", "2.azl4", provides=frozenset({"mail-server"}))
    assert compare(fewer, other) == {("listed", "package-added", "")}


def test_virtual_provides_lose_their_version() -> None:
    """A dependency that asks for a version of it no longer finds it."""
    old = replace(OLD, versioned=frozenset({"tool", "mail-server"}))
    assert compare(new(versioned=old.versioned), old=old) == set()
    assert compare(new(), old=old) == {("review", "provides-gone", "mail-server")}
    other = Package(
        "tool-server", "1.0.2", "2.azl4", provides=frozenset({"mail-server"}), versioned=frozenset({"mail-server"})
    )
    assert compare(new(), other, old=old) == {("listed", "package-added", "")}


def test_dependencies_are_only_listed() -> None:
    """Other checks find out whether they can be met. Libraries and versions alone do not matter here."""
    old = replace(OLD, requires=frozenset({"/bin/sh", "tool-libs", "(a >= 1.0 if b)", "libc.so.6()(64bit)"}))
    build = new(requires=frozenset({"/bin/sh", "tool-data", "(a >= 2.0 if b)", "rtld(GNU_HASH)"}))
    lost, gained = ("listed", "requires-gone", "tool-libs"), ("listed", "requires-added", "tool-data")
    assert compare(build, old=old) == {lost, gained}


def test_package_disappears() -> None:
    """A package may only go if another one in its channel obsoletes it."""
    gone = {("fail", "package-gone", "tool")}
    assert compare() == gone
    assert compare(new(repository="builddeps")) == gone
    in_builddeps = replace(OLD, repository="builddeps")
    assert compare(new(repository="base"), old=in_builddeps) == {("listed", "package-promoted", "")}


@pytest.mark.parametrize(
    ("gone", "build", "kind"),
    [
        ("rust-tool+fast-devel", ["rust-tool-devel"], "feature-gone"),
        ("rust-tool0.9+c++17-devel", ["rust-tool0.9-devel"], "feature-gone"),
        ("rust-tool+fast-devel", [], "package-gone"),
        ("rust-tool+fast-devel", ["rust-tool-ng-devel", "rust-tool0.9-devel", "rust-tool"], "package-gone"),
        ("rust-tool-devel", ["rust-tool+fast-devel"], "package-gone"),
        ("tool+fast-devel", ["tool-devel"], "package-gone"),
        ("rust-tool+fast", ["rust-tool"], "package-gone"),
    ],
)
def test_feature_of_a_rust_crate_disappears(gone: str, build: list[str], kind: str) -> None:
    """That is no break as long as the package of the crate itself stays."""
    level = "listed" if kind == "feature-gone" else "fail"
    old = Package(gone, "1", "1")
    packages = [Package(name, "2", "1") for name in build]
    others = {entry for entry in compare(*packages, old=old) if entry[1] != "package-added"}
    assert others == {(level, kind, gone if kind == "package-gone" else "")}


def test_feature_of_a_rust_crate_in_another_channel() -> None:
    """Who only has Base gets neither the package of the crate nor that of the feature there."""
    old, crate = Package("rust-tool+fast-devel", "1", "1"), Package("rust-tool-devel", "2", "1")
    elsewhere = {"repository": "builddeps"}
    gone, added = ("fail", "package-gone", old.name), ("listed", "package-added", "")
    assert compare(replace(crate, **elsewhere), old=old) == {gone, added}
    assert compare(crate, replace(old, version="2", **elsewhere), old=old) == {gone, added}
    assert compare(crate, old=replace(old, **elsewhere)) == {("listed", "feature-gone", ""), added}


def test_package_gets_another_name() -> None:
    """If the new one obsoletes it, dnf replaces it. But others can still ask for the old name and for its files."""
    listed = {("listed", "package-added", ""), ("listed", "package-renamed", "tool-ng")}
    heir = replace(new(), name="tool-ng", provides=OLD.provides | {"tool-ng"})
    own_name = ("listed", "provides-added", "tool-ng")
    assert compare(heir, surroundings=Surroundings(heir="tool-ng")) == {*listed, own_name}
    lacking = replace(heir, provides=frozenset({"mail-server"}), files=files("/usr/bin/tool", None).files)
    gone = {("review", "provides-gone", name) for name in ("tool", "tool(x86-64)")}
    gone.add(("review", "file-gone", "/usr/bin/tool"))
    assert compare(lacking, surroundings=Surroundings(heir="tool-ng")) == listed | gone


@pytest.mark.parametrize(
    ("package", "path"),
    [
        ("tool", "/usr/share/etc/bash_completion.d/tool"),
        ("tool", "/usr/share/gdb/auto-load/usr/bin/tool-gdb.py"),
        ("tool", "/usr/x86_64-azurelinux-linux/sys-root/usr/lib64/libnss_files.so.2"),
        ("tool-tests", "/usr/libexec/tool/t/basic.t"),
        ("tool-examples", "/usr/lib64/qt6/examples/plugins/tool.so"),
        ("tool-doc", "/usr/share/doc/tool/FindTool.cmake"),
        ("rust-tool-devel", "/usr/share/cargo/registry/tool-1.0.2/tool.cmake"),
    ],
)
def test_file_that_only_looks_relied_on(package: str, path: str) -> None:
    """Such a name or directory can also be in the middle of a path, in documentation, or in tests."""
    old = replace(OLD, name=package, provides=frozenset(), files={path: File(PROGRAM)}, scripts={})
    assert {level for level, _, _ in compare(replace(old, release="2.azl4", files={}), old=old)} <= {"listed"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Another number, a comment, another order and more lines are no loss.
        ("/bin/sh\ntrue\n# hello\numask 022\necho updated to 1.0.3\nldconfig\n", []),
        ("/bin/sh\necho updated to 1.0.3", ["-umask 022\n-ldconfig"]),
        ("/bin/sh\numask 022\necho updated to 1.0.3", ["-ldconfig"]),
        ("/bin/bash\numask 022\nldconfig", ["-/bin/sh", "-echo updated to 1.0.2"]),
        ("", ["-/bin/sh\n-umask 022\n-ldconfig\n-echo updated to 1.0.2"]),
    ],
)
def test_scriptlet_of_a_package_with_another_name(text: str, expected: list[str]) -> None:
    """Only what no new package runs any more counts, one place at a time."""
    old = replace(OLD, scripts={"%post": "/bin/sh\n\n# set up\numask 022\nldconfig\necho updated to 1.0.2"})
    heir = replace(OLD, name="tool-ng", version="1.0.3", scripts={"%post": text, "%preun": "/bin/sh\ntrue"})
    other = replace(heir, name="tool-data", scripts={})
    for heirs in ([heir], [heir, other], [other, heir]):
        changes = metadata.lost_commands(old, heirs)
        assert {(change.kind, change.item) for change in changes} <= {("scriptlet", "%post")}
        assert sorted(change.detail for change in changes) == sorted(expected)
    build = compare(heir, surroundings=Surroundings(heir="tool-ng"), old=old)
    assert (("review", "scriptlet", "%post") in build) == bool(expected)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/usr/sbin/a", "/usr/bin/a"),
        ("/sbin/a", "/usr/bin/a"),
        ("/bin/a", "/usr/bin/a"),
        ("/lib64/a", "/usr/lib64/a"),
        ("/usr/share/a/usr/sbin/b", "/usr/share/a/usr/sbin/b"),
        ("/usr/share/a/sbin/b", "/usr/share/a/sbin/b"),
        ("/usr/sbin-old/a", "/usr/sbin-old/a"),
    ],
)
def test_place_of_a_file(path: str, expected: str) -> None:
    """Only directories at the start of a path are links."""
    assert metadata.location(path) == expected
