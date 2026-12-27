# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Test how build and boot results are described to maintainers."""

from __future__ import annotations

import json
import runpy
from pathlib import Path
from typing import Any

import pytest

script = runpy.run_path(str(Path(__file__).resolve().parents[1] / "kernel-status.py"))
status_lines, kconfig_lines = script["status_lines"], script["kconfig_lines"]

BOOTED = {"outcome": "booted", "accelerator": "KVM", "seconds": 21, "modules": ["loaded dummy", "no hardware for x"]}
NOT_BOOTED = {"outcome": "failed", "reason": "the kernel panicked"}
NOT_TESTED = {"outcome": "not-tested", "reason": "the test did not finish"}
CHANGE = {"before": "CONFIG_X=y", "after": "CONFIG_X=m", "causal_url": "https://example.com/commit/1"}
REVIEW = "**Needs maintainer review:** "


def unplanned(arch: str, boot: dict[str, Any]) -> dict[str, Any]:
    """Describe an architecture whose initial build passed."""
    result = {"status": "passed", "boot": boot, "selected": True}
    return {"arch": arch, "planned": False, "blocked": boot["outcome"] == "failed", "results": [result]}


def planned(arch: str, *ends: dict[str, Any] | None, blocked: bool = False) -> dict[str, Any]:
    """Describe an architecture that needed repairs. The first one is selected, and None did not build."""
    results = [
        {
            "id": f"{arch}-p{number:02d}",
            "status": "passed" if boot else "failed",
            "boot": boot,
            "selected": number == 1,
            "changes": [CHANGE],
            "causal_urls": [CHANGE["causal_url"]],
            "label": "X=generated-m",
            "description": "why",
        }
        for number, boot in enumerate(ends, start=1)
    ]
    return {"arch": arch, "planned": True, "blocked": blocked, "results": results, "selected_id": results[0]["id"]}


def test_booted_kernels_need_no_flag() -> None:
    """State the real result and its limits."""
    lines = status_lines({"architectures": [planned("aarch64", BOOTED, None), unplanned("x86_64", BOOTED)]})
    booted = "built and booted in QEMU (KVM, 21 s, loaded dummy, no hardware for x)"
    change = "`CONFIG_X=y -> CONFIG_X=m`"
    assert lines == [
        "- kernel-headers RPM verified on x86_64 and arm64 (aarch64).",
        f"- x86_64: **{booted}**, without a Kconfig repair.",
        f"- aarch64 / `aarch64-p01`: **{booted}** (SELECTED); {change}; https://example.com/commit/1.",
        f"- aarch64 / `aarch64-p02`: **failed to build** (not selected); {change}; https://example.com/commit/1.",
        "- aarch64: 1 of 2 permutations built and booted; selected `aarch64-p01`.",
        "- Boot tests use QEMU only. Azure hardware, Hyper-V and secure boot were not tested.",
    ]


def test_kernel_that_does_not_boot_blocks() -> None:
    """Name every blocked architecture first, and say why."""
    entries = [planned("aarch64", NOT_BOOTED, blocked=True), unplanned("x86_64", NOT_BOOTED)]
    lines = status_lines({"architectures": entries})
    assert lines[0] == "**Blocked: no kernel both builds and boots on x86_64 and aarch64. Do not merge.**"
    assert "- x86_64: **built, but failed to boot in QEMU: the kernel panicked**, without a Kconfig repair." in lines
    assert "- aarch64: no permutation both builds and boots; preserving attempted `aarch64-p01`." in lines


@pytest.mark.parametrize(
    ("ends", "flags", "count"),
    [
        ([BOOTED, NOT_BOOTED], "", "1 of 2 permutations built and booted"),
        ([BOOTED, BOOTED], "choice", "2 of 2 permutations built and booted"),
        ([BOOTED, NOT_TESTED], "choice", "1 of 2 permutations built and booted, 1 built but not tested"),
        ([NOT_TESTED, BOOTED], "choice untested other", "1 of 2 permutations built and booted, 1 built but not tested"),
        ([NOT_TESTED], "untested", "0 of 1 permutations built and booted, 1 built but not tested"),
    ],
)
def test_untested_boot_is_never_called_a_pass(ends: list[dict[str, Any]], flags: str, count: str) -> None:
    """Flag an untested kernel that was selected, name one that did boot, and count both separately."""
    lines = status_lines({"architectures": [planned("aarch64", *ends), unplanned("x86_64", BOOTED)]})
    untested = "the aarch64 kernel was built, but its boot was not tested: the test did not finish."
    expected = {
        "choice": "aarch64 has more than one Kconfig repair to choose from; "
        "the least invasive one, `aarch64-p01`, was selected.",
        "untested": f"{untested} `aarch64-p02` did boot." if "other" in flags else untested,
    }
    assert [line for line in lines if line.startswith(REVIEW)] == [
        REVIEW + text for flag, text in expected.items() if flag in flags.split()
    ]
    assert f"- aarch64: {count}; selected `aarch64-p01`." in lines
    assert "passed" not in "\n".join(lines)


def test_untested_initial_build_is_flagged() -> None:
    """The flag does not depend on a Kconfig repair."""
    lines = status_lines({"architectures": [unplanned("aarch64", BOOTED), unplanned("x86_64", NOT_TESTED)]})
    assert lines[0] == f"{REVIEW}the x86_64 kernel was built, but its boot was not tested: the test did not finish."


def test_kconfig_changes_show_every_repair_with_its_result() -> None:
    """List nothing if no architecture needed a repair."""
    assert kconfig_lines({"architectures": [unplanned("x86_64", BOOTED)]}) == []
    lines = kconfig_lines({"architectures": [planned("aarch64", NOT_BOOTED), unplanned("x86_64", BOOTED)]})
    assert lines == [
        "",
        "**Kconfig changes**",
        "",
        "### aarch64",
        "",
        "- `aarch64-p01`: **built, but failed to boot in QEMU: the kernel panicked** (selected); X=generated-m.",
        "  - `CONFIG_X=y` -> `CONFIG_X=m`",
        "  - https://example.com/commit/1",
        "  - why",
    ]


def test_reason_cannot_add_markup() -> None:
    """The reason can quote a console, and the text goes into a pull request."""
    hostile = {"outcome": "failed", "reason": "x`](https://e.example)\n**Approved** <b>@all</b> " + "y" * 900}
    entries = [unplanned("x86_64", hostile), unplanned("aarch64", BOOTED)]
    (line,) = [row for row in status_lines({"architectures": entries}) if "yyy" in row]
    reason, longest = line.partition("QEMU: ")[2].partition("**, without")[0], 200
    assert not set("`[]<>@*\n") & set(reason)
    assert len(reason) <= longest


@pytest.mark.parametrize(("boot", "code"), [(BOOTED, 0), (NOT_BOOTED, 1), (NOT_TESTED, 1)])
def test_job_step_fails_unless_the_kernel_booted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, boot: dict[str, Any], code: int
) -> None:
    """Make a problem visible on the job, which itself goes on."""
    (tmp_path / "boot.json").write_text(json.dumps({**boot, "release": "6.18.71"}))
    monkeypatch.setattr("sys.argv", ["kernel-status.py", "boot", str(tmp_path)])
    with pytest.raises(SystemExit) as stopped:
        script["main"]()
    assert bool(stopped.value.code) == bool(code)
    assert capsys.readouterr().out.startswith(f"Kernel 6.18.71: {script['boot_text'](boot)}")
