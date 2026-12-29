# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Keep the report and its explanation as comments on the issue about a pull request (PR).

Several workflows share that issue, and it belongs to Pull Request Status. So this only adds
comments, and hides older ones of this check.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from actions import api, api_list
from problems import UnfinishedError

if TYPE_CHECKING:
    from collections.abc import Iterator

HELPER = Path(__file__).resolve().parent.parent / "pull-request-status/issue.py"
BOT = "github-actions[bot]"
REPORT = "<!-- compatibility-report -->"
EXPLANATION = "<!-- compatibility-explanation -->"
# The helper adds this to the report, with the number of the run. Pull Request Status looks for it everywhere in a
# comment, so no text from a PR or an agent may contain it.
RUN_LINE = "<!-- run "
MINIMIZE = """
mutation($id: ID!) {
  minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) { minimizedComment { isMinimized } }
}
"""


def _write(first_line: str, text: str) -> str:
    """Return the text of a comment that this check recognizes later."""
    return f"{first_line}\n{text.replace(RUN_LINE, '<!--run ')}"


def _own(repository: str, issue: int, *first_lines: str) -> Iterator[dict[str, Any]]:
    """List the comments of this check, the oldest first. Anybody can write one that starts with the same line."""
    for comment in api_list(f"repos/{repository}/issues/{issue}/comments"):
        if comment["user"]["login"] == BOT and comment["body"].startswith(first_lines):
            yield comment


def publish(pull: dict[str, Any], text: str) -> str:
    """Add a report to the issue about a PR, which exists already. Return its address."""
    with tempfile.TemporaryDirectory() as directory:
        file, output = Path(directory) / "report.md", Path(directory) / "output"
        file.write_text(_write(REPORT, text), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(HELPER), "comment", pull["repository"], str(pull["number"]), str(file)],
            check=False,
            env=os.environ | {"GITHUB_OUTPUT": str(output)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
        )
        if result.returncode:
            reason = " ".join(result.stdout.strip().splitlines()[-1:]).removeprefix("::error::")
            raise UnfinishedError(reason or f"the helper ended with exit code {result.returncode}")
        return output.read_text(encoding="utf-8").strip().removeprefix("url=")


def hide_older(repository: str, address: str) -> None:
    """Hide the reports and explanations of earlier runs, given the address of the new report."""
    if place := re.search(r"/issues/(\d+)#", address):
        for comment in _own(repository, int(place[1]), REPORT, EXPLANATION):
            if comment["html_url"] != address:
                api("graphql", "-f", f"query={MINIMIZE}", "-f", f"id={comment['node_id']}")


def newest_report(repository: str, issue: int) -> str:
    """Return the text of the newest report on an issue, or nothing."""
    return next((comment["body"] for comment in reversed([*_own(repository, issue, REPORT)])), "")


def explain(repository: str, issue: int, text: str) -> str:
    """Add an explanation below the report, and return its address."""
    return api(f"repos/{repository}/issues/{issue}/comments", body={"body": _write(EXPLANATION, text)})["html_url"]
