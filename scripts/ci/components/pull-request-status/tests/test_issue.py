# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that each pull request gets one issue, and that nothing shows up where nobody asked for it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import issue
import pytest

if TYPE_CHECKING:
    from samples import FakeGitHub

ISSUES = "repos/owner/fork/issues"
LINE = "<!-- pull-request-status up/stream 7 -->"
TRIAL_LINE = "<!-- pull-request-status-trial up/stream 7 -->"


def _entry(number: int, body: str) -> dict[str, Any]:
    """Describe an issue like GitHub."""
    return {"number": number, "body": body}


@pytest.mark.parametrize(
    ("others", "found"),
    [
        ([], None),
        ([_entry(9, f"{LINE}\nText"), _entry(5, f"{LINE}\r\nText"), _entry(6, LINE)], 5),
        ([_entry(3, "<!-- pull-request-status up/stream 77 -->"), _entry(2, "")], None),
        ([_entry(3, "<!-- pull-request-status up/streams 7 -->"), _entry(2, f"Text\n{LINE}")], None),
        ([_entry(3, TRIAL_LINE), _entry(2, "<!-- compatibility-check up/stream 7 -->")], None),
    ],
)
def test_oldest_issue_about_the_pull_request_counts(
    fake: FakeGitHub, others: list[dict[str, Any]], found: int | None
) -> None:
    """Keep everything about one pull request together, and apart from everything else."""
    fake.issues = others
    assert issue.find("up/stream", 7, trial=False) == found


def test_first_issues_are_found_by_their_last_line(fake: FakeGitHub) -> None:
    """Continue the issues from before there was a status."""
    fake.issues = [_entry(5, "Text\n\n<!-- pull-request-tests: 7 -->\n")]
    assert issue.find("microsoft/azurelinux", 7, trial=False) == 5  # noqa: PLR2004 - the issue above
    assert issue.find("microsoft/azurelinux", 77, trial=False) is None, "another pull request"
    assert issue.find("microsoft/azurelinux", 7, trial=True) is None, "trials leave it alone"


@pytest.mark.parametrize(
    ("author", "trial", "shows_up"), [("Owner", False, True), ("x", False, False), ("owner", True, False)]
)
def test_new_issue_shows_up_upstream_only_for_own_pull_requests(
    fake: FakeGitHub, author: str, *, trial: bool, shows_up: bool
) -> None:
    """Leave the pull requests of other people alone."""
    fake.answers["repos/up/stream/pulls/7"] = {"title": "fix(foo): #1 @user", "user": {"login": author}}
    number = issue.create("up/stream", 7, trial=trial)
    [created] = fake.issues
    assert created["number"] == number, "what GitHub returned"
    assert issue.subject(created, trial=trial) == ("up/stream", 7), "the next workflow has to find it"
    assert issue.subject(created, trial=not trial) is None, "trials and real results do not mix"
    assert created["title"] == f"{'Trial: ' if trial else ''}PR 7: fix(foo): #\u200b1 @\u200buser", (
        "without live references"
    )
    assert ("up/stream#7" in created["body"]) == shows_up, "this form creates the link upstream"
    assert ("https://redirect.github.com/up/stream/pull/7" in created["body"]) != shows_up, "this one does not"


def test_failed_lookup_does_not_create_another_issue(fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    """Rather fail than split what belongs together."""
    fake.broken.add("graphql")
    monkeypatch.setattr("sys.argv", ["issue.py", "ensure", "up/stream", "7"])
    with pytest.raises(SystemExit, match="::error::GitHub"):
        issue.main()
    assert fake.changes == []


def test_new_issue_is_visible_before_the_next_job_starts(fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the concurrency group until GitHub shows the issue. Otherwise the next job creates another one."""
    fake.answers["repos/up/stream/pulls/7"] = {"title": "x", "user": {"login": "x"}}
    searches = iter([None, None, 100])
    waits: list[float] = []
    monkeypatch.setattr(issue, "find", lambda *_, **__: next(searches))
    monkeypatch.setattr(issue.time, "sleep", waits.append)
    issue.create("up/stream", 7, trial=False)
    assert len(waits) == 2, "it was not there twice"  # noqa: PLR2004 - as said


def test_comment_names_its_run(fake: FakeGitHub) -> None:
    """Let Pull Request Status find the report of a run."""
    fake.issues = [_entry(5, LINE)]
    fake.answers[f"{ISSUES}/5/comments"] = {"html_url": "https://example.org/5"}
    assert issue.comment("up/stream", 7, "Text\n", trial=False) == "https://example.org/5"
    assert fake.changes == [(f"{ISSUES}/5/comments", {"body": "Text\n\n<!-- run 1-2 -->\n"})]


def test_comment_that_would_reach_others_is_not_published(fake: FakeGitHub) -> None:
    """Rely on GitHub's own renderer to find what everything else missed."""
    fake.issues = [_entry(5, LINE)]
    fake.rendered = (
        '<a data-hovercard-type="pull_request" class="x" href="https://github.com/o/r/pull/1#discussion">text</a>'
    )
    with pytest.raises(RuntimeError, match=r"github\.com/o/r/pull/1"):
        issue.comment("up/stream", 7, "Text", trial=False)
    assert fake.changes == [], "a comment cannot be taken back"
    assert issue.live("Text", "https://github.com/o/r/pull/1") == [], "unless that is intended"


def test_comment_needs_an_issue(fake: FakeGitHub) -> None:
    """Never create an issue outside of the concurrency group."""
    with pytest.raises(RuntimeError, match="no issue"):
        issue.comment("up/stream", 7, "Text", trial=False)
    assert fake.changes == []
