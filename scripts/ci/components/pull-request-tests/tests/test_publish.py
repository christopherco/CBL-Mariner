# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check where publish.sh puts a report, with a stand-in for GitHub."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

PUBLISH = Path(__file__).resolve().parents[1] / "publish.sh"
# Answers from files and notes every call. The last argument is the jq filter.
GH = """#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "$FAKE/calls"
case "$*" in
  "api markdown "*) cat "$FAKE/rendered.html" ;;
  "api --paginate repos/owner/fork/issues?creator=github-actions%5Bbot%5D&state=all"*)
    jq --raw-output "${!#}" "$FAKE/issues.json" ;;
  "api repos/owner/fork/issues --input issue.json "*) echo 99 ;;
  "api repos/owner/fork/issues/"*"/comments --field body=@comment.md "*) echo "https://github.com/$2#comment" ;;
  *) exit 1 ;;
esac
"""

pytestmark = pytest.mark.skipif(not shutil.which("jq"), reason="needs jq, which GitHub's runners have")


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create the artifacts in the current directory, and a GitHub without issues."""
    sha = "0123456789abcdef0123456789abcdef01234567"
    pull = {"number": 7, "title": "fix(foo): bar", "user": {"login": "owner"}, "head": {"sha": sha}}
    (tmp_path / "work/pull-request").mkdir(parents=True)
    (tmp_path / "work/pull-request/pull-request.json").write_text(json.dumps(pull), encoding="utf-8")
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "gh").write_text(GH, encoding="utf-8")
    (fake / "gh").chmod(0o755)
    (fake / "rendered.html").write_text("<p>harmless</p>", encoding="utf-8")
    (fake / "issues.json").write_text("[]", encoding="utf-8")
    monkeypatch.chdir(tmp_path / "work")
    for name in ("GH_AW_AGENT_OUTPUT", "GH_AW_DETECTION_CONCLUSION", "GITHUB_STEP_SUMMARY", "LOGS_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "FAKE": str(fake),
        "GITHUB_OUTPUT": str(fake / "output"),
        "GITHUB_REPOSITORY": "owner/fork",
        "GITHUB_RUN_ID": "1",
        "NUMBER": "7",
        "PATH": f"{fake}{os.pathsep}{os.environ['PATH']}",
    }.items():
        monkeypatch.setenv(name, value)
    return fake


def _publish(github: Path, *options: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the script. Return its result and the calls that would have changed something on GitHub."""
    result = subprocess.run(["bash", str(PUBLISH), *options], check=False, capture_output=True, text=True)
    calls = (github / "calls").read_text(encoding="utf-8").splitlines()
    return result, [call for call in calls if not call.startswith(("api markdown ", "api --paginate "))]


def test_first_report_creates_the_issue(github: Path) -> None:
    """Start an issue for a pull request that has none."""
    result, writes = _publish(github)
    assert result.returncode == 0, result.stderr
    assert [call.split()[1] for call in writes] == ["repos/owner/fork/issues", "repos/owner/fork/issues/99/comments"]
    output = (github / "output").read_text(encoding="utf-8")
    assert output == "url=https://github.com/repos/owner/fork/issues/99/comments#comment\n", "the workflow reads this"


def test_next_report_goes_to_the_same_issue(github: Path) -> None:
    """Keep the reports about a pull request together, and apart from those about others."""
    issues = [
        {"number": 9, "body": "<!-- pull-request-tests: 7 -->"},
        {"number": 5, "body": "Text\n\n<!-- pull-request-tests: 7 -->\n"},
        {"number": 4, "body": "<!-- pull-request-tests: 7 -->", "pull_request": {"url": "u"}},
        {"number": 3, "body": "<!-- pull-request-tests: 77 -->"},
        {"number": 2, "body": None},
    ]
    (github / "issues.json").write_text(json.dumps(issues), encoding="utf-8")
    result, writes = _publish(github)
    assert result.returncode == 0, result.stderr
    assert [call.split()[1] for call in writes] == ["repos/owner/fork/issues/5/comments"], "the oldest that matches"


def test_failed_lookup_does_not_create_another_issue(github: Path) -> None:
    """Keep the reports together even if GitHub does not answer properly."""
    (github / "issues.json").write_text("not JSON", encoding="utf-8")
    result, writes = _publish(github)
    assert result.returncode != 0, "the run has to fail visibly"
    assert writes == [], "there may be an issue already"


def test_misspelled_option_does_not_publish(github: Path) -> None:
    """Change nothing if someone wants a dry run but writes something else."""
    (github / "calls").touch()
    result, writes = _publish(github, "--dryrun")
    assert result.returncode != 0, "the option does not exist"
    assert writes == [], "nobody asked for that"


def test_dry_run_changes_nothing(github: Path) -> None:
    """Show what would happen."""
    result, writes = _publish(github, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert writes == [], "GitHub stays as it is"
    assert "Would create this issue" in result.stdout, "there is none yet"
    assert not (github / "output").exists(), "there is no comment to link to"


def test_report_that_would_reach_others_is_not_published(github: Path) -> None:
    """Rely on GitHub's own renderer to find what report.py missed."""
    link = '<a href="https://github.com/o/r/pull/1" data-hovercard-type="pull_request">text</a>'
    (github / "rendered.html").write_text(link, encoding="utf-8")
    result, writes = _publish(github)
    assert result.returncode == 1, "the run has to fail visibly"
    assert writes == [], "a comment cannot be taken back"
