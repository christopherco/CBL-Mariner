# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Decide whether a kernel update is due, and tell its owner when one gets stuck."""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import tomllib
from contextlib import suppress
from datetime import UTC, datetime
from http import HTTPStatus
from http.client import HTTPException
from itertools import takewhile
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

UPSTREAM = "microsoft/azurelinux"
KERNEL = "microsoft/CBL-Mariner-Linux-Kernel"
BASE = "4.0"
CONFIG = "base/comps/{0}/{0}.comp.toml"
WORKFLOW = "kernel-update-pilot.lock.yml"
BOT = "github-actions[bot]"
# One request returns 100 pull requests, each with one file as it is at the head, also if that is in a fork.
PULL_REQUESTS = """
query($owner: String!, $name: String!, $base: String!, $state: PullRequestState!, $file: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(
      baseRefName: $base, states: [$state], first: 100, after: $after, orderBy: {field: UPDATED_AT, direction: DESC}
    ) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        updatedAt
        closedAt
        commits(last: 1) { nodes { commit { file(path: $file) { object { ... on Blob { text } } } } } }
      }
    }
  }
}
"""

VERSION = re.compile(r"\d+(?:\.\d+){3}")
# The first line of a notice. `retry` says who acts next: the daily run, or a person.
MARKER = re.compile(
    rf"<!-- kernel-update-notice version=({VERSION.pattern}) cause=(\S+) retry=(daily|manual) stopped=([\dT:Z-]+) -->"
)
LOG_TIME = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
QUOTED_LINES = 25
QUOTED_WIDTH = 240
QUOTED_JOBS = 4
ATTEMPTS = 3
REQUEST_ERRORS = (OSError, HTTPException)  # Refusals, lost connections and timeouts.

FIX_FIRST = "Fix what the log reports, then start a new run."
RUNNER_OR_FIX = (
    "If the runner was lost, timed out or was cancelled, just start a new run. "
    "Otherwise fix what the log reports first."
)
PLAN_BY_HAND = (
    "The first build failed, and the planner only repairs Kconfig reports that it fully recognizes. Decide the lines "
    "above by hand: update the kernel yourself, or teach `scripts/ci/kernel/update/repair-kernel-config.py` this case "
    "and start a new run. The full build log is in the run's `kernel-probe` artifact for 7 days."
)
PATCH_IS_READY = (
    "The finished patch and the text for its pull request, `kernel-status`, are in the run's `final-kernel-candidate` "
    "artifact for 7 days. Start a new run, or open the pull request by hand from both."
)


class Job(NamedTuple):
    """How a notice describes one job of the workflow."""

    name: str
    next_step: str
    # gh-aw's own jobs can print agent text. A notice names their failed step but never quotes them.
    quotable: bool = True


# In run order: the first job that stopped decides the next step.
JOBS = {
    "pre_activation": Job("role check", "Fix what the job reports.", quotable=False),
    "activation": Job("workflow activation", "Fix what the role check or activation job reports.", quotable=False),
    "sync_fork_base": Job("fork sync", "Fix what the log reports."),
    "prepare_candidate": Job("update preparation", FIX_FIRST),
    "build_headers": Job("kernel-headers build", f"{FIX_FIRST} kernel-headers are never repaired automatically."),
    "probe_kernel_x86_64": Job("x86_64 kernel build", RUNNER_OR_FIX),
    "probe_kernel_aarch64": Job("aarch64 kernel build", RUNNER_OR_FIX),
    "plan_kconfig_x86_64": Job("x86_64 Kconfig plan", PLAN_BY_HAND),
    "plan_kconfig_aarch64": Job("aarch64 Kconfig plan", PLAN_BY_HAND),
    "build_kconfig_x86_64": Job("x86_64 Kconfig repair build", RUNNER_OR_FIX),
    "build_kconfig_aarch64": Job("aarch64 Kconfig repair build", RUNNER_OR_FIX),
    "finalize_candidate": Job("final check of the results", FIX_FIRST),
    "agent": Job(
        "agent",
        f"{PATCH_IS_READY} If the agent did not start, the daily AI credit limit may be used up.",
        quotable=False,
    ),
    "detection": Job("threat detection", f"Read its result in the run first. {PATCH_IS_READY}", quotable=False),
    "safe_outputs": Job("pull request step", PATCH_IS_READY, quotable=False),
}
# Only an architecture whose first build failed plans and builds repairs.
OPTIONAL = {job for job in JOBS if "kconfig" in job}
# Nothing was built yet when these stop, so the daily run can simply try again.
RETRIED_DAILY = {"pre_activation", "activation", "sync_fork_base"}
# Every other job is displayed under its own key.
JOB_NAMES = (
    (re.compile(r"kernel-headers \("), "build_headers"),
    (re.compile(r"kernel initial probe \((\w+)\)"), r"probe_kernel_\1"),
    (re.compile(r"Kconfig plan \((\w+)\)"), r"plan_kconfig_\1"),
    (re.compile(r"Kconfig (\w+) / "), r"build_kconfig_\1"),
)


class Policy(NamedTuple):
    """The parts of update.toml that decide what is due and who is told."""

    tag_prefix: str
    series: str
    owner: str


class Decision(NamedTuple):
    """What this run does: build, close, test-boot, test-notice or none, with a one-line reason."""

    action: str
    version: str
    reason: str


class Notice(NamedTuple):
    """One issue that this workflow opened for a stuck kernel version."""

    number: int
    url: str
    is_open: bool
    version: str
    cause: str
    retry: str
    stopped: str


class Run(NamedTuple):
    """What is known about this run once all of its other jobs have ended."""

    version: str
    url: str
    api_path: str
    ended: str
    daily: bool
    ignore_open_prs: bool
    results: Mapping[str, str]
    first_builds: Mapping[str, str]  # Failed, passed if the kernel was only built, or booted.
    sync_refusal: str
    fork_sha: str
    pull_request: str


class Stop(NamedTuple):
    """Why a run ended without a pull request, ready to be posted."""

    title: str
    summary: str
    cause: str
    body: str


class GitHub:
    """The few REST calls this script needs, made with the run's own token."""

    def __init__(self, token: str, api_url: str) -> None:
        """Remember who is calling and where."""
        self.token = token
        self.api_url = api_url

    def send(
        self,
        method: str,
        url: str,
        body: Mapping[str, object] | None = None,
        accept: str = "application/vnd.github+json",
    ) -> tuple[bytes, str]:
        """Return the response and the next page's URL. Only reads are retried, so nothing is posted twice."""
        reads = method == "GET" or url == "graphql"
        request = Request(  # noqa: S310 - the host comes from the runner's GITHUB_API_URL
            url if "://" in url else f"{self.api_url}/{url}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Accept": accept, "Content-Type": "application/json"},
            method=method,
        )
        # Job logs redirect to a storage host, which must never receive the token.
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        attempt = 1
        while True:
            try:
                with urlopen(request, timeout=60) as response:  # noqa: S310 - same URL as above
                    next_page = re.search(r'<([^>]+)>; rel="next"', response.headers.get("Link", ""))
                    return response.read(), next_page[1] if next_page else ""
            except REQUEST_ERRORS as exc:
                refused = isinstance(exc, HTTPError) and exc.code < HTTPStatus.INTERNAL_SERVER_ERROR
                if refused or not reads or attempt == ATTEMPTS:
                    exc.add_note(f"{method} {url}")
                    raise
            time.sleep(2**attempt)
            attempt += 1

    def one(self, path: str) -> dict[str, Any]:
        """Read one object."""
        return json.loads(self.send("GET", path)[0])

    def many(self, path: str, **query: str) -> Iterator[dict[str, Any]]:
        """Read every item of a list."""
        url = f"{path}?{urlencode({'per_page': 100, **query})}"
        while url:
            content, url = self.send("GET", url)
            yield from json.loads(content)

    def pull_requests(self, repo: str, state: str, file: str) -> Iterator[tuple[dict[str, Any], str]]:
        """Read the pull requests against 4.0, last updated first, each with the text of one file at its head."""
        owner, _, name = repo.partition("/")
        variables = {"owner": owner, "name": name, "base": BASE, "state": state, "file": file, "after": None}
        while True:
            content, _ = self.send("POST", "graphql", {"query": PULL_REQUESTS, "variables": variables})
            answer = json.loads(content)
            if answer.get("errors"):
                raise RuntimeError(f"GitHub did not list the pull requests of {repo}: {answer['errors']}")
            page = answer["data"]["repository"]["pullRequests"]
            for pull in page["nodes"]:
                # No commits are left if the branch was reset to 4.0, and no file if the head does not have it.
                files = [node["commit"]["file"] for node in pull["commits"]["nodes"]]
                yield pull, "".join((file["object"] or {}).get("text") or "" for file in files if file)
            if not page["pageInfo"]["hasNextPage"]:
                return
            variables["after"] = page["pageInfo"]["endCursor"]

    def file(self, repo: str, path: str, ref: str) -> str:
        """Read a file at one commit, or nothing if it does not exist there."""
        url = f"repos/{repo}/contents/{path}?{urlencode({'ref': ref})}"
        try:
            return self.send("GET", url, accept="application/vnd.github.raw+json")[0].decode(errors="replace")
        except HTTPError as exc:
            if exc.code == HTTPStatus.NOT_FOUND:
                return ""
            raise


class Tracker:
    """Follow the newest eligible kernel version through upstream, pull requests and notices."""

    def __init__(self, github: GitHub, repo: str, policy: Policy, server_url: str) -> None:
        """Follow updates that are built in `repo`, a fork of UPSTREAM."""
        self.github = github
        self.repo = repo
        self.policy = policy
        self.home = f"{server_url}/{repo}"

    def pin(self, config: str) -> str:
        """Return the kernel version that the source URL in a component's config pins."""
        origin = rf"(?m)^origin = .*/archive/{re.escape(self.policy.tag_prefix)}/({VERSION.pattern})\.tar\.gz"
        match = re.search(origin, config)
        return match[1] if match else ""

    def pull_requests(self, repo: str, version: str, state: str = "OPEN", since: str = "") -> list[str]:
        """Link the unmerged pull requests against 4.0 that pin exactly this version, whatever their title says."""
        # GitHub posts a backlink on every pull request that an issue links. This spelling avoids that upstream.
        host = "github.com" if repo == self.repo else "redirect.github.com"
        listed = self.github.pull_requests(repo, state, CONFIG.format("kernel"))
        return [
            f"[`{repo}#{pull['number']}`](https://{host}/{repo}/pull/{pull['number']})"
            for pull, config in takewhile(lambda row: row[0]["updatedAt"] >= since, listed)
            if (pull["closedAt"] or "") >= since and self.pin(config) == version
        ]

    def notices(self, state: str) -> list[Notice]:
        """Read this workflow's notices, newest first. Text that anyone else posted never counts as one."""
        found = []
        for issue in self.github.many(f"repos/{self.repo}/issues", state=state, creator=BOT):
            first_line = (issue["body"] or "").partition("\n")[0].strip()
            match = MARKER.fullmatch(first_line)
            if match and issue["user"]["login"] == BOT and "pull_request" not in issue:
                found.append(Notice(issue["number"], issue["html_url"], issue["state"] == "open", *match.groups()))
        return found

    def settled(self, version: str, *, ignore_open_prs: bool = False) -> str:
        """Say why this version needs no further work, or return nothing."""
        files = [CONFIG.format(component) for component in ("kernel", "kernel-headers")]
        pins = [self.pin(self.github.file(UPSTREAM, file, f"refs/heads/{BASE}")) for file in files]
        if all(pin and version_key(pin) >= version_key(version) for pin in pins):
            return f"{UPSTREAM} `{BASE}` already has kernel {pins[0]}."
        if ignore_open_prs:
            return ""
        pulls = [link for repo in (self.repo, UPSTREAM) for link in self.pull_requests(repo, version)]
        return f"Kernel {version} already has an open pull request: {', '.join(pulls)}." if pulls else ""

    def check(self, *, daily: bool, ignore_open_prs: bool = False) -> Decision:
        """Decide whether the newest eligible version still has to be built. Only a person may ignore open PRs."""
        prefix = f"refs/tags/{self.policy.tag_prefix}/"
        refs = self.github.many(f"repos/{KERNEL}/git/matching-refs/tags/{self.policy.tag_prefix}/")
        tags = {name: ref["object"] for ref in refs if VERSION.fullmatch(name := ref["ref"].removeprefix(prefix))}
        eligible = [name for name in tags if name.startswith(f"{self.policy.series}.")]
        if not eligible:
            raise SystemExit(f"No {self.policy.tag_prefix} tag of the {self.policy.series} series exists.")
        version = max(eligible, key=version_key)
        newest = max(tags, key=version_key)
        note = "" if newest == version else f" Kernel {newest} starts a new series, which needs a maintainer."

        notices = self.notices("all")
        ignore_open_prs = ignore_open_prs and not daily
        if reason := self.settled(version, ignore_open_prs=ignore_open_prs):
            leftover = any(n.is_open and version_key(n.version) <= version_key(version) for n in notices)
            return Decision("close" if leftover else "none", version, f"Nothing to build. {reason}{note}")
        if daily:
            tag = self.github.one(f"repos/{KERNEL}/git/{tags[version]['type']}s/{tags[version]['sha']}")
            tagged = (tag.get("tagger") or tag["committer"])["date"]
            current = next((notice for notice in notices if notice.version == version), None)
            # A try that stopped after a pull request was closed shows that a person wants this version again.
            since = max(tagged, current.stopped) if current else tagged
            if closed := self.pull_requests(self.repo, version, "CLOSED", since):
                reason = f"Kernel {version} was already proposed and closed without merging: {', '.join(closed)}."
                return Decision("none", version, f"Nothing to build. {reason} Start a run by hand to retry it.{note}")
            if current and current.is_open and current.retry == "manual":
                reason = f"[Issue #{current.number}]({current.url}) for kernel {version} is waiting for a person."
                return Decision("none", version, f"Nothing to build. {reason}{note}")
        others = "Open pull requests are ignored, as requested" if ignore_open_prs else "No open pull request has it"
        reason = f"{UPSTREAM} `{BASE}` does not have it. {others}."
        return Decision("build", version, f"Building kernel {version}. {reason}{note}")

    def report(self, run: Run, *, may_be_stuck: bool) -> str:
        """Close, open or refresh notices after a run, and say what was done."""
        notices = self.notices("all")
        opened = f"The draft pull request for kernel {run.version} is open: {run.pull_request}"
        settled = opened if run.pull_request else self.settled(run.version, ignore_open_prs=run.ignore_open_prs)
        if reason := settled:
            finished = [n for n in notices if n.is_open and version_key(n.version) <= version_key(run.version)]
            for notice in finished:
                self.close(notice, reason, "completed")
            closed = [f"Closed [issue #{notice.number}]({notice.url})." for notice in finished]
            return " ".join([reason, *closed] if may_be_stuck else closed)
        if not may_be_stuck:
            return "Nothing to report."

        stop = self.explain(run)
        content = {"title": stop.title, "body": stop.body}
        current = next((notice for notice in notices if notice.version == run.version), None)
        if current is None:
            created, _ = self.github.send(
                "POST", f"repos/{self.repo}/issues", {**content, "assignees": [self.policy.owner]}
            )
            number, url = (json.loads(created)[field] for field in ("number", "html_url"))
        else:
            number, url = current.number, current.url
            # A daily retry that stops for the same reason only refreshes the text. It notifies nobody.
            if not (run.daily and current.is_open and current.cause == stop.cause):
                comment = f"@{self.policy.owner} [Another run]({run.url}) stopped: {stop.summary} The steps are above."
                self.github.send("POST", f"repos/{self.repo}/issues/{number}/comments", {"body": comment})
            self.github.send("PATCH", f"repos/{self.repo}/issues/{number}", {**content, "state": "open"})
        for notice in notices:
            if notice.is_open and version_key(notice.version) < version_key(run.version):
                self.close(notice, f"Kernel {run.version} replaces this version. See #{number}.", "not_planned")
        return f"Kernel {run.version} is stuck: {stop.summary} See [issue #{number}]({url})."

    def close(self, notice: Notice, comment: str, reason: str) -> None:
        """Close a notice and say why."""
        self.github.send("POST", f"repos/{self.repo}/issues/{notice.number}/comments", {"body": comment})
        self.github.send(
            "PATCH", f"repos/{self.repo}/issues/{notice.number}", {"state": "closed", "state_reason": reason}
        )

    def send_test_notice(self, run_url: str) -> str:
        """Open an issue that notifies the owner like a real notice, but that no rule ever reads."""
        body = (
            f"@{self.policy.owner} This is a test. Nothing is wrong, nothing was built, and there is nothing to do.\n\n"
            "If GitHub notified you about this issue, it will also notify you when a kernel update needs you, because "
            f"those notices are opened in the same way. You can close this issue.\n\n[Open the run]({run_url})\n"
        )
        content = {"title": "[Test] Kernel update notice", "body": body, "assignees": [self.policy.owner]}
        created, _ = self.github.send("POST", f"repos/{self.repo}/issues", content)
        return f"Sent a test notice: {json.loads(created)['html_url']}"

    def explain(self, run: Run) -> Stop:
        """Describe what stopped a run, with its evidence and the next step."""
        try:
            listed = self.github.one(f"{run.api_path}/jobs?per_page=100")["jobs"]
        except REQUEST_ERRORS:
            listed = []  # The notice still has to go out; it links the run instead.
        # A cancelled run also cancels jobs that never started. They have no steps and explain nothing.
        started: dict[str, list[dict[str, Any]]] = {}
        for job in listed:
            if job["steps"] and job["conclusion"] not in {"success", "skipped", None}:
                started.setdefault(job_key(job["name"]), []).append(job)
        broken = [job for job in JOBS if run.results[job] in {"failure", "cancelled"}]
        broken = [job for job in broken if job in started] or broken[:1]
        missing = [job for job in JOBS if run.results[job] == "skipped" and job not in OPTIONAL]
        stopped = broken or missing[:1]

        ended = [(key, job) for key in stopped for job in started.get(key, [])]
        evidence = [self.evidence(key, job) for key, job in ended[:QUOTED_JOBS]]
        if len(ended) > QUOTED_JOBS:
            evidence.append(f"{len(ended) - QUOTED_JOBS} more are listed in [the run]({run.url}).")
        retry = "daily" if stopped and stopped[0] in RETRIED_DAILY else "manual"
        if stopped[:1] == ["sync_fork_base"]:
            return self.explain_sync(run, evidence)

        verbs = {"failure": "failed", "cancelled": "was cancelled", "skipped": "did not start"}
        parts = [f"the {JOBS[job].name} {verbs[run.results[job]]}" for job in stopped]
        summary = f"{' and '.join(parts) or 'the agent finished without opening a pull request'}."
        done = [key for key in JOBS if run.results[key] == "success" and key not in {"pre_activation", "activation"}]
        fine = [
            # These jobs also succeed when they report that a repair did not build or did not boot.
            f"{JOBS[key].name}s (each result is in the run)" if key.startswith("build_kconfig") else JOBS[key].name
            for key in done
            if run.first_builds.get(key, "booted") == "booted"
        ]
        unproven = " and ".join(JOBS[key].name for key in done if run.first_builds.get(key) == "passed")
        next_step = JOBS[stopped[0]].next_step if stopped else PATCH_IS_READY
        after = (
            "The daily run tries again by itself, and only posts here when something changes."
            if retry == "daily"
            else f"The daily run does not try {run.version} again until you {self.start_link('start a run')} "
            "or close this issue. A newer kernel tag is not affected."
        )
        cause = ",".join(stopped) or "no-pull-request"
        body = "\n\n".join(
            [
                f"@{self.policy.owner} Kernel update **{run.version}** stopped before a draft pull request was opened.",
                f"**What stopped:** {summary}",
                *evidence,
                f"**What was fine:** {', '.join(fine) or 'nothing had run yet'}.",
                *([f"**Not shown to boot:** {unproven}. The run says why."] if unproven else []),
                f"**Next step:** {next_step}",
                after,
                footer(run),
            ]
        )
        title = f"Kernel update {run.version} is stuck"
        return Stop(title, summary, cause, marked(run, cause, retry, body))

    def explain_sync(self, run: Run, evidence: Sequence[str]) -> Stop:
        """Ask for the one thing a refused fork sync needs, and keep the rest out of the way."""
        branch = f"the fork's [`{BASE}` branch]({self.home}/tree/{BASE})"
        title = f"Kernel update {run.version} is waiting for you to sync the fork"
        lead = f"Kernel update **{run.version}** is waiting for you to sync the fork."
        summary = f"the fork's `{BASE}` needs a sync, because upstream changed workflow files after the last one."
        why = (
            f"Upstream `{BASE}` changed files under `.github/workflows`, and GitHub does not let a workflow's own "
            "token push those."
        )
        if run.sync_refusal == "workflow-files" and run.fork_sha == "missing":
            steps = f"1. Create the branch `{BASE}` in [the fork]({self.home}/branches) from {UPSTREAM} `{BASE}`."
        elif run.sync_refusal == "workflow-files":
            steps = f"1. Open {branch}.\n2. Select **Sync fork**, then **Update branch**."
        elif run.sync_refusal == "diverged":
            owner, _, name = self.repo.partition("/")
            extra = f"https://github.com/{UPSTREAM}/compare/{BASE}...{owner}:{name}:{BASE}"
            summary = f"the fork's `{BASE}` has commits that upstream does not have."
            why = f"The fork's `{BASE}` has commits that upstream does not have. The workflow never overwrites them."
            steps = (
                f"1. Look at [the extra commits]({extra}) and copy any you need to another branch.\n"
                f"2. Overwrite {branch} with upstream: `gh repo sync {self.repo} -b {BASE} --force`"
            )
        else:
            title = f"Kernel update {run.version} could not start"
            lead = f"Kernel update **{run.version}** could not start, because the fork sync failed."
            summary = "the fork sync failed."
            why = f"The workflow could not bring {branch} up to date."
            steps = "This often fixes itself. If it does not, the details below say what went wrong."
        done = "That is all. " if run.sync_refusal else ""
        after = (
            f"{done}The next daily run continues by itself and closes this issue once the draft pull request is open. "
            f"If you do not want to wait, {self.start_link('start a run')} with **Run workflow**."
        )
        details = "\n\n".join(
            [
                "<details><summary>Details</summary>",
                f"{why} Nothing was built yet.",
                *evidence,
                "</details>",
                footer(run),
            ]
        )
        # If the fork moved since the last notice, a new refusal needs a new sync, so it is not the same cause.
        cause = f"sync:{run.sync_refusal or 'error'}:{run.fork_sha or 'unknown'}"
        body = "\n\n".join([f"@{self.policy.owner} {lead}", steps, after, details])
        return Stop(title, summary, cause, marked(run, cause, "daily", body))

    def start_link(self, text: str) -> str:
        """Link the page that has the Run workflow button."""
        return f"[{text}]({self.home}/actions/workflows/{WORKFLOW})"

    def evidence(self, key: str, job: Mapping[str, Any]) -> str:
        """Link a job that stopped, name its failed step, and quote what it said where that is allowed."""
        label = re.sub(r"[^\w ()/.-]", "", " / ".join(job["name"].split(" / ")[:2]))
        steps = [step["name"] for step in job["steps"] if step["conclusion"] not in {"success", "skipped", None}]
        link = f"[{label}]({job['html_url']})" + (f', step "{steps[0]}"' if steps else "")
        return f"{link}\n\n{self.quote(job['id'])}" if JOBS[key].quotable else link

    def quote(self, job_id: int) -> str:
        """Quote a job's own explanation: the end of the step that failed, then why the runner ended it."""
        lines = []
        with suppress(*REQUEST_ERRORS):  # Often gone when a runner was lost, which only an annotation explains.
            log, _ = self.github.send("GET", f"repos/{self.repo}/actions/jobs/{job_id}/logs")
            lines = failed_step(log.decode("utf-8-sig", errors="replace"))
        with suppress(*REQUEST_ERRORS):
            for note in self.github.many(f"repos/{self.repo}/check-runs/{job_id}/annotations"):
                if note["annotation_level"] == "failure" and "Process completed with exit code" not in note["message"]:
                    lines += note["message"].splitlines()
        return inert(lines)


def version_key(version: str) -> tuple[int, ...]:
    """Order versions by their numbers."""
    return tuple(int(part) for part in version.split("."))


def job_key(display_name: str) -> str:
    """Map a job's displayed name back to its key in the workflow."""
    for pattern, key in JOB_NAMES:
        if match := pattern.match(display_name):
            return match.expand(key)
    return display_name


def failed_step(log: str) -> list[str]:
    """Return the output of the step that failed last, without the script and environment that precede it.

    An earlier step may have failed without ending the job, like a boot test.
    """
    lines = [LOG_TIME.sub("", line) for line in log.splitlines()]
    end = max((index for index, line in enumerate(lines) if line.startswith("##[error]")), default=len(lines))
    start = max((index + 1 for index in range(end) if lines[index].startswith("##[endgroup]")), default=0)
    return lines[start:end]


def inert(lines: Sequence[str]) -> str:
    """Fence log text so that GitHub shows it but never acts on it: no mentions, links, HTML or endless output."""
    clean = (re.sub(r"[^\x20-\x7e]", "", ANSI.sub("", line.expandtabs(4)))[:QUOTED_WIDTH].rstrip() for line in lines)
    text = "\n".join([line for line in clean if line][-QUOTED_LINES:]) or "The job left no readable message."
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall("`+", text)), default=0))
    return f"{fence}text\n{text}\n{fence}"


def footer(run: Run) -> str:
    """Show that the text is current, because daily retries refresh it without notifying anyone."""
    lines = [f"Last try: [{run.ended.replace('T', ' ').rstrip('Z')} UTC]({run.url})"]
    if run.ignore_open_prs:
        lines.insert(
            0,
            "This run ignored open pull requests, which the daily run never does. If one of them has this version, "
            "the daily run closes this issue instead of trying again.",
        )
    return "\n\n".join(lines)


def marked(run: Run, cause: str, retry: str, body: str) -> str:
    """Put the line that later runs read above the text that people read."""
    marker = f"version={run.version} cause={cause} retry={retry} stopped={run.ended}"
    return f"<!-- kernel-update-notice {marker} -->\n{body}\n"


def read_policy(path: Path) -> Policy:
    """Read which tags are eligible and who is told when an update gets stuck."""
    config = tomllib.loads(path.read_text())
    return Policy(config["upstream"]["tag-prefix"], config["upstream"]["series"], config["notice"]["owner"])


def read_run(env: Mapping[str, str], *, daily: bool) -> Run:
    """Collect the facts that the workflow passes to the notice job."""
    attempt = f"actions/runs/{env['GITHUB_RUN_ID']}/attempts/{env['GITHUB_RUN_ATTEMPT']}"
    first_builds = {}
    for arch in ("x86_64", "aarch64"):
        booted = env[f"FIRST_BOOT_{arch.upper()}"] == "true"
        first_builds[f"probe_kernel_{arch}"] = "booted" if booted else env[f"FIRST_BUILD_{arch.upper()}"]
    return Run(
        version=env["VERSION"],
        url=f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/{attempt}",
        api_path=f"repos/{env['GITHUB_REPOSITORY']}/{attempt}",
        ended=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        daily=daily,
        ignore_open_prs=env["IGNORE_OPEN_PRS"] == "true",
        results=json.loads(env["RESULTS"]),
        first_builds=first_builds,
        sync_refusal=env["SYNC_REFUSAL"],
        fork_sha=env["FORK_SHA"],
        pull_request=env["PULL_REQUEST"],
    )


def main() -> None:
    """Run the check before the workflow builds anything, or the notice after everything else ended."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "notice"))
    command = parser.parse_args().command
    env = os.environ
    github = GitHub(env["GH_TOKEN"], env["GITHUB_API_URL"])
    policy = read_policy(Path(__file__).with_name("update.toml"))
    tracker = Tracker(github, env["GITHUB_REPOSITORY"], policy, env["GITHUB_SERVER_URL"])
    # Only a person can re-run a scheduled run, so a later attempt counts as started by hand.
    daily = env["GITHUB_EVENT_NAME"] == "schedule" and env["GITHUB_RUN_ATTEMPT"] == "1"

    if command == "check":
        if env.get("TEST_NOTICE") == "true":
            decision = Decision("test-notice", "", "Only a test notice is sent. Nothing is checked or built.")
        elif env.get("TEST_BOOT") == "true":
            decision = Decision("test-boot", "", "Only the boot test runs, on the published kernel. Nothing is built.")
        else:
            decision = tracker.check(daily=daily, ignore_open_prs=env.get("IGNORE_OPEN_PRS") == "true")
        with Path(env["GITHUB_OUTPUT"]).open("a") as stream:
            stream.write(f"action={decision.action}\nversion={decision.version}\n")
        message = decision.reason
    else:
        run = read_run(env, daily=daily)
        if env["ACTION"] == "test-notice":
            message = tracker.send_test_notice(run.url)
        else:
            message = tracker.report(run, may_be_stuck=env["ACTION"] == "build")
    print(message)
    with Path(env["GITHUB_STEP_SUMMARY"]).open("a") as stream:
        stream.write(f"{message}\n\n")


if __name__ == "__main__":
    main()
