# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Exercise how runs are judged and summed up, with a VM that only pretends to run."""

from __future__ import annotations

import argparse
import importlib
import io
import json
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
    (tmp_path / "result.json").write_text(json.dumps({"results": results}), encoding="utf-8")
    assert "--- published.log" not in vm.summary(tmp_path), "both passed"


@pytest.mark.parametrize(
    ("name", "script", "refusal"),
    [("boot", "true", "fixed check"), ("build", "true", "fixed check"), ("mine", " \n", "no script")],
)
def test_refused(vm: ModuleType, monkeypatch: pytest.MonkeyPatch, name: str, script: str, refusal: str) -> None:
    """Do not let a test replace a fixed check, or pass without doing anything."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(script))
    args = argparse.Namespace(command="test", arch="x86_64", minutes=10, fresh=False, name=name, reason="Why")
    with pytest.raises(SystemExit, match=refusal):
        vm.submit(args)
    assert not vm.SHARED.exists(), "nothing is recorded"


def test_wait_lists_every_run(vm: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """Report runs that are over, and those that are not when the time is up."""
    monkeypatch.setattr(vm, "WAIT_SECONDS", 0)
    test = {"name": "mine", "arch": "x86_64", "attempt": 1, "started": 1}
    over = vm.request("results", "true", name="mine", arch="x86_64")
    vm.write(over / "result.json", {**test, "results": {"pull-request": {"outcome": "failed"}}})
    broken = vm.request("results", "true", name="mine", arch="x86_64")
    vm.write(broken / "result.json", {**test, "attempt": 2, "started": 2, "results": {}, "error": "No VM"})
    vm.request("commands", "true", arch="aarch64")
    assert vm.wait().split("\n") == [
        "x86_64 mine 1: pull-request failed",
        "x86_64 mine 2: No VM",
        "aarch64 command 1: running for 0 s",
    ], "in the order in which they started"
