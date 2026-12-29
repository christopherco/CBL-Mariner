# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Add the agent's explanations of the findings to the report issue, as one comment.

The agent only fills in the texts. Code decides what the comment looks like, and rewrites
links so that they do not show up as mentions in other people's pull requests and issues.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any

import issue
from actions import annotate, run_url
from markup import code, sentence

TOOL = "explain_finding"
MAX_TEXT = 700
MAX_LENGTH = 60_000
URL = r"https://[\w./~:?#=&%+,;@-]*[\w/=~-]"
LINK = re.compile(rf"\[(?P<text>[^\]\n]*)\]\((?P<target>{URL})\)|(?P<url>{URL})")
GITHUB = re.compile(r"^https://(www\.)?github\.com(?=/|$)", re.IGNORECASE)
# The start of the name of a commit, and the ways in which projects link to one.
MIN_SHA = 7
SHA = rf"[0-9a-f]{{{MIN_SHA},40}}"
COMMIT = re.compile(rf"https://[\w./~:?=&%+;-]+(?:/(?:commit|c|rev|\+)/|[?&;](?:id|h)=)(?P<sha>{SHA})\b")
NAMED = re.compile(rf"{LINK.pattern}|`(?P<code>[^`]+)`|\b(?P<word>{SHA})\b")
NOTE = """> [!NOTE]
> An AI wrote this in [this run]({run_url}), and it can be wrong. A script decided the result above, and this comment \
cannot change it.
"""
UNFINISHED = """> [!WARNING]
> **The check did not finish.** {reason} So there can be more problems, and this comment only explains the findings.
"""
SUMMARY = {"in_short": "In short", "next_step": "Next step"}
PARTS = {"cause": "Cause", "affected": "Affected", "fix": "Smallest fix"}


def _link(url: str, text: str = "") -> str:
    """Write a link that creates no mention."""
    label = sentence(text) if text.strip() else code(url.removeprefix("https://"))
    return f"[{label}]({GITHUB.sub('https://redirect.github.com', url)})"


def _links_to(text: str, url: str) -> bool:
    """Tell whether a text already has a link to a commit. Its address can have another form, or a shorter name."""
    commit = COMMIT.search(url)
    names = {match["sha"][:MIN_SHA] for match in COMMIT.finditer(text)}
    return commit is not None and commit["sha"][:MIN_SHA] in names


def find_commits(result: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, str]:
    """List the addresses of all commits that the result and the agent give, by the name of the commit."""
    pull, commits = result["pull_request"], result["commits"]
    address = f"https://github.com/{pull['repository']}/commit/"
    known = {sha: f"{address}{sha}" for sha in (commits["before"], commits["after"], pull["head"]) if sha}
    texts = [str(text) for item in items for text in item.values()]
    return known | {match["sha"]: match[0] for text in texts for match in COMMIT.finditer(text)}


def prose(text: str, commits: dict[str, str]) -> str:
    """Keep the words, inline code and links of a text by the agent, and nothing else.

    A commit that it only names becomes a link if the address is known.
    """

    def name_commit(match: re.Match[str]) -> str:
        name = match["word"] or (match["code"] if re.fullmatch(SHA, match["code"] or "") else "")
        url = next((url for sha, url in commits.items() if name and sha.startswith(name)), "")
        return f"[`{name}`]({url})" if url else match[0]

    text = " ".join(text.split())
    if len(text) > MAX_TEXT:
        text = f"{text[:MAX_TEXT].rsplit(' ', 1)[0]} [...]"
    text = NAMED.sub(name_commit, text)
    result, end = [], 0
    for match in LINK.finditer(text):
        result += [sentence(text[end : match.start()]), _link(match["target"] or match["url"], match["text"] or "")]
        end = match.end()
    return "".join([*result, sentence(text[end:])])


def write(result: dict[str, Any], items: list[dict[str, Any]], run_url: str) -> str:
    """Combine the explanations into one comment, in the order of the findings."""
    calls = [item for item in items if item.get("type") == TOOL]
    explained = {str(item.get("finding", "")).strip(): item for item in calls}
    commits = find_commits(result, calls)
    sections = [UNFINISHED.format(reason=result["reason"])] if result["result"] == "INCONCLUSIVE" else []
    for name, heading in SUMMARY.items():
        text = next((text for item in calls if (text := prose(str(item.get(name) or ""), commits))), "")
        sections += [f"**{heading}:** {text}\n"] if text else []
    sections.append(NOTE.format(run_url=run_url))
    missing = []
    start = len(sections)
    for number, finding in enumerate(result["findings"], start=1):
        item = explained.get(str(number))
        if item is None or sum(map(len, sections)) > MAX_LENGTH - 5 * MAX_TEXT:
            missing.append(str(number))
            continue
        lines = [f"### Finding {number}: {finding['title']}", ""]
        for name, heading in PARTS.items():
            text = prose(str(item.get(name) or ""), commits) or "The AI gave no answer."
            commit = str(item.get("upstream_commit") or "").strip()
            if name == "cause" and re.fullmatch(URL, commit) and not _links_to(text, commit):
                text += f" ({_link(commit, 'upstream commit')})"
            lines.append(f"- **{heading}:** {text}")
        sections.append("\n".join([*lines, ""]))
    if len(sections) == start:
        return ""
    if missing:
        sections.append(f"Not explained: finding{'s' * (len(missing) != 1)} {', '.join(missing)}.")
    return "\n".join(sections)


def main() -> int:
    """Add the comment, unless a newer run has replaced the report since."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    result = json.loads(args.result.read_text(encoding="utf-8"))
    output = json.loads(Path(os.environ["GH_AW_AGENT_OUTPUT"]).read_text(encoding="utf-8"))
    text = write(result, output.get("items", []), run_url())
    if not text:
        annotate("warning", "The AI explained no finding.")
        return 0
    repository, pull = os.environ["GITHUB_REPOSITORY"], result["pull_request"]
    entry = issue.find(repository, issue.marker(pull["repository"], pull["number"]))
    if entry is None or f"({run_url()})" not in entry["body"]:
        annotate("warning", "A newer run has replaced the report, so this explanation is left out.")
        return 0
    print(issue.explain(repository, entry["number"], text))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
