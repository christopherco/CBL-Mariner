# Azure Linux 4.0 counterpart of azldev-runner.Dockerfile, for jobs that must
# drive azldev and mock from the release they are validating. Same contract:
# bind-mount the checkout at /workdir and pass AZLDEV_VERSION from its
# .azldev-version.
FROM mcr.microsoft.com/azurelinux/core:4

RUN dnf -y upgrade \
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
