# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that a summary never makes a run look better than it was."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import summary

BOTH = ("x86_64", "aarch64")
MAX_SIZE = 100_000


@pytest.fixture(autouse=True)
def _directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Work in an empty directory."""
    monkeypatch.chdir(tmp_path)


def _write(path: str, content: object) -> None:
    """Write a file that a job leaves."""
    Path("results", path).parent.mkdir(parents=True, exist_ok=True)
    Path("results", path).write_text(json.dumps(content), encoding="utf-8")


def _summarize(
    monkeypatch: pytest.MonkeyPatch, tasks: list[dict[str, Any]], problem: str = ""
) -> tuple[dict, str, str]:
    """Return the summary, the page of the run and why the run fails, if it does."""
    Path("output").write_text("", encoding="utf-8")
    environment = {
        "COMMIT": "tested",
        "COMPARE_WITH": "",
        "PROBLEM": problem,
        "TASKS": json.dumps(tasks) if tasks else "",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "owner/fork",
        "GITHUB_RUN_ID": "1",
        "GITHUB_STEP_SUMMARY": "page",
        "GITHUB_OUTPUT": "output",
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    assert summary.main() == 0, "the workflow makes the run fail afterwards"
    text = Path("summary.json").read_text(encoding="utf-8")
    assert len(text) < MAX_SIZE, "short enough"
    return json.loads(text), Path("page").read_text(encoding="utf-8"), Path("output").read_text(encoding="utf-8")


def _replay(
    result: str, unfinished: str = "", absent: str = "", expected: str = "", aarch64: str = ""
) -> list[dict[str, Any]]:
    """Leave the results of a replay, maybe with another one on aarch64. Return its jobs."""
    results = {"x86_64": result, "aarch64": aarch64 or result}
    rows = {arch: {"result": results[arch], "unfinished": [unfinished] if unfinished else []} for arch in BOTH}
    checks = {"libraries": rows, "metadata": {arch: {"result": "PASS", "unfinished": []} for arch in BOTH}}
    Path("verdict.json").write_text(
        json.dumps({"result": result, "reason": "", "findings": [], "existing": [], "listed": [], "checks": checks}),
        encoding="utf-8",
    )
    tasks = []
    for arch in BOTH:
        status = {"problem": "not there" if arch == absent else "", "absent": arch == absent, "seconds": 60}
        _write(f"replays/a-1-1.azl4.src.rpm/comparison-{arch}/status.json", status)
        _write(f"tasks/{arch}.json", {"seconds": 60})
        task = {"id": arch, "part": "replays", "arch": arch, "sources": ["a-1-1.azl4.src.rpm"]}
        tasks.append(task | ({"expected": {"a-1-1.azl4.src.rpm": expected}} if expected else {}))
    return tasks


@pytest.fixture(autouse=True)
def _verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take the verdict from a file, because the tested code is not here."""
    monkeypatch.setattr(summary, "decide", lambda *_: json.loads(Path("verdict.json").read_text(encoding="utf-8")))


@pytest.mark.parametrize("result", ["PASS", "REVIEW", "FAIL"])
def test_any_result_is_fine_if_nothing_is_expected(result: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The color of the run does not judge the update."""
    found, page, failure = _summarize(monkeypatch, _replay(result))
    assert (found["complete"], failure) == (True, ""), "green"
    assert f"**{result}**" in page, "but the page says what came out"


def test_an_unexpected_result_makes_the_run_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """The run says which replay it is and what it should be."""
    assert _summarize(monkeypatch, _replay("FAIL", expected="FAIL"))[2] == "", "as expected"
    found, page, failure = _summarize(monkeypatch, _replay("REVIEW", expected="FAIL"))
    text = "REVIEW on x86_64 and aarch64 instead of FAIL"
    assert failure == f"failure=a-1-1.azl4 is {text}.\n", "it is named"
    assert found["unexpected"] == [f"a-1-1.azl4 is {text}"], "also in the summary"
    assert f"**REVIEW**<br>**{text}**" in page, "and on the page"


def test_each_architecture_needs_the_expected_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """The combined result is right, but on one of them, the check no longer finds anything."""
    failure = _summarize(monkeypatch, _replay("FAIL", expected="FAIL", aarch64="PASS"))[2]
    assert failure == "failure=a-1-1.azl4 is PASS on aarch64 instead of FAIL.\n", "only that one is wrong"


def test_the_combined_report_needs_the_expected_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tested code could combine two right results in a wrong way."""
    tasks = _replay("FAIL", expected="FAIL")
    content = json.loads(Path("verdict.json").read_text(encoding="utf-8")) | {"result": "PASS"}
    Path("verdict.json").write_text(json.dumps(content), encoding="utf-8")
    failure = _summarize(monkeypatch, tasks)[2]
    assert failure == "failure=a-1-1.azl4 is PASS in the combined report instead of FAIL.\n", "it is named"


def test_a_known_update_has_to_exist_for_both_architectures(monkeypatch: pytest.MonkeyPatch) -> None:
    """The usual ones do."""
    failure = _summarize(monkeypatch, _replay("FAIL", expected="FAIL", absent="aarch64"))[2]
    assert "a-1-1.azl4 is not published on aarch64 instead of FAIL" in failure, "it is named"


def test_a_check_that_did_not_finish_makes_the_run_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """That applies even if the update fails anyway."""
    found, page, failure = _summarize(monkeypatch, _replay("FAIL", unfinished="It took too long."))
    assert (found["complete"], "replays" in failure) == (False, True), "red"
    assert "**did not finish**, x86_64 and aarch64: libraries: It took too long." in page, "with the reason"


def test_missing_debug_information_does_not_make_the_run_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """No other run could check that either, but it has to be visible."""
    text = "There is no debug information for the new `liba.so.1`."
    found, page, failure = _summarize(monkeypatch, _replay("INCONCLUSIVE", unfinished=text))
    assert (found["complete"], failure) == (True, ""), "green"
    assert text in page, "the page says it"


def test_an_update_for_one_architecture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Some packages do not exist for aarch64."""
    found, page, failure = _summarize(monkeypatch, _replay("PASS", absent="aarch64"))
    assert (found["complete"], failure) == (True, ""), "nothing is missing"
    assert "Not published for aarch64." in page, "the page says it"


TASKS = {
    "replays": {"arch": "x86_64", "sources": ["a-1-1.azl4.src.rpm"]},
    "headers": {"arch": "x86_64"},
    "unit": {"arch": "x86_64"},
    "metadata": {"arch": "x86_64"},
    "libraries": {"arch": "x86_64", "sources": ["a-1-1.azl4.src.rpm"]},
    "questions": {"arch": "x86_64", "question": "links"},
}


@pytest.mark.parametrize("part", summary.SUMMARIES)
def test_a_job_without_results_makes_the_run_fail(part: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """It could have been cancelled, or its runner disappeared."""
    tasks = [{"id": part, "part": part, **TASKS[part]}]
    if part == "unit":
        tasks.append(tasks[0] | {"id": "other", "arch": "aarch64"})
    found, page, failure = _summarize(monkeypatch, tasks)
    assert (found["complete"], part in failure) == (False, True), "red"
    assert "NOT COMPLETE" in page, "and the page says it"


@pytest.mark.parametrize("problem", ["", "It stopped early: Killed"])
def test_a_job_for_libraries_can_break_off_after_its_results(problem: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """All updates have results then, but nobody knows what else is missing."""
    row = {"result": "PASS", "libraries": "PASS", "unfinished": [], "failures": [], "unseen": []}
    _write("libraries/a-1-1.azl4.src.rpm/row.json", row)
    _write("tasks/libraries.json", {"problems": [problem] if problem else [], "seconds": 60})
    found, page, _ = _summarize(monkeypatch, [{"id": "libraries", "part": "libraries", **TASKS["libraries"]}])
    assert (found["complete"], problem in page) == (not problem, True), "red only if there is a problem"


@pytest.mark.parametrize(
    "content", [{"exit_code": 0, "failures": []}, {"exit_code": 1, "passed": 5, "failures": ["b"]}]
)
def test_unit_tests_have_to_run_and_pass(content: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """If pytest finds no tests, that is no success."""
    good = {"exit_code": 0, "passed": 5, "failures": []}
    _write("tasks/x86_64.json", {"image": good, "ubuntu": good, "seconds": 60})
    _write("tasks/aarch64.json", {"image": content, "ubuntu": good, "seconds": 60})
    found, _, failure = _summarize(monkeypatch, [{"id": arch, "part": "unit", "arch": arch} for arch in BOTH])
    assert (found["complete"], "unit" in failure) == (False, True), "red"


def test_a_comparison_of_nothing_makes_the_run_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without updates there are no differences, but that says nothing about the code."""
    _write("tasks/headers.json", {"updates": 0, "with_findings": 0, "differences": [], "problems": [], "seconds": 60})
    found, _, failure = _summarize(monkeypatch, [{"id": "headers", "part": "headers", "arch": "x86_64"}])
    assert (found["complete"], "headers" in failure) == (False, True), "red"


def test_wrong_inputs_are_in_the_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """There are no jobs then, only the reason."""
    found, page, failure = _summarize(monkeypatch, [], "The inputs are wrong: there is no part 'x'")
    assert (found["complete"], found["problem"] in page, found["problem"] in failure) == (False, True, True), "red"


def test_long_lists_get_shorter(monkeypatch: pytest.MonkeyPatch) -> None:
    """The summary says how much is missing, and the numbers stay right."""
    entries = [["review", "macro-gone", f"MACRO_{number}", "x" * 400] for number in range(50)]
    names = {"component": "a", "from": "1", "to": "2", "added": entries, "lost": entries}
    differences = [names | {"package": f"a{number}-devel"} for number in range(400)]
    content = {"updates": 400, "with_findings": 400, "problems": [], "differences": differences, "seconds": 60}
    _write("tasks/headers.json", content)
    found, _, _ = _summarize(monkeypatch, [{"id": "headers", "part": "headers", "arch": "x86_64"}])
    part = found["parts"]["headers"]
    assert part["packages_that_differ"] == len(differences), "all of them count"
    assert part["differences"][-1] == f"and {len(differences) - len(part['differences']) + 1} more", "the rest is named"


def test_even_too_many_replays_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    """If there is no space for any of them, the summary still says whether everything finished."""
    sources = [f"a{number}-1-1.azl4.src.rpm" for number in range(500)]
    tasks = [{"id": arch, "part": "replays", "arch": arch, "sources": sources} for arch in BOTH]
    found, page, failure = _summarize(monkeypatch, tasks)
    assert (found["parts"]["replays"]["complete"], "replays" in failure) == (False, True), "red"
    assert "`a499-1-1.azl4`" in page, "the page has them all"
