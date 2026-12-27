#!/usr/bin/env bash
# Build the components of a pull request.
#   build.sh CHECKOUT RESULT COMPONENT..
# Writes RESULT/logs, RESULT/status with the exit code of azldev, and the packages in
# RESULT/packages/REPOSITORY, sorted by where they get published. A failed build is a
# result to report, so it does not fail this script.
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
containers="$here/../../../../.github/workflows/containers"
checkout="$(realpath -- "$1")"
mkdir --parents "$2/packages" "$2/logs"
result="$(realpath -- "$2")"
shift 2

docker build --build-arg UID="$(id -u)" --build-arg AZLDEV_VERSION="$(cat -- "$checkout/.azldev-version")" \
  --tag localhost/azldev-runner --file "$containers/azldev-runner.Dockerfile" "$containers"

# See pr-check-workflows.instructions.md for why mock needs these flags.
status=0
docker run --rm --cap-add=SYS_ADMIN --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
  --volume "$checkout:/workdir" localhost/azldev-runner \
  azldev component build --continue-on-error --local-repo-with-publish ./base/out "${@/#/--component=}" \
  2>&1 | tee "$result/logs/azldev.log" || status=$?
echo "$status" > "$result/status"

shopt -s nullglob
for component in "$@"; do
  for log in "$checkout/base/build/work/$component"/*/rpm-build-*/{build,root}.log; do
    cp -- "$log" "$result/logs/$component-${log##*/}"
  done
done
# azldev has sorted the packages by publish channel.
for package in "$checkout"/base/out/rpms/{,*/}*.rpm; do
  channel="$(basename -- "$(dirname -- "$package")")"
  case "$channel/${package##*/}" in
    *-debuginfo-* | *-debugsource-*) continue ;;
    rpm-sdk/*) repository=builddeps ;;
    rpm-*) repository="${channel#rpm-}" ;;
    *) repository=unpublished ;;
  esac
  mkdir --parents "$result/packages/$repository"
  cp --target-directory "$result/packages/$repository" -- "$package"
done
ls -lhR -- "$result/packages"
