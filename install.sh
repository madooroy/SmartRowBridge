#!/usr/bin/env bash
# Install or update the SmartRow bridge on Raspberry Pi OS Lite (64-bit).
#   sudo bash install.sh
# Safe to run again after a "git pull": it replaces the code and restarts the service,
# and keeps your settings in /etc/default/smartrow-bridge.
set -euo pipefail

PREFIX=/opt/smartrow-bridge

if [[ $EUID -ne 0 ]]; then
    echo "Run as root: sudo bash install.sh" >&2
    exit 1
fi

# Work from the folder this script is in, wherever it was started from.
cd "$(dirname "$(readlink -f "$0")")"

# System packages: only when one is missing (an update usually has nothing to install).
have() { dpkg-query -W -f='${Status}' "$1" 2>/dev/null | grep -q "install ok installed"; }
if ! have python3-venv || ! have python3-pip || ! have bluez || ! have rfkill; then
    apt-get update
    apt-get install -y python3-venv python3-pip bluez
    # The TP-Link UB500 (Realtek RTL8761BU) needs this firmware; usually already present.
    apt-get install -y firmware-realtek || echo "firmware-realtek not installed (continuing)"
    apt-get install -y rfkill || true
fi

# A fresh Raspberry Pi OS image starts with Bluetooth soft-blocked.
rfkill unblock bluetooth || true

mkdir -p "$PREFIX"
rm -rf "$PREFIX/smartrow_bridge"
cp -r smartrow_bridge requirements.txt "$PREFIX"/
# Python libraries: only when a requirements file changed since the last install.
pip_install() {  # pip_install FILE
    local stamp="$PREFIX/venv/.installed-$(basename "$1")"
    if [[ -f "$stamp" ]] && cmp -s "$1" "$stamp"; then
        echo "$(basename "$1"): unchanged, skipping pip"
        return
    fi
    "$PREFIX/venv/bin/pip" install -r "$1"
    cp "$1" "$stamp"
}
if [[ ! -x "$PREFIX/venv/bin/pip" ]]; then
    python3 -m venv "$PREFIX/venv"
    "$PREFIX/venv/bin/pip" install --upgrade pip
fi
pip_install "$PREFIX/requirements.txt"

# The Peloton class index for the web page's Classes screen (tools/peloton_plans.py index): a folder the
# user who ran this owns, so the scanner writes it without sudo and the web page can read it.
install -d -m 755 -o "${SUDO_USER:-root}" /var/lib/smartrow-bridge/peloton
# Planned workouts (smartrow_bridge/workout.py): copy a FIT workout file in (scp, no sudo); the bridge
# moves it to done/ once it starts.
install -d -m 755 -o "${SUDO_USER:-root}" /var/lib/smartrow-bridge/workouts

# What's installed, for the web page's Update button (smartrow_bridge/web/update.py): this clone's
# commit, branch and GitHub address. Git runs as the clone's owner (root may not use another user's clone).
owner=$(stat -c %U .)
gitq() { runuser -u "$owner" -- git -C "$PWD" "$@" 2>/dev/null; }
if commit=$(gitq rev-parse HEAD); then
    python3 - "$PREFIX/VERSION.json" "$commit" "$(gitq rev-parse --abbrev-ref HEAD)" \
        "$(gitq log -1 --format=%cI)" "$(gitq log -1 --format=%s)" "$(gitq remote get-url origin)" <<'PY'
import json, sys
path, commit, branch, date, subject, remote = sys.argv[1:]
json.dump({"commit": commit, "branch": branch, "date": date, "subject": subject, "remote": remote},
          open(path, "w"))
PY
    chmod 644 "$PREFIX/VERSION.json"
else
    rm -f "$PREFIX/VERSION.json"  # not a git clone: no Update button
fi
# The update request folder: the web page (an unprivileged user) may drop a file in it, no more.
install -d -m 1733 /var/lib/smartrow-bridge/update

if [[ ! -f /etc/default/smartrow-bridge ]]; then
    install -m 644 deploy/smartrow-bridge.env /etc/default/smartrow-bridge
fi
FIRST_INSTALL=no
[[ -f /etc/systemd/system/smartrow-bridge.service ]] || FIRST_INSTALL=yes
install -m 644 deploy/smartrow-bridge.service /etc/systemd/system/smartrow-bridge.service

# A first install enables and starts the bridge. After that it is restarted to run the new code only
# if it was running: a bridge stopped (or disabled) on purpose stays that way.
systemctl daemon-reload
if [[ $FIRST_INSTALL == yes ]]; then
    systemctl enable --now smartrow-bridge.service
else
    systemctl try-restart smartrow-bridge.service
fi

# Wi-Fi watchdog (tools/wifi_watchdog.sh): once a minute, reconnect Wi-Fi if the router stops answering.
sed -e "s|@REPO@|$PWD|g" deploy/smartrow-wifi-watchdog.service > /etc/systemd/system/smartrow-wifi-watchdog.service
install -m 644 deploy/smartrow-wifi-watchdog.timer /etc/systemd/system/smartrow-wifi-watchdog.timer
chmod 644 /etc/systemd/system/smartrow-wifi-watchdog.service
systemctl daemon-reload
systemctl enable --now smartrow-wifi-watchdog.timer

# Peloton class list on a timer (tools/peloton_plans.py auto): after each row, your history; weekly, new
# classes. Runs as the user who ran this, from this folder; does nothing until tools/peloton_auth.py setup.
if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != root ]]; then
    for unit in smartrow-peloton@.service smartrow-peloton-after-row.timer smartrow-peloton-weekly.timer \
                smartrow-peloton-calendar.service smartrow-peloton-calendar.timer \
                smartrow-update.service smartrow-update.path \
                smartrow-library.service smartrow-library.timer; do
        sed -e "s|@USER@|$SUDO_USER|g" -e "s|@REPO@|$PWD|g" "deploy/$unit" > "/etc/systemd/system/$unit"
        chmod 644 "/etc/systemd/system/$unit"
    done
    systemctl daemon-reload
    systemctl enable --now smartrow-peloton-after-row.timer smartrow-peloton-weekly.timer
    # Daily: planned Peloton rows on the intervals.icu calendar get the class's skyline.
    systemctl enable --now smartrow-peloton-calendar.timer
    # The web page's Update button: a request file starts the updater (tools/update_pi.sh).
    systemctl enable --now smartrow-update.path
    # Daily copy of the class library to your private GitHub repository (tools/setup_library.sh).
    systemctl enable --now smartrow-library.timer
fi

# Optional screen (tools/setup_display.sh): keep its libraries and files up to date.
if [[ -f /etc/systemd/system/smartrow-display.service ]]; then
    cp requirements-display.txt "$PREFIX"/
    pip_install "$PREFIX/requirements-display.txt"
    install -m 644 deploy/smartrow-display.service /etc/systemd/system/smartrow-display.service
    install -D -m 755 deploy/smartrow-display.shutdown /usr/lib/systemd/system-shutdown/smartrow-display.shutdown
    systemctl daemon-reload
    systemctl try-restart smartrow-display.service
fi

# Optional web page (tools/setup_web.sh): keep its service file up to date.
if [[ -f /etc/systemd/system/smartrow-web.service ]]; then
    install -m 644 deploy/smartrow-web.service /etc/systemd/system/smartrow-web.service
    # Set up on the page: its root helper (added Dec 2026: installed here too, so an update brings it)
    install -m 644 deploy/smartrow-setup.service /etc/systemd/system/smartrow-setup.service
    install -m 644 deploy/smartrow-setup.path /etc/systemd/system/smartrow-setup.path
    systemctl daemon-reload
    systemctl reset-failed smartrow-setup.path smartrow-setup.service >/dev/null 2>&1 || true
    systemctl enable --now smartrow-setup.path >/dev/null 2>&1 || true
    systemctl try-restart smartrow-web.service
fi

echo
echo "Installed. Wake the pulley (pull the handle), then check with:"
echo "  sudo bash tools/health_check.sh"
echo "Follow the log with: journalctl -u smartrow-bridge -f"
