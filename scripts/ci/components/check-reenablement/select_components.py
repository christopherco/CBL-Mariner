# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Choose the check-disabled components that the next re-enablement runs attempt."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from candidate_scope import disabled_components, group_members

# gh-aw appends a 16-digit salt to the branch name requested by the workflow.
PULL_BRANCH = re.compile(r"automation/4\.0/reenable-check/(\S+)-[0-9a-f]{16}")
# The queue's own runs are called "daily queue" and do not match.
RUN_TITLE = re.compile(r"Re-enable checks: (\S+)")


def candidates(checkout: Path, upstream_list: Path) -> list[str]:
    """List the locked components whose checks are disabled here and upstream.

    The list in the checkout only shrinks when the fork's 4.0 branch is synced,
    so upstream may already have re-enabled some of its components.
    """
    upstream = group_members(upstream_list.read_text(encoding="utf-8"))
    lockless = (checkout / "lockless-components.txt").read_text(encoding="utf-8").split()
    return [name for name in disabled_components(checkout) if name in upstream and name not in lockless]


def select(
    names: list[str],
    pulls: list[dict[str, str]],
    runs: list[dict[str, str]],
    per_run: int,
    max_open_pulls: int,
) -> list[str]:
    """Pick components that never had a PR, least recently attempted first.

    A run in progress may still open a PR, so it counts as an open one.
    """
    had_pull: set[str] = set()
    busy: set[str] = set()
    attempts: dict[str, str] = {}
    for pull in pulls:
        if match := PULL_BRANCH.fullmatch(pull["headRefName"]):
            had_pull.add(match[1])
            if pull["state"] == "OPEN":
                busy.add(match[1])
    for run in runs:
        if match := RUN_TITLE.fullmatch(run["displayTitle"]):
            attempts[match[1]] = max(attempts.get(match[1], ""), run["createdAt"])
            if run["status"] != "completed":
                busy.add(match[1])
    waiting = [name for name in names if name not in had_pull | busy]
    waiting.sort(key=lambda name: attempts.get(name, ""))
    picks = waiting[: max(0, min(per_run, max_open_pulls - len(busy)))]
    print(
        f"{len(names)} disabled, {len(waiting)} without a PR or run, "
        f"{len(busy)} open PRs and active runs (limit {max_open_pulls}), {len(picks)} selected",
        file=sys.stderr,
    )
    return picks


def main() -> int:
    """Print the selected components, one per line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True, help="Azure Linux 4.0 checkout")
    parser.add_argument("--upstream-list", type=Path, required=True, help="microsoft/azurelinux's disabled list")
    parser.add_argument("--pulls", type=Path, required=True, help="gh pr list JSON: headRefName, state")
    parser.add_argument("--runs", type=Path, required=True, help="gh run list JSON: displayTitle, createdAt, status")
    parser.add_argument("--per-run", type=int, required=True)
    parser.add_argument("--max-open-pulls", type=int, required=True)
    args = parser.parse_args()

    names = candidates(args.checkout, args.upstream_list)
    pulls = json.loads(args.pulls.read_text(encoding="utf-8"))
    runs = json.loads(args.runs.read_text(encoding="utf-8"))
    for component in select(names, pulls, runs, args.per_run, args.max_open_pulls):
        print(component)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
