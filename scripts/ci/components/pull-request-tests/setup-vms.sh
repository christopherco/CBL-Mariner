#!/usr/bin/env bash
# Create the test VMs from the artifacts build-*, system-* and pull-request in the current
# directory, and run the fixed checks in them. Both architectures are prepared at the same time.
# Whether tests can use the VMs of an architecture ends up in vms-ARCH.json.
set -euo pipefail

here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
state=/var/lib/pull-request-tests
. "$here/stop-commands.sh"

docker build --tag localhost/pull-request-test-vm --build-arg UID="$(id -u)" --file "$here/vm.Dockerfile" "$here"
docker network create --opt com.docker.network.bridge.name=test-vms pull-request-tests
# The VMs run code from the pull request. They may use the internet, but not what listens
# on this machine.
sudo iptables --insert INPUT --in-interface test-vms --jump DROP
sudo install --directory --owner "$(id -un)" "$state"
mkdir --parents "$RUNNER_TEMP/gh-aw/pull-request-tests/console"

pids=()
for arch in x86_64 aarch64; do
  mv -- "system-$arch" "$state/$arch"
  # Artifacts contain no empty directories, so this one is missing if nothing was built.
  if compgen -G "build-$arch-*/packages" > /dev/null; then
    mv -- "build-$arch-"*/packages "$state/$arch/packages"
  fi
  chmod 0600 "$state/$arch/key"
  python3 -I "$here/vm.py" setup "$arch" pull-request &
  pids+=("$!")
done
# If only one architecture has no VMs, there is still the other one to report on.
failed=0
for pid in "${pids[@]}"; do wait "$pid" || failed=$((failed + 1)); done
((failed < ${#pids[@]}))
