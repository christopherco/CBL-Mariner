# Check that the kernel has reported no bug or warning trace since it started.
set -euo pipefail

echo 'Warnings and errors since boot:'
dmesg --level=emerg,alert,crit,err,warn | tail -n 60
# "Call trace" is how it is written on aarch64.
if dmesg | grep --extended-regexp 'cut here|BUG:|Oops|Kernel panic|Call [Tt]race:|general protection fault'; then
  exit 1
fi
