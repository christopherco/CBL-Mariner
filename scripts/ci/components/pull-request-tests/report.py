# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Report on the tests of a pull request.

Reads the artifacts of the workflow in the current directory and writes one of these:

  page      all logs as one HTML page, which the links in the comment lead to
  comment   the report as Markdown
  status    a directory with the results and the scripts of the tests, for Pull Request Status
  overview  what is known before the agent starts, for the agent

vm.py recorded every outcome. The agent contributes the names, reasons and scripts of its
tests, the text in block quotes and the titles of the problems that they found.

Besides the variables that GitHub sets, these describe the run:

  MODE                        `repeat` if it only repeated the tests of earlier runs
  GH_AW_AGENT_OUTPUT          what the agent wrote, if it got that far
  GH_AW_DETECTION_CONCLUSION  has to be `success` for what the agent wrote to be published
  LOGS_URL                    where the page was uploaded, if it was
  REPORT_URL                  where the comment was published, if it was
  CREDITS                     the AI credits that its jobs used, separated by spaces
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

sys.path.append(str(Path(__file__).resolve().parents[1] / "pull-request-status"))

from markup import QUIET_HOST, code, inline, one_line, plain, pull_link, quiet, readable
from problems import ICONS, Problem, find, is_unchecked, label, newest, version

if TYPE_CHECKING:
    from collections.abc import Iterable
ARCHITECTURES = ("x86_64", "aarch64")
VERDICTS = {"failed": "Failed", "unknown": "Incomplete", "known": "Nothing new found", "passed": "Passed"}
# What a run can say about the pull request: its level, and how the report puts it.
KINDS = {
    "failed": ("failed", "Failed"),
    "broken": ("failed", "Failed with both builds, although an earlier commit had fixed it"),
    "no result": ("unknown", "No result"),
    "disturbed": ("unknown", "Failed with both builds, like tests that passed before, so something else may be wrong"),
    "skipped": ("unknown", "Skipped"),
    "known": ("known", "Failed, but with the published packages too"),
    "passed": ("passed", "Passed in the end, after a run that failed only with the pull request"),
}
LOGS = {
    "script.sh": "Script",
    "pull-request.log": "Output with the packages of the pull request",
    "published.log": "Output with the published packages",
    "pull-request.console.log": "Console of the VM with the packages of the pull request",
    "published.console.log": "Console of the VM with the published packages",
    "runner.txt": "Messages of the test environment",
}
STYLE = """
:root { color-scheme: light dark; font-family: system-ui, sans-serif; }
body { margin: 1rem auto; max-width: 75rem; padding: 0 1rem; }
pre { border: 1px solid gray; max-height: 80vh; overflow: auto; padding: 0.5rem; }
section:target > h2 { background: Mark; color: MarkText; }
"""
# What the tests in these VMs cannot show. The agent names what matters for the pull request,
# so this only appears if its text is missing.
LIMITS = """\
- shim, GRUB and Secure Boot: the VMs start through UEFI firmware, but QEMU hands it the kernel.
- Hyper-V, NVMe, Mellanox/MANA and GPU drivers with real devices: there are only virtio devices.
- SELinux: no policy is installed.
- Speed, timing and CPU-specific behavior on aarch64: it is emulated.
- Kernel page table isolation on aarch64: it is off (`kpti=off`), except in `boot` and `kernel-log`."""

# GitHub accepts 65,536 characters in a comment.
COMMENT_LIMIT = 60_000
AGENT_LIMIT = 8_000
LOG_LIMIT = 100_000
LINE_LIMIT = 200
SCRIPT_LINES = 60
PASSED_LINES = 10
FAILED_LINES = 40

# How the kernel starts to report a problem. Only the first report is close to the cause.
KERNEL_PROBLEM = re.compile(
    r"Unable to handle kernel|cut here|BUG:|Oops|Kernel panic|[Cc]all [Tt]race:|general protection fault"
)
# Outcomes in which the system itself broke.
CRASH = re.compile("kernel warning|stopped the VM|did not start")


@dataclass(frozen=True)
class Context:
    """The run of the workflow, as its environment describes it."""

    repository: str
    run: int
    attempt: int
    mode: str = "agent"
    agent_output: Path = Path()
    detection: str = ""
    logs: str = ""
    report: str = ""
    credits: str = ""

    @classmethod
    def read(cls) -> Context:
        """Read the environment."""
        value = os.environ.get
        return cls(
            repository=os.environ["GITHUB_REPOSITORY"],
            run=int(os.environ["GITHUB_RUN_ID"]),
            attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]),
            mode=value("MODE") or "agent",
            agent_output=Path(value("GH_AW_AGENT_OUTPUT", "")),
            detection=value("GH_AW_DETECTION_CONCLUSION", ""),
            logs=value("LOGS_URL", ""),
            report=value("REPORT_URL", ""),
            credits=value("CREDITS", ""),
        )

    @property
    def url(self) -> str:
        """The page of the run."""
        return f"https://github.com/{self.repository}/actions/runs/{self.run}"


@dataclass(frozen=True)
class Run:
    """One run of a test on one architecture."""

    directory: Path
    request: dict[str, Any]
    result: dict[str, Any]
    # How a repeated test or a fixed check ended in the last run of the workflow that found out something.
    before: dict[str, Any] = field(default_factory=dict)
    # Whether something else than the packages seemed to be wrong before the agent began.
    is_suspect: bool = False

    def outcome(self, build: str) -> str | None:
        """Tell what happened with the packages of a build, if the run got that far."""
        result = self.result.get("results", {}).get(build, {})
        outcome = result.get("outcome")
        # The outcome itself mentions the kernel only if nothing else is wrong.
        if result.get("kernel_warning") and outcome != "kernel warning":
            return f"{outcome} with a kernel warning"
        return outcome

    @property
    def is_sign(self) -> bool:
        """Whether something else than the packages may be wrong, because this has passed with both builds so far.

        If it goes on like this with the next commit, the test or the published packages are to blame.
        """
        passed_before = self.before.get("pull-request") == self.before.get("published") == "passed"
        fails = all(self.outcome(build) not in {"passed", "skipped", None} for build in ("pull-request", "published"))
        return passed_before and not self.before.get("failed_since") and fails

    @property
    def kind(self) -> str:
        """What the run says about the pull request."""
        candidate, published = self.outcome("pull-request"), self.outcome("published")
        if candidate in {"passed", "skipped"}:
            return candidate
        if candidate is None or (candidate == published and candidate.startswith("did not start")):
            return "no result"
        # Without a network, for example, a test fails, but it does not crash the system.
        crashes = CRASH.search(candidate) and not CRASH.search(published or "")
        may_be_disturbed = self.is_suspect and self.before and published not in {"passed", "skipped", None}
        if (self.is_sign or may_be_disturbed) and not crashes:
            return "disturbed"
        # An old failure excuses neither another kind of failure nor a new kernel warning.
        if not (published or "").startswith(candidate):
            return "failed"
        # It fails with both builds. That is an old bug, unless the pull request had fixed it.
        had_fixed = self.before.get("pull-request") == "passed" != self.before.get("published")
        return "broken" if had_fixed else "known"

    @property
    def level(self) -> str:
        """How bad that is."""
        return KINDS[self.kind][0]

    @property
    def label(self) -> str:
        """The outcome in words."""
        words = label(self.outcome("pull-request"), self.outcome("published"))
        is_surprise = self.kind in {"broken", "disturbed"} and self.before.get("pull-request") == "passed"
        return f"{words}, but passed before" if is_surprise else words

    @property
    def anchor(self) -> str:
        """Where the page with the logs shows this run."""
        return f"{self.request['arch']}-{self.request['name']}-{self.request['attempt']}"

    @property
    def script(self) -> str:
        """What ran."""
        return read(self.directory / "script.sh")


@dataclass(frozen=True)
class Test:
    """A test with its runs on each architecture. The last one counts."""

    name: str
    runs: dict[str, list[Run]]
    # Whether an earlier run has saved a test of this name, and the agent of this one could know that.
    is_known: bool = False
    # Whether the agent says which problem it shows. Then it did not fail by accident.
    is_explained: bool = False
    # Where it shows an open problem. There, the published packages are no excuse.
    blamed: frozenset[str] = frozenset()

    def kind_of(self, run: Run) -> str:
        """What one of its runs says about the pull request."""
        kind = "known" if self.is_explained and run.kind == "disturbed" else run.kind
        return "failed" if run.request["arch"] in self.blamed and kind == "known" else kind

    def level_of(self, run: Run) -> str:
        """How bad that is."""
        return KINDS[self.kind_of(run)][0]

    @property
    def level(self) -> str:
        """The worst level on any architecture that did not skip it."""
        last = (runs[-1] for runs in self.runs.values())
        return worst([self.level_of(run) for run in last if run.kind != "skipped"] or ["unknown"])

    @property
    def reason(self) -> str:
        """Why it ran."""
        return next(iter(self.runs.values()))[-1].request["reason"]

    @property
    def started(self) -> float:
        """When the runs that count began."""
        return min(runs[-1].request["started"] for runs in self.runs.values())

    def without_agent(self) -> list[Test]:
        """Undo what the agent did with a repeated test. If only its version failed, that is a test of its own."""
        repeated: dict[str, list[Run]] = {}
        others: dict[str, list[Run]] = {}
        for arch, runs in self.runs.items():
            # Nobody knows whether it had a reason to change a script that failed. So that failure counts
            # until another version has a result.
            tries = sorted(runs, key=lambda run: run.kind != "no result")
            last = next((run for run in reversed(tries) if run.request.get("repeated")), None)
            for run in tries:
                if run.request.get("repeated"):
                    repeated.setdefault(arch, []).append(run)
                elif last is None or last.level == "unknown" or run.script != last.script:
                    others.setdefault(arch, []).append(run)
                else:
                    # It went back to the repeated script. If that failed now, the test depends on chance.
                    others.pop(arch, None)
                    if run.level == "failed" != last.level:
                        repeated[arch] = [run, *repeated.get(arch, [])]
        if not repeated:
            return [replace(self, runs=others)]
        failed, known = (
            {arch for arch, runs in version.items() if runs[-1].level == "failed"} for version in (others, repeated)
        )
        changed = [Test(f"{self.name[:42]}-changed", others)] if failed - known else []
        return [replace(self, runs=repeated), *changed]

    def contradiction(self, arch: str) -> Run | None:
        """Find an earlier run of the same script that ended differently with the packages of the pull request.

        Then these depend on chance, and the pull request may have brought that.
        """
        *earlier, last = self.runs[arch]
        same = [
            run for run in reversed(earlier) if run.script == last.script and "unknown" not in {run.level, last.level}
        ]
        return next((run for run in same if run.outcome("pull-request") != last.outcome("pull-request")), None)

    def is_own(self, arch: str) -> bool:
        """Tell whether the last script on an architecture is from the agent of this run, and not an earlier one."""
        repeated = {run.script for run in self.runs[arch] if run.request.get("repeated")}
        return self.runs[arch][-1].script not in repeated

    def is_all(self, *flags: str) -> bool:
        """Tell whether vm.py set one of these flags for every run."""
        return all(any(run.request.get(flag) for flag in flags) for runs in self.runs.values() for run in runs)

    @property
    def fixed(self) -> bool:
        """Whether it always runs."""
        return self.is_all("fixed")

    @property
    def cleared(self) -> bool:
        """Whether nothing in it comes from the agent of this run."""
        return self.is_all("fixed", "repeated")

    @property
    def fails(self) -> bool:
        """Whether it fails with the packages of the pull request, for whatever reason."""
        return any(runs[-1].kind not in {"passed", "skipped", "no result"} for runs in self.runs.values())

    @property
    def origin(self) -> str:
        """Whether it always runs, comes from an earlier run as it is or changed by the agent, or is new."""
        if self.fixed:
            return "fixed"
        if not any(map(self.is_own, self.runs)):
            return "repeated"
        return "changed" if self.is_known else "new"


@dataclass(frozen=True)
class Results:
    """What a run of the workflow left behind."""

    pull: dict[str, Any]
    # The worst first, otherwise in the order in which they started.
    tests: list[Test]
    # What was not tested as planned, how bad that is, and why.
    missing: dict[str, tuple[str, str]]
    # The text of the agent. It is empty if there is none, or if it is held back.
    agent: dict[str, str]
    stopped_early: bool
    held_back: bool
    # The part of the record of this run that `problems` works on.
    record: dict[str, Any]
    # The problems before and after this run. Before the first one, nobody has looked for any.
    before: list[Problem] | None
    problems: list[Problem]

    @property
    def level(self) -> str:
        """The worst level of anything, also of problems that only earlier runs could show."""
        levels = {"open": "failed", "unconfirmed": "unknown"}
        left = [levels[problem.state] for problem in self.problems if problem.state in levels]
        return worst([*(test.level for test in self.tests), *(level for level, _ in self.missing.values()), *left])


def worst(levels: Iterable[str]) -> str:
    """Pick the worst level."""
    return min(levels, key=list(ICONS).index)


def read(path: Path) -> str:
    """Read a file, or nothing if it was never written."""
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def write(path: Path, text: str) -> None:
    """Write a file."""
    path.write_text(text, encoding="utf-8", errors="replace", newline="\n")


def iso(time: float) -> str:
    """Write a time the way GitHub does."""
    return f"{datetime.fromtimestamp(time, UTC):%Y-%m-%dT%H:%M:%SZ}"


def pull_request(artifacts: Path) -> dict[str, Any]:
    """Read the pull request as GitHub's API returned it."""
    return json.loads((artifacts / "pull-request/pull-request.json").read_text(encoding="utf-8"))


def repository(pull: dict[str, Any]) -> str:
    """Name the repository that a pull request belongs to."""
    return pull["base"]["repo"]["full_name"]


def earlier_runs(artifacts: Path) -> list[dict[str, Any]]:
    """Read the records of all earlier runs for the pull request."""
    return [json.loads(read(file)) for file in artifacts.glob("pull-request/earlier/runs/*.json")]


def load(artifacts: Path) -> list[Test]:
    """Read all tests, in the order in which they started."""
    runs = [
        Run(request.parent, json.loads(read(request)), json.loads(read(request.with_name("result.json")) or "{}"))
        for request in artifacts.glob("results/results/*/*/*/request.json")
    ]
    runs.sort(key=lambda run: run.request["started"])
    found: dict[str, dict[str, list[Run]]] = {}
    for run in runs:
        earlier = found.setdefault(run.request["name"], {}).setdefault(run.request["arch"], [])
        # The agent can run a repeated test again as it is.
        same = [other.before for other in earlier if other.script == run.script]
        earlier.append(replace(run, before=run.request.get("before") or next(iter(same), {})))
    for tries in (tries for by in found.values() for tries in by.values()):
        # If the last one did not finish, an earlier one of the same script counts.
        same = [run for run in tries if run.script == tries[-1].script and run.kind != "no result"]
        if same:
            tries.remove(same[-1])
            tries.append(same[-1])
    # An outage makes all tests fail. It must not look as if the pull request had caused some of that.
    last = [[run for run in runs if "before" in run.request][-1:] for by in found.values() for runs in by.values()]
    suspect = {run.request["arch"] for runs in last for run in runs if run.is_sign}
    return [
        Test(
            name,
            {
                arch: [replace(run, is_suspect=arch in suspect) for run in by[arch]]
                for arch in ARCHITECTURES
                if arch in by
            },
        )
        for name, by in found.items()
    ]


def built(artifacts: Path, sha: str) -> dict[str, str]:
    """Tell whether the packages could be built on each architecture, as a level."""
    statuses = {arch: read(artifacts / f"build-{arch}-{sha}/status").strip() for arch in ARCHITECTURES}
    return {arch: {"": "unknown", "0": "passed"}.get(status, "failed") for arch, status in statuses.items()}


def gaps(artifacts: Path, builds: dict[str, str], tests: list[Test], logs: str) -> dict[str, tuple[str, str]]:
    """Find architectures that were not tested as planned. Return how bad that is, and the reason."""
    found = {}
    for arch, level in builds.items():
        vms = json.loads(read(artifacts / f"results/vms-{arch}.json") or "{}")
        reasons = []
        if level == "unknown":
            reasons.append("The build left no result.")
        elif level == "failed":
            reasons.append(link("The build failed.", logs, f"build-{arch}"))
        elif not vms:
            reasons.append("The setup of the VMs left no result.")
        elif not vms["usable"]:
            reasons.append(plain(vms["problem"]))
        if not any(arch in test.runs for test in tests):
            reasons.append("Nothing was tested there.")
        if reasons:
            found[arch] = ("failed" if level == "failed" else "unknown", " ".join(reasons))
    return found


def written(agent_output: Path) -> dict[str, str]:
    """Find the text of the agent. There is none if it stopped early."""
    items = json.loads(read(agent_output) or "{}").get("items", [])
    text = next((item for item in items if item.get("type") == "publish_report"), {})
    # In .../issues/1#issuecomment-2, gh-aw takes a part for a reference to an issue and quotes it.
    quoted = r"(https?://[^\s`]+/)``([^\s`]+)``"
    return {field: re.sub(quoted, r"\1\2", value) for field, value in text.items()}


def failing(tests: list[dict[str, Any]]) -> set[str]:
    """Name the recorded tests that fail with the packages of the pull request. The build is one of them."""
    levels = {test["name"]: {result["level"] for result in test["results"].values()} for test in tests}
    return {name for name, found in levels.items() if found & {"failed", "known"}}


def described(text: str, failed: set[str]) -> list[dict[str, Any]]:
    """Read the problems that the agent describes, one on each line: what goes wrong | tests | link."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        title, *fields = (field.strip() for field in line.split("|"))
        # An address can contain the name of a test, too.
        words = re.findall(r"[a-z0-9-]+", re.sub(r"https?://\S+", " ", " ".join(fields)))
        shown_by = [name for name in dict.fromkeys(words) if name in failed]
        if shown_by:
            urls = [field for field in fields if re.fullmatch(r"https://[^\s<>()\[\]\"'`]+", field)]
            found.append({"title": re.sub(r"^([-*]|\d+\.) ", "", title), "url": "".join(urls[:1]), "tests": shown_by})
        elif line.strip():
            print(f"Line {number} of the problems does not count, because it names no test that failed.")
    return found


def outcomes(run: Run, level: str, logs: str) -> dict[str, Any]:
    """Describe a run of a test for the record."""
    return {
        "pull-request": run.outcome("pull-request"),
        "published": run.outcome("published"),
        "level": level,
        "log": f"{logs}#{run.anchor}" if logs else "",
        "script": version(run.script.encode()),
    }


def entries(builds: dict[str, str], tests: list[Test], logs: str, *, held_back: bool) -> list[dict[str, Any]]:
    """Describe the tests for the record, in the order in which a repeat has to run them."""
    build = {
        arch: {
            "pull-request": None if level == "unknown" else level,
            "published": None,
            "level": level,
            "log": f"{logs}#build-{arch}" if level == "failed" and logs else "",
        }
        for arch, level in builds.items()
    }
    how = {"fixed": True, "origin": "fixed", "minutes": 0, "fresh": False, "reboot": False}
    found: list[dict[str, Any]] = [{"name": "build", "reason": "All packages can be built.", **how, "results": build}]
    for test in sorted(tests, key=lambda test: test.started):
        last = {arch: runs[-1] for arch, runs in test.runs.items()}
        requests = [run.request for run in last.values()]
        chosen = [run.request for runs in test.runs.values() for run in runs if not run.request.get("repeated")]
        results = {arch: outcomes(run, test.level_of(run), logs) for arch, run in last.items()}
        for arch, result in results.items():
            result["repeated"] = not test.is_own(arch)
            if other := test.contradiction(arch):
                result["unstable"] = outcomes(other, other.level, logs)
        found.append(
            {
                "name": test.name,
                "fixed": test.fixed,
                "origin": test.origin,
                "reason": test.reason if test.cleared or not held_back else "",
                "minutes": max(request["minutes"] for request in requests),
                "fresh": any(request.get("fresh", False) for request in chosen),
                "reboot": any(request.get("reboot") for request in requests),
                "results": results,
            }
        )
    return found


def collect(artifacts: Path, context: Context) -> Results:
    """Read everything that belongs into the report."""
    pull, logs = pull_request(artifacts), quiet(context.logs)
    earlier = [run for run in earlier_runs(artifacts) if run["workflow"] == "tests"]
    # Two agents can both write a test again that was never saved, without knowing of each other. A
    # saved one can have come without its records.
    known = {test["name"] for run in earlier for test in run["tests"] if not is_unchecked(run, test)}
    known |= {path.name for path in artifacts.glob("pull-request/earlier/tests/*")}
    tests = [replace(test, is_known=test.name in known) for test in load(artifacts)]
    builds = built(artifacts, pull["head"]["sha"])
    missing = gaps(artifacts, builds, tests, logs)
    agent = {} if context.mode == "repeat" else written(context.agent_output)
    stopped_early = context.mode != "repeat" and not agent
    # The check for threats only looks at the text. Without one, nothing has checked the agent.
    held_back = stopped_early or (bool(agent) and context.detection != "success")
    if held_back:
        silence = (
            "It did not finish, or nothing could check its text. It may have planned more tests."
            if stopped_early
            else "Its text is held back, because the check for threats flagged it or could not check it."
        )
        silence += f" See [the run]({quiet(context.url)})."
        if not all(test.cleared for test in tests):
            place = f"on [the page with all logs]({logs})" if logs else "in the artifacts of that run"
            silence += f" The reasons, scripts and output of its tests are held back too. They are {place}."
        missing["agent"] = ("unknown", silence)
        agent = {}
        # Nobody has checked its runs, so they must not hide what the repeated ones have shown.
        tests = [part for test in tests for part in test.without_agent()]

    now = datetime.now(UTC).timestamp()
    started = min(
        (run.request["started"] for test in tests for runs in test.runs.values() for run in runs), default=now
    )
    failed = {test.name for test in tests if test.fails} | {"build" for level in builds.values() if level == "failed"}
    problems = described(agent.get("problems", ""), failed)
    explained = {name for problem in problems for name in problem["tests"]}
    tests = [replace(test, is_explained=test.name in explained) for test in tests]
    record = {
        "workflow": "tests",
        "mode": context.mode,
        "held_back": held_back,
        "run": context.run,
        "attempt": context.attempt,
        "commit": pull["head"]["sha"],
        "earlier": sorted({run["run"] for run in earlier}),
        "started": iso(started),
        "finished": iso(now),
        "problems": problems,
        "tests": entries(builds, tests, context.logs, held_back=held_back),
    }
    found = find([*earlier, record], pull["head"]["sha"])
    faults = {fault for problem in found for fault in problem.faults}
    tests = [
        replace(
            test,
            blamed=frozenset(arch for arch in test.runs if (context.run, context.attempt, test.name, arch) in faults),
        )
        for test in tests
    ]
    tests.sort(key=lambda test: list(ICONS).index(test.level))
    return Results(
        pull=pull,
        tests=tests,
        missing=missing,
        agent=agent,
        stopped_early=stopped_early,
        held_back=held_back,
        record=record,
        before=find(earlier) if earlier else None,
        problems=found,
    )


def tail(log: Path) -> tuple[str, int]:
    """Read the end of a log, and tell how many bytes come before it."""
    if not log.is_file():
        return "", 0
    with log.open("rb") as file:
        omitted = max(0, log.stat().st_size - LOG_LIMIT)
        file.seek(omitted)
        return readable(file.read().decode("utf-8", errors="replace")), omitted


def quote(text: str) -> str:
    """Quote the agent. Whatever its text leaves open, such as a code block, ends with the quote."""
    if len(text) > AGENT_LIMIT:
        text = f"{text[:AGENT_LIMIT]} [...]"
    return "\n".join(f"> {line}" for line in quiet(text.strip()).splitlines())


def excerpt(text: str, lines: int, *, end: bool) -> str:
    """Shorten text to its first or last lines."""
    kept = [line[:LINE_LIMIT] for line in text.rstrip().split("\n")]
    if len(kept) > lines:
        kept = ["[...]", *kept[-lines:]] if end else [*kept[:lines], "[...]"]
    return "\n".join(kept)


def link(text: str, logs: str, anchor: str) -> str:
    """Link to a place on the page with the logs, if there is such a page."""
    return f"[{text}]({logs}#{anchor})" if logs else text


def names(tests: Iterable[Test]) -> str:
    """List tests by name. vm.py allows only lowercase letters, digits and dashes in names."""
    return ", ".join(f"`{test.name}`" for test in tests)


def headline(results: Results) -> str:
    """Say in one line whether the pull request passed."""
    tests = results.tests
    passed, failed = (sum(test.level == wanted for test in tests) for wanted in ("passed", "failed"))
    counts = f"{passed} of {len(tests)} tests passed" if tests else "nothing was tested"
    if results.level == "failed":
        builds = " and ".join(arch for arch, (level, _) in results.missing.items() if level == "failed")
        failures = [f"the build on {builds}"] if builds else []
        failures += [f"{failed} of {len(tests)} tests"] if failed else []
        text = f"{' and '.join(failures)} failed" if failures else f"{counts}, but an earlier problem is still open"
        return text[0].upper() + text[1:]
    if results.level == "passed":
        return f"All {passed} tests passed"
    if results.level == "known":
        old = len(tests) - passed
        counts += f", and {old} {'fails' if old == 1 else 'fail'} with the published packages too"
    return f"{VERDICTS[results.level]}: {counts}"


def notes(results: Results) -> str:
    """List everything that is not simply a pass."""
    lines = [f"- {ICONS[level]} {name}: {reason}" for name, (level, reason) in results.missing.items()]
    for kind, (level, remark) in KINDS.items():
        affected = []
        for test in results.tests:
            archs = [arch for arch, runs in test.runs.items() if test.kind_of(runs[-1]) == kind]
            if kind == "passed":
                archs = [arch for arch in archs if any(run.kind == "failed" for run in test.runs[arch][:-1])]
            if archs:
                affected.append(f"`{test.name}`" if len(archs) == len(ARCHITECTURES) else f"`{test.name}` ({archs[0]})")
        if affected:
            lines.append(f"- {ICONS['failed' if level == 'failed' else 'unknown']} {remark}: {', '.join(affected)}")
    return "\n".join(lines)


def problem_list(results: Results) -> str:
    """List the problems, and say what became of those that earlier runs found."""
    known = {name for problem in results.before or [] if problem.state == "open" for name in problem.tests}
    failed = failing(results.record["tests"])

    def remark(problem: Problem) -> str:
        was_open = bool(known & problem.tests.keys())
        if problem.state == "unconfirmed":
            return "⚠️ Not tested again, because its script was held back: "
        if problem.is_fixed:
            return "✅ Fixed: " if was_open else ""
        if problem.state == "old":
            return "⚠️ The pull request is not to blame: " if was_open else ""
        if results.before is None:
            return "❌ "
        if not was_open:
            return "❌ New: "
        return "❌ Still there: " if failed & problem.tests.keys() else "⚠️ Not tested again: "

    lines = []
    for problem in results.problems:
        if text := remark(problem):
            # The title of a problem that nobody described is the name of its test.
            tests = f" ({', '.join(f'`{name}`' for name in problem.tests)})" if problem.reason is None else ""
            lines.append(f"- {text}{inline(problem.title)}{tests}")
    if results.before is None:
        return "\n".join(["#### Problems", "", *lines]) if lines else ""
    lines = lines or ["- ✅ No problem is open."]
    return "\n".join(["#### Compared with the earlier runs", "", *lines])


def cell(test: Test, arch: str, logs: str) -> str:
    """Show the run that counts on an architecture, and others that ended differently."""
    if arch not in test.runs:
        return "not run"
    *others, last = test.runs[arch]
    different = {(run.label, run.script == last.script): run for run in others if run.label != last.label}
    lines = [("", last)]
    for (_, is_same), run in different.items():
        when = "earlier" if run.request["started"] < last.request["started"] else "later"
        lines.append((f"{when}, same script: " if is_same else f"{when} script: ", run))
    return "<br>".join(f"{when}{ICONS[test.level_of(run)]} {link(run.label, logs, run.anchor)}" for when, run in lines)


def table(tests: list[Test], logs: str, *, held_back: bool) -> str:
    """List every test with its outcome on each architecture."""
    rows = [("Test", *ARCHITECTURES, "Why"), ("---",) * (len(ARCHITECTURES) + 2)]
    for test in tests:
        cells = (cell(test, arch, logs) for arch in ARCHITECTURES)
        rows.append((names([test]), *cells, "held back" if held_back and not test.cleared else plain(test.reason)))
    return "\n".join(f"| {' | '.join(row)} |" for row in rows)


def trouble(console: str, result: dict[str, Any]) -> str:
    """Show what the kernel reports or how far the VM came, unless the output of the script says enough."""
    unexplained = result["outcome"] in {"kernel warning", "stopped the VM", "did not start"}
    if not unexplained and not result.get("kernel_warning"):
        return ""
    lines = readable(console).split("\n")
    first = next((number for number, line in enumerate(lines) if KERNEL_PROBLEM.search(line)), None)
    if first is None:
        return excerpt("\n".join(lines), FAILED_LINES, end=True)
    return excerpt("\n".join(lines[first:]), FAILED_LINES, end=False)


def output(run: Run) -> str:
    """Show how one run ended."""
    parts = [f"**{run.request['arch']}, run {run.request['attempt']}: {run.label}**"]
    if run.outcome("pull-request") is None:
        parts.append(plain(run.result.get("error", "It did not finish.")))
    for build, result in run.result.get("results", {}).items():
        passed = result["outcome"] == "passed"
        if passed and build == "published":
            continue
        packages = " with the published packages" if build == "published" else ""
        exit_code = f", exit code {result['exit_code']}" if result.get("exit_code") is not None else ""
        duration = f" after {result['seconds']:.0f} s" if result.get("seconds") is not None else ""
        lines = PASSED_LINES if result.get("exit_code") == 0 else FAILED_LINES
        shown = excerpt(tail(run.directory / f"{build}.log")[0], lines, end=True)
        parts.append(f"Output{packages}{exit_code}{duration}:\n\n{code(shown or '(none)', 'text')}")
        console = trouble(read(run.directory / f"{build}.console.log"), result)
        if console:
            parts.append(f"Console{packages}:\n\n{code(console, 'text')}")
    return "\n\n".join(parts)


def evidence(tests: list[Test], room: int) -> str:
    """Show scripts and output, the worst first, for as many tests as fit."""
    others: list[str] = []
    passed: list[str] = []
    for test in tests:
        parts = [f"<details><summary>{ICONS[test.level]} <code>{test.name}</code></summary>"]
        script = None
        for run in (run for runs in test.runs.values() for run in runs):
            if run.script != script:
                script = run.script
                parts.append(code(excerpt(readable(script), SCRIPT_LINES, end=False), "bash"))
            parts.append(output(run))
        section = "\n\n".join((*parts, "</details>"))
        if len(section) <= room:
            room -= len(section) + 2
            (passed if test.level == "passed" else others).append(section)
    omitted = len(tests) - len(others) - len(passed)
    if passed:
        summary = f"<summary>{ICONS['passed']} {len(passed)} tests that passed</summary>"
        others += [f"<details>{summary}", *passed, "</details>"]
    if omitted:
        others.append(f"{omitted} more did not fit here. Their scripts and output are in the logs.")
    return "\n\n".join(others)


def comment(artifacts: Path, context: Context) -> str:
    """Write the report as Markdown."""
    results = collect(artifacts, context)
    tests, held_back = results.tests, results.held_back
    name, number, sha = repository(results.pull), results.pull["number"], results.pull["head"]["sha"]
    # This also saves the anchors. GitHub's pages follow links to github.com in a script,
    # which drops the anchor if the target redirects, as artifacts do.
    run, logs = quiet(context.url), quiet(context.logs)
    summary, findings, untested = (
        quote(results.agent.get(field, "")) for field in ("summary", "findings", "not_tested")
    )
    always = f"These limits always apply:\n\n{LIMITS}"
    if context.mode == "repeat":
        untested = f"What the tests of the earlier runs do not cover, such as new changes in this commit. {always}"
    elif not untested:
        untested = f"The agent's list of what the tests leave out is missing. {always}"

    title = one_line(results.pull["title"]).replace("`", "'")
    counts = " and ".join(f"{sum(arch in test.runs for test in tests)} on {arch}" for arch in ARCHITECTURES)
    subject = (
        f"Commit [`{sha[:10]}`]({QUIET_HOST}/{name}/commit/{sha}) of {pull_link(name, number)}, "
        f"`{title}`. Tests: {counts}, compared with the published packages."
    )
    if context.mode == "repeat":
        subject += " No AI took part in this run. It repeated the tests of the earlier runs."
    tested = {pull_link(run["repository"], run["number"]) for run in earlier_runs(artifacts)}
    if copied := sorted(tested - {pull_link(name, number)}):
        subject += f" The first of the earlier runs tested {' and '.join(copied)}."
    parts = [
        f"### {ICONS['passed' if results.level == 'known' else results.level]} {headline(results)}",
        subject,
        notes(results),
        problem_list(results),
        f"The agent that chose the tests writes:\n\n{summary}" if summary else "",
        table(tests, logs, held_back=held_back) if tests else "",
        f"#### Findings\n\n{findings}" if findings else "",
        f"#### Not tested\n\n{untested}",
    ]
    repeated = sum(test.cleared and not test.fixed for test in tests)
    earlier_choice = " in earlier runs" if context.mode == "repeat" else f", {repeated} of them in earlier runs"
    origin = (
        f"These tests always run: {names(test for test in tests if test.fixed)}. "
        f"An agent chose the others{earlier_choice if repeated else ''}. "
        "The outcomes are recorded exit codes and kernel messages, not its judgment. "
    )
    footer = (
        f"<sub>{origin if tests else ''}Links to logs need a GitHub login and work for 90 days. "
        f"More files are in the artifacts of [this run]({run}#artifacts).</sub>"
    )
    room = COMMENT_LIMIT - sum(len(part) + 2 for part in (*parts, footer))
    scripts = evidence([test for test in tests if test.cleared or not held_back], room)
    parts += [f"#### Scripts and output\n\n{scripts}" if scripts else "", footer]
    return "\n\n".join(filter(None, parts)) + "\n"


def overview(artifacts: Path, context: Context) -> str:
    """Sum up for the agent what the fixed checks and the tests of earlier runs show."""
    results = collect(artifacts, context)
    head = results.pull["head"]["sha"]
    runs = earlier_runs(artifacts)
    tests = newest([*runs, results.record], head)

    def state(problem: Problem) -> str:
        """Treat a problem as unconfirmed if only scripts that were not saved have shown it."""
        found = [result for name in problem.tests for result in tests[name]["results"].values()]
        failures = [result for result in found if result["level"] in {"failed", "unconfirmed"}]
        if failures and all(result["unchecked"] for result in failures):
            return "unconfirmed"
        return "fixed" if problem.is_fixed else problem.state

    def known(wanted: str) -> str:
        lines = []
        for problem in results.problems:
            if state(problem) != wanted:
                continue
            note = problem.url
            if wanted == "unconfirmed":
                note = ", ".join(problem.architectures)
            elif wanted == "open" and problem.reason:
                note = "nobody has explained it yet"
            lines.append(" | ".join(filter(None, (f"- {problem.title}", ", ".join(problem.tests), note))))
        return "\n".join(lines)

    headings = {
        "open": "Open problems of the pull request",
        "unconfirmed": "Failures that nobody could repeat, because their scripts were not saved",
        "fixed": "Fixed since the earlier runs",
        "old": "Old bugs, which the published packages have too",
    }
    earlier = "\n".join(
        f"- {run['finished'][:10]}, {run['workflow']} of {run['repository']}#{run['number']}, commit {run['commit']}: "
        f"{run['headline']} | {run['report']}"
        for run in sorted(runs, key=lambda run: run["finished"])
    )
    parts = [
        f"# Commit {head} before you start",
        f"## Earlier runs\n\n{earlier}" if earlier else "",
        *(f"{ICONS[level]} {name}: {reason}" for name, (level, reason) in results.missing.items()),
        *(f"## {heading}\n\n{lines}" for wanted, heading in headings.items() if (lines := known(wanted))),
        f"## Tests so far\n\n{table(results.tests, '', held_back=False)}" if results.tests else "",
    ]
    return "\n\n".join(filter(None, parts)) + "\n"


def record(results: Results, context: Context) -> dict[str, Any]:
    """Describe the run the way Pull Request Status keeps it."""
    # A failure on one architecture must not hide that the other one has no result.
    ends = {test.kind_of(runs[-1]) for test in results.tests for runs in test.runs.values()}
    is_complete = not (results.missing or ends & {"no result", "disturbed"})
    return {
        "version": 1,
        "repository": repository(results.pull),
        "number": results.pull["number"],
        "result": {"failed": "problems", "unknown": "unclear"}.get(results.level, "passed"),
        "verdict": VERDICTS[results.level],
        "headline": headline(results),
        "complete": is_complete and all(test.level != "unknown" for test in results.tests),
        "untested": [arch for arch in ARCHITECTURES if arch in results.missing],
        "stopped_early": results.stopped_early,
        "review": [],
        "report": context.report,
        "logs": context.logs,
        "credits": round(sum(map(float, context.credits.split()))),
        **results.record,
    }


def save(artifacts: Path, context: Context, directory: Path) -> None:
    """Write the record of the run, and the scripts that can be repeated."""
    results = collect(artifacts, context)
    directory.mkdir()
    write(directory / "status.json", json.dumps(record(results, context), indent=2) + "\n")
    for test in results.tests:
        # Those of earlier runs are there already, and may have been corrected meanwhile.
        if test.origin in {"new", "changed"} and not results.held_back:
            (directory / "tests" / test.name).mkdir(parents=True)
            for arch, runs in test.runs.items():
                if test.is_own(arch):
                    write(directory / "tests" / test.name / f"{arch}.sh", runs[-1].script)


def page(artifacts: Path) -> str:
    """Write all logs as one HTML page with an anchor for each run."""
    pull = pull_request(artifacts)
    sha = pull["head"]["sha"]
    sections: list[tuple[str, str, str, dict[Path, str]]] = []
    for arch in ARCHITECTURES:
        build = artifacts / f"build-{arch}-{sha}"
        status = read(build / "status").strip()
        if status not in {"", "0"}:
            logs = {log: log.name for log in sorted(build.glob("logs/*.log"))}
            sections.append((f"build-{arch}", f"{ICONS['failed']} Build on {arch}: exit code {status}", "", logs))
    for run in (run for test in load(artifacts) for runs in test.runs.values() for run in runs):
        details = run.request
        heading = f"{ICONS[run.level]} {details['name']} on {details['arch']}, run {details['attempt']}: {run.label}"
        logs = {run.directory / name: title for name, title in LOGS.items()}
        sections.append((run.anchor, heading, details["reason"], logs))

    title = html.escape(f"Test logs of {repository(pull)}#{pull['number']}, commit {sha[:10]}")
    parts = [
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">',
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">",
        f"<title>{title}</title><style>{STYLE}</style><h1>{title}</h1><ul>",
        *(f'<li><a href="#{anchor}">{html.escape(heading)}</a>' for anchor, heading, *_ in sections),
        "</ul>",
    ]
    for anchor, heading, reason, logs in sections:
        parts.append(f'<section id="{anchor}"><h2>{html.escape(heading)}</h2><p>{html.escape(reason)}</p>')
        for log, name in logs.items():
            text, omitted = tail(log)
            if text.strip():
                note = f"<p>The {omitted:,} bytes before this are only in the artifacts.</p>" if omitted else ""
                parts.append(f"<h3>{html.escape(name)}</h3>{note}<pre>{html.escape(text)}</pre>")
        parts.append("</section>")
    return "\n".join(parts) + "\n"


def main() -> None:
    """Write one of the documents."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("page", "comment", "status", "overview"))
    parser.add_argument("target", type=Path, help="File to write, or the new directory for `status`")
    args = parser.parse_args()

    if args.command == "page":
        write(args.target, page(Path()))
    elif args.command == "comment":
        write(args.target, comment(Path(), Context.read()))
    elif args.command == "overview":
        write(args.target, overview(Path(), Context.read()))
    else:
        save(Path(), Context.read(), args.target)


if __name__ == "__main__":
    main()
