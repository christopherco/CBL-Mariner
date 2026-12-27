#!/usr/bin/bash
# Run %check several times in one build, to find tests that pass only sometimes.
#   repeat-check.sh RUNS idle|busy HANG DEADLINE SCRIPT
# build() in component-check.sh makes rpmbuild call this in the mock root instead of
# "/bin/sh -e SCRIPT". The first run is that, with one more variable, and must end by
# DEADLINE (seconds since the epoch). The others follow, each from the state before the
# first one, unless the first two fail. With "busy", they compete with other processes
# for the CPUs. A run hangs if it uses almost no CPU time for HANG seconds. All runs must
# pass. Lines that start with "check-run:" separate them in the build log.
set -uo pipefail
# With job control, the tests get the default signal handlers and their own process group.
set -m

runs=$1 load=$2 hang=$3 deadline=$4 script=$5
minutes_for_repeats=90
# A run may take 5 minutes and this many times as long as the longest one that passed.
[[ "$load" == busy ]] && patience=4 || patience=2

# The last output may not end with a newline, for example if the tests hang.
say() { printf '\ncheck-run: %s\n' "$*"; }

# The tests are all processes that have the variable from run() or are in the process group
# of %check, and their children. Only a daemon with a clean environment is not found.
test_processes() {
  {
    grep --files-with-matches --null-data '^CHECK_RUN=' /proc/[0-9]*/environ | cut --delimiter=/ --fields=3
    # ID, parent and process group of everything but zombies.
    sed --quiet 's/^\([0-9]*\) (.*) [^ZX] \([0-9]*\) \([0-9]*\) .*/\1 \2 \3/p' /proc/[0-9]*/stat
  } 2>/dev/null | awk -v group="$group" '
    NF == 1 || $3 == group { tests[$1] }
    NF == 3 { parent[$1] = $2 }
    END {
      do {
        more = 0
        for (pid in parent) if (!(pid in tests) && (parent[pid] in tests)) { tests[pid]; more = 1 }
      } while (more)
      for (pid in tests) print pid
    }'
}

signal_tests() {
  local pids
  mapfile -t pids < <(test_processes)
  (( ${#pids[@]} == 0 )) || kill -"$1" "${pids[@]}" 2>/dev/null
}

# The CPU time that the tests have used, in 1/100 s. It shrinks when a process ends.
cpu_time() {
  local pid stat total=0
  for pid in $(test_processes); do
    read -r stat <"/proc/$pid/stat" || continue
    # The fields after the command: user and system time, also of finished children.
    read -ra stat <<<"${stat##*) }"
    total=$((total + stat[11] + stat[12] + stat[13] + stat[14]))
  done 2>/dev/null
  echo "$total"
}

# Print the stacks of all processes. eu-stack does that for native code, if the kernel lets
# it trace processes of the same user. Python (with faulthandler) and Go do it themselves
# when they get SIGABRT. All processes are stopped first, so that none reacts to the end of
# another one. The shell of %check stays stopped.
show_stacks() {
  local pid pids
  signal_tests STOP
  mapfile -t pids < <(test_processes | grep --invert-match --line-regexp "$group")
  for pid in "${pids[@]}"; do
    say "process $pid, child of $(sed -n 's/^PPid:\s*//p' "/proc/$pid/status"): $(tr '\0' ' ' <"/proc/$pid/cmdline" | cut --characters=-200)"
  done 2>/dev/null
  for pid in "${pids[@]}"; do
    say "stacks of process $pid, as far as available:"
    timeout 60 eu-stack --inlines --source --pid="$pid" | head --lines=500
    kill -ABRT "$pid"
    kill -CONT "$pid"
    sleep 1
  done 2>/dev/null
}

# Run the tests for at most this many seconds, with these variables in the environment.
# Set $stopped if they had to be stopped, because tests can return any exit code.
run() {
  local limit=$1 start=$EPOCHSECONDS steps=$((hang < 10 ? hang : 10)) measure_at=0 now last cpu=0 idle=
  local -a cpus=() # The CPU time at the last measurements, over HANG seconds.
  shift
  env CHECK_RUN="$n" "$@" /bin/sh -e "$script" &
  group=$!
  while kill -0 "$group" 2>/dev/null; do
    now=$EPOCHSECONDS
    if (( now >= measure_at )); then
      measure_at=$((now + hang / steps)) last=$cpu cpu=$(cpu_time)
      (( cpu >= last )) || cpus=()
      (( ${#cpus[@]} <= steps )) || cpus=("${cpus[@]:1}")
      cpus+=("$cpu")
      # A process that only waits can still wake up now and then.
      (( ${#cpus[@]} <= steps || cpu - cpus[0] >= 100 )) || idle=" It used less than 1 s of CPU time in the last $hang s."
    fi
    if [[ -n "$idle" ]] || (( now - start >= limit )); then
      say "$n did not finish in $((now - start)) s.$idle Its processes:"
      show_stacks
      signal_tests KILL
      wait "$group" 2>/dev/null
      stopped=true
      return 124
    fi
    sleep 1
  done
  wait "$group"
}

# Run the tests like run() and say how that went.
check() {
  local start=$EPOCHSECONDS rc=0 seconds
  stopped=
  run "$@" || rc=$?
  seconds=$((EPOCHSECONDS - start))
  if (( rc == 0 )); then
    say "$n passed in $seconds s"
    (( seconds <= longest )) || longest=$seconds
  else
    [[ -n "$stopped" ]] || say "$n failed with exit status $rc after $seconds s"
    result=$rc failures=$((failures + 1))
  fi
}

# Undo what the last run left behind: processes, changed files, caches such as Go's test
# results, and temporary files. Outside of a mock root, other programs use /tmp as well.
restore() {
  signal_tests KILL
  chmod --recursive u+rwX "$HOME" 2>/dev/null
  find "$HOME" -mindepth 1 -delete && cp --archive "$copy/state/." "$HOME" && cd "$PWD" || return
  [[ "$HOME" != /builddir ]] || find /tmp /var/tmp /dev/shm -mindepth 1 -maxdepth 1 -user "$(id --user)" \
    -newer "$copy/start" -exec rm --recursive --force {} + || true
}

clean_up() {
  signal_tests KILL
  kill "${loops[@]}" 2>/dev/null
  chmod --recursive u+rwX "$copy" 2>/dev/null
  rm --recursive --force "$copy"
}

copy="$(mktemp --directory /var/tmp/repeat-check.XXXXXX)"
group='' loops=() problem=''
trap clean_up EXIT
if (( runs > 1 )); then
  size=$(du --summarize --block-size=1M "$HOME" | cut --fields=1)
  if (( 3 * size > $(df --output=avail --block-size=1M /var/tmp | tail --lines=1) )); then
    problem="a copy of the build tree ($size MB) needs too much space"
  elif ! cp --archive "$HOME" "$copy/state"; then
    problem='cannot copy the build tree'
  fi
  [[ -z "$problem" ]] || { say "stopped after 1 of $runs runs: $problem"; runs=1; }
fi
touch "$copy/start"

n=1 result=0 failures=0 longest=0
(( EPOCHSECONDS < deadline )) || { say 'there is no time left for the tests'; exit 124; }
check "$((deadline - EPOCHSECONDS))"

end=$((EPOCHSECONDS + 60 * minutes_for_repeats))
for ((n = 2; n <= runs; n++)); do
  if (( n == 3 && failures == 2 )); then
    say "stopped after 2 of $runs runs: both failed"
    break
  fi
  # Until a run has passed, it is unknown how long one takes.
  now=$EPOCHSECONDS
  limit=$((longest > 0 ? 300 + patience * longest : end - now))
  if (( now + limit > end )); then
    say "stopped after $((n - 1)) of $runs runs: another one could take too long"
    break
  fi
  if [[ "$load" == busy && ${#loops[@]} == 0 ]]; then
    for ((i = 2 * $(nproc); i > 0; i--)); do
      while :; do :; done &
      loops+=("$!")
    done
  fi
  # The packages come from this tree, so it must be complete.
  restore || { say 'cannot restore the build tree'; exit 1; }
  check "$limit" PYTHONFAULTHANDLER=1
done
exit "$result"
