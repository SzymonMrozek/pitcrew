#!/bin/sh
# Wrap every build in this. The installed client asks the broker for a heavy share of the host;
# without the client, builds fall back to one exclusive lock, as before the broker existed.
set -eu
client="$HOME/Library/Application Support/pitcrew/resource-broker/resource-broker"
if [ -x "$client" ]; then
  exec "$client" share --weight heavy myapp-build "$@"
fi
exec /usr/bin/lockf -k "$(git rev-parse --git-common-dir)/myapp-build.flock" "$@"
