ARG UBUNTU_IMAGE=ubuntu:26.04
FROM ${UBUNTU_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive \
    LIBMPV_BUILD_CONTAINER=1 \
    PYTHONUNBUFFERED=1

RUN apt update && apt install -y --no-install-recommends \
    ca-certificates curl gnupg git python3 python3-pip python3-venv \
    build-essential clang lld llvm cmake \
    pkg-config autoconf automake libtool libtool-bin \
    gettext autopoint gperf nasm yasm patch unzip xz-utils bzip2 \
    libegl1-mesa-dev libgl1-mesa-dev libx11-dev libxext-dev libxrandr-dev \
    libxpresent-dev libxss-dev libva-dev libvdpau-dev libdrm-dev libdisplay-info-dev \
    libwayland-dev libxkbcommon-dev libffi-dev libexpat1-dev \
    libpulse-dev libasound2-dev fontconfig-config fonts-dejavu-core && \
    python3 -m pip install --no-cache-dir --break-system-packages meson ninja && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /workspace
ENTRYPOINT ["python3", "-m", "libmpv_build"]
