#!/usr/bin/env bash
# Host side of the comparison. No container gets credentials, and what they write is
# untrusted, because it comes from a pull request.
#   container.sh version CHECKOUT                 exit with 3 if the checkout does not name a version of azldev
#   container.sh azldev CHECKOUT                  build the image that ../check-reenablement/container.sh runs, with
#                                                 the version that the checkout names
#   container.sh changes CHECKOUT OUTPUT FROM TO  list the components that differ between two commits, or exit
#                                                 with 3 if sources may come from somewhere else. This needs the
#                                                 image from above
#   container.sh build                            build the image for the tasks below
#   container.sh compare ARCH PLAN BUILDS OUTPUT  compare builds with the published packages
#   container.sh replay SOURCE_RPM OUTPUT         compare a published update with what was there before it
#   container.sh test [ARG..]                     run the unit tests with pytest
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
azldev_image=localhost/azldev-runner-azl4
image=localhost/compatibility
unprivileged=(--cap-drop=ALL --security-opt=no-new-privileges --user "$(id -u):$(id -g)" --env HOME=/tmp)
# Without a limit, a tool that needs too much memory would take down the runner with all results.
memory="$(awk '/^MemTotal:/ { printf "%dk", $2 * 0.9 }' /proc/meminfo)"
action=$1
shift

# Try something again if it fails, because the server with the packages can be down for a while.
patiently() {
  local pause
  for pause in 60 180 600; do
    if "$@"; then
      return
    fi
    echo "This did not work. Waiting $pause seconds before the next try." >&2
    sleep "$pause"
  done
  "$@"
}

build_azldev() {
  bash "$here/../check-reenablement/container.sh" build "$1"
}

# The script above would follow a link to any file of the host, and pass on what it says.
check_version() {
  local file="$1/.azldev-version"
  if [[ ! -f "$file" || -L "$file" || ! "$(<"$file")" =~ ^[A-Za-z0-9._+-]+$ ]]; then
    echo ".azldev-version has to be a file with one version of azldev." >&2
    exit 3
  fi
}

build() {
  docker build --tag "$image" - <"$here/Dockerfile"
}

# A container could leave a link to a file of the host in place of its result.
take() {
  [[ -L "$1" || ! -f "$1" ]] || cp -- "$1" "$2"
}

compare() {
  local arch=$1 plan builds output=$4 status=0
  plan="$(realpath -- "$2")"
  builds="$(realpath -- "$3")"
  mkdir -p "$output/work" "$output/transactions"
  output="$(realpath -- "$output")"
  local options=(--rm --memory "$memory" --memory-swap "$memory")
  options+=(--volume "$here:/scripts:ro" --volume "$builds:/builds:ro")
  docker run "${options[@]}" "${unprivileged[@]}" --volume "$plan:/plan.json:ro" --volume "$output/work:/work" \
    "$image" python3 /scripts/compare.py --arch "$arch" --plan /plan.json --builds /builds --work /work \
    --output /work/result.json || status=$?
  take "$output/work/result.json" "$output/result.json"
  # Without a new package there are no transactions to try.
  [[ "$status" == 0 && -f "$output/work/transactions.json" ]] || return "$status"
  # The scriptlets of the packages run as root here. They can only change the result of this part.
  docker run "${options[@]}" --security-opt=no-new-privileges --volume "$output/work:/work:ro" \
    --volume "$output/transactions:/output" \
    "$image" python3 /scripts/transactions.py --work /work --output /output/result.json || status=$?
  take "$output/transactions/result.json" "$output/transactions.json"
  return "$status"
}

case "$action" in
  version)
    check_version "$1"
    ;;
  azldev)
    check_version "$1"
    patiently build_azldev "$1"
    ;;
  changes)
    checkout="$(realpath -- "$1")"
    mkdir -p "$2"
    docker run --rm "${unprivileged[@]}" --network=none \
      --volume "$checkout:/workdir" --volume "$(realpath -- "$2"):/output" \
      --volume "$here/..:/scripts/components:ro" --volume "$here/../../render-specs-check:/scripts/render-specs-check:ro" \
      "$azldev_image" bash -euo pipefail -c '
        # If azldev cannot read the configuration, that says nothing about the sources.
        azldev config dump -q -f json > /dev/null
        python3 /scripts/render-specs-check/source_origin_guard.py || exit 3
        bash /scripts/components/compute_change_set.sh --output-dir /output/changes --from-commit "$1" --to-commit "$2"
      ' -- "$3" "$4"
    ;;
  build)
    patiently build_azldev "$here/../../../.."
    patiently build
    ;;
  compare)
    compare "$@"
    ;;
  replay)
    arch="$(uname -m)"
    mkdir -p "$2"
    docker run --rm "${unprivileged[@]}" --volume "$here:/scripts:ro" --volume "$(realpath -- "$2"):/replay" \
      "$image" python3 /scripts/replay.py --arch "$arch" --output /replay "$1"
    compare "$arch" "$2/plan.json" "$2/builds" "$2"
    ;;
  test)
    docker run --rm --volume "$here/..:/components:ro" "$image" bash -euo pipefail -c '
      dnf -y -q install python3-pytest
      python3 -m pytest -p no:cacheprovider /components/compatibility/tests "$@"
    ' -- "$@"
    ;;
  *)
    echo "Unknown action: $action" >&2
    exit 2
    ;;
esac
