# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Check that the inputs of a run become the right jobs."""

from __future__ import annotations

import json

import plan
import pytest

SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture(autouse=True)
def _inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start a run without any inputs, in which every branch is the same commit."""
    for name, value in {"COMMIT": "main", "COMPARE_WITH": "", "PARTS": "replays", "SOURCES": ""}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(plan, "resolve", lambda _, value: SHA if value == "main" else value)


def _tasks() -> list[dict]:
    """Return the planned jobs."""
    return json.loads(plan.plan()["tasks"])


def test_the_usual_replays_have_results_on_both_architectures() -> None:
    """Each of them has one job for each architecture, and both know the result."""
    tasks = _tasks()
    assert len(tasks) == 2 * len(plan.EXPECTED), "one job for each update and architecture"
    expected = {(task["arch"], *entry) for task in tasks for entry in task["expected"].items()}
    assert ("aarch64", "bind-9.18.50-6.azl4.src.rpm", "FAIL") in expected, "a known result"
    assert len(expected) == len(tasks), "no job is without an expected result"


def test_nothing_is_expected_of_chosen_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even one of the usual replays has no expected result if somebody asks for it by name."""
    monkeypatch.setenv("SOURCES", "bind-9.18.50-6, libpng-1.6.59-7.azl4.src.rpm")
    tasks = _tasks()
    assert [task["expected"] for task in tasks] == [{}] * 4, "no expectations"
    assert {source for task in tasks for source in task["sources"]} == {
        "bind-9.18.50-6.azl4.src.rpm",
        "libpng-1.6.59-7.azl4.src.rpm",
    }, "short and complete names are the same"


def test_a_run_of_everything_fits_into_one_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub allows 256 jobs. With many updates, some share a job, and none gets lost."""
    sources = [f"a{number}-1-1.azl4.src.rpm" for number in range(500)]
    monkeypatch.setenv("SOURCES", " ".join(sources))
    monkeypatch.setenv("PARTS", "replays headers unit metadata question:links")
    tasks = _tasks()
    assert len(tasks) <= 256, "the limit of GitHub"  # noqa: PLR2004 - The text says what it is.
    assert len({task["id"] for task in tasks}) == len(tasks), "artifacts are named after the job"
    here = [source for task in tasks if task["part"] == "replays" for source in task["sources"]]
    assert sorted(here) == sorted(sources * 2), "each update is there for both architectures"


def test_only_one_job_keeps_the_same_data(monkeypatch: pytest.MonkeyPatch) -> None:
    """The upload of a second artifact with the same name would fail, and with it the job."""
    monkeypatch.setenv("PARTS", "headers metadata unit question:links question:namespaces")
    tasks = _tasks()
    kept = sorted(task["data"] for task in tasks if task["keep"])
    assert kept == sorted({task["data"] for task in tasks if task["data"]}), "each data once"


@pytest.mark.parametrize("name", ["gdk-pixbuf2-2.44.6^really2.44.4-4", "bluez-5.87+1.git789f6e154-6", "a-1~rc1-1"])
def test_unusual_versions_are_fine(name: str) -> None:
    """RPM allows some special characters in versions."""
    assert plan.source_name(name) == f"{name}.azl4.src.rpm", "completed"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PARTS", "replay"),
        ("PARTS", "question:../plan"),
        ("SOURCES", "bind"),
        ("SOURCES", "../../bind-1-2"),
        ("SOURCES", "$(id)-1-2"),
    ],
)
def test_wrong_inputs_end_the_run(name: str, value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A typing mistake must not lead to a run that does nothing."""
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=r"there is no part|is not a source package"):
        plan.plan()


def test_updates_for_a_part_that_ignores_them_end_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Otherwise, somebody could believe that these updates were tested."""
    monkeypatch.setenv("PARTS", "unit")
    monkeypatch.setenv("SOURCES", "bind-9.18.50-6")
    with pytest.raises(ValueError, match="only the parts"):
        plan.plan()
