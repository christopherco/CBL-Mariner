# An Azure Linux 4.0 root filesystem to boot, plus the QEMU that boots it. The
# kernel installed here is a released one: boot-kernel.py starts it only after a
# failed boot, to find out whether the new kernel or this test is at fault.
FROM mcr.microsoft.com/azurelinux/core:4

# boot-kernel.py makes each initramfs itself, so installing a kernel must not.
ENV KERNEL_INSTALL_BYPASS=1
RUN case "$(uname -m)" in \
      x86_64) emulator='qemu-system-x86-core edk2-ovmf' ;; \
      aarch64) emulator='qemu-system-aarch64-core edk2-aarch64' ;; \
    esac \
    && dnf -y --setopt=install_weak_deps=False install \
      cpio \
      dracut \
      e2fsprogs \
      kernel-core \
      kernel-modules-core \
      kmod \
      python3 \
      systemd \
      systemd-udev \
      util-linux \
      $emulator \
    && dnf clean all

COPY kernel-boot-test.sh /usr/libexec/kernel-boot-test
COPY kernel-boot-test.service /etc/systemd/system/
RUN systemctl enable kernel-boot-test.service
COPY boot-kernel.py /usr/libexec/boot-kernel.py

ENTRYPOINT ["python3", "/usr/libexec/boot-kernel.py"]
