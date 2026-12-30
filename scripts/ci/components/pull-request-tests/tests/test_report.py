# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that a report never looks better than the records, and that nothing in it reaches other people."""

from __future__ import annotations

import html
import itertools
import json
import re
import shutil
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
import report
from problems import version

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

SHA = "0123456789abcdef0123456789abcdef01234567"
LOGS = "https://github.com/owner/fork/actions/runs/1/artifacts/2"
CONTEXT = report.Context(repository="owner/fork", run=1, attempt=1, detection="success", logs=LOGS)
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
    flag: str = "",
    before: dict[str, Any] | None = None,
) -> Path:
    """Record a run like vm.py: the outcome with the pull request, then the one with the published packages."""
    directory = artifacts / "results/results" / arch / name / str(attempt)
    request = {"name": name, "arch": arch, "reason": reason, "minutes": 10, "attempt": attempt, "started": next(CLOCK)}
    if flag:
        request[flag] = True
    if before:
        request["before"] = before
    _write(directory / "request.json", request)
    _write(directory / "script.sh", text)
    results = {}
    for build, label in zip(("pull-request", "published"), outcomes, strict=False):
        _write(directory / f"{build}.log", text)
        _write(directory / f"{build}.console.log", console)
        outcome = label.removesuffix(" with a kernel warning")
        seconds = None if "did not start" in outcome else 1.0
        results[build] = {"outcome": outcome, "exit_code": EXIT_CODES.get(outcome), "seconds": seconds}
        if "kernel warning" in label:
            results[build]["kernel_warning"] = True
    if results:
        _write(directory / "result.json", {**request, "results": results})
    return directory


def _ended(candidate: str, published: str, *, failed_since: bool = False) -> dict[str, Any]:
    """Describe how a repeated test ended in the last run that found out something."""
    return {"pull-request": candidate, "published": published, "failed_since": failed_since}


def _pull(artifacts: Path, title: str = "fix(foo): bar") -> None:
    """Describe the pull request the way GitHub's API does."""
    details = {"number": 7, "title": title, "head": {"sha": SHA}, "base": {"repo": {"full_name": "owner/fork"}}}
    _write(artifacts / "pull-request/pull-request.json", details)


@pytest.fixture
def artifacts(tmp_path: Path) -> Path:
    """Create the artifacts of a run in which everything passed."""
    _pull(tmp_path)
    _write(tmp_path / "agent.json", {"items": [AGENT]})
    for arch in report.ARCHITECTURES:
        _write(tmp_path / f"build-{arch}-{SHA}/status", "0\n")
        _write(tmp_path / f"results/vms-{arch}.json", {"usable": True, "problem": ""})
        _record(tmp_path, "upgrade", "passed", arch=arch, flag="fixed")
        _record(tmp_path, "boot", "passed", "passed", arch=arch, flag="fixed")
    return tmp_path


def _comment(artifacts: Path, **context: str) -> str:
    """Write the comment."""
    return report.comment(artifacts, replace(CONTEXT, agent_output=artifacts / "agent.json", **context))


def _row(comment: str, name: str) -> str:
    """Find a test in the table."""
    return next(line for line in comment.splitlines() if line.startswith(f"| `{name}` |"))


def test_pass_is_reported_as_such(artifacts: Path) -> None:
    """Make sure that the cases below are about what they change."""
    assert _comment(artifacts).startswith("### ✅ All 2 tests passed\n"), "nothing is wrong here"


@pytest.mark.parametrize(
    ("damage", "headline", "note"),
    [
        (
            lambda root: _write(root / f"build-aarch64-{SHA}/status", "1\n"),
            "❌ The build on aarch64 failed",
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
    ("candidate", "published", "icons"),
    [
        ("failed", "passed", "❌ ❌"),
        ("timed out", "passed", "❌ ❌"),
        ("failed", "skipped", "❌ ❌"),
        ("failed", "did not start", "❌ ❌"),
        ("stopped the VM", "failed", "❌ ❌"),
        ("kernel warning", "passed", "❌ ❌"),
        ("kernel warning", "failed", "❌ ❌"),
        ("kernel warning", "kernel warning", "⚠️ ✅"),
        ("failed with a kernel warning", "failed", "❌ ❌"),
        ("failed with a kernel warning", "failed with a kernel warning", "⚠️ ✅"),
        ("failed", "failed with a kernel warning", "⚠️ ✅"),
        ("stopped the VM with a kernel warning", "stopped the VM", "❌ ❌"),
        ("failed", "failed", "⚠️ ✅"),
        ("did not start", "did not start", "⚠️ ⚠️"),
        ("did not start with a kernel warning", "did not start with a kernel warning", "⚠️ ⚠️"),
        ("did not start with a kernel warning", "did not start", "❌ ❌"),
        ("skipped", "passed", "⚠️ ⚠️"),
        ("passed", "failed", "✅ ✅"),
    ],
)
def test_failures_are_compared_with_the_published_packages(
    artifacts: Path, candidate: str, published: str, icons: str
) -> None:
    """Blame the pull request only for new failures, but for every failure that could be new."""
    _record(artifacts, "new", candidate, published)
    comment = _comment(artifacts)
    in_the_table, in_the_headline = icons.split()
    assert f"| {in_the_table} [{candidate}, published: {published}](" in _row(comment, "new"), "both are visible"
    assert comment.startswith(f"### {in_the_headline} "), "one test decides about the headline"


def test_failed_check_without_comparison_counts(artifacts: Path) -> None:
    """Some fixed checks cannot run with the published packages."""
    _record(artifacts, "install", "failed")
    assert _comment(artifacts).startswith("### ❌ 1 of 3 tests failed\n"), "there is nothing to excuse the failure"


def test_last_run_counts_and_earlier_failures_stay_visible(artifacts: Path) -> None:
    """Show that a test needed another try, because it may be flaky or have been weakened."""
    _record(artifacts, "retried", "failed", "passed", attempt=9)
    _record(artifacts, "retried", "passed", "passed", attempt=10)
    _record(artifacts, "corrected", "failed", "failed", attempt=1, text="wrong")
    _record(artifacts, "corrected", "passed", "passed", attempt=2, text="right")
    comment = _comment(artifacts)
    assert comment.startswith("### ✅ All 4 tests passed\n"), "the last runs passed"
    assert "✅ [passed]" in _row(comment, "retried"), "the last run comes first"
    assert "earlier, same script: ❌ [failed, published: passed](" in _row(comment, "retried"), "an unchanged script"
    assert "earlier script: ⚠️ [failed, published: failed](" in _row(comment, "corrected"), "a changed script"
    assert "after a run that failed only with the pull request: `retried` (x86_64)\n" in comment, "only that one"

    _record(artifacts, "retried", "failed", "passed", attempt=11)
    assert _comment(artifacts).startswith("### ❌ 1 of 4 tests failed\n"), "a pass before does not help"


def test_run_without_a_result_hides_no_failure(artifacts: Path) -> None:
    """Count what the runs before it have shown, such as those of an agent that stopped early."""
    _record(artifacts, "new", "failed", "passed", attempt=1)
    _record(artifacts, "new", attempt=2)
    comment = _comment(artifacts)
    assert comment.startswith("### ❌ 1 of 3 tests failed\n")
    assert re.search(r"\| ❌ \[failed, published: passed\]\S+<br>later, same script: ⚠️ \[no result\]", comment)


def test_corrected_test_without_a_result_is_neither_good_nor_bad(artifacts: Path) -> None:
    """Believe the agent that the old script was wrong if its text was cleared, and repeat the new one."""
    _record(artifacts, "new", "failed", "passed", attempt=1, text="wrong")
    _record(artifacts, "new", attempt=2, text="right")
    saved = _saved(artifacts)
    assert (saved["result"], saved["complete"], _scripts(artifacts)) == ("unclear", False, {"new/x86_64.sh": "right"})
    assert _saved(artifacts, detection="warning")["result"] == "problems", "nobody knows whether it was wrong"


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
    comment = _comment(artifacts, detection=conclusion)
    assert "Agent's" not in comment, "neither its text nor what is behind its tests"
    assert comment.startswith("### ⚠️ Incomplete: 3 of 3 tests passed\n"), "nobody says what was not tested"
    assert f"- ⚠️ agent: {note}" in comment, "the reader has to know"
    assert _saved(artifacts, detection=conclusion)["stopped_early"] == (not items), "the status issue says so too"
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


def test_skipped_architecture_is_mentioned_but_does_not_count(artifacts: Path) -> None:
    """Accept a test that only applies to one architecture, but none that never ran."""
    _record(artifacts, "driver", "skipped", "skipped")
    _record(artifacts, "driver", "passed", "failed", arch="aarch64")
    comment = _comment(artifacts)
    assert comment.startswith("### ✅ All 3 tests passed\n"), "it passed where it applies"
    assert "\n- ⚠️ Skipped: `driver` (x86_64)\n" in comment, "the reader has to know"

    _record(artifacts, "nowhere", "skipped", "skipped")
    assert _comment(artifacts).startswith("### ⚠️ Incomplete: 3 of 4 tests passed\n"), "this one tested nothing"


def test_old_failure_changes_nothing_unless_the_agent_calls_it_a_problem(artifacts: Path) -> None:
    """Do not blame the pull request for old bugs, but for a fix that does not work."""
    _record(artifacts, "old", "failed", "failed")
    comment = _comment(artifacts)
    headline = "### ✅ Nothing new found: 2 of 3 tests passed, and 1 fails with the published packages too\n"
    assert comment.startswith(headline), "nobody has to do anything"
    assert "\n- ⚠️ Failed, but with the published packages too: `old` (x86_64)\n" in comment, "but it is mentioned"
    assert "#### Problems" not in comment, "there is none"
    assert _saved(artifacts)["result"] == "passed", "the status issue agrees"

    _write(artifacts / "agent.json", {"items": [AGENT | {"problems": "The fix does not work | old"}]})
    comment = _comment(artifacts)
    assert comment.startswith("### ❌ 1 of 3 tests failed\n"), "the published packages are no excuse"
    assert "#### Problems\n\n- ❌ The fix does not work (`old`)\n" in comment, "this explains why"
    assert "| ❌ [failed, published: failed](" in _row(comment, "old"), "the table must not contradict the headline"
    assert _saved(artifacts)["result"] == "problems", "the status issue agrees"


def _saved(artifacts: Path, **context: str) -> dict[str, Any]:
    """Save the results for Pull Request Status, and read them."""
    directory = artifacts / "status"
    shutil.rmtree(directory, ignore_errors=True)
    report.save(artifacts, replace(CONTEXT, agent_output=artifacts / "agent.json", **context), directory)
    return json.loads((directory / "status.json").read_text(encoding="utf-8"))


def _scripts(artifacts: Path) -> dict[str, str]:
    """Read the saved scripts by test and architecture."""
    files = artifacts.glob("status/tests/*/*")
    return {f"{path.parent.name}/{path.name}": path.read_text(encoding="utf-8") for path in files}


def _levels(saved: dict[str, Any], name: str) -> dict[str, str]:
    """Find the results of a test."""
    test = next(test for test in saved["tests"] if test["name"] == name)
    return {arch: result["level"] for arch, result in test["results"].items()}


def test_saved_results_match_the_report(artifacts: Path) -> None:
    """Give the status issue the same results, and what it takes to repeat the tests."""
    problems = "- It `crashes` | new, unknown | https://example.org/1\nNothing shows this | unknown |\nNeither this"
    _write(artifacts / "agent.json", {"items": [AGENT | {"problems": problems}]})
    _record(artifacts, "new", "failed", "failed", attempt=1, text="first")
    _record(artifacts, "new", "failed", "passed", attempt=2, text="second", reason="Why")
    saved = _saved(artifacts, report="https://example.org/comment", credits="350.4 19.2")
    assert (saved["result"], saved["complete"], saved["headline"]) == ("problems", True, "1 of 3 tests failed")
    assert saved["problems"] == [{"title": "It `crashes`", "url": "https://example.org/1", "tests": ["new"]}]
    assert (saved["report"], saved["credits"]) == ("https://example.org/comment", 370), "what the workflow passes on"
    assert [test["name"] for test in saved["tests"]] == ["build", "upgrade", "boot", "new"], "the order of a repeat"
    assert _levels(saved, "build") == {"x86_64": "passed", "aarch64": "passed"}
    assert saved["tests"][-1] == {
        "name": "new",
        "fixed": False,
        "origin": "new",
        "reason": "Why",
        "minutes": 10,
        "fresh": False,
        "reboot": False,
        "results": {
            "x86_64": {
                "pull-request": "failed",
                "published": "passed",
                "level": "failed",
                "log": f"{LOGS}#x86_64-new-2",
                "script": version((artifacts / "status/tests/new/x86_64.sh").read_bytes()),
                "repeated": False,
            }
        },
    }
    assert _scripts(artifacts) == {"new/x86_64.sh": "second"}, "the last version, and no fixed checks"
    assert not saved["held_back"]
    assert _saved(artifacts)["started"] == saved["started"], "that tells whether the tests ran again"
    assert _saved(artifacts, detection="warning")["held_back"]


@pytest.mark.parametrize(
    ("published_before", "result", "note"),
    [
        ("failed", "problems", "- ❌ Failed with both builds, although an earlier commit had fixed it: `known`"),
        ("passed", "unclear", "- ⚠️ Failed with both builds, like tests that passed before, so something else may be"),
    ],
)
def test_what_passed_before_is_no_old_bug(artifacts: Path, published_before: str, result: str, note: str) -> None:
    """Never approve a commit that breaks what an earlier one had fixed, or a run without a network."""
    _record(artifacts, "known", "failed", "failed", flag="repeated", before=_ended("passed", published_before))
    comment = _comment(artifacts, mode="repeat")
    assert note in comment
    assert "failed, published: failed, but passed before" in _row(comment, "known")
    assert _saved(artifacts, mode="repeat")["result"] == result
    _record(artifacts, "known", "failed", "failed", attempt=2)
    assert _saved(artifacts)["result"] == result, "the agent only ran it once more"


@pytest.mark.parametrize(
    ("published_before", "levels"), [("failed", ["failed"] * 2), ("passed", ["unknown", "failed"])]
)
def test_fixed_check_is_compared_with_the_last_run(artifacts: Path, published_before: str, levels: list[str]) -> None:
    """Notice that the pull request has lost its own fix, and take no accident for an old bug."""
    _record(artifacts, "boot", "failed", "failed", flag="fixed", before=_ended("passed", published_before))
    alone = {"pull-request": "passed", "published": None, "failed_since": False}
    _record(artifacts, "upgrade", "failed", flag="fixed", before=alone)
    saved = _saved(artifacts, mode="repeat")
    assert [_levels(saved, name)["x86_64"] for name in ("boot", "upgrade")] == levels, "nothing excuses the upgrade"


@pytest.mark.parametrize(
    ("before", "now", "level", "level_in_an_outage"),
    [
        # Each with the pull request and with the published packages.
        (("passed", "failed"), ("failed", "failed"), "failed", "unknown"),
        (("passed", "failed"), ("timed out", "failed"), "failed", "unknown"),
        (("passed", "failed"), ("passed", "failed"), "passed", "passed"),
        (("passed", "passed"), ("failed", "passed"), "failed", "failed"),
        (("failed", "passed"), ("failed", "passed"), "failed", "failed"),
        (("failed", "passed"), ("failed", "failed"), "known", "unknown"),
        (("failed", "failed"), ("failed", "failed"), "known", "unknown"),
        (("failed", "failed"), ("passed", "passed"), "passed", "passed"),
        # An outage does not crash the system.
        (("failed", "failed"), ("stopped the VM", "failed"), "failed", "failed"),
        (("passed", "passed"), ("failed with a kernel warning", "failed"), "failed", "failed"),
    ],
)
def test_outage_blames_nothing(
    artifacts: Path, before: tuple[str, str], now: tuple[str, str], level: str, level_in_an_outage: str
) -> None:
    """Judge nothing that fails with both builds while tests fail that have always passed with both."""
    for arch in report.ARCHITECTURES:
        _record(artifacts, "test", *now, arch=arch, flag="repeated", before=_ended(*before))
    _record(artifacts, "other", "failed", "timed out", flag="repeated", before=_ended("passed", "passed"))
    _record(artifacts, "new", "failed", "failed")
    tests = {test["name"]: test["results"] for test in _saved(artifacts)["tests"]}
    levels = {name: {arch: result["level"] for arch, result in results.items()} for name, results in tests.items()}
    assert levels["test"] == {"x86_64": level_in_an_outage, "aarch64": level}
    assert (levels["other"], levels["new"]) == ({"x86_64": "unknown"}, {"x86_64": "known"}), "the agent ran it later"


def test_outage_does_not_drop_what_the_agent_explains(artifacts: Path) -> None:
    """Count a fix that no longer works although the download of another test is gone."""
    _record(artifacts, "fix", "failed", "failed", flag="repeated", before=_ended("passed", "failed"))
    _record(artifacts, "download", "failed", "failed", flag="repeated", before=_ended("passed", "passed"))
    assert _saved(artifacts)["result"] == "unclear"
    _write(artifacts / "agent.json", {"items": [AGENT | {"problems": "The fix does not work any more | fix"}]})
    saved = _saved(artifacts)
    assert ([problem["tests"] for problem in saved["problems"]], saved["result"]) == ([["fix"]], "problems")
    assert "| ❌ [failed, published: failed, but passed before](" in _row(_comment(artifacts), "fix")


def test_test_that_never_passes_again_becomes_an_old_bug(artifacts: Path) -> None:
    """Do not call every report incomplete because of a test whose download is gone."""
    before = _ended("passed", "passed", failed_since=True)
    _record(artifacts, "known", "failed", "failed", flag="repeated", before=before)
    _record(artifacts, "fix", "failed", "failed", flag="repeated", before=_ended("passed", "failed"))
    comment = _comment(artifacts, mode="repeat")
    assert "- ⚠️ Failed, but with the published packages too: `known` (x86_64)" in comment
    assert "- ❌ Failed with both builds, although an earlier commit had fixed it: `fix` (x86_64)" in comment


def test_agent_that_nobody_checked_hides_nothing(artifacts: Path) -> None:
    """Keep what the repeated tests have shown, whatever the agent did with them after that."""
    for attempt in (1, 2):
        before = _ended("passed", "passed")
        _record(artifacts, "known", "failed", "passed", attempt=attempt, flag="repeated", before=before)
    _record(artifacts, "known", "passed", "passed", attempt=3, text="weaker")
    assert _saved(artifacts)["result"] == "passed"
    saved = _saved(artifacts, detection="warning")
    assert (saved["result"], saved["tests"][-1]["origin"]) == ("problems", "repeated")


def test_failure_of_a_test_that_nobody_checked_is_kept(artifacts: Path) -> None:
    """Do not lose it because the version of the earlier runs has passed."""
    _record(artifacts, "known", "passed", "passed", flag="repeated")
    _record(artifacts, "known", "failed", "passed", attempt=2, text="stricter")
    comment = _comment(artifacts, detection="warning")
    assert comment.startswith("### ❌ 1 of 4 tests failed\n")
    assert "| ✅ [passed](" in _row(comment, "known"), "that did not change"
    assert re.search(r"❌ \[failed, published: passed\]\S+ \| not run \| held back", _row(comment, "known-changed"))
    tests = {test["name"]: test["origin"] for test in _saved(artifacts, detection="warning")["tests"]}
    assert (tests["known"], tests["known-changed"]) == ("repeated", "new"), "the first one has been checked"
    _record(artifacts, "known", "timed out", "passed", attempt=1, flag="repeated")
    assert "known-changed" not in _comment(artifacts, detection="warning"), "one failure counts once"


def test_unchanged_test_of_an_agent_that_nobody_checked_is_the_same_test(artifacts: Path) -> None:
    """Show that it depends on chance, but add no problem that later repeats could not settle."""
    _record(artifacts, "known", "passed", "passed", flag="repeated")
    _record(artifacts, "known", "failed", "passed", attempt=2, text="stricter")
    _record(artifacts, "known", "failed", "passed", attempt=3)
    comment = _comment(artifacts, detection="warning")
    assert comment.startswith("### ⚠️ Incomplete: 3 of 3 tests passed\n")
    assert "after a run that failed only with the pull request: `known` (x86_64)\n" in comment
    assert re.search(r"✅ \[passed\]\S+<br>later, same script: ❌ \[failed, published: passed\]", comment)
    test = _saved(artifacts, detection="warning")["tests"][-1]
    assert (test["name"], test["origin"]) == ("known", "repeated")
    assert test["results"]["x86_64"]["unstable"]["level"] == "failed"
    _record(artifacts, "known", "did not start", "did not start", flag="repeated")
    assert "❌ [failed, published: passed](" in _row(_comment(artifacts, detection="warning"), "known-changed")


def test_failed_build_can_be_explained(artifacts: Path) -> None:
    """Keep what an agent found out about it, and notice if it still fails."""
    _write(artifacts / f"build-aarch64-{SHA}/status", "1\n")
    _write(artifacts / "agent.json", {"items": [AGENT | {"problems": "It needs a newer compiler | build"}]})
    assert _saved(artifacts)["problems"] == [{"title": "It needs a newer compiler", "url": "", "tests": ["build"]}]
    _earlier(artifacts, "build")
    assert "- ❌ Still there: It needs a newer compiler (`build`)" in _comment(artifacts)


def test_link_to_a_comment_works(artifacts: Path) -> None:
    """Undo what gh-aw does to a part of the address, which looks like a reference to it."""
    path = "github.com/christopherco/CBL-Mariner"
    findings = f"The [second report](https://{path}/``issues/55#issuecomment``-8121131086) explains `it`."
    _write(artifacts / "agent.json", {"items": [AGENT | {"findings": findings}]})
    link = f"[second report](https://redirect.{path}/issues/55#issuecomment-8121131086)"
    assert f"> The {link} explains `it`.\n" in _comment(artifacts)


def test_address_of_a_problem_names_no_test(artifacts: Path) -> None:
    """Do not tie an old bug to a problem only because a link contains its name."""
    address = "https://github.com/containers/podman/issues/1"
    _write(artifacts / "agent.json", {"items": [AGENT | {"problems": f"It crashes | new | {address}"}]})
    _record(artifacts, "new", "failed", "passed")
    _record(artifacts, "containers", "failed", "failed")
    assert _saved(artifacts)["problems"] == [{"title": "It crashes", "url": address, "tests": ["new"]}]


def _earlier(artifacts: Path, *names: str, **changes: object) -> None:
    """Add an earlier run in which some tests failed, the way Pull Request Status keeps it."""
    results = {"x86_64": {"pull-request": "failed", "level": "failed", "log": ""}}
    record = {
        "workflow": "tests",
        "mode": "agent",
        "held_back": False,
        "repository": "owner/fork",
        "number": 7,
        "run": 0,
        "attempt": 1,
        "commit": "another one",
        "started": "2026-01-01T00:00:00Z",
        "finished": "2026-01-01T00:00:00Z",
        "headline": "Some tests failed",
        "report": "https://example.org/report",
        "problems": [{"title": f"Title of {name}", "url": "", "tests": [name]} for name in names],
        "tests": [{"name": name, "origin": "new", "reason": "", "results": results} for name in names],
    }
    _write(artifacts / "pull-request/earlier/runs/1-1.json", record | changes)


@pytest.mark.parametrize("is_saved", [True, False])
def test_agent_can_only_change_a_test_that_was_saved(artifacts: Path, *, is_saved: bool) -> None:
    """Otherwise, nobody would check whether another agent uses the name for something else."""
    _earlier(artifacts, "lost", held_back=True)
    if is_saved:
        _write(artifacts / "pull-request/earlier/tests/lost/test.json", {})
    _record(artifacts, "lost", "passed", "passed")
    assert _saved(artifacts)["tests"][-1]["origin"] == ("changed" if is_saved else "new")


def test_only_what_the_agent_wrote_is_saved(artifacts: Path) -> None:
    """Tell a corrected test from another one of the same name, and let no old script replace a newer one."""
    _earlier(artifacts, "old", "corrected", "again")
    _record(artifacts, "old", "passed", "passed", text="old", flag="repeated")
    _record(artifacts, "again", "failed", "passed", text="old", flag="repeated")
    _record(artifacts, "again", "failed", "passed", attempt=2, text="old")
    _record(artifacts, "corrected", "failed", "failed", attempt=1, text="old", flag="repeated")
    _record(artifacts, "corrected", "passed", "passed", attempt=2, text="corrected")
    _record(artifacts, "corrected", "passed", "passed", arch="aarch64", text="old", flag="repeated")
    _record(artifacts, "new", "passed", "passed", text="new")
    _record(artifacts, "new", "passed", "passed", arch="aarch64", text="other")
    origins = {test["name"]: test["origin"] for test in _saved(artifacts)["tests"]}
    fixed = dict.fromkeys(("build", "upgrade", "boot"), "fixed")
    assert origins == fixed | {"old": "repeated", "corrected": "changed", "again": "repeated", "new": "new"}
    assert _scripts(artifacts) == {
        "corrected/x86_64.sh": "corrected",
        "new/x86_64.sh": "new",
        "new/aarch64.sh": "other",
    }


def test_tests_are_saved_as_the_agent_ran_them(artifacts: Path) -> None:
    """Repeat a corrected test after those that ran before its last version, and only reset where the agent did."""
    before = {"fresh": True, "repeated": True}
    directory = _record(artifacts, "prepare", "passed", "passed")
    _write(directory / "request.json", json.loads((directory / "request.json").read_text(encoding="utf-8")) | before)
    _record(artifacts, "one", "failed", "failed", text="wrong")
    _record(artifacts, "two", "passed", "passed", flag="fresh")
    _record(artifacts, "one", "passed", "passed", attempt=2)
    _record(artifacts, "prepare", "passed", "passed", attempt=2, text="corrected")
    chosen = [(test["name"], test["fresh"]) for test in _saved(artifacts)["tests"] if not test["fixed"]]
    assert chosen == [("two", True), ("one", False), ("prepare", False)], "the reset of the old version is known"


def test_contradicting_results_are_saved(artifacts: Path) -> None:
    """Keep a sign of a race, but none of a test that was corrected or that never ran, or of an older race."""
    _record(artifacts, "race", "failed", "passed", attempt=1)
    _record(artifacts, "race", "passed", "passed", attempt=2)
    _record(artifacts, "corrected", "failed", "failed", attempt=1, text="first")
    _record(artifacts, "corrected", "passed", "passed", attempt=2)
    _record(artifacts, "lost", attempt=1)
    _record(artifacts, "lost", "passed", "passed", attempt=2)
    _record(artifacts, "published", "passed", "failed", attempt=1)
    _record(artifacts, "published", "passed", "passed", attempt=2)
    results = {test["name"]: test["results"]["x86_64"] for test in _saved(artifacts)["tests"]}
    assert {name for name, result in results.items() if "unstable" in result} == {"race"}
    assert results["race"]["level"] == "passed", "the last one counts"
    assert results["race"]["unstable"] == {
        "pull-request": "failed",
        "published": "passed",
        "level": "failed",
        "log": f"{LOGS}#x86_64-race-1",
        "script": version(b"text"),
    }


@pytest.mark.parametrize(("status", "level"), [("1\n", "failed"), (None, "unknown")])
def test_broken_build_is_saved_as_such(artifacts: Path, status: str | None, level: str) -> None:
    """Let the status issue show a failed build, and never take a missing result for a pass."""
    file = artifacts / f"build-aarch64-{SHA}/status"
    file.unlink() if status is None else _write(file, status)
    saved = _saved(artifacts)
    assert _levels(saved, "build") == {"x86_64": "passed", "aarch64": level}
    assert (saved["complete"], saved["untested"]) == (False, ["aarch64"])


def test_failure_does_not_hide_a_missing_result(artifacts: Path) -> None:
    """Do not call a run complete if a test gave no result on one architecture."""
    _record(artifacts, "new", "failed", "passed")
    assert _saved(artifacts)["complete"]
    _record(artifacts, "new", arch="aarch64")
    saved = _saved(artifacts)
    assert (saved["result"], saved["complete"]) == ("problems", False)


@pytest.mark.parametrize(
    ("items", "conclusion"), [([AGENT | {"problems": "Agent's title | new"}], "warning"), ([], "")]
)
def test_nothing_from_the_agent_is_saved_unless_its_text_was_cleared(
    artifacts: Path, items: list[dict[str, str]], conclusion: str
) -> None:
    """Keep what is held back out of the status issue and of later runs, except for what earlier runs cleared."""
    _write(artifacts / "agent.json", {"items": items})
    _record(artifacts, "old", "passed", "passed", reason="Cleared", text="cleared", flag="repeated")
    _record(artifacts, "new", "failed", "passed", reason="Agent's reason", text="Agent's script")
    saved = _saved(artifacts, detection=conclusion)
    assert "Agent's" not in json.dumps(saved), "neither titles nor reasons"
    assert not _scripts(artifacts), "nor scripts"
    assert "| Cleared |" in _row(_comment(artifacts, detection=conclusion), "old"), "the report agrees"


def test_repeat_needs_no_text_from_an_agent(artifacts: Path) -> None:
    """Say that no AI took part, and report the tests completely."""
    (artifacts / "agent.json").unlink()
    _record(artifacts, "old", "passed", "passed", reason="Reason", flag="repeated")
    comment = _comment(artifacts, mode="repeat")
    assert comment.startswith("### ✅ All 3 tests passed\n"), "nothing is missing"
    assert "No AI took part in this run." in comment.split("\n| Test |")[0], "not only in the small print"
    assert "| Reason |" in _row(comment, "old"), "an earlier run has published this"
    assert "#### Not tested\n\nWhat the tests of the earlier runs do not cover" in comment, "a repeat finds nothing new"


def test_problems_are_compared_with_earlier_runs(artifacts: Path) -> None:
    """Show at the top what a new commit has fixed and what it has broken."""
    _earlier(artifacts, "fixed", "still", "lost", "published")
    for name, *outcomes in (
        ("fixed", "passed", "passed"),
        ("still", "failed", "passed"),
        ("lost",),
        ("published", "failed", "failed"),
        ("new", "failed", "passed"),
        ("old", "failed", "failed"),
    ):
        _record(artifacts, name, *outcomes, flag="repeated")
    comment = _comment(artifacts, mode="repeat")
    compared = comment.split("\n| Test |")[0].split("#### Compared with the earlier runs\n\n")[1]
    assert compared.splitlines() == [
        "- ❌ Still there: Title of still (`still`)",
        "- ⚠️ Not tested again: Title of lost (`lost`)",
        "- ❌ Still there: Title of published (`published`)",
        "- ❌ New: `new` fails",
        "- ✅ Fixed: Title of fixed (`fixed`)",
    ]


def test_problems_of_earlier_runs_are_not_denied(artifacts: Path) -> None:
    """Tell what happened with an open one, and claim no more than that none is open."""
    _earlier(artifacts, "known", held_back=True, problems=[])
    _record(artifacts, "known", "failed", "failed")
    assert "- ⚠️ The pull request is not to blame: `known` fails\n" in _comment(artifacts)
    _earlier(artifacts, "known", problems=[])
    runs = artifacts / "pull-request/earlier/runs"
    (runs / "1-1.json").rename(runs / "0-1.json")
    fixed = {"x86_64": {"pull-request": "passed", "level": "passed", "log": ""}}
    test = {"name": "known", "origin": "repeated", "reason": "", "results": fixed}
    _earlier(artifacts, started="2026-01-02T00:00:00Z", tests=[test])
    _record(artifacts, "known", "passed", "passed", attempt=2)
    assert "#### Compared with the earlier runs\n\n- ✅ No problem is open.\n" in _comment(artifacts)


def test_fixed_problem_can_leave_an_old_failure(artifacts: Path) -> None:
    """Do not say that the pull request was not to blame."""
    _earlier(artifacts, "crash")
    _record(artifacts, "crash", "passed", "passed", flag="repeated")
    _record(artifacts, "crash", "failed", "failed", arch="aarch64", flag="repeated")
    assert "- ✅ Fixed: Title of crash (`crash`)" in _comment(artifacts, mode="repeat")
    known = report.overview(artifacts, replace(CONTEXT, logs="", mode="repeat"))
    assert "## Fixed since the earlier runs\n\n- Title of crash | crash\n" in known
    assert "## Old bugs" not in known, "the table shows what is left"


def test_open_problem_on_one_architecture_is_no_problem_on_the_other(artifacts: Path) -> None:
    """Mark only the one that the pull request is to blame for, and still count the test as failed."""
    _earlier(artifacts, "crash")
    _record(artifacts, "crash", "failed", "failed", flag="repeated")
    _record(artifacts, "crash", "failed", "failed", arch="aarch64", flag="repeated")
    comment = _comment(artifacts, mode="repeat")
    assert comment.startswith("### ❌ 1 of 3 tests failed\n")
    assert [cell[:1] for cell in _row(comment, "crash").split(" | ")[1:3]] == ["❌", "⚠️"[:1]]
    assert "- ❌ Failed: `crash` (x86_64)\n" in comment
    assert "- ⚠️ Failed, but with the published packages too: `crash` (aarch64)\n" in comment


def test_report_says_which_pull_requests_it_is_about(artifacts: Path) -> None:
    """Tell apart two with the same number, and copied results from those of this one."""
    _earlier(artifacts, "old")
    comment = _comment(artifacts)
    commit = f"Commit [`{SHA[:10]}`](https://redirect.github.com/owner/fork/commit/{SHA})"
    assert f"{commit} of [pull request 7](https://redirect.github.com/owner/fork/pull/7) of owner/fork, " in comment
    assert "The first of the earlier runs" not in comment, "it was about the same one"
    assert _saved(artifacts)["repository"] == "owner/fork"
    _earlier(artifacts, "old", repository="up/stream", number=7)
    source = "[pull request 7](https://redirect.github.com/up/stream/pull/7) of up/stream"
    assert f" The first of the earlier runs tested {source}." in _comment(artifacts)


def test_first_test_is_not_compared_with_a_compatibility_check(artifacts: Path) -> None:
    """Call nothing new if nobody has tested the pull request before."""
    _earlier(artifacts, workflow="compatibility", mode="script")
    _record(artifacts, "new", "failed", "passed")
    comment = _comment(artifacts)
    assert "\n- ❌ `new` fails\n" in comment
    assert "earlier runs" not in comment


def test_agent_that_nobody_checked_fixes_nothing(artifacts: Path) -> None:
    """Something in the pull request could have made it weaken a test that failed."""
    _earlier(artifacts, "known")
    _record(artifacts, "known", "passed", "passed")
    assert "- ✅ Fixed: Title of known (`known`)" in _comment(artifacts)
    comment = _comment(artifacts, detection="warning")
    assert "- ⚠️ Not tested again: Title of known (`known`)" in comment
    assert "Fixed: " not in comment


def test_failure_of_an_unfinished_agent_is_accounted_for(artifacts: Path) -> None:
    """Say what became of it, because nobody can repeat its test."""
    _earlier(artifacts, "lost", held_back=True, problems=[])
    comment = _comment(artifacts)
    assert comment.startswith("### ⚠️ Incomplete: 2 of 2 tests passed\n")
    note = "- ⚠️ Not tested again, because its script was held back: `lost` fails\n"
    assert note in comment
    runs = artifacts / "pull-request/earlier/runs"
    (runs / "1-1.json").rename(runs / "0-1.json")
    _earlier(artifacts, started="2026-01-02T00:00:00Z")
    assert note in _comment(artifacts), "until a person or an agent has looked at it"


def test_report_is_no_better_than_what_earlier_runs_found(artifacts: Path) -> None:
    """Do not say that everything passed while a problem is open that this run could not test."""
    _earlier(artifacts, "lost")
    comment = _comment(artifacts, mode="repeat")
    assert comment.startswith("### ❌ 2 of 2 tests passed, but an earlier problem is still open\n")
    saved = _saved(artifacts, mode="repeat")
    assert (saved["result"], saved["earlier"]) == ("problems", [0]), "and it says what it knew"
    shutil.rmtree(artifacts / "results")
    comment = _comment(artifacts, mode="repeat")
    assert comment.startswith("### ❌ Nothing was tested, but an earlier problem is still open\n")


def test_agent_learns_what_is_known_before_it_starts(artifacts: Path) -> None:
    """Tell apart what is explained, what still needs an explanation, and what the pull request did not cause."""
    names = ("described", "repaired")
    problems = [{"title": f"It is *{name}*", "url": "https://example.org/1", "tests": [name]} for name in names]
    _earlier(artifacts, *names, problems=problems)
    for name, *outcomes in (
        ("described", "failed", "passed"),
        ("repaired", "passed", "passed"),
        ("new", "failed", "passed"),
        ("old", "failed", "failed"),
    ):
        _record(artifacts, name, *outcomes, flag="repeated")
    _write(artifacts / f"build-aarch64-{SHA}/status", "1\n")
    lines = report.overview(artifacts, replace(CONTEXT, logs="", mode="repeat")).splitlines()
    assert [line for line in lines if line.startswith(("#", "- ", "❌"))] == [
        f"# Commit {SHA} before you start",
        "## Earlier runs",
        "- 2026-01-01, tests of owner/fork#7, commit another one: Some tests failed | https://example.org/report",
        "❌ aarch64: The build failed.",
        "## Open problems of the pull request",
        "- It is *described* | described | https://example.org/1",
        "- `build` fails | build | nobody has explained it yet",
        "- `new` fails | new | nobody has explained it yet",
        "## Fixed since the earlier runs",
        "- It is *repaired* | repaired | https://example.org/1",
        "## Old bugs, which the published packages have too",
        "- `old` fails | old",
        "## Tests so far",
    ], "titles as they are, because the agent has to use them again"
    assert "| `described` | ❌ failed, published: passed | not run | Why |" in lines, "what ran, without links"


@pytest.mark.parametrize("another_has_finished", [False, True])
def test_agent_learns_what_nobody_could_repeat(artifacts: Path, *, another_has_finished: bool) -> None:
    """Name a failure whose script was not saved until a test of that name settles it."""
    _earlier(artifacts, "lost", held_back=True, problems=[])
    if another_has_finished:
        runs = artifacts / "pull-request/earlier/runs"
        (runs / "1-1.json").rename(runs / "0-1.json")
        _earlier(artifacts, started="2026-01-02T00:00:00Z")

    def overview() -> str:
        return report.overview(artifacts, replace(CONTEXT, logs="", mode="repeat"))

    heading = "## Failures that nobody could repeat, because their scripts were not saved"
    assert f"\n\n{heading}\n\n- `lost` fails | lost | x86_64\n\n" in overview()
    assert "Open problems" not in overview(), "it is in one list only"
    _record(artifacts, "lost", "failed", "passed", flag="repeated")
    assert heading not in overview(), "now there is a script"


def test_report_does_without_the_page_if_that_was_not_uploaded(artifacts: Path) -> None:
    """Lose only the links, not the report."""
    _record(artifacts, "new", "passed", "passed")
    comment = _comment(artifacts, detection="warning", logs="")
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
