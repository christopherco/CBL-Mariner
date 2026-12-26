#!/usr/bin/env bash
set -euo pipefail

update_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
: "${BASELINE_SHA:?BASELINE_SHA is required}"
: "${CANDIDATE_TREE:?CANDIDATE_TREE is required}"
if [[ "$(git rev-parse HEAD)" != "$BASELINE_SHA" ]]; then
  echo 'microsoft/azurelinux:4.0 moved after candidate preparation; rerun required.' >&2
  exit 1
fi

scratch="$PWD/base/build/work/scratch"
plan_dir="$scratch/kernel-permutation-plan-$GITHUB_RUN_ATTEMPT"
manifest="$plan_dir/manifest.json"
selection="$scratch/kernel-permutation-selection.json"
selected_configs="$scratch/kernel-selected-configs.tsv"
if [[ ! -f "$manifest" ]]; then
  echo 'Missing Kconfig permutation manifest; refusing draft.' >&2
  exit 1
fi

for arch in x86_64 aarch64; do
  headers="$scratch/kernel-result-$GITHUB_RUN_ATTEMPT-kernel-headers-$arch"
  if [[ ! -s "$headers/status" || "$(cat -- "$headers/status")" != passed || ! -s "$headers/notes.md" ]]; then
    echo "No verified kernel-headers RPM result for $arch; refusing draft." >&2
    exit 1
  fi
done

python3 "$update_dir/repair-kernel-config.py" select \
  --manifest "$manifest" \
  --results-root "$scratch" \
  --attempt "$GITHUB_RUN_ATTEMPT" \
  --output "$selection"

python3 - "$manifest" "$selection" "$scratch" "$selected_configs" "$GITHUB_RUN_ATTEMPT" <<'PY'
import json
import sys
from pathlib import Path

manifest_path, selection_path, scratch_path, selected_path, attempt = sys.argv[1:]
manifest = json.loads(Path(manifest_path).read_text())
selection = json.loads(Path(selection_path).read_text())
scratch = Path(scratch_path)
selections = {entry["arch"]: entry for entry in selection["architectures"]}
manifest_arches = {entry["arch"] for entry in manifest["permutations"]}
selected = []
for arch in ("x86_64", "aarch64"):
    probe = scratch / f"kernel-probe-{attempt}-kernel-{arch}"
    status_file = probe / "status"
    notes_file = probe / "notes.md"
    if not status_file.is_file() or not notes_file.is_file() or not notes_file.read_text().strip():
        raise SystemExit(f"Missing initial kernel RPM evidence for {arch}")
    status = status_file.read_text().strip()
    if status == "passed":
        if arch in manifest_arches:
            raise SystemExit(f"Initial kernel build passed but {arch} has repair permutations")
        continue
    if status != "failed":
        raise SystemExit(f"Invalid initial kernel RPM result for {arch}: {status}")
    build_log = probe / "build.log"
    if not build_log.is_file() or not build_log.read_bytes():
        raise SystemExit(f"Missing initial kernel failure log for {arch}")
    if arch not in selections:
        raise SystemExit(f"Failed initial kernel build for {arch} has no selected permutation")
    choice = selections[arch]
    selected.append(f"{arch}\t{choice['selected_config_path']}\t{choice['selected_id']}")
Path(selected_path).write_text("\n".join(selected) + ("\n" if selected else ""))
PY

python3 - "$manifest" "$selection" "$scratch" "$scratch/kernel-status" "$GITHUB_RUN_ATTEMPT" <<'PY'
import json
import sys
from pathlib import Path

manifest_path, selection_path, scratch_path, status_path, attempt = sys.argv[1:]
selection = json.loads(Path(selection_path).read_text())
scratch = Path(scratch_path)
status = Path(status_path)
lines = []
if selection["blocked"]:
    lines.append("**Blocked: at least one architecture failed every Kconfig permutation. Do not merge.**")
if selection["multiple_passed"]:
    lines.append(
        "**Needs maintainer review:** multiple Kconfig permutations passed; "
        "the deterministic generated-value configuration was selected."
    )
lines.append("- kernel-headers RPM verified on x86_64 and arm64 (aarch64).")
for arch in ("x86_64", "aarch64"):
    probe_status = (scratch / f"kernel-probe-{attempt}-kernel-{arch}" / "status").read_text().strip()
    if probe_status == "passed":
        lines.append(f"- kernel RPM verified on {arch} without Kconfig repair.")
        continue
    (choice,) = [entry for entry in selection["architectures"] if entry["arch"] == arch]
    selected_id = choice["selected_id"]
    for result in choice["results"]:
        marker = "SELECTED" if result["selected"] else "not selected"
        changes = " | ".join(
            f"{item['before'] or '<absent>'} -> {item['after'] or '<removed>'}"
            for item in result["changes"]
        )
        causal = " | ".join(result["causal_urls"])
        lines.append(
            f"- {arch} / `{result['id']}`: **{result['status']}** ({marker}); "
            f"`{changes}`; {causal}."
        )
    if choice["blocked"]:
        lines.append(f"- {arch}: no permutation passed; preserving attempted `{selected_id}` for review.")
    elif choice["multiple_passed"]:
        lines.append(f"- {arch}: multiple permutations passed; selected deterministic `{selected_id}`.")
    else:
        lines.append(f"- {arch}: exactly one permutation passed; selected `{selected_id}`.")
lines.append("- Boot tests were not run.")
with status.open("a") as stream:
    stream.write("\n".join(lines) + "\n")
PY

git apply --index "$scratch/kernel.patch"
test "$(git write-tree)" = "$CANDIDATE_TREE"
git -c user.name='Azure Linux Automation' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
  -c core.hooksPath=/dev/null commit -m 'ci: stage prepared kernel update'

proposed=()
while IFS=$'\t' read -r arch config_relative permutation_id; do
  [[ -n "$arch" ]] || continue
  config="$plan_dir/$config_relative"
  [[ -f "$config" ]] || {
    echo "Missing selected config for $arch permutation $permutation_id." >&2
    exit 1
  }
  cp -- "$config" "base/comps/kernel/6.18-$arch-azl.config"
  proposed+=("$arch")
done < "$selected_configs"

if (( ${#proposed[@]} > 0 )); then
  containers=.github/workflows/containers
  docker build --build-arg "UID=$(id -u)" \
    --build-arg "AZLDEV_VERSION=$(cat .azldev-version)" \
    -t localhost/azldev-runner -f "$containers/azldev-runner.Dockerfile" "$containers"
  bash "$update_dir/refresh-kernel-retry.sh" "${proposed[@]}"
fi

if (( ${#proposed[@]} > 0 )); then
  (
    cd scripts/ci/kernel/kernel-config-checker
    python3 -m pip install --requirement=requirements.txt
    python3 -m pytest -q tests/test_kernel_config_validation.py --base-sha "$BASELINE_SHA" --head-sha HEAD
  )
fi
git diff --check "$BASELINE_SHA" HEAD
git diff --binary "$BASELINE_SHA" HEAD > "$scratch/kernel.patch"

if (( ${#proposed[@]} > 0 )); then
  {
    printf '\n**Kconfig changes**\n\n'
    python3 - "$selection" <<'PY'
import json
import sys
from pathlib import Path

selection = json.loads(Path(sys.argv[1]).read_text())
for arch_result in selection["architectures"]:
    print(f"### {arch_result['arch']}\n")
    for result in arch_result["results"]:
        print(
            f"- `{result['id']}`: **{result['status']}**"
            f"{' (selected)' if result['selected'] else ''}; {result['label']}."
        )
        for change in result["changes"]:
            print(
                f"  - `{change['before'] or '<absent>'}`"
                f" -> `{change['after'] or '<removed>'}`"
            )
            print(f"  - {change['causal_url']}")
        print(f"  - {result['description']}")
PY
  } >> "$scratch/kernel-status"
fi
