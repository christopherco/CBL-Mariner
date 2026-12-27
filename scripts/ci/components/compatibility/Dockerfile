# Adds the tools of the comparison to the azldev image. All of them come from Azure Linux
# itself, so packages are compared, resolved and installed as they are on customers' systems.
FROM localhost/azldev-runner-azl4

USER root
RUN dnf -y install \
        binutils \
        createrepo_c \
        curl \
        dnf5 \
        gcc \
        libabigail \
        python3-createrepo_c \
        python3-rpm \
        python3-solv \
    && dnf clean all

# A crash in one of the native modules leaves a trace in the log.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONFAULTHANDLER=1
