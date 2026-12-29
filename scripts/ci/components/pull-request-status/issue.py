# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Find the issue about a pull request, create it, or comment on it.

  issue.py ensure microsoft/azurelinux 21386
  issue.py comment microsoft/azurelinux 21386 report.md

There is one issue for each pull request. All workflows that test or check pull requests use
this script, and only add comments. Title, text, labels and state belong to Pull Request
Status, which replaces what `ensure` writes.

Two jobs that call `ensure` at once would create two issues. So it belongs in a job with the
concurrency group `pull-request-issue-<repository>-<number>` and `queue: max`.

GH_TOKEN needs `issues: write`. The output is `number` for `ensure`, and `url` for a comment.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from github import api, graphql, is_trial, repository, request
from markup import QUIET_HOST, one_line, quiet

if TYPE_CHECKING:
    from collections.abc import Iterator

UPSTREAM = "microsoft/azurelinux"
BOT = "github-actions[bot]"
# GitHub allows 256 characters.
TITLE_LIMIT = 250
# The lists of GitHub's REST API show a new issue only after about eight seconds.
ISSUES = """
query ($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, after: $cursor, filterBy: {createdBy: "github-actions[bot]"}) {
      nodes { number title body state labels(first: 100) { nodes { name } } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
SEARCHES = 10


def issues() -> Iterator[dict[str, Any]]:
    """List the issues that workflows created. Anyone could copy the first line of one into their own."""
    owner, name = repository().split("/")
    cursor = None
    while True:
        found = graphql(ISSUES, owner=owner, name=name, cursor=cursor)["repository"]["issues"]
        yield from found["nodes"]
        if not found["pageInfo"]["hasNextPage"]:
            return
        cursor = found["pageInfo"]["endCursor"]


def first_line(name: str, number: int, *, trial: bool) -> str:
    """Return the line that says which pull request an issue is about."""
    return f"<!-- pull-request-status{'-trial' if trial else ''} {name} {number} -->"


def subject(issue: dict[str, Any], *, trial: bool) -> tuple[str, int] | None:
    """Tell which pull request an issue is about, if it is one of these issues."""
    text = issue["body"]
    found = re.match(r"<!-- (\S+) ([\w.-]+/[\w.-]+) (\d+) -->\s*?(?:\n|$)", text)
    if found and found[0].strip() == first_line(found[2], int(found[3]), trial=trial):
        return found[2], int(found[3])
    # The first issues only have a line at their end.
    former = re.search(r"^<!-- pull-request-tests: (\d+) -->\s*$", text, flags=re.MULTILINE)
    return (UPSTREAM, int(former[1])) if former and not trial else None


def find(name: str, number: int, *, trial: bool) -> int | None:
    """Find the issue about a pull request. If there are two, the older one counts."""
    return min((issue["number"] for issue in issues() if subject(issue, trial=trial) == (name, number)), default=None)


def reference(name: str, number: int, author: str, *, trial: bool) -> str:
    """Link to a pull request.

    The first form makes GitHub show the issue on the pull request. Only the owner of this
    repository asked for that. Nothing may show up on the pull requests of other people.
    """
    if author.lower() == repository().partition("/")[0].lower() and not trial:
        return f"{name}#{number}"
    return f"[pull request {number}]({QUIET_HOST}/{name}/pull/{number}) of {name}"


def create(name: str, number: int, *, trial: bool) -> int:
    """Create the issue about a pull request."""
    pull = api(f"repos/{name}/pulls/{number}")
    link = reference(name, number, pull["user"]["login"], trial=trial)
    title = f"{'Trial: ' if trial else ''}PR {number}: {quiet(one_line(pull['title']))}"
    text = f"This is about {link}. The first run has not finished yet. After that, its result will be here."
    body = f"{first_line(name, number, trial=trial)}\n{text}\n"
    created = api(f"repos/{repository()}/issues", body={"title": title[:TITLE_LIMIT], "body": body})["number"]
    # The next job in the concurrency group may only start once it can find the issue.
    for _ in range(SEARCHES):
        if find(name, number, trial=trial):
            break
        time.sleep(3)
    return created


def live(text: str, *allowed: str) -> list[str]:
    """Find what would notify people or show up on other issues, except for links to allowed addresses.

    `markup` defuses mentions and references, but only GitHub's own renderer knows them all.
    """
    body = {"text": text, "mode": "gfm", "context": repository()}
    html = request("markdown", body=body, changes=False).decode()
    kinds = "user|team|issue|pull_request|discussion"
    links = re.findall(rf'<a [^>]*data-hovercard-type="(?:{kinds})"[^>]*>', html)
    targets = [re.sub(r'.* href="([^"#]*)[^"]*".*', r"\1", link, flags=re.DOTALL) for link in links]
    return [target for target in targets if target not in allowed]


def comment(name: str, number: int, text: str, *, trial: bool) -> str:
    """Add a comment to the issue about a pull request, and return its address."""
    issue = find(name, number, trial=trial)
    if issue is None:
        raise RuntimeError(f"There is no issue about {name}#{number}. The job with `issue.py ensure` creates it.")
    if targets := live(text):
        raise RuntimeError(f"The comment would show up elsewhere, so it is not published: {', '.join(targets)}")
    # Pull Request Status finds the report of a run by this line.
    text += f"\n<!-- run {os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']} -->\n"
    return api(f"repos/{repository()}/issues/{issue}/comments", body={"body": text})["html_url"]


def main() -> None:
    """Find or create the issue, or comment on it. Show an error on the page of the run."""
    try:
        run()
    except RuntimeError as error:
        sys.exit(f"::error::{one_line(str(error))}")


def run() -> None:
    """Do what the command line asks for."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("ensure", "comment"):
        option = commands.add_parser(command).add_argument
        option("repository", help="Repository of the pull request")
        option("number", type=int, help="Number of the pull request")
    commands.choices["comment"].add_argument("file", type=Path, help="Text of the comment, in Markdown")
    args = parser.parse_args()

    trial = is_trial()
    if args.command == "ensure":
        number = find(args.repository, args.number, trial=trial) or create(args.repository, args.number, trial=trial)
        print(f"https://github.com/{repository()}/issues/{number}")
        output = f"number={number}"
    else:
        url = comment(args.repository, args.number, args.file.read_text(encoding="utf-8"), trial=trial)
        print(f"Published {url}")
        output = f"url={url}"
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        stream.write(f"{output}\n")


if __name__ == "__main__":
    main()
