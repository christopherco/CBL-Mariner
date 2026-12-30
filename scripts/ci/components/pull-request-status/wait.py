# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Wait until the results of the runs that have just ended are saved.

  wait.py REPOSITORY NUMBER BRANCH

If somebody starts two agents for a pull request, the second one begins seconds after the first
one has ended. By then, Pull Request Status has not saved anything on BRANCH yet, so the second
one would not know what the first one has found. If that takes too long, this only says which
results are missing.

GH_TOKEN needs `actions: read`.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import records
from data import Data
from github import api, repository
from markup import one_line
from status import recent_runs

RECENT = timedelta(hours=1)
# In seconds.
LIMIT, PAUSE = 300, 15

# A run by its number and attempt, with its address.
Runs = dict[tuple[int, int], str]


def just_ended(name: str, number: int) -> Runs:
    """Find the other runs about a pull request that have ended within the last hour."""
    found: Runs = {}
    for listed in recent_runs():
        if records.subject(listed) != (name, number) or str(listed["id"]) == os.environ["GITHUB_RUN_ID"]:
            continue
        # GitHub's lists can still show it as running.
        is_over = listed["status"] == "completed"
        run = listed if is_over else api(f"repos/{repository()}/actions/runs/{listed['id']}")
        if run["status"] == "completed" and datetime.fromisoformat(run["updated_at"]) > datetime.now(UTC) - RECENT:
            found[run["id"], run["run_attempt"]] = run["html_url"]
    return found


def missing(runs: Runs, name: str, number: int, branch: str) -> Runs:
    """Return those of the runs that Pull Request Status has not handled yet."""
    handled: set[tuple[int, int]] = set()
    # If the branch cannot be read right now, the next look may do better.
    with contextlib.suppress(RuntimeError), tempfile.TemporaryDirectory() as directory:
        data = Data(Path(directory) / "data", f"https://github.com/{repository()}", branch)
        handled = {(run["run"], run["attempt"]) for run in data.pull(name, number).runs} | data.without_result
    return {run: address for run, address in runs.items() if run not in handled}


def wait(name: str, number: int, branch: str) -> None:
    """Wait, but not forever."""
    deadline = time.monotonic() + LIMIT
    runs = just_ended(name, number)
    while runs and (runs := missing(runs, name, number, branch)):
        addresses = ", ".join(runs.values())
        if time.monotonic() >= deadline:
            raise RuntimeError(f"those of {addresses} are still not saved")
        print(f"Waiting until Pull Request Status has saved the results of {addresses}", flush=True)
        time.sleep(PAUSE)
    print("The results of all runs that have ended are saved.")


def main() -> None:
    """Wait for the results that the arguments name."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repository", help="Repository that the pull request belongs to")
    parser.add_argument("number", type=int, help="Number of the pull request")
    parser.add_argument("branch", help="Branch with the data")
    args = parser.parse_args()
    try:
        wait(args.repository, args.number, args.branch)
    except RuntimeError as error:
        # That is no reason to stop.
        print(f"::notice::This run may not know all results of the earlier ones: {one_line(str(error))}")


if __name__ == "__main__":
    main()
