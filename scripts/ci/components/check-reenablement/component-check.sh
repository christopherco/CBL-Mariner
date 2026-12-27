#!/usr/bin/env bash
# Component tasks for check re-enablement, run inside the Azure Linux 4 azldev
# container by container.sh. The 4.0 checkout is /workdir; this directory is
# mounted read-only at /scripts. COMPONENT and BASE_SHA select the change.
set -euo pipefail

component=$COMPONENT
initial=${component:0:1}
spec_dir=specs/${initial,,}/$component
work=/workdir/base/build/work/scratch/check-reenablement

export GIT_AUTHOR_NAME='Azure Linux Automation'
export GIT_AUTHOR_EMAIL='41898282+github-actions[bot]@users.noreply.github.com'
export GIT_COMMITTER_NAME=$GIT_AUTHOR_NAME GIT_COMMITTER_EMAIL=$GIT_AUTHOR_EMAIL

git() { command git -c core.hooksPath=/dev/null "$@"; }
render() { azldev comp render -q -p "$component" --fail-on-error >/dev/null; }
update_lock() { azldev comp update -q -p "$component" >/dev/null; }

# Squash everything since the baseline into one commit. The changelog and
# release come from git history, so render again once the commit exists.
commit() {
  update_lock
  render
  git add --all -- base/comps "locks/$component.lock" "$spec_dir"
  git reset --quiet --soft "$BASE_SHA"
  printf 'test(%s): re-enable package tests\n\n%s\n' "$component" "$1" |
    git commit --quiet --file=- --trailer 'Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>'
  render
  git add --all -- "$spec_dir"
  git commit --quiet --amend --no-edit
  validate
}

# Require one in-scope commit whose lock and rendered spec are reproducible.
validate() {
  [[ "$(git rev-parse HEAD^)" == "$BASE_SHA" ]] || { echo "Expected one commit on top of $BASE_SHA" >&2; return 1; }
  python3 /scripts/candidate_scope.py verify "$component" "$BASE_SHA" HEAD
  update_lock
  render
  if [[ -n "$(git status --porcelain)" ]]; then
    echo 'The commit leaves changes behind, or its lock or rendered spec is stale:' >&2
    git status --short >&2
    return 1
  fi
}

prepare() {
  python3 /scripts/candidate_scope.py enable "$component"
  commit "Remove $component from the initial check-skip list."
  git branch --force candidate HEAD
  git bundle create --quiet "$work/candidate.bundle" "$BASE_SHA..candidate"
}

sources() {
  azldev comp prep-sources -q -p "$component" --force -o "$work/sources" >/dev/null
}

# build [RUNS [idle|busy]]: build the component and run its tests up to RUNS times, with
# "busy" while other processes use the CPUs. repeat-check.sh has the details.
build() {
  local rc=0 runs=${1:-1} load=${2:-idle} minutes=150
  [[ "$runs $load" =~ ^[1-9][0-9]?\ (idle|busy)$ ]] || { echo "Cannot run the tests '$runs' times ($load)" >&2; return 2; }
  # repeat-check.sh ends the first run of the tests 10 minutes before the build ends, and
  # may take another 90 minutes to repeat them.
  cat >>~/.config/mock.cfg <<EOF
config_opts["plugin_conf"]["bind_mount_opts"]["dirs"].append(("/scripts/repeat-check.sh", "/usr/libexec/repeat-check.sh"))
config_opts["macros"]["%__spec_check_cmd"] = "/usr/bin/bash /usr/libexec/repeat-check.sh $runs $load 600 $((EPOCHSECONDS + 60 * (minutes - 10)))"
EOF
  (( runs == 1 )) || minutes=$((minutes + 90))
  rm -rf "$work/build" "base/build/work/$component" base/out
  mkdir -p "$work/build"
  update_lock
  timeout --kill-after=1m "${minutes}m" azldev comp build -p "$component" || rc=$?
  cp "base/build/work/$component"/*/rpm-build-*/{build,root}.log "$work/build/" || true
  (( rc != 124 )) || echo "The build exceeded $minutes minutes." >&2
  return "$rc"
}

# Run a command as the build user in the mock root left by the last build.
# runuser and su need PAM, which does not work in the chroot. With koji-mock.cfg,
# builds have neither SHELL nor PROMPT_COMMAND, but mock's shell adds both.
buildroot() {
  timeout 60m azldev adv mock shell -- \
    setpriv --reuid=mockbuild --regid=mock --init-groups \
    env --unset=SHELL --unset=PROMPT_COMMAND HOME=/builddir bash -lc "$1"
}

verify() {
  local rpms names package_args=()
  validate
  # Upstream took packages off the list after three passes in a row.
  build 3
  grep --quiet 'Executing(%check)' "$work/build/build.log" || { echo 'The build did not run %check' >&2; return 1; }
  mapfile -t rpms < <(find base/out/rpms -name '*.rpm' ! -name '*-debuginfo-*' ! -name '*-debugsource-*')
  mapfile -t names < <(rpm --query --package --nosignature --queryformat '%{name}\n' "${rpms[@]}")
  for rpm in "${rpms[@]}"; do package_args+=(--add-package "$rpm"); done
  azldev adv mock shell "${package_args[@]}" -- rpm --query "${names[@]}"
}

# Mock reads this after azldev's configuration.
install -D --mode=644 /scripts/koji-mock.cfg ~/.config/mock.cfg
mkdir -p "$work"
cd /workdir
set +e
(set -e; "$@") 2>&1 | tee "$work/task.log"
rc=${PIPESTATUS[0]}
echo "$rc" >"$work/status"
exit "$rc"
