# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test how a boot is judged. Whether QEMU really boots a kernel is what the boot test itself shows."""

from __future__ import annotations

import json
import platform
import re
import runpy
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
