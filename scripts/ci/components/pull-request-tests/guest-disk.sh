#!/usr/bin/env bash
# Build the disk that every test VM of this machine's architecture starts from.
#   guest-disk.sh OUTPUT COMPONENT..
# Writes the disk and the key that opens the VMs.
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
output="$(realpath -- "$1")"
shift
image=localhost/pull-request-test-guest

# The key ends up in a public artifact. It only opens VMs that nothing outside
# their container can reach.
ssh-keygen -q -t ed25519 -N '' -C test-vm -f "$output/key"
docker build --tag "$image" --file "$here/guest.Dockerfile" \
  --build-arg COMPONENTS="$*" --build-arg SSH_KEY="$(cat -- "$output/key.pub")" "$here"
docker run --rm --network none --volume "$output:/output" "$image" bash -euc '
  truncate --size=16G /tmp/disk
  mkfs.ext4 -q -d /system /tmp/disk
  qemu-img convert -c -O qcow2 /tmp/disk /output/system.qcow2
  chmod 0644 /output/system.qcow2
'
ls -lh -- "$output"
