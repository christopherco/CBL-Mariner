# Azure Linux 4.0 counterpart of azldev-runner.Dockerfile, for jobs that must
# drive azldev and mock from the release they are validating. Same contract:
# bind-mount the checkout at /workdir and pass AZLDEV_VERSION from its
# .azldev-version.
#
# MCR publishes the 4.0 base image only in its beta repository, so the first
# step moves it onto the production package repositories, verified with the
# signing key the image already carries. The digest is a multi-arch index
# (linux/amd64 and linux/arm64).
FROM mcr.microsoft.com/azurelinux-beta/base/core:4.0@sha256:63ef5dda2fb5681ae3aa5c9597a8c4b24364da91ec459b419fa3c38160595fae

RUN arch="$(uname -m)" \
    && dnf -y --disablerepo='*' \
        --repofrompath="azl4-prod,https://packages.microsoft.com/azurelinux/4/prod/base/${arch}" \
        --setopt=azl4-prod.gpgcheck=1 \
        --setopt=azl4-prod.gpgkey="file:///etc/pki/rpm-gpg/RPM-GPG-KEY-azurelinux-4.0-${arch}" \
        upgrade azurelinux-gpg-keys azurelinux-repos \
    && dnf -y --refresh upgrade \
    && dnf -y install \
        ca-certificates \
        gcc \
        git-core \
        golang \
        jq \
        mock \
        mock-rpmautospec \
        python3 \
        shadow-utils \
        sudo \
    && dnf clean all

ARG AZLDEV_VERSION
RUN test -n "${AZLDEV_VERSION}" || { echo "ERROR: AZLDEV_VERSION build-arg is required (read from .azldev-version)" >&2; exit 1; } \
    && GOBIN=/usr/local/bin go install \
    "github.com/microsoft/azure-linux-dev-tools/cmd/azldev@${AZLDEV_VERSION}" \
    && rm -rf /root/go /root/.cache

ARG UID=1000

RUN useradd -u "${UID}" -G mock -m builduser

USER builduser
WORKDIR /workdir
