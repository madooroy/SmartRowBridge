#!/usr/bin/env bash
# Forgot the web page's Set up PIN? This deletes it and every device's sign-in; the next visit to
# Set up chooses a new one. Rowing, the page and the apps are not affected.
#
#   sudo bash ~/smartrow-bridge/tools/reset_pin.sh
set -euo pipefail
if [[ $EUID -ne 0 ]]; then
    echo "Run as root: sudo bash $0" >&2
    exit 1
fi
for dir in /var/lib/private/smartrow-bridge-web /var/lib/smartrow-bridge-web; do
    rm -f "$dir/pin.json" "$dir/tokens.json" "$dir/fails.json"
done
echo "Set up PIN deleted. Open Set up on the web page to choose a new one."
