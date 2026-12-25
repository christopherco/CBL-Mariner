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


def diagnose(log: str, arch: str) -> tuple[set[str], dict[str, tuple[str, str]]]:
    """Identify native unsupported symbols and tristate mismatches."""
    starts = list(re.finditer(r"(?m)^\+ \./process_configs\.sh -w -n -c [\d.]+\s*$", log))
    if not starts or not (end := PREP_END.search(log, starts[-1].end())):
        raise ValueError("No matching process_configs.sh failure in RPM %prep")
    block = log[starts[-1].end() : end.start()]
    block = re.sub(r"(?m)^(?:RPM build (?:warnings|errors):[ \t]*\n(?:[ \t]*\n)*)+[ \t]*\Z", "", block)
    kconfig_arch = "arm64" if arch == "aarch64" else arch
    mismatch_heading = f"Error: Mismatches found in configuration files for {kconfig_arch} {arch}\n"
    symbol_block, mismatch_header, mismatch = block.partition(mismatch_heading)
    unset_wrapper = (
        f"Found unset config items in {kconfig_arch} {arch}, "
        "please set them to an appropriate value\n"
    )
    if mismatch_header and symbol_block.endswith(unset_wrapper):
        symbol_block = symbol_block[: -len(unset_wrapper)]
    elif "Found unset config items" in block or "Found misconfigured config" in block:
        raise ValueError("Unexpected Kconfig policy wrapper; refusing to infer a repair")
    values = mismatch_values(mismatch) if mismatch_header else {}
    if "Mismatches found" in symbol_block:
        raise ValueError("Unexpected Kconfig mismatch header")
    header = re.search(rf"(?m)^Unknown Kconfig symbols in {kconfig_arch} {arch}:$", symbol_block)
    if header is None:
        if values and "Unsupported " not in symbol_block and "Unknown Kconfig symbols" not in symbol_block:
            return set(), values
        raise ValueError("No matching native unsupported-symbol report")
    matches = [UNSUPPORTED.fullmatch(line) for line in symbol_block[header.end() :].splitlines() if line.strip()]
    if not matches or any(match is None or match[2] != arch for match in matches):
        raise ValueError("No unambiguous native unsupported-symbol diagnostics")
    symbols = {match[1] for match in matches if match is not None}
    if len(symbols) + len(values) > MAX_SYMBOLS or symbols.intersection(values):
        raise ValueError("Too many or conflicting Kconfig diagnostics for automatic repair")
    return symbols, values


def old_definition_paths(revision: str, symbols: set[str]) -> dict[str, str]:
    """Find canonical paths in the old endpoint, including files missed by compare limits."""
    paths: dict[str, str] = {}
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
                        raise ValueError(f"Multiple old definitions of CONFIG_{symbol}")
                    paths[symbol] = path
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


def apply_changes(text: str, changes: Sequence[ConfigChange]) -> tuple[str, list[ConfigChange]]:
    """Apply exact edits once, deduplicating identical shared dependency changes."""
    unique = []
    by_before: dict[str, ConfigChange] = {}
    for change in changes:
        prior = by_before.get(change.before)
        if prior is not None:
            if prior.after != change.after:
                raise ValueError(f"Conflicting config changes for `{change.before}`")
            continue
        by_before[change.before] = change
        unique.append(change)
    lines = text.splitlines()
    trailing_newline = text.endswith("\n")
    for change in unique:
        indexes = [index for index, line in enumerate(lines) if line == change.before]
        if len(indexes) != 1:
            raise ValueError(f"Expected exactly one config line: `{change.before}`")
        index = indexes[0]
        if change.after:
            lines[index] = change.after
        else:
            del lines[index]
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
        label = "; ".join(
            [option.label for option in selected] if selected else ["fixed upstream repairs only"]
        )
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
    symbols, mismatches = diagnose(log.read_text(errors="replace"), arch)
    paths = old_definition_paths(old, symbols | mismatches.keys())
    text = config.read_text()
    fixed = fixed_changes(text, symbols, paths, arch, revisions)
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


def parse_arch_log(value: str) -> tuple[str, Path]:
    """Parse an ARCH=PATH planner argument."""
    arch, separator, raw_path = value.partition("=")
    if separator != "=" or arch not in RUNNERS or not raw_path:
        raise ValueError(f"Expected ARCH=PATH for one of {sorted(RUNNERS)}, got {value!r}")
    return arch, Path(raw_path)


def write_plan(
    output_dir: Path,
    permutations: Sequence[dict[str, object]],
    cap: int,
    summary: Path | None,
) -> dict[str, object]:
    """Persist permutation configs and the matrix manifest."""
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
            f"{change['before']} -> {change['after'] or '<removed>'}" for change in changes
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
            if not manifest_rows:
                stream.write("No Kconfig repair permutations were needed.\n")
            else:
                stream.write("| Permutation | Architecture | Exact config changes | Causal commit |\\n")
                stream.write("|---|---|---|---|\\n")
                for row in matrix:
                    stream.write(
                        f"| `{row['permutation_id']}` | `{row['arch']}` | "
                        f"{row['change_summary']} | {row['causal_summary']} |\\n"
                    )
    return manifest


def selection_key(permutation: dict[str, object]) -> tuple[int, int, str]:
    """Select the deterministic least-invasive generated-value permutation."""
    return (
        integer_field(permutation["preserve_count"], "preserve_count"),
        integer_field(permutation["change_count"], "change_count"),
        str(permutation["id"]),
    )


def select_permutations(
    permutations: Sequence[dict[str, object]],
    statuses: dict[str, str],
) -> dict[str, object]:
    """Choose one concrete config from complete pass/fail permutation outcomes."""
    if set(statuses) != {str(row["id"]) for row in permutations}:
        missing = {str(row["id"]) for row in permutations} - set(statuses)
        extra = set(statuses) - {str(row["id"]) for row in permutations}
        raise ValueError(f"Incomplete Kconfig permutation results; missing={sorted(missing)}, extra={sorted(extra)}")
    if not permutations:
        raise ValueError("Cannot select from an empty Kconfig permutation set")
    invalid = set(statuses.values()) - {"passed", "failed"}
    if invalid:
        raise ValueError(f"Invalid Kconfig permutation statuses: {sorted(invalid)}")
    passed = [dict(row) for row in permutations if statuses[str(row["id"])] == "passed"]
    pool = passed or [dict(row) for row in permutations]
    selected = min(pool, key=selection_key)
    results = [
        {
            **dict(row),
            "status": statuses[str(row["id"])],
            "selected": str(row["id"]) == str(selected["id"]),
        }
        for row in permutations
    ]
    return {
        "selected_id": selected["id"],
        "selected_config_path": selected["config_path"],
        "selected": selected,
        "passed": bool(passed),
        "blocked": not passed,
        "multiple_passed": len(passed) > 1,
        "results": results,
    }


def load_plan_manifest(manifest_path: Path) -> list[dict[str, object]]:
    """Validate and return the complete permutation manifest."""
    manifest = json.loads(manifest_path.read_text())
    if not isinstance(manifest, dict):
        raise TypeError("Invalid Kconfig permutation manifest")
    if manifest.get("version") != 1:
        raise ValueError("Unsupported Kconfig permutation manifest version")
    cap = integer_field(manifest.get("cap"), "manifest.cap")
    permutations = record_list_field(manifest.get("permutations"), "manifest.permutations")
    if cap < 1 or len(permutations) > cap:
        raise ValueError("Invalid Kconfig permutation cap or manifest count")
    if integer_field(manifest.get("permutation_count"), "manifest.permutation_count") != len(permutations):
        raise ValueError("Kconfig permutation manifest count does not match its entries")
    permutation_ids = [string_field(row.get("id"), "manifest.permutation.id") for row in permutations]
    if len(set(permutation_ids)) != len(permutation_ids):
        raise ValueError("Kconfig permutation manifest contains missing or duplicate IDs")
    architectures = {string_field(row.get("arch"), "manifest.permutation.arch") for row in permutations}
    if set(architectures) - RUNNERS.keys():
        raise ValueError("Kconfig permutation manifest contains an unexpected architecture")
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


def select_results(manifest_path: Path, results_root: Path, attempt: str) -> dict[str, object]:
    """Validate all artifacts and select each failed architecture independently."""
    permutations = load_plan_manifest(manifest_path)
    architectures = sorted({str(row["arch"]) for row in permutations})
    selections = []
    for arch in architectures:
        arch_rows = [row for row in permutations if row["arch"] == arch]
        statuses = {
            string_field(row["id"], "manifest.permutation.id"): permutation_result_status(
                row, manifest_path, results_root, attempt
            )
            for row in arch_rows
        }
        selections.append({"arch": arch, **select_permutations(arch_rows, statuses)})
    return {
        "version": 1,
        "blocked": any(bool(selection["blocked"]) for selection in selections),
        "multiple_passed": any(bool(selection["multiple_passed"]) for selection in selections),
        "architectures": selections,
    }


def plan_command(args: argparse.Namespace) -> None:
    """Create the complete bounded permutation manifest and config bundle."""
    cap = policy_cap(args.policy)
    config_dir = args.config_dir
    all_permutations: list[dict[str, object]] = []
    for value in args.failed_log:
        arch, log = parse_arch_log(value)
        config = config_dir / "base" / "comps" / "kernel" / f"6.18-{arch}-azl.config"
        all_permutations.extend(
            plan_arch(log, config, arch, (args.old, args.target), cap)
        )
        if len(all_permutations) > cap:
            raise ValueError(
                f"{len(all_permutations)} unique Kconfig permutations exceed the configured cap {cap}; "
                "maintainer review required"
            )
    manifest = write_plan(args.output_dir, all_permutations, cap, args.summary)
    args.output.write_text(json.dumps(manifest["matrix"], separators=(",", ":")) + "\n")


def select_command(args: argparse.Namespace) -> None:
    """Select concrete configs from complete mutation and build evidence."""
    args.output.write_text(
        json.dumps(
            select_results(args.manifest, args.results_root, args.attempt),
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def main() -> None:
    """Plan or select Kconfig repair permutations."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan = subparsers.add_parser("plan", help="Plan all bounded repair permutations")
    plan.add_argument("--failed-log", action="append", default=[], help="ARCH=PATH for an initial failed build")
    plan.add_argument("--config-dir", type=Path, required=True)
    plan.add_argument("--old", required=True)
    plan.add_argument("--target", required=True)
    plan.add_argument("--policy", type=Path, required=True)
    plan.add_argument("--output-dir", type=Path, required=True)
    plan.add_argument("--output", type=Path, required=True)
    plan.add_argument("--summary", type=Path)
    plan.set_defaults(handler=plan_command)
    select = subparsers.add_parser("select", help="Select complete permutation outcomes")
    select.add_argument("--manifest", type=Path, required=True)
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
        parser.exit(1, f"Kconfig permutation planning refused: {exc}\n")


if __name__ == "__main__":
    main()
