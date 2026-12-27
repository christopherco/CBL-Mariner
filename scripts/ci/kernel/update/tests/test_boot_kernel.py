# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test how a boot is judged. Whether QEMU really boots a kernel is what the boot test itself shows."""

from __future__ import annotations

import json
import os
import platform
import re
import runpy
import subprocess
from pathlib import Path

import pytest

UPDATE_DIR = Path(__file__).resolve().parents[1]
script = runpy.run_path(str(UPDATE_DIR / "boot" / "boot-kernel.py"))
boot, problem_on, repaired_modules = (script[name] for name in ("boot", "problem_on", "repaired_modules"))

MAKEFILE = """\
obj-$(CONFIG_SENSORS_LTC2978)	+= ltc2978.o
obj-$(CONFIG_SENSORS_LTC4286)	+= ltc4286.o
obj-$(CONFIG_SENSORS_LTC4286X)	+= other.o
obj-$(CONFIG_PAIR) += first.o second.o # third.o
obj-$(CONFIG_SUBDIR) += subdir/
"""


NEITHER = "a released kernel does not boot in this test either"
NOT_FOUND = "FAILED: module dummy did not load: Module dummy not found in directory /x"


def replace(monkeypatch: pytest.MonkeyPatch, **fakes: object) -> None:
    """Swap functions of the script, which only work inside its container."""
    for name, fake in fakes.items():
        monkeypatch.setitem(boot.__globals__, name, fake)


@pytest.mark.parametrize(
    ("console", "hangs", "problem"),
    [
        ("kernel-boot-test: passed\nreboot: Power down\n", False, ""),
        ("kernel-boot-test: passed\n", False, "it did not shut down cleanly"),
        ("kernel-boot-test: passed\n", True, "it did not finish within 0 seconds"),
        ("reboot: Power down\n", False, "the virtual machine stopped before the checks ended: a QEMU error"),
        ("Kernel panic - not syncing: x\n", True, "the kernel panicked"),
    ],
)
def test_only_a_checked_kernel_that_powers_off_has_booted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    console: str,
    hangs: bool,  # noqa: FBT001 - behavior of one case
    problem: str,
) -> None:
    """Judge what an emulator prints and when it ends. This one only prints the given console."""
    text, emulator = tmp_path / "text", tmp_path / "qemu"
    text.write_text(console)
    end = "exec sleep 60" if hangs else "echo a QEMU error >&2"
    emulator.write_text(f'#!/bin/sh\nfor last; do :; done\ncat "{text}" > "${{last#file:}}"\n{end}\n')
    emulator.chmod(0o755)
    monkeypatch.setitem(script["MACHINES"], platform.machine(), script["Machine"](str(emulator), "", "", str(text), ""))
    monkeypatch.setitem(script["TIME_LIMITS"], "tcg", 0 if hangs else 60)
    replace(monkeypatch, kvm_works=lambda: False)
    assert boot("6.18", tmp_path / "initramfs", ["dummy"], tmp_path / "disk", tmp_path / "log") == problem


@pytest.mark.parametrize(
    ("built", "released", "verdict"),
    [
        ("", "", ("booted", "")),
        ("it panicked", "", ("failed", "it panicked")),
        ("it panicked", "it hung", ("not-tested", f"{NEITHER} (built: it panicked, released: it hung)")),
        ("it panicked", None, ("not-tested", f"{NEITHER} (built: it panicked, released: dracut failed)")),
    ],
)
def test_built_kernel_is_blamed_only_if_a_released_one_boots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, built: str, released: str | None, verdict: tuple[str, str]
) -> None:
    """Boot the built kernel with its repaired drivers, and a released one only to compare."""
    booted = []

    def fake_boot(release: str, initramfs: str, modules: list[str], _disk: Path, log: Path) -> str:
        booted.append((release, initramfs, modules))
        log.write_text("kernel-boot-test: loaded dummy\n")
        if release == "built":
            return built
        if released is None:
            raise RuntimeError("dracut failed")
        return released

    replace(
        monkeypatch,
        run=lambda *command: "built" if "--package" in command else "released",
        built_package=lambda rpms, name: rpms / name,
        installed_modules=lambda _release: {"dummy", "ltc4286"},
        repaired_modules=lambda *_: {"SENSORS_LTC4286": ["ltc4286", "only_on_powerpc"], "LIBRARY": []},
        make_disk=lambda _disk: None,
        make_initramfs=lambda release: f"for {release}",
        boot=fake_boot,
    )
    (tmp_path / "permutation.json").touch()
    result = script["test_kernel"](tmp_path, tmp_path)
    expected = [("built", "for built", ["dummy", "ltc4286"]), ("released", "for released", ["dummy"])]
    assert booted == expected[: 2 if built else 1]
    assert (result.outcome, result.reason) == verdict
    assert result.release == "built"
    assert result.modules == ["loaded dummy", "no module found for CONFIG_LIBRARY"]


@pytest.mark.parametrize(
    ("console", "problem"),
    [
        ("[    1.0] Run /init as init process\nkernel-boot-test: loaded dummy\n", ""),
        ("[    2.0] Kernel panic - not syncing: Attempted to kill init!\n", "the kernel panicked"),
        ("[  109.1] systemd[1]: Reached target emergency.target - Emergency Mode.\n", "it ended in emergency mode"),
        ("] Reached target \x1b[0;1;39memergency.target\x1b[0m - Emergency Mode.\r\n", "it ended in emergency mode"),
        ("kernel-boot-test: FAILED: uname -r is 1 ins", ""),
        ("kernel-boot-test: FAILED: uname -r is 1 instead of 2\r\n", "uname -r is 1 instead of 2"),
        ("kernel-boot-test: FAILED: bad `text` <b>\r\n", "bad"),
    ],
)
def test_console_shows_the_problem(console: str, problem: str) -> None:
    """Stop waiting as soon as the outcome is clear, and keep markup out of the reason."""
    assert problem_on(console) == problem


@pytest.mark.parametrize(
    ("before", "after", "modules"),
    [
        ("SENSORS_LTC4286=y", "SENSORS_LTC4286=m", {"SENSORS_LTC4286": ["ltc4286"]}),
        ("", "PAIR=m", {"PAIR": ["first", "second"]}),
        ("SUBDIR=y", "SUBDIR=m", {"SUBDIR": []}),
        ("SENSORS_LTC=y", "SENSORS_LTC=m", {"SENSORS_LTC": []}),
        ("SENSORS_LTC4286=m", "SENSORS_LTC4286=y", {}),
        ("SENSORS_LTC4286=m", "SENSORS_LTC4286=m", {}),
    ],
)
def test_module_of_a_repaired_driver_comes_from_its_makefile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, before: str, after: str, modules: dict[str, list[str]]
) -> None:
    """Look for drivers that a repair turned into modules, match the whole option name, and never guess."""
    replace(
        monkeypatch,
        built_package=lambda rpms, name: rpms / name,
        run=lambda *_command, cwd: (cwd / "Makefile").write_text(MAKEFILE),
    )
    change = {"symbol": after.partition("=")[0], "before": before, "after": after}
    (tmp_path / "permutation.json").write_text(json.dumps({"changes": [change]}))
    assert repaired_modules(tmp_path / "permutation.json", tmp_path) == modules


def test_initramfs_of_the_same_kernel_is_built_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The boot test alone compares the published kernel with itself, and dracut refuses to overwrite a file."""
    built = []
    replace(
        monkeypatch,
        Path=lambda *parts: tmp_path.joinpath(*(part.lstrip("/") for part in parts)),
        run=lambda *command: (built.append(command), command[-1].touch()),
    )
    (tmp_path / "var" / "tmp").mkdir(parents=True)
    make_initramfs = script["make_initramfs"]
    assert make_initramfs("6.18") == make_initramfs("6.18")
    assert len(built) == 1


def executable(path: Path, body: str) -> None:
    """Write a stand-in for a command."""
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755)


@pytest.mark.parametrize(
    ("change", "last"),
    [
        ({}, "passed"),
        ({"active": "exit 3"}, "FAILED: systemd did not reach its default target, it is degraded"),
        ({"efi": ""}, "FAILED: the kernel was not started through UEFI"),
        ({"uname": "echo 6.18.0"}, "FAILED: uname -r is 6.18.0 instead of 6.18.71"),
        ({"modprobe": "echo 'modprobe: FATAL: Module dummy not found in directory /x' >&2; exit 1"}, NOT_FOUND),
        ({"modprobe": "echo 'modprobe: ERROR: could not insert: No such device' >&2; exit 1"}, "passed"),
        ({"modprobe": "echo 'modprobe: ERROR: could not insert: Operation not supported' >&2; exit 1"}, "passed"),
        ({"modprobe": "true"}, "FAILED: module dummy is not there after loading it"),
    ],
)
def test_guest_checks_every_condition(tmp_path: Path, change: dict[str, str], last: str) -> None:
    """Run the checks of the virtual machine with stand-ins. Only a passed check may power the machine off."""
    setup = {"active": "exit 0", "efi": "efi", "uname": "echo 6.18.71", "modprobe": f"mkdir {tmp_path}/module/dummy"}
    setup |= change
    (tmp_path / "module").mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "cmdline").write_text("quiet kernel_boot_test.release=6.18.71 kernel_boot_test.modules=dummy\n")
    if setup["efi"]:
        (tmp_path / "efi").mkdir()
    answers = f"is-system-running) echo degraded ;; is-active) {setup['active']} ;; get-default) echo x.target ;;"
    executable(tmp_path / "bin" / "systemctl", f'case "$1" in {answers} poweroff) echo off >> "{tmp_path}/log" ;; esac')
    for name, body in (("uname", setup["uname"]), ("modprobe", setup["modprobe"]), ("modinfo", "echo /lib/dummy.ko")):
        executable(tmp_path / "bin" / name, body)
    guest = (UPDATE_DIR / "boot" / "kernel-boot-test.sh").read_text()
    paths = {"> /dev/kmsg": f">> {tmp_path}/log", "/proc/cmdline": f"{tmp_path}/cmdline"}
    paths |= {"/sys/firmware/efi": f"{tmp_path}/efi", "/sys/module": f"{tmp_path}/module"}
    for old, new in paths.items():
        assert old in guest
        guest = guest.replace(old, new)
    environment = {"PATH": f"{tmp_path}/bin:{os.environ['PATH']}"}
    subprocess.run(["bash", "-c", guest], env=environment, check=False)
    log = (tmp_path / "log").read_text().splitlines()
    assert log[-1 if last != "passed" else -2] == f"<2>kernel-boot-test: {last}"
    assert (log[-1] == "off") == (last == "passed")
    assert ("no hardware for dummy" in "\n".join(log)) == ("could not insert" in setup["modprobe"])


@pytest.mark.parametrize(
    ("build", "run", "outcome", "reason"),
    [
        ("exit 1", "exit 0", "not-tested", "the image for the test could not be built"),
        ("exit 0", "exit 125", "not-tested", "the test did not finish"),
        ("exit 0", "write failed", "failed", "it panicked"),
        ("exit 0", "write booted", "booted", "it panicked"),
    ],
)
def test_wrapper_never_leaves_a_pass_behind_by_accident(
    tmp_path: Path, build: str, run: str, outcome: str, reason: str
) -> None:
    """Whatever stops the script, the build keeps a result. The step only succeeds if the kernel booted."""
    result, summary = tmp_path / "result", tmp_path / "summary"
    result.mkdir()
    (tmp_path / "bin").mkdir()
    fields = '"reason": "it panicked", "accelerator": "KVM", "seconds": 1, "modules": []'
    write = f"write() {{ echo '{{\"outcome\": \"'$1'\", {fields}}}' > '{result}/boot.json'; }}"
    executable(tmp_path / "bin" / "docker", f'{write}\ncase "$1" in build) {build} ;; run) {run} ;; esac')
    environment = {"PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "GITHUB_STEP_SUMMARY": str(summary)}
    command = ["bash", str(UPDATE_DIR / "boot-built-kernel.sh"), str(tmp_path), str(result)]
    done = subprocess.run(command, env=environment, check=False, capture_output=True)
    boot_json = json.loads((result / "boot.json").read_text())
    assert (boot_json["outcome"], boot_json["reason"]) == (outcome, reason)
    assert (done.returncode == 0) == (outcome == "booted")


def test_boot_test_never_fails_the_job_that_built_the_kernel() -> None:
    """If it did, nothing would be selected, and hours of builds would be lost."""
    lock = UPDATE_DIR.parents[3] / ".github" / "workflows" / "kernel-update-pilot.lock.yml"
    steps = re.findall(r"(?m)^      - name: Boot the kernel that was built\n((?:        .*\n)+)", lock.read_text())
    jobs = 4
    assert len(steps) == jobs
    for step in steps:
        assert "        continue-on-error: true\n" in step
        assert re.search(r"(?m)^        timeout-minutes: \d+$", step)


def test_broken_test_leaves_an_untested_result(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Whatever breaks, the build gets a result that nobody can take for a pass. Here every command is missing."""
    monkeypatch.setattr("sys.argv", ["boot-kernel.py", "--rpms", str(tmp_path), "--output", str(tmp_path)])
    monkeypatch.setenv("PATH", str(tmp_path))
    script["main"]()
    result = json.loads((tmp_path / "boot.json").read_text())
    assert result["outcome"] == "not-tested"
    assert result["reason"].startswith("the test itself broke: ")
