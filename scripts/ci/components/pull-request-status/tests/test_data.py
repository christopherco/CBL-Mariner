# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that results survive on their branch, and that tests can be repeated from there."""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
from data import MAX_MINUTES, Data, Pull
from problems import find, version
from samples import both, make_record, make_test

if TYPE_CHECKING:
    from pathlib import Path

NAME = "microsoft/azurelinux"


@pytest.fixture
def remote(tmp_path: Path) -> str:
    """Create an empty repository."""
    path = tmp_path / "remote"
    subprocess.run(["git", "init", "--quiet", "--bare", str(path)], check=True)
    return str(path)


def test_branch_keeps_everything(tmp_path: Path, remote: str) -> None:
    """Start the branch, add to it, and find all of it again."""
    first = Data(tmp_path / "first", remote, "data")
    assert first.pulls == {}, "the branch does not exist yet"
    pull = first.pull(NAME, 7)
    pull.add(make_record(2), {"new": both(b"echo 1\r\n")})
    pull.info["title"] = "fix(foo): bär"
    pull.save()
    first.push()

    second = Data(tmp_path / "second", remote, "data")
    found = second.pull(NAME, 7)
    assert (found.info, found.runs, found.tests) == (pull.info, pull.runs, pull.tests)
    assert (found.directory / "tests/new/x86_64.sh").read_bytes() == b"echo 1\r\n", "scripts stay as they are"
    found.add(make_record(1), {})
    assert [run["run"] for run in found.runs] == [1, 2], "in the order in which they finished"
    second.push()

    first.pull(NAME, 8).save()
    with pytest.raises(RuntimeError, match="git failed"):
        first.push()
    log = subprocess.run(
        ["git", f"--git-dir={remote}", "log", "--format=%an", "data"], check=True, capture_output=True, text=True
    )
    assert log.stdout == "github-actions[bot]\n" * 2, "no change of somebody else gets lost"


def _scripts(directory: Path, arch: str = "x86_64") -> dict[str, bytes]:
    """Read the saved scripts for an architecture."""
    return {file.parent.name: file.read_bytes() for file in directory.glob(f"tests/*/{arch}.sh")}


def _repeated(test: dict[str, Any], **scripts: bytes) -> dict[str, Any]:
    """Say on which architectures a run has only repeated a script, and which one."""
    for arch, script in scripts.items():
        test["results"][arch] |= {"script": version(script), "repeated": True}
    return test


def test_different_tests_of_the_same_name_are_kept_apart(tmp_path: Path) -> None:
    """Do not let a pass of one agent's test close a problem that another agent's test has found."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, tests=[make_test("a", "failed")]), {"a": both(b"1")})
    problem = {"title": "Crash", "url": "", "tests": ["a", "b"]}
    tests = [make_test("a", "passed"), make_test("a-2", "passed"), make_test("b", "failed")]
    pull.add(make_record(2, problems=[problem], tests=tests), {"a": both(b"2"), "a-2": both(b"3"), "b": both(b"4")})
    assert [test["name"] for test in pull.runs[1]["tests"]] == ["a-3", "a-2", "b"], "its own names stay free"
    assert pull.runs[1]["problems"][0]["tests"] == ["a-3", "b"]
    assert _scripts(tmp_path) == {"a": b"1", "a-3": b"2", "a-2": b"3", "b": b"4"}
    assert Pull(tmp_path, NAME, 7).runs == pull.runs, "the files agree"


@pytest.mark.parametrize(
    ("origin", "script", "name"),
    [("new", b"1", "a"), ("changed", b"2", "a"), ("repeated", None, "a"), ("new", None, "a-2")],
)
def test_same_test_keeps_its_name(tmp_path: Path, origin: str, script: bytes | None, name: str) -> None:
    """Follow a test across runs if it is the same, or if the agent has corrected it on purpose."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, tests=[make_test("a", "failed")]), {"a": both(b"1")})
    pull.add(make_record(2, tests=[make_test("a", "passed", origin=origin)]), {"a": both(script)} if script else {})
    assert pull.runs[1]["tests"][0]["name"] == name


def test_one_equal_script_does_not_make_it_the_same_test(tmp_path: Path) -> None:
    """Keep a problem open if the test of another agent only has the same name and the same script on x86_64."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, tests=[make_test("a", "passed", "failed")]), {"a": both(b"1")})
    pull.add(make_record(2, tests=[make_test("a", "passed", "passed")]), {"a": {"x86_64": b"1", "aarch64": b"2"}})
    assert pull.runs[1]["tests"][0]["name"] == "a-2"
    assert _scripts(tmp_path, "aarch64") == {"a": b"1", "a-2": b"2"}
    assert [(problem.title, problem.state) for problem in find(pull.runs)] == [("`a` fails", "open")]


def test_run_can_publish_again_after_a_correction(tmp_path: Path) -> None:
    """Recognize its test by the version from back then, but keep the corrected one."""
    pull = Pull(tmp_path, NAME, 7)
    first = make_record(1, tests=[make_test("a", "failed", "failed")])
    pull.add(first, {"a": both(b"1")})
    pull.add(make_record(2, tests=[make_test("a", "passed", "passed", origin="changed")]), {"a": both(b"2")})
    pull.add(first | {"attempt": 2}, {"a": both(b"1")})
    assert [(run["attempt"], run["tests"][0]["name"]) for run in pull.runs] == [(2, "a"), (1, "a")]
    assert _scripts(tmp_path) == _scripts(tmp_path, "aarch64") == {"a": b"2"}


@pytest.mark.parametrize("order", [(2, 3), (3, 2)])
@pytest.mark.parametrize(
    ("levels", "scripts", "expected"),
    [
        # The agent of run 3 has only repeated the test on x86_64, and could not know that run 2 corrected it there.
        (("passed", "passed"), {"aarch64": b"3"}, {"x86_64": b"2", "aarch64": b"3", "minutes": 30, "reboot": True}),
        # It could not test aarch64, so its correction is for that too.
        (("passed",), {"x86_64": b"3"}, {"x86_64": b"3", "aarch64": b"3", "minutes": MAX_MINUTES, "reboot": False}),
    ],
)
def test_corrections_can_come_in_any_order(
    tmp_path: Path, order: tuple[int, ...], levels: tuple[str, ...], scripts: dict[str, bytes], expected: dict[str, Any]
) -> None:
    """Keep the newest version for each architecture, with limits that do for all of them."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, tests=[make_test("a", "passed")]), {"a": {"x86_64": b"1"}})
    changed = {
        2: (make_test("a", "passed", "passed", origin="changed", minutes=30, reboot=True), {"x86_64": b"2"}),
        3: (make_test("a", *levels, origin="changed", reason="Better"), scripts),
    }
    if len(levels) == 1:
        changed[2][1]["aarch64"] = b"2"
    for number in order:
        test, own = changed[number]
        pull.add(make_record(number, tests=[test]), {"a": own})
    saved = {arch: _scripts(tmp_path, arch)["a"] for arch in ("x86_64", "aarch64")}
    how = pull.tests["a"]
    assert saved | {key: how[key] for key in ("minutes", "reboot")} == expected
    assert (how["reason"], how["architectures"]) == ("Better", ["x86_64", "aarch64"])


def test_correction_that_an_agent_could_not_know_stays(tmp_path: Path) -> None:
    """Show failures of the saved script, although a later agent has only repeated an older one there."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, tests=[make_test("a", "passed", "passed")]), {"a": both(b"1")})
    # Its packages do not build for aarch64, so the correction is for that too.
    pull.add(make_record(2, tests=[make_test("a", "passed", origin="changed")]), {"a": {"x86_64": b"2"}})
    later = _repeated(make_test("a", "passed", "passed", origin="changed"), aarch64=b"1")
    pull.add(make_record(3, tests=[later]), {"a": {"x86_64": b"3"}})
    assert (_scripts(tmp_path), _scripts(tmp_path, "aarch64")) == ({"a": b"3"}, {"a": b"2"})
    again = _repeated(make_test("a", "passed", "failed", origin="repeated"), x86_64=b"3", aarch64=b"2")
    pull.add(make_record(4, mode="repeat", tests=[again]), {})
    assert [(problem.title, problem.state) for problem in find(pull.runs)] == [("`a` fails", "open")]


def test_nothing_is_done_if_a_script_is_lost(tmp_path: Path) -> None:
    """Say so if the records call a script the newest that is not there anymore."""
    pull = Pull(tmp_path, NAME, 7)
    pull.info["head"] = make_record(1)["commit"]
    pull.add(make_record(1, tests=[make_test("a", "passed", "passed")]), {"a": {"x86_64": b"1", "aarch64": b"2"}})
    pull.add(make_record(3, tests=[make_test("a", "passed", origin="changed")]), {"a": {"x86_64": b"3"}})
    assert pull.waiting == ["a"], "aarch64 has no result with the correction"
    # Another agent has happened to write the same script. So run 3 has corrected nothing, not even for aarch64.
    other = _repeated(make_test("a", "passed", "passed", origin="changed"), aarch64=b"2")
    pull.add(make_record(2, tests=[other]), {"a": {"x86_64": b"3"}})
    again = _repeated(make_test("a", "passed", "passed", origin="repeated"), x86_64=b"3", aarch64=b"3")
    pull.add(make_record(4, mode="repeat", tests=[again]), {})
    assert pull.waiting == ["a"]


def test_saved_script_stays_if_nobody_knows_its_version(tmp_path: Path) -> None:
    """Correct a test of the first runs, which did not note their versions, only where the agent did."""
    first = make_record(1, tests=[make_test("a", "passed", "passed")])
    Pull(tmp_path, NAME, 7).add(first, {"a": both(b"1")})
    (tmp_path / "runs/1-1.json").write_text(json.dumps(first), encoding="utf-8")
    pull = Pull(tmp_path, NAME, 7)
    pull.info["head"] = first["commit"]
    # This agent could not know the script of run 1, and has repeated an even older one.
    corrected = _repeated(make_test("a", "passed", "passed", origin="changed"), x86_64=b"0")
    pull.add(make_record(2, tests=[corrected]), {"a": {"aarch64": b"2"}})
    assert (_scripts(tmp_path), _scripts(tmp_path, "aarch64")) == ({"a": b"1"}, {"a": b"2"})
    again = _repeated(make_test("a", "passed", "passed", origin="repeated"), x86_64=b"1", aarch64=b"2")
    pull.add(make_record(3, mode="repeat", tests=[again]), {})
    assert pull.waiting == [], "nothing contradicts that"


def test_each_architecture_keeps_its_own_script(tmp_path: Path) -> None:
    """Repeat each script where it belongs. If an architecture could not be tested, a correction is for it too."""
    pull = Pull(tmp_path, NAME, 7)
    for origin, levels, scripts, expected in (
        ("new", ("passed", "passed"), {"x86_64": b"x1", "aarch64": b"a1"}, (b"x1", b"a1")),
        ("changed", ("passed", "passed"), {"aarch64": b"a2"}, (b"x1", b"a2")),
        # The agent has only run the saved one again.
        ("changed", ("passed",), {"x86_64": b"x1"}, (b"x1", b"a2")),
        ("changed", ("passed",), {"x86_64": b"x3"}, (b"x3", b"x3")),
    ):
        record = make_record(len(pull.runs) + 1, tests=[make_test("a", *levels, origin=origin)])
        pull.add(record, {"a": scripts})
        assert (_scripts(tmp_path)["a"], _scripts(tmp_path, "aarch64")["a"]) == expected


def test_new_test_is_also_for_an_architecture_that_was_broken(tmp_path: Path) -> None:
    """Test it there as soon as its packages build, unless the agent chose to leave it out."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, untested=["aarch64"], tests=[make_test("a", "passed")]), {"a": {"x86_64": b"1"}})
    assert (pull.tests["a"]["architectures"], _scripts(tmp_path, "aarch64")) == (["x86_64", "aarch64"], {"a": b"1"})
    assert pull.tests["a"]["minutes"] == MAX_MINUTES, "nobody knows how long it takes there"
    pull.add(make_record(2, untested=[], tests=[make_test("b", "passed")]), {"b": {"x86_64": b"2"}})
    corrected = make_test("b", "passed", origin="changed")
    pull.add(make_record(3, untested=["aarch64"], tests=[corrected]), {"b": {"x86_64": b"3"}})
    assert (pull.tests["b"]["architectures"], _scripts(tmp_path, "aarch64")) == (["x86_64"], {"a": b"1"})


def test_same_results_count_once(tmp_path: Path) -> None:
    """Replace the first attempt of a run if only its last job ran again, but not if all tests did."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, tests=[make_test("a", "failed")]), {"a": both(b"1")})
    for attempt in (1, 2):
        pull.add(make_record(2, attempt=attempt, tests=[make_test("a", "failed")]), {"a": both(b"2")})
    pull.add(make_record(3, attempt=3, tests=[make_test("b", "passed")]) | {"run": 2}, {"b": both(b"3")})
    names = [(run["run"], run["attempt"], run["tests"][0]["name"]) for run in pull.runs]
    assert names == [(1, 1, "a"), (2, 2, "a-2"), (2, 3, "b")]
    assert sorted(file.name for file in tmp_path.glob("runs/*")) == ["1-1.json", "2-2.json", "2-3.json"]
    assert pull.tests.keys() == {"a", "a-2", "b"}


def test_first_tests_have_one_script_for_all_architectures(tmp_path: Path) -> None:
    """Recognize those on the data branch from before each architecture got a script of its own."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, tests=[make_test("a", "failed")]), {"a": both(b"1")})
    (tmp_path / "tests/a/x86_64.sh").rename(tmp_path / "tests/a/script.sh")
    pull.add(make_record(2, tests=[make_test("a", "passed")]), {"a": {"aarch64": b"1"}})
    assert pull.runs[1]["tests"][0]["name"] == "a", "it is the same test"


def test_repeat_that_overtakes_an_agent_does_not_undo_its_correction(tmp_path: Path) -> None:
    """Keep the newer script, although the repeat of the old one started later."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, tests=[make_test("a", "failed")]), {"a": both(b"1")})
    pull.add(make_record(3, mode="repeat", tests=[make_test("a", "failed", origin="repeated")]), {})
    pull.add(make_record(4, held_back=True, tests=[make_test("a", "passed", origin="changed")]), {})
    pull.add(make_record(2, tests=[make_test("a", "passed", origin="changed")]), {"a": both(b"2")})
    assert _scripts(tmp_path) == {"a": b"2"}


def test_name_of_a_test_that_was_never_saved_is_free(tmp_path: Path) -> None:
    """Let a later agent close what one that stopped early has found."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, held_back=True, tests=[make_test("a", "failed")]), {})
    pull.add(make_record(2, tests=[make_test("a", "passed")]), {"a": both(b"2")})
    assert pull.runs[1]["tests"][0]["name"] == "a"


def test_new_test_does_not_rename_a_repeated_one(tmp_path: Path) -> None:
    """Keep them apart if an agent that nobody checked has changed a test whose changed version is saved, too."""
    pull = Pull(tmp_path, NAME, 7)
    pull.add(make_record(1, tests=[make_test("a-changed", "failed")]), {"a-changed": both(b"1")})
    tests = [make_test("a-changed", "failed", origin="repeated"), make_test("a-changed", "failed")]
    pull.add(make_record(2, held_back=True, tests=tests), {})
    assert [test["name"] for test in pull.runs[1]["tests"]] == ["a-changed", "a-changed-2"]


def test_mistake_in_a_file_is_easy_to_find(tmp_path: Path) -> None:
    """People correct results by hand."""
    pull = Pull(tmp_path / "pulls/o/r/7", NAME, 7)
    pull.add(make_record(1), {})
    (pull.directory / "runs/1-1.json").write_text("{", encoding="utf-8")
    with pytest.raises(RuntimeError, match=r"^o/r/7/runs/1-1\.json is not valid JSON$"):
        Pull(pull.directory, NAME, 7)


def test_missing_repository_is_no_empty_branch(tmp_path: Path) -> None:
    """Fail if GitHub cannot be reached, instead of starting with nothing."""
    with pytest.raises(RuntimeError, match="git failed"):
        Data(tmp_path / "data", str(tmp_path / "nowhere"), "data")


def test_tests_are_kept_for_a_repeat(tmp_path: Path) -> None:
    """Keep the newest version of each test in the old order, and forget no architecture."""
    pull = Pull(tmp_path, NAME, 7)
    tests = [
        make_test("boot", "passed", fixed=True),
        make_test("b", "passed", "failed", fresh=True),
        make_test("a", "passed"),
    ]
    pull.add(make_record(1, tests=tests), {"boot": both(b"x"), "b": both(b"b1"), "a": both(b"a1")})
    tests = [
        make_test("c", "passed"),
        make_test("b", "passed", "passed", origin="changed", minutes=20, reboot=True),
        make_test("a", "passed", origin="repeated", reason=""),
    ]
    pull.add(make_record(2, tests=tests), {"c": both(b"c2"), "b": both(b"b2")})
    assert sorted(pull.tests, key=lambda name: pull.tests[name]["position"]) == ["b", "a", "c"], "no fixed checks"
    assert pull.tests["b"] == {
        "position": 1,
        "added_by": "1-1",
        "reason": "Reason of b",
        "minutes": 20,
        "reboot": True,
        "fresh": True,
        "architectures": ["x86_64", "aarch64"],
    }
    assert pull.tests["c"]["added_by"] == "2-1", "so it starts in new VMs"
    assert pull.tests["a"]["reason"] == "Reason of a", "what was held back replaces nothing"
    assert _scripts(tmp_path)["b"] == b"b2"

    tests = [make_test("b", "passed", origin="changed", minutes=5), make_test("d", "passed")]
    pull.add(make_record(9, started="2026-01-01T12:00:00Z", tests=tests), {"b": both(b"b9"), "d": both(b"d9")})
    assert pull.tests["b"]["minutes"] == 20, "an older run that comes later replaces nothing"  # noqa: PLR2004 - as above
    assert _scripts(tmp_path)["b"] == b"b2"
    assert pull.tests["d"]["position"] == 4, "but it can add tests"  # noqa: PLR2004 - after the other three

    tests = [make_test("b", "passed", origin="changed", minutes=5)]
    pull.add(make_record(10, tests=tests), {"b": both(b"b10")})
    how = pull.tests["b"]["architectures"], pull.tests["b"]["minutes"]
    assert how == (["x86_64", "aarch64"], MAX_MINUTES), "aarch64 may have been broken this time"
