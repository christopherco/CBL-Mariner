#!/usr/bin/env bash
# Runs inside the virtual machine. boot-kernel.py reads what it prints on the console.
set -uo pipefail

# The kernel log reaches the console in whole lines. What is written to the console
# directly can be torn apart by a kernel message, and a torn "passed" looks like a failure.
say() {
  printf '<2>kernel-boot-test: %s\n' "$1" > /dev/kmsg
}

fail() {
  say "FAILED: $1"
  exit 1
}

option() {
  tr ' ' '\n' < /proc/cmdline | sed -n "s/^kernel_boot_test\.$1=//p" | tail -n 1
}

# Returns once systemd has finished starting. A failed unit is worth a line in the
# log, but the kernel is judged by whether the system reached its normal target.
state="$(systemctl is-system-running --wait)"
systemctl is-active --quiet default.target || fail "systemd did not reach its default target, it is $state"
say "systemd reached $(systemctl get-default) and is $state"
systemctl list-units --failed --no-legend --plain | while read -r unit _; do
  say "failed unit: $unit"
done

[[ -d /sys/firmware/efi ]] || fail 'the kernel was not started through UEFI'
[[ "$(uname -r)" == "$(option release)" ]] || fail "uname -r is $(uname -r) instead of $(option release)"

for module in $(option modules | tr ',' ' '); do
  if error="$(modprobe "$module" 2>&1)"; then
    [[ -d "/sys/module/${module//-/_}" ]] || fail "module $module is not there after loading it"
    say "loaded $module from $(modinfo --field filename "$module")"
  elif [[ "$error" == *'No such device'* || "$error" == *'Operation not supported'* ]]; then
    # The module works, but a virtual machine does not have the hardware it serves.
    say "no hardware for $module"
  else
    fail "module $module did not load: ${error##*: }"
  fi
done

say passed
systemctl poweroff
