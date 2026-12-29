# menu-bar: architecture notes

## The problem

Several agents build, test and merge on one Mac at once. Whether a build waits
because the host is full, because another worktree holds the simulator, or
because the merge queue is busy is visible only through
`resource-broker status` and `review --queue`, which nobody runs until
something already feels slow.

## The shape of the solution

A SwiftUI `MenuBarExtra` in window style, with no Dock icon (`LSUIElement`),
polling three local sources every two seconds while the menu is open, and every
five (broker) and fifteen (review and inbox servers) seconds while it is closed:

- **resource-broker**: the app sends `status` over the broker's Unix socket
  and reads the `json` field of the reply. One connection stays open between
  polls.
- **local-review**: each store's `shared-server.json` names the running shared
  server (`http://127.0.0.1:<port>/#<token>`) and its PID. The app asks that
  server for `/api/queue` with the token in `X-Review-Token`, the same request
  the queue page makes, and for `/api/reviews`, the reviews that haven't
  merged with the state each waits in. The server works out that state, from
  the review's interactions, the review sent to its agent, its approval and
  the times a review page was active, so the app never reads the store's files
  itself.
- **inbox**: each inbox store's `server.json` names the tool as `inbox`, the
  running server's address and its PID. The app asks for `/api/summary` with
  the token in `X-Inbox-Token`; the server picks the groups and the items
  worth showing, so the card only draws them.

`PitcrewMenuBarCore` holds everything that isn't a view: wire format,
decoding, discovery, formatting. The app target holds the views, the icon and
the polling model.

## Invariants

1. **Read only, except restarts.** The app never holds a broker resource or
   writes to a store. Opening a page and posting a notification are its only
   actions besides the two restart rows, which run local-review's own
   `--prepare-restart` and `--resume-after-restart` through the launcher the
   server recorded (`restart` in `shared-server.json`), so local-review stays
   the one place that messages agents and starts its server. Resuming, and
   opening the app, also run the launcher each stopped inbox's server recorded
   (`restart` in `server.json`); whether it is stopped is read from the process
   itself, since after a restart another one can have its PID. They run in a
   login, interactive shell: the launcher is shell text such as
   `mise run review --`, and an app started by launchd lacks the `PATH` that
   finds it.
2. **The broker's own numbers, not the app's.** Busy cores are capacity minus
   the broker's measured idle cores; the brokered part is the sum of what the
   broker measured for its holders, capped at busy. The app doesn't sample the
   host itself, so the card and admission always agree.
3. **Never wait on a source.** A missing socket returns at once; a broker gets
   two seconds, a review server three. A stopped source shows as stopped on
   its card and leaves the others updating.
4. **Notify each interaction once, and only those that finished while the
   app ran.** One that finished before launch was there to see in the card;
   notifying it on every launch would bury the new ones. Keys macOS accepted
   (`<review>/iteration/<id>`) persist, so a relaunch doesn't repeat one, and
   one it refused is tried again.
   A notification names the store and review, never the page's address,
   whose fragment is the server's token; the address is built on click.
5. **A store is found from the server, not from the worktree that launched
   it.** The shared server outlives the worktree in its `--repo` argument, so
   discovery reads the path of the server's stderr, which is
   `<store>/shared-server.log`, and falls back to resolving `--repo`.
   An inbox server is found by its working directory and `--repo`, and its
   store by the `server.json` that names the inbox, never by the store's name,
   which each repository configures. A stopped inbox keeps its tab only next to
   a review store: a killed server leaves its `server.json` behind, so a demo's
   inbox would otherwise stay listed for good.

## Incidental choices

- SwiftUI's window-style `MenuBarExtra` instead of `NSStatusItem` with an
  `NSMenu` of hosted views: it redraws on model changes without menu tracking
  run-loop work. The rows below the card imitate menu items.
- Polling instead of change notifications: neither source pushes, and two
  seconds matches the broker's one-second sampling. The closed pace is what
  the icon and notifications need; a review server spends about a fifth of a
  second of CPU on each queue or reviews request, so polling both every two
  seconds cost it about an eighth of a core.
- The netstring codec is reimplemented in Swift rather than linked from the
  broker's C sources, so the app builds on its own.

## Pitfalls

- **Notifications need an app bundle.** `UNUserNotificationCenter` crashes
  in a bare executable, so under `swift run` and `--render` the app posts
  none.
- **macOS accepts notifications it won't show.** With the permission denied,
  adding one can succeed and only list it in Notification Center, with no
  banner or sound, so a missed permission prompt looks like a working app.
  The menu reads the app's notification settings and says when they are off.

- **The window resizes to its content.** A card that grows or shrinks between
  polls, as holders come and go or a reason wraps, moves the whole window, and
  so does switching to a card of another height. Every card therefore sits in
  one fixed-height scroll view, the tab strip and the rows below it show on
  every tab (Open inbox and Open merge queue are disabled without one), and list rows keep
  to one line with the full text in a tooltip, since their text changes between
  polls. `--render` draws the card whole instead, at least that tall, because
  `ImageRenderer` can't draw a `ScrollView`.

- **The closed menu keeps drawing.** `MenuBarExtra` keeps the menu's window
  and its hosting view after the menu closes, and SwiftUI went on laying out
  and drawing the whole menu, meters animating, on every poll: an app that
  had been opened once used as much CPU closed as open, eight times what it
  used before. The menu watches its window and, while the window is not on
  screen, shows an empty view of the menu's size that reads nothing from the
  model. It switches back when the window becomes key, which happens before
  the window's first frame, so reopening never shows the empty view.
  The watcher is an `NSView`, which `ImageRenderer` can't draw, so `--render`
  leaves it out.
- **Cancelling a poll looks like a dead server.** `URLSession` throws when its
  task is cancelled, which reads as a server that didn't answer. Opening the
  menu therefore cuts short the wait between polls, never a read.
- **One slow answer isn't a dead server.** On a busy machine a review server
  with hundreds of reviews answered `/api/reviews` in 0.1 s most of the time
  and in up to 8 s now and then, so a three-second timeout swapped the list for
  "didn't answer" every few minutes. Requests wait ten seconds, and a card keeps
  its last answer, with its age in the header, until a failure arrives fifteen
  seconds after the first in a row (`HeldReading`). A stopped server still
  shows at once. The queue and reviews requests apply as each arrives, so a
  slow queue answer doesn't hold back the reviews.
- **An open connection keeps the broker alive.** The broker exits after ten
  idle minutes only when it has no clients. Reconnecting for every poll would
  let it exit and have launchd start it again on the next poll, every ten
  minutes; one long-lived connection keeps it running while the menu bar
  watches, which costs nothing measurable.
- **Python writes microseconds.** `isoformat()` timestamps have six fractional
  digits, which `ISO8601DateFormatter` rejects; they are cut to three first.
- **`sun_path` holds 104 bytes.** A socket path in a deep temporary directory
  fails to connect; the client treats it like a missing broker.
- **Accessory apps are invisible to most UI automation**, and the window-style
  menu only exists while open. `--render` draws the cards with
  `ImageRenderer` from the same live data instead.
