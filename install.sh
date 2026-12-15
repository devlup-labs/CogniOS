#!/usr/bin/env bash
set -euo pipefail

say() { printf 'CogniOS: %s\n' "$*"; }
warn() { printf 'CogniOS warning: %s\n' "$*" >&2; }
die() { printf 'CogniOS error: %s\n' "$*" >&2; exit 1; }

[[ "$(uname -s)" == "Linux" ]] || die "CogniOS supports Linux only; macOS and Windows are not supported."

ask() {
    local answer
    [[ -r /dev/tty ]] || die "An interactive terminal is required to answer: $1"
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
if (( EUID != 0 )); then
    if [[ -f "$SCRIPT_PATH" ]]; then
        say "Root access is needed to install system packages and create system-wide command, icon, and service files."
        if [[ "$UPDATE_MODE" == true ]]; then
            exec sudo --preserve-env=COGNIOS_REPO,COGNIOS_REF,COGNIOS_FORCE_DOWNLOAD bash "$SCRIPT_PATH" --update
        fi
        exec sudo --preserve-env=COGNIOS_REPO,COGNIOS_REF,COGNIOS_FORCE_DOWNLOAD bash "$SCRIPT_PATH"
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

COGNIOS_REPO="${COGNIOS_REPO:-OWNER/cognios}"
COGNIOS_REF="${COGNIOS_REF:-main}"
SCRIPT_DIR=""
if [[ -n "$SCRIPT_PATH" && -f "$SCRIPT_PATH" ]]; then
    SCRIPT_DIR="$(cd -- "$(dirname -- "$SCRIPT_PATH")" 2>/dev/null && pwd || true)"
fi

if [[ "${COGNIOS_FORCE_DOWNLOAD:-0}" != "1" && -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/main.py" && -f "$SCRIPT_DIR/cognios_as_daemon.py" ]]; then
    SOURCE_DIR="$SCRIPT_DIR"
else
    [[ "$COGNIOS_REPO" != "OWNER/cognios" ]] || die "Set COGNIOS_REPO=owner/repository before installing from a downloaded script."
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

if command -v dnf >/dev/null 2>&1; then
    install_packages dnf \
        python3 python3-pip libnotify rsync xcb-util-cursor mesa-libGL nss \
        libxkbcommon-x11 xcb-util-wm xcb-util-image xcb-util-keysyms xcb-util-renderutil \
        curl tar cargo rust
elif command -v pacman >/dev/null 2>&1; then
    install_packages pacman \
        python python-pip libnotify rsync xcb-util-cursor mesa nss \
        libxkbcommon-x11 xcb-util-wm xcb-util-image xcb-util-keysyms xcb-util-renderutil \
        curl tar rust
elif command -v apt-get >/dev/null 2>&1; then
    install_packages apt-get \
        python3 python3-venv python3-pip libnotify-bin rsync libxcb-cursor0 libgl1 libnss3 \
        libxkbcommon-x11-0 libxcb-xinerama0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 \
        libxcb-render-util0 libxcb-shape0 libxcb-xkb1 curl tar cargo rustc
else
    warn "No supported package manager (dnf/apt/pacman) found; continuing without installing system packages."
fi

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
    --exclude='.streamlit/secrets.toml' \
    --exclude='.env' \
    --exclude='*.db' \
    --exclude='*.db-shm' \
    --exclude='*.db-wal' \
    --exclude='*.log' \
    --exclude='dist' \
    --exclude='target' \
    --exclude='*.so' \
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

verify_venv_pins() {
    "$VENV_PYTHON" - "$APP_DIR/requirements.txt" <<'PY' >/dev/null 2>&1
import importlib.metadata as m
import pathlib
import sys

assert sys.version_info >= (3, 11)
import psutil, streamlit  # noqa: F401
py_t = (sys.version_info.major, sys.version_info.minor)

for raw in pathlib.Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    no_comment = raw.split("#", 1)[0].strip()
    if not no_comment:
        continue
    if ";" in no_comment:
        spec, marker = [s.strip() for s in no_comment.split(";", 1)]
        if "python_version >=" in marker:
            v = tuple(int(x) for x in marker.split(">=", 1)[1].strip().strip("'\"").split("."))
            if py_t < v:
                continue
        elif "python_version <" in marker:
            v = tuple(int(x) for x in marker.split("<", 1)[1].strip().strip("'\"").split("."))
            if py_t >= v:
                continue
    else:
        spec = no_comment
    if "==" in spec:
        pkg, ver = [part.strip() for part in spec.split("==", 1)]
        assert m.version(pkg) == ver, f"{pkg} {m.version(pkg)} != {ver}"
PY
}

ensure_deps() {
    if [[ -x "$VENV_PYTHON" ]] && ! "$VENV_PYTHON" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
        rm -rf "$APP_DIR/.venv"
    fi
    if [[ ! -x "$VENV_PYTHON" ]]; then
        python3 -m venv "$APP_DIR/.venv"
    fi
    if ! verify_venv_pins; then
        echo "CogniOS: Syncing pinned Python dependencies into $APP_DIR/.venv ..."
        "$VENV_PYTHON" -m pip install --upgrade -r "$APP_DIR/requirements.txt"
    fi
}

verify_rust_kernel() {
    if ! PYTHONPATH="$APP_DIR" "$VENV_PYTHON" -c 'import focusos_kernel; from focusos.kernel import is_rust_kernel_active; assert is_rust_kernel_active()' >/dev/null 2>&1; then
        echo "CogniOS error: required focusos_kernel Rust extension is unavailable. Rerun: sudo bash /opt/cognios/install.sh --update" >&2
        exit 1
    fi
}

usage() {
    printf '%s\n' \
        'Usage: cognios [--ui desktop|browser | --profile-overhead]' \
        '       cognios start|stop|restart|status|logs|profile|update|upgrade|uninstall [--purge]'
}
case "${1:-}" in
    "")
        ensure_deps
        verify_rust_kernel
        cd "$APP_DIR"
        exec "$VENV_PYTHON" main.py
        ;;
    --ui|--profile-overhead)
        ensure_deps
        verify_rust_kernel
        cd "$APP_DIR"
        exec "$VENV_PYTHON" main.py "$@"
        ;;
    profile)
        shift
        ensure_deps
        verify_rust_kernel
        cd "$APP_DIR"
        exec "$VENV_PYTHON" main.py --profile-overhead "$@"
        ;;
    start|restart)
        ensure_deps
        verify_rust_kernel
        exec systemctl --user "$1" cognios.service
        ;;
    stop|status)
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

python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' ||
    die "Python 3.11 or newer is required to install CogniOS."

chown -R "$TARGET_USER:$TARGET_GROUP" /opt/cognios
if [[ -x /opt/cognios/.venv/bin/python ]] && ! as_user /opt/cognios/.venv/bin/python -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    say "Recreating /opt/cognios/.venv for Python >=3.11 compatibility..."
    rm -rf /opt/cognios/.venv
fi
if [[ ! -x /opt/cognios/.venv/bin/python ]]; then
    as_user python3 -m venv /opt/cognios/.venv
fi

verify_opt_venv() {
    as_user /opt/cognios/.venv/bin/python - /opt/cognios/requirements.txt <<'PY' >/dev/null 2>&1
import importlib.metadata as m
import pathlib
import sys

assert sys.version_info >= (3, 11)
import psutil, streamlit  # noqa: F401
py_t = (sys.version_info.major, sys.version_info.minor)

for raw in pathlib.Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    no_comment = raw.split("#", 1)[0].strip()
    if not no_comment:
        continue
    if ";" in no_comment:
        spec, marker = [s.strip() for s in no_comment.split(";", 1)]
        if "python_version >=" in marker:
            v = tuple(int(x) for x in marker.split(">=", 1)[1].strip().strip("'\"").split("."))
            if py_t < v:
                continue
        elif "python_version <" in marker:
            v = tuple(int(x) for x in marker.split("<", 1)[1].strip().strip("'\"").split("."))
            if py_t >= v:
                continue
    else:
        spec = no_comment
    if "==" in spec:
        pkg, ver = [part.strip() for part in spec.split("==", 1)]
        assert m.version(pkg) == ver, f"{pkg} {m.version(pkg)} != {ver}"
PY
}

if ! as_user /opt/cognios/.venv/bin/python -m pip install --upgrade -r /opt/cognios/requirements.txt; then
    warn "Online pip install failed (no internet or DNS unreachable). Trying local pip cache / source venv..."
    if [[ -d "$TARGET_HOME/.cache/pip" ]]; then
        as_user /opt/cognios/.venv/bin/python -m pip install --upgrade --no-index --find-links="$TARGET_HOME/.cache/pip" -r /opt/cognios/requirements.txt 2>/dev/null || true
    fi
    if ! verify_opt_venv; then
        SRC_SITE="$(find "$SOURCE_DIR/.venv/lib" -maxdepth 2 -name site-packages -type d 2>/dev/null | head -n 1 || true)"
        DST_SITE="$(find /opt/cognios/.venv/lib -maxdepth 2 -name site-packages -type d 2>/dev/null | head -n 1 || true)"
        if [[ -n "$SRC_SITE" && -n "$DST_SITE" ]]; then
            say "Copying pre-installed Python packages from $SOURCE_DIR/.venv ..."
            cp -a "$SRC_SITE/." "$DST_SITE/"
            chown -R "$TARGET_USER:$TARGET_GROUP" /opt/cognios/.venv
        fi
    fi
fi

if ! verify_opt_venv; then
    if [[ "$UPDATE_MODE" == true ]]; then
        die "Failed to enforce pinned requirements.txt versions in /opt/cognios/.venv during --update."
    fi
    warn "Pinned Python packages could not be verified offline; they will be synced on first run when internet is connected."
fi

[[ -f /opt/cognios/rust/focusos_kernel/Cargo.toml ]] ||
    die "Required Rust crate is missing: /opt/cognios/rust/focusos_kernel/Cargo.toml"
as_user bash -lc 'export PATH="$HOME/.cargo/bin:$PATH"; command -v cargo >/dev/null 2>&1 && command -v rustc >/dev/null 2>&1' ||
    die "Rust cargo/rustc are required. Install the Rust toolchain and rerun the installer."
as_user /opt/cognios/.venv/bin/python -m pip install --upgrade 'maturin>=1.7,<2' ||
    die "Could not install the required maturin>=1.7,<2 build tool."
as_user env PATH="$TARGET_HOME/.cargo/bin:$PATH" VIRTUAL_ENV="/opt/cognios/.venv" PYO3_PYTHON="/opt/cognios/.venv/bin/python" \
    /opt/cognios/.venv/bin/maturin develop --locked --release --manifest-path /opt/cognios/rust/focusos_kernel/Cargo.toml ||
    die "Failed to build the required focusos_kernel Rust extension."
as_user env PYTHONPATH=/opt/cognios /opt/cognios/.venv/bin/python -c \
    'import focusos_kernel; from focusos.kernel import is_rust_kernel_active; assert is_rust_kernel_active()' ||
    die "focusos_kernel built but could not be imported as the active runtime kernel."
say "Built and verified the required focusos_kernel Rust extension."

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
Exec=cognios --ui browser
Icon=$ICON
Terminal=false
Categories=System;Monitor;
DESKTOP

mkdir -p /etc/systemd/user
for slice_unit in cognios.slice cognios-foreground.slice cognios-background.slice; do
    install -m 644 "/opt/cognios/packaging/systemd/user/$slice_unit" "/etc/systemd/user/$slice_unit"
done
cat > /etc/systemd/user/cognios.service <<'SERVICE'
[Unit]
Description=CogniOS telemetry daemon

[Service]
Type=simple
WorkingDirectory=/opt/cognios
Environment=PYTHONPATH=/opt/cognios
ExecStartPre=/bin/sleep 5
ExecStartPre=/opt/cognios/.venv/bin/python -c "import focusos_kernel; from focusos.kernel import is_rust_kernel_active; assert is_rust_kernel_active()"
ExecStart=/opt/cognios/.venv/bin/python /opt/cognios/cognios_as_daemon.py
Restart=on-failure
RestartSec=3
# CogniOS deliberately receives no ambient capabilities. Privileged scheduling
# is opt-in outside this installer; otherwise FocusOS reports Advisory Only.
NoNewPrivileges=true

[Install]
WantedBy=default.target
SERVICE
systemctl --global enable cognios.service

if [[ "$(stat -fc %T /sys/fs/cgroup 2>/dev/null || true)" == cgroup2fs ]] && \
        as_user systemctl --user show-environment >/dev/null 2>&1; then
    say "cgroup v2 user scopes are available; FocusOS will verify every transient-scope change."
else
    warn "cgroup v2 user scopes are unavailable; FocusOS will remain in Advisory Only mode."
fi

command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database /usr/share/applications || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f -t /usr/share/icons/hicolor || true

if [[ "$UPDATE_MODE" == true ]]; then
    as_user systemctl --user daemon-reload &&
        as_user systemctl --user restart cognios.service
elif ask "Start the daemon now?"; then
    as_user systemctl --user daemon-reload &&
        as_user systemctl --user start cognios.service
fi

say "Installation complete."
say "Open the UI with: cognios"
say "Check the daemon with: cognios status"
say "Uninstall with: cognios uninstall (use --purge to remove saved data)"
