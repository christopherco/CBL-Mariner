set -euo pipefail
dnf -q install -y perf bpftrace python3 >/dev/null 2>&1
cd "$(mktemp -d)"
t=/sys/kernel/tracing
echo 0 >$t/events/enable; echo >$t/kprobe_events || true; : >$t/trace
cat >calls.py <<'E'
import os
for i in range(1000):
    os.close(os.open('/dev/null', os.O_RDONLY))
E
python3 -c '
import os
while True: os.close(os.open("/dev/null", os.O_RDONLY))' & load=$!
trap 'kill $load 2>/dev/null || true' EXIT
echo '== A probe inside a function, which x86_64 optimizes, switched on and off 30 times during calls'
# Find an instruction inside the function where the kernel accepts a probe.
for offset in $(seq 8 4 200) $(seq 9 200); do
  echo "p:inside do_sys_openat2+$offset" >$t/kprobe_events 2>/dev/null || continue
  echo 1 >$t/events/kprobes/inside/enable 2>/dev/null || continue
  sleep 1
  state="$(grep 'do_sys_openat2+' /sys/kernel/debug/kprobes/list || true)"
  hits="$(awk '$1 == "inside" {print $2}' $t/kprobe_profile)"
  echo 0 >$t/events/kprobes/inside/enable
  [[ "$state" != *FTRACE* ]] && ((hits > 0)) && { echo "$state hits=$hits"; break; }
done
((hits > 0))
for i in $(seq 30); do
  echo 1 >$t/events/kprobes/inside/enable; sleep 0.0$((i % 10))
  echo 0 >$t/events/kprobes/inside/enable
done
echo 1 >$t/events/kprobes/inside/enable; sleep 5
grep 'do_sys_openat2+' /sys/kernel/debug/kprobes/list
if [[ "$(uname -m)" == x86_64 ]]; then grep 'do_sys_openat2+' /sys/kernel/debug/kprobes/list | grep OPTIMIZED; fi
echo 0 >$t/events/kprobes/inside/enable
kill $load; wait $load 2>/dev/null || true
echo '== Every call and return is counted'
echo 'p:entry do_sys_openat2' >$t/kprobe_events
echo 'r:return do_sys_openat2 ret=$retval' >>$t/kprobe_events
perf stat -x, -e kprobes:entry,kprobes:return -o stat.txt python3 calls.py
grep kprobes stat.txt
for event in entry return; do
  n="$(awk -F, -v e="kprobes:$event" '$3 == e {print $1}' stat.txt)"
  ((n >= 1000 && n < 1500))
done
echo >$t/kprobe_events
echo '== bpftrace counts as many calls of the function as system calls'
calls=tracepoint:syscalls:sys_enter_openat,tracepoint:syscalls:sys_enter_openat2
# aarch64 does not have the old system call open().
[[ "$(uname -m)" == x86_64 ]] && calls+=,tracepoint:syscalls:sys_enter_open
bpftrace -e "kprobe:do_sys_openat2 /comm == \"python3\"/ {@k = count()} $calls /comm == \"python3\"/ {@t = count()}" -c "$(command -v python3) calls.py" >bt.txt 2>&1 || { cat bt.txt; exit 1; }
cat bt.txt
k="$(awk '/@k:/ {print $2}' bt.txt)"; s="$(awk '/@t:/ {print $2}' bt.txt)"
((k >= 1000 && k == s))
echo '== perf record finds the busy library'
perf record -q -e cpu-clock -F 500 -o perf.data -- python3 -c '
import hashlib
for i in range(60): hashlib.sha256(bytes(5000000)).digest()' >/dev/null 2>&1
perf report -i perf.data --stdio --sort dso 2>/dev/null >report.txt
grep -v '^#' report.txt | grep . | head -n 4
grep -qE 'crypto|python' report.txt
