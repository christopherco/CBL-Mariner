# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test the rules for transactions, with a system that only keeps a list of packages."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
import transactions
from problems import UnfinishedError
from rules import KINDS

if TYPE_CHECKING:
    from collections.abc import Iterable

TASK = {
    "names": ["tool", "tool-libs"],
    "repositories": ["base"],
    "versions": {
        "published": {"tool": "1-1", "tool-libs": "1-1"},
        "before": {"tool": "1-2", "tool-libs": "1-2"},
        "after": {"tool": "2-1", "tool-libs": "2-1"},
    },
    "hidden": ["tool", "tool-libs"],
    "dropped": [],
}


class System(transactions.System):
    """An empty system without dnf. It fails what the test wants to fail."""

    # What goes wrong: a command and the side that the packages come from, for any packages or only if some are
    # there. Or a scriptlet of a package from a side, or "keep" and a package that dnf does not update.
    problems: ClassVar[set[tuple[str, ...]]] = set()
    unfinished: ClassVar[set[tuple[str, str]]] = set()

    def __init__(self, *_arguments: Any) -> None:  # noqa: ANN401 - It needs nothing of this.
        """Start without packages."""
        self.packages: dict[str, str] = {}

    def dnf(self, command: str, packages: list[str], *sides: str, hide: bool = False) -> str:
        """Do what dnf would do."""
        action, side = command.split(maxsplit=1)[0], sides[len(sides) - 1]
        assert hide == (action == "install" and side != "published"), "Only new packages hide the published ones"
        if (action, side) in self.unfinished:
            raise UnfinishedError("it took too long")
        names = packages or sorted(self.packages)
        if any(problem[:2] == (action, side) and set(names) >= set(problem[2:]) for problem in self.problems):
            return f"{action} failed"
        output = ""
        for name in names:
            scriptlets = ("%preun",) if action == "remove" else ("%pre", "%post")
            failed = next((scriptlet for scriptlet in scriptlets if (scriptlet, side, name) in self.problems), "")
            output += FAILURE.format(failed, name, TASK["versions"][side][name]) if failed else ""
            # Without these, RPM leaves out the package. After the other one, it is installed nevertheless.
            is_kept = action == "upgrade" and ("keep", name) in self.problems
            if failed not in {"%pre", "%preun"} and not is_kept:
                self.packages |= {name: "" if action == "remove" else TASK["versions"][side][name]}
        return output

    def erase(self, names: Iterable[str]) -> None:
        """Remove packages."""
        for name in names:
            del self.packages[name]

    def versions(self, names: Iterable[str]) -> dict[str, str]:
        """List what is installed."""
        return {name: self.packages[name] for name in names if self.packages.get(name)}


# How dnf writes about a scriptlet that fails. It can name the version too.
FAILURE = """>>> Error in {0} scriptlet: {1}-0:{2}.x86_64
>>> Scriptlet output:
>>> /var/tmp/rpm-tmp.l51Cjf: line 1: /opt/tool-{2}/setup: No such file or directory
>>>
>>> [RPM] {0}({1}-{2}.x86_64) scriptlet failed, exit status 127
"""
Kinds = set[tuple[str, str]]


def run(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    *problems: tuple[str, ...],
    unfinished: tuple[tuple[str, str], ...] = (),
) -> tuple[Kinds, Kinds, list[str]]:
    """Run one kind of transaction. Return the kind and item of what the PR causes and does not, and what broke off."""
    monkeypatch.setattr(System, "problems", set(problems))
    monkeypatch.setattr(System, "unfinished", set(unfinished))
    monkeypatch.setattr(transactions, "System", System)
    *results, broke_off = transactions.run(Path(), Path(), TASK | {"action": action})
    caused, existing = ({(change.kind, change.item) for change in part} for part in results)
    return caused, existing, broke_off


ALL = "tool tool-libs"


@pytest.mark.parametrize(
    ("action", "problem", "level", "kind"),
    [
        ("install", ("install", "after"), "fail", "install-failed"),
        ("install", ("remove", "after"), "fail", "removal-failed"),
        ("update", ("upgrade", "after"), "fail", "upgrade-failed"),
        ("update", ("downgrade", "published"), "review", "downgrade-failed"),
    ],
)
def test_failures(
    monkeypatch: pytest.MonkeyPatch, action: str, problem: tuple[str, str], level: str, kind: str
) -> None:
    """Only the way back may fail. What fails without the PR in the same way is not its fault."""
    assert KINDS[kind].level == level
    assert run(monkeypatch, action) == (set(), set(), [])
    result = run(monkeypatch, action, problem)
    alone = {(kind, name) for name in TASK["names"]}
    if problem[1] == "after":
        assert result == ({(kind, ALL)}, set(), [])
        assert run(monkeypatch, action, problem, (problem[0], "before")) == (set(), alone, [])
    else:
        # The published packages are the same for both builds, so both fail.
        assert result == (set(), alone, [])


@pytest.mark.parametrize(
    ("action", "scriptlet", "kinds"),
    [
        ("install", "%post", {"install-failed"}),
        ("install", "%pre", {"install-failed"}),
        ("install", "%preun", {"removal-failed"}),
        ("update", "%post", {"upgrade-failed"}),
        ("update", "%pre", {"upgrade-failed"}),
    ],
)
def test_failing_scriptlets(monkeypatch: pytest.MonkeyPatch, action: str, scriptlet: str, kinds: set[str]) -> None:
    """Only the package with the scriptlet fails, so everything else is tried. That another one failed is no excuse."""
    problem = (scriptlet, "after", "tool")
    expected = {(kind, "tool") for kind in kinds}
    assert run(monkeypatch, action, problem) == (expected, set(), [])
    assert run(monkeypatch, action, problem, (scriptlet, "before", "tool")) == (set(), expected, [])
    for older in ("%pre", "%post"):
        known = {(older, side, "tool-libs") for side in ("before", "after")}
        caused, existing, _ = run(monkeypatch, action, problem, *known)
        assert caused == expected
        assert {item for _, item in existing} == {"tool-libs"}


def test_failure_that_hides_another_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """If packages already failed all together, for example because of their files, each one is tried alone."""
    conflict = {("install", side, "tool", "tool-libs") for side in ("before", "after")}
    assert run(monkeypatch, "install", *conflict) == (set(), {("install-failed", ALL)}, [])
    caused, existing, _ = run(monkeypatch, "install", *conflict, ("%post", "after", "tool"))
    assert (caused, existing) == ({("install-failed", "tool")}, {("install-failed", ALL)})


def test_scriptlet_that_already_fails_in_the_published_package(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one of bluez-hid2hci does that. Its update can still be tried, and it fails in the same way there."""
    everywhere = [("%post", side, "tool") for side in TASK["versions"]]
    assert run(monkeypatch, "update", *everywhere) == (set(), set(), [])
    assert run(monkeypatch, "update", *everywhere, ("%post", "after", "tool-libs"))[0] == {
        ("upgrade-failed", "tool-libs")
    }
    # Without %pre, there is nothing to update.
    everywhere = [("%pre", side, "tool") for side in TASK["versions"]]
    assert run(monkeypatch, "update", *everywhere) == (set(), {("update-untested", "tool")}, [])


def test_words_about_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """The report shows what the scriptlet says, without what is different in every run."""
    monkeypatch.setattr(System, "problems", {("%post", "after", "tool")})
    [change] = set().union(*transactions.install(System(), "after", {"tool": "2-1"}))
    assert change.detail.splitlines() == [
        "Error in %post scriptlet",
        "/var/tmp/rpm-tmp: line 1: /opt/tool-2-1/setup: No such file or directory",  # noqa: S108 - Nobody uses it.
        "exit status 127",
    ]


@pytest.mark.parametrize(
    ("action", "step"),
    [
        ("install", ("install", "after")),
        ("install", ("remove", "after")),
        ("update", ("install", "published")),
        ("update", ("upgrade", "after")),
        ("update", ("downgrade", "published")),
    ],
)
def test_transaction_that_does_not_finish(monkeypatch: pytest.MonkeyPatch, action: str, step: tuple[str, str]) -> None:
    """This neither proves a break nor that everything works."""
    noun = {"install": "installation", "update": "update"}[action]
    text = f"The {noun} of `tool` and 1 more did not finish: it took too long."
    assert run(monkeypatch, action, unfinished=(step,)) == (set(), set(), [text])


@pytest.mark.parametrize(
    ("action", "problem", "step", "kind"),
    [
        ("install", ("%post", "after", "tool"), ("remove", "after"), "install-failed"),
        ("update", ("%post", "after", "tool"), ("downgrade", "published"), "upgrade-failed"),
        # The build without the PR has these too.
        ("update", ("keep", "tool"), ("downgrade", "published"), "stays-old"),
        ("update", ("%pre", "published", "tool"), ("upgrade", "after"), "update-untested"),
    ],
)
def test_failure_before_something_takes_too_long(
    monkeypatch: pytest.MonkeyPatch, action: str, problem: tuple[str, ...], step: tuple[str, str], kind: str
) -> None:
    """What is proven until then counts, and the report also says what did not finish."""
    *found, unfinished = run(monkeypatch, action, problem, unfinished=(step,))
    assert found == ([{(kind, "tool")}, set()] if "after" in problem else [set(), {(kind, "tool")}])
    assert unfinished[0].endswith("did not finish: it took too long.")


def test_control_that_does_not_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    """The failure with the PR is still proven, but nobody knows whether the PR causes it."""
    caused, existing, unfinished = run(
        monkeypatch, "install", ("install", "after"), unfinished=(("install", "before"), ("install", "published"))
    )
    assert (caused, existing) == ({("install-failed", ALL)}, set())
    assert [text.partition(": ")[0] for text in unfinished] == [
        "For 4.0 without this PR",
        "For the published packages alone",
    ]


@pytest.mark.parametrize(
    ("status", "output", "reason"),
    [
        (0, "Complete!", None),
        (1, FAILURE.format("%post", "tool", "2-1"), None),
        (1, "Failed to resolve the transaction:\nProblem: nothing provides b needed by a", None),
        (1, "Failed to download packages\n Librepo error: Status code: 503 for https://a/b.rpm", "Status code: 503"),
        (1, "  - installing package a-1-1 needs 5MB more space on the / filesystem", "needs 5MB more space"),
        (-9, "", "SIGKILL"),
        (None, "", "more than 45 minutes"),
    ],
)
def test_failures_that_say_nothing_about_the_packages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int | None, output: str, reason: str | None
) -> None:
    """If a server is down, dnf returns the same number as for packages that nobody can install."""

    def run_dnf(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if status is None:
            raise subprocess.TimeoutExpired(command, 1)
        return subprocess.CompletedProcess(command, status, output)

    monkeypatch.setattr(transactions.subprocess, "run", run_dnf)
    monkeypatch.setattr(transactions.System, "pauses", [])
    system = transactions.System(tmp_path, tmp_path, [], [])
    if reason:
        with pytest.raises(UnfinishedError, match=reason):
            system.dnf("install", ["a"], "published")
    else:
        assert system.dnf("install", ["a"], "published") == (output if status else "")


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((0, "a 1-1\nb 1:2-1\n", ""), {"a": "1-1", "b": "1:2-1"}),
        ((1, "a 0:1-1\npackage b is not installed\n", "warning: something\n"), {"a": "1-1"}),
        ((2, "package a is not installed\npackage b is not installed\n", ""), {}),
        # If the database is broken, only the messages are different.
        ((2, "package a is not installed\npackage b is not installed\n", "error: bad\nerror: x\n"), "`error: bad`"),
        ((1, "a 1-1\npackage b is not installed\n", "error: bad\n"), "`error: bad`"),
        ((0, "a 1-1\n", ""), "no answer for `b`"),
        ((1, "", ""), "no answer for `a`"),
        ((-9, "a 1-1\npackage b is not installed\n", ""), "it was stopped by SIGKILL"),
    ],
)
def test_installed_versions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: tuple[int, str, str], expected: object
) -> None:
    """Without a certain answer, nobody knows whether a package was installed or removed."""
    monkeypatch.setattr(transactions.subprocess, "run", lambda *_, **__: subprocess.CompletedProcess([], *answer))
    system = transactions.System(tmp_path, tmp_path, [], [])
    if isinstance(expected, dict):
        assert system.versions(iter("ab")) == expected
    else:
        with pytest.raises(UnfinishedError, match=f"^rpm cannot tell what is installed, {expected}$"):
            system.versions(iter("ab"))


@pytest.mark.skipif(not shutil.which("rpm") or os.geteuid() != 0, reason="needs RPM, and only root can use it here")
def test_broken_database(tmp_path: Path) -> None:
    """The real tool says that nothing is installed then."""
    system = transactions.System(tmp_path, tmp_path, [], [])
    subprocess.run(["rpm", f"--root={system.root}", "--initdb"], check=True)
    assert system.versions(["tool"]) == {}
    [database] = system.root.rglob("rpmdb.sqlite")
    database.write_bytes(b"\1" * 9999)
    with pytest.raises(UnfinishedError, match="rpm cannot tell what is installed, `error: "):
        system.versions(["tool"])


@pytest.mark.parametrize(("action", "calls"), [("install", 3), ("update", 5)])
def test_database_that_breaks_later(monkeypatch: pytest.MonkeyPatch, action: str, calls: int) -> None:
    """The last question comes after the removal or the downgrade."""
    asked: list[object] = []
    look_up = System.versions

    def versions(self: System, names: Iterable[str]) -> dict[str, str]:
        asked.append(names)
        if len(asked) == calls:
            raise UnfinishedError("rpm cannot tell")
        return look_up(self, names)

    monkeypatch.setattr(System, "versions", versions)
    word = {"install": "installation", "update": "update"}[action]
    problem = f"The {word} of `tool` and 1 more did not finish: rpm cannot tell."
    assert run(monkeypatch, action) == (set(), set(), [problem])
    assert len(asked) == calls


def test_server_that_is_down_for_a_while(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The check takes hours, so a short failure of the server must not end it. But it does not wait for ever."""
    failure = (1, "Librepo error: Status code: 502 for https://a/b.rpm")
    results = iter(subprocess.CompletedProcess([], *answer) for answer in [failure, (0, "Complete!"), *[failure] * 9])
    waited: list[int] = []
    monkeypatch.setattr(transactions.subprocess, "run", lambda *_, **__: next(results))
    monkeypatch.setattr(transactions.time, "sleep", waited.append)
    monkeypatch.setattr(transactions.System, "pauses", [1, 2, 3])
    system = transactions.System(tmp_path, tmp_path, [], [])
    assert system.dnf("install", ["a"], "published") == ""
    assert waited == [1]
    for _ in range(2):
        with pytest.raises(UnfinishedError, match="502"):
            system.dnf("install", ["a"], "published")
        assert waited == [1, 2, 3]


def test_package_stays_at_its_old_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exit code of dnf does not tell that it held back a package."""
    system = System()
    monkeypatch.setattr(System, "problems", {("keep", "tool-libs")})
    versions = TASK["versions"]
    changes = set().union(*transactions.update(system, "after", versions["published"], versions["after"]))
    assert {(KINDS[change.kind].level, change.kind, change.item) for change in changes} == {
        ("fail", "stays-old", "tool-libs")
    }


class Crate(System):
    """A system on which another package brings one along that needs exactly the old version of its crate."""

    def dnf(self, command: str, packages: list[str], *sides: str, hide: bool = False) -> str:
        """Hold back everything for as long as that package is there. Without the PR, it has a new version too."""
        if command == "upgrade" and self.packages.pop("tool-feature", "") and sides[-1] == "after":
            return ""
        output = super().dnf(command, packages, *sides, hide=hide)
        if sides == ("published",):
            self.packages["tool-feature"] = "1-1"
        return output


@pytest.mark.parametrize(("dropped", "is_held_back"), [([], True), (["tool-feature", "tool-other"], False)])
def test_package_for_a_dropped_feature(
    monkeypatch: pytest.MonkeyPatch, dropped: list[str], *, is_held_back: bool
) -> None:
    """It is left out, also if another package needs it. Everything else is still updated."""
    monkeypatch.setattr(System, "problems", set())
    monkeypatch.setattr(transactions, "System", Crate)
    caused, existing, unfinished = transactions.run(Path(), Path(), TASK | {"action": "update", "dropped": dropped})
    assert {(change.kind, change.item) for change in caused} == (
        {("stays-old", "tool"), ("stays-old", "tool-libs")} if is_held_back else set()
    )
    assert (existing, unfinished) == (set(), [])


def test_package_that_rpm_cannot_remove(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Then the update says nothing."""
    answers = [subprocess.CompletedProcess([], *answer) for answer in ((0, ""), (1, "error: it is broken\n"))]
    monkeypatch.setattr(transactions.subprocess, "run", lambda *_, **__: answers.pop(0))
    system = transactions.System(tmp_path, tmp_path, [], [])
    system.erase(["a"])
    with pytest.raises(UnfinishedError, match="rpm could not remove a package, `error: it is broken`"):
        system.erase(["a"])


def test_report_says_what_was_left_out() -> None:
    """Otherwise, nobody would know that the check did not try everything."""
    works = [("update", 1, 1)]
    assert transactions.describe(works, [], ["a"]).endswith(
        "downgraded; 1 package left out, because it is for a feature that a Rust crate dropped"
    )
    assert transactions.describe(works, [], ["a", "b"]).endswith(
        "; 2 packages left out, because they are for features that a Rust crate dropped"
    )


def test_report_says_how_many_packages_worked() -> None:
    """A reader must not think that everything was installed if it was only tried."""
    assert transactions.describe([], []) == "no packages"
    works = [("install", 3, 3), ("update", 1, 1)]
    assert transactions.describe(works, []) == "3 packages installed and removed, 1 package updated and downgraded"
    mixed = [("install", 3, 3), ("install", 24, 0), ("update", 2, 0)]
    assert transactions.describe(mixed, []) == "3 of 27 installed and removed, 0 of 2 updated and downgraded"
    same = [("install", 3, 3), ("update", 0, 0)]
    assert transactions.describe(same, []) == "3 packages installed and removed, nothing to update"
    assert transactions.describe([("update", 0, 0)], []) == "no packages"


@pytest.mark.parametrize(("action", "expected"), [("install", {"tool", "tool-libs"}), ("update", {"tool"})])
def test_package_that_keeps_its_version(action: str, expected: set[str]) -> None:
    """An update does nothing with it, so nobody can say that it worked. The same applies to one that is gone."""
    versions = TASK["versions"] | {"after": {"tool": "2-1", "tool-libs": "1-1"}}
    task = TASK | {"action": action, "names": [*TASK["names"], "tool-gone"], "versions": versions}
    assert transactions.changing(task) == expected


def test_report_names_packages_that_dnf_never_installs() -> None:
    """If another component has a higher version, the new package is only a file in the repository."""
    text = "; `a` not tried, because dnf prefers another package with the same name"
    assert transactions.describe([], ["a"]) == f"no packages{text}"
    assert transactions.describe([("install", 1, 1)], ["a"]).endswith(f"nothing to update{text}")
    assert "; `a`, `b`, `c`, `d`, `e` and 2 more not tried" in transactions.describe([], list("abcdefg"))


def test_packages_that_the_new_build_no_longer_has(monkeypatch: pytest.MonkeyPatch) -> None:
    """One that is obsoleted has to go. For one that just disappears, the metadata check has a finding."""
    monkeypatch.setattr(System, "problems", {("keep", "tool-old"), ("keep", "tool-gone")})
    published = {"tool": "1-1", "tool-old": "1-1", "tool-gone": "1-1"}
    monkeypatch.setitem(TASK["versions"], "published", published)
    changes = set().union(*transactions.update(System(), "after", published, {"tool": "2-1", "tool-old": ""}))
    assert {(change.kind, change.item, change.detail) for change in changes} == {
        ("stays-old", "tool-old", "1-1 instead of not installed")
    }
