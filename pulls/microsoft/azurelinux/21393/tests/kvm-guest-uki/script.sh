set -euo pipefail
dnf -q install -y qemu-kvm edk2-ovmf mtools dosfstools "kernel-uki-virt-$(uname -r)" >/dev/null 2>&1
rpm -q kernel-uki-virt
uki="/lib/modules/$(uname -r)/vmlinuz-virt.efi"
cd "$(mktemp -d)"
# The firmware starts the image from an EFI system partition.
truncate -s 300M esp.img; mkfs.vfat esp.img >/dev/null
mmd -i esp.img ::/EFI ::/EFI/BOOT
mcopy -i esp.img "$uki" ::/EFI/BOOT/BOOTX64.EFI
cp /usr/share/edk2/ovmf/OVMF_VARS.fd vars.fd
# There is no root file system, so the guest gets as far as the initramfs.
# KVM is nested here and slow, so allow ten minutes.
qemu-kvm -machine q35,accel=kvm -cpu host -smp 2 -m 1024 -display none -no-reboot \
  -drive if=pflash,format=raw,readonly=on,file=/usr/share/edk2/ovmf/OVMF_CODE.fd -drive if=pflash,format=raw,file=vars.fd \
  -drive file=esp.img,format=raw,if=virtio -serial file:serial.raw & qemu=$!
trap 'kill $qemu 2>/dev/null || true' EXIT
for _ in $(seq 120); do
  sleep 5
  if grep -aqE 'Reached target.*(Basic System|Initrd Root Device)|Kernel panic' serial.raw || ! kill -0 $qemu; then break; fi
done
echo "Stopped after $SECONDS s"
tr -d '\r' <serial.raw >serial.log
grep -aE 'Linux version|Hypervisor detected|tsc: |clocksource: Switched|smp: Brought|systemd\[1\]: (Running|Detected)|Reached target|Kernel panic' serial.log | cut -c1-150 | head -n 30
echo '== Last lines'; tail -n 12 serial.log | cut -c1-150
grep -aqF "Linux version $(uname -r)" serial.log
grep -aq 'Brought up 1 node, 2 CPUs' serial.log
grep -aqF 'systemd[1]' serial.log
if grep -aE 'Kernel panic|BUG:|WARNING: CPU|soft lockup|Oops' serial.log; then exit 1; fi
echo 'The guest started its kernel and systemd'
