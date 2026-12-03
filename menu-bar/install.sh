#!/usr/bin/env bash
# Builds Pitcrew.app, replaces ~/Applications/Pitcrew.app with it and starts it.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
built="$("$here/build-app.sh")"
destination="$HOME/Applications/Pitcrew.app"

pkill -x pitcrew-menu-bar 2>/dev/null || true
mkdir -p "$HOME/Applications"
rm -rf "$destination"
cp -R "$built" "$destination"
open "$destination"
echo "Installed $destination. Turn on Launch at login from its menu."
