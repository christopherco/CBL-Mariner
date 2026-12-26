# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Regression tests for bounded Kconfig repair permutations."""

from __future__ import annotations

import json
import runpy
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


def test_final_selection_prefers_single_pass() -> None:
    """Use the only passing permutation even when it is policy-preserving."""
    selected = select_permutations(
        selection_rows(),
        {"aarch64-p01-generated": "failed", "aarch64-p02-preserve": "passed"},
    )
    assert selected["selected_id"] == "aarch64-p02-preserve"
    assert selected["passed"]
    assert not selected["blocked"]
    assert not selected["multiple_passed"]


def test_final_selection_prefers_generated_when_multiple_pass() -> None:
    """Select deterministic generated-value policy when several builds pass."""
    selected = select_permutations(
        selection_rows(),
        {"aarch64-p01-generated": "passed", "aarch64-p02-preserve": "passed"},
    )
    assert selected["selected_id"] == "aarch64-p01-generated"
    assert selected["multiple_passed"]
    assert not selected["blocked"]


def test_final_selection_preserves_concrete_blocked_candidate() -> None:
    """When every attempt fails, retain the least-invasive generated patch."""
    selected = select_permutations(
        selection_rows(),
        {"aarch64-p01-generated": "failed", "aarch64-p02-preserve": "failed"},
    )
    assert selected["selected_id"] == "aarch64-p01-generated"
    assert selected["blocked"]
    assert not selected["passed"]


def test_final_selection_rejects_missing_permutation_result() -> None:
    """Refuse to finalize when any planned build lacks recorded evidence."""
    with pytest.raises(ValueError, match="Incomplete Kconfig permutation results"):
        select_permutations(
            selection_rows(),
            {"aarch64-p01-generated": "passed"},
        )


def test_result_selection_requires_complete_artifact(tmp_path: Path) -> None:
    """Accept complete evidence and reject a missing result file."""
    plan_dir = tmp_path / "plan"
    permutation_id = "aarch64-p01-generated"
    config_relative = f"aarch64/{permutation_id}/6.18-aarch64-azl.config"
    config = plan_dir / config_relative
    config.parent.mkdir(parents=True)
    config.write_text("CONFIG_EXAMPLE=m\n")
    row = {
        "id": permutation_id,
        "arch": "aarch64",
        "config_path": config_relative,
        "preserve_count": 0,
        "change_count": 1,
        "changes": [],
        "causal_urls": [],
        "label": "EXAMPLE=generated-m",
    }
    manifest = plan_dir / "manifest.json"
    manifest.write_text(
        json.dumps({"version": 1, "cap": 8, "permutation_count": 1, "permutations": [row]})
    )
    result_dir = tmp_path / f"kernel-permutation-result-1-{permutation_id}"
    result_dir.mkdir()
    (result_dir / "status").write_text("passed\n")
    (result_dir / "permutation.json").write_text(json.dumps(row))
    (result_dir / "repaired.config").write_bytes(config.read_bytes())
    notes = result_dir / "notes.md"
    notes.write_text(f"{permutation_id} passed.\n")

    selection = select_results(manifest, tmp_path, "1")
    assert selection["blocked"] is False
    assert selection["architectures"][0]["selected_id"] == permutation_id

    notes.unlink()
    with pytest.raises(ValueError, match="Missing complete result artifact"):
        select_results(manifest, tmp_path, "1")
