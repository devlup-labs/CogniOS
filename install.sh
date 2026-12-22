#!/usr/bin/env bash
set -euo pipefail

say() { printf 'CogniOS: %s\n' "$*"; }
warn() { printf 'CogniOS warning: %s\n' "$*" >&2; }
die() { printf 'CogniOS error: %s\n' "$*" >&2; exit 1; }

# /dev/tty is usually readable by everyone, so try to open it: that fails
# when there is no controlling terminal (CI, cron, containers).
has_tty() { { : </dev/tty; } 2>/dev/null; }

ask() {
    local answer
    has_tty || die "An interactive terminal is required to answer: $1"
    read -r -p "$1 [Y/n] " answer </dev/tty
    [[ -z "$answer" || "$answer" =~ ^[Yy]([Ee][Ss])?$ ]]
}

SCRIPT_PATH="${BASH_SOURCE[0]:-}"
UPDATE_MODE=false
if [[ "${1:-}" == "--update" ]]; then
    UPDATE_MODE=true
    shift
fi
(( $# == 0 )) || die "Usage: install.sh [--update]"
# COGNIOS_START_DAEMON: 1 starts the daemon, 0 skips it, unset asks (when
# there is a terminal to ask on).
[[ "${COGNIOS_START_DAEMON:-}" =~ ^[01]?$ ]] || die "COGNIOS_START_DAEMON must be 1 or 0."
if (( EUID != 0 )); then
    if [[ -f "$SCRIPT_PATH" ]]; then
        say "Root access is needed to install system packages and create system-wide command, icon, and service files."
        if [[ "$UPDATE_MODE" == true ]]; then
            exec sudo --preserve-env=COGNIOS_REPO,COGNIOS_REF,COGNIOS_FORCE_DOWNLOAD,COGNIOS_START_DAEMON bash "$SCRIPT_PATH" --update
        fi
        exec sudo --preserve-env=COGNIOS_REPO,COGNIOS_REF,COGNIOS_FORCE_DOWNLOAD,COGNIOS_START_DAEMON bash "$SCRIPT_PATH"
    fi
    die "Piped installation needs root. Use: curl -fsSL <installer-url> | sudo bash"
fi

TARGET_USER="${SUDO_USER:-}"
[[ -n "$TARGET_USER" && "$TARGET_USER" != root ]] || die "Run with sudo from a non-root user so the install can be owned by that user."
TARGET_UID="$(id -u "$TARGET_USER")"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
TARGET_GROUP="$(id -gn "$TARGET_USER")"
[[ -n "$TARGET_HOME" && -d "$TARGET_HOME" ]] || die "Could not find the home directory for $TARGET_USER."

as_user() {
    runuser -u "$TARGET_USER" -- env \
        HOME="$TARGET_HOME" \
        USER="$TARGET_USER" \
        LOGNAME="$TARGET_USER" \
        XDG_RUNTIME_DIR="/run/user/$TARGET_UID" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$TARGET_UID/bus" \
        "$@"
}

stop_user_daemon() {
    as_user systemctl --user stop cognios.service 2>/dev/null || true
    while IFS= read -r pid; do
        [[ -n "$pid" ]] && kill "$pid" 2>/dev/null || true
    done < <(pgrep -u "$TARGET_UID" -f '[c]ognios_as_daemon.py' || true)
}

install_packages() {
    local manager="$1"
    shift
    if [[ "$manager" == dnf ]]; then
        dnf install -y --skip-unavailable "$@" 2>/dev/null || dnf install -y "$@" || warn "Some system packages could not be installed."
    elif [[ "$manager" == pacman ]]; then
        pacman -S --needed --noconfirm "$@" || warn "Some system packages could not be installed."
    else
        if [[ -z "${APT_UPDATED:-}" ]]; then
            apt-get update -qq || warn "apt-get update failed; package lists may be stale."
            APT_UPDATED=1
        fi
        apt-get install -y --no-install-recommends "$@" || warn "Some system packages could not be installed."
    fi
}

TEMP_DIR=""
cleanup() {
    if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then
        rm -rf -- "$TEMP_DIR"
    fi
}
trap cleanup EXIT

COGNIOS_REPO="${COGNIOS_REPO:-devlup-labs/CogniOS}"
COGNIOS_REF="${COGNIOS_REF:-main}"
SCRIPT_DIR=""
if [[ -n "$SCRIPT_PATH" && -f "$SCRIPT_PATH" ]]; then
    SCRIPT_DIR="$(cd -- "$(dirname -- "$SCRIPT_PATH")" 2>/dev/null && pwd || true)"
fi

if [[ "${COGNIOS_FORCE_DOWNLOAD:-0}" != "1" && -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/main.py" && -f "$SCRIPT_DIR/cognios_as_daemon.py" ]]; then
    SOURCE_DIR="$SCRIPT_DIR"
else
    command -v curl >/dev/null 2>&1 || die "curl is required to download CogniOS."
    command -v tar >/dev/null 2>&1 || die "tar is required to extract CogniOS."
    TEMP_DIR="$(mktemp -d)"
    say "Downloading $COGNIOS_REPO ($COGNIOS_REF)..."
    curl -fsSL "https://github.com/$COGNIOS_REPO/archive/refs/heads/$COGNIOS_REF.tar.gz" -o "$TEMP_DIR/source.tar.gz" ||
        die "Could not download the CogniOS source archive."
    tar -xzf "$TEMP_DIR/source.tar.gz" -C "$TEMP_DIR"
    SOURCE_DIR="$(dirname -- "$(find "$TEMP_DIR" -type f -name main.py -print -quit)")"
    [[ -f "$SOURCE_DIR/cognios_as_daemon.py" ]] || die "Downloaded archive does not contain the CogniOS application files."
fi

# CI checks these lists: keep .github/scripts/check-system-packages.sh in sync.
if command -v dnf >/dev/null 2>&1; then
    install_packages dnf \
        python3 python3-pip libnotify rsync xcb-util-cursor mesa-libGL nss \
        libxkbcommon-x11 xcb-util-wm xcb-util-image xcb-util-keysyms xcb-util-renderutil \
        curl tar
elif command -v pacman >/dev/null 2>&1; then
    install_packages pacman \
        python python-pip libnotify rsync xcb-util-cursor mesa nss \
        libxkbcommon-x11 xcb-util-wm xcb-util-image xcb-util-keysyms xcb-util-renderutil \
        curl tar
elif command -v apt-get >/dev/null 2>&1; then
    install_packages apt-get \
        python3 python3-venv python3-pip libnotify-bin rsync libxcb-cursor0 libgl1 libnss3 \
        libxkbcommon-x11-0 libxcb-xinerama0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 \
        libxcb-render-util0 libxcb-shape0 libxcb-xkb1 curl tar
else
    warn "No supported package manager (dnf/apt/pacman) found; continuing without installing system packages."
fi

# CogniOS needs Python >= 3.11 (e.g. Pillow 13, which carries security fixes,
# dropped 3.10). Prefer the newest interpreter available.
pick_python() {
    local candidate
    for candidate in python3.13 python3.12 python3.11 python3; do
        if command -v "$candidate" >/dev/null 2>&1 &&
            "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
            command -v "$candidate"
            return 0
        fi
    done
    return 1
}

if ! PYTHON_BIN="$(pick_python)"; then
    if command -v apt-get >/dev/null 2>&1; then
        say "Python 3.11 or newer is required; installing python3.11 from the distribution repositories..."
        install_packages apt-get python3.11 python3.11-venv
    fi
    PYTHON_BIN="$(pick_python)" || die "Python 3.11 or newer is required. Install it (e.g. 'sudo apt install python3.11 python3.11-venv' or the deadsnakes PPA on Ubuntu) and run the installer again."
fi
say "Using $("$PYTHON_BIN" --version) at $PYTHON_BIN"

if [[ -f "$TARGET_HOME/.config/systemd/user/cognios.service" ]]; then
    stop_user_daemon
    as_user systemctl --user disable cognios.service 2>/dev/null || warn "Could not disable the existing per-user CogniOS service."
    backup_unit="$TARGET_HOME/.config/systemd/user/cognios.service.bak"
    if [[ -e "$backup_unit" ]]; then
        backup_unit="$backup_unit.$(date +%Y%m%d%H%M%S)"
    fi
    mv "$TARGET_HOME/.config/systemd/user/cognios.service" "$backup_unit"
fi
stop_user_daemon

mkdir -p /opt/cognios
rsync -a --delete \
    --exclude='.venv' \
    --exclude='.git' \
    --exclude='__pycache__' \
    --exclude='.streamlit' \
    --exclude='.env' \
    --exclude='*.db' \
    --exclude='*.db-shm' \
    --exclude='*.db-wal' \
    --exclude='*.log' \
    --exclude='dist' \
    "$SOURCE_DIR/" /opt/cognios/

if [[ -f "$SOURCE_DIR/.env" && ! -e /opt/cognios/.env ]]; then
    cp -p "$SOURCE_DIR/.env" /opt/cognios/.env
fi

# Always install the CLI wrapper first so 'cognios' is available in PATH
cat > /usr/local/bin/cognios <<'COMMAND'
#!/usr/bin/env bash
set -euo pipefail
APP_DIR="/opt/cognios"
VENV_PYTHON="$APP_DIR/.venv/bin/python"

ensure_deps() {
    if [[ ! -x "$VENV_PYTHON" ]]; then
        local py
        for py in python3.13 python3.12 python3.11 python3; do
            if command -v "$py" >/dev/null 2>&1 &&
                "$py" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
                "$py" -m venv "$APP_DIR/.venv"
                break
            fi
        done
        [[ -x "$VENV_PYTHON" ]] || { echo "CogniOS: Python 3.11 or newer is required." >&2; exit 1; }
    fi
    if ! "$VENV_PYTHON" -c "import psutil, streamlit" >/dev/null 2>&1; then
        echo "CogniOS: Installing Python dependencies into $APP_DIR/.venv ..."
        "$VENV_PYTHON" -m pip install -r "$APP_DIR/requirements.txt"
    fi
}

usage() {
    printf '%s\n' \
        'Usage: cognios [--ui desktop|browser]' \
        '       cognios start|stop|restart|status|logs|update|upgrade|uninstall [--purge]'
}
case "${1:-}" in
    "")
        ensure_deps
        cd "$APP_DIR"
        exec "$VENV_PYTHON" main.py
        ;;
    --ui)
        ensure_deps
        cd "$APP_DIR"
        exec "$VENV_PYTHON" main.py "$@"
        ;;
    start|stop|restart|status)
        ensure_deps
        exec systemctl --user "$1" cognios.service
        ;;
    update|upgrade)
        exec sudo env \
            COGNIOS_REPO=devlup-labs/CogniOS \
            COGNIOS_REF=main \
            COGNIOS_FORCE_DOWNLOAD=1 \
            bash /opt/cognios/install.sh --update
        ;;
    logs)
        exec journalctl --user -u cognios.service -f
        ;;
    uninstall)
        shift
        exec sudo bash /opt/cognios/uninstall.sh "$@"
        ;;
    -h|--help)
        usage
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac
COMMAND
chmod 755 /usr/local/bin/cognios
ln -sf /usr/local/bin/cognios /usr/bin/cognios

chown -R "$TARGET_USER:$TARGET_GROUP" /opt/cognios
# Rebuild a virtualenv left over from an older (< 3.11) Python.
if [[ -x /opt/cognios/.venv/bin/python ]] &&
    ! /opt/cognios/.venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    say "Rebuilding the virtual environment with $("$PYTHON_BIN" --version)..."
    rm -rf /opt/cognios/.venv
fi
if [[ ! -x /opt/cognios/.venv/bin/python ]]; then
    as_user "$PYTHON_BIN" -m venv /opt/cognios/.venv
fi

if ! as_user /opt/cognios/.venv/bin/python -m pip install -r /opt/cognios/requirements.txt; then
    warn "Online pip install failed (no internet or DNS unreachable). Trying local pip cache / source venv..."
    if [[ -d "$TARGET_HOME/.cache/pip" ]]; then
        as_user /opt/cognios/.venv/bin/python -m pip install --no-index --find-links="$TARGET_HOME/.cache/pip" -r /opt/cognios/requirements.txt 2>/dev/null || true
    fi
    if ! as_user /opt/cognios/.venv/bin/python -c "import psutil, streamlit" >/dev/null 2>&1; then
        SRC_SITE="$(find "$SOURCE_DIR/.venv/lib" -maxdepth 2 -name site-packages -type d 2>/dev/null | head -n 1 || true)"
        DST_SITE="$(find /opt/cognios/.venv/lib -maxdepth 2 -name site-packages -type d 2>/dev/null | head -n 1 || true)"
        if [[ -n "$SRC_SITE" && -n "$DST_SITE" ]]; then
            say "Copying pre-installed Python packages from $SOURCE_DIR/.venv ..."
            cp -a "$SRC_SITE/." "$DST_SITE/"
            chown -R "$TARGET_USER:$TARGET_GROUP" /opt/cognios/.venv
        else
            warn "Python packages will be installed automatically on first run when internet is connected."
        fi
    fi
fi

mkdir -p /usr/share/applications /usr/share/icons/hicolor/256x256/apps
if [[ -f /opt/cognios/assets/image.png ]]; then
    install -m 644 /opt/cognios/assets/image.png /usr/share/icons/hicolor/256x256/apps/cognios.png
    ICON="cognios"
else
    ICON="utilities-system-monitor"
fi
cat > /usr/share/applications/cognios.desktop <<DESKTOP
[Desktop Entry]
Type=Application
Name=CogniOS
Comment=System observability and diagnostics
Exec=cognios --ui desktop
Icon=$ICON
Terminal=false
Categories=System;Monitor;
DESKTOP

mkdir -p /etc/systemd/user
cat > /etc/systemd/user/cognios.service <<'SERVICE'
[Unit]
Description=CogniOS telemetry daemon

[Service]
Type=simple
WorkingDirectory=/opt/cognios
ExecStartPre=/bin/sleep 5
ExecStart=/opt/cognios/.venv/bin/python /opt/cognios/cognios_as_daemon.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
SERVICE
if command -v systemctl >/dev/null 2>&1; then
    systemctl --global enable cognios.service
else
    warn "systemctl not found; the CogniOS service was installed but not enabled."
fi

command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database /usr/share/applications || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f -t /usr/share/icons/hicolor || true

START_DAEMON="${COGNIOS_START_DAEMON:-}"
if [[ "$UPDATE_MODE" == true ]]; then
    if [[ "$START_DAEMON" == 0 ]]; then
        say "COGNIOS_START_DAEMON=0, so the daemon was not restarted. Restart it with: cognios restart"
    else
        as_user systemctl --user daemon-reload &&
            as_user systemctl --user restart cognios.service
    fi
else
    if [[ -z "$START_DAEMON" ]]; then
        if ! has_tty; then
            say "No terminal to ask on, so the daemon was not started."
            START_DAEMON=0
        elif ask "Start the daemon now?"; then
            START_DAEMON=1
        else
            START_DAEMON=0
        fi
    fi
    if [[ "$START_DAEMON" == 1 ]]; then
        as_user systemctl --user daemon-reload &&
            as_user systemctl --user start cognios.service
    else
        say "Start the daemon later with: cognios start"
    fi
fi

say "Installation complete."
say "Open the UI with: cognios"
say "Check the daemon with: cognios status"
say "Uninstall with: cognios uninstall (use --purge to remove saved data)"
