#!/usr/bin/env bash
# Download the packages that an earlier run built from the same commit in the same way.
#   reuse-build.sh OWNER/REPOSITORY#NUMBER ARTIFACT RESULT COMPONENT..
# Exits with 1 if there are none. Needs GH_TOKEN.
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
pull=$1
artifact=$2
result=$3
shift 3
api="repos/$GITHUB_REPOSITORY/actions"
# Whatever goes wrong here, leave nothing behind that would end up in a new build.
trap 'rm -rf -- "$result"' EXIT

# Any workflow can upload an artifact with this name, also one that a pull request from
# a fork brings along. Accept it only from the workflows that call
# build-upstream-pull-request.yml, if somebody who may write here has started them. A build
# that breaks out of its container could upload packages for other pull requests, too. The
# title of a run starts with the one that it is about. More can follow in an address.
trusted='
  (.path | IN(
    ".github/workflows/repeat-pull-request-tests.yml",
    ".github/workflows/test-upstream-pull-request.lock.yml"))
  and .event == "workflow_dispatch"
  and .head_repository.id == .repository.id
  and (.display_title | capture("(?<name>[\\w.-]+/[\\w.-]+)(?:#|/pull/)(?<number>\\d+)")
    | "\(.name)#\(.number)" == $pull)'
runs="$(gh api "$api/artifacts?name=$artifact&per_page=100" \
  --jq '.artifacts[] | select(.expired | not) | .workflow_run.id')"
for run in $runs; do
  gh api "$api/runs/$run" | jq --exit-status --arg pull "$pull" "$trusted" > /dev/null || continue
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
