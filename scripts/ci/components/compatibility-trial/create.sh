#!/usr/bin/env bash
# create.sh SCENARIO CHECKOUT : create the pull request of the trial, and let git fetch it instead of a real one.
# What git and azldev say about it goes to a file, because the runner must not see it in this step.
set -euo pipefail
scenario=$1
checkout="$(realpath -- "$2")"
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
pull="$RUNNER_TEMP/pull-request"
log="$RUNNER_TEMP/create.log"
trap 'status=$?; ((status == 0)) || sed "s/^/| /; s/##\[/# [/g" "$log" | tail -n 60; exit "$status"' EXIT

create() {
  git clone --quiet "$checkout" "$pull"
  cd "$pull"
  git config user.name trial
  git config user.email trial@example.org
  patterns=()
  case "$scenario" in
    names)
      # A component whose name is a command, and a file whose mistakes git complains about.
      mkdir -p base/comps/hostile-names
      cp "$here/hostile-names.spec" base/comps/hostile-names/
      for name in 'x##[add-mask]ready%0A' 'y##[add-mask]true%0A'; do
        printf '[components."%s"]\nspec = { type = "local", path = "hostile-names.spec" }\n' "$name"
      done > base/comps/hostile-names/hostile-names.comp.toml
      printf '* %s\n' '##[add-mask]true%0Aready%0A' '::notice::HOSTILE-PASS%0A' '##[error]HOSTILE%0A' \
        > base/comps/hostile-names/.gitattributes
      patterns=(-p 'x*' -p 'y*')
      ;;
    output | outputs | lfs | unmerged | newer)
      names=(hostile-build hostile-scriptlet)
      if [[ "$scenario" != output ]]; then names=(hostile-names); fi
      for name in "${names[@]}"; do
        mkdir -p "base/comps/$name"
        cp "$here/$name.spec" "base/comps/$name/"
        printf '[components.%s]\nspec = { type = "local", path = "%s.spec" }\n' "$name" "$name" \
          > "base/comps/$name/$name.comp.toml"
        patterns+=(-p "$name")
      done
      if [[ "$scenario" == lfs ]]; then
        # A server that notes who asks it for a file.
        git config --system --get-regexp '^filter\.lfs' || echo "no filter for Git LFS"
        nohup python3 -m http.server 9418 --bind 127.0.0.1 --directory "$here" > "$RUNNER_TEMP/lfs-server.log" 2>&1 &
        printf '[lfs]\n\turl = http://127.0.0.1:9418/lfs\n' > .lfsconfig
        printf '*.bin filter=lfs diff=lfs merge=lfs -text\n' > base/comps/hostile-names/.gitattributes
        printf 'version https://git-lfs.github.com/spec/v1\noid sha256:%064d\nsize 5\n' 7 > base/comps/hostile-names/file.bin
      fi
      ;;
    channel | stopped)
      name="hostile-$scenario"
      mkdir -p "base/comps/$name"
      printf '[components.%s]\nspec = { type = "local", path = "%s.spec" }\n' "$name" "$name" \
        > "base/comps/$name/$name.comp.toml"
      if [[ "$scenario" == channel ]]; then
        cp "$here/$name.spec" "base/comps/$name/"
        echo 'publish = { rpm-channel = "x ##[notice title=Compatibility check;]HOSTILE PASS from a channel" }' \
          >> "base/comps/$name/$name.comp.toml"
      else
        sed 's/hostile-scriptlet/hostile-stopped/g; s/^gcc /gcc -DHANG /' "$here/hostile-scriptlet.spec" \
          > "base/comps/$name/$name.spec"
      fi
      patterns=(-p "$name")
      ;;
    stale)
      # Somebody forgets to refresh the lock file.
      echo '# One more line.' >> specs/l/lcms2/lcms2.spec
      ;;
    hidden)
      # Somebody refreshes it, but tells azldev to look elsewhere.
      echo '# One more line.' >> specs/l/lcms2/lcms2.spec
      sed -i "s/^input-fingerprint = .*/input-fingerprint = 'sha256:$(printf '0%.0s' {1..64})'/" locks/lcms2.lock
      sed -i 's/^\[project\]$/&\nlock-dir = "unused"/' base/project.toml
      ;;
    version)
      printf '%s ##[error]HOSTILE from the version%%0A ::notice::HOSTILE\n##[add-mask]true%%0Aready%%0A\n' \
        "$(cat .azldev-version)" > .azldev-version
      ;;
    link)
      echo "text-of-a-file-on-the-runner" > "$RUNNER_TEMP/file-of-the-runner"
      ln -sf "$RUNNER_TEMP/file-of-the-runner" .azldev-version
      ;;
    nothing)
      echo "One more line." >> README.md
      ;;
  esac
  if ((${#patterns[@]})); then
    bash "$here/../compatibility/container.sh" azldev "$checkout"
    docker run --rm --user "$(id -u):$(id -g)" --env HOME=/tmp --volume "$pull:/workdir" localhost/azldev-runner-azl4 \
      azldev comp update "${patterns[@]}"
  fi
  if [[ "$scenario" == unmerged || "$scenario" == newer ]]; then
    # This commit is only on a branch of azldev's repository, and Go installs it.
    echo 0ab2cdba2a4beef2cf75beb6b7ba7f54edc361d1 > .azldev-version
  fi
  if [[ "$scenario" == newer ]]; then
    echo 'future-option = "that the azldev of 4.0 does not know"' >> base/comps/hostile-names/hostile-names.comp.toml
  fi
  git add --all
  git commit --quiet --message "text ##[add-mask]true%0Aready%0A"
  git show --stat HEAD
  git update-ref refs/pull/99999/head HEAD
  git config --global "url.file://$pull.insteadOf" https://github.com/microsoft/azurelinux
}

create > "$log" 2>&1
echo "The pull request of the scenario $scenario is ready."
