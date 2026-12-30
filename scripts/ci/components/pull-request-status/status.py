# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Keep the issue of every pull request up to date with the results of all its runs.

  status.py [RUN ...]

Each call handles everything that is new, so it does no harm if one is missed:

  1. Add the results of finished runs to the data branch.
  2. Look up the state and the newest commit of each pull request.
  3. Repeat the tests of a pull request that has a new commit.
  4. Write what has changed into the issues.

New commits only get tested by themselves if the pull request is trusted. TRUSTED_AUTHORS can
name people who are, separated by spaces or commas.

Only runs from the branch that this runs from itself count. Name others by their number to add
them too. From another branch than the default one, this is a trial, with data and issues of
its own.

It also writes the pages of the dashboard into the directory `dashboard`. The output `dashboard`
is `true` if GitHub Pages has to show them.

GH_TOKEN needs `actions: write`, `contents: write`, `issues: write` and `pages: read`.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
import time
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import dashboard
import records
from data import Data, Pull, commits
from github import NotFoundError, api, is_trial, pages, repository
from issue import BOT, UPSTREAM, issues, live, reference, subject
from markup import QUIET_HOST, one_line
from overview import LABELS, Overview

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

RECENT = timedelta(days=7)
MAX_ATTEMPTS = 2
MAX_STARTS = 3
# Whatever made an attempt fail may last for a while.
PAUSE = timedelta(hours=1)
# How long a run may take to end after its last job has started this, in seconds.
END_LIMIT, END_PAUSE = 120, 5

Name = tuple[str, int]


class Trouble:
    """Whatever goes wrong with one run or pull request, without keeping the others from being handled."""

    def __init__(self) -> None:
        """Start without any."""
        self.is_fatal = False

    @contextlib.contextmanager
    def about(self, what: str, *, is_fatal: bool = False) -> Iterator[None]:
        """Show on the page of the run what goes wrong. If it needs attention, the run fails at the end."""
        try:
            yield
        except Exception as error:  # noqa: BLE001 - this includes mistakes in this program
            reason = str(error)
            if not isinstance(error, RuntimeError):
                # The message can contain foreign text, and the log must not.
                place = traceback.extract_tb(error.__traceback__)[-1]
                reason, is_fatal = f"{type(error).__name__} in {Path(place.filename).name}:{place.lineno}", True
            print(f"::{'error' if is_fatal else 'warning'}::{what}: {one_line(reason)}")
            self.is_fatal = self.is_fatal or is_fatal


def now() -> str:
    """Return the time in the form that GitHub uses."""
    return f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}"


def recent_runs() -> list[dict[str, Any]]:
    """List the runs of the last days that count, the oldest first."""
    since = f"{datetime.now(UTC) - RECENT:%Y-%m-%d}"
    query = urlencode({"event": "workflow_dispatch", "branch": os.environ["GITHUB_REF_NAME"], "created": f">={since}"})
    found: list[dict[str, Any]] = []
    for file in records.WORKFLOWS:
        # GitHub does not know a workflow that has never run.
        with contextlib.suppress(NotFoundError):
            found += pages(f"repos/{repository()}/actions/workflows/{file}/runs?{query}", "workflow_runs")
    return sorted(found, key=lambda run: run["created_at"])


def ended(number: int) -> dict[str, Any]:
    """Look up a run by its number. If it has only just started this, wait until it has ended."""
    deadline = time.monotonic() + END_LIMIT
    while True:
        run = api(f"repos/{repository()}/actions/runs/{number}")
        if run["status"] == "completed" or time.monotonic() >= deadline:
            return run
        time.sleep(END_PAUSE)


def report_of(record: dict[str, Any], entries: list[dict[str, Any]], *, trial: bool) -> str:
    """Find the report of the compatibility check. It does not know the address itself."""
    name, number = record["repository"], record["number"]
    base = f"repos/{repository()}/issues"
    # `issue.py` writes this at the end. Another job of the run can have run again since then.
    line = re.compile(rf"\n<!-- run {record['run']}-\d+ -->\s*$")
    for entry in entries:
        if subject(entry, trial=trial) == (name, number):
            comments = [entry for entry in pages(f"{base}/{entry['number']}/comments") if line.search(entry["body"])]
            if found := [entry["html_url"] for entry in comments if entry["user"]["login"] == BOT]:
                return found[-1]
    # Before that team used the shared issue, each report was an issue of its own.
    own = f"<!-- compatibility-check {name} {number} -->"
    numbers = [entry["number"] for entry in entries if entry["body"].startswith(own)]
    return f"https://github.com/{repository()}/issues/{max(numbers)}" if numbers else ""


def collect(
    data: Data, runs: Iterable[dict[str, Any]], entries: list[dict[str, Any]], trouble: Trouble, *, trial: bool
) -> None:
    """Add the results of finished runs that are not there yet."""
    known = {(run["run"], run["attempt"]) for pull in data.pulls.values() for run in pull.runs}
    for run in runs:
        attempt = run["id"], run["run_attempt"]
        if run["status"] != "completed" or attempt in known | data.without_result:
            continue
        with trouble.about(f"The results of {run['html_url']} cannot be used"):
            try:
                found = records.read(run)
            except records.MalformedError:
                data.without_result.add(attempt)
                raise
            # If only another job was run again, the results are those of the first attempt.
            if found is None or (found[0]["run"], found[0]["attempt"]) in known:
                data.without_result.add(attempt)
                continue
            record, scripts = found
            if record["workflow"] == "compatibility":
                record["report"] = report_of(record, entries, trial=trial)
            data.pull(record["repository"], record["number"]).add(record, scripts)
            known.add((record["run"], record["attempt"]))
            # No foreign text in the log: the runner obeys commands such as `##[add-mask]` anywhere in a line.
            print(f"Added {run['html_url']}")


def open_pulls() -> dict[Name, dict[str, Any]]:
    """List the open pull requests. One request for each known one would soon reach the limit for an hour."""
    names = UPSTREAM, repository()
    return {(name, pull["number"]): pull for name in names for pull in pages(f"repos/{name}/pulls?state=open&base=4.0")}


def is_trusted(pull: dict[str, Any]) -> bool:
    """Tell whether new commits may be tested before a person has looked at them.

    What counts is who can push to the branch: those who can write to the repository that the
    pull request targets, or its author, if that is the owner of this repository or a person
    that TRUSTED_AUTHORS names. The branch can also be in the repository of somebody else.
    """
    branch, author = pull["head"]["repo"], (pull["user"] or {"login": ""})["login"].lower()
    if branch is None:
        # The repository with the branch was deleted.
        return False
    if branch["full_name"] == pull["base"]["repo"]["full_name"]:
        return True
    named = re.split(r"[\s,]+", os.environ.get("TRUSTED_AUTHORS", "").lower())
    owner = repository().partition("/")[0].lower()
    return bool(author) and branch["owner"]["login"].lower() == author and author in {owner, *named}


def refresh(pull: Pull, listed: dict[Name, dict[str, Any]]) -> None:
    """Find out the state of a pull request."""
    found = listed.get((pull.name, pull.number))
    if found is None:
        # If somebody opens a closed one again, it is in the list.
        if pull.info.get("state") in {"merged", "closed"}:
            return
        found = api(f"repos/{pull.name}/pulls/{pull.number}")
    pull.info |= {
        "title": found["title"],
        "author": (found["user"] or {"login": "ghost"})["login"],
        "state": "merged" if found.get("merged") else found["state"],
        "head": found["head"]["sha"],
        "trusted": is_trusted(found),
    }


def tested_commit(run: dict[str, Any], trouble: Trouble) -> str | None:
    """Tell which commit a run of the tests is about, once it knows that itself."""
    with trouble.about(f"Nobody knows which commit {run['html_url']} is about"):
        return records.tested_commit(run)
    return None


def unfinished(runs: Iterable[dict[str, Any]], trouble: Trouble) -> dict[Name, list[dict[str, Any]]]:
    """List the runs that have not finished, by pull request."""
    found: dict[Name, list[dict[str, Any]]] = {}
    for run in runs:
        about, workflow = records.subject(run), records.workflow(run)
        if run["status"] == "completed" or not about or not workflow:
            continue
        commit = tested_commit(run, trouble) if workflow.subject == "tests" else None
        details = {"run": run["id"], "started": run["run_started_at"], "commit": commit}
        found.setdefault(about, []).append({"subject": workflow.subject, "mode": workflow.mode, **details})
    return found


def without_result(pull: Pull, runs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """List the runs about a pull request that broke off. Whoever started one could wait for its report."""
    known = {run["run"] for run in pull.runs}
    found = []
    for run in runs:
        workflow = records.workflow(run)
        if not workflow or records.subject(run) != (pull.name, pull.number) or run["id"] in known:
            continue
        if run["status"] == "completed" and (run["conclusion"] != "cancelled" or is_overdue(run["id"])):
            details = {"run": run["id"], "started": run["run_started_at"], "ended": run["updated_at"]}
            found.append({"subject": workflow.subject, "mode": workflow.mode, **details})
    return found


def needs_repeat(pull: Pull, running: list[dict[str, Any]]) -> bool:
    """Tell whether a test has no result for the newest commit yet, and nobody runs the tests already."""
    if pull.info["state"] != "open" or not pull.info["trusted"] or not pull.waiting:
        return False
    # A run that does not know its commit yet will take the newest one.
    if any(run["subject"] == "tests" and run["commit"] in {pull.info["head"], None} for run in running):
        return False
    # One that has not ended has no conclusion yet. If somebody canceled one, they do not want it.
    conclusions = [entry["conclusion"] for entry in pull.info["repeats"] if pull.info["head"] in commits(entry)]
    attempts = pull.attempts
    if {None, "cancelled"} & {*conclusions} or len(attempts) >= MAX_ATTEMPTS:
        return False
    return not attempts or datetime.fromisoformat(attempts[-1]["ended"]) + PAUSE < datetime.now(UTC)


def is_overdue(number: int) -> bool:
    """Tell whether a repeat that counts as canceled has only reached a time limit. Then its job `overdue` fails."""
    jobs = api(f"repos/{repository()}/actions/runs/{number}/jobs")["jobs"]
    return any((job["name"], job["conclusion"]) == ("overdue", "failure") for job in jobs)


def conclusion(run: dict[str, Any]) -> str:
    """Tell how a repeat ended. If a job has reached its time limit, GitHub says that the run was canceled."""
    return "timed_out" if run["conclusion"] == "cancelled" and is_overdue(run["id"]) else run["conclusion"]


def overlooked(pull: Pull, runs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """List the repeats that have ended before this could see them, also if somebody has run an older one again."""
    # One that has not ended yet, as far as this knows, gets looked up anyway.
    ended = {entry["run"]: entry["ended"] or now() for entry in pull.info["repeats"]}
    found = []
    for run in {run["id"]: run for run in runs}.values():
        workflow = records.workflow(run)
        is_repeat = workflow and workflow.mode == "repeat" and records.subject(run) == (pull.name, pull.number)
        if is_repeat and run["status"] == "completed" and ended.get(run["id"], "") < run["run_started_at"]:
            found.append({"run": run["id"], "started": run["run_started_at"], "commit": None})
    return found


def follow(pull: Pull, running: list[dict[str, Any]], runs: Iterable[dict[str, Any]], trouble: Trouble) -> None:
    """Find out how the repeats are doing. GitHub's lists do not show at once what this has started."""
    known = {run["run"] for run in running}
    repeats = {entry["run"]: entry for entry in pull.info["repeats"]}
    # People start some, too, or run them again.
    for run in [*(run for run in running if run["mode"] == "repeat"), *overlooked(pull, runs)]:
        # One that has only just begun takes the newest commit.
        entry = {"run": run["run"], "started": run["started"], "commit": run["commit"] or pull.info["head"]}
        repeats[run["run"]] = repeats.get(run["run"], {}) | {**entry, "conclusion": None, "ended": None}
    pull.info["repeats"] = list(repeats.values())
    for entry in pull.info["repeats"]:
        if entry["conclusion"]:
            continue
        try:
            run = api(f"repos/{repository()}/actions/runs/{entry['run']}")
        except NotFoundError:
            entry |= {"conclusion": "deleted", "ended": now()}
            continue
        if run["status"] == "completed":
            # What it was about can be another commit than the one that was the newest at the first look.
            entry |= {"started": run["run_started_at"], "commit": tested_commit(run, trouble) or entry["commit"]}
            entry |= {"conclusion": conclusion(run), "ended": run["updated_at"]}
        elif entry["run"] not in known:
            details = {key: entry[key] for key in ("run", "started", "commit")}
            running.append({"subject": "tests", "mode": "repeat", **details})
    for entry in pull.info["repeats"]:
        # Only the newest one can run. So if another one has started before this one ended, that has taken its place.
        others = (other["started"] for other in pull.info["repeats"] if other is not entry)
        if entry["conclusion"] == "cancelled" and any(entry["started"] <= time <= entry["ended"] for time in others):
            entry["conclusion"] = "replaced"


def repeat(pull: Pull, running: list[dict[str, Any]]) -> None:
    """Start to repeat the tests of a pull request."""
    inputs = {"pull_request": pull.argument}
    order = {"ref": os.environ["GITHUB_REF_NAME"], "inputs": inputs, "return_run_details": True}
    started = api(f"repos/{repository()}/actions/workflows/{records.REPEAT.name}/dispatches", body=order)
    details = {"run": started["workflow_run_id"], "started": now(), "commit": pull.info["head"]}
    # What the run says about its commit and the tests that it knew can come from a hostile build. If only
    # that counted, such a build could make this start one after the other, without an end.
    noted = {"started_for": pull.info["head"], "knew": [run["run"] for run in pull.runs]}
    pull.info["repeats"].append({**details, **noted, "conclusion": None, "ended": None})
    pull.save()
    running.append({"subject": "tests", "mode": "repeat", **details})
    print(f"Repeating the tests of {pull.name}#{pull.number}: {started['html_url']}")


def publish(overview: Overview, entries: list[dict[str, Any]]) -> None:
    """Bring the issue of a pull request up to date. If there is a second one, close that."""
    entry, *others = sorted(entries, key=lambda entry: entry["number"])
    pull, labels = overview.pull, {label["name"] for label in entry["labels"]["nodes"]}
    here = f"https://github.com/{repository()}/issues/{entry['number']}"
    wanted = {
        "title": overview.title,
        "body": overview.body,
        # People may add labels of their own.
        "labels": sorted(labels - LABELS.keys() | overview.labels),
        "state": "open" if overview.is_open else "closed",
    }
    texts = {"title": entry["title"], "body": entry["body"].replace("\r\n", "\n").strip()}
    current = texts | {"labels": sorted(labels), "state": entry["state"].lower()}
    targets = []
    if wanted != current:
        link = reference(pull.name, pull.number, pull.info["author"], trial=overview.trial)
        allowed = [here] if QUIET_HOST in link else [here, f"https://github.com/{pull.name}/pull/{pull.number}"]
        if targets := live(overview.body, *allowed):
            # An old title could promise too much.
            wanted["body"] = overview.own_text
    if wanted != current:
        api(f"repos/{repository()}/issues/{entry['number']}", "--method=PATCH", body=wanted)
        print(f"Updated {here}: {overview.summary}")
    for other in others:
        if other["state"] == "OPEN":
            path = f"repos/{repository()}/issues/{other['number']}"
            api(f"{path}/comments", body={"body": f"#{entry['number']} is about the same pull request."})
            api(path, "--method=PATCH", body={"state": "closed", "state_reason": "not_planned"})
            print(f"Closed #{other['number']}, because #{entry['number']} is about the same pull request")
    if targets:
        raise RuntimeError(f"Its text would show up elsewhere, so most of it is left out: {', '.join(targets)}")


def show(data: Data, sum_up: Callable[[Name], Overview], website: str, trouble: Trouble, *, trial: bool) -> None:
    """Write the pages of the dashboard, unless nobody would see them.

    GitHub Pages shows them once somebody has turned that on. Until then, only whoever starts
    this by hand gets them.
    """
    if not website and os.environ["GITHUB_EVENT_NAME"] != "workflow_dispatch":
        return
    if not website:
        # Nobody relies on the pages, so a mistake in them is no reason to fail.
        trouble = Trouble()
    with trouble.about("The dashboard stays as it is"):
        found = []
        for name, pull in data.pulls.items():
            with trouble.about(f"The dashboard leaves out {pull.name}#{pull.number}"):
                # Nothing is known about one that GitHub has never shown.
                if "head" in pull.info:
                    found.append(dashboard.Page(sum_up(name)))
        version = dashboard.write(Path("dashboard"), found, trial=trial)
        if website and version != dashboard.published(website):
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                output.write("dashboard=true\n")


def create_labels() -> None:
    """Create the labels that do not exist yet."""
    path = f"repos/{repository()}/labels"
    existing = {label["name"] for label in pages(path)}
    for name, (color, description) in LABELS.items():
        if name not in existing:
            api(path, body={"name": name, "color": color, "description": description})


def update(
    data: Data,
    about: dict[Name, list[dict[str, Any]]],
    runs: list[dict[str, Any]],
    active: dict[Name, list[dict[str, Any]]],
    trouble: Trouble,
) -> dict[Name, Pull]:
    """Look up all pull requests, repeat the tests of those with a new commit, and save all that."""
    listed = open_pulls()
    current: dict[Name, Pull] = {}
    wanted: list[Name] = []
    for name, pull in data.pulls.items():
        with trouble.about(f"The state of {pull.name}#{pull.number} is unknown"):
            refresh(pull, listed)
            follow(pull, active.setdefault(name, []), runs, trouble)
            pull.info["issue"] = min((entry["number"] for entry in about.get(name, [])), default=None)
            pull.save()
            current[name] = pull
            if records.REPEAT.exists() and needs_repeat(pull, active[name]):
                wanted.append(name)

    # A repeat reads the data as soon as it starts.
    data.push()
    for name in wanted[:MAX_STARTS]:
        with trouble.about(f"The tests of {name[0]}#{name[1]} do not repeat"):
            repeat(current[name], active[name])
    data.push()
    return current


def main() -> None:
    """Handle everything that is new."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="*", type=int, help="Finished runs to add although they are from another branch")
    args = parser.parse_args()

    trial, trouble = is_trial(), Trouble()
    branch = "pull-request-data-trial" if trial else "pull-request-data"
    data = Data(Path("data"), f"https://github.com/{repository()}", branch)
    named = {run: ended(run) for run in args.runs}
    # GitHub's lists can still show them as running.
    recent = [named.get(run["id"], run) for run in recent_runs()]
    runs = [*recent, *named.values()]
    entries = list(issues())
    # Older ones do not come up again, and somebody can want another look at one.
    data.without_result &= {(run["id"], run["run_attempt"]) for run in recent if run["id"] not in args.runs}
    collect(data, runs, entries, trouble, trial=trial)
    about: dict[Name, list[dict[str, Any]]] = {}
    for entry in entries:
        if found := subject(entry, trial=trial):
            about.setdefault(found, []).append(entry)
            # Its first run may not have finished.
            data.pull(*found)
    active = unfinished(recent, trouble)
    current = update(data, about, runs, active, trouble)
    website = ""
    if not trial:
        with trouble.about("Nobody knows whether GitHub Pages is on"):
            website = dashboard.website()

    def sum_up(name: Name) -> Overview:
        """Give the issue and the page about a pull request the same facts."""
        pull = data.pulls[name]
        page = f"{website}{dashboard.path(pull)}" if website else ""
        return Overview(pull, active.get(name, []), without_result(pull, recent), trial=trial, dashboard=page)

    create_labels()
    for name in current.keys() & about.keys():
        with trouble.about(f"The issue about {name[0]}#{name[1]}", is_fatal=True):
            publish(sum_up(name), about[name])
    show(data, sum_up, website, trouble, trial=trial)
    sys.exit(trouble.is_fatal)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.exit(f"::error::{one_line(str(error))}")
