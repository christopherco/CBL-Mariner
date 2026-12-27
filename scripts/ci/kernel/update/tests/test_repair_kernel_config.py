# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Regression tests for bounded Kconfig repair permutations."""

from __future__ import annotations

import argparse
import json
import runpy
import sys
from pathlib import Path

import pytest

helper = runpy.run_path(str(Path(__file__).resolve().parents[1] / "repair-kernel-config.py"))
ConfigChange = helper["ConfigChange"]
NewItem = helper["NewItem"]
RepairOption = helper["RepairOption"]
Source = helper["Source"]
combine_permutations = helper["combine_permutations"]
diagnose = helper["diagnose"]
mismatch_options = helper["mismatch_options"]
new_item_changes = helper["new_item_changes"]
new_item_evidence = helper["new_item_evidence"]
parse_arch_plans = helper["parse_arch_plans"]
plan_command = helper["plan_command"]
select_results = helper["select_results"]
select_permutations = helper["select_permutations"]
write_plan = helper["write_plan"]

X86_REPORT = """\
Unknown Kconfig symbols in x86_64 x86_64:
Unsupported CONFIG_SATA_INIC162X in /build/configs/kernel-6.18.64-x86_64.config.orig:2826
Unsupported CONFIG_LENOVO_WMI_DATA01 in /build/configs/kernel-6.18.64-x86_64.config.orig:6835
"""
ARM_REPORT = """\
Unknown Kconfig symbols in arm64 aarch64:
Unsupported CONFIG_SATA_INIC162X in /build/configs/kernel-6.18.64-aarch64.config.orig:3213
Error: Mismatches found in configuration files for arm64 aarch64
Found CONFIG_RTC_DRV_EFI=m after generation, had CONFIG_RTC_DRV_EFI=y in Source tree
"""
LTC4286_REPORT = """\
Found unset config items in arm64 aarch64, please set them to an appropriate value
CONFIG_NVIDIA_OLYMPUS_1027_ERRATUM=y
Error: Mismatches found in configuration files for arm64 aarch64
Found CONFIG_SENSORS_LTC4286=m after generation, had CONFIG_SENSORS_LTC4286=y in Source tree
"""
LIVE_ARM64_CONFIG = (
    "/builddir/build/BUILD/kernel-6.18.71-build/kernel-6.18.71/"
    "linux-6.18.71-2.1.azl4.aarch64/configs/kernel-6.18.71-aarch64.config"
)
LIVE_ARM64_LOG = (
    "+ ./process_configs.sh -w -n -c 6.18.71\n"
    f"Processing {LIVE_ARM64_CONFIG} ... \n"
    "find: \u2018/configs\u2019: No such file or directory\n"
    f"Processing {LIVE_ARM64_CONFIG} complete\n"
    "Found unset config items in arm64 aarch64, please set them to an appropriate value\n"
    "CONFIG_NVIDIA_OLYMPUS_1027_ERRATUM=y\n"
    "Error: Mismatches found in configuration files for arm64 aarch64\n"
    "Found CONFIG_SENSORS_LTC4286=m after generation, had CONFIG_SENSORS_LTC4286=y in Source tree\n"
    "RPM build errors:\n"
    "error: Bad exit status from /var/tmp/rpm-tmp.test (%prep)\n"
)


def prep_log(report: str, footer: str = "RPM build warnings:\n") -> str:
    """Build a minimal log with the RPM footer ordering used on hosted runners."""
    return (
        f"+ ./process_configs.sh -w -n -c 6.18.64\n{report}{footer}"
        "error: Bad exit status from /var/tmp/rpm-tmp.test (%prep)\n"
    )


@pytest.mark.parametrize(
    "footer",
    ["", "RPM build warnings:\n", "RPM build errors:\n", "RPM build warnings:\n\nRPM build errors:\n"],
)
def test_x86_unsupported_symbols(footer: str) -> None:
    """Recognize both the local and hosted log formats."""
    assert diagnose(prep_log(X86_REPORT, footer), "x86_64") == (
        {"SATA_INIC162X", "LENOVO_WMI_DATA01"},
        {},
        [],
    )


@pytest.mark.parametrize("footer", ["RPM build warnings:\n", "RPM build warnings:\nRPM build errors:\n"])
def test_arm_removal_and_rtc_mismatch(footer: str) -> None:
    """Recognize both diagnostics in the same arm64 failure."""
    assert diagnose(prep_log(ARM_REPORT, footer), "aarch64") == (
        {"SATA_INIC162X"},
        {"RTC_DRV_EFI": ("y", "m")},
        [],
    )


def test_live_arm64_new_item_and_ltc4286_are_parsed_exactly() -> None:
    """Accept the exact live native preamble, addition, and LTC4286 mismatch."""
    assert diagnose(LIVE_ARM64_LOG, "aarch64") == (
        set(),
        {"SENSORS_LTC4286": ("y", "m")},
        [NewItem(
            "NVIDIA_OLYMPUS_1027_ERRATUM",
            "y",
            "CONFIG_NVIDIA_OLYMPUS_1027_ERRATUM=y",
        )],
    )


def test_live_native_preamble_allows_missing_optional_find_line() -> None:
    """The exact find diagnostic may be absent without broadening the preamble."""
    log = LIVE_ARM64_LOG.replace(
        "find: \u2018/configs\u2019: No such file or directory\n",
        "",
    )
    assert diagnose(log, "aarch64") == diagnose(LIVE_ARM64_LOG, "aarch64")


def test_live_native_preamble_rejects_unknown_line() -> None:
    """Never suppress an unrelated line from the processing preamble."""
    log = LIVE_ARM64_LOG.replace(
        f"Processing {LIVE_ARM64_CONFIG} complete\n",
        f"Unexpected native output\nProcessing {LIVE_ARM64_CONFIG} complete\n",
    )
    with pytest.raises(ValueError, match="Unexpected native Kconfig processing"):
        diagnose(log, "aarch64")


def test_live_native_preamble_rejects_mismatched_path() -> None:
    """Require the completion to name the same native config path."""
    mismatched = LIVE_ARM64_CONFIG.replace("aarch64.config", "x86_64.config")
    log = LIVE_ARM64_LOG.replace(
        f"Processing {LIVE_ARM64_CONFIG} complete\n",
        f"Processing {mismatched} complete\n",
    )
    with pytest.raises(ValueError, match="Mismatched native Kconfig processing paths"):
        diagnose(log, "aarch64")


def test_live_native_preamble_rejects_duplicate_wrapper() -> None:
    """Never consume two listnewconfig recommendation wrappers."""
    wrapper = (
        "Found unset config items in arm64 aarch64, "
        "please set them to an appropriate value\n"
    )
    log = LIVE_ARM64_LOG.replace(wrapper, wrapper + wrapper, 1)
    with pytest.raises(ValueError, match="Duplicate or malformed Kconfig policy wrapper"):
        diagnose(log, "aarch64")


def test_other_unset_wrappers_still_block_planning() -> None:
    """Do not broaden the wrapper parser to arbitrary policy diagnostics."""
    report = LTC4286_REPORT.replace("arm64 aarch64", "arm64", 1)
    with pytest.raises(ValueError, match="Unexpected Kconfig policy wrapper"):
        diagnose(prep_log(report), "aarch64")


@pytest.mark.parametrize(
    ("report", "footer"),
    [
        (ARM_REPORT.replace("RTC_DRV_EFI=y", "OTHER=y"), "RPM build warnings:\n"),
        (ARM_REPORT, "Unexpected diagnostic\nRPM build warnings:\n"),
        (ARM_REPORT, "RPM build warnings:\nUnexpected diagnostic\n"),
        (ARM_REPORT, "RPM build warnings:\nUnexpected diagnostic\nRPM build errors:\n"),
    ],
)
def test_other_diagnostics_still_block_retry(report: str, footer: str) -> None:
    """Do not discard real diagnostics around the warning heading."""
    with pytest.raises(ValueError, match="Unrecognized Kconfig mismatch"):
        diagnose(prep_log(report, footer), "aarch64")


def test_new_symbols_and_multiple_mismatches() -> None:
    """Diagnose new symbols without an architecture-specific allowlist."""
    report = (
        "Error: Mismatches found in configuration files for x86_64 x86_64\n"
        "Found CONFIG_EXAMPLE=m after generation, had CONFIG_EXAMPLE=y in Source tree\n"
        "Found CONFIG_OTHER=y after generation, had CONFIG_OTHER=m in Source tree\n"
        "Found # CONFIG_DISABLED is not set, after generation, had CONFIG_DISABLED y in Source tree\n"
        "Found CONFIG_ENABLED=y after generation, had CONFIG_ENABLED=is not set in Source tree\n"
    )
    assert diagnose(prep_log(report), "x86_64") == (
        set(),
        {
            "EXAMPLE": ("y", "m"),
            "OTHER": ("m", "y"),
            "DISABLED": ("y", "is not set"),
            "ENABLED": ("is not set", "y"),
        },
        [],
    )


def test_multiple_new_items_preserve_exact_assignment_order() -> None:
    """Retain distinct listnewconfig recommendations without deduplicating them."""
    report = (
        "Found unset config items in arm64 aarch64, please set them to an appropriate value\n"
        "CONFIG_FIRST_NEW_BOOL=y\n"
        "# CONFIG_SECOND_NEW_TRISTATE is not set\n"
        "Error: Mismatches found in configuration files for arm64 aarch64\n"
        "Found CONFIG_SENSORS_LTC4286=m after generation, had CONFIG_SENSORS_LTC4286=y in Source tree\n"
    )
    assert diagnose(prep_log(report), "aarch64") == (
        set(),
        {"SENSORS_LTC4286": ("y", "m")},
        [
            NewItem("FIRST_NEW_BOOL", "y", "CONFIG_FIRST_NEW_BOOL=y"),
            NewItem(
                "SECOND_NEW_TRISTATE",
                "is not set",
                "# CONFIG_SECOND_NEW_TRISTATE is not set",
            ),
        ],
    )


@pytest.mark.parametrize(
    "items",
    [
        "CONFIG_DUPLICATE=y\nCONFIG_DUPLICATE=y\n",
        "CONFIG_DUPLICATE=y\n# CONFIG_DUPLICATE is not set\n",
    ],
)
def test_duplicate_new_items_are_rejected(items: str) -> None:
    """Never silently collapse duplicate or conflicting generated assignments."""
    report = (
        "Found unset config items in arm64 aarch64, please set them to an appropriate value\n"
        f"{items}"
        "Error: Mismatches found in configuration files for arm64 aarch64\n"
        "Found CONFIG_SENSORS_LTC4286=m after generation, had CONFIG_SENSORS_LTC4286=y in Source tree\n"
    )
    with pytest.raises(ValueError, match="Duplicate or conflicting new Kconfig item"):
        diagnose(prep_log(report), "aarch64")


def test_unrecognized_new_item_line_is_rejected() -> None:
    """Do not broaden listnewconfig parsing to arbitrary wrapper payloads."""
    report = LTC4286_REPORT.replace(
        "CONFIG_NVIDIA_OLYMPUS_1027_ERRATUM=y",
        "CONFIG_NVIDIA_OLYMPUS_1027_ERRATUM=maybe",
    )
    with pytest.raises(ValueError, match="Unrecognized new Kconfig item"):
        diagnose(prep_log(report), "aarch64")


def test_ltc4286_has_generated_and_verified_preserve_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """Expose both generated m and minimal PMBUS promotion for LTC4286."""
    old = 'if PMBUS\nconfig SENSORS_LTC4286\n\tbool "Analog Devices LTC4286"\nendif # PMBUS\n'
    target = old.replace('\tbool "Analog Devices LTC4286"', '\ttristate "Analog Devices LTC4286"')
    commit = "a" * 40
    scope = mismatch_options.__globals__
    monkeypatch.setitem(scope, "source_content", lambda _path, ref: old if ref == "old" else target)
    monkeypatch.setitem(
        scope,
        "path_patches",
        lambda _path, _ref: iter(
            [
                (
                    commit,
                    "support LTC4286 module",
                    '-\tbool "Analog Devices LTC4286"\n+\ttristate "Analog Devices LTC4286"',
                )
            ]
        ),
    )
    monkeypatch.setitem(scope, "reachable", lambda _sha, ref: ref == "new")

    options = mismatch_options(
        "CONFIG_SENSORS_LTC4286=y\nCONFIG_PMBUS=m\n",
        "SENSORS_LTC4286",
        ("y", "m"),
        "aarch64",
        Source("drivers/hwmon/pmbus/Kconfig", "old", "new"),
    )

    assert [option.kind for option in options] == ["generated", "preserve"]
    assert options[0].label == "SENSORS_LTC4286=generated-m"
    assert options[0].changes[0].before == "CONFIG_SENSORS_LTC4286=y"
    assert options[0].changes[0].after == "CONFIG_SENSORS_LTC4286=m"
    assert options[1].label == "SENSORS_LTC4286=preserve-y-via-PMBUS"
    assert options[1].changes[0].before == "CONFIG_PMBUS=m"
    assert options[1].changes[0].after == "CONFIG_PMBUS=y"
    assert all(option.changes[0].causal_commit == commit for option in options)


def test_ltc4286_preserve_option_requires_verified_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not invent a preserve-original alternative without immutable evidence."""
    old = 'if PMBUS\nconfig SENSORS_LTC4286\n\tbool "Analog Devices LTC4286"\nendif # PMBUS\n'
    target = old.replace('\tbool "Analog Devices LTC4286"', '\ttristate "Analog Devices LTC4286"')
    scope = mismatch_options.__globals__
    monkeypatch.setitem(scope, "source_content", lambda _path, ref: old if ref == "old" else target)
    monkeypatch.setitem(
        scope,
        "path_patches",
        lambda _path, _ref: iter(
            [
                (
                    "a" * 40,
                    "support module",
                    '-\tbool "Analog Devices LTC4286"\n+\ttristate "Analog Devices LTC4286"',
                )
            ]
        ),
    )
    monkeypatch.setitem(scope, "reachable", lambda _sha, _ref: False)

    with pytest.raises(ValueError, match="No verified causal commit"):
        mismatch_options(
            "CONFIG_SENSORS_LTC4286=y\nCONFIG_PMBUS=m\n",
            "SENSORS_LTC4286",
            ("y", "m"),
            "aarch64",
            Source("Kconfig", "old", "new"),
        )


def test_new_item_evidence_requires_verified_target_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Require a target bool default and the introducing immutable commit."""
    item = NewItem(
        "NVIDIA_OLYMPUS_1027_ERRATUM",
        "y",
        "CONFIG_NVIDIA_OLYMPUS_1027_ERRATUM=y",
    )
    old = 'config OTHER_SYMBOL\n\tbool "Other symbol"\n'
    target = (
        f'{old}config {item.symbol}\n'
        '\tbool "NVIDIA Olympus: device store/load ordering erratum"\n'
        "\tdefault y\n"
    )
    commit = "4" * 40
    scope = new_item_evidence.__globals__
    monkeypatch.setitem(scope, "source_content", lambda _path, ref: old if ref == "old" else target)
    monkeypatch.setitem(
        scope,
        "path_patches",
        lambda _path, _ref: iter(
            [
                (
                    commit,
                    "arm64: errata: work around NVIDIA Olympus",
                    (
                        f"+config {item.symbol}\n"
                        '+\tbool "NVIDIA Olympus: device store/load ordering erratum"\n'
                        "+\tdefault y\n"
                    ),
                )
            ]
        ),
    )
    monkeypatch.setitem(scope, "reachable", lambda _sha, ref: ref == "new")

    assert new_item_evidence(item, "arch/arm64/Kconfig", "old", "new") == commit


def test_live_block_keeps_added_line_and_two_ltc_permutations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Apply the live generated addition to both independent LTC4286 choices."""
    expected_permutations = 2
    expected_changes = 2
    _, mismatches, items = diagnose(LIVE_ARM64_LOG, "aarch64")
    commit = "5" * 40
    scope = new_item_changes.__globals__
    monkeypatch.setitem(scope, "new_item_evidence", lambda *_args: commit)
    monkeypatch.setitem(scope, "mismatch_evidence", lambda *_args: (commit, set(), {"PMBUS"}))
    text = "CONFIG_SENSORS_LTC4286=y\nCONFIG_PMBUS=m\n"
    fixed = new_item_changes(
        text,
        items,
        {"NVIDIA_OLYMPUS_1027_ERRATUM": "arch/arm64/Kconfig"},
        "aarch64",
        ("old", "new"),
    )
    options = mismatch_options(
        text,
        "SENSORS_LTC4286",
        mismatches["SENSORS_LTC4286"],
        "aarch64",
        Source("drivers/hwmon/pmbus/Kconfig", "old", "new"),
    )

    permutations = combine_permutations(
        text,
        "aarch64",
        fixed,
        {"SENSORS_LTC4286": options},
        cap=2,
    )

    assert len(permutations) == expected_permutations
    assert [row["label"] for row in permutations] == [
        "add CONFIG_NVIDIA_OLYMPUS_1027_ERRATUM=y; SENSORS_LTC4286=generated-m",
        "add CONFIG_NVIDIA_OLYMPUS_1027_ERRATUM=y; SENSORS_LTC4286=preserve-y-via-PMBUS",
    ]
    assert all(
        row["config_text"].endswith("CONFIG_NVIDIA_OLYMPUS_1027_ERRATUM=y\n")
        for row in permutations
    )
    assert all(len(row["changes"]) == expected_changes for row in permutations)
    assert all(row["changes"][0]["after"] == items[0].line for row in permutations)
    summary = tmp_path / "summary.md"
    manifest = write_plan(tmp_path / "plan", permutations, 8, summary)
    assert manifest["permutation_count"] == expected_permutations
    summary_text = summary.read_text()
    assert "\\n" not in summary_text
    assert "<br>" in summary_text
    assert items[0].line in summary_text


def change(symbol: str, before: str, after: str, kind: str = "generated") -> ConfigChange:
    """Build a stable synthetic change for pure permutation tests."""
    return ConfigChange(symbol, before, after, kind, f"{kind} {symbol}", "b" * 40)


def option(symbol: str, kind: str, changes: tuple[ConfigChange, ...]) -> RepairOption:
    """Build a synthetic option for pure permutation tests."""
    return RepairOption(symbol, kind, f"{symbol}={kind}", f"{kind} {symbol}", changes)


def two_symbol_choices() -> dict[str, list[RepairOption]]:
    """Return four distinct products plus a duplicate preserve alternative."""
    generated_a = option("A", "generated", (change("A", "CONFIG_A=y", "CONFIG_A=m"),))
    preserve_a = option(
        "A",
        "preserve",
        (change("SHARED", "CONFIG_SHARED=m", "CONFIG_SHARED=y", "preserve"),),
    )
    duplicate_preserve_a = option(
        "A",
        "preserve",
        (change("SHARED", "CONFIG_SHARED=m", "CONFIG_SHARED=y", "preserve"),),
    )
    generated_b = option("B", "generated", (change("B", "CONFIG_B=y", "CONFIG_B=m"),))
    preserve_b = option(
        "B",
        "preserve",
        (change("B", "CONFIG_B=y", "CONFIG_B=y", "preserve"),),
    )
    return {
        "A": [generated_a, preserve_a, duplicate_preserve_a],
        "B": [generated_b, preserve_b],
    }


def test_cross_product_deduplicates_equivalent_configs() -> None:
    """Cross independent alternatives and deduplicate equivalent final configs."""
    expected_permutations = 4
    permutations = combine_permutations(
        "CONFIG_A=y\nCONFIG_B=y\nCONFIG_SHARED=m\n",
        "aarch64",
        (),
        two_symbol_choices(),
        cap=4,
    )
    assert len(permutations) == expected_permutations
    assert len({row["config_text"] for row in permutations}) == len(permutations)
    assert all(row["id"].startswith("aarch64-p") for row in permutations)


def test_cap_failure_is_explicit_and_not_truncated() -> None:
    """Reject a complete product that exceeds the configured cap."""
    with pytest.raises(ValueError, match="exceed the configured cap 3; maintainer review required"):
        combine_permutations(
            "CONFIG_A=y\nCONFIG_B=y\nCONFIG_SHARED=m\n",
            "aarch64",
            (),
            two_symbol_choices(),
            cap=3,
        )


def test_permutation_labels_and_changes_are_visible() -> None:
    """Emit stable IDs plus exact generated and preserve details."""
    generated = option(
        "SENSORS_LTC4286",
        "generated",
        (
            change(
                "SENSORS_LTC4286",
                "CONFIG_SENSORS_LTC4286=y",
                "CONFIG_SENSORS_LTC4286=m",
            ),
        ),
    )
    preserve = option(
        "SENSORS_LTC4286",
        "preserve",
        (change("PMBUS", "CONFIG_PMBUS=m", "CONFIG_PMBUS=y", "preserve"),),
    )
    permutations = combine_permutations(
        "CONFIG_SENSORS_LTC4286=y\nCONFIG_PMBUS=m\n",
        "aarch64",
        (),
        {"SENSORS_LTC4286": [generated, preserve]},
        cap=2,
    )
    assert [row["label"] for row in permutations] == [
        "SENSORS_LTC4286=generated",
        "SENSORS_LTC4286=preserve",
    ]
    assert permutations[0]["config_text"] == (
        "CONFIG_SENSORS_LTC4286=m\n"
        "CONFIG_PMBUS=m\n"
    )
    assert permutations[0]["changes"][0]["causal_url"].startswith(
        "https://github.com/microsoft/CBL-Mariner-Linux-Kernel/commit/"
    )


def test_multiple_new_additions_are_applied_without_deduplication() -> None:
    """Empty before-lines must not collapse distinct new config additions."""
    expected_changes = 2
    fixed = (
        ConfigChange("FIRST_NEW_BOOL", "", "CONFIG_FIRST_NEW_BOOL=y", "generated-addition", "add first", "b" * 40),
        ConfigChange(
            "SECOND_NEW_BOOL",
            "",
            "CONFIG_SECOND_NEW_BOOL=y",
            "generated-addition",
            "add second",
            "c" * 40,
        ),
    )

    permutations = combine_permutations("CONFIG_EXISTING=y\n", "aarch64", fixed, {}, cap=1)

    assert len(permutations) == 1
    assert permutations[0]["config_text"] == (
        "CONFIG_EXISTING=y\n"
        "CONFIG_FIRST_NEW_BOOL=y\n"
        "CONFIG_SECOND_NEW_BOOL=y\n"
    )
    assert permutations[0]["change_count"] == expected_changes
    assert permutations[0]["label"] == (
        "add CONFIG_FIRST_NEW_BOOL=y; add CONFIG_SECOND_NEW_BOOL=y"
    )


def selection_rows() -> list[dict[str, object]]:
    """Build minimal manifest rows for final-selection tests."""
    return [
        {
            "id": "aarch64-p01-generated",
            "preserve_count": 0,
            "change_count": 1,
            "config_path": "aarch64/generated.config",
        },
        {
            "id": "aarch64-p02-preserve",
            "preserve_count": 1,
            "change_count": 1,
            "config_path": "aarch64/preserve.config",
        },
    ]


BOOTED: dict[str, object] = {"outcome": "booted", "accelerator": "KVM", "seconds": 20, "modules": ["loaded dummy"]}
NOT_BOOTED: dict[str, object] = {"outcome": "failed", "reason": "the kernel panicked"}
NOT_TESTED: dict[str, object] = {"outcome": "not-tested", "reason": "the test did not finish"}


@pytest.mark.parametrize(
    ("generated", "preserve", "selected", "blocked"),
    [
        ("failed", BOOTED, "aarch64-p02-preserve", False),
        (BOOTED, BOOTED, "aarch64-p01-generated", False),
        ("failed", "failed", "aarch64-p01-generated", True),
        (NOT_BOOTED, BOOTED, "aarch64-p02-preserve", False),
        (NOT_TESTED, BOOTED, "aarch64-p01-generated", False),
        (NOT_BOOTED, NOT_BOOTED, "aarch64-p01-generated", True),
        ("failed", NOT_BOOTED, "aarch64-p02-preserve", True),
    ],
    ids=["one", "both", "none", "panics", "untested", "all-panic", "builds-only"],
)
def test_selection_needs_a_build_that_does_not_fail_to_boot(
    generated: dict[str, object] | str,
    preserve: dict[str, object] | str,
    selected: str,
    blocked: bool,  # noqa: FBT001 - expectation of one case
) -> None:
    """Prefer the least invasive repair that passed, or else keep the best attempt for review."""
    ends = {"aarch64-p01-generated": generated, "aarch64-p02-preserve": preserve}
    statuses = {name: "failed" if end == "failed" else "passed" for name, end in ends.items()}
    boots = {name: end for name, end in ends.items() if isinstance(end, dict)}
    selection = select_permutations(selection_rows(), statuses, boots)
    assert (selection["selected_id"], selection["blocked"]) == (selected, blocked)


def test_final_selection_rejects_missing_permutation_result() -> None:
    """Refuse to finalize when any planned build lacks recorded evidence."""
    with pytest.raises(ValueError, match="Incomplete Kconfig permutation results"):
        select_permutations(
            selection_rows(),
            {"aarch64-p01-generated": "passed"},
            {"aarch64-p01-generated": BOOTED},
        )


def initial_build(root: Path, arch: str, status: str, boot: dict[str, object] | None = None) -> None:
    """Write the evidence of one architecture's initial build."""
    probe = root / f"kernel-probe-1-kernel-{arch}"
    probe.mkdir()
    (probe / "status").write_text(f"{status}\n")
    (probe / "notes.md").write_text(f"Initial build {status}.\n")
    if status == "failed":
        (probe / "build.log").write_text("error: Bad exit status\n")
    if boot:
        (probe / "boot.json").write_text(json.dumps(boot))


def complete_plan(root: Path, arch: str, statuses: list[str]) -> Path:
    """Write one architecture's failed initial build, and its plan with a complete result for each status."""
    initial_build(root, arch, "failed")
    plan_dir = root / f"kernel-permutation-plan-1-{arch}"
    rows = []
    for number, status in enumerate(statuses, start=1):
        permutation_id = f"{arch}-p{number:02d}-generated"
        config_relative = f"{arch}/{permutation_id}/6.18-{arch}-azl.config"
        config = plan_dir / config_relative
        config.parent.mkdir(parents=True)
        config.write_text(f"CONFIG_EXAMPLE_{number}=m\n")
        row = {
            "id": permutation_id,
            "arch": arch,
            "config_path": config_relative,
            "preserve_count": 0,
            "change_count": 1,
            "changes": [],
            "causal_urls": [],
            "label": "EXAMPLE=generated-m",
            "description": "why",
        }
        rows.append(row)
        result_dir = root / f"kernel-permutation-result-1-{permutation_id}"
        result_dir.mkdir()
        (result_dir / "status").write_text(f"{status}\n")
        (result_dir / "permutation.json").write_text(json.dumps(row))
        (result_dir / "repaired.config").write_bytes(config.read_bytes())
        (result_dir / "notes.md").write_text(f"{permutation_id} {status}.\n")
        if status == "failed":
            (result_dir / "build.log").write_text("error: Bad exit status\n")
        else:
            (result_dir / "boot.json").write_text(json.dumps(BOOTED))
    manifest = plan_dir / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "cap": 8, "permutation_count": len(rows), "permutations": rows})
    )
    return manifest


def test_result_selection_requires_complete_artifact(tmp_path: Path) -> None:
    """Accept complete evidence and reject a missing result file."""
    initial_build(tmp_path, "x86_64", "passed", BOOTED)
    plans = {"aarch64": complete_plan(tmp_path, "aarch64", ["passed"])}

    arm64, x86 = select_results(plans, tmp_path, "1")["architectures"]
    assert (arm64["planned"], arm64["blocked"], arm64["selected_id"]) == (True, False, "aarch64-p01-generated")
    assert (x86["planned"], x86["blocked"], x86["results"][0]["boot"]) == (False, False, BOOTED)

    (tmp_path / "kernel-permutation-result-1-aarch64-p01-generated" / "notes.md").unlink()
    with pytest.raises(ValueError, match="Missing complete result artifact"):
        select_results(plans, tmp_path, "1")


def test_combined_plans_select_each_architecture_alone(tmp_path: Path) -> None:
    """One architecture's failures must not change the other's selection."""
    plans = {
        "x86_64": complete_plan(tmp_path, "x86_64", ["failed", "failed"]),
        "aarch64": complete_plan(tmp_path, "aarch64", ["failed", "passed"]),
    }
    selection = select_results(plans, tmp_path, "1")
    outcome = {row["arch"]: (row["selected_id"], row["blocked"]) for row in selection["architectures"]}
    assert outcome == {
        "aarch64": ("aarch64-p02-generated", False),
        "x86_64": ("x86_64-p01-generated", True),
    }
    status = runpy.run_path(str(Path(__file__).resolve().parents[1] / "kernel-status.py"))
    text = "\n".join([*status["status_lines"](selection), *status["kconfig_lines"](selection)])
    assert text.startswith("**Blocked: no kernel both builds and boots on x86_64. Do not merge.**\n")
    assert "- aarch64: 1 of 2 permutations built and booted; selected `aarch64-p02-generated`." in text
    assert "- `x86_64-p01-generated`: **failed to build** (selected); EXAMPLE=generated-m." in text


def test_combined_plans_require_every_result_from_both(tmp_path: Path) -> None:
    """A gap on one architecture refuses the draft even if the other is complete."""
    plans = {arch: complete_plan(tmp_path, arch, ["passed", "passed"]) for arch in ("aarch64", "x86_64")}
    (tmp_path / "kernel-permutation-result-1-x86_64-p02-generated" / "status").unlink()
    with pytest.raises(ValueError, match="Missing complete result artifact for x86_64"):
        select_results(plans, tmp_path, "1")


def test_plans_must_match_the_initial_builds(tmp_path: Path) -> None:
    """Only a failed initial build has repairs, and it always has them."""
    initial_build(tmp_path, "x86_64", "passed", BOOTED)
    manifest = complete_plan(tmp_path, "aarch64", ["passed"])
    with pytest.raises(ValueError, match="Failed initial kernel build for aarch64 has no Kconfig permutation plan"):
        select_results({}, tmp_path, "1")
    with pytest.raises(ValueError, match="Initial kernel build passed but x86_64 has repair permutations"):
        select_results({"aarch64": manifest, "x86_64": manifest}, tmp_path, "1")
    (tmp_path / "kernel-probe-1-kernel-aarch64" / "build.log").unlink()
    with pytest.raises(ValueError, match="Missing initial kernel failure log for aarch64"):
        select_results({"aarch64": manifest}, tmp_path, "1")


def test_initial_build_is_judged_by_its_boot(tmp_path: Path) -> None:
    """A failed boot blocks without any repair, and a missing record is not a pass."""
    initial_build(tmp_path, "x86_64", "passed", NOT_BOOTED)
    initial_build(tmp_path, "aarch64", "passed")
    arm64, x86 = select_results({}, tmp_path, "1")["architectures"]
    assert (x86["planned"], x86["blocked"]) == (False, True)
    assert (arm64["blocked"], arm64["results"][0]["boot"]["outcome"]) == (False, "not-tested")
    for damaged in ('{"outcome": "passed"}', "[]", "{"):
        (tmp_path / "kernel-probe-1-kernel-aarch64" / "boot.json").write_text(damaged)
        arm64, _ = select_results({}, tmp_path, "1")["architectures"]
        assert arm64["results"][0]["boot"]["outcome"] == "not-tested"


def test_repair_is_judged_by_its_own_boot(tmp_path: Path) -> None:
    """Read the boot record that belongs to each repair."""
    initial_build(tmp_path, "x86_64", "passed", BOOTED)
    plans = {"aarch64": complete_plan(tmp_path, "aarch64", ["passed", "passed"])}
    first = tmp_path / "kernel-permutation-result-1-aarch64-p01-generated"
    (first / "boot.json").write_text(json.dumps(NOT_BOOTED))
    arm64, _ = select_results(plans, tmp_path, "1")["architectures"]
    assert arm64["selected_id"] == "aarch64-p02-generated"
    assert [result["boot"] for result in arm64["results"]] == [NOT_BOOTED, BOOTED]


def test_combined_plan_must_belong_to_its_architecture(tmp_path: Path) -> None:
    """Never apply one architecture's permutations to the other."""
    manifest = complete_plan(tmp_path, "aarch64", ["passed"])
    initial_build(tmp_path, "x86_64", "failed")
    with pytest.raises(ValueError, match="manifest for x86_64 contains another architecture"):
        select_results({"aarch64": manifest, "x86_64": manifest}, tmp_path, "1")
    with pytest.raises(ValueError, match="Duplicate Kconfig permutation plan for aarch64"):
        parse_arch_plans([f"aarch64={manifest}", f"aarch64={manifest}"])


def plan_two_way_mismatches(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    arch: str,
    count: int,
) -> argparse.Namespace:
    """Run the planner on mismatches that each have a generated and a preserving repair."""
    symbols = [f"SENSOR_{number}" for number in range(count)]
    scope = plan_command.__globals__
    monkeypatch.setitem(scope, "definition_paths", lambda _ref, wanted: dict.fromkeys(wanted, "Kconfig"))
    monkeypatch.setitem(
        scope,
        "mismatch_evidence",
        lambda symbol, _source: ("d" * 40, set(), {symbol.replace("SENSOR", "GATE")}),
    )
    kconfig_arch = "arm64" if arch == "aarch64" else arch
    log = root / f"{arch}.log"
    log.write_text(
        prep_log(
            f"Error: Mismatches found in configuration files for {kconfig_arch} {arch}\n"
            + "".join(
                f"Found CONFIG_{symbol}=m after generation, had CONFIG_{symbol}=y in Source tree\n"
                for symbol in symbols
            )
        )
    )
    config = root / "base" / "comps" / "kernel" / f"6.18-{arch}-azl.config"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "".join(f"CONFIG_{symbol}=y\nCONFIG_{symbol.replace('SENSOR', 'GATE')}=m\n" for symbol in symbols)
    )
    policy = root / "update.toml"
    policy.write_text("[retry]\nmax-permutations = 8\n")
    args = argparse.Namespace(
        arch=arch,
        failed_log=log,
        config_dir=root,
        old="0" * 40,
        target="1" * 40,
        policy=policy,
        output_dir=root / f"plan-{arch}",
        output=root / f"matrix-{arch}.json",
        summary=None,
    )
    plan_command(args)
    return args


def test_each_architecture_may_plan_up_to_the_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Two full plans exceed one shared limit but not the per-architecture one."""
    limit = 8
    for arch in ("aarch64", "x86_64"):
        args = plan_two_way_mismatches(monkeypatch, tmp_path, arch, 3)
        matrix = json.loads(args.output.read_text())
        assert [row["arch"] for row in matrix] == [arch] * limit


def test_architecture_over_its_limit_is_refused_alone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Refuse the oversized plan without output and leave the other plan usable."""
    plan_two_way_mismatches(monkeypatch, tmp_path, "aarch64", 3)
    with pytest.raises(ValueError, match="x86_64: 9 unique Kconfig permutations exceed the configured cap 8"):
        plan_two_way_mismatches(monkeypatch, tmp_path, "x86_64", 4)
    assert not (tmp_path / "plan-x86_64").exists()
    assert not (tmp_path / "matrix-x86_64.json").exists()
    assert (tmp_path / "plan-aarch64" / "manifest.json").is_file()


REFUSED_KCONFIG = """\
Unrecognized new Kconfig item; refusing to infer a fix
From the failed build log:
Found unset config items in arm64 aarch64, please set them to an appropriate value
CONFIG_NVIDIA_OLYMPUS_1027_ERRATUM=7
Error: Mismatches found in configuration files for arm64 aarch64
Found CONFIG_SENSORS_LTC4286=m after generation, had CONFIG_SENSORS_LTC4286=y in Source tree
"""
COMPILER_LOG = """\
  CC      drivers/error.o
drivers/a.c:1:2: error: bad
make[2]: *** [scripts/Makefile.build:287: drivers/a.o] Error 1
Child return code was: 1
"""
REFUSED_COMPILER = """\
No matching process_configs.sh failure in RPM %prep
From the failed build log:
drivers/a.c:1:2: error: bad
make[2]: *** [scripts/Makefile.build:287: drivers/a.o] Error 1
"""


@pytest.mark.parametrize(
    ("log", "message"),
    [
        (LIVE_ARM64_LOG.replace("1027_ERRATUM=y", "1027_ERRATUM=7"), REFUSED_KCONFIG),
        (COMPILER_LOG, REFUSED_COMPILER),
    ],
    ids=["kconfig", "compiler"],
)
def test_refused_plan_shows_what_a_person_has_to_judge(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, log: str, message: str
) -> None:
    """The job log must hold the refused lines, because a notice can only quote that."""
    (tmp_path / "build.log").write_text(log)
    (tmp_path / "update.toml").write_text("[retry]\nmax-permutations = 8\n")
    options = {"arch": "aarch64", "old": "0" * 40, "target": "1" * 40, "config-dir": tmp_path, "output-dir": tmp_path}
    files = {"failed-log": "build.log", "policy": "update.toml", "output": "matrix.json"}
    options |= {name: tmp_path / file for name, file in files.items()}
    arguments = [str(part) for name, value in options.items() for part in (f"--{name}", value)]
    monkeypatch.setattr(sys, "argv", ["repair-kernel-config.py", "plan", *arguments])
    with pytest.raises(SystemExit, match="1"):
        helper["main"]()
    assert capsys.readouterr().err == f"Kconfig permutation planning refused: {message}"


def test_long_refusals_are_cut() -> None:
    """Keep the first errors, which usually cause the rest."""
    limit = helper["MAX_QUOTED_LINES"]
    lines = helper["refused_lines"]("".join(f"a.c:{number}: error: bad\n" for number in range(limit + 10)))
    assert (lines[0], len(lines), lines[-1]) == ("a.c:0: error: bad", limit + 1, "... and 10 more in build.log")
