# Source this with the input of a workflow in PULL_REQUEST. It sets `repository` and `number`.
# The input is a number in microsoft/azurelinux, OWNER/REPOSITORY#NUMBER or the address of a
# pull request. The only other repository is this one. Both parts end up in paths and
# addresses, so anything else ends the step.
pattern="^((https://github\.com/)?(microsoft/azurelinux|$GITHUB_REPOSITORY)(#|/pull/))?([1-9][0-9]{0,8})$"
if [[ ! "$PULL_REQUEST" =~ $pattern ]]; then
  echo "::error::This is no pull request that can be tested. Enter its number in microsoft/azurelinux," \
    "or $GITHUB_REPOSITORY#101 for one in this repository. Its address works, too."
  exit 1
fi
repository="${BASH_REMATCH[3]:-microsoft/azurelinux}"
number="${BASH_REMATCH[5]}"
