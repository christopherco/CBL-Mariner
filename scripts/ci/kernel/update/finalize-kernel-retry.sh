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
plan_root="$scratch/kernel-permutation-plan-$GITHUB_RUN_ATTEMPT"
selection="$scratch/kernel-permutation-selection.json"
selected_configs="$scratch/kernel-selected-configs.tsv"

for arch in x86_64 aarch64; do
  headers="$scratch/kernel-result-$GITHUB_RUN_ATTEMPT-kernel-headers-$arch"
  if [[ ! -s "$headers/status" || "$(cat -- "$headers/status")" != passed || ! -s "$headers/notes.md" ]]; then
    echo "No verified kernel-headers RPM result for $arch; refusing draft." >&2
    exit 1
  fi
done

# Each architecture plans alone, and only when its initial build failed. Combine
# whatever was planned here; the selection checks it against the initial builds.
plans=()
for arch in x86_64 aarch64; do
  if [[ -e "$plan_root-$arch" ]]; then
    plans+=(--plan "$arch=$plan_root-$arch/manifest.json")
  fi
done
python3 "$update_dir/repair-kernel-config.py" select \
  "${plans[@]}" \
  --results-root "$scratch" \
  --attempt "$GITHUB_RUN_ATTEMPT" \
  --output "$selection"
python3 - "$selection" > "$selected_configs" <<'PY'
import json
import sys
from pathlib import Path

for entry in json.loads(Path(sys.argv[1]).read_text())["architectures"]:
    if entry["planned"]:
        print(entry["arch"], entry["selected_config_path"], entry["selected_id"], sep="\t")
PY

git apply --index "$scratch/kernel.patch"
test "$(git write-tree)" = "$CANDIDATE_TREE"
git -c user.name='Azure Linux Automation' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
  -c core.hooksPath=/dev/null commit -m 'ci: stage prepared kernel update'

proposed=()
while IFS=$'\t' read -r arch config_relative permutation_id; do
  [[ -n "$arch" ]] || continue
  config="$plan_root-$arch/$config_relative"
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

python3 "$update_dir/kernel-status.py" update "$selection" >> "$scratch/kernel-status"
