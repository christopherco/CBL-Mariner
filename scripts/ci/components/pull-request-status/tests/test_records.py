# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that only sound results get through, and that the compatibility check is not misread."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
import records
from samples import HEAD, both, make_record, make_test

if TYPE_CHECKING:
    from samples import FakeGitHub

COMPATIBILITY = ".github/workflows/check-compatibility.lock.yml"


def _run(path: str = ".github/workflows/test-upstream-pull-request.lock.yml", **changes: object) -> dict[str, Any]:
    """Describe a run like GitHub."""
    page, title = "https://github.com/owner/fork/actions/runs/3", "Test microsoft/azurelinux#7"
    return {"id": 3, "run_attempt": 1, "path": path, "html_url": page, "display_title": title, **changes}


@pytest.mark.parametrize(
    ("title", "about"),
    [
        ("Test microsoft/azurelinux#21386", ("microsoft/azurelinux", 21386)),
        ("Repeat the tests of Microsoft/AzureLinux#7", ("microsoft/azurelinux", 7)),
        ("Repeat the tests of owner/fork#9", ("owner/fork", 9)),
        ("Test https://github.com/owner/fork/pull/9#microsoft/azurelinux#7", ("owner/fork", 9)),
        ("Compatibility: 21386", ("microsoft/azurelinux", 21386)),
        ("Compatibility: #21386 ", ("microsoft/azurelinux", 21386)),
        ("Compatibility: https://github.com/owner/fork/pull/9/files", ("owner/fork", 9)),
        ("Compatibility: https://github.com/someone/else/pull/9", None),
        ("Compatibility: 20309,20157,21163", None),
        ("Compatibility: wget2 2.3.0", None),
    ],
)
@pytest.mark.usefixtures("fake")
def test_title_tells_the_pull_request(title: str, about: tuple[str, int] | None) -> None:
    """Show a running test on the right issue, whatever somebody has typed."""
    assert records.subject({"display_title": title}) == about


def test_results_and_scripts_are_read(fake: FakeGitHub) -> None:
    """Take what report.py wrote, except for what nobody knows."""
    record = make_record(3, tests=[make_test("new", "failed", "unknown"), make_test("other", "passed")])
    files = {
        "status.json": json.dumps(record | {"later": 1}),
        "tests/new/x86_64.sh": "echo",
        "tests/new/riscv64.sh": "x",
        "tests/stray/x86_64.sh": "x",
    }
    fake.add_artifact(3, "status", files)
    assert records.read(_run()) == (record, {"new": {"x86_64": b"echo"}})
    fake.add_artifact(3, "status", {"status.json": files["status.json"], "tests/new/script.sh": "echo"})
    assert records.read(_run()) == (record, {"new": both(b"echo")}), "from the first version"


@pytest.mark.parametrize(
    "damage",
    [
        {"tests": [make_test("../../other", "passed")]},
        {"tests": [make_test("new", "fine")]},
        {"tests": [make_test("new", results={"x86_64": None})]},
        {"report": "javascript:alert(1)"},
        {"problems": [{"title": "x", "url": "https://example.org/ [x](y)", "tests": []}]},
        {"commit": "main"},
        {"finished": "yesterday"},
        {"finished": "2026-02-30T00:00:00Z"},
        {"number": "7"},
        {"number": 8},
        {"complete": None},
        {"run": 4},
        {"repository": "someone/else"},
        # Only the other workflow repeats tests.
        {"mode": "repeat"},
    ],
)
def test_malformed_results_are_refused(fake: FakeGitHub, damage: dict[str, Any]) -> None:
    """Keep everything out of the data that could reach other files or break the text."""
    fake.add_artifact(3, "status", {"status.json": json.dumps(make_record(3) | damage)})
    with pytest.raises(records.MalformedError, match=r"unexpected form|another|^ValueError$"):
        records.read(_run())


def test_only_text_that_a_file_can_hold_gets_through(fake: FakeGitHub) -> None:
    """Replace halves of characters, which JSON and the output of an agent can contain."""
    record = make_record(3, headline="1 \ud83d", report="https://example.org/\ud83d")
    fake.add_artifact(3, "status", {"status.json": json.dumps(record)})
    answer = records.read(_run())
    assert answer, "there is a result"
    assert (answer[0]["headline"], answer[0]["report"]) == ("1 ?", "https://example.org/?")


@pytest.mark.parametrize(
    ("verdict", "unfinished", "result", "complete"),
    [
        ("PASS", [], "passed", True),
        ("REVIEW", [], "unclear", True),
        ("INCONCLUSIVE", [], "unclear", False),
        ("FAIL", [], "problems", True),
        ("FAIL", ["No debug information"], "problems", False),
    ],
)
def test_compatibility_is_converted(
    fake: FakeGitHub, verdict: str, unfinished: list[str], result: str, *, complete: bool
) -> None:
    """Never let an unfinished check look like an all-clear, and count only what is proven."""
    pull = {"repository": "microsoft/azurelinux", "number": 7, "head": HEAD}
    found = {
        "pull_request": pull,
        "checked_at": "2026-01-01T02:00:00+01:00",
        "result": verdict,
        "reason": "Because.",
        "findings": [{"level": "fail", "title": "`lib.so` is gone"}, {"level": "review", "title": "2 macros are gone"}],
        "checks": {"libraries": {"x86_64": {"unfinished": unfinished}}},
    }
    fake.add_artifact(3, "result", {"result.json": json.dumps(found)})
    answer = records.read(_run(COMPATIBILITY))
    assert answer, "there is a result"
    record = answer[0]
    assert (record["result"], record["complete"], record["headline"]) == (result, complete, f"{verdict}: Because.")
    assert [entry["title"] for entry in record["problems"]] == ["`lib.so` is gone"]
    assert [entry["title"] for entry in record["review"]] == ["2 macros are gone"]
    assert record["finished"] == "2026-01-01T01:00:00Z", "in UTC, to be in order with the others"
    with pytest.raises(records.MalformedError, match="another pull request"):
        records.read(_run(COMPATIBILITY, display_title="Compatibility: 8"))
    fake.add_artifact(3, "result", {"result.json": json.dumps(found | {"checked_at": "##[add-mask]x"})})
    with pytest.raises(records.MalformedError, match=r"^ValueError$"):
        # Its message would end up in the log.
        records.read(_run(COMPATIBILITY))


def test_run_without_results_is_no_error(fake: FakeGitHub) -> None:
    """The compatibility check rejects some input, and a test can fail before it reports anything."""
    assert fake.issues == []
    assert records.read(_run()) is None
    assert records.read(_run(COMPATIBILITY)) is None
    with pytest.raises(records.MalformedError, match="no results that count"):
        records.read(_run(".github/workflows/other.yml"))
