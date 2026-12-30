# menu-bar

A macOS menu bar app that shows what the other pitcrew tools are doing right
now, without a terminal: how busy the Mac is and who holds it through the
[resource-broker](../resource-broker), which [local-review](../local-review)
reviews are open and what they wait for, and what waits in each repository's
merge queue.

The layout follows [CodexBar](https://github.com/steipete/CodexBar): a small
two-meter icon in the menu bar, and a card per source behind a switcher.

- **Icon.** The top meter is how busy the CPU is, the bottom one how much of
  the broker's base budget is committed. A plain number after it counts
  approvals waiting or merging across every repository; `!` means one needs
  attention. A number in a filled badge counts reviews that are **Ready for
  review**; a review leaves the badge once you have spent time on its page
  with the latest interaction in view, or when its agent starts working again.
  Without a broker both meters show only their tracks.
- **Broker card.** CPU busy cores split into commands the broker admitted
  (their measured use) and everything else, with each performance level's idle
  cores; committed cores against the base and burst; memory in use with the
  broker's share, memory pressure, heat and swapping; then the running
  commands with their weight, measured cores and memory, and the queue in
  admission order with why each waits.
- **Reviews card**: every review whose worktree still has its branch and that
  hasn't merged, across all repositories, grouped by what it waits for:
  **Ready for review** (the agent finished an interaction nobody has looked at
  yet), **Needs attention** (an approval or a review sent to the agent
  failed), **Agent working**, **In merge queue** and **Waiting for you**. A
  ready row opens its new interaction; any other opens the whole review.
- **Inbox card**, one per repository with an [inbox](../inbox), in a tab
  named **Inbox**: sources that fail to poll, then what **Needs you** (a plan
  to approve, questions, subtasks to start, failures), what is **In review**,
  what an **Agent** is **working** on, and the best-scored items **Ready to
  start**, with whether auto-start is on. A row opens the item on the inbox
  page; **Open inbox** (⌘I) below the card opens the page from any tab.
- **Merge queue card**, one per repository with a running review server, in a
  tab named **Merge queue** (with the repository's name when there are
  several): the approval merging now and the ones waiting, approvals that need
  attention, the latest merges, a scheduled push and, in a repository with a
  [target check](../local-review/README.md#merge-queue), whether the latest
  `main` may be pushed. A row opens its review;
  **Open merge queue** opens the queue page.
- **Notifications.** When an agent finishes an interaction, macOS shows
  **Agent answered your review** if it answered a review sent from the page,
  else **New iteration ready to review**. Clicking one opens that
  interaction. Only interactions that finish while the app runs are notified,
  each once. **main can't be pushed** appears once per commit when the target
  check of the latest `main` fails, and opens the queue page. macOS asks to allow notifications on the first launch. **Notification
  settings…** in the menu opens their page in System Settings, and reads
  **Turn on notifications…** while they are off or have no banners.

- **Prepare for restart…** asks, after a confirmation that lists them, every
  agent whose review shows **Agent working** to stop at a safe point before
  you restart the Mac, through each repository's
  [local-review](../local-review#pause-for-a-restart) `--prepare-restart`, and
  lists what each was told and the approvals still merging.
  **Resume after restart** runs `--resume-after-restart`: it starts each
  repository's review server, asks the paused agents to continue and starts
  every inbox server that stopped. Both run
  the launcher the review server recorded, in your login shell from the
  repository's main checkout, so they work while no server runs.

- **Inbox at launch.** When the app opens, it starts each listed
  [inbox](../inbox) whose server isn't running, through the launcher that
  server recorded, so with **Launch at login** on the inbox comes back after a
  restart by itself. If it can't, the Inbox card says why. An inbox you stop
  while the app runs stays stopped until the app opens again or you choose
  **Resume after restart**. An inbox server older than 0.6.0 recorded no
  launcher; start a newer one once.

Everything refreshes every two seconds while the menu is open. While it is
closed the icon's meters refresh every five seconds, and the counts and
notifications every fifteen, which spares the review server most of that work;
opening the menu reads everything at once. A server that fails to answer keeps
its card's last list, with its age, until a failure arrives fifteen seconds
after the first. Every card has the same height and scrolls when its content is
taller, and the tabs and the rows below the card are always there, so the menu
keeps its size as lists change and when switching tabs.

## Install

```bash
menu-bar/install.sh    # builds Pitcrew.app into ~/Applications and starts it
```

Turn on **Launch at login** from the menu. `build-app.sh` only builds
`.build/Pitcrew.app`. It needs macOS 14 and Swift 6.

The broker card needs resource-broker release 3 or newer, which answers
`status` with JSON; with an older broker the card says to reinstall it. The
reviews card and notifications need a review server from local-review 0.24.0
or newer, which answers `/api/reviews`; an older one keeps running until the
next review command from a checkout with the newer release replaces it, and
the card says so meanwhile. The inbox card needs an inbox server that answers
`/api/summary`; restart an older one.
`RESOURCE_BROKER_SOCKET` points the app at another broker, as it does the
client:

```bash
open --env RESOURCE_BROKER_SOCKET=/path/to/broker.sock ~/Applications/Pitcrew.app
```

## Finding merge queues

Nothing to configure. Every 30 seconds the app looks for running shared review
servers (`server.py --serve`) and inbox servers (`inbox/server.py serve`) and
remembers each repository's stores, so a repository whose review server stopped
stays listed, saying so, until its store is removed. An inbox is also found next
to a review store, in the same Git common directory, and stays listed there the
same way. Any other inbox is listed only while its server runs.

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
