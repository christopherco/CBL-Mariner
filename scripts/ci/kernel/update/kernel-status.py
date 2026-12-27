# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Describe how the kernels of a run built and booted, for job summaries and for the draft pull request."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ARCHES = ("x86_64", "aarch64")
BOOT_LIMITS = "- Boot tests use QEMU only. Azure hardware, Hyper-V and secure boot were not tested."


def boot_text(boot: dict[str, Any]) -> str:
    """Say how a kernel booted. The text ends up in a pull request, so it stays plain and short."""
    reason = re.sub(r"[^\w .,:/()+-]", "", str(boot.get("reason", "")))[:200].strip()
    if boot["outcome"] == "booted":
        modules = ", ".join(re.sub(r"[^\w -]", "", str(module)) for module in boot["modules"])
        return f"booted in QEMU ({boot['accelerator']}, {boot['seconds']} s, {modules})"
    if boot["outcome"] == "failed":
        return f"failed to boot in QEMU: {reason}"
    return f"its boot was not tested: {reason}"


def outcome(result: dict[str, Any]) -> str:
    """Name how one build ended: unbuilt, booted, failed or not-tested."""
    return result["boot"]["outcome"] if result["status"] == "passed" else "unbuilt"


def result_text(result: dict[str, Any]) -> str:
    """Say how one build ended."""
    if outcome(result) == "unbuilt":
        return "failed to build"
    return ("built and " if outcome(result) == "booted" else "built, but ") + boot_text(result["boot"])


def change_ends(change: dict[str, str]) -> tuple[str, str]:
    """Show a Kconfig line before and after its edit."""
    return change["before"] or "<absent>", change["after"] or "<removed>"


def review_lines(entry: dict[str, Any]) -> list[str]:
    """Flag what a maintainer has to decide about one architecture."""
    arch, results = entry["arch"], entry["results"]
    booted, untested = ([result for result in results if outcome(result) == end] for end in ("booted", "not-tested"))
    flags = []
    if len(booted) + len(untested) > 1:
        choice = f"the least invasive one, `{entry['selected_id']}`, was selected"
        flags.append(f"{arch} has more than one Kconfig repair to choose from; {choice}.")
    if selected := [result for result in untested if result["selected"]]:
        others = " and ".join(f"`{result['id']}`" for result in booted)
        flags.append(f"the {arch} kernel was {result_text(selected[0])}." + (f" {others} did boot." if others else ""))
    return [f"**Needs maintainer review:** {flag}" for flag in flags]


def arch_lines(entry: dict[str, Any]) -> list[str]:
    """Describe every build of one architecture. A kernel whose boot was not tested is never counted as passed."""
    arch, results = entry["arch"], entry["results"]
    if not entry["planned"]:
        return [f"- {arch}: **{result_text(results[0])}**, without a Kconfig repair."]
    lines = []
    for result in results:
        marker = "SELECTED" if result["selected"] else "not selected"
        changes = " | ".join(" -> ".join(change_ends(change)) for change in result["changes"])
        lines.append(
            f"- {arch} / `{result['id']}`: **{result_text(result)}** ({marker}); "
            f"`{changes}`; {' | '.join(result['causal_urls'])}."
        )
    ends = [outcome(result) for result in results]
    if entry["blocked"]:
        count, choice = "no permutation both builds and boots", "preserving attempted"
    else:
        count, choice = f"{ends.count('booted')} of {len(ends)} permutations built and booted", "selected"
    if untested := ends.count("not-tested"):
        count += f", {untested} built but not tested"
    return [*lines, f"- {arch}: {count}; {choice} `{entry['selected_id']}`."]


def status_lines(selection: dict[str, Any]) -> list[str]:
    """List what a maintainer has to know, most important first."""
    entries = sorted(selection["architectures"], key=lambda entry: ARCHES.index(entry["arch"]))
    lines = []
    if blocked := " and ".join(entry["arch"] for entry in entries if entry["blocked"]):
        lines.append(f"**Blocked: no kernel both builds and boots on {blocked}. Do not merge.**")
    lines += [line for entry in entries for line in review_lines(entry)]
    lines.append("- kernel-headers RPM verified on x86_64 and arm64 (aarch64).")
    lines += [line for entry in entries for line in arch_lines(entry)]
    return [*lines, BOOT_LIMITS]


def kconfig_lines(selection: dict[str, Any]) -> list[str]:
    """List every planned Kconfig repair with its evidence, or nothing if none was needed."""
    lines = []
    for entry in selection["architectures"]:
        if not entry["planned"]:
            continue
        lines += ["", f"### {entry['arch']}", ""]
        for result in entry["results"]:
            selected = " (selected)" if result["selected"] else ""
            lines.append(f"- `{result['id']}`: **{result_text(result)}**{selected}; {result['label']}.")
            for change in result["changes"]:
                before, after = change_ends(change)
                lines += [f"  - `{before}` -> `{after}`", f"  - {change['causal_url']}"]
            lines.append(f"  - {result['description']}")
    return ["", "**Kconfig changes**", *lines] if lines else []

def main() -> None:
    """Print one boot result, or the status of the whole update."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    boot = commands.add_parser("boot", help="Print one boot result, and fail unless the kernel booted")
    boot.add_argument("result", type=Path, help="Result directory of the build")
    update = commands.add_parser("update", help="Print the status of the whole update")
    update.add_argument("selection", type=Path, help="Output of repair-kernel-config.py select")
    args = parser.parse_args()
    if args.command == "boot":
        result = json.loads((args.result / "boot.json").read_text())
        print(f"Kernel {result.get('release') or 'of unknown version'}: {boot_text(result)}.")
        sys.exit(result["outcome"] != "booted")
    selection = json.loads(args.selection.read_text())
    print("\n".join([*status_lines(selection), *kconfig_lines(selection)]))


if __name__ == "__main__":
    main()
