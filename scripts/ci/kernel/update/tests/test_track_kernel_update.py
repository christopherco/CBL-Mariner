# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test when a kernel update is built and how a stuck one is reported."""

from __future__ import annotations

import json
import re
import runpy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlsplit

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

UPDATE_DIR = Path(__file__).resolve().parents[1]
WORKFLOW = UPDATE_DIR.parents[3] / ".github" / "workflows" / "kernel-update-pilot"
script = runpy.run_path(str(UPDATE_DIR / "track-kernel-update.py"))
GitHub, Policy, Run, Tracker = (script[name] for name in ("GitHub", "Policy", "Run", "Tracker"))
JOBS, job_key = script["JOBS"], script["job_key"]

FORK = "christopherco/CBL-Mariner"
UPSTREAM = "microsoft/azurelinux"
OLD, NEW, NEWER = "6.18.68.1", "6.18.71.2", "6.18.72.1"
BEFORE_TAG, TAGGED, CLOSED = "2026-12-23T00:00:00Z", "2026-12-24T00:00:00Z", "2026-12-25T00:00:00Z"
STOPPED, LATER = "2026-12-26T00:00:00Z", "2026-12-27T00:00:00Z"
AFTER_SYNC = list(JOBS)[3:]


class FakeGitHub(GitHub):
    """Answer the script's calls from memory. Issues that one run writes are there for the next one."""

    def __init__(self) -> None:
        """Start where NEW is due: upstream has OLD, and nobody works on NEW."""
        super().__init__("token", "https://api.example")
        self.tracker = Tracker(self, FORK, Policy("rolling-lts/azl4", "6.18", "christopherco"), "https://github.com")
        self.tags = [OLD, "6.18.9.1", NEW]
        self.upstream_pin = OLD
        self.pulls: list[dict[str, Any]] = []
        self.issues: list[dict[str, Any]] = []
        self.jobs: list[dict[str, Any]] = []
        self.logs: dict[int, str] = {}
        self.annotations: dict[int, str] = {}
        self.errors: list[dict[str, str]] = []
        self.paths: list[str] = []

    def check(self, *, daily: bool = True, ignore_open_prs: bool = False) -> tuple[str, str, str]:
        """Run the first job: return its action, version and reason."""
        return self.tracker.check(daily=daily, ignore_open_prs=ignore_open_prs)

    def report(self, ends: dict[str, str], **facts: object) -> None:
        """Run the notice job after a daily run in which every job passed, except for `ends`."""
        results = {job: "skipped" if "kconfig" in job else "success" for job in JOBS} | ends
        run = Run(NEW, "https://run", "repos/run", STOPPED, True, False, results, {}, "", "a" * 40, "")  # noqa: FBT003 - fields
        self.tracker.report(run._replace(**facts), may_be_stuck=True)

    def refuse_sync(self, **facts: object) -> None:
        """Run the notice job after a daily run whose fork sync was refused."""
        ends = {"sync_fork_base": "failure", **dict.fromkeys(AFTER_SYNC, "skipped")}
        self.report(ends, **{"sync_refusal": "workflow-files", **facts})

    def add_pull(self, repo: str, pin: str, state: str = "OPEN", **changes: object) -> None:
        """Add a pull request against 4.0 whose head pins one kernel version."""
        commit = {"commit": {"file": {"object": {"text": self.config(pin)}}}}
        pull = {"repo": repo, "number": 100 + len(self.pulls), "state": state, "commits": {"nodes": [commit]}}
        self.pulls.append({**pull, "closedAt": None if state == "OPEN" else CLOSED, "updatedAt": LATER, **changes})

    def add_job(self, name: str, *output: str, conclusion: str = "failure") -> None:
        """Add a job that ran, with a raw log in the runner's format."""
        number = 1000 + len(self.jobs)
        steps = [{"name": "Do the work", "conclusion": conclusion}]
        url = f"https://github.com/{FORK}/job/{number}"
        self.jobs.append({"id": number, "name": name, "conclusion": conclusion, "html_url": url, "steps": steps})
        lines = ["##[group]Run a boot test", "##[endgroup]", "may fail", "##[error]Process completed with exit code 1."]
        lines += ["##[group]Run the script", "script text", "##[endgroup]", *output]
        lines += ["##[error]Process completed with exit code 1.", "##[group]Run a later step", "##[endgroup]", "later"]
        self.logs[number] = "\ufeff" + "".join(f"2026-12-27T06:02:42.1234567Z {line}\n" for line in lines)

    def send(self, method: str, url: str, body: dict[str, Any] | None = None, accept: str = "") -> tuple[bytes, str]:
        """Route one REST call."""
        del accept
        path, query = urlsplit(url).path, dict(parse_qsl(urlsplit(url).query))
        self.paths.append(path)
        if path == "graphql" and body:
            data = {"repository": {"pullRequests": self.page(**body["variables"])}}
            return json.dumps({"data": data, "errors": self.errors}).encode(), ""
        if method != "GET":
            return json.dumps(self.write(path, body or {})).encode(), ""
        if "/contents/" in path:
            return self.config(self.upstream_pin).encode(), ""
        _, _, _, *rest = path.split("/")
        match rest:
            case ["git", "matching-refs", *_]:
                prefix = "refs/tags/rolling-lts/azl4/"
                answer: Any = [{"ref": prefix + tag, "object": {"type": "tag", "sha": tag}} for tag in self.tags]
            case ["git", "tags", _]:
                answer = {"tagger": {"date": TAGGED}}
            case ["issues"]:
                answer = [issue for issue in reversed(self.issues) if query["state"] in {"all", issue["state"]}]
            case ["check-runs", number, "annotations"]:
                texts = [self.annotations.get(int(number), ""), "Process completed with exit code 1."]
                answer = [{"annotation_level": "failure", "message": text} for text in texts]
            case ["actions", "jobs", number, "logs"]:
                return self.logs[int(number)].encode(), ""
            case _:
                answer = {"jobs": self.jobs}
        return json.dumps(answer).encode(), ""

    def config(self, pin: str) -> str:
        """Write the line of kernel.comp.toml that pins a version."""
        uri = f"https://github.com/x/archive/rolling-lts/azl4/{pin}.tar.gz"
        return f'origin = {{ type = "download", uri = "{uri}" }}\n'

    def page(self, owner: str, name: str, state: str, after: str | None, **_: str) -> dict[str, Any]:
        """Return two pull requests at a time, last updated first."""
        found = [pull for pull in self.pulls if (pull["repo"], pull["state"]) == (f"{owner}/{name}", state)]
        found.sort(key=lambda pull: pull["updatedAt"], reverse=True)
        end = int(after or 0) + 2
        return {"nodes": found[end - 2 : end], "pageInfo": {"hasNextPage": end < len(found), "endCursor": str(end)}}

    def write(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """Apply one write the way GitHub would."""
        if path.endswith("/issues"):
            number = len(self.issues) + 1
            issue = {"number": number, "html_url": f"https://github.com/{FORK}/issues/{number}", "state": "open"}
            self.issues.append({**issue, "user": {"login": "github-actions[bot]"}, "comments": [], **body})
            return self.issues[-1]
        issue = self.issues[int(path.split("/")[4]) - 1]
        if path.endswith("/comments"):
            issue["comments"].append(body["body"])
        else:
            issue.update(body)
        return issue


@pytest.fixture
def github() -> FakeGitHub:
    """Provide a GitHub where NEW is due."""
    return FakeGitHub()


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, github: FakeGitHub) -> Callable[..., str]:
    """Start the script the way the workflow does, by default after a planner refusal. Return what later jobs get."""
    names = {"GITHUB_REPOSITORY": FORK, "GITHUB_EVENT_NAME": "workflow_dispatch"}
    numbers = dict.fromkeys(("GITHUB_RUN_ATTEMPT", "GITHUB_RUN_ID"), "1")
    urls = dict.fromkeys(("GITHUB_API_URL", "GITHUB_SERVER_URL", "GH_TOKEN"), "https://github.com")
    files = {name: str(tmp_path / name) for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")}
    source = WORKFLOW.with_suffix(".md").read_text()
    passed_on = dict.fromkeys(re.findall(r"(?m)^          ([A-Z_0-9]+): \$\{\{ (?:needs|inputs)\.", source), "")
    results = {job: "skipped" if "kconfig" in job else "success" for job in JOBS} | {"plan_kconfig_aarch64": "failure"}
    ended = {"ACTION": "build", "VERSION": NEW, "RESULTS": json.dumps(results)}
    defaults = {**names, **numbers, **urls, **files, **passed_on, **ended}
    monkeypatch.setitem(script["main"].__globals__, "GitHub", lambda *_: github)

    def run(command: str, **inputs: str) -> str:
        for name, value in {**defaults, **inputs}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr("sys.argv", ["track-kernel-update.py", command])
        (tmp_path / "GITHUB_OUTPUT").touch()
        script["main"]()
        return (tmp_path / "GITHUB_OUTPUT").read_text()

    return run

def test_newest_version_of_the_allowed_series_is_due(github: FakeGitHub) -> None:
    """Compare numbers, not text, and leave a new series to a maintainer."""
    github.tags.append("7.1.1.1")
    action, version, reason = github.check()
    assert (action, version) == ("build", NEW)
    assert "7.1.1.1 starts a new series" in reason


@pytest.mark.parametrize("repo", [FORK, UPSTREAM])
def test_only_a_pull_request_for_the_same_version_blocks(github: FakeGitHub, repo: str) -> None:
    """Read what every head pins, page after page, also if it lost its file or all of its commits."""
    github.add_pull(repo, NEW, commits={"nodes": []})
    github.add_pull(repo, NEW, commits={"nodes": [{"commit": {"file": None}}]})
    for _ in range(3):
        github.add_pull(repo, OLD)
    assert github.check(daily=False)[0] == "build"
    github.add_pull(repo, NEW)
    action, _, reason = github.check(daily=False)
    assert action == "none"
    assert f"`{repo}#105`" in reason
    # Two checks read two files of upstream itself, and none for a single pull request.
    assert sum("/contents/" in path for path in github.paths) == 2 * 2


def test_only_a_person_can_ignore_open_pull_requests(github: FakeGitHub) -> None:
    """The option builds a version that somebody works on, but never one that upstream already has."""
    github.add_pull(UPSTREAM, NEW)
    assert github.check(daily=False, ignore_open_prs=True)[:2] == ("build", NEW)
    assert github.check(daily=True, ignore_open_prs=True)[0] == "none"
    github.upstream_pin = NEW
    assert github.check(daily=False, ignore_open_prs=True)[0] == "none"


def test_run_that_ignores_open_pull_requests_can_get_stuck(github: FakeGitHub, start: Callable[..., str]) -> None:
    """Report it like any other run. The next daily run sees the pull request and closes the notice."""
    github.add_pull(UPSTREAM, NEW)
    start("notice")
    assert not github.issues
    start("notice", IGNORE_OPEN_PRS="true")
    assert [issue["state"] for issue in github.issues] == ["open"]
    assert "the daily run closes this issue instead of trying again" in github.issues[0]["body"]
    assert github.check()[0] == "close"
    github.report({"activation": "skipped"})
    assert [issue["state"] for issue in github.issues] == ["closed"]


@pytest.mark.parametrize(
    ("inputs", "action"),
    [
        ({}, "none"),
        ({"IGNORE_OPEN_PRS": "true"}, "build"),
        ({"IGNORE_OPEN_PRS": "true", "GITHUB_EVENT_NAME": "schedule"}, "none"),
        ({"TEST_BOOT": "true"}, "test-boot"),
        ({"TEST_BOOT": "true", "TEST_NOTICE": "true"}, "test-notice"),
    ],
)
def test_inputs_decide_what_a_run_does(
    github: FakeGitHub, start: Callable[..., str], inputs: dict[str, str], action: str
) -> None:
    """Read them the way the workflow passes them, while a pull request for the version is open."""
    github.add_pull(UPSTREAM, NEW)
    assert start("check", **inputs).startswith(f"action={action}\n")

def test_refused_list_of_pull_requests_fails_the_check(github: FakeGitHub) -> None:
    """GitHub reports a refused query with status 200, which must not look like nobody working on the version."""
    github.errors = [{"message": "not accessible"}]
    with pytest.raises(RuntimeError, match="not accessible"):
        github.check()


@pytest.mark.parametrize(
    ("changes", "action"),
    [({}, "none"), ({"state": "MERGED"}, "build"), ({"closedAt": BEFORE_TAG}, "build")],
)
def test_daily_run_respects_a_closed_pull_request(github: FakeGitHub, changes: dict[str, str], action: str) -> None:
    """Only a person may retry a version after its pull request was closed without merging."""
    github.add_pull(FORK, NEW, **{"state": "CLOSED", **changes})
    assert github.check()[0] == action
    assert github.check(daily=False)[0] == "build"


def test_refused_sync_notifies_once_per_needed_sync(github: FakeGitHub) -> None:
    """Retry every day, but post again only if the owner synced in between or started the run."""
    github.add_job("sync_fork_base", " ! [remote rejected] abc -> 4.0 (refusing to allow a GitHub App ...)")
    github.refuse_sync()
    (issue,) = github.issues
    assert issue["assignees"] == ["christopherco"]
    marker, _, text = issue["body"].partition("\n")
    assert " retry=daily " in marker
    assert text.startswith(f"@christopherco Kernel update **{NEW}** is waiting for you to sync the fork.")
    assert f"https://github.com/{FORK}/tree/4.0" in text
    assert "[remote rejected] abc" in text

    github.refuse_sync()
    assert (len(github.issues), issue["comments"]) == (1, [])
    github.refuse_sync(fork_sha="b" * 40)
    github.refuse_sync(fork_sha="b" * 40, daily=False)
    assert [comment.split()[0] for comment in issue["comments"]] == ["@christopherco"] * 2
    assert github.check()[0] == "build"

    github.report({}, pull_request="https://pr")
    assert (len(github.issues), issue["state"], issue["state_reason"]) == (1, "closed", "completed")


def test_later_failure_waits_for_a_person(github: FakeGitHub) -> None:
    """Show the evidence and what was fine, and do not repeat hours of builds without being asked."""
    github.add_job("Kconfig plan (aarch64)", "Kconfig permutation planning refused: reason", "CONFIG_NEW_OPTION=y")
    builds = {"probe_kernel_x86_64": "booted", "probe_kernel_aarch64": "failed"}
    refused = {"plan_kconfig_aarch64": "failure", "finalize_candidate": "skipped", "agent": "skipped"}
    github.report(refused, first_builds=builds)
    (issue,) = github.issues
    assert "**What stopped:** the aarch64 Kconfig plan failed.\n" in issue["body"]
    assert "```text\nKconfig permutation planning refused: reason\nCONFIG_NEW_OPTION=y\n```" in issue["body"]
    assert "fine:** fork sync, update preparation, kernel-headers build, x86_64 kernel build," in issue["body"]
    assert "boot" not in issue["body"]
    assert github.check()[0] == "none"
    assert github.check(daily=False)[0] == "build"

    issue["state"] = "closed"
    assert github.check()[0] == "build"
    github.report(refused, first_builds=builds)
    assert (len(github.issues), issue["state"], len(issue["comments"])) == (1, "open", 1)


@pytest.mark.parametrize(
    ("booted", "text"),
    [
        ("true", "kernel-headers build, x86_64 kernel build, final check"),
        ("false", "kernel-headers build, final check"),
        ("false", "**Not shown to boot:** x86_64 kernel build. The run says why."),
    ],
)
def test_only_a_kernel_that_booted_is_fine(
    github: FakeGitHub, start: Callable[..., str], booted: str, text: str
) -> None:
    """Without a pull request, the notice is the only message that can say so."""
    start("notice", FIRST_BUILD_X86_64="passed", FIRST_BOOT_X86_64=booted, FIRST_BUILD_AARCH64="failed")
    assert text in github.issues[0]["body"]
    assert ("Not shown to boot" in github.issues[0]["body"]) == (booted == "false")


def test_try_after_a_closed_pull_request_decides_again(github: FakeGitHub) -> None:
    """Keep the promise of a notice, although the pull request that a person closed earlier is still there."""
    github.add_pull(FORK, NEW, "CLOSED")
    github.refuse_sync(daily=False)
    assert github.check()[0] == "build"
    github.report({"agent": "failure"})
    assert github.check()[0] == "none"
    github.issues[0]["state"] = "closed"
    assert github.check()[0] == "build"
    github.add_pull(FORK, NEW, "CLOSED", closedAt=LATER)
    assert github.check()[0] == "none"


def test_newer_version_replaces_a_stuck_one(github: FakeGitHub) -> None:
    """A newer tag is due even while a person has to look at the one before it."""
    github.report({"agent": "failure"})
    github.tags.append(NEWER)
    assert github.check()[:2] == ("build", NEWER)
    github.refuse_sync(version=NEWER)
    assert [(issue["state"], issue.get("state_reason")) for issue in github.issues] == [
        ("closed", "not_planned"),
        ("open", None),
    ]


def test_notices_close_once_upstream_has_the_version(github: FakeGitHub) -> None:
    """The first job sees what is left over, and the notice job cleans it up."""
    github.refuse_sync()
    github.upstream_pin = NEW
    assert github.check()[0] == "close"
    github.report({"activation": "skipped"})
    assert github.issues[0]["state"] == "closed"
    assert github.check()[0] == "none"


def test_agent_output_is_never_read(github: FakeGitHub) -> None:
    """Name the failed step of gh-aw's own jobs, but do not touch their logs."""
    github.add_job("detection", "text that an agent may have written")
    github.report({"detection": "failure", "safe_outputs": "skipped"})
    assert "the threat detection failed" in github.issues[0]["body"]
    assert 'step "Do the work"' in github.issues[0]["body"]
    assert not [path for path in github.paths if path.endswith(("/logs", "/annotations"))]


def test_green_run_without_a_pull_request_is_stuck_too(github: FakeGitHub) -> None:
    """Report it, unless a person opened a pull request for the version meanwhile."""
    github.report({})
    assert "the agent finished without opening a pull request" in github.issues[0]["body"]
    github.add_pull(UPSTREAM, NEW)
    github.report({})
    assert [issue["state"] for issue in github.issues] == ["closed"]


def test_cancelled_run_blames_the_job_that_was_running(github: FakeGitHub) -> None:
    """Jobs that never started are cancelled too, but they explain nothing."""
    github.add_job("kernel initial probe (x86_64)", conclusion="cancelled")
    github.annotations[1000] = "The run was canceled by @someone."
    github.jobs.append({"name": "agent", "conclusion": "cancelled", "steps": []})
    github.report({"probe_kernel_x86_64": "cancelled", "agent": "cancelled"})
    assert "**What stopped:** the x86_64 kernel build was cancelled.\n" in github.issues[0]["body"]
    assert "```text\nThe run was canceled by @someone.\n```" in github.issues[0]["body"]


def test_log_text_stays_inert(github: FakeGitHub) -> None:
    """Log text cannot leave its fence, forge a notice, or make an issue too long for GitHub."""
    forged = f"<!-- kernel-update-notice version={NEWER} cause=x retry=manual -->"
    output = [*["x" * 9000] * 99, "````", forged, "\x1b[31m@all\x1b[0m\u202e"]
    for number in range(16):
        github.add_job(f"Kconfig aarch64 / p{number} / x", *output)
    github.report({"build_kconfig_aarch64": "failure"})
    body, longest_issue = github.issues[0]["body"], 65_536
    assert len(body) < longest_issue
    assert "12 more are listed" in body
    outside, fences = re.subn(r"(?ms)^`````text\n.*?\n@all\n`````$", "", body)
    assert fences == script["QUOTED_JOBS"]
    assert "@all" not in outside
    assert forged not in outside
    assert [notice.version for notice in github.tracker.notices("open")] == [NEW]


def test_only_real_notices_count(github: FakeGitHub) -> None:
    """Neither a notice copied by someone else nor a test notice changes what happens next."""
    github.report({"agent": "failure"})
    github.issues[0]["user"] = {"login": "someone"}
    github.tracker.send_test_notice("https://run")
    test = github.issues[1]
    assert (test["title"][:6], test["assignees"]) == ("[Test]", ["christopherco"])
    assert test["body"].startswith("@christopherco This is a test.")
    assert github.tracker.notices("all") == []
    assert github.check()[0] == "build"


def test_every_job_of_the_workflow_can_be_reported() -> None:
    """A job that is added or renamed later must not end a run without a notice."""
    lock = WORKFLOW.with_suffix(".lock.yml").read_text()
    names = dict(re.findall(r"(?m)^  (\w+):\n    name: (.+)$", lock[lock.index("\njobs:\n") :]))
    # The first job decides, these report, and test_boot never runs together with a build.
    reported = set(names) - {"check_update", "stuck_notice", "conclusion", "test_boot"}
    assert reported == set(JOBS)
    source = WORKFLOW.with_suffix(".md").read_text()
    assert set(re.findall(r'"(\w+)": "\$\{\{ needs\.\1\.result \}\}"', source)) == reported
    for key in reported:
        arch = "aarch64" if key.endswith("aarch64") else "x86_64"
        assert job_key(names[key].strip("\"'").replace("${{ matrix.arch }}", arch)) == key


def test_client_follows_pages_and_protects_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Job logs live on another host that must not see the token, and a failed write is never repeated."""
    seen: list[tuple[str, str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def answer(self) -> None:
            seen.append((self.command, self.path, self.headers["Authorization"]))
            page = 2 if "page=2" in self.path else 1
            self.send_response({"/broken": 502, "/graphql": 502, "/log": 302}.get(self.path, 200))
            self.send_header("Location", f"http://localhost:{server.server_port}/storage")
            if page == 1:
                self.send_header("Link", f'<{url}/list?page=2>; rel="next", <{url}/list?page=9>; rel="last"')
            self.end_headers()
            self.wfile.write(json.dumps([{"id": page}]).encode())

        do_GET = do_POST = answer  # noqa: N815 - http.server calls these names

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - http.server names it
            """Stay quiet."""

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setattr(script["time"], "sleep", lambda _seconds: None)
        client = GitHub("secret", url)
        assert [item["id"] for item in client.many("list")] == [1, 2]
        client.send("GET", "log")
        assert seen[-2:] == [("GET", "/log", "Bearer secret"), ("GET", "/storage", None)]
        for method, path, attempts in (("GET", "broken", 3), ("POST", "graphql", 3), ("POST", "broken", 1)):
            seen.clear()
            with pytest.raises(HTTPError):
                client.send(method, path, {})
            assert len(seen) == attempts
        server.shutdown()
