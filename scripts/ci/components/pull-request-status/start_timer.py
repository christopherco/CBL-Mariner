# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Make sure that Pull Request Status starts again after a while.

  start_timer.py

Nothing tells this repository about new commits in another one, and GitHub leaves out most runs
of a schedule. So each call starts the workflow `pull-request-status-timer.yml`, unless that is
waiting already. Its job uses an environment with a wait timer, so it needs no runner until the
time is over. Then it starts Pull Request Status again.

GH_TOKEN needs `actions: write`.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from github import NotFoundError, api, is_trial, repository
from markup import one_line

# The workflow and the environment have the same name.
TIMER = "pull-request-status-timer"
# With a shorter one, both workflows would start each other all the time.
MIN_MINUTES = 10


def wait_timer() -> int:
    """Look up how many minutes the environment makes a job wait. GitHub creates a missing one without a timer."""
    try:
        rules = api(f"repos/{repository()}/environments/{TIMER}")["protection_rules"]
    except NotFoundError:
        return 0
    return max((rule.get("wait_timer", 0) for rule in rules), default=0)


def ago(minutes: int) -> str:
    """Return a time in the past, in the form that GitHub uses."""
    return f"{datetime.now(UTC) - timedelta(minutes=minutes):%Y-%m-%dT%H:%M:%SZ}"


def main() -> None:
    """Start the timer, unless one is waiting or it would not wait."""
    if is_trial():
        print("The timer is off, because this is a trial")
        return
    minutes = wait_timer()
    if minutes < MIN_MINUTES:
        print(f"The timer is off, because the environment {TIMER} has no wait timer of at least {MIN_MINUTES} minutes")
        return
    workflow, branch = f"repos/{repository()}/actions/workflows/{TIMER}.yml", os.environ["GITHUB_REF_NAME"]
    runs = api(f"{workflow}/runs?{urlencode({'branch': branch})}")["workflow_runs"]
    # The one that has started this may still have to end, but it is older.
    waiting = [run for run in runs if run["conclusion"] is None and run["created_at"] > ago(minutes)]
    if waiting:
        print(f"No new timer, because {waiting[0]['html_url']} is waiting")
        return
    # The owner can let one go on at once. But if two did not wait, GitHub ignores the wait timer.
    hasty = [run for run in runs if run["conclusion"] == "success" and run["created_at"] > ago(MIN_MINUTES)]
    if len(hasty) > 1:
        print("::warning::The timer is off, because the last two did not wait")
        return
    # A second one would replace the first. So it does no harm to try again.
    started = api(f"{workflow}/dispatches", body={"ref": branch, "return_run_details": True}, changes=False)
    print(f"{started['html_url']} starts this again in {minutes} minutes")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.exit(f"::error::{one_line(str(error))}")
