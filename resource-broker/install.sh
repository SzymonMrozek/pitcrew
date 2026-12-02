#!/usr/bin/env bash
# Builds resource-broker and installs or updates its LaunchAgent, unless this release or a newer one is already installed and loaded.
# --force rebuilds and reinstalls the same release, for working on the broker itself.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
label=io.github.szymonmrozek.pitcrew.resource-broker
installed="$HOME/Library/Application Support/pitcrew/resource-broker/resource-broker"
release="$(sed -n 's/^#define RB_RELEASE \([0-9][0-9]*\)$/\1/p' "$here/Sources/ResourceBrokerCore/include/resource_broker.h")"

if [ "${1:-}" != --force ] && [ -x "$installed" ] \
  && [ "$("$installed" version 2>/dev/null || echo 0)" -ge "$release" ] \
  && launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1; then
  exit 0
fi

make -C "$here" >&2
"$here/.build/cc/resource-broker" install
