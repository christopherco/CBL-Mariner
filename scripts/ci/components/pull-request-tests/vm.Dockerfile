# Runs one test VM. QEMU is confined to this container, which needs no privileges.
FROM mcr.microsoft.com/azurelinux/core:4

RUN dnf -y install --setopt=install_weak_deps=False \
        createrepo_c e2fsprogs edk2-aarch64 edk2-ovmf openssh-clients qemu-img \
        qemu-system-aarch64-core qemu-system-x86-core shadow-utils \
    && dnf clean all

# ssh refuses to run for a user without an account.
ARG UID=1000
RUN useradd --uid "$UID" vm
USER vm
WORKDIR /vm
