#!/usr/bin/env bash
# Download the packages that an earlier run built from the same commit.
#   reuse-build.sh ARTIFACT RESULT
# Exits with 1 if there are none. Needs GH_TOKEN.
set -euo pipefail

artifact=$1
result=$2
api="repos/$GITHUB_REPOSITORY/actions"

# Any workflow can upload an artifact with this name, also one that a pull request from
# a fork brings along. Accept it only from runs started the way this one was.
this="$(gh api "$api/runs/$GITHUB_RUN_ID" --jq '{workflow_id, event}')"
runs="$(gh api "$api/artifacts?name=$artifact&per_page=100" \
  --jq '.artifacts[] | select(.expired | not) | .workflow_run.id')"
for run in $runs; do
  gh api "$api/runs/$run" | jq --exit-status --argjson this "$this" \
    '({workflow_id, event} == $this) and .head_repository.id == .repository.id' > /dev/null || continue
  rm -rf -- "$result"
  gh run download "$run" --name "$artifact" --dir "$result"
  # Older versions of build.sh did not sort the packages.
  if [[ "$(cat -- "$result/status")" == 0 && -z "$(compgen -G "$result/packages/*.rpm")" ]]; then
    echo "Using the packages that run $run built."
    exit 0
  fi
done
rm -rf -- "$result"
exit 1
