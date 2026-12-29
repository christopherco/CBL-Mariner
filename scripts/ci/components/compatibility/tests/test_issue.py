# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test the report issue and the explanations below it, with an invented GitHub."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import actions
import explain
import issue
import publish as publishing
import pytest

if TYPE_CHECKING:
    from pathlib import Path

REPOSITORY = "christopherco/CBL-Mariner"
MARKER = issue.marker("microsoft/azurelinux", 20048)
RUN = "https://github.com/christopherco/CBL-Mariner/actions/runs/1"


class GitHub:
    """Keep issues and comments, and remember what was collapsed."""

    def __init__(self, *issues: dict[str, Any], comments: tuple[dict[str, Any], ...] = ()) -> None:
        """Start with some issues."""
        self.issues = list(issues)
        self.comments = comments
        self.collapsed: list[str] = []

    def api(self, path: str, *options: str, body: dict[str, Any] | None = None) -> Any:  # noqa: ANN401 - Like GitHub.
        """Answer a request."""
        if path == "graphql":
            self.collapsed += [option.removeprefix("id=") for option in options if option.startswith("id=")]
            return {}
        if "/comments" in path:
            return list(self.comments)
        if body is None:
            return self.issues
        if "PATCH" not in options:
            self.issues.append(entry(100 + len(self.issues), body["body"]))
            return self.issues[-1]
        target = next(item for item in self.issues if str(item["number"]) == path.rsplit("/", 1)[1])
        target |= body
        return target


def entry(number: int, body: str, user: str = issue.BOT, **fields: object) -> dict[str, Any]:
    """Describe an issue or a comment."""
    fixed = {"number": number, "node_id": f"id-{number}", "body": body, "user": {"login": user}, "state": "open"}
    return fixed | fields


def publish(github: GitHub, monkeypatch: pytest.MonkeyPatch, *, is_open: bool = True) -> dict[str, Any]:
    """Publish a report."""
    for module in (actions, issue):
        monkeypatch.setattr(module, "api", github.api)
    return issue.publish(REPOSITORY, MARKER, "Title", "Text", is_open=is_open)


def test_only_own_issues_are_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Anybody can open an issue with the same text, and the bot has other issues and PRs."""
    github = GitHub(
        entry(1, f"{MARKER}\nold", user="somebody"),
        entry(2, f"{MARKER}\nold", pull_request={}),
        entry(3, f"quote: {MARKER}"),
        entry(4, issue.marker("microsoft/azurelinux", 2004)),
        entry(5, ""),
    )
    numbers = [publish(github, monkeypatch)["number"] for _ in range(2)]
    assert numbers == [105, 105], "The second report belongs into the same new issue"


@pytest.mark.parametrize(("is_open", "state"), [(True, "open"), (False, "closed")])
def test_issue_is_open_while_somebody_has_to_look(
    monkeypatch: pytest.MonkeyPatch, state: str, *, is_open: bool
) -> None:
    """A rerun can close the issue, and open it again."""
    before = "closed" if is_open else "open"
    result = publish(GitHub(entry(1, f"{MARKER}\nold", state=before)), monkeypatch, is_open=is_open)
    assert (result["number"], result["state"], result["body"]) == (1, state, f"{MARKER}\nText")


def test_old_explanations_are_collapsed(monkeypatch: pytest.MonkeyPatch) -> None:
    """They explain an earlier result. Comments of people stay."""
    text = f"{issue.EXPLANATION}\nOld"
    comments = (entry(7, text), entry(8, text, user="somebody"), entry(9, "A comment"))
    github = GitHub(entry(1, f"{MARKER}\nold"), comments=comments)
    publish(github, monkeypatch)
    assert github.collapsed == ["id-7"]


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


@pytest.mark.parametrize(("outcome", "expected"), [("FAIL", ""), ("REVIEW", "::warning::"), ("PASS", "::notice::")])
def test_reason_is_all_that_a_run_shows(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, outcome: str, expected: str
) -> None:
    """A red run gets it from its last step."""
    outputs, _ = publish_result(monkeypatch, tmp_path, RESULT | {"result": outcome})
    sentence = f"{outcome}: The library a is gone. Report: https://x/60"
    assert capsys.readouterr().out == (f"{expected}{sentence}\n" if expected else "")
    assert ("failure" in outputs) == (not expected)
    assert outputs.get("failure", sentence) == sentence


@pytest.mark.parametrize(
    ("wanted", "findings", "expected"),
    [
        ("true", RESULT["findings"], ("true", ["in a comment on the report issue", "in a comment below"])),
        ("true", [], ("false", ["in a comment on the report issue", "in a comment below"])),
        # Then no AI runs, and no text says that an explanation follows.
        ("false", RESULT["findings"], ("false", ["", ""])),
    ],
)
def test_explanation_is_optional(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wanted: str, findings: list[Any], expected: tuple[str, list[str]]
) -> None:
    """The page of the run has the report too, but not the comment."""
    monkeypatch.setenv("EXPLAIN", wanted)
    outputs, texts = publish_result(monkeypatch, tmp_path, RESULT | {"findings": findings})
    assert (outputs["explain"], texts) == expected


def publish_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: dict[str, Any]
) -> tuple[dict[str, str], list[str]]:
    """Publish a report. Return the outputs, and where the run page and the issue say that the explanation will be."""
    texts = {}
    monkeypatch.setattr(publishing.report, "write", lambda *arguments: arguments[-1])
    monkeypatch.setattr(publishing.report, "title", lambda _: "Title")
    monkeypatch.setattr(publishing.issue, "publish", lambda *arguments, **_: texts.update(issue=arguments[3]) or ENTRY)
    for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.setenv(name, str(tmp_path / name))
    environment = {"SERVER_URL": "https://github.com", "REPOSITORY": REPOSITORY, "RUN_ID": "1"}
    for name, value in environment.items():
        monkeypatch.setenv(f"GITHUB_{name}", value)
    monkeypatch.setenv("RESULT_URL", RUN)
    publishing.publish(result)
    lines = (tmp_path / "GITHUB_OUTPUT").read_text(encoding="utf-8").splitlines()
    page = (tmp_path / "GITHUB_STEP_SUMMARY").read_text(encoding="utf-8").removesuffix("\n")
    return dict(line.split("=", 1) for line in lines), [page, texts["issue"]]


ENTRY = {"html_url": "https://x/60"}
