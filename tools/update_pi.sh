#!/usr/bin/env bash
# Update the Pi to the newest commit of its branch, from the web page's Update button
# (smartrow-update.path/.service run this as root; or run it yourself: sudo bash tools/update_pi.sh).
#   update_pi.sh [REPO] [USER]     defaults: this script's repo, and its owner
# Steps, each written to /var/lib/smartrow-bridge/update/status.json for the page:
#   1. git pull --ff-only, as the clone's owner (nothing forced; a clone with local changes is left alone)
#   2. sudo bash install.sh
#   3. the bridge must stay up for 25 s and keep writing its status file
#   If 2 or 3 fails: back to the previous commit (git reset --keep) and install.sh again.
# Refuses to start while you're rowing (the coach not idle).
set -uo pipefail

REPO=${1:-$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)}
OWNER=${2:-$(stat -c %U "$REPO")}
DIR=${SRB_UPDATE_DIR:-/var/lib/smartrow-bridge/update}
STATUS=${SRB_STATUS_FILE:-/run/smartrow-bridge/status.json}
LOG=$DIR/last-update.log
WAIT_S=${SRB_UPDATE_WAIT_S:-25}

mkdir -p "$DIR"
rm -f "$DIR/request"
: > "$LOG"
as_owner() { runuser -u "$OWNER" -- "$@"; }
git_() { as_owner git -C "$REPO" "$@"; }

say() {  # say STATE STEP MESSAGE
    python3 - "$DIR/status.json" "$1" "$2" "$3" "${OLD:-}" "${NEW:-}" <<'PY'
import json, os, sys, time
path, state, step, message, old, new = sys.argv[1:]
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump({"state": state, "step": step, "message": message, "from": old, "to": new,
               "time": time.time()}, f)
os.chmod(tmp, 0o644)
os.replace(tmp, path)
PY
    echo "$(date '+%F %T') [$1/$2] $3" | tee -a "$LOG"
}

rowing() {
    python3 - "$STATUS" <<'PY'
import json, sys, time
try:
    st = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    sys.exit(1)
fresh = time.time() - float(st.get("time", 0)) < 10
coach = st.get("coach") or {}
sys.exit(0 if fresh and (st.get("rowing") or coach.get("idle") is False) else 1)
PY
}

bridge_ok() {  # stays active with no restart for WAIT_S, and its status file keeps updating
    local before after start
    systemctl is-active --quiet smartrow-bridge || return 1
    before=$(systemctl show -p NRestarts --value smartrow-bridge)
    start=$(date +%s)
    sleep "$WAIT_S"
    systemctl is-active --quiet smartrow-bridge || return 1
    after=$(systemctl show -p NRestarts --value smartrow-bridge)
    [[ "$before" == "$after" ]] || return 1
    [[ -f "$STATUS" ]] && (( $(stat -c %Y "$STATUS") >= start )) || return 1
}

install_() { (cd "$REPO" && SUDO_USER=$OWNER bash install.sh) >> "$LOG" 2>&1; }

if rowing; then
    say failed check "Finish your row first: nothing was changed."
    exit 1
fi

OLD=$(git_ rev-parse HEAD) || { say failed download "Can't read the repository at $REPO."; exit 1; }
# The version installed is the one install.sh recorded, which can be behind the clone's HEAD (after a
# plain `git pull` in the clone): then that's the version to update from, and to go back to.
INSTALLED=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("commit") or "")' \
    /opt/smartrow-bridge/VERSION.json 2>/dev/null || true)
if [[ -n "$INSTALLED" && "$INSTALLED" != "$OLD" ]] && git_ merge-base --is-ancestor "$INSTALLED" "$OLD" 2>/dev/null; then
    OLD=$INSTALLED
fi
say running download "Downloading the new version…"
if ! git_ pull --ff-only >> "$LOG" 2>&1; then
    say failed download "Couldn't download the update (no internet, or local changes in $REPO). Nothing was changed."
    exit 1
fi
NEW=$(git_ rev-parse HEAD)
if [[ "$NEW" == "$OLD" ]]; then
    say done done "Already up to date."
    exit 0
fi
COUNT=$(git_ rev-list --count "$OLD..$NEW")

# A bridge stopped on purpose stays stopped (install.sh restarts only a running one), so there is
# nothing to check afterwards.
WAS_RUNNING=no
case $(systemctl is-active smartrow-bridge 2>/dev/null) in
    active|activating|reloading) WAS_RUNNING=yes ;;  # activating: waiting to restart after a crash
esac
checked() { [[ $WAS_RUNNING == no ]] || bridge_ok; }

say running install "Downloaded $COUNT change(s). Installing…"
if install_; then
    say running verify "Installed. Checking the bridge came back…"
    if checked; then
        if [[ $WAS_RUNNING == no ]]; then
            say done done "Updated. The bridge was stopped, so it was left stopped."
            exit 0
        fi
        say done done "Updated."
        exit 0
    fi
    why="The new version didn't keep running"
else
    why="The install failed"
fi

say running rollback "$why, so the previous version is being put back…"
if git_ reset --keep "$OLD" >> "$LOG" 2>&1 && install_ && checked; then
    NEW=$OLD
    if [[ $WAS_RUNNING == yes ]]; then
        say rolled_back done "$why, so the previous version is back and running. Nothing to do; details in $LOG."
    else
        say rolled_back done "$why, so the previous version is back (the bridge stays stopped, as it was). Details in $LOG."
    fi
    exit 1
fi
say failed rollback "$why, and putting the previous version back didn't work either. Run: cd $REPO && sudo bash install.sh (details in $LOG)."
exit 1
