# Upgrade the published packages on this system to those of the pull request, the way a
# user would. Runs in the VM for the pull request only, before any other test.
set -euo pipefail
shopt -s nullglob

enabled="$(dnf repolist --enabled)"
for repository in base builddeps nvidia; do
  if grep --quiet "^azurelinux-$repository " <<< "$enabled"; then
    dnf config-manager setopt "pull-request-$repository.enabled=1"
  fi
done

declare -A built=() digest=()
while read -r name package header; do
  built[$name]=$package
  digest[$name]=$header
done < <(rpm --query --package --nosignature \
  --queryformat '%{name} %{name}-%{version}-%{release}.%{arch} %{sha256header}\n' \
  /packages/{base,builddeps,nvidia}/*.rpm)

present=()
for name in "${!built[@]}"; do
  if rpm --quiet --query "$name"; then present+=("$name"); fi
done
if ((${#present[@]} > 0)); then
  dnf -y upgrade "${present[@]}"
else
  echo 'None of these packages is published yet, so install them all.'
  for repository in builddeps nvidia; do
    packages=("/packages/$repository"/*.rpm)
    if ((${#packages[@]} > 0)); then dnf config-manager setopt "*-$repository.enabled=1"; fi
  done
  present=("${!built[@]}")
  dnf -y install "${present[@]}"
fi

# dnf also succeeds when it finds nothing newer than what is installed. Another build with
# the same version and release is not newer, so users would keep the published package.
echo 'Installed now:'
for name in "${present[@]}"; do
  rpm --query "${built[$name]}"
  if [[ "$(rpm --query --queryformat '%{sha256header}' "${built[$name]}")" != "${digest[$name]}" ]]; then
    echo 'This is still the published package. The new one has the same version and release.'
    exit 1
  fi
done

kernel="$(find /lib/modules -mindepth 1 -maxdepth 1 -printf '%f\n' | sort -V | tail -n 1)"
echo "Newest kernel: $kernel"
test -s "/lib/modules/$kernel/vmlinuz"
test -s "/boot/initramfs-$kernel.img"
