#!/usr/bin/env bash
# Builds resource-broker and installs or updates its LaunchAgent, unless this release or a newer one is already installed and loaded.
# --force rebuilds and reinstalls the same release, for working on the broker itself.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
label=io.github.szymonmrozek.pitcrew.resource-broker
installed="$HOME/Library/Application Support/pitcrew/resource-broker/resource-broker"
release="$(sed -n 's/^public let currentRelease = \([0-9][0-9]*\)$/\1/p' "$here/Sources/ResourceBroker/Broker.swift")"

if [ "${1:-}" != --force ] && [ -x "$installed" ] \
  && [ "$("$installed" version 2>/dev/null || echo 0)" -ge "$release" ] \
  && launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1; then
  exit 0
fi

swift build -c release --package-path "$here" --product resource-broker >&2
"$here/.build/release/resource-broker" install
