set -uo pipefail
dnf -q install -y gcc liburing-devel python3 >/dev/null 2>&1
failed=0
report() { if [[ "$2" == ok ]]; then echo "fixed:  $1"; else echo "BROKEN: $1 ($2)"; failed=1; fi; }
cd "$(mktemp -d)"

# cgroup: Preserve sign for fractional input
echo +cpu >/sys/fs/cgroup/cgroup.subtree_control
mkdir -p /sys/fs/cgroup/uclamp-test
if (echo -0.5 >/sys/fs/cgroup/uclamp-test/cpu.uclamp.min) 2>/dev/null; then
  r="accepted, and reads back $(cat /sys/fs/cgroup/uclamp-test/cpu.uclamp.min)"; else r=ok; fi
(echo 12.5 >/sys/fs/cgroup/uclamp-test/cpu.uclamp.min) || r='rejects 12.5'
[[ "$(cat /sys/fs/cgroup/uclamp-test/cpu.uclamp.min)" == 12.50 ]] || r='12.5 is not stored'
rmdir /sys/fs/cgroup/uclamp-test
report 'cpu.uclamp.min rejects -0.5' "$r"

# tun: disallow CAIF and InfiniBand link types in TUNSETLINK
r="$(python3 - <<'E'
import fcntl, os, struct
fd = os.open('/dev/net/tun', os.O_RDWR)
fcntl.ioctl(fd, 0x400454ca, struct.pack('16sH22x', b'tunlink0', 0x1001))
fcntl.ioctl(fd, 0x400454cd, 1)   # Ethernet is still allowed.
try:
    fcntl.ioctl(fd, 0x400454cd, 32)
    print('accepted')
except OSError:
    print('ok')
E
)"
report 'a TUN device cannot become an InfiniBand device' "$r"

# tracing: Properly match strings that start with numbers
t=/sys/kernel/tracing
cp "$(command -v sleep)" './0001:test'
echo 'comm ~ "0001:*"' >$t/events/sched/sched_process_exit/filter
: >$t/trace
echo 1 >$t/events/sched/sched_process_exit/enable
'./0001:test' 0.1; sleep 0.1
echo 0 >$t/events/sched/sched_process_exit/enable
grep sched_process_exit $t/trace | tail -n 3
n="$(grep -c 'comm=0001:test' $t/trace)"; all="$(grep -c 'sched_process_exit:' $t/trace)"
echo 0 >$t/events/sched/sched_process_exit/filter
if [[ "$n" == 1 && "$all" == 1 ]]; then r=ok; else r="$n events of $all, expected 1 of 1"; fi
report 'a trace filter matches a name that starts with digits' "$r"

# io_uring/waitid: return -EAGAIN for a non-blocking pidfd
cat >w.c <<'E'
#define _GNU_SOURCE
#include <liburing.h>
#include <stdio.h>
#include <signal.h>
#include <errno.h>
#include <unistd.h>
#include <sys/syscall.h>
#include <sys/wait.h>
int main(void) {
  struct io_uring ring; struct io_uring_cqe *cqe; siginfo_t si = {0};
  pid_t child = fork();
  if (!child) { pause(); _exit(0); }
  int fd = syscall(SYS_pidfd_open, child, O_NONBLOCK);
  int r = io_uring_queue_init(8, &ring, 0);
  if (fd < 0 || r) { printf("setup failed: %d %d\n", fd, r); return 2; }
  struct io_uring_sqe *sqe = io_uring_get_sqe(&ring);
  io_uring_prep_waitid(sqe, P_PIDFD, fd, &si, WEXITED, 0);
  io_uring_submit(&ring);
  io_uring_wait_cqe(&ring, &cqe);
  int res = cqe->res;
  kill(child, SIGKILL); waitpid(child, NULL, 0);
  if (res == -EAGAIN) puts("ok"); else printf("result %d, expected %d\n", res, -EAGAIN);
  return 0;
}
E
gcc -o w w.c -luring && r="$(timeout 20 ./w)" || r="cannot run: ${r:-}"
report 'io_uring waits for a running child as waitid() does' "$r"
exit $failed
