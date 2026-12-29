# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Report on the tests of a pull request.

Reads the artifacts of the workflow in the current directory and writes one of these:

  page     all logs as one HTML page, which the links in the comment lead to
  comment  the report as Markdown
  issue    title and body of the issue that collects the reports, as JSON

vm.py recorded every outcome. The agent contributes the names, reasons and scripts of its
tests and the text in block quotes.
"""

from __future__ import annotations

import argparse
import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

ARCHITECTURES = ("x86_64", "aarch64")
# From the worst to the best. An `unknown` outcome says nothing about the pull request,
# and a `known` failure happens with the published packages too.
ICONS = {"failed": "❌", "unknown": "⚠️", "known": "⚠️", "passed": "✅"}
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

# Links through this host do not show up on the pages that they lead to.
QUIET_HOST = "https://redirect.github.com"
UPSTREAM = f"{QUIET_HOST}/microsoft/azurelinux"

# GitHub accepts 65,536 characters in a comment and 256 in a title.
COMMENT_LIMIT = 60_000
TITLE_LIMIT = 250
AGENT_LIMIT = 8_000
LOG_LIMIT = 100_000
LINE_LIMIT = 200
PLAIN_LIMIT = 300
SCRIPT_LINES = 60
PASSED_LINES = 10
FAILED_LINES = 40

# How the kernel starts to report a problem. Only the first report is close to the cause.
KERNEL_PROBLEM = re.compile(
    r"Unable to handle kernel|cut here|BUG:|Oops|Kernel panic|[Cc]all [Tt]race:|general protection fault"
)


@dataclass(frozen=True)
class Run:
    """One run of a test on one architecture."""

    directory: Path
    request: dict[str, Any]
    result: dict[str, Any]

    def outcome(self, build: str) -> str | None:
        """Tell what happened with the packages of a build, if the run got that far."""
        result = self.result.get("results", {}).get(build, {})
        outcome = result.get("outcome")
        # The outcome itself mentions the kernel only if nothing else is wrong.
        if result.get("kernel_warning") and outcome != "kernel warning":
            return f"{outcome} with a kernel warning"
        return outcome

    @property
    def level(self) -> str:
        """What the run says about the pull request."""
        candidate, published = self.outcome("pull-request"), self.outcome("published")
        if candidate == "passed":
            return "passed"
        if candidate is None or candidate == "skipped" or candidate == published == "did not start":
            return "unknown"
        # An old failure excuses neither another kind of failure nor a new kernel warning.
        return "known" if (published or "").startswith(candidate) else "failed"

    @property
    def label(self) -> str:
        """The outcome, and the one with the published packages unless both passed."""
        candidate, published = self.outcome("pull-request"), self.outcome("published")
        if candidate is None:
            return "no result"
        if published is None or candidate == published == "passed":
            return candidate
        return f"{candidate}, published: {published}"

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

    @property
    def level(self) -> str:
        """The worst level on any architecture."""
        return worst(runs[-1].level for runs in self.runs.values())

    @property
    def reason(self) -> str:
        """Why it ran."""
        return next(iter(self.runs.values()))[-1].request["reason"]

    @property
    def fixed(self) -> bool:
        """Whether it always runs, so that nothing in it comes from the agent."""
        return all(run.request.get("fixed") for runs in self.runs.values() for run in runs)


def worst(levels: Iterable[str]) -> str:
    """Pick the worst level."""
    return min(levels, key=list(ICONS).index)


def read(path: Path) -> str:
    """Read a file, or nothing if it was never written."""
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def pull_request(artifacts: Path) -> dict[str, Any]:
    """Read the pull request as GitHub's API returned it."""
    return json.loads((artifacts / "pull-request/pull-request.json").read_text(encoding="utf-8"))


def load(artifacts: Path) -> list[Test]:
    """Read all tests: the worst first, otherwise in the order in which they started."""
    runs = [
        Run(request.parent, json.loads(read(request)), json.loads(read(request.with_name("result.json")) or "{}"))
        for request in artifacts.glob("results/results/*/*/*/request.json")
    ]
    runs.sort(key=lambda run: run.request["started"])
    found: dict[str, dict[str, list[Run]]] = {}
    for run in runs:
        found.setdefault(run.request["name"], {}).setdefault(run.request["arch"], []).append(run)
    tests = [Test(name, {arch: by[arch] for arch in ARCHITECTURES if arch in by}) for name, by in found.items()]
    return sorted(tests, key=lambda test: list(ICONS).index(test.level))


def gaps(artifacts: Path, sha: str, tests: list[Test], logs: str) -> dict[str, tuple[str, str]]:
    """Find architectures that were not tested as planned. Return how bad that is, and the reason."""
    found = {}
    for arch in ARCHITECTURES:
        status = read(artifacts / f"build-{arch}-{sha}/status").strip()
        vms = json.loads(read(artifacts / f"results/vms-{arch}.json") or "{}")
        reasons = []
        if not status:
            reasons.append("The build left no result.")
        elif status != "0":
            reasons.append(link("The build failed.", logs, f"build-{arch}"))
        elif not vms:
            reasons.append("The setup of the VMs left no result.")
        elif not vms["usable"]:
            reasons.append(plain(vms["problem"]))
        if not any(arch in test.runs for test in tests):
            reasons.append("Nothing was tested there.")
        if reasons:
            found[arch] = ("unknown" if status in {"", "0"} else "failed", " ".join(reasons))
    return found


def written(agent_output: Path) -> dict[str, str]:
    """Find the text of the agent. There is none if it stopped early."""
    items = json.loads(read(agent_output) or "{}").get("items", [])
    return next((item for item in items if item.get("type") == "publish_report"), {})


def readable(text: str) -> str:
    """Show text the way a terminal ends up with it: without control characters or old progress bars."""
    text = re.sub(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|[ -/]*[0-~])", "", text)
    text = "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n"))
    return "".join(character for character in text if character in "\n\t" or character.isprintable())


def one_line(text: str) -> str:
    """Join the lines of a text."""
    return " ".join(readable(text).split())


def tail(log: Path) -> tuple[str, int]:
    """Read the end of a log, and tell how many bytes come before it."""
    if not log.is_file():
        return "", 0
    with log.open("rb") as file:
        omitted = max(0, log.stat().st_size - LOG_LIMIT)
        file.seek(omitted)
        return readable(file.read().decode("utf-8", errors="replace")), omitted


def quiet(text: str) -> str:
    """Keep text from mentioning people, showing up on other issues and containing HTML.

    GitHub recognizes mentions and references even when they are escaped, but not with an
    invisible character in them.
    """

    def defuse(match: re.Match[str]) -> str:
        if match[0][:4].lower() == "http":
            return re.sub(r"^https?://(www\.)?github\.com(?![\w.-])", QUIET_HOST, match[0], flags=re.IGNORECASE)
        return f"{match[0]}\u200b"

    url = r"https?://[^\s<>()\[\]\"'`]+"
    mention = r"(?<![a-z0-9])@(?=[a-z0-9])"
    reference = r"#(?=\d)|\bgh-(?=\d)"
    tag = r"<(?=[a-z/!?])(?!https?:)"
    return re.sub(f"{url}|{mention}|{reference}|{tag}", defuse, text, flags=re.IGNORECASE)


def plain(text: str) -> str:
    """Show text on one line, without any Markdown in it taking effect."""
    text = one_line(text)
    if len(text) > PLAIN_LIMIT:
        text = f"{text[:PLAIN_LIMIT]} [...]"
    return re.sub(r"([\\`*_~\[\]<>&|$])", r"\\\1", quiet(text))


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


def code(text: str, language: str) -> str:
    """Put text into a code block that it cannot close."""
    fence = "`" * (max([2, *map(len, re.findall("`+", text))]) + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def link(text: str, logs: str, anchor: str) -> str:
    """Link to a place on the page with the logs, if there is such a page."""
    return f"[{text}]({logs}#{anchor})" if logs else text


def names(tests: Iterable[Test]) -> str:
    """List tests by name. vm.py allows only lowercase letters, digits and dashes in names."""
    return ", ".join(f"`{test.name}`" for test in tests)


def headline(tests: list[Test], missing: dict[str, tuple[str, str]]) -> str:
    """Say in one line whether the pull request passed."""
    level = worst([*(test.level for test in tests), *(level for level, _ in missing.values())])
    passed, failed = (sum(test.level == wanted for test in tests) for wanted in ("passed", "failed"))
    if level == "passed":
        text = f"Passed: all {passed} tests"
    elif level == "failed":
        builds = " and ".join(arch for arch, (level, _) in missing.items() if level == "failed")
        failures = [f"the build on {builds}"] if builds else []
        failures += [f"{failed} of {len(tests)} tests"] if failed else []
        text = f"Failed: {' and '.join(failures)}"
    else:
        text = f"Incomplete: {passed} of {len(tests)} tests passed" if tests else "Incomplete: nothing was tested"
    return f"{ICONS[level]} {text}"


def notes(tests: list[Test], missing: dict[str, tuple[str, str]]) -> str:
    """List everything that is not simply a pass."""
    lines = [f"- {ICONS[level]} {name}: {reason}" for name, (level, reason) in missing.items()]
    remarks = {
        "failed": "Failed",
        "unknown": "No result",
        "known": "Failed, but with the published packages too",
        "passed": "Passed in the end, after a run that failed only with the pull request",
    }
    for level, remark in remarks.items():
        affected = []
        for test in tests:
            archs = [arch for arch, runs in test.runs.items() if runs[-1].level == level]
            if level == "passed":
                archs = [arch for arch in archs if any(run.level == "failed" for run in test.runs[arch][:-1])]
            if archs:
                affected.append(f"`{test.name}`" if len(archs) == len(ARCHITECTURES) else f"`{test.name}` ({archs[0]})")
        if affected:
            lines.append(f"- {ICONS['failed' if level == 'failed' else 'unknown']} {remark}: {', '.join(affected)}")
    return "\n".join(lines)


def cell(runs: list[Run], logs: str) -> str:
    """Show the last run on an architecture, and earlier ones that ended differently."""
    if not runs:
        return "not run"
    *earlier, last = runs
    different = {(run.label, run.script == last.script): run for run in earlier if run.label != last.label}
    lines = [("", last)]
    lines += [("earlier, same script: " if same else "earlier script: ", run) for (_, same), run in different.items()]
    return "<br>".join(f"{when}{ICONS[run.level]} {link(run.label, logs, run.anchor)}" for when, run in lines)


def table(tests: list[Test], logs: str, *, held_back: bool) -> str:
    """List every test with its outcome on each architecture."""
    rows = [("Test", *ARCHITECTURES, "Why"), ("---",) * (len(ARCHITECTURES) + 2)]
    for test in tests:
        cells = (cell(test.runs.get(arch, []), logs) for arch in ARCHITECTURES)
        rows.append((names([test]), *cells, "held back" if held_back and not test.fixed else plain(test.reason)))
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


def comment(artifacts: Path, agent_output: Path, conclusion: str, run: str, logs: str) -> str:
    """Write the report as Markdown."""
    pull = pull_request(artifacts)
    number, sha = pull["number"], pull["head"]["sha"]
    # This also saves the anchors. GitHub's pages follow links to github.com in a script,
    # which drops the anchor if the target redirects, as artifacts do.
    run, logs = quiet(run), quiet(logs)
    tests = load(artifacts)
    missing = gaps(artifacts, sha, tests, logs)
    agent = written(agent_output)
    # The check for threats only looks at the text. Without one, nothing has checked the agent.
    held_back = not agent or conclusion != "success"
    if held_back:
        silence = (
            "Its text is held back, because the check for threats flagged it or could not check it."
            if agent
            else "It did not finish, or nothing could check its text. It may have planned more tests."
        )
        silence += f" See [the run]({run})."
        if not all(test.fixed for test in tests):
            place = f"on [the page with all logs]({logs})" if logs else "in the artifacts of that run"
            silence += f" The reasons, scripts and output of its tests are held back too. They are {place}."
        missing["agent"] = ("unknown", silence)
        agent = {}
    summary, findings, untested = (quote(agent.get(field, "")) for field in ("summary", "findings", "not_tested"))
    if not untested:
        untested = f"The agent's list of what the tests leave out is missing. These limits always apply:\n\n{LIMITS}"

    title = one_line(pull["title"]).replace("`", "'")
    counts = " and ".join(f"{sum(arch in test.runs for test in tests)} on {arch}" for arch in ARCHITECTURES)
    subject = (
        f"Commit [`{sha[:10]}`]({UPSTREAM}/commit/{sha}) of [pull request {number}]({UPSTREAM}/pull/{number}), "
        f"`{title}`. Tests: {counts}, compared with the published packages."
    )
    parts = [
        f"### {headline(tests, missing)}",
        subject,
        notes(tests, missing),
        f"The agent that chose the tests writes:\n\n{summary}" if summary else "",
        table(tests, logs, held_back=held_back) if tests else "",
        f"#### Findings\n\n{findings}" if findings else "",
        f"#### Not tested\n\n{untested}",
    ]
    origin = (
        f"These tests always run: {names(test for test in tests if test.fixed)}. An agent chose the others. "
        "The outcomes are recorded exit codes and kernel messages, not its judgment. "
    )
    footer = (
        f"<sub>{origin if tests else ''}Links to logs need a GitHub login and work for 90 days. "
        f"More files are in the artifacts of [this run]({run}#artifacts).</sub>"
    )
    room = COMMENT_LIMIT - sum(len(part) + 2 for part in (*parts, footer))
    scripts = evidence([test for test in tests if test.fixed or not held_back], room)
    parts += [f"#### Scripts and output\n\n{scripts}" if scripts else "", footer]
    return "\n\n".join(filter(None, parts)) + "\n"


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

    title = f"Test logs of pull request {pull['number']}, commit {sha[:10]}"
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


def issue(artifacts: Path, owner: str, marker: str) -> dict[str, str]:
    """Describe the issue that collects the reports about a pull request."""
    pull = pull_request(artifacts)
    number = pull["number"]
    # The first form makes GitHub show the issue on the pull request. Others did not ask for that.
    if pull["user"]["login"].lower() == owner.lower():
        name = f"microsoft/azurelinux#{number}"
    else:
        name = f"[pull request {number}]({UPSTREAM}/pull/{number}) of microsoft/azurelinux"
    title = f"Tests of upstream pull request {number}: {quiet(one_line(pull['title']))}"
    body = f"Each comment is a report about one tested commit of {name}. The newest is at the end.\n\n{marker}\n"
    return {"title": title[:TITLE_LIMIT], "body": body}


def main() -> None:
    """Write one of the documents."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("page", "comment", "issue"):
        commands.add_parser(name).add_argument("file", type=Path, help="File to write")
    option = commands.choices["comment"].add_argument
    option("--agent-output", type=Path, required=True, help="May be missing if the agent failed")
    option("--detection", required=True, help="Conclusion of gh-aw's check for threats in the agent's text")
    option("--run", required=True, help="URL of the workflow run")
    option("--logs", required=True, help="URL of the uploaded page, or nothing")
    option = commands.choices["issue"].add_argument
    option("--owner", required=True, help="Whose pull requests may show the issue")
    option("--marker", required=True, help="Text that identifies the issue")
    args = parser.parse_args()

    if args.command == "page":
        text = page(Path())
    elif args.command == "comment":
        text = comment(Path(), args.agent_output, args.detection, args.run, args.logs)
    else:
        text = json.dumps(issue(Path(), args.owner, args.marker), indent=2) + "\n"
    args.file.write_text(text, encoding="utf-8", errors="replace")


if __name__ == "__main__":
    main()
