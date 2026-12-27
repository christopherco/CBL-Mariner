#!/usr/bin/env bash
# Host side of component-check.sh.
#   container.sh build CHECKOUT             build the Azure Linux 4 azldev image
#   container.sh run CHECKOUT TASK [ARG..]  run one task; needs COMPONENT, BASE_SHA
# Mock roots live in named volumes, so later tasks on the same machine reuse
# them. With DETACH=true, "run" returns at once and the task writes its exit
# code to base/build/work/scratch/check-reenablement/status when it ends.
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
image=localhost/azldev-runner-azl4
action=$1
checkout="$(realpath -- "$2")"
shift 2

case "$action" in
  build)
    containers="$here/../../../../.github/workflows/containers"
    docker build --build-arg UID="$(id -u)" --build-arg AZLDEV_VERSION="$(cat -- "$checkout/.azldev-version")" \
      --tag "$image" --file "$containers/azldev-runner-azl4.Dockerfile" "$containers"
    ;;
  run)
    options=(--rm --name check-reenablement)
    [[ "${DETACH:-}" != true ]] || options+=(--detach)
    # Mock needs mount namespaces: see pr-check-workflows.instructions.md for
    # why these flags are the minimum. The fixed name rejects a second task
    # while one is using the mock root. Koji's builders are pods with a raised OOM
    # score, which their processes cannot lower; some tests notice that.
    rm -f -- "$checkout/base/build/work/scratch/check-reenablement/status"
    docker run "${options[@]}" --oom-score-adj=999 \
      --cap-add=SYS_ADMIN --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
      --volume "$checkout:/workdir" --volume "$here:/scripts:ro" \
      --volume check-reenablement-roots:/var/lib/mock --volume check-reenablement-cache:/var/cache/mock \
      --env COMPONENT --env BASE_SHA \
      "$image" bash /scripts/component-check.sh "$@"
    ;;
  *)
    echo "Unknown action: $action" >&2
    exit 2
    ;;
esac
