#!/usr/bin/env bash
# Copy the Peloton class library to a PRIVATE GitHub repository, so it can be read from anywhere
# (by you, or by Claude in any chat), not only on the home network.
#   bash tools/publish_library.sh        (the smartrow-library timer runs it daily as the repo's owner)
# What is copied, into peloton/ in that repository (and drawn as pages, classes/, by library_pages.py):
#   classes.json  the Classes page's index (class plans, intensity, what you've taken)
#   sync.json     when it was last updated
#   history.json  your Peloton workout history (class ids and dates)
#   classes/      pages GitHub shows: each length newest, hardest or easiest first, the ones you've taken, a skyline each
# Never copied: the Peloton sign-in, intervals.icu or Strava keys, your rows or settings.
# Set up once with tools/setup_library.sh OWNER/NAME. Until then this does nothing.
# Safety: it pushes ONLY after GitHub confirms the repository is not public (an anonymous look-up
# must fail); if it is public, or GitHub can't be asked, nothing is sent.
set -uo pipefail

REPO=${SRB_LIBRARY_REPO:-}
KEY=${SRB_LIBRARY_KEY:-$HOME/.ssh/rowing-data}
WORK=${SRB_LIBRARY_WORK:-$HOME/.cache/rowing-data}
INDEX=${SRB_PELOTON_INDEX:-/var/lib/smartrow-bridge/peloton/classes.json}
HERE=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
CACHE=${SRB_PELOTON_CACHE:-$HERE/../peloton-cache}

if [[ -z "$REPO" ]]; then
    echo "Class library copy not set up (tools/setup_library.sh OWNER/NAME): nothing to do."
    exit 0
fi
if [[ ! "$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
    echo "SRB_LIBRARY_REPO should be OWNER/NAME, not '$REPO'." >&2
    exit 1
fi

# 1. Private? An anonymous request sees a public repository (200) but not a private one (404).
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "https://api.github.com/repos/$REPO")
if [[ "$code" == 200 ]]; then
    echo "REFUSED: github.com/$REPO is PUBLIC. Nothing was sent. Make it private (Settings > Danger Zone)." >&2
    exit 1
elif [[ "$code" != 404 ]]; then
    echo "Couldn't confirm github.com/$REPO is private (GitHub answered '$code'): nothing sent, will try tomorrow." >&2
    exit 1
fi

export GIT_SSH_COMMAND="ssh -i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
URL=${SRB_LIBRARY_URL:-git@github.com:$REPO.git}

# 2. The local copy of that repository.
if [[ ! -d "$WORK/.git" ]]; then
    mkdir -p "$(dirname "$WORK")"
    git clone -q "$URL" "$WORK" 2>/dev/null || { mkdir -p "$WORK" && git -C "$WORK" init -q -b main \
        && git -C "$WORK" remote add origin "$URL"; }
fi
cd "$WORK" || exit 1
git config user.name "PiRower"
git config user.email "pirower@localhost"
git pull -q --ff-only origin main 2>/dev/null || true

# 3. The files.
mkdir -p peloton
copied=0
for f in "$INDEX" "$(dirname "$INDEX")/sync.json" "$CACHE/history.json"; do
    if [[ -f "$f" ]]; then cp "$f" peloton/; copied=$((copied + 1)); fi
done
if (( copied == 0 )); then
    echo "No class library on this Pi yet (tools/peloton_plans.py index): nothing to copy."
    exit 0
fi
if [[ -f peloton/classes.json ]]; then
    python3 "$HERE/library_pages.py" peloton/classes.json classes --updated "$(date '+%-d %b %Y, %H:%M')" \
        || echo "Class pages not made (the data was still copied)." >&2
fi
cat > README.md <<'MD'
# Rowing data (private)

Copied daily by the Pi (SmartRowBridge `tools/publish_library.sh`). Keep this repository private.

**[Browse the Peloton row classes](classes/README.md)**: by length, newest, hardest or easiest first, with skylines.

- `peloton/classes.json`: the class library as indexed by `tools/peloton_plans.py index`
- `peloton/sync.json`: when the library and your history were last updated
- `peloton/history.json`: your Peloton workout history (class ids and start times)
- `classes/`: the pages above, drawn from `classes.json` by `tools/library_pages.py`
MD

# 4. Commit and push, only when something changed.
git add -A
if git diff --cached --quiet; then
    echo "Class library unchanged since the last copy."
    exit 0
fi
git commit -q -m "Class library $(date +%F)"
if git push -q origin HEAD:main; then
    echo "Class library copied to github.com/$REPO (private)."
else
    echo "Push to github.com/$REPO failed: is the deploy key added with write access?" >&2
    exit 1
fi
