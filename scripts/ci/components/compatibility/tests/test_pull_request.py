# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test how the two commits and the components of a pull request (PR) are found."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pull_request
import pytest
from pull_request import RejectedError, UnfinishedError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

UPSTREAM, FORK = pull_request.REPOSITORIES
AUTHOR = {"name": "Test", "email": "test@example.org"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("20048", (UPSTREAM, 20048)),
        (" #20048 ", (UPSTREAM, 20048)),
        ("https://github.com/microsoft/azurelinux/pull/20048", (UPSTREAM, 20048)),
        ("https://github.com/Microsoft/AzureLinux/pull/20048/files?w=1#diff-1", (UPSTREAM, 20048)),
        ("github.com/christopherco/CBL-Mariner/pull/15", (FORK, 15)),
        ("microsoft/azurelinux#20048", (UPSTREAM, 20048)),
    ],
)
def test_input(text: str, expected: tuple[str, int]) -> None:
    """A number means microsoft/azurelinux, and a link can come from any page of the PR."""
    assert pull_request.parse(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "wget2",
        "20048x",
        "-1",
        "https://github.com/microsoft/azurelinux/issues/20048",
        "https://github.com/torvalds/linux/pull/1",
        "torvalds/linux#1",
        "https://github.com.example.org/microsoft/azurelinux/pull/1",
        "$(id)",
    ],
)
def test_other_input_is_rejected(text: str) -> None:
    """Everything else ends the run with a sentence."""
    with pytest.raises(RejectedError):
        pull_request.parse(text)


def test_reason_for_a_rejection(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """The step itself does not fail, because GitHub would show its exit code above the reason."""
    monkeypatch.setattr(sys, "argv", ["pull_request.py", "identify", "--plan", str(tmp_path / "plan")])
    monkeypatch.setenv("PULL_REQUEST", f"wget2\nreport=true\n{'x' * 200}")
    for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.setenv(name, str(tmp_path / name))
    assert pull_request.main() == 0
    lines = (tmp_path / "GITHUB_OUTPUT").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("rejected='wget2 report=true xxx")
    assert lines[0].endswith("xxx...' is neither the number of a pull request nor a link to one.")
    assert lines[1:] == ["report=false"]
    assert not (tmp_path / "plan").exists()
    assert "::" not in capsys.readouterr().out


def test_other_branches_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """The published packages are those of 4.0."""
    pull = {"base": {"ref": "3.0-dev"}}
    monkeypatch.setattr(pull_request, "api", lambda _: pull)
    with pytest.raises(RejectedError, match=r"3\.0-dev"):
        pull_request.identify("1")


def git(checkout: Path, *arguments: str, environment: dict[str, str] | None = None) -> str:
    """Run git with a fixed identity."""
    identity = [f"user.{name}={value}" for name, value in AUTHOR.items()]
    command = ["git", "-C", str(checkout), "-c", identity[0], "-c", identity[1], *arguments]
    variables = os.environ | (environment or {})
    return subprocess.run(command, check=True, capture_output=True, encoding="utf-8", env=variables).stdout.strip()


@pytest.fixture
def history(tmp_path: Path) -> tuple[Path, list[str]]:
    """Create a branch with five commits. Return the checkout and the commits, newest first."""
    git(tmp_path, "init", "--quiet", "--initial-branch=4.0")
    for number in range(5):
        (tmp_path / "file").write_text(str(number), encoding="utf-8")
        git(tmp_path, "add", "file")
        git(tmp_path, "commit", "--quiet", "--message", str(number))
    return tmp_path, git(tmp_path, "rev-list", "HEAD").splitlines()


Commit = tuple[str, int, int]


def land(checkout: Path, *commits: Commit) -> list[str]:
    """Add commits with these subjects, author times and commit times. Return them, oldest first."""
    result = []
    for subject, written, landed in commits:
        dates = {"GIT_AUTHOR_DATE": f"@{written} +0200", "GIT_COMMITTER_DATE": f"@{landed} +0000"}
        command = ["commit", "--quiet", "--allow-empty", "--message", f"{subject}\n\nMore about it."]
        git(checkout, *command, environment=dates)
        result.append(git(checkout, "rev-parse", "HEAD"))
    return result


@pytest.mark.parametrize(
    ("landed", "expected"),
    [
        # Rebased: all commits are new, and landed at the same time.
        ([("other", 1, 500), ("one", 10, 900), ("two", 20, 900), ("three", 30, 900)], 0),
        # The first commit has already landed with another PR.
        ([("other", 1, 500), ("one", 10, 800), ("two", 20, 900), ("three", 30, 900)], 1),
        # Another PR landed at the same time.
        ([("other", 1, 500), ("fix", 15, 900), ("two", 20, 900), ("three", 30, 900)], 1),
        ([("other", 1, 500), ("one", 11, 900), ("two", 20, 900), ("three", 30, 900)], 1),
        # Squashed into one commit.
        ([("other", 1, 500), ("other", 2, 600), ("the whole PR", 40, 900)], 1),
    ],
)
def test_commits_of_a_merged_pull_request(
    monkeypatch: pytest.MonkeyPatch, history: tuple[Path, list[str]], landed: list[Commit], expected: int
) -> None:
    """They have the time of the merge commit and come from a commit in the PR. GitHub often only links the last one."""
    checkout, _ = history
    own = [
        {"sha": subject, "commit": {"author": AUTHOR | {"date": f"1970-01-01T00:00:{written}Z"}, "message": subject}}
        for subject, written in (("one", 10), ("two", 20), ("three", 30))
    ]
    monkeypatch.setattr(pull_request, "api_list", lambda path: own if path.endswith("/pulls/15/commits") else [])
    monkeypatch.setattr(pull_request, "api", lambda _: [{"number": 2995}, {"number": 15}])
    commits = land(checkout, *landed)
    land(checkout, ("later", 50, 950))
    plan = {"repository": UPSTREAM, "number": 15, "after": commits[-1]}
    assert pull_request.before_merge(checkout, plan) == commits[expected]


def test_merge_commit_of_another_pull_request(monkeypatch: pytest.MonkeyPatch, history: tuple[Path, list[str]]) -> None:
    """If all of the PR has landed before, GitHub can name such a commit. It says nothing about this PR."""
    checkout, commits = history
    monkeypatch.setattr(pull_request, "api_list", lambda _: [])
    monkeypatch.setattr(pull_request, "api", lambda _: [{"number": 20629}])
    with pytest.raises(RejectedError, match="commit of another pull request"):
        pull_request.before_merge(checkout, {"repository": UPSTREAM, "number": 20568, "after": commits[1]})


def test_commits_that_landed_unchanged(monkeypatch: pytest.MonkeyPatch, history: tuple[Path, list[str]]) -> None:
    """The branch can also just move to the commits of the PR. Then they keep their times."""
    checkout, _ = history
    commits = land(checkout, ("other", 1, 500), ("one", 10, 600), ("two", 20, 700))
    own = [
        {"sha": commit, "commit": {"author": AUTHOR | {"date": "1970-01-01T00:00:00Z"}, "message": ""}}
        for commit in commits[1:]
    ]
    monkeypatch.setattr(pull_request, "api_list", lambda _: own)
    assert pull_request.before_merge(checkout, {"repository": UPSTREAM, "number": 1, "after": commits[2]}) == commits[0]


def test_open_pull_request_is_merged_into_the_tip(history: tuple[Path, list[str]]) -> None:
    """The PR started from an older commit. One that conflicts gives no result."""
    checkout, commits = history
    for number, name in ((1, "other"), (2, "file")):
        git(checkout, "switch", "--quiet", "--detach", commits[2])
        (checkout / name).write_text("changed", encoding="utf-8")
        git(checkout, "add", name)
        git(checkout, "commit", "--quiet", "--message", "PR")
        git(checkout, "update-ref", f"refs/pull/{number}/head", "HEAD")
    git(checkout, "remote", "add", "origin", str(checkout))
    git(checkout, "switch", "--quiet", "4.0")

    plan: dict[str, Any] = {"number": 1, "state": "open"}
    pull_request.choose_commits(plan, checkout)
    assert plan["before"] == commits[0]
    assert git(checkout, "rev-parse", f"{plan['after']}^1", f"{plan['after']}^2").split() == [commits[0], plan["head"]]

    git(checkout, "switch", "--quiet", "4.0")
    conflict: dict[str, Any] = {"number": 2, "state": "open"}
    with pytest.raises(UnfinishedError, match="conflicts"):
        pull_request.choose_commits(conflict, checkout)
    assert conflict["before"] == commits[0], "The report names the commits that conflict"
    assert conflict["head"] == git(checkout, "rev-parse", "refs/pull/2/head")


def changes(*names: str, kind: str = "changed") -> list[dict[str, str]]:
    """Describe what azldev finds."""
    return [{"component": "bash", "changeType": "unchanged"}] + [{"component": n, "changeType": kind} for n in names]


def test_components() -> None:
    """Deleted components count, and unchanged ones do not."""
    assert pull_request.list_components(1, changes("wget2", kind="deleted")) == {"wget2": "deleted"}
    assert pull_request.list_components(1, changes()) == {}
    most = ("a", "b", "c", "d", "kernel-srpm-macros")
    assert list(pull_request.list_components(1, changes(*most))) == list(most)


@pytest.fixture
def find_components(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., tuple[list[str], dict[str, Any]]]:
    """Run the step that finds the changed components. Return its outputs and the plan."""

    def run(*names: str, **known: Any) -> tuple[list[str], dict[str, Any]]:  # noqa: ANN401 - Parts of the plan.
        plan = {"number": 1, "changes_channels": False, "specs": [], "notes": [], **known}
        (tmp_path / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        monkeypatch.setattr(pull_request, "find_changes", lambda *_: changes(*names))
        monkeypatch.setattr(sys, "argv", ["pull_request.py", "components", "--plan", str(tmp_path)])
        for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
            monkeypatch.setenv(name, str(tmp_path / name))
        assert pull_request.main() == 0
        outputs = (tmp_path / "GITHUB_OUTPUT").read_text(encoding="utf-8").splitlines()
        return outputs, json.loads((tmp_path / "plan.json").read_text(encoding="utf-8"))

    return run


@pytest.mark.parametrize("is_mentioned", [False, True])
def test_pull_request_without_a_changed_package(
    find_components: Callable[..., tuple[list[str], dict[str, Any]]], *, is_mentioned: bool
) -> None:
    """The run is green. It says so if the PR sends later builds to other repositories, because nothing checks that."""
    (*outputs, notice), _ = find_components(changes_channels=is_mentioned)
    assert outputs == ["status=unchanged", "report=false"]
    assert notice.startswith("notice=PR 1 changes no package")
    assert ("repositories that later builds go to" in notice) == is_mentioned
    assert "lock file" not in notice


ONE = (
    "files of `foo`, but neither its spec in `specs/` nor its lock file. If the package should change, run "
    "`azldev comp update -p foo` and `azldev comp render -p foo`, because this check "
)
SEVERAL = (
    "files of `bar`, `foo`, but neither their specs in `specs/` nor their lock files. If a package should change, run "
    "`azldev comp update -p <name>` and `azldev comp render -p <name>`, because this check "
)


@pytest.mark.parametrize(
    ("files", "specs", "expected"),
    [
        (["base/comps/foo/foo.comp.toml", "base/comps/foo/a/\u00e4 b.patch"], ["foo2"], ONE),
        (["base/comps/bar/x", "locks/bar.lock", "base/comps/foo/x", "locks/foo2.lock"], [], ONE),
        (["base/comps/foo/x", "base/comps/bar/x"], [], SEVERAL),
        ([f"base/comps/p{number}/x" for number in range(9)], [], "`p4` and 4 more, but neither their specs "),
        (["base/comps/foo/x", "locks/foo.lock"], [], ""),
        # Another rule applies to a spec that changes without its lock file.
        (["base/comps/libxml++/x"], ["libxml++"], ""),
        # These belong to no package.
        (["base/comps/components.toml", "docs/base/comps/foo/x", "locks/README"], [], ""),
        # Nobody can call a package that, so it cannot bring any text into the report.
        (["base/comps/`foo` @bar/x"], [], ""),
        ([""], [], ""),
    ],
)
def test_change_without_an_effect(files: list[str], specs: list[str], expected: str) -> None:
    """Its author probably forgot a step, and would otherwise believe that the change is fine."""
    text = pull_request.without_effect(files, specs)
    assert expected in text
    assert bool(text) == bool(expected)


@pytest.mark.parametrize("names", [(), ("bar",)])
def test_note_about_a_change_without_an_effect(
    find_components: Callable[..., tuple[list[str], dict[str, Any]]], tmp_path: Path, names: tuple[str, ...]
) -> None:
    """If the PR changes no other package, only the page of the run and its annotation can say it. It stays green."""
    note = pull_request.without_effect(["base/comps/foo/x"], [])
    outputs, plan = find_components(*names, notes=[note])
    assert (plan["notes"], [*plan["components"]]) == ([note], [*names])
    if names:
        assert outputs == ["status=ready"]
    else:
        assert "to check. This PR changes files of foo, but neither its spec in specs/ nor" in outputs[-1]
        assert ONE in (tmp_path / "GITHUB_STEP_SUMMARY").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("specs", "names", "unnoticed"),
    [
        (["wget2"], ["wget2"], ""),
        # The specs did not have to change.
        ([], ["wget2"], ""),
        (["wget2"], [], "`wget2`, but"),
        (["a", "wget2"], ["wget2"], "`a`, but"),
        ([*"abcdefg"], [], "`a`, `b`, `c`, `d`, `e` and 2 more, but"),
    ],
)
def test_specs_that_azldev_overlooks(
    find_components: Callable[..., tuple[list[str], dict[str, Any]]], specs: list[str], names: list[str], unnoticed: str
) -> None:
    """If the lock files are out of date, a PR must not look as if it changed less than it does."""
    outputs, plan = find_components(*names, specs=specs)
    assert outputs == ["status=inconclusive" if unnoticed else "status=ready"]
    assert unnoticed in plan.get("problem", "")
    assert ("components" in plan) == (not unnoticed)


@pytest.fixture
def new_azldev(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a PR that changes the version of azldev, and a stand-in for container.sh that notes its calls."""
    git(tmp_path, "init", "--quiet", "--initial-branch=4.0")
    for version in ("trusted", "of-the-pr"):
        (tmp_path / pull_request.VERSION).write_text(f"{version}\n", encoding="utf-8")
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "--quiet", "--message", version)
    (tmp_path / "container.sh").write_text(
        """echo "$1 $(cat "$2/.azldev-version")" >> "$(dirname "$0")/calls"
        [ "$1" != "$FAILING" ] || exit "$STATUS"
        [ "$1" != changes ] || { mkdir -p "$3/changes" && echo '[]' > "$3/changes/changed-components.json"; }""",
        encoding="utf-8",
    )
    monkeypatch.setattr(pull_request, "HERE", tmp_path)
    (tmp_path / "scratch").mkdir()
    return tmp_path


def test_4_0_decides_which_azldev_looks_for_changes(new_azldev: Path) -> None:
    """The one of the PR could see none, and then the run would be green."""
    plan = {"number": 1, "before": "HEAD^", "after": "HEAD", "changes_azldev": True}
    assert pull_request.find_changes(plan, new_azldev, new_azldev / "scratch") == []
    calls = (new_azldev / "calls").read_text(encoding="utf-8").splitlines()
    assert calls == ["version of-the-pr", "azldev trusted", "changes of-the-pr"]


@pytest.mark.parametrize(
    ("failure", "error", "reason"),
    [
        (("version", pull_request.REFUSED), RejectedError, "PR 1 does not name a version of azldev"),
        (("changes", pull_request.REFUSED), RejectedError, "PR 1 does not pass the check of where sources come from"),
        (("changes", 1), UnfinishedError, "also changes the version of azldev"),
        (("azldev", 1), UnfinishedError, "could not be installed"),
    ],
)
def test_commits_that_azldev_does_not_compare(
    monkeypatch: pytest.MonkeyPatch, new_azldev: Path, failure: tuple[str, int], error: type[Exception], reason: str
) -> None:
    """Whatever stops it, the run does not end green, and says why."""
    monkeypatch.setenv("FAILING", failure[0])
    monkeypatch.setenv("STATUS", str(failure[1]))
    plan = {"number": 1, "before": "HEAD^", "after": "HEAD", "changes_azldev": True}
    with pytest.raises(error, match=reason):
        pull_request.find_changes(plan, new_azldev, new_azldev / "scratch")


def test_files_that_git_sees(monkeypatch: pytest.MonkeyPatch, history: tuple[Path, list[str]]) -> None:
    """A PR can keep azldev and a diff from showing its changes, but not git from listing its files."""
    checkout, _ = history
    spec = checkout / "specs/o/old/old.spec"
    spec.parent.mkdir(parents=True)
    spec.write_text("the same\n", encoding="utf-8")
    git(checkout, "add", "--all")
    git(checkout, "commit", "--quiet", "--message", "4.0")
    tip = git(checkout, "rev-parse", "HEAD")

    git(checkout, "mv", "specs/o/old", "specs/new")
    files = (".gitattributes", "specs/README.md", "specs/w/wget2/sources", pull_request.CHANNELS, pull_request.VERSION)
    for name in files:
        (checkout / name).parent.mkdir(parents=True, exist_ok=True)
        (checkout / name).write_text("* -diff\n", encoding="utf-8")
    (checkout / "specs/m").mkdir()
    (checkout / "specs/m/memtest86%2B").symlink_to("memtest86+")
    git(checkout, "add", "--all")
    git(checkout, "commit", "--quiet", "--message", "PR")
    git(checkout, "update-ref", "refs/pull/1/head", "HEAD")
    git(checkout, "remote", "add", "origin", str(checkout))
    git(checkout, "reset", "--quiet", "--hard", tip)

    plan = checkout / "plan/plan.json"
    plan.parent.mkdir()
    plan.write_text('{"number": 1, "state": "open"}', encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(checkout / "outputs"))
    command = ["pull_request.py", "commits", "--plan", str(plan.parent), "--checkout", str(checkout)]
    monkeypatch.setattr(sys, "argv", command)
    assert pull_request.main() == 0
    result = json.loads(plan.read_text(encoding="utf-8"))
    assert result["changes_azldev"]
    assert result["changes_channels"]
    assert result["specs"] == ["memtest86+", "old", "old.spec", "wget2"]
    assert (checkout / "outputs").read_text(encoding="utf-8") == f"before={tip}\n"

    nothing = {"changes_azldev": False, "changes_channels": False, "specs": [], "notes": []}
    assert pull_request.look_at_files(checkout, tip, tip) == nothing


def test_note_about_files_that_a_diff_hides(history: tuple[Path, list[str]]) -> None:
    """A PR can hide its files from a diff, and move them away. Both do not matter."""
    checkout, _ = history
    commits = [git(checkout, "rev-parse", "HEAD")]
    for name in ("foo", "bar"):
        (checkout / f"base/comps/{name}").mkdir(parents=True)
    file = checkout / "base/comps/bar/x"
    file.write_text("1\n" * 9, encoding="utf-8")
    for message in ("A", "B"):
        git(checkout, "add", ".")
        git(checkout, "commit", "--quiet", f"--message={message}")
        commits.append(git(checkout, "rev-parse", "HEAD"))
        (checkout / ".gitattributes").write_text("* -diff\n", encoding="utf-8")
        if file.exists():
            file.rename(checkout / "base/comps/foo/x")
    before, middle, after = commits
    assert ONE.replace("foo", "bar") in pull_request.look_at_files(checkout, before, middle)["notes"][0]
    assert SEVERAL in pull_request.look_at_files(checkout, middle, after)["notes"][0]


@pytest.mark.parametrize("names", [("kernel",), ("kernel-headers",), ("a", "b", "c", "d", "e", "f")])
def test_components_that_are_not_covered(names: tuple[str, ...]) -> None:
    """The kernel and large PRs end the run with a sentence."""
    with pytest.raises(RejectedError):
        pull_request.list_components(1, changes(*names))
