# menu-bar

A macOS menu bar app that shows what the other pitcrew tools are doing right
now, without a terminal: how busy the Mac is and who holds it through the
[resource-broker](../resource-broker), and what waits in each repository's
[local-review](../local-review) merge queue.

The layout follows [CodexBar](https://github.com/steipete/CodexBar): a small
two-meter icon in the menu bar, and a card per source behind a switcher.

- **Icon.** The top meter is how busy the CPU is, the bottom one how much of
  the broker's base budget is committed. A number after it counts approvals
  waiting or merging across every repository; `!` means one needs attention.
  Without a broker both meters show only their tracks.
- **Broker card.** CPU busy cores split into commands the broker admitted
  (their measured use) and everything else, with each performance level's idle
  cores; committed cores against the base and burst; memory in use with the
  broker's share, memory pressure, heat and swapping; then the running
  commands with their weight, measured cores and memory, and the queue in
  admission order with why each waits.
- **Merge queue card**, one per repository with a running review server: the
  approval merging now and the ones waiting, approvals that need attention,
  the latest merges and a scheduled push. A row opens its review; **Open merge
  queue** opens the queue page.

Everything refreshes every two seconds while the app runs. Every card has the
same height and scrolls when its content is taller, and the tabs and the rows
below the card are always there, so the menu keeps its size as lists change and
when switching tabs.

## Install

```bash
menu-bar/install.sh    # builds Pitcrew.app into ~/Applications and starts it
```

Turn on **Launch at login** from the menu. `build-app.sh` only builds
`.build/Pitcrew.app`. It needs macOS 14 and Swift 6.

The broker card needs resource-broker release 3 or newer, which answers
`status` with JSON; with an older broker the card says to reinstall it.
`RESOURCE_BROKER_SOCKET` points the app at another broker, as it does the
client:

```bash
open --env RESOURCE_BROKER_SOCKET=/path/to/broker.sock ~/Applications/Pitcrew.app
```

## Finding merge queues

Nothing to configure. Every 30 seconds the app looks for running shared review
servers (`server.py --serve`) and remembers each repository's store, so a
repository whose server stopped stays listed, saying so, until its store is
removed.

## Screenshots without opening the menu

```bash
swift run --package-path menu-bar pitcrew-menu-bar --render /tmp/menu
```

reads every source twice, writes each card in light and dark and the icon as
PNGs, and exits.

## Tests

```bash
swift test --package-path menu-bar
```

The wire format, decoding of both JSON sources, the broker connection against
a fake socket (one connection for many reads, reconnecting after a restart, an
older broker), finding stores from a checkout or a worktree, process argument
parsing and formatting.
