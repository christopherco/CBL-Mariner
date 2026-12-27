# Check that the system starts without failed services, with the kernel it should have.
set -euo pipefail

state="$(systemctl is-system-running --wait || true)"
echo "Kernel: $(uname -r)"
echo "Options: $(cat /proc/cmdline)"
echo "State: $state"
systemd-analyze || true
systemctl --failed --no-legend --plain | while read -r unit _; do
  systemctl status --no-pager --lines=20 "$unit" || true
done

if [[ "$BUILD" == pull-request ]]; then
  for package in /packages/*/kernel-core-[0-9]*.rpm; do
    [[ -e "$package" ]] || continue
    expected="$(rpm --query --package --nosignature --queryformat '%{version}-%{release}.%{arch}' "$package")"
    echo "Expected kernel: $expected"
    [[ "$(uname -r)" == "$expected" ]]
  done
fi
[[ "$state" == running ]]
