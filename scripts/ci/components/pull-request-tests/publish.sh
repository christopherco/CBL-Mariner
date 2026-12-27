#!/usr/bin/env bash
# Publish the report about the tests of a pull request. All reports about one pull request
# are comments on the same issue, which the first of them creates.
#   publish.sh [--dry-run]
# Reads the artifacts pull-request, results and build-ARCH-SHA in the current directory, and
# leaves comment.md and issue.json there. With --dry-run it changes nothing on GitHub and
# says what it would do.
#
#   GH_TOKEN                    may read contents and write issues
#   NUMBER                      the pull request
#   LOGS_URL                    where the page of `report.py page` was uploaded, if it was
#   GH_AW_AGENT_OUTPUT          what the agent wrote, if it got that far
#   GH_AW_DETECTION_CONCLUSION  has to be `success` for what the agent wrote to be published
#
# Sets the output `url` to the address of the comment.
set -euo pipefail

if [[ -n "$*" && "$*" != --dry-run ]]; then
  echo 'Usage: publish.sh [--dry-run]' >&2
  exit 2
fi

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
issues="repos/$GITHUB_REPOSITORY/issues"
marker="<!-- pull-request-tests: $NUMBER -->"

python3 "$here/report.py" issue issue.json --owner "${GITHUB_REPOSITORY%%/*}" --marker "$marker"
python3 "$here/report.py" comment comment.md \
  --agent-output "${GH_AW_AGENT_OUTPUT:-}" --detection "${GH_AW_DETECTION_CONCLUSION:-}" \
  --run "https://github.com/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID" --logs "${LOGS_URL:-}"
cat -- comment.md >> "${GITHUB_STEP_SUMMARY:-/dev/null}"

# report.py defuses mentions and references, but only GitHub's own renderer knows them all.
rendered="$(gh api markdown --raw-field mode=gfm --raw-field context="$GITHUB_REPOSITORY" --field text=@comment.md)"
if grep --quiet --extended-regexp \
  '<a [^>]*data-hovercard-type="(user|team|issue|pull_request|discussion)"' <<< "$rendered"; then
  echo '::error::The report would mention someone or show up on another issue. It is only in the summary of this run.'
  exit 1
fi

# A search would not find an issue that is only minutes old. Anyone can copy the marker, so
# only issues that a workflow created count.
issue="$(gh api --paginate "$issues?creator=github-actions%5Bbot%5D&state=all&per_page=100" \
  --jq ".[] | select(.pull_request == null and (.body // \"\" | contains(\"$marker\"))) | .number" |
  sort --numeric-sort | head --lines=1)"

if [[ "$*" == --dry-run ]]; then
  if [[ -n "$issue" ]]; then
    echo "Would add comment.md to https://github.com/$GITHUB_REPOSITORY/issues/$issue"
  else
    echo 'Would create this issue and add comment.md to it:'
    cat -- issue.json
  fi
  exit 0
fi

if [[ -z "$issue" ]]; then
  issue="$(gh api "$issues" --input issue.json --jq .number)"
fi
url="$(gh api "$issues/$issue/comments" --field body=@comment.md --jq .html_url)"
echo "Published $url"
echo "url=$url" >> "$GITHUB_OUTPUT"
