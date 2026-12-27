# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Plan and select evidence-backed Kconfig repair permutations."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import re
import subprocess
import tarfile
import tomllib
from http import HTTPStatus
from http.client import HTTPSConnection
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

REPO = "microsoft/CBL-Mariner-Linux-Kernel"
SYMBOL = r"[A-Za-z0-9_]+"
MAX_SYMBOLS = 20
MAX_KCONFIG_BYTES = 2_000_000
NATIVE_PREAMBLE_LINES = 2
NATIVE_PREAMBLE_LINES_WITH_FIND = 3
MAX_QUOTED_LINES = 20
RUNNERS = {"x86_64": "ubuntu-24.04", "aarch64": "ubuntu-24.04-arm"}
SHA = re.compile(r"[0-9a-f]{40}")
DECLARATION = re.compile(rf"(?m)^[ \t]*(?:menu)?config[ \t]+({SYMBOL})[ \t]*$")
UNSUPPORTED = re.compile(rf"Unsupported CONFIG_({SYMBOL}) in .*/configs/kernel-[\d.]+-([a-z0-9_]+)\.config\.orig:\d+")
PREP_END = re.compile(r"^error: Bad exit status from .* \(%prep\)$", re.MULTILINE)
VALUE_MISMATCH = re.compile(
    rf"Found CONFIG_({SYMBOL})=([ym]) after generation, had CONFIG_\1=(y|m|is not set) in Source tree"
)
UNSET_MISMATCH = re.compile(
    rf"Found # CONFIG_({SYMBOL}) is not set, after generation, had CONFIG_\1 ([ym]) in Source tree"
)
NEW_ASSIGNMENT = re.compile(rf"CONFIG_({SYMBOL})=([ym])")
NEW_UNSET = re.compile(rf"# CONFIG_({SYMBOL}) is not set")
PROCESSING_CONFIG = re.compile(r"Processing[ \t]+(\S+)[ \t]+\.\.\.")
PROCESSING_COMPLETE = re.compile(r"Processing[ \t]+(\S+)[ \t]+complete")
MISSING_CONFIGS_DIRECTORY = re.compile(
    r"find:[ \t]+\u2018/configs\u2019:[ \t]+No[ \t]+such[ \t]+file[ \t]+or[ \t]+directory"
)
RPM_FOOTER = re.compile(r"RPM build (?:warnings|errors):")
BUILD_ERROR = re.compile(r"(?i)\berror:|\*\*\*")
MODULE_GATE = re.compile(rf"depends on ({SYMBOL}) \|\| !\1")
KCONFIG_IF = re.compile(rf"if ({SYMBOL})")


class Source(NamedTuple):
    """Location of a diagnosed symbol across the two kernel sources."""

    path: str
    old: str
    target: str


class ConfigChange(NamedTuple):
    """One exact line edit in an architecture's distro Kconfig."""

    symbol: str
    before: str
    after: str
    kind: str
    description: str
    causal_commit: str

    def record(self) -> dict[str, str]:
        """Render a stable JSON-compatible change record."""
        return {
            "symbol": self.symbol,
            "before": self.before,
            "after": self.after,
            "kind": self.kind,
            "description": self.description,
            "causal_commit": self.causal_commit,
            "causal_url": f"https://github.com/{REPO}/commit/{self.causal_commit}",
        }


class NewItem(NamedTuple):
    """One exact generated assignment reported for a new target Kconfig symbol."""

    symbol: str
    value: str
    line: str


class RepairOption(NamedTuple):
    """One mutually exclusive repair for a diagnosed Kconfig mismatch."""

    symbol: str
    kind: str
    label: str
    description: str
    changes: tuple[ConfigChange, ...]

    @property
    def preference_rank(self) -> int:
        """Prefer generated values over policy-preserving dependency changes."""
        return 0 if self.kind == "generated" else 1


def mismatch_values(report: str) -> dict[str, tuple[str, str]]:
    """Parse exact, distinct generated/requested value pairs."""
    values = {}
    for line in report.strip().splitlines():
        if match := VALUE_MISMATCH.fullmatch(line):
            symbol, generated, requested = match.groups()
        elif match := UNSET_MISMATCH.fullmatch(line):
            symbol, requested = match.groups()
            generated = "is not set"
        else:
            raise ValueError("Unrecognized Kconfig mismatch; refusing to guess a fix")
        if symbol in values or generated == requested:
            raise ValueError("Unrecognized Kconfig mismatch; refusing to guess a fix")
        values[symbol] = (requested, generated)
    if not values or len(values) > MAX_SYMBOLS:
        raise ValueError("Missing or too many Kconfig mismatch diagnostics")
    return values


def new_item_values(report: str) -> list[NewItem]:
    """Parse one or more exact generated assignments under a native wrapper."""
    items = []
    seen: dict[str, str] = {}
    lines = report.splitlines()
    if not lines:
        raise ValueError("Missing generated new-Kconfig assignments")
    for line in lines:
        if match := NEW_ASSIGNMENT.fullmatch(line):
            symbol, value = match.groups()
        elif match := NEW_UNSET.fullmatch(line):
            (symbol,) = match.groups()
            value = "is not set"
        else:
            raise ValueError("Unrecognized new Kconfig item; refusing to infer a fix")
        if symbol in seen:
            raise ValueError(f"Duplicate or conflicting new Kconfig item CONFIG_{symbol}")
        seen[symbol] = value
        items.append(NewItem(symbol, value, line))
    if len(items) > MAX_SYMBOLS:
        raise ValueError("Too many generated new-Kconfig assignments")
    return items


def validate_native_processing_preamble(report: str, arch: str) -> None:
    """Accept only the bounded native process_configs.sh status preamble."""
    lines = [line.strip(" \t") for line in report.splitlines() if line.strip(" \t")]
    if (
        len(lines) not in {NATIVE_PREAMBLE_LINES, NATIVE_PREAMBLE_LINES_WITH_FIND}
        or (start := PROCESSING_CONFIG.fullmatch(lines[0])) is None
    ):
        raise ValueError("Unexpected native Kconfig processing preamble")
    config = start[1]
    expected_config = re.compile(
        rf"\S+/configs/kernel-[0-9]+(?:\.[0-9]+)+-{re.escape(arch)}\.config"
    )
    if expected_config.fullmatch(config) is None:
        raise ValueError(f"Unexpected native Kconfig processing path for {arch}")
    complete_index = NATIVE_PREAMBLE_LINES - 1
    if len(lines) == NATIVE_PREAMBLE_LINES_WITH_FIND:
        if MISSING_CONFIGS_DIRECTORY.fullmatch(lines[1]) is None:
            raise ValueError("Unexpected native Kconfig processing diagnostic")
        complete_index = NATIVE_PREAMBLE_LINES_WITH_FIND - 1
    complete = PROCESSING_COMPLETE.fullmatch(lines[complete_index])
    if complete is None:
        raise ValueError("Missing native Kconfig processing completion")
    if complete[1] != config:
        raise ValueError("Mismatched native Kconfig processing paths")


def split_native_new_items(
    block: str,
    symbol_block: str,
    wrapper: str,
) -> tuple[str, list[NewItem]]:
    """Split one exact native new-item wrapper from preceding diagnostics."""
    marker = "Found unset config items"
    marker_count = block.count(marker)
    exact_count = block.count(wrapper)
    if marker_count == 0:
        if "Found misconfigured config" in block:
            raise ValueError("Unexpected Kconfig policy wrapper; refusing to infer a repair")
        return symbol_block, []
    if exact_count == 0:
        raise ValueError("Unexpected Kconfig policy wrapper; refusing to infer a repair")
    if marker_count != 1 or exact_count != 1:
        raise ValueError("Duplicate or malformed Kconfig policy wrapper")
    prefix, separator, report = symbol_block.partition(wrapper)
    if not separator:
        raise ValueError("Unexpected Kconfig policy wrapper; refusing to infer a repair")
    return prefix, new_item_values(report)


def kconfig_report(log: str) -> str | None:
    """Return what the last native Kconfig check printed before it failed RPM %prep, if it did."""
    starts = list(re.finditer(r"(?m)^\+ \./process_configs\.sh -w -n -c [\d.]+\s*$", log))
    end = PREP_END.search(log, starts[-1].end()) if starts else None
    return log[starts[-1].end() : end.start()] if end else None


def refused_lines(log: str) -> list[str]:
    """Pick the lines of a failed build log that a person needs when the planner refuses to repair it."""
    report = kconfig_report(log)
    if report is None:
        lines = [line for line in log.splitlines() if BUILD_ERROR.search(line)] or log.splitlines()[-10:]
    else:
        noise = (PROCESSING_CONFIG, PROCESSING_COMPLETE, MISSING_CONFIGS_DIRECTORY, RPM_FOOTER)
        lines = [line for line in report.splitlines() if not any(row.fullmatch(line.strip()) for row in noise)]
    lines = [line.rstrip() for line in lines if line.strip()]
    if len(lines) > MAX_QUOTED_LINES:
        return [*lines[:MAX_QUOTED_LINES], f"... and {len(lines) - MAX_QUOTED_LINES} more in build.log"]
    return lines


def diagnose(log: str, arch: str) -> tuple[set[str], dict[str, tuple[str, str]], list[NewItem]]:
    """Identify native removals, new generated items, and tristate mismatches."""
    block = kconfig_report(log)
    if block is None:
        raise ValueError("No matching process_configs.sh failure in RPM %prep")
    block = re.sub(r"(?m)^(?:RPM build (?:warnings|errors):[ \t]*\n(?:[ \t]*\n)*)+[ \t]*\Z", "", block)
    kconfig_arch = "arm64" if arch == "aarch64" else arch
    mismatch_heading = f"Error: Mismatches found in configuration files for {kconfig_arch} {arch}\n"
    symbol_block, mismatch_header, mismatch = block.partition(mismatch_heading)
    unset_wrapper = (
        f"Found unset config items in {kconfig_arch} {arch}, "
        "please set them to an appropriate value\n"
    )
    symbol_block, new_items = split_native_new_items(block, symbol_block, unset_wrapper)
    values = mismatch_values(mismatch) if mismatch_header else {}
    if "Mismatches found" in symbol_block:
        raise ValueError("Unexpected Kconfig mismatch header")
    header = re.search(rf"(?m)^Unknown Kconfig symbols in {kconfig_arch} {arch}:$", symbol_block)
    if header is None:
        if values or new_items:
            if symbol_block.strip():
                validate_native_processing_preamble(symbol_block, arch)
            return set(), values, new_items
        raise ValueError("No matching native unsupported-symbol report")
    preamble = symbol_block[: header.start()]
    if preamble.strip():
        validate_native_processing_preamble(preamble, arch)
    matches = [UNSUPPORTED.fullmatch(line) for line in symbol_block[header.end() :].splitlines() if line.strip()]
    if not matches or any(match is None or match[2] != arch for match in matches):
        raise ValueError("No unambiguous native unsupported-symbol diagnostics")
    symbols = {match[1] for match in matches if match is not None}
    new_symbols = {item.symbol for item in new_items}
    if (
        len(symbols) + len(values) + len(new_items) > MAX_SYMBOLS
        or symbols.intersection(values)
        or symbols.intersection(new_symbols)
        or values.keys() & new_symbols
    ):
        raise ValueError("Too many or conflicting Kconfig diagnostics for automatic repair")
    return symbols, values, new_items


def definition_paths(revision: str, symbols: set[str]) -> dict[str, str]:
    """Find canonical Kconfig paths for symbols present at one endpoint."""
    paths: dict[str, str] = {}
    if not symbols:
        return paths
    connection = HTTPSConnection("codeload.github.com", timeout=30)
    connection.request("GET", f"/{REPO}/tar.gz/{revision}")
    with connection.getresponse() as response:
        if response.status != HTTPStatus.OK:
            raise ValueError(f"Cannot read old source archive: HTTP {response.status}")
        with tarfile.open(fileobj=response, mode="r|gz") as archive:
            for member in archive:
                path = member.name.partition("/")[2]
                if not member.isfile() or not re.fullmatch(
                    r"(?:[A-Za-z0-9_.-]+/)*Kconfig(?:\.[A-Za-z0-9_.-]+)?", path
                ):
                    continue
                stream = archive.extractfile(member)
                if stream is None or member.size > MAX_KCONFIG_BYTES:
                    raise ValueError(f"Cannot inspect {path}")
                for symbol in set(DECLARATION.findall(stream.read().decode())) & symbols:
                    if symbol in paths:
                        raise ValueError(f"Multiple definitions of CONFIG_{symbol} at {revision}")
                    paths[symbol] = path
    return paths


def old_definition_paths(revision: str, symbols: set[str]) -> dict[str, str]:
    """Require canonical paths in the old endpoint."""
    paths = definition_paths(revision, symbols)
    if paths.keys() != symbols:
        raise ValueError(f"No old declaration for {sorted(symbols - paths.keys())}")
    return paths


def api(endpoint: str, *fields: str) -> str:
    """Make a bounded GET against the fixed upstream repository."""
    return subprocess.check_output(
        ["gh", "api", "-X", "GET", f"repos/{REPO}/{endpoint}", *fields],
        text=True,
        timeout=45,
    )


def reachable(commit: str, revision: str) -> bool:
    """Check ancestry without assuming the two rolling tags share a linear history."""
    return commit == revision or (
        api(f"compare/{commit}...{revision}", "-f", "per_page=1", "--jq", ".status")
    ).strip() in {"ahead", "identical"}


def path_patches(path: str, target: str) -> Iterator[tuple[str, str, str]]:
    """Yield available patches from a bounded search of target path history."""
    history = json.loads(api("commits", "-f", f"sha={target}", "-f", f"path={path}", "-f", "per_page=30"))
    for item in history:
        commit = item["sha"]
        if not SHA.fullmatch(commit):
            raise ValueError("Invalid upstream history commit ID")
        files = json.loads(api(f"commits/{commit}", "--jq", ".files"))
        details = next((file.get("patch") for file in files if file["filename"] == path), None)
        if details:
            yield commit, item["commit"]["message"], details


def source_content(path: str, revision: str) -> str:
    """Read a canonical source file at an immutable endpoint."""
    return api(f"contents/{path}", "-f", f"ref={revision}", "-H", "Accept: application/vnd.github.raw+json")


def causal_change(symbol: str, path: str, old: str, target: str) -> tuple[str | None, str]:
    """Find a causal removal or same-hunk rename in the target source history."""
    target_symbols = set(DECLARATION.findall(source_content(path, target)))
    if symbol in target_symbols:
        raise ValueError(f"CONFIG_{symbol} still exists at the target")
    for commit, message, details in path_patches(path, target):
        old_decl = rf"^-[ \t]*(?:menu)?config[ \t]+{re.escape(symbol)}[ \t]*$"
        if not re.search(old_decl, details, re.MULTILINE):
            continue
        rename = re.search(
            old_decl + rf"\n\+[ \t]*(?:menu)?config[ \t]+({SYMBOL})[ \t]*$",
            details,
            re.MULTILINE,
        )
        if not reachable(commit, target) or reachable(commit, old):
            continue
        if rename:
            if rename[1] not in target_symbols or "rename" not in message.lower():
                raise ValueError(f"Cannot verify replacement for CONFIG_{symbol}")
            return rename[1], commit
        return None, commit
    raise ValueError(f"No verified causal commit in bounded history for CONFIG_{symbol}")


def definition(content: str, symbol: str) -> set[str]:
    """Read the direct properties of a unique Kconfig declaration."""
    blocks = re.findall(rf"(?m)^(?:menu)?config {symbol}[ \t]*\n((?:[ \t]+[^\n]*\n|\n)*)", content)
    if len(blocks) != 1:
        raise ValueError(f"Missing or ambiguous canonical CONFIG_{symbol} declaration")
    return {line.strip() for line in blocks[0].splitlines()}


def config_line(symbol: str, value: str) -> str:
    """Render a tristate assignment in the distro config."""
    return f"# CONFIG_{symbol} is not set" if value == "is not set" else f"CONFIG_{symbol}={value}"


def integer_field(value: object, field: str) -> int:
    """Validate an integer stored in a JSON record."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{field} must be an integer")
    return value


def string_list_field(value: object, field: str) -> list[str]:
    """Validate a list of strings stored in a JSON record."""
    if not isinstance(value, list):
        raise TypeError(f"{field} must be a list")
    result = []
    for item in value:
        if not isinstance(item, str):
            raise TypeError(f"{field} entries must be strings")
        result.append(item)
    return result


def record_list_field(value: object, field: str) -> list[dict[str, object]]:
    """Validate string-keyed records stored in JSON."""
    if not isinstance(value, list):
        raise TypeError(f"{field} must be a list")
    result = []
    for item in value:
        if not isinstance(item, dict):
            raise TypeError(f"{field} entries must be objects")
        record: dict[str, object] = {}
        for key, item_value in item.items():
            if not isinstance(key, str):
                raise TypeError(f"{field} keys must be strings")
            record[key] = item_value
        result.append(record)
    return result


def string_field(value: object, field: str) -> str:
    """Validate a string stored in a JSON record."""
    if not isinstance(value, str) or not value:
        raise TypeError(f"{field} must be a nonempty string")
    return value


def enclosing_symbols(content: str, symbol: str) -> set[str]:
    """Return simple Kconfig symbol scopes enclosing one declaration."""
    scopes: list[str] = []
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("if "):
            match = KCONFIG_IF.fullmatch(stripped)
            scopes.append(match[1] if match else "")
            continue
        if stripped.startswith("endif"):
            if scopes:
                scopes.pop()
            continue
        if re.fullmatch(rf"(?:menu)?config {symbol}[ \t]*", stripped):
            return {scope for scope in scopes if scope}
    raise ValueError(f"Missing canonical CONFIG_{symbol} declaration while resolving Kconfig scope")


def mismatch_evidence(symbol: str, source: Source) -> tuple[str, set[str], set[str]]:
    """Find the immutable commit that introduced the target declaration change."""
    path, old, target = source
    old_content = source_content(path, old)
    old_props = definition(old_content, symbol)
    target_content = source_content(path, target)
    target_props = definition(target_content, symbol)
    changed = {
        line
        for line in target_props - old_props
        if line.startswith(("depends on ", "def_tristate ", "default ", "tristate "))
    }
    changed = {
        line
        for line in changed
        if sum(row.strip() == line for row in target_content.splitlines()) == 1
    }
    for commit, _, patch in path_patches(path, target):
        added = {line[1:].strip() for line in patch.splitlines() if line.startswith("+")}
        if not (evidence := added & changed) or not reachable(commit, target) or reachable(commit, old):
            continue
        verified_gates = {
            match[1]
            for line in evidence
            if (match := MODULE_GATE.fullmatch(line))
        }
        old_types = {line for line in old_props if line.startswith("bool ")}
        target_types = {line for line in target_props if line.startswith("tristate ")}
        if old_types and target_types:
            old_prompt = {line.partition(" ")[2] for line in old_types}
            target_prompt = {line.partition(" ")[2] for line in target_types}
            if old_prompt == target_prompt:
                verified_gates.update(
                    enclosing_symbols(old_content, symbol)
                    & enclosing_symbols(target_content, symbol)
                )
        return commit, evidence, verified_gates
    raise ValueError(f"No verified causal commit in bounded history for CONFIG_{symbol} mismatch")


def new_item_evidence(item: NewItem, path: str, old: str, target: str) -> str:
    """Verify an exact generated addition and locate the immutable introducing commit."""
    target_content = source_content(path, target)
    props = definition(target_content, item.symbol)
    default_value = "n" if item.value == "is not set" else item.value
    bool_types = {line for line in props if line.startswith(("bool ", "def_bool "))}
    tristate_types = {line for line in props if line.startswith(("tristate ", "def_tristate "))}
    if not bool_types and not tristate_types:
        raise ValueError(f"CONFIG_{item.symbol} lacks a verified bool or tristate declaration")
    if item.value == "m" and bool_types and not tristate_types:
        raise ValueError(f"CONFIG_{item.symbol}=m is incompatible with its bool declaration")
    if f"default {default_value}" not in props:
        raise ValueError(
            f"Generated CONFIG_{item.symbol}={item.value} is not its verified direct target default"
        )
    for commit, _, patch in path_patches(path, target):
        added = {line[1:].strip() for line in patch.splitlines() if line.startswith("+")}
        if (
            f"config {item.symbol}" not in added
            or f"default {default_value}" not in added
            or not reachable(commit, target)
            or reachable(commit, old)
        ):
            continue
        return commit
    raise ValueError(f"No verified causal commit in bounded history for new CONFIG_{item.symbol}")


def mismatch_options(text: str, symbol: str, values: tuple[str, str], arch: str, source: Source) -> list[RepairOption]:
    """Enumerate generated and evidence-backed preserve-original-mode choices."""
    requested, generated = values
    before = config_line(symbol, requested)
    if text.splitlines().count(before) != 1:
        raise ValueError(f"Unexpected starting value of CONFIG_{symbol}")
    commit, _, verified_gates = mismatch_evidence(symbol, source)
    generated_change = ConfigChange(
        symbol,
        before,
        config_line(symbol, generated),
        "generated",
        f"accept Kconfig-generated CONFIG_{symbol}={generated} for {arch}",
        commit,
    )
    options = [
        RepairOption(
            symbol,
            "generated",
            f"{symbol}=generated-{generated}",
            f"Accept the generated value `CONFIG_{symbol}={generated}`.",
            (generated_change,),
        )
    ]
    gates = sorted(verified_gates)
    if len(gates) == 1 and gates[0] != symbol and (requested, generated) == ("y", "m"):
        gate = gates[0]
        gate_before = f"CONFIG_{gate}=m"
        if text.splitlines().count(gate_before) == 1:
            preserve_change = ConfigChange(
                gate,
                gate_before,
                f"CONFIG_{gate}=y",
                "preserve",
                (
                    f"promote CONFIG_{gate}=m to y to preserve "
                    f"CONFIG_{symbol}=y after its verified new module gate"
                ),
                commit,
            )
            options.append(
                RepairOption(
                    symbol,
                    "preserve",
                    f"{symbol}=preserve-y-via-{gate}",
                    (
                        f"Preserve `CONFIG_{symbol}=y` with the minimal verified "
                        f"dependency promotion `CONFIG_{gate}=m` -> `y`."
                    ),
                    (preserve_change,),
                )
            )
    return options


def new_item_changes(
    text: str,
    items: Sequence[NewItem],
    paths: Mapping[str, str],
    arch: str,
    revisions: tuple[str, str],
) -> list[ConfigChange]:
    """Plan exact additions for verified target-generated Kconfig defaults."""
    old, target = revisions
    changes = []
    for item in items:
        entry = re.compile(
            rf"(?m)^(?:# CONFIG_{re.escape(item.symbol)} is not set|CONFIG_{re.escape(item.symbol)}=)"
        )
        if entry.search(text):
            raise ValueError(f"CONFIG_{item.symbol} unexpectedly exists in the source config")
        if item.symbol not in paths:
            raise ValueError(f"No unique target declaration for new CONFIG_{item.symbol}")
        commit = new_item_evidence(item, paths[item.symbol], old, target)
        changes.append(
            ConfigChange(
                item.symbol,
                "",
                item.line,
                "generated-addition",
                (
                    f"add Kconfig-generated {item.line} for {arch} after verifying "
                    f"its target {paths[item.symbol]} default"
                ),
                commit,
            )
        )
    return changes


def fixed_changes(
    text: str,
    symbols: set[str],
    paths: dict[str, str],
    arch: str,
    revisions: tuple[str, str],
) -> list[ConfigChange]:
    """Plan deterministic removals and verified renames."""
    old, target = revisions
    changes = []
    for symbol in sorted(symbols):
        entry = re.compile(rf"(?m)^(?:# CONFIG_{symbol} is not set|CONFIG_{symbol}=([my]))$")
        matches = list(entry.finditer(text))
        if len(matches) != 1:
            raise ValueError(f"Expected exactly one tristate entry for CONFIG_{symbol}")
        before = matches[0].group(0)
        value = matches[0][1]
        replacement, commit = causal_change(symbol, paths[symbol], old, target)
        if replacement is None:
            if value:
                raise ValueError(f"Refusing to remove enabled CONFIG_{symbol} without a verified rename")
            changes.append(
                ConfigChange(
                    symbol,
                    before,
                    "",
                    "fixed",
                    f"remove disabled CONFIG_{symbol} on {arch} after verified upstream removal",
                    commit,
                )
            )
        else:
            if not value or re.search(rf"(?m)^(?:# )?CONFIG_{replacement}(?:=| is not set$)", text):
                raise ValueError(f"Cannot preserve CONFIG_{symbol} state unambiguously")
            mode = "module" if value == "m" else "built-in"
            changes.append(
                ConfigChange(
                    symbol,
                    before,
                    f"CONFIG_{replacement}={value}",
                    "fixed",
                    f"rename CONFIG_{symbol} to CONFIG_{replacement}, preserving {mode} mode on {arch}",
                    commit,
                )
            )
    return changes


def unique_config_changes(changes: Sequence[ConfigChange]) -> list[ConfigChange]:
    """Deduplicate identical edits while retaining distinct additions."""
    unique = []
    by_before: dict[str, ConfigChange] = {}
    additions_by_symbol: dict[str, str] = {}
    addition_lines: set[str] = set()
    for change in changes:
        if not change.before:
            if not change.after:
                raise ValueError(f"Empty config change for CONFIG_{change.symbol}")
            prior_after = additions_by_symbol.get(change.symbol)
            if prior_after is not None and prior_after != change.after:
                raise ValueError(f"Conflicting config additions for CONFIG_{change.symbol}")
            additions_by_symbol[change.symbol] = change.after
            if change.after not in addition_lines:
                unique.append(change)
                addition_lines.add(change.after)
            continue
        prior = by_before.get(change.before)
        if prior is not None:
            if prior.after != change.after:
                raise ValueError(f"Conflicting config changes for `{change.before}`")
            continue
        by_before[change.before] = change
        unique.append(change)
    return unique


def replace_config_lines(lines: list[str], changes: Sequence[ConfigChange]) -> None:
    """Apply exact replacements and removals to existing config lines."""
    for change in changes:
        if not change.before:
            continue
        indexes = [index for index, line in enumerate(lines) if line == change.before]
        if len(indexes) != 1:
            raise ValueError(f"Expected exactly one config line: `{change.before}`")
        index = indexes[0]
        if change.after:
            lines[index] = change.after
        else:
            del lines[index]


def append_config_additions(lines: list[str], changes: Sequence[ConfigChange]) -> None:
    """Append distinct new assignments after proving they are absent."""
    for change in changes:
        if not change.before:
            existing = re.compile(
                rf"(?:# CONFIG_{re.escape(change.symbol)} is not set|CONFIG_{re.escape(change.symbol)}=)"
            )
            if any(existing.fullmatch(line) or existing.match(line) for line in lines):
                raise ValueError(f"CONFIG_{change.symbol} unexpectedly exists before addition")
            lines.append(change.after)


def apply_changes(text: str, changes: Sequence[ConfigChange]) -> tuple[str, list[ConfigChange]]:
    """Apply exact edits once, preserving every distinct generated addition."""
    unique = unique_config_changes(changes)
    lines = text.splitlines()
    trailing_newline = text.endswith("\n")
    replace_config_lines(lines, unique)
    append_config_additions(lines, unique)
    updated = "\n".join(lines)
    if trailing_newline:
        updated += "\n"
    return updated, unique


def option_choices(
    text: str,
    fixed: Sequence[ConfigChange],
    options: Sequence[RepairOption],
) -> list[RepairOption]:
    """Deduplicate equivalent alternatives before taking the Cartesian product."""
    base, _ = apply_changes(text, fixed)
    by_config: dict[str, RepairOption] = {}
    for option in sorted(options, key=lambda row: (row.preference_rank, row.label)):
        updated, _ = apply_changes(base, option.changes)
        previous = by_config.get(updated)
        if previous is None or option.preference_rank < previous.preference_rank:
            by_config[updated] = option
    return sorted(by_config.values(), key=lambda row: (row.preference_rank, row.label))


def combine_permutations(
    text: str,
    arch: str,
    fixed: Sequence[ConfigChange],
    choices: Mapping[str, Sequence[RepairOption]],
    cap: int,
) -> list[dict[str, object]]:
    """Build, deduplicate, label, and cap the Cartesian repair product."""
    if cap < 1:
        raise ValueError("Kconfig permutation cap must be positive")
    deduplicated = {
        symbol: option_choices(text, fixed, alternatives)
        for symbol, alternatives in sorted(choices.items())
    }
    combinations = itertools.product(*(deduplicated[symbol] for symbol in deduplicated)) if deduplicated else [()]
    by_config: dict[str, dict[str, object]] = {}
    for selected in combinations:
        changes = [*fixed, *(change for option in selected for change in option.changes)]
        config, unique_changes = apply_changes(text, changes)
        if config in by_config:
            continue
        preserve_count = sum(option.kind == "preserve" for option in selected)
        addition_labels = [f"add {change.after}" for change in fixed if not change.before]
        option_labels = [option.label for option in selected]
        label = "; ".join([*addition_labels, *option_labels] or ["fixed upstream repairs only"])
        digest = hashlib.sha256(config.encode()).hexdigest()[:10]
        kind_label = (
            "generated"
            if selected and preserve_count == 0
            else "preserve"
            if selected and preserve_count == len(selected)
            else "mixed"
            if selected
            else "fixed"
        )
        record: dict[str, object] = {
            "arch": arch,
            "label": label,
            "description": "; ".join(change.description for change in unique_changes),
            "changes": [change.record() for change in unique_changes],
            "causal_urls": sorted(
                {f"https://github.com/{REPO}/commit/{change.causal_commit}" for change in unique_changes}
            ),
            "config_text": config,
            "option_kinds": [option.kind for option in selected],
            "preserve_count": preserve_count,
            "change_count": len(unique_changes),
            "id": f"{arch}-p00-{kind_label}-{digest}",
        }
        by_config[config] = record
        if len(by_config) > cap:
            raise ValueError(
                f"{arch}: {len(by_config)} unique Kconfig permutations exceed the configured cap {cap}; "
                "maintainer review required"
            )
    records = sorted(
        by_config.values(),
        key=lambda row: (
            integer_field(row["preserve_count"], "preserve_count"),
            integer_field(row["change_count"], "change_count"),
            str(row["label"]),
            str(row["id"]),
        ),
    )
    for index, record in enumerate(records, start=1):
        current = str(record["id"])
        record["id"] = current.replace("-p00-", f"-p{index:02d}-", 1)
    return records


def plan_arch(
    log: Path,
    config: Path,
    arch: str,
    revisions: tuple[str, str],
    cap: int,
) -> list[dict[str, object]]:
    """Plan all bounded repairs for one failed native architecture."""
    old, target = revisions
    symbols, mismatches, new_items = diagnose(log.read_text(errors="replace"), arch)
    old_symbols = symbols | mismatches.keys()
    new_symbols = {item.symbol for item in new_items}
    paths = definition_paths(old, old_symbols | new_symbols)
    missing_old = old_symbols - paths.keys()
    if missing_old:
        raise ValueError(f"No old declaration for {sorted(missing_old)}")
    unexpected_old = new_symbols & paths.keys()
    if unexpected_old:
        raise ValueError(f"New Kconfig items unexpectedly exist at the old endpoint: {sorted(unexpected_old)}")
    new_paths = definition_paths(target, new_symbols)
    missing_target = new_symbols - new_paths.keys()
    if missing_target:
        raise ValueError(f"No unique target declaration for {sorted(missing_target)}")
    text = config.read_text()
    fixed = [
        *fixed_changes(text, symbols, paths, arch, revisions),
        *new_item_changes(text, new_items, new_paths, arch, revisions),
    ]
    choices = {
        symbol: mismatch_options(text, symbol, values, arch, Source(paths[symbol], old, target))
        for symbol, values in sorted(mismatches.items())
    }
    return combine_permutations(text, arch, fixed, choices, cap)


def policy_cap(path: Path) -> int:
    """Read the bounded Kconfig fan-out policy."""
    policy = tomllib.loads(path.read_text())["retry"]
    cap = policy["max-permutations"]
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        raise ValueError("retry.max-permutations must be a positive integer")
    return cap


def parse_arch_plans(values: Sequence[str]) -> dict[str, Path]:
    """Parse ARCH=PATH selector arguments, one plan per architecture."""
    plans: dict[str, Path] = {}
    for value in values:
        arch, separator, raw_path = value.partition("=")
        if separator != "=" or arch not in RUNNERS or not raw_path:
            raise ValueError(f"Expected ARCH=PATH for one of {sorted(RUNNERS)}, got {value!r}")
        if arch in plans:
            raise ValueError(f"Duplicate Kconfig permutation plan for {arch}")
        plans[arch] = Path(raw_path)
    return plans


def write_plan(
    output_dir: Path,
    permutations: Sequence[dict[str, object]],
    cap: int,
    summary: Path | None,
) -> dict[str, object]:
    """Persist one architecture's permutation configs and matrix manifest."""
    if len(permutations) > cap:
        raise ValueError(
            f"{len(permutations)} unique Kconfig permutations exceed the configured cap {cap}; "
            "maintainer review required"
        )
    matrix = []
    manifest_rows = []
    for record in permutations:
        permutation_id = str(record["id"])
        arch = str(record["arch"])
        directory = output_dir / arch / permutation_id
        directory.mkdir(parents=True, exist_ok=True)
        config_name = f"6.18-{arch}-azl.config"
        config_path = directory / config_name
        config_path.write_text(str(record["config_text"]))
        config_relative = config_path.relative_to(output_dir).as_posix()
        changes = record_list_field(record["changes"], f"{permutation_id}.changes")
        change_summary = " | ".join(
            f"{change['before'] or '<absent>'} -> {change['after'] or '<removed>'}" for change in changes
        )
        causal_summary = " | ".join(string_list_field(record["causal_urls"], f"{permutation_id}.causal_urls"))
        row = {
            **{key: value for key, value in record.items() if key != "config_text"},
            "config_path": config_relative,
        }
        (directory / "permutation.json").write_text(json.dumps(row, indent=2, sort_keys=True) + "\n")
        (directory / "notes.md").write_text(
            f"## {permutation_id}\n\n"
            f"- Architecture: `{arch}`\n"
            f"- Label: {record['label']}\n"
            f"- Exact changes: {change_summary}\n"
            f"- Causal commits: {causal_summary}\n"
            f"- Description: {record['description']}\n"
        )
        manifest_rows.append(row)
        matrix.append(
            {
                "arch": arch,
                "runner": RUNNERS[arch],
                "permutation_id": permutation_id,
                "label": str(record["label"]),
                "change_summary": change_summary,
                "causal_summary": causal_summary,
                "config_path": config_relative,
            }
        )
    manifest: dict[str, object] = {
        "version": 1,
        "cap": cap,
        "permutation_count": len(manifest_rows),
        "permutations": manifest_rows,
        "matrix": matrix,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    if summary is not None:
        with summary.open("a") as stream:
            stream.write("## Kconfig permutations\n\n")
            stream.write("| Permutation | Architecture | Exact config changes | Causal commit |\n")
            stream.write("|---|---|---|---|\n")
            for row in matrix:
                change_summary = str(row["change_summary"]).replace(" | ", "<br>")
                causal_summary = str(row["causal_summary"]).replace(" | ", "<br>")
                stream.write(
                    f"| `{row['permutation_id']}` | `{row['arch']}` | "
                    f"{change_summary} | {causal_summary} |\n"
                )
    return manifest


def selection_key(permutation: dict[str, object]) -> tuple[int, int, str]:
    """Select the deterministic least-invasive generated-value permutation."""
    return (
        integer_field(permutation["preserve_count"], "preserve_count"),
        integer_field(permutation["change_count"], "change_count"),
        str(permutation["id"]),
    )


def boot_result(result_dir: Path) -> dict[str, object]:
    """Read how a built kernel booted. Without a usable record nobody knows, and that is not a pass."""
    try:
        boot = json.loads((result_dir / "boot.json").read_text())
    except (OSError, ValueError):
        boot = None
    if not isinstance(boot, dict) or boot.get("outcome") not in {"booted", "failed", "not-tested"}:
        return {"outcome": "not-tested", "reason": "its build left no boot result"}
    return boot


def select_permutations(
    permutations: Sequence[dict[str, object]],
    statuses: dict[str, str],
    boots: Mapping[str, dict[str, object]],
) -> dict[str, object]:
    """Choose one concrete config from complete outcomes. A kernel that failed to boot does not count as passed."""
    if set(statuses) != {str(row["id"]) for row in permutations}:
        missing = {str(row["id"]) for row in permutations} - set(statuses)
        extra = set(statuses) - {str(row["id"]) for row in permutations}
        raise ValueError(f"Incomplete Kconfig permutation results; missing={sorted(missing)}, extra={sorted(extra)}")
    if not permutations:
        raise ValueError("Cannot select from an empty Kconfig permutation set")
    invalid = set(statuses.values()) - {"passed", "failed"}
    if invalid:
        raise ValueError(f"Invalid Kconfig permutation statuses: {sorted(invalid)}")
    built = [dict(row) for row in permutations if statuses[str(row["id"])] == "passed"]
    usable = [row for row in built if boots[str(row["id"])]["outcome"] != "failed"]
    selected = min(usable or built or permutations, key=selection_key)
    results = [
        {
            **dict(row),
            "status": statuses[str(row["id"])],
            "boot": boots.get(str(row["id"])),
            "selected": str(row["id"]) == str(selected["id"]),
        }
        for row in permutations
    ]
    return {
        "selected_id": selected["id"],
        "selected_config_path": selected["config_path"],
        "blocked": not usable,
        "results": results,
    }


def load_plan_manifest(arch: str, manifest_path: Path) -> list[dict[str, object]]:
    """Validate and return one architecture's complete permutation manifest."""
    manifest = json.loads(manifest_path.read_text())
    if not isinstance(manifest, dict):
        raise TypeError("Invalid Kconfig permutation manifest")
    if manifest.get("version") != 1:
        raise ValueError("Unsupported Kconfig permutation manifest version")
    cap = integer_field(manifest.get("cap"), "manifest.cap")
    permutations = record_list_field(manifest.get("permutations"), "manifest.permutations")
    if not 1 <= len(permutations) <= cap:
        raise ValueError(f"Invalid Kconfig permutation cap or manifest count for {arch}")
    if integer_field(manifest.get("permutation_count"), "manifest.permutation_count") != len(permutations):
        raise ValueError("Kconfig permutation manifest count does not match its entries")
    permutation_ids = [string_field(row.get("id"), "manifest.permutation.id") for row in permutations]
    if len(set(permutation_ids)) != len(permutation_ids):
        raise ValueError("Kconfig permutation manifest contains missing or duplicate IDs")
    if {string_field(row.get("arch"), "manifest.permutation.arch") for row in permutations} != {arch}:
        raise ValueError(f"Kconfig permutation manifest for {arch} contains another architecture")
    return permutations


def permutation_result_status(
    row: dict[str, object],
    manifest_path: Path,
    results_root: Path,
    attempt: str,
) -> str:
    """Validate one complete result artifact and return its status."""
    permutation_id = string_field(row.get("id"), "manifest.permutation.id")
    arch = string_field(row.get("arch"), "manifest.permutation.arch")
    result_dir = results_root / f"kernel-permutation-result-{attempt}-{permutation_id}"
    status_path = result_dir / "status"
    metadata_path = result_dir / "permutation.json"
    config_path = result_dir / "repaired.config"
    notes_path = result_dir / "notes.md"
    if not all(path.is_file() for path in (status_path, metadata_path, config_path, notes_path)):
        raise ValueError(f"Missing complete result artifact for {arch} permutation {permutation_id}")
    if json.loads(metadata_path.read_text()) != row:
        raise ValueError(f"Permutation artifact metadata mismatch for {permutation_id}")
    relative_config = Path(string_field(row.get("config_path"), "manifest.permutation.config_path"))
    planned_config = (manifest_path.parent / relative_config).resolve()
    if relative_config.is_absolute() or not planned_config.is_relative_to(manifest_path.parent.resolve()):
        raise ValueError(f"Invalid permutation config path for {permutation_id}")
    if not planned_config.is_file() or planned_config.read_bytes() != config_path.read_bytes():
        raise ValueError(f"Permutation config artifact mismatch for {permutation_id}")
    if not notes_path.read_text().strip():
        raise ValueError(f"Permutation notes are missing for {permutation_id}")
    status = status_path.read_text().strip()
    build_log = result_dir / "build.log"
    if status == "failed" and (not build_log.is_file() or not build_log.read_bytes()):
        raise ValueError(f"Failed permutation build log is missing for {permutation_id}")
    return status


def initial_status(probe: Path, arch: str) -> str:
    """Validate the evidence of one architecture's initial build and return its status."""
    if not all((probe / name).is_file() and (probe / name).read_text().strip() for name in ("status", "notes.md")):
        raise ValueError(f"Missing initial kernel RPM evidence for {arch}")
    status = (probe / "status").read_text().strip()
    if status not in {"passed", "failed"}:
        raise ValueError(f"Invalid initial kernel RPM result for {arch}: {status}")
    build_log = probe / "build.log"
    if status == "failed" and (not build_log.is_file() or not build_log.read_bytes()):
        raise ValueError(f"Missing initial kernel failure log for {arch}")
    return status


def select_results(plans: Mapping[str, Path], results_root: Path, attempt: str) -> dict[str, object]:
    """Judge each architecture alone: by its initial build if that passed, or else by every planned repair."""
    architectures: list[dict[str, object]] = []
    for arch in sorted(RUNNERS):
        probe = results_root / f"kernel-probe-{attempt}-kernel-{arch}"
        if initial_status(probe, arch) == "passed":
            if arch in plans:
                raise ValueError(f"Initial kernel build passed but {arch} has repair permutations")
            build = {"status": "passed", "boot": boot_result(probe), "selected": True}
            entry = {"planned": False, "blocked": build["boot"]["outcome"] == "failed", "results": [build]}
        elif arch not in plans:
            raise ValueError(f"Failed initial kernel build for {arch} has no Kconfig permutation plan")
        else:
            rows = load_plan_manifest(arch, plans[arch])
            statuses, boots = {}, {}
            for row in rows:
                permutation_id = string_field(row["id"], "manifest.permutation.id")
                statuses[permutation_id] = permutation_result_status(row, plans[arch], results_root, attempt)
                if statuses[permutation_id] == "passed":
                    result_dir = results_root / f"kernel-permutation-result-{attempt}-{permutation_id}"
                    boots[permutation_id] = boot_result(result_dir)
            entry = {"planned": True, **select_permutations(rows, statuses, boots)}
        architectures.append({"arch": arch, **entry})
    return {"architectures": architectures}


def plan_command(args: argparse.Namespace) -> None:
    """Plan one failed architecture; the permutation cap applies to it alone."""
    cap = policy_cap(args.policy)
    config = args.config_dir / "base" / "comps" / "kernel" / f"6.18-{args.arch}-azl.config"
    permutations = plan_arch(args.failed_log, config, args.arch, (args.old, args.target), cap)
    manifest = write_plan(args.output_dir, permutations, cap, args.summary)
    args.output.write_text(json.dumps(manifest["matrix"], separators=(",", ":")) + "\n")


def select_command(args: argparse.Namespace) -> None:
    """Select concrete configs from complete mutation and build evidence."""
    args.output.write_text(
        json.dumps(
            select_results(parse_arch_plans(args.plan), args.results_root, args.attempt),
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def main() -> None:
    """Plan or select Kconfig repair permutations."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan = subparsers.add_parser("plan", help="Plan one architecture's bounded repair permutations")
    plan.add_argument("--arch", choices=sorted(RUNNERS), required=True)
    plan.add_argument("--failed-log", type=Path, required=True, help="RPM log of its failed initial build")
    plan.add_argument("--config-dir", type=Path, required=True)
    plan.add_argument("--old", required=True)
    plan.add_argument("--target", required=True)
    plan.add_argument("--policy", type=Path, required=True)
    plan.add_argument("--output-dir", type=Path, required=True)
    plan.add_argument("--output", type=Path, required=True)
    plan.add_argument("--summary", type=Path)
    plan.set_defaults(handler=plan_command)
    select = subparsers.add_parser("select", help="Select complete permutation outcomes")
    select.add_argument(
        "--plan", action="append", default=[], help="ARCH=MANIFEST for each architecture that planned repairs"
    )
    select.add_argument("--results-root", type=Path, required=True)
    select.add_argument("--attempt", required=True)
    select.add_argument("--output", type=Path, required=True)
    select.set_defaults(handler=select_command)
    args = parser.parse_args()
    if args.command == "plan" and (
        not SHA.fullmatch(args.old) or not SHA.fullmatch(args.target)
    ):
        parser.error("Expected immutable upstream commit IDs")
    try:
        args.handler(args)
    except ValueError as exc:
        if args.command == "select":
            parser.exit(1, f"Kconfig permutation selection refused: {exc}\n")
        evidence = "\n".join(refused_lines(args.failed_log.read_text(errors="replace")))
        parser.exit(1, f"Kconfig permutation planning refused: {exc}\nFrom the failed build log:\n{evidence}\n")


if __name__ == "__main__":
    main()
