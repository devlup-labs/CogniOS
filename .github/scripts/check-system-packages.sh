#!/usr/bin/env bash
# Checks that the system packages install.sh asks for were really installed.
# install.sh only warns when a package fails, so the installer workflow runs
# this after the install to turn a missing package into a CI failure.
#
# Keep these lists in sync with the install_packages calls in install.sh.
set -euo pipefail

DNF_PACKAGES=(
    python3 python3-pip libnotify rsync xcb-util-cursor mesa-libGL nss
    libxkbcommon-x11 xcb-util-wm xcb-util-image xcb-util-keysyms xcb-util-renderutil
    curl tar
)
PACMAN_PACKAGES=(
    python python-pip libnotify rsync xcb-util-cursor mesa nss
    libxkbcommon-x11 xcb-util-wm xcb-util-image xcb-util-keysyms xcb-util-renderutil
    curl tar
)
APT_PACKAGES=(
    python3 python3-venv python3-pip libnotify-bin rsync libxcb-cursor0 libgl1 libnss3
    libxkbcommon-x11-0 libxcb-xinerama0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1
    libxcb-render-util0 libxcb-shape0 libxcb-xkb1 curl tar
)

missing=()
# Same detection order as install.sh.
if command -v dnf >/dev/null 2>&1; then
    packages=("${DNF_PACKAGES[@]}")
    for pkg in "${packages[@]}"; do
        rpm -q --whatprovides "$pkg" >/dev/null 2>&1 || missing+=("$pkg")
    done
elif command -v pacman >/dev/null 2>&1; then
    packages=("${PACMAN_PACKAGES[@]}")
    for pkg in "${packages[@]}"; do
        pacman -Q "$pkg" >/dev/null 2>&1 || missing+=("$pkg")
    done
elif command -v apt-get >/dev/null 2>&1; then
    packages=("${APT_PACKAGES[@]}")
    for pkg in "${packages[@]}"; do
        grep -qx 'Status: install ok installed' < <(dpkg -s "$pkg" 2>/dev/null) || missing+=("$pkg")
    done
else
    echo "::error::No supported package manager (dnf/pacman/apt-get) found."
    exit 1
fi

if (( ${#missing[@]} > 0 )); then
    echo "::error::System packages requested by install.sh are not installed: ${missing[*]}"
    exit 1
fi
echo "All ${#packages[@]} system packages requested by install.sh are installed."
