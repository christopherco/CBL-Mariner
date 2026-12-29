# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that a report never looks better than the records, and that nothing in it reaches other people."""

from __future__ import annotations

import html
import itertools
import json
import re
import shutil
from typing import TYPE_CHECKING

import pytest
import report

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

SHA = "0123456789abcdef0123456789abcdef01234567"
RUN = "https://github.com/owner/fork/actions/runs/1"
LOGS = f"{RUN}/artifacts/2"
AGENT = {"type": "publish_report", "summary": "Agent's text", "findings": "Agent's text", "not_tested": "Agent's text"}
EXIT_CODES = {"passed": 0, "kernel warning": 0, "failed": 1, "skipped": 77, "timed out": 124}
CLOCK = itertools.count()


def _write(path: Path, content: object) -> None:
    """Write a string as it is, and anything else as JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((content if isinstance(content, str) else json.dumps(content)).encode())


def _record(  # noqa: PLR0913 - everything but the outcomes is optional
    artifacts: Path,
    name: str,
    *outcomes: str,
    arch: str = "x86_64",
    attempt: int = 1,
    reason: str = "Why",
    text: str = "text",
    console: str = "",
    fixed: bool = False,
) -> Path:
    """Record a run like vm.py: the outcome with the pull request, then the one with the published packages."""
    directory = artifacts / "results/results" / arch / name / str(attempt)
    request = {"name": name, "arch": arch, "reason": reason, "attempt": attempt, "started": next(CLOCK)}
    if fixed:
        request["fixed"] = True
    _write(directory / "request.json", request)
    _write(directory / "script.sh", text)
    results = {}
    for build, label in zip(("pull-request", "published"), outcomes, strict=False):
        _write(directory / f"{build}.log", text)
        _write(directory / f"{build}.console.log", console)
        outcome = label.removesuffix(" with a kernel warning")
        seconds = None if outcome == "did not start" else 1.0
        results[build] = {"outcome": outcome, "exit_code": EXIT_CODES.get(outcome), "seconds": seconds}
        if "kernel warning" in label:
            results[build]["kernel_warning"] = True
    if results:
        _write(directory / "result.json", {**request, "results": results})
    return directory


def _pull(artifacts: Path, author: str = "owner", title: str = "fix(foo): bar") -> None:
    """Describe the pull request the way GitHub's API does."""
    pull = {"number": 7, "title": title, "user": {"login": author}, "head": {"sha": SHA}}
    _write(artifacts / "pull-request/pull-request.json", pull)


@pytest.fixture
def artifacts(tmp_path: Path) -> Path:
    """Create the artifacts of a run in which everything passed."""
    _pull(tmp_path)
    _write(tmp_path / "agent.json", {"items": [AGENT]})
    for arch in report.ARCHITECTURES:
        _write(tmp_path / f"build-{arch}-{SHA}/status", "0\n")
        _write(tmp_path / f"results/vms-{arch}.json", {"usable": True, "problem": ""})
        _record(tmp_path, "upgrade", "passed", arch=arch, fixed=True)
        _record(tmp_path, "boot", "passed", "passed", arch=arch, fixed=True)
    return tmp_path


def _comment(artifacts: Path, conclusion: str = "success") -> str:
    """Write the comment."""
    return report.comment(artifacts, artifacts / "agent.json", conclusion, RUN, LOGS)


def _row(comment: str, name: str) -> str:
    """Find a test in the table."""
    return next(line for line in comment.splitlines() if line.startswith(f"| `{name}` |"))


def test_pass_is_reported_as_such(artifacts: Path) -> None:
    """Make sure that the cases below are about what they change."""
    assert _comment(artifacts).startswith("### ✅ Passed: all 2 tests\n"), "nothing is wrong here"


@pytest.mark.parametrize(
    ("damage", "headline", "note"),
    [
        (
            lambda root: _write(root / f"build-aarch64-{SHA}/status", "1\n"),
            "❌ Failed: the build on aarch64",
            "- ❌ aarch64: [The build failed.](",
        ),
        (
            lambda root: (root / f"build-aarch64-{SHA}/status").unlink(),
            "⚠️ Incomplete: 2 of 2 tests passed",
            "- ⚠️ aarch64: The build left no result.",
        ),
        (
            lambda root: (root / "results/vms-aarch64.json").unlink(),
            "⚠️ Incomplete: 2 of 2 tests passed",
            "- ⚠️ aarch64: The setup of the VMs left no result.",
        ),
        (
            lambda root: _write(root / "results/vms-aarch64.json", {"usable": False, "problem": "They broke."}),
            "⚠️ Incomplete: 2 of 2 tests passed",
            "- ⚠️ aarch64: They broke.",
        ),
        (
            lambda root: shutil.rmtree(root / "results/results/aarch64"),
            "⚠️ Incomplete: 2 of 2 tests passed",
            "- ⚠️ aarch64: Nothing was tested there.",
        ),
        (
            lambda root: shutil.rmtree(root / "results"),
            "⚠️ Incomplete: nothing was tested",
            "- ⚠️ x86_64: The setup of the VMs left no result. Nothing was tested there.",
        ),
        (
            lambda root: _record(root, "new"),
            "⚠️ Incomplete: 2 of 3 tests passed",
            "- ⚠️ No result: `new` (x86_64)",
        ),
        (
            lambda root: _write(_record(root, "new") / "result.json", {"error": "The test environment failed"}),
            "⚠️ Incomplete: 2 of 3 tests passed",
            "- ⚠️ No result: `new` (x86_64)",
        ),
        (
            lambda root: _write(root / "agent.json", {"items": []}),
            "⚠️ Incomplete: 2 of 2 tests passed",
            "- ⚠️ agent: It did not finish, or nothing could check its text.",
        ),
        (
            lambda root: (root / "agent.json").unlink(),
            "⚠️ Incomplete: 2 of 2 tests passed",
            "- ⚠️ agent: It did not finish, or nothing could check its text.",
        ),
    ],
)
def test_whatever_is_missing_or_failed_shows_in_the_first_lines(
    artifacts: Path, damage: Callable[[Path], object], headline: str, note: str
) -> None:
    """Never let a gap look like a pass, even if everything that did run has passed."""
    damage(artifacts)
    first_lines = _comment(artifacts).split("\n| Test |")[0]
    assert first_lines.startswith(f"### {headline}\n"), "the headline must not claim a pass"
    assert note in first_lines, "the reason belongs next to the headline"


@pytest.mark.parametrize(
    ("candidate", "published", "icon"),
    [
        ("failed", "passed", "❌"),
        ("timed out", "passed", "❌"),
        ("failed", "skipped", "❌"),
        ("failed", "did not start", "❌"),
        ("stopped the VM", "failed", "❌"),
        ("kernel warning", "passed", "❌"),
        ("kernel warning", "failed", "❌"),
        ("kernel warning", "kernel warning", "⚠️"),
        ("failed with a kernel warning", "failed", "❌"),
        ("failed with a kernel warning", "failed with a kernel warning", "⚠️"),
        ("failed", "failed with a kernel warning", "⚠️"),
        ("stopped the VM with a kernel warning", "stopped the VM", "❌"),
        ("failed", "failed", "⚠️"),
        ("did not start", "did not start", "⚠️"),
        ("skipped", "passed", "⚠️"),
        ("passed", "failed", "✅"),
    ],
)
def test_failures_are_compared_with_the_published_packages(
    artifacts: Path, candidate: str, published: str, icon: str
) -> None:
    """Blame the pull request only for new failures, but for every failure that could be new."""
    _record(artifacts, "new", candidate, published)
    comment = _comment(artifacts)
    assert f"| {icon} [{candidate}, published: {published}](" in _row(comment, "new"), "both outcomes are visible"
    assert comment.startswith(f"### {icon} "), "one test decides about the headline"


def test_failed_check_without_comparison_counts(artifacts: Path) -> None:
    """Some fixed checks cannot run with the published packages."""
    _record(artifacts, "install", "failed")
    assert _comment(artifacts).startswith("### ❌ Failed: 1 of 3 tests\n"), "there is nothing to excuse the failure"


def test_last_run_counts_and_earlier_failures_stay_visible(artifacts: Path) -> None:
    """Show that a test needed another try, because it may be flaky or have been weakened."""
    _record(artifacts, "retried", "failed", "passed", attempt=9)
    _record(artifacts, "retried", "passed", "passed", attempt=10)
    _record(artifacts, "corrected", "failed", "failed", attempt=1, text="wrong")
    _record(artifacts, "corrected", "passed", "passed", attempt=2, text="right")
    comment = _comment(artifacts)
    assert comment.startswith("### ✅ Passed: all 4 tests\n"), "the last runs passed"
    assert "✅ [passed]" in _row(comment, "retried"), "the last run comes first"
    assert "earlier, same script: ❌ [failed, published: passed](" in _row(comment, "retried"), "an unchanged script"
    assert "earlier script: ⚠️ [failed, published: failed](" in _row(comment, "corrected"), "a changed script"
    assert "after a run that failed only with the pull request: `retried` (x86_64)\n" in comment, "only that one"

    _record(artifacts, "retried", "failed", "passed", attempt=11)
    assert _comment(artifacts).startswith("### ❌ Failed: 1 of 4 tests\n"), "a pass before does not help"


@pytest.mark.parametrize("outcome", ["kernel warning", "stopped the VM", "failed with a kernel warning"])
def test_kernel_message_is_shown_from_its_start(artifacts: Path, outcome: str) -> None:
    """Show the cause of a failure that the output of the script does not explain."""
    trace = "\r\n".join(["[1.0] fine", "[2.0] BUG: the cause", *(f"[3.{line}] trace" for line in range(100))])
    _record(artifacts, "new", outcome, "passed", console=trace)
    comment = _comment(artifacts)
    assert "\n[2.0] BUG: the cause\n[3.0] trace\n" in comment, "the first message is closest to the cause"
    assert "[1.0] fine" not in comment, "what comes before it only takes up space"


def test_console_is_shown_if_the_vm_did_not_start(artifacts: Path) -> None:
    """Show how far the system came, even if the kernel reports no problem."""
    _record(artifacts, "new", "did not start", "passed", console="[1.0] waiting for the disk")
    assert "[1.0] waiting for the disk" in _comment(artifacts), "nothing else explains the failure"


@pytest.mark.parametrize(
    ("items", "conclusion", "note"),
    [
        ([AGENT], "warning", "Its text is held back"),
        ([AGENT], "failure", "Its text is held back"),
        ([AGENT], "skipped", "Its text is held back"),
        ([AGENT], "", "Its text is held back"),
        ([], "success", "It did not finish"),
        ([], "", "It did not finish"),
    ],
)
def test_everything_from_the_agent_is_held_back_unless_its_text_was_cleared(
    artifacts: Path, items: list[dict[str, str]], conclusion: str, note: str
) -> None:
    """Publish only what the agent cannot have written, and say where the rest is."""
    _write(artifacts / "agent.json", {"items": items})
    _record(artifacts, "new", "passed", "passed", reason="Agent's reason", text="Agent's script")
    comment = _comment(artifacts, conclusion)
    assert "Agent's" not in comment, "neither its text nor what is behind its tests"
    assert comment.startswith("### ⚠️ Incomplete: 3 of 3 tests passed\n"), "nobody says what was not tested"
    assert f"- ⚠️ agent: {note}" in comment, "the reader has to know"
    recorded = r"✅ \[passed\]\(\S+#x86_64-new-1\) \| not run \| held back \|$"
    assert re.search(recorded, _row(comment, "new")), "outcomes and links stay"
    assert "| Why |" in _row(comment, "boot"), "the fixed checks do not come from the agent"
    assert "<code>boot</code></summary>\n\n```bash\ntext\n```" in comment, "so they stay complete"
    assert "#### Not tested\n" in comment, "without this section, the tests would seem to cover everything"
    assert report.LIMITS in comment, "at least these limits are known"

    place = re.escape(LOGS.replace("github.com", "redirect.github.com"))
    assert re.search(rf"held back too\. They are on \[[^]]+\]\({place}\)\.", comment), "where the rest is"
    page = html.unescape(report.page(artifacts))
    assert "<p>Agent's reason</p>" in page, "the comment promises the reason,"
    assert "<h3>Script</h3><pre>Agent's script</pre>" in page, "the script"
    assert "<h3>Output with the packages of the pull request</h3><pre>Agent's script</pre>" in page, "and the output"


def test_report_does_without_the_page_if_that_was_not_uploaded(artifacts: Path) -> None:
    """Lose only the links, not the report."""
    _record(artifacts, "new", "passed", "passed")
    _record(artifacts, "new", "passed", "passed")
    comment = report.comment(artifacts, artifacts / "agent.json", "warning", RUN, "")
    assert "✅ passed | ✅ passed |" in _row(comment, "boot"), "outcomes without links"
    assert "They are in the artifacts of that run." in comment, "what was held back is still there"
    assert not re.search(r"\]\((#|\))", comment), "no link leads nowhere"


FOREIGN = (
    "@user owner/repo#1 GH-2 https://github.com/o/r/pull/3 [x](http://www.github.com/o/r/issues/4) <img src=x>"
    " </details> | `a\n\n````\n| b | c |\n# d\r<!-- <details>"
)


def _live(markdown: str) -> list[str]:
    """Find what would have an effect on GitHub: mentions, references and unexpected HTML outside of code."""
    text = re.sub(r"^(`{3,}).*?^\1`*$", "", markdown, flags=re.MULTILINE | re.DOTALL)
    text = re.sub(r"`[^`\n]+`", "", text)
    mention = r"(?<![a-z0-9])@[a-z0-9]"
    reference = r"#\d|\bgh-\d|https?://(?:www\.)?github\.com"
    tag = r"<(?!/?(?:br|code|details|sub|summary)>)[a-z/!?]"
    return re.findall(f"{mention}|{reference}|{tag}", text, flags=re.IGNORECASE)


def test_foreign_text_has_no_effect(artifacts: Path) -> None:
    """Contain everything that a pull request, a package or the agent can put into the report."""
    assert _live(FOREIGN), "the check itself must find something"
    _pull(artifacts, title=FOREIGN)
    _write(artifacts / "agent.json", {"items": [AGENT | {"summary": FOREIGN, "not_tested": FOREIGN}]})
    _write(artifacts / "results/vms-aarch64.json", {"usable": False, "problem": FOREIGN})
    _record(artifacts, "new", "failed", "failed", reason=FOREIGN, text=FOREIGN)
    _write(_record(artifacts, "broken", reason=FOREIGN) / "result.json", {"error": FOREIGN})
    comment = _comment(artifacts)
    assert _live(comment) == [], "no mentions, references or tags"
    rows = [line for line in comment.splitlines() if line.startswith("| `")]
    assert [len(re.findall(r"(?<!\\)\|", row)) for row in rows] == [5] * 4, "every row keeps its four cells"
    summary = comment.split("writes:\n\n")[1].split("\n\n| Test |")[0]
    assert all(line.startswith("> ") for line in summary.splitlines()), "the quote also ends an open code block"
    assert _live(report.issue(artifacts, "someone", "")["title"]) == [], "titles contain foreign text too"


@pytest.mark.parametrize(("author", "shows_up"), [("Owner", True), ("someone", False)])
def test_issue_shows_up_upstream_only_for_own_pull_requests(artifacts: Path, author: str, *, shows_up: bool) -> None:
    """Leave other people's pull requests alone."""
    _pull(artifacts, author)
    body = report.issue(artifacts, "owner", "marker")["body"]
    assert ("microsoft/azurelinux#7" in body) == shows_up, "this form creates the link upstream"
    assert bool(_live(body)) == shows_up, "no other form may do so"


def test_failure_comes_first_when_space_is_short(artifacts: Path) -> None:
    """Fit into a comment whatever the logs contain, and keep what matters most."""
    for number in range(40):
        _record(artifacts, f"fine-{number}", "passed", "passed", text=f"{'x' * 500}\n" * 20)
        if number == 20:  # noqa: PLR2004 - anywhere but first or last
            _record(artifacts, "broken", "failed", "passed", text=f"{'x' * 500}\n" * 1000 + "the reason")
    comment = _comment(artifacts)
    github_limit = 65_536
    assert len(comment) < github_limit, "GitHub rejects longer comments"
    assert comment.split("| --- |\n")[1].startswith("| `broken` |"), "the first row"
    assert "\nthe reason\n" in comment, "the end of the failed test's output"
    assert "more did not fit here" in comment, "the reader has to know that something is missing"


def test_links_lead_to_the_logs_of_each_run(artifacts: Path) -> None:
    """Open the page with the logs at the right place."""
    _write(artifacts / f"build-aarch64-{SHA}/status", "1\n")
    _write(artifacts / f"build-aarch64-{SHA}/logs/azldev.log", "error: it does not compile")
    _record(artifacts, "new", "failed", "passed", attempt=1, reason="<b>Why", text="first </pre><script>")
    _record(artifacts, "new", "passed", "passed", attempt=2, text="second")
    quiet_logs = re.escape("https://redirect.github.com/owner/fork/actions/runs/1/artifacts/2")
    linked = set(re.findall(rf"\({quiet_logs}#([^)]+)\)", _comment(artifacts)))
    page = report.page(artifacts)
    sections = dict(re.findall(r'<section id="([^"]+)">(.*?)</section>', page, flags=re.DOTALL))
    assert linked == set(sections), "every section is linked, and every link has a section"
    assert "it does not compile" in sections["build-aarch64"], "the log of the failed build"
    assert "first &lt;/pre&gt;&lt;script&gt;" in sections["x86_64-new-1"], "the log of the first run, made harmless"
    assert "<p>&lt;b&gt;Why</p>" in sections["x86_64-new-1"], "and its reason"
