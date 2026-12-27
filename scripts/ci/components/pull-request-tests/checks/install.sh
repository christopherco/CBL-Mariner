# Check that every package that gets published can still be installed, also those that this
# system does not have: on an empty system, with only the repositories that users of the
# package have. A test transaction resolves dependencies and file conflicts and changes
# nothing.
set -euo pipefail
shopt -s nullglob

# Run `dnf install` for a system that has the default repositories and REPOSITORY.
#   install REPOSITORY OPTION..
# An emulated VM needs minutes to load and check packages. So this uses the metadata that
# the system has already, and leaves out recommended packages, which dnf can do without.
install() {
  dnf install --installroot="$PWD/empty" --use-host-config --setopt=cachedir=/var/cache/libdnf5 \
    --setopt=install_weak_deps=False --disable-repo='*-builddeps,*-nvidia' \
    --enable-repo="azurelinux-$1,pull-request-base,pull-request-$1" "${@:2}"
}

result=77
for repository in base builddeps nvidia; do
  packages=("/packages/$repository"/*.rpm)
  if ((${#packages[@]} == 0)); then continue; fi
  if ((result == 77)); then result=0; fi
  echo "=== Packages for the repository $repository"
  if install "$repository" -y --setopt=tsflags=test "${packages[@]}"; then continue; fi

  echo 'They cannot all be installed together, which may be intended. Trying each one.'
  for package in "${packages[@]}"; do
    if install "$repository" -y --setopt=tsflags=test "$package"; then continue; fi
    # Is that new? With --skip-broken, dnf has nothing to do for a package that is broken
    # and succeeds. For a good one it stops at the question and fails.
    name="$(rpm --query --package --nosignature --queryformat '%{name}' "$package")"
    if install "$repository" --assumeno --skip-broken --disable-repo='pull-request-*' "$name"; then
      echo "Cannot be installed, but neither can the published one: ${package##*/}"
    else
      echo "Cannot be installed: ${package##*/}"
      result=1
    fi
  done
done
for package in /packages/*/*.rpm; do
  case "$package" in
    /packages/base/* | /packages/builddeps/* | /packages/nvidia/*) ;;
    *) echo "Not checked, because users do not get it: ${package##*/}" ;;
  esac
done
exit "$result"
