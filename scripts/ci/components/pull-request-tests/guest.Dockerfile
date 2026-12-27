# The system in the test VMs: Azure Linux 4 as published, without anything from the
# pull request. COMPONENTS are the source packages that the pull request changes.
# Their published packages are installed too, so that the VM can upgrade them.
FROM mcr.microsoft.com/azurelinux/core:4 AS system

# dracut-config-generic makes the initramfs fit any machine, as in the images for Azure.
RUN dnf -y upgrade \
    && dnf -y install --setopt=install_weak_deps=False \
        diffutils dnf5-plugins dracut dracut-config-generic file findutils gawk grep gzip \
        iproute kernel kmod openssh-server procps-ng sed sudo systemd systemd-networkd \
        systemd-resolved systemd-udev tar util-linux which xz

# Azure Linux publishes more packages than those in the repositories that it configures.
COPY <<'EOF' /etc/yum.repos.d/azurelinux-more.repo
[azurelinux-builddeps]
name=Azure Linux 4 - Build dependencies
baseurl=https://packages.microsoft.com/azurelinux/4/prod/builddeps/$basearch
enabled=0
gpgcheck=1
gpgkey=file:///etc/pki/rpm-gpg/RPM-GPG-KEY-azurelinux-$releasever-$basearch

[azurelinux-nvidia]
name=Azure Linux 4 - NVIDIA
baseurl=https://packages.microsoft.com/azurelinux/4/prod/nvidia/$basearch
enabled=0
gpgcheck=1
gpgkey=file:///etc/pki/rpm-gpg/RPM-GPG-KEY-azurelinux-$releasever-$basearch
EOF

# The packages of the pull request, separated in the same way. Off until the VM for the
# pull request turns them on.
COPY <<'EOF' /etc/yum.repos.d/pull-request.repo
[pull-request-base]
name=Pull request - Base
baseurl=file:///packages/base
enabled=0
gpgcheck=0
priority=1

[pull-request-builddeps]
name=Pull request - Build dependencies
baseurl=file:///packages/builddeps
enabled=0
gpgcheck=0
priority=1

[pull-request-nvidia]
name=Pull request - NVIDIA
baseurl=file:///packages/nvidia
enabled=0
gpgcheck=0
priority=1
EOF

# Whoever uses a component that is not in base has configured the repository that it is in.
# This image is made for containers, so a package may have to replace its smaller variant.
ARG COMPONENTS
RUN set -eu; \
    for component in $COMPONENTS; do \
        for repository in base builddeps nvidia; do \
            packages="$(dnf -q repoquery --enable-repo=azurelinux-$repository --latest-limit=1 \
                --queryformat='%{source_name} %{name}\n' | awk -v source="$component" '$1 == source { print $2 }')"; \
            if [ -n "$packages" ]; then break; fi; \
        done; \
        if [ -z "$packages" ]; then continue; fi; \
        if echo "$packages" | grep -Fqx "$component"; then packages=$component; fi; \
        dnf config-manager setopt azurelinux-$repository.enabled=1; \
        dnf -y install --allowerasing $packages || dnf -y install --skip-broken $packages; \
    done; \
    dnf clean packages

COPY <<'EOF' /etc/fstab
/dev/vda / ext4 defaults 0 1
/dev/vdb /packages ext4 ro 0 0
EOF

# Virtual devices have a kind. Without this condition, systemd-networkd would also take over
# those of containers, which then lose their connection.
COPY <<'EOF' /etc/systemd/network/80-test-vm.network
[Match]
Type=ether
Kind=!*
[Network]
DHCP=yes
EOF

# azurelinux-release turns root logins off in 50-permit-root-login.conf. The first file wins.
COPY <<'EOF' /etc/ssh/sshd_config.d/00-test-vm.conf
PermitRootLogin prohibit-password
EOF

ARG SSH_KEY
RUN set -eu; \
    install -d -m 0700 /root/.ssh; \
    echo "$SSH_KEY" > /root/.ssh/authorized_keys; \
    ssh-keygen -A; \
    mkdir /packages; \
    systemctl enable sshd systemd-networkd systemd-resolved; \
    systemctl disable dnf-makecache.timer; \
    systemctl set-default multi-user.target

FROM mcr.microsoft.com/azurelinux/core:4
RUN dnf -y install --setopt=install_weak_deps=False e2fsprogs qemu-img && dnf clean all
COPY --from=system / /system
# Files that Docker manages in the first stage and that a real system needs.
RUN ln -sf ../run/systemd/resolve/stub-resolv.conf /system/etc/resolv.conf \
    && echo test-vm > /system/etc/hostname \
    && : > /system/etc/machine-id
