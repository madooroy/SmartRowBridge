#!/usr/bin/env bash
# One-time setup for the daily copy of the class library to a PRIVATE GitHub repository.
#   bash tools/setup_library.sh OWNER/NAME      e.g. bash tools/setup_library.sh madooroy/rowing-data
# Run as yourself (not sudo); it asks for sudo once to save the setting.
# 1. Create the repository on GitHub first: New repository > name > Private > no README.
# 2. This makes a key that can write to that one repository only, and shows it.
# 3. Paste it into the repository: Settings > Deploy keys > Add deploy key, tick "Allow write access".
# 4. Press Enter here: it checks the repository is private and sends the first copy.
set -euo pipefail

REPO=${1:-}
if [[ ! "$REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
    echo "Usage: bash tools/setup_library.sh OWNER/NAME   (e.g. madooroy/rowing-data)" >&2
    exit 1
fi
if [[ $EUID -eq 0 ]]; then
    echo "Run as yourself, not with sudo: the key belongs to your user." >&2
    exit 1
fi
HERE=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
KEY=$HOME/.ssh/rowing-data

mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
if [[ ! -f "$KEY" ]]; then
    ssh-keygen -q -t ed25519 -N "" -C "pirower class library -> $REPO" -f "$KEY"
fi

code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "https://api.github.com/repos/$REPO")
if [[ "$code" == 200 ]]; then
    echo "github.com/$REPO is PUBLIC. Make it private first (Settings > Danger Zone > Change visibility)." >&2
    exit 1
fi

echo
echo "Add this key to github.com/$REPO > Settings > Deploy keys > Add deploy key"
echo "(title: PiRower, and tick 'Allow write access'):"
echo
cat "$KEY.pub"
echo
read -r -p "Press Enter once it's added... "

# Save the setting where the bridge's other settings are.
if grep -q '^SRB_LIBRARY_REPO=' /etc/default/smartrow-bridge 2>/dev/null; then
    sudo sed -i "s|^SRB_LIBRARY_REPO=.*|SRB_LIBRARY_REPO=$REPO|" /etc/default/smartrow-bridge
else
    echo "SRB_LIBRARY_REPO=$REPO" | sudo tee -a /etc/default/smartrow-bridge > /dev/null
fi

SRB_LIBRARY_REPO=$REPO bash "$HERE/publish_library.sh"
echo "Done: the Pi copies the class library there every morning (smartrow-library.timer)."
