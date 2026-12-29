#!/usr/bin/env bash
# Download the packages that an earlier run built from the same commit in the same way.
#   reuse-build.sh ARTIFACT RESULT COMPONENT..
# Exits with 1 if there are none. Needs GH_TOKEN.
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
artifact=$1
result=$2
shift 2
api="repos/$GITHUB_REPOSITORY/actions"
# Whatever goes wrong here, leave nothing behind that would end up in a new build.
trap 'rm -rf -- "$result"' EXIT

# Any workflow can upload an artifact with this name, also one that a pull request from
# a fork brings along. Accept it only from runs started the way this one was.
this="$(gh api "$api/runs/$GITHUB_RUN_ID" --jq '{workflow_id, event}')"
runs="$(gh api "$api/artifacts?name=$artifact&per_page=100" \
  --jq '.artifacts[] | select(.expired | not) | .workflow_run.id')"
for run in $runs; do
  gh api "$api/runs/$run" | jq --exit-status --argjson this "$this" \
    '({workflow_id, event} == $this) and .head_repository.id == .repository.id' > /dev/null || continue
  rm -rf -- "$result"
  gh run download "$run" --name "$artifact" --dir "$result" || continue
  # Which components are built, and how, may have changed since.
  if [[ "$(cat -- "$result/status")" == 0 && "$(cat -- "$result/components")" == "$*" ]] &&
    (cd -- "$here" && sha256sum --check --status) < "$result/builder"; then
    echo "Using the packages that run $run built."
    trap - EXIT
    exit 0
  fi
done
exit 1
