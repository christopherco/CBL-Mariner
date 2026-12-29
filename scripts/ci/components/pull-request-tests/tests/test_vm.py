# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Exercise how runs are judged and summed up, with a VM that only pretends to run."""

from __future__ import annotations

import argparse
import importlib
import io
import itertools
import json
import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from types import ModuleType

pytest.importorskip("fcntl", reason="vm.py locks the VMs with fcntl, which Windows does not have")

KILLED = "Out of memory: Killed process 1240 (bsdtar) total-vm:2468628kB, anon-rss:2374300kB"
OUT_OF_MEMORY = f"""\
[  329.365153] bsdtar invoked oom-killer: gfp_mask=0x140cca(GFP_HIGHUSER_MOVABLE|__GFP_COMP), order=0\r
[  329.366866] CPU: 1 UID: 0 PID: 1240 Comm: bsdtar Not tainted 6.18.66-2.2.azl4.x86_64 #1 VOLUNTARY \r
[  329.366871] Call Trace:\r
[  329.366880]  dump_stack_lvl+0x53/0x80\r
[  329.520107] {KILLED}, file-rss:8kB, shmem-rss:0kB, UID:0 pgtables:4724kB oom_score_adj:0\r
"""
OOPS = "[  330.000000] Oops: general protection fault, 0000 [#1] SMP NOPTI\r\n"


@pytest.fixture(name="vm")
def _vm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    """Load vm.py for a runner whose temporary directory is empty."""
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    sys.modules.pop("vm", None)
    return importlib.import_module("vm")


@pytest.fixture(name="run")
def _run(vm: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., dict[str, Any]]:
    """Run a script that ends with the given code, while the kernel prints the given messages."""

    def run(code: int, messages: str = "", *, at_start: str = "", answers: bool = True) -> dict[str, Any]:
        machine = vm.VM("x86_64", "published")
        machine.console.parent.mkdir(parents=True, exist_ok=True)

        def show(text: str) -> None:
            with machine.console.open("a", encoding="utf-8", newline="") as console:
                console.write(text)

        def ssh(*_args: str, **_options: object) -> subprocess.CompletedProcess[bytes]:
            show(messages)
            return subprocess.CompletedProcess([], code)

        monkeypatch.setattr(machine, "start", lambda: show(at_start))
        monkeypatch.setattr(machine, "ssh", ssh)
        monkeypatch.setattr(machine, "answers", lambda: answers)
        monkeypatch.setattr(machine, "running", lambda: False)
        return machine.execute("true", 10, tmp_path)

    return run


@pytest.mark.parametrize(
    ("code", "messages", "outcome", "warning"),
    [
        (0, "", "passed", False),
        (77, "", "skipped", False),
        (3, "", "failed", False),
        (0, OOPS, "kernel warning", True),
        (77, OOPS, "kernel warning", True),
        (3, OOPS, "failed", True),
        (0, OUT_OF_MEMORY, "passed", False),
        (0, OUT_OF_MEMORY + OOPS, "kernel warning", True),
    ],
)
def test_outcome(run: Callable[..., dict[str, Any]], code: int, messages: str, outcome: str, *, warning: bool) -> None:
    """Record the exit code, but do not let a test pass while the kernel reports a problem."""
    result = run(code, messages)
    assert (result["outcome"], result["exit_code"], result["kernel_warning"]) == (outcome, code, warning), messages


def test_warning_while_starting_is_not_blamed_on_the_script(run: Callable[..., dict[str, Any]]) -> None:
    """Leave these to the fixed check of the kernel log."""
    assert run(0, at_start=OOPS)["outcome"] == "passed", "the script did not cause it"


def test_lost_connection_is_no_exit_code(run: Callable[..., dict[str, Any]]) -> None:
    """Tell a crash of the VM from a script that fails."""
    result = run(255, answers=False)
    assert (result["outcome"], result["exit_code"]) == ("stopped the VM", None), "255 is ssh's code"


def test_vm_that_never_answers_is_given_up(vm: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """Restart a VM that accepts a connection and then hangs, instead of waiting for it forever."""

    def hang(command: list[str], **options: float) -> None:
        raise subprocess.TimeoutExpired(command, options["timeout"])

    monkeypatch.setattr(vm.subprocess, "run", hang)
    assert not vm.VM("x86_64", "published").answers(), "without a time limit, this ends with a KeyError"


def test_reboot_does_not_wait_for_a_broken_vm(vm: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Shut down only what still answers. The other VM starts over with the script."""
    shut_down = []
    monkeypatch.setattr(vm, "STATE", tmp_path)
    monkeypatch.setattr(vm.VM, "answers", lambda machine: machine.build == "published")
    monkeypatch.setattr(vm.VM, "shut_down", lambda machine: shut_down.append(machine.build))
    monkeypatch.setattr(vm.VM, "execute", lambda *_: {"outcome": "passed"})
    (tmp_path / "x86_64").mkdir()
    details = {"name": "mine", "arch": "x86_64", "builds": vm.BUILDS, "minutes": 10, "reboot": True}
    results = vm.execute(vm.request("results", "true", **details))
    assert (shut_down, list(results)) == (["published"], [*vm.BUILDS]), "the script runs in both"


def test_summary_starts_with_the_outcomes(vm: ModuleType, tmp_path: Path) -> None:
    """Show first what the agent must not miss, and the published log only if it differs."""
    outcomes = {"pull-request": ("failed", 137, OUT_OF_MEMORY), "published": ("passed", 0, "")}
    results = {}
    for build, (outcome, code, console) in outcomes.items():
        results[build] = {"outcome": outcome, "exit_code": code, "seconds": 1.5, "kernel_warning": False}
        (tmp_path / f"{build}.log").write_text(f"10%\r50%\r{build} is done\n\n", encoding="utf-8", newline="")
        (tmp_path / f"{build}.console.log").write_text(console, encoding="utf-8", newline="")
    (tmp_path / "result.json").write_text(json.dumps({"results": results}), encoding="utf-8")
    assert vm.summary(tmp_path).split("\n") == [
        f"pull-request: failed with exit code 137 after 1.5 s, see {tmp_path}/pull-request.log",
        f"pull-request: {KILLED}",
        f"published: passed after 1.5 s, see {tmp_path}/published.log",
        *("--- pull-request.log", "pull-request is done"),
        *("--- published.log", "published is done"),
    ], "outcomes, then what the kernel killed, then the logs"

    results["pull-request"] = results["published"]
    for shown, logs in (
        # The outcome of a test says enough if it is the same.
        ({}, ["--- pull-request.log"]),
        ({"shown": vm.BUILDS}, ["--- pull-request.log", "--- published.log"]),
        ({"shown": ["published"]}, ["--- published.log"]),
    ):
        (tmp_path / "result.json").write_text(json.dumps({"results": results, **shown}), encoding="utf-8")
        lines = vm.summary(tmp_path).split("\n")
        assert [line for line in lines if line.startswith("---")] == logs, f"both passed, {shown or 'as a test'}"
        assert sum(": passed after" in line for line in lines) == len(vm.BUILDS), "the outcome in both VMs"


@pytest.fixture(name="submit")
def _submit(vm: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Callable[..., dict[str, Any]]:
    """Start something the way the agent's tools do, and return what was requested."""

    def submit(command: str, script: str = "true", *, usable: bool = True, **options: object) -> dict[str, Any]:
        vm.SHARED.mkdir(parents=True, exist_ok=True)
        status = json.dumps({"usable": usable, "problem": "The upgrade failed."})
        (vm.SHARED / "vms-x86_64.json").write_text(status, encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", io.StringIO(script))
        defaults = {"arch": "x86_64", "minutes": 10, "fresh": False, "reboot": False, "reason": "Why", "build": "both"}
        directory = vm.submit(argparse.Namespace(command=command, **defaults | options))
        return json.loads((directory / "request.json").read_text(encoding="utf-8"))

    monkeypatch.setattr(vm.subprocess, "Popen", lambda *_args, **_options: None)
    return submit


@pytest.mark.parametrize(
    ("options", "refusal"),
    [
        ({"name": "boot"}, "fixed check"),
        ({"name": "build"}, "fixed check"),
        ({"name": "mine", "script": " \n"}, "no script"),
        ({"name": "mine", "usable": False}, "The upgrade failed"),
    ],
)
def test_refused(vm: ModuleType, submit: Callable[..., dict[str, Any]], options: dict[str, Any], refusal: str) -> None:
    """Do not let a test replace a fixed check, pass without doing anything or run without VMs."""
    with pytest.raises(SystemExit, match=refusal):
        submit("test", **options)
    assert not (vm.SHARED / "results").exists(), "nothing is recorded"


@pytest.mark.parametrize(
    ("build", "usable", "expected"),
    [
        ("published", True, ["pull-request", "published"]),
        ("published", False, ["published"]),
        ("both", False, ["pull-request", "published"]),
    ],
)
def test_command_keeps_the_vms_alike(
    submit: Callable[..., dict[str, Any]], build: str, expected: list[str], *, usable: bool
) -> None:
    """Run it in both, unless one may not start and there is nothing to compare."""
    assert submit("run", build=build, usable=usable)["builds"] == expected


def test_wait_lists_what_the_agent_started(vm: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """Report runs that are over, and those that are not when the time is up."""
    monkeypatch.setattr(vm, "WAIT_SECONDS", 0)
    monkeypatch.setattr(vm.time, "time", lambda: 100)
    test = {"name": "mine", "arch": "x86_64", "attempt": 1, "started": 1}
    over = vm.request("results", "true", name="mine", arch="x86_64")
    vm.write(over / "result.json", {**test, "results": {"pull-request": {"outcome": "failed"}}})
    broken = vm.request("results", "true", name="mine", arch="x86_64")
    vm.write(broken / "result.json", {**test, "attempt": 2, "started": 2, "results": {}, "error": "No VM"})
    vm.request("commands", "true", arch="aarch64")
    for origin in ("fixed", "repeated"):
        vm.no_result(vm.request("results", "true", name=origin, arch="x86_64", **{origin: True}), "")
    monkeypatch.setattr(vm.time, "time", lambda: 107)
    assert vm.wait().split("\n") == [
        "x86_64 mine 1: pull-request failed",
        "x86_64 mine 2: No VM",
        "aarch64 command 1: running for 7 s",
    ], "in the order in which they started"


def test_requests_run_in_their_order(
    vm: ModuleType, submit: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Let a test find what the one before it has prepared, whichever process gets the lock first."""
    done: list[str] = []
    monkeypatch.setattr(vm, "STATE", tmp_path)
    monkeypatch.setattr(vm.VM, "execute", lambda _, script, *__: done.append(script) or {"outcome": "passed"})
    (tmp_path / "x86_64").mkdir()
    for number, (command, name) in enumerate((("test", "zebra"), ("run", ""), ("test", "apple"), ("test", "zebra"))):
        monkeypatch.setattr(vm.time, "time", lambda number=number: number)
        submit(command, str(number), name=name)
    for _ in range(4):
        vm.execute_next("x86_64")
    assert list(dict.fromkeys(done)) == ["0", "1", "2", "3"]


@pytest.fixture(name="repeated")
def _repeated(vm: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., list[dict[str, Any]]]:
    """Save tests, repeat them, and return their results in the order in which they ran.

    The script of such a test lists how each try ends with the pull request, with an exclamation mark
    for a kernel warning.
    """
    tries: list[str] = []

    def execute(machine: Any, script: str, _minutes: int, directory: Path) -> dict[str, Any]:  # noqa: ANN401 - a VM
        outcome = "passed"
        if machine.build == "pull-request":
            tries.append(str(directory))
            outcome = script.split(", ")[int(directory.name) - 1]
        if outcome == "broken":
            raise RuntimeError("docker is gone")
        warning = outcome.endswith("!")
        return {"outcome": outcome.rstrip("!"), "exit_code": 0, "seconds": 1.0, "kernel_warning": warning}

    def repeated(minutes: int = 60, **tests: dict[str, Any]) -> list[dict[str, Any]]:
        results = {}
        for name, details in tests.items():
            directory = tmp_path / "earlier/tests" / name
            directory.mkdir(parents=True)
            test = {"reason": "Why", "minutes": 10, "fresh": False, "architectures": ["x86_64"], **details}
            before = test.pop("before", "passed")
            level = "passed" if before == "passed" else "failed"
            results[name] = {"x86_64": {"pull-request": before, "published": "passed", "level": level}}
            script = test.pop("script", "passed")
            for arch in test["architectures"]:
                (directory / f"{arch}.sh").write_text(script, encoding="utf-8")
            (directory / "test.json").write_text(json.dumps(test), encoding="utf-8")
        (tmp_path / "earlier/runs").mkdir()
        (tmp_path / "pull-request.json").write_text(json.dumps({"head": {"sha": "new"}}), encoding="utf-8")
        # Neither a later run for an older commit counts more, nor one that found out nothing.
        timed_out = {"pull-request": "timed out", "published": "timed out", "level": "known"}
        nothing = {"pull-request": "did not start", "published": "did not start", "level": "unknown"}
        for commit, time, outcomes in (
            ("new", 1, results),
            ("old", 2, {name: {"x86_64": timed_out} for name in tests}),
            ("new", 3, {name: {"x86_64": nothing} for name in tests}),
        ):
            entries = [
                {"name": name, "origin": "repeated", "reason": "Why", "results": how} for name, how in outcomes.items()
            ]
            run = {"run": time, "attempt": 1, "commit": commit, "mode": "repeat", "held_back": False, "tests": entries}
            run |= {"started": time, "finished": time}
            (tmp_path / f"earlier/runs/{time}-1.json").write_text(json.dumps(run), encoding="utf-8")
        vm.SHARED.mkdir(parents=True)
        for arch in vm.MACHINES:
            (tmp_path / arch).mkdir()
            vm.write(vm.SHARED / f"vms-{arch}.json", {"usable": arch == "x86_64", "problem": ""})
        vm.repeat(vm.saved(tmp_path), minutes)
        found = tries or [str(path.parent) for path in vm.SHARED.glob("results/**/result.json")]
        return [json.loads((vm.SHARED / directory / "result.json").read_text(encoding="utf-8")) for directory in found]

    monkeypatch.setattr(vm, "STATE", tmp_path)
    monkeypatch.setattr(vm.VM, "execute", execute)
    return repeated


def test_repeat_keeps_the_old_order(repeated: Callable[..., list[dict[str, Any]]]) -> None:
    """Run each test where it ran before, if there are VMs, because a test can need what an earlier one did."""
    results = repeated(
        zebra={"position": 1}, apple={"position": 2, "minutes": 30}, other={"position": 3, "architectures": ["aarch64"]}
    )
    assert [(result["arch"], result["name"], result["minutes"]) for result in results] == [
        ("x86_64", "zebra", 10),
        ("x86_64", "apple", 30),
    ], "aarch64 has no VMs"
    assert all(result["repeated"] for result in results), "the report has to tell them from new tests"
    assert all(result["before"]["pull-request"] == "passed" for result in results), "and to know what has changed"


@pytest.mark.parametrize(
    ("before", "script", "expected"),
    [
        ("passed", "passed", ["passed"]),
        ("failed", "failed", ["failed"]),
        ("skipped", "skipped", ["skipped"]),
        ("failed with a kernel warning", "failed!", ["failed"]),
        ("failed", "failed!, failed", ["failed", "failed"]),
        # The report counts the last try.
        ("passed", "failed, passed", ["failed", "passed"]),
        ("passed", "failed, failed", ["failed", "failed"]),
        ("failed", "passed, passed", ["passed", "passed"]),
        ("passed", "broken, passed", [None, "passed"]),
        ("passed", "broken, broken", [None, None]),
    ],
)
def test_repeat_tries_twice_if_something_changed(
    repeated: Callable[..., list[dict[str, Any]]], before: str, script: str, expected: list[str | None]
) -> None:
    """Do not take an accident for a new problem, and never lose the tests that follow."""
    *results, last = repeated(first={"position": 1, "before": before, "script": script}, second={"position": 2})
    outcomes = [result["results"].get("pull-request", {}).get("outcome") for result in results]
    assert outcomes == expected, script
    assert all("docker is gone" in result["error"] for result in results if not result["results"]), "it says why"
    assert (last["name"], last["results"]["pull-request"]["outcome"]) == ("second", "passed"), "it still ran"


@pytest.mark.parametrize(
    ("script", "resets"), [("did not start, did not start", 2), ("did not start, passed", 0), ("failed, failed", 0)]
)
def test_repeat_starts_over_if_a_vm_does_not_start(
    vm: ModuleType,
    repeated: Callable[..., list[dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    resets: int,
) -> None:
    """Do not let one test make all that follow it fail. Its second try still finds the VM as it is."""
    done: list[str] = []
    monkeypatch.setattr(vm.VM, "reset", lambda machine: done.append(machine.build))
    *_, last = repeated(first={"position": 1, "script": script}, second={"position": 2})
    assert (len(done), last["name"]) == (resets, "second"), "both VMs once, before the next test"


def test_tests_of_each_agent_start_in_new_vms(
    vm: ModuleType, repeated: Callable[..., list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start over where they begin on each architecture, also if the first one is for the other architecture."""
    monkeypatch.setattr(vm.VM, "reset", lambda _: None)
    results = repeated(
        # The first tests do not say who has added them, only where to start over.
        oldest={"position": 1, "fresh": True},
        old={"position": 2},
        elsewhere={"position": 3, "added_by": "1-1", "architectures": ["aarch64"]},
        new={"position": 4, "added_by": "1-1"},
        newest={"position": 5, "added_by": "1-1"},
    )
    assert [result["name"] for result in results if result["fresh"]] == ["oldest", "new"]


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ("A", False),
        ("AB", True),
        ("Aa", True),
        ("BA", False),
        # It did not even fail: there was no result, it skipped itself, or the VMs did not start.
        ("AN", False),
        ("AS", False),
        ("AD", False),
        # That was with the commit that is tested now.
        ("AH", False),
        ("ABH", True),
    ],
)
def test_first_failure_is_told_from_an_older_one(vm: ModuleType, tmp_path: Path, runs: str, *, expected: bool) -> None:
    """Tell a test that has just stopped working from one that already failed with a commit before."""
    directory = tmp_path / "earlier/tests/mine"
    directory.mkdir(parents=True)
    test = {"position": 1, "reason": "Why", "architectures": ["x86_64"]}
    (directory / "test.json").write_text(json.dumps(test), encoding="utf-8")
    (directory / "x86_64.sh").write_text("true", encoding="utf-8")
    (tmp_path / "pull-request.json").write_text(json.dumps({"head": {"sha": "H"}}), encoding="utf-8")
    (tmp_path / "earlier/runs").mkdir()
    for time, kind in enumerate(runs):
        # Only A has found out something.
        outcome = {"A": "passed", "N": None, "S": "skipped", "D": "did not start"}.get(kind, "failed")
        result = {"pull-request": outcome, "published": outcome, "level": "passed" if kind == "A" else "unknown"}
        entry = {"name": "mine", "origin": "repeated", "reason": "Why", "results": {"x86_64": result}}
        run = {"run": time, "attempt": 1, "commit": kind.upper(), "mode": "repeat", "held_back": False}
        run |= {"started": time, "finished": time}
        (tmp_path / f"earlier/runs/{time}-1.json").write_text(json.dumps(run | {"tests": [entry]}), encoding="utf-8")
    lost = {"run": 99, "attempt": 1, "commit": "H", "mode": "agent", "held_back": True}
    lost |= {"started": 99, "finished": 99}
    failed = {"pull-request": "failed", "published": "passed", "level": "failed"}
    entry = {"name": "mine", "origin": "new", "reason": "", "results": {"x86_64": failed}}
    (tmp_path / "earlier/runs/99-1.json").write_text(json.dumps(lost | {"tests": [entry]}), encoding="utf-8")
    (saved,) = vm.saved(tmp_path)
    before = saved["before"]["x86_64"]
    assert (before["commit"], before["failed_since"]) == ("A", expected), "the script of the last run is gone"


@pytest.mark.parametrize(("script", "is_known"), [(b"true", True), (b"other", False), (None, True)])
def test_corrected_test_is_only_compared_with_itself(
    vm: ModuleType, tmp_path: Path, script: bytes | None, *, is_known: bool
) -> None:
    """Expect nothing of a script that has not run on an architecture yet."""
    (tmp_path / "earlier/tests/mine").mkdir(parents=True)
    (tmp_path / "earlier/runs").mkdir()
    result: dict[str, Any] = {"pull-request": "passed", "published": "failed", "level": "passed"}
    if script:
        result["script"] = vm.version(script)
    run = {"run": 1, "attempt": 1, "commit": "a", "started": 1, "finished": 1, "mode": "repeat", "held_back": False}
    entry = {"name": "mine", "origin": "repeated", "reason": "Why", "results": {"x86_64": result}}
    for path, content in (
        ("pull-request.json", {"head": {"sha": "b"}}),
        ("earlier/tests/mine/test.json", {"position": 1, "reason": "Why", "architectures": ["x86_64"]}),
        ("earlier/runs/1-1.json", run | {"tests": [entry]}),
    ):
        (tmp_path / path).write_text(json.dumps(content), encoding="utf-8")
    (tmp_path / "earlier/tests/mine/x86_64.sh").write_text("true", encoding="utf-8")
    (saved,) = vm.saved(tmp_path)
    assert ("pull-request" in saved["before"]["x86_64"]) == is_known


@pytest.mark.parametrize("before", ["passed", "failed"])
@pytest.mark.parametrize("name", ["upgrade", "boot", "kernel-log", "install"])
def test_fixed_check_tries_twice_if_something_changed(
    vm: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, before: str
) -> None:
    """Treat a fixed check like a test of an earlier run. Its second try begins where the first one began."""
    restart = ["shut_down published", "shut_down pull-request"]
    disks = {"upgrade": ["reset pull-request published"], "install": ["reset pull-request"]}
    checks = {path.read_text(encoding="utf-8"): check for check, path in vm.CHECKS.items()}
    done: list[str] = []

    def execute(machine: Any, script: str, *_: object) -> dict[str, Any]:  # noqa: ANN401 - a VM
        is_broken = machine.build == "pull-request" and checks[script] == name
        done.extend([name] if is_broken else [])
        outcome = "failed" if is_broken else "passed"
        return {"outcome": outcome, "exit_code": 0, "seconds": 1.0, "kernel_warning": False}

    monkeypatch.setattr(vm, "STATE", tmp_path)
    monkeypatch.setattr(vm.VM, "execute", execute)
    monkeypatch.setattr(vm.VM, "answers", lambda _: True)
    for step in ("pack", "start", "snapshot", "reset", "shut_down"):
        monkeypatch.setattr(vm.VM, step, lambda vm, *disk, step=step: done.append(" ".join((step, vm.build, *disk))))
    result = {"pull-request": before, "published": "passed", "level": before}
    result["script"] = vm.version(vm.CHECKS[name].read_bytes())
    entry = {"name": name, "origin": "fixed", "reason": "", "results": {"x86_64": result}}
    run = {"run": 1, "attempt": 1, "commit": "a", "started": 1, "finished": 1, "mode": "repeat", "held_back": False}
    for path, text in (
        ("x86_64/packages/base/foo.rpm", ""),
        ("pull-request.json", json.dumps({"head": {"sha": "b"}})),
        ("earlier/runs/1-1.json", json.dumps(run | {"tests": [entry]})),
        ("gh-aw/pull-request-tests/nothing", ""),
    ):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")
    vm.setup("x86_64", tmp_path)
    tries = [index for index, step in enumerate(done) if step == name]
    assert done[tries[0] + 1 : tries[-1]] == (disks.get(name, restart) if before == "passed" else [])
    assert len(tries) == (2 if before == "passed" else 1)
    [request, *_] = vm.SHARED.glob(f"results/x86_64/{name}/*/request.json")
    assert json.loads(request.read_text(encoding="utf-8"))["before"]["pull-request"] == before, "for the report"


def test_repeat_stops_when_the_time_is_up(repeated: Callable[..., list[dict[str, Any]]]) -> None:
    """Record which tests did not run any more."""
    (result,) = repeated(minutes=0, late={"position": 1})
    assert (result["results"], result["error"]) == ({}, "There was no time left for it."), "it did not run"


def test_repeat_cannot_replace_a_fixed_check(repeated: Callable[..., list[dict[str, Any]]]) -> None:
    """Check saved tests like new ones."""
    with pytest.raises(SystemExit, match="fixed check"):
        repeated(boot={"position": 1})


def test_tests_come_back_as_the_agents_ran_them(
    vm: ModuleType, submit: Callable[..., dict[str, Any]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Take the tests of two agents all the way: requests, report, data branch and the next run."""
    report, data, records = (importlib.import_module(name) for name in ("report", "data", "records"))
    upstream = "microsoft/azurelinux"
    pull = {"number": 7, "title": "x", "head": {"sha": "a" * 40}, "base": {"repo": {"full_name": upstream}}}
    earlier = tmp_path / "pull-request/earlier"
    earlier.mkdir(parents=True)
    (earlier.parent / "pull-request.json").write_text(json.dumps(pull), encoding="utf-8")
    (tmp_path / "agent.json").write_text(json.dumps({"items": [{"type": "publish_report"}]}), encoding="utf-8")
    clock = itertools.count(1)
    monkeypatch.setattr(vm.time, "time", lambda: next(clock))
    monkeypatch.setattr(vm, "STATE", tmp_path)
    monkeypatch.setattr(vm, "usable", lambda: ["x86_64"])
    passed = {"outcome": "passed", "exit_code": 0, "seconds": 1.0, "kernel_warning": False}
    done: list[str] = []

    def note(what: str) -> None:
        if done[-1:] != [what]:
            done.append(what)

    monkeypatch.setattr(vm.VM, "execute", lambda _, script, *__: note(script) or passed)
    monkeypatch.setattr(vm.VM, "reset", lambda _: note("reset"))
    (tmp_path / "x86_64").mkdir()

    def run(number: int, **scripts: str) -> list[str]:
        """Repeat what is saved, let an agent run scripts in their order, and return what was repeated."""
        done.clear()
        vm.repeat(vm.saved(earlier.parent), 60)
        repeated = [*done]
        for name, script in scripts.items():
            submit("test", script, name=name.rstrip("_"))
            vm.execute_next("x86_64")
        shutil.move(vm.SHARED, tmp_path / "results")
        context = report.Context("owner/fork", number, 1, agent_output=tmp_path / "agent.json", detection="success")
        report.save(tmp_path, context, tmp_path / "status")
        record = records.fit(json.loads((tmp_path / "status/status.json").read_text(encoding="utf-8")), records.RECORD)
        found = {path.parent.name: {path.stem: path.read_bytes()} for path in tmp_path.glob("status/tests/*/*.sh")}
        data.Pull(earlier, upstream, 7).add(record, found)
        for directory in ("results", "status"):
            shutil.rmtree(tmp_path / directory)
        return repeated

    assert run(1, one="wrong", two="2", one_="1") == []
    # The first tests on the data branch have one script for both architectures.
    (earlier / "tests/one/x86_64.sh").rename(earlier / "tests/one/script.sh")
    assert run(2, two="corrected", three="3") == ["reset", "2", "1"]
    assert run(3) == ["reset", "corrected", "1", "reset", "3"]
