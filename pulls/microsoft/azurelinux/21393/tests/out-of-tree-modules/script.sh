set -euo pipefail
k="$(uname -r)"
repos=azurelinux-nvidia
[[ "$BUILD" == pull-request ]] && repos+=,pull-request-nvidia
version="${k%.*}"; version="${version%.azl4}"; version="${version/-/.}"
dnf -q install -y "kernel-devel-$k" gcc make >/dev/null 2>&1
dir="$(mktemp -d)"; cd "$dir"
cat >hello.c <<'E'
#include <linux/module.h>
#include <linux/proc_fs.h>
#include <linux/seq_file.h>
static int show(struct seq_file *m, void *v) { seq_printf(m, "answer %d\n", 42); return 0; }
static int __init start(void) { return proc_create_single("hello-test", 0, NULL, show) ? 0 : -ENOMEM; }
static void __exit stop(void) { remove_proc_entry("hello-test", NULL); }
module_init(start); module_exit(stop);
MODULE_LICENSE("GPL");
E
echo 'obj-m := hello.o' >Makefile
make -s -C "/lib/modules/$k/build" M="$dir" modules 2>/dev/null
insmod hello.ko
[[ "$(cat /proc/hello-test)" == 'answer 42' ]]
echo 'A module built with kernel-devel works'
rmmod hello

dnf install -y --enable-repo="$repos" "kmod-nvidia-open-*$version*" "mlnx-ofa_kernel-modules-*$version*" "xpmem-modules-*$version*" "libxpmem-devel-*$version*" >/tmp/dnf.log 2>&1 || { tail -n 20 /tmp/dnf.log; exit 1; }
rpm -qa 'kmod-nvidia*' 'mlnx-ofa*modules' 'xpmem*' 'libxpmem*'
depmod -a "$k"
echo '== All modules match the kernel'
mapfile -t files < <(rpm -ql $(rpm -qa 'kmod-nvidia-open*' 'mlnx-ofa_kernel-modules' 'xpmem-modules') | grep '\.ko')
echo "Modules: ${#files[@]}"
((${#files[@]} > 10))
for f in "${files[@]}"; do [[ "$(modinfo -F vermagic "$f")" == "$k "* ]] || { echo "Wrong: $f"; exit 1; }; done
echo '== Load them'
modprobe -r mlx5_ib mlx5_core 2>/dev/null || true
modprobe mlx5_ib
lsmod >lsmod.txt
grep -E '^(mlx5|ib_|mlx_compat)' lsmod.txt
grep -q '^mlx_compat' lsmod.txt
# There is no GPU here, so the driver must say so, and not that it does not fit the kernel.
dmesg --clear
modprobe nvidia >nvidia.log 2>&1 || true
dmesg >dmesg.txt
cat nvidia.log dmesg.txt
if grep -qiE 'unknown symbol|disagrees|invalid argument|exec format' nvidia.log dmesg.txt; then exit 1; fi
grep -q 'No NVIDIA GPU found' dmesg.txt
echo '== Share memory between two processes with XPMEM'
modprobe xpmem
cat >x.c <<'E'
#include <xpmem.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/wait.h>
int main(void) {
  size_t n = 1 << 20; char *p; int s;
  if (posix_memalign((void **)&p, 4096, n)) return 1;
  memset(p, 'a', n);
  xpmem_segid_t id = xpmem_make(p, n, XPMEM_PERMIT_MODE, (void *)0600);
  if (id == -1) { perror("make"); return 1; }
  if (!fork()) {
    struct xpmem_addr a = { xpmem_get(id, XPMEM_RDWR, XPMEM_PERMIT_MODE, NULL), 0 };
    char *q = xpmem_attach(a, n, NULL);
    if (a.apid == -1 || q == (void *)-1) { perror("attach"); _exit(1); }
    for (size_t i = 0; i < n; i++) if (q[i] != 'a') _exit(2);
    memset(q, 'b', n); xpmem_detach(q); xpmem_release(a.apid); _exit(0);
  }
  wait(&s);
  for (size_t i = 0; i < n; i++) if (p[i] != 'b') return 3;
  printf("The child read and changed 1 MiB, exit status %d\n", s);
  return s != 0;
}
E
gcc -o x x.c -lxpmem && ./x
