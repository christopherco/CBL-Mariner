#!/usr/bin/env bash
# Boot kernel RPMs in QEMU, and record the outcome next to the result of their build.
set -euo pipefail

rpms="$(realpath -- "$1")"
result="$(realpath -- "$2")"
tools="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

# Whatever stops this script, the finished build keeps its result and this is what is known about its boot.
not_tested() {
  printf '{"outcome": "not-tested", "reason": "%s"}\n' "$1" > "$result/boot.json"
}

not_tested 'the image for the test could not be built'
docker build --tag localhost/kernel-boot-test "$tools/boot"
not_tested 'the test did not finish'
kvm=()
if [[ -e /dev/kvm ]]; then
  kvm=(--device /dev/kvm)
fi
docker run --rm "${kvm[@]}" --volume "$rpms:/rpms:ro" --volume "$result:/output" localhost/kernel-boot-test
python3 "$tools/kernel-status.py" boot "$result" | tee -a "$GITHUB_STEP_SUMMARY"
