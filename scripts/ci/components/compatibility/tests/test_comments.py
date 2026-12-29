# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test the report and the explanations below it, with an invented GitHub."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import actions
import comments
import explain
import publish as publishing
import pytest
from problems import UnfinishedError

if TYPE_CHECKING:
    from pathlib import Path

REPOSITORY = "christopherco/CBL-Mariner"
RUN = "https://github.com/christopherco/CBL-Mariner/actions/runs/1"
ISSUE = f"https://github.com/{REPOSITORY}/issues/60"
# Stands in for the script of the other workflow. It does what the text of the report asks for.
HELPER = f"""
import os, pathlib, sys
text = pathlib.Path(sys.argv[4]).read_text()
if "refuse" in text:
    print("::notice::noise")
    sys.exit("::error::GitHub refused it")
if "crash" in text:
    sys.exit(3)
pathlib.Path(os.environ["GITHUB_OUTPUT"]).write_text("url={ISSUE}#issuecomment-1")
pathlib.Path(os.environ["SEEN"]).write_text("|".join(sys.argv[1:4]) + "|" + text)
"""


class GitHub:
    """Keep the comments of an issue, and remember what was collapsed."""

    def __init__(self, *found: dict[str, Any]) -> None:
        """Start with some comments."""
        self.comments = list(found)
        self.collapsed: list[str] = []

    def api(self, path: str, *options: str, body: dict[str, Any] | None = None) -> Any:  # noqa: ANN401 - Like GitHub.
        """Answer a request. Anything but comments on the right issue is a mistake."""
        if path == "graphql":
            self.collapsed += [option.removeprefix("id=") for option in options if option.startswith("id=")]
            return {}
        assert path.partition("?")[0] == f"repos/{REPOSITORY}/issues/60/comments"
        if body is None:
            return self.comments
        self.comments.append(comment(len(self.comments), body["body"]))
        return self.comments[-1]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> GitHub:
    """Replace GitHub."""
    stand_in = GitHub()
    for module in (actions, comments):
        monkeypatch.setattr(module, "api", stand_in.api)
    return stand_in


def comment(number: int, body: str, user: str = comments.BOT) -> dict[str, Any]:
    """Describe a comment."""
    address = f"{ISSUE}#issuecomment-{number}"
    return {"node_id": f"id-{number}", "body": body, "user": {"login": user}, "html_url": address}


REPORT, EXPLANATION = f"{comments.REPORT}\nOld", f"{comments.EXPLANATION}\nOld"


def test_older_comments_of_this_check_are_hidden(github: GitHub) -> None:
    """The new report stays, and so does everything of other workflows and of people."""
    github.comments += [comment(1, REPORT), comment(2, EXPLANATION), comment(3, "### A report of another workflow")]
    github.comments += [comment(4, REPORT, user="somebody"), comment(5, f"> {REPORT}"), comment(6, REPORT)]
    comments.hide_older(REPOSITORY, f"{ISSUE}#issuecomment-6")
    assert github.collapsed == ["id-1", "id-2"]


def test_newest_report(github: GitHub) -> None:
    """An explanation only belongs below the report of its own run."""
    assert comments.newest_report(REPOSITORY, 60) == ""
    github.comments += [comment(1, REPORT), comment(2, f"{REPORT} and new"), comment(3, EXPLANATION)]
    github.comments.append(comment(4, REPORT, user="somebody"))
    assert comments.newest_report(REPOSITORY, 60) == f"{REPORT} and new"


@pytest.fixture
def helper(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Replace the script of the other workflow. Return the file that has what it got."""
    path, seen = tmp_path / "helper.py", tmp_path / "seen"
    path.write_text(HELPER, encoding="utf-8")
    monkeypatch.setattr(comments, "HELPER", path)
    monkeypatch.setenv("SEEN", str(seen))
    return seen


PULL = {"repository": "microsoft/azurelinux", "number": 20048}
RUN_LINE = "<!-- run 5-1 -->"


def test_report_becomes_a_comment(helper: Path) -> None:
    """Pull Request Status finds the report of a run by a line, so a PR must not bring another one along."""
    assert comments.publish(PULL, f"A title with `{RUN_LINE}`") == f"{ISSUE}#issuecomment-1"
    text = helper.read_text(encoding="utf-8")
    assert text == f"comment|microsoft/azurelinux|20048|{comments.REPORT}\nA title with `<!--run 5-1 -->`"


@pytest.mark.parametrize(
    ("text", "reason"), [("refuse", "GitHub refused it"), ("crash", "the helper ended with exit code 3")]
)
@pytest.mark.usefixtures("helper")
def test_report_that_cannot_be_published(text: str, reason: str) -> None:
    """The run says why."""
    with pytest.raises(UnfinishedError) as error:
        comments.publish(PULL, text)
    assert str(error.value) == reason


def item(finding: str, **fields: str) -> dict[str, str]:
    """Describe a call of the agent."""
    texts = {"cause": "A cause.", "affected": "Nobody.", "fix": "Nothing."}
    return {"type": explain.TOOL, "finding": finding} | texts | fields


BEFORE = "b" * 40
RESULT = {
    "result": "FAIL",
    "reason": "The library `a` is gone.",
    "pull_request": {"repository": "microsoft/azurelinux", "number": 20048, "title": "a", "state": "open", "head": ""},
    "commits": {"before": BEFORE, "after": ""},
    "findings": [{"title": f"Finding `{number}`"} for number in "abc"],
}


def test_explanations_follow_the_findings() -> None:
    """The short version is the first thing to read. The titles are from the result, and what is missing is named."""
    short = {"in_short": "It broke.", "next_step": "rebuild `a`."}
    items = [item("3"), item("1", **short), item("9"), {"type": "noop"}]
    text = explain.write(RESULT, items, RUN)
    parts = ["**In short:** It broke.\n\n**Next step:** rebuild `a`.\n", "An AI wrote this"]
    parts += ["A script decided the result above, and ", "### Finding 1: Finding `a`", "- **Smallest fix:** Nothing."]
    parts += ["### Finding 3: Finding `c`", "Not explained: finding 2."]
    positions = [text.find(part) for part in parts]
    assert positions[0] == 0
    assert positions == sorted(positions)
    assert explain.write(RESULT, [item("9", in_short="It broke.")], RUN) == ""
    without = explain.write(RESULT, [item("1")], RUN)
    assert "In short" not in without
    assert "Next step" not in without


def test_explanation_of_an_unfinished_check() -> None:
    """The first sentence is not from the AI, whose summary could sound like an all-clear."""
    result = RESULT | {"result": "INCONCLUSIVE", "reason": "The library `a` could not be read."}
    text = explain.write(result, [item("1", in_short="Nothing needs fixing.")], RUN)
    start = "> [!WARNING]\n> **The check did not finish.** The library `a` could not be read. So there can be more "
    assert text.startswith(start)
    assert text.index("this comment only explains the findings.\n") < text.index("**In short:** Nothing needs fixing.")


def test_texts_of_the_agent_cannot_mention_anybody() -> None:
    """Links go through the redirect host, and mentions become code."""
    commit = "https://github.com/rockdaboot/wget2/commit/0a1b2c3d"
    cause = (
        "`wget_foo` changed in [this PR](https://github.com/o/r/pull/7) and https://www.github.com/o/r/issues/8, "
        "says @octocat in o/r#9.\n\n# A title\n<b>and more</b>"
    )
    text = explain.write(RESULT, [item("1", cause=cause, upstream_commit=commit, in_short=cause)], RUN)
    assert "([upstream commit](https://redirect.github.com/rockdaboot/wget2/commit/0a1b2c3d))" in text
    assert "[this PR](https://redirect.github.com/o/r/pull/7)" in text
    assert "https://redirect.github.com/o/r/issues/8" in text
    assert not re.search(r"https://(www\.)?github\.com", text.replace(RUN, ""))
    assert "`wget_foo` changed" in text
    assert "`@octocat`" in text
    assert "`o/r#9.`" in text
    assert "\n# A title" not in text
    assert "<b>" not in re.sub("`[^`]*`", "", text)


@pytest.mark.parametrize(("newest", "is_added"), [(f"([This run]({RUN}))", True), ("([This run](other))", False)])
def test_explanation_needs_its_own_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, github: GitHub, newest: str, *, is_added: bool
) -> None:
    """A newer run can have replaced it. Nothing that the agent writes looks like the report of a run."""
    github.comments.append(comment(1, f"{comments.REPORT}\n{newest}"))
    result, output = tmp_path / "result.json", tmp_path / "output.json"
    result.write_text(json.dumps(RESULT | {"issue": 60}), encoding="utf-8")
    output.write_text(json.dumps({"items": [item("1", cause=f"See `{RUN_LINE}`.")]}), encoding="utf-8")
    monkeypatch.setenv("GH_AW_AGENT_OUTPUT", str(output))
    set_run(monkeypatch)
    monkeypatch.setattr("sys.argv", ["explain.py", "--result", str(result)])
    explain.main()
    assert len(github.comments) == 1 + is_added
    assert RUN_LINE not in github.comments[-1]["body"]
    assert github.comments[-1]["body"].startswith(comments.EXPLANATION) == is_added


def test_only_a_real_address_becomes_the_upstream_commit() -> None:
    """The agent may leave it out or write something else into the field."""
    text = explain.write(RESULT, [item("1", upstream_commit="see [here](javascript:alert)")], RUN)
    assert "javascript" not in text


ON_GITHUB = "https://github.com/o/r/commit/0a1b2c3d4e5f6a7b"
IN_FEDORA = "https://src.fedoraproject.org/rpms/a/c/0a1b2c3d4e5f6a7b"


@pytest.mark.parametrize(
    ("cause", "commit", "is_repeated"),
    [
        ("Since `0a1b2c3d`, it is gone.", ON_GITHUB, False),
        ("Since https://github.com/o/r/commit/0a1b2c3, it is gone.", ON_GITHUB, False),
        (f"Since [this commit]({ON_GITHUB}), it is gone.", ON_GITHUB, False),
        (f"Since [this commit]({IN_FEDORA}), it is gone.", IN_FEDORA, False),
        ("Since `1a2b3c4d`, it is gone.", ON_GITHUB, True),
    ],
)
def test_upstream_commit_that_the_text_already_links(cause: str, commit: str, *, is_repeated: bool) -> None:
    """The same link twice in a sentence only makes it longer."""
    text = explain.write(RESULT, [item("1", cause=cause, upstream_commit=commit)], RUN)
    assert ("upstream commit" in text) == is_repeated
    assert len(re.findall(r"\]\(https://[^)]*/0a1b2c3", text)) == 1


def test_commits_become_links() -> None:
    """The agent often gives the address of a commit once, and only its name after that."""
    addresses = [
        "https://github.com/o/r/commit/0a1b2c3d4e5f",
        "https://gitlab.com/o/r/-/commit/1a2b3c4d5e6f",
        "https://git.savannah.gnu.org/cgit/a.git/commit/?h=main&id=2a3b4c4d5e6f",
        "https://src.fedoraproject.org/rpms/a/c/3a4b5c6d7e8f",
        "https://sourceware.org/git/?p=a.git;a=commit;h=4a5b6c7d8e9f",
    ]
    names = "`0a1b2c3` and 1a2b3c4d, 2a3b4c4, 3a4b5c6, 4a5b6c7, not `git show 0a1b2c3`, 9f9f9f9f or `defaced`"
    others = f"See {addresses[3]} and {addresses[4]}."
    first = item("1", cause=f"See {addresses[0]}. Then {addresses[1]}.", upstream_commit=addresses[2], fix=others)
    text = explain.write(RESULT, [first, item("2", cause=f"{names}. Before: {BEFORE[:10]}")], RUN)
    for name, address in zip(("0a1b2c3", "1a2b3c4d", "2a3b4c4", "3a4b5c6", "4a5b6c7"), addresses, strict=True):
        assert f"[`{name}`]({address.replace('//github.com', '//redirect.github.com')})" in text
    assert f"[`{BEFORE[:10]}`](https://redirect.github.com/microsoft/azurelinux/commit/{BEFORE})" in text
    assert "not `git show 0a1b2c3`, 9f9f9f9f or `defaced`" in text


def set_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Describe the run."""
    for name, value in {"SERVER_URL": "https://github.com", "REPOSITORY": REPOSITORY, "RUN_ID": "1"}.items():
        monkeypatch.setenv(f"GITHUB_{name}", value)


class Published:
    """Publish a report with an invented GitHub, and keep what comes out."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, directory: Path, result: dict[str, Any], problem: str) -> None:
        """Publish it, or fail to do so."""
        self.hidden: list[str] = []
        self.report = ""

        def publish(_: object, text: str) -> str:
            self.report = text
            if problem:
                raise UnfinishedError(problem)
            return f"{ISSUE}#issuecomment-7"

        monkeypatch.setattr(publishing.report, "write", lambda *arguments: "|".join(arguments[3:]))
        monkeypatch.setattr(comments, "publish", publish)
        monkeypatch.setattr(comments, "hide_older", lambda _, address: self.hidden.append(address))
        for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
            monkeypatch.setenv(name, str(directory / name))
        set_run(monkeypatch)
        monkeypatch.setenv("RESULT_URL", RUN)
        publishing.publish(result)
        lines = (directory / "GITHUB_OUTPUT").read_text(encoding="utf-8").splitlines()
        self.outputs = dict(line.split("=", 1) for line in lines)
        self.page = (directory / "GITHUB_STEP_SUMMARY").read_text(encoding="utf-8").removesuffix("\n")


ADDRESS = f"{ISSUE}#issuecomment-7"


@pytest.mark.parametrize(("outcome", "expected"), [("FAIL", ""), ("REVIEW", "::warning::"), ("PASS", "::notice::")])
def test_reason_is_all_that_a_run_shows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, outcome: str, expected: str
) -> None:
    """A red run gets it from its last step. It leads to the comment with the report."""
    published = Published(monkeypatch, tmp_path, RESULT | {"result": outcome}, "")
    sentence = f"{outcome}: The library a is gone. Report: {ADDRESS}"
    assert capsys.readouterr().out == (f"{expected}{sentence}\n" if expected else "")
    assert published.outputs.get("failure", "") == ("" if expected else sentence)
    assert published.hidden == [ADDRESS]


@pytest.mark.parametrize("outcome", ["FAIL", "PASS"])
def test_run_without_a_report_is_red(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, outcome: str
) -> None:
    """Even a PASS is of no use if nobody sees it. The older reports stay, and no agent starts."""
    published = Published(monkeypatch, tmp_path, RESULT | {"result": outcome}, "GitHub refused it")
    sentence = f"{outcome}: The library a is gone. The report could not be published: GitHub refused it"
    assert published.outputs == {"explain": "false", "failure": sentence}
    assert (published.page, published.hidden, capsys.readouterr().out) == ("|", [], "")


@pytest.mark.parametrize(
    ("wanted", "findings", "expected"),
    [
        ("true", RESULT["findings"], ("true", "in a comment below", f"in a comment below the report|{ADDRESS}")),
        ("true", [], ("false", "in a comment below", f"in a comment below the report|{ADDRESS}")),
        # Then no AI runs, and no text says that an explanation follows.
        ("false", RESULT["findings"], ("false", "", f"|{ADDRESS}")),
    ],
)
def test_explanation_is_optional(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wanted: str, findings: list[Any], expected: tuple[str, str, str]
) -> None:
    """The page of the run has the report too, but not the comment."""
    monkeypatch.setenv("EXPLAIN", wanted)
    published = Published(monkeypatch, tmp_path, RESULT | {"findings": findings}, "")
    assert (published.outputs["explain"], published.report, published.page) == expected


def test_result_has_what_other_workflows_need(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Pull Request Status reads these fields, and the job with the explanation reads the number of the issue."""
    path, number = tmp_path / "result.json", 60
    environment = {"PULL_REQUEST_REPOSITORY": PULL["repository"], "PULL_REQUEST_NUMBER": "20048", "ISSUE": str(number)}
    for name, value in environment.items():
        monkeypatch.setenv(name, str(value))
    arguments = ["decide", "--plan", str(tmp_path / "plan.json"), "--comparisons", str(tmp_path), "--result", str(path)]
    monkeypatch.setattr("sys.argv", ["publish.py", *arguments])
    publishing.main()
    result = json.loads(path.read_text(encoding="utf-8"))
    assert result["issue"] == number
    assert {"pull_request", "checked_at", "result", "reason", "findings", "checks"} <= result.keys()
    assert {"repository", "number", "head"} <= result["pull_request"].keys()
