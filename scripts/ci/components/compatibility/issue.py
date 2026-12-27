# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Keep one report issue for each checked pull request, with the explanations below it."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from actions import api, api_list

BOT = "github-actions[bot]"
EXPLANATION = "<!-- compatibility-explanation -->"
MINIMIZE = """
mutation($id: ID!) {
  minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) { minimizedComment { isMinimized } }
}
"""


def marker(repository: str, number: int) -> str:
    """Return the hidden first line of the report issue of a pull request."""
    return f"<!-- compatibility-check {repository} {number} -->"


def find(repository: str, first_line: str) -> dict[str, Any] | None:
    """Find the report issue of a pull request.

    Anybody can open an issue with the same title and text here, so only those count that
    workflows of this repository created.
    """
    for entry in api_list(f"repos/{repository}/issues?state=all&creator={quote(BOT)}"):
        mine = entry["user"]["login"] == BOT and "pull_request" not in entry
        if mine and (entry["body"] or "").startswith(first_line):
            return entry
    return None


def _collapse_explanations(repository: str, number: int) -> None:
    """Hide the explanations of an earlier result. GitHub shows them as outdated."""
    for comment in api_list(f"repos/{repository}/issues/{number}/comments"):
        if comment["user"]["login"] == BOT and comment["body"].startswith(EXPLANATION):
            api("graphql", "-f", f"query={MINIMIZE}", "-f", f"id={comment['node_id']}")


def publish(repository: str, first_line: str, title: str, body: str, *, is_open: bool) -> dict[str, Any]:
    """Write the report into its issue. The issue is open as long as somebody has to look at it."""
    fields = {"title": title, "body": f"{first_line}\n{body}"}
    entry = find(repository, first_line)
    if entry is None:
        entry = api(f"repos/{repository}/issues", body=fields)
    else:
        _collapse_explanations(repository, entry["number"])
    state = {"state": "open"} if is_open else {"state": "closed", "state_reason": "completed"}
    return api(f"repos/{repository}/issues/{entry['number']}", "--method", "PATCH", body=fields | state)


def explain(repository: str, number: int, text: str) -> str:
    """Add an explanation below the report, and return its address."""
    return api(f"repos/{repository}/issues/{number}/comments", body={"body": f"{EXPLANATION}\n{text}"})["html_url"]
