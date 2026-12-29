#!/usr/bin/env bash
# Build the components of a pull request.
#   build.sh CHECKOUT RESULT COMPONENT..
# Writes RESULT/logs, RESULT/status with the exit code of azldev, RESULT/components and
# RESULT/builder with what was built and how, and the packages in RESULT/packages/REPOSITORY,
# sorted by where they get published. A failed build is a result to report, so it does not
# fail this script.
set -euo pipefail

checkout="$(realpath -- "$1")"
mkdir --parents "$2/packages" "$2/logs"
result="$(realpath -- "$2")"
shift 2
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
containers=../../../../.github/workflows/containers
. ./stop-commands.sh

# reuse-build.sh compares both.
echo "$*" > "$result/components"
sha256sum build.sh "$containers/azldev-runner.Dockerfile" > "$result/builder"

# The pull request or its build can leave symlinks that lead to other files of this machine.
# The result gets published, so it must only contain files of the checkout.
collect() {
  if [[ -f "$1" && "$(realpath -- "$1")" == "$checkout"/* ]]; then
    cp -- "$1" "$2"
  else
    echo "Left out, because it is not a file of the checkout: $1"
  fi
}

version="$(git -C "$checkout" show HEAD:.azldev-version)"
docker build --build-arg UID="$(id -u)" --build-arg AZLDEV_VERSION="$version" \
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
    collect "$log" "$result/logs/$component-${log##*/}"
  done
done
# azldev has sorted the packages by publish channel.
for package in "$checkout"/base/out/rpms/{,*/}*.rpm; do
  channel="$(basename -- "$(dirname -- "$package")")"
  # upload-artifact can print these names, and the runner would obey a command in them.
  if [[ ! "$channel/${package##*/}" =~ ^[A-Za-z0-9._+-]+/[A-Za-z0-9._+~^-]+$ ]]; then
    echo "Left out, because RPM creates no such name: $package"
    continue
  fi
  case "$channel/${package##*/}" in
    *-debuginfo-* | *-debugsource-*) continue ;;
    rpm-sdk/*) repository=builddeps ;;
    rpm-*) repository="${channel#rpm-}" ;;
    *) repository=unpublished ;;
  esac
  mkdir --parents "$result/packages/$repository"
  collect "$package" "$result/packages/$repository/"
done
ls -lhR -- "$result/packages"
