# local-review: architecture notes

Why the review tool works the way it does. Read this before building your own.

## The problem

When coding agents write most of the code, review becomes the bottleneck, and
merging becomes a coordination problem:

- **Hosted pull requests are slow for local work.** Each agent works in its own
  worktree, often with uncommitted changes. Pushing every iteration to a
  review site adds latency and noise.
- **Reviewers can't tell what changed in the last turn.** An agent's branch
  mixes many user requests. "What did it do since I last looked?" has no answer
  in a plain diff.
- **Merging is real work.** Someone has to rebase, address comments, rerun
  validation and write the commit message. That person should be the agent that
  wrote the change, not the reviewer.
- **Parallel merges collide.** Several approved branches rebasing and running
  tests at once waste compute, and each one invalidates the others.

## The shape of the solution

One local server per repository renders reviews for every worktree. Approval
is a durable record, not an action: it hands the merge back to the
originating agent. A single repository-wide queue serializes merges.

| State | Where it lives | Why there |
| --- | --- | --- |
| Reviews, comments, approvals, logs, settings | `<git-common-dir>/<name>/` | Shared by all worktrees, survives worktree removal, never committed |
| Interaction snapshots | Git trees under `refs/<name>/…` | Immutable, cheap, readable after the worktree is gone |
| Pending approval snapshots | Private commits under `refs/<name>/queue/…` | Other agents can diff or merge them |
| Server port and token | `shared-server.json` | Links posted in chats keep working across restarts |
| Demo recordings | `<git-common-dir>/<name>/demos/<review>/` | Large binaries stay out of the diff, the approval and Git objects, and outlive the worktree |
| Last **Run** status and output | `<git-common-dir>/<name>/runs/` | Survives a server restart, so the page can still explain what happened |
| Agent reviews: diff, report, log | `<git-common-dir>/<name>/agent-reviews/` | The detached reviewer writes them after the command that started it may have returned |
| Scheduled push and its result | `<git-common-dir>/<name>/scheduled-push.json` | The shared server's scheduler and any queue page read one record; a restarted server resumes the schedule |
| Check result of the latest `main` | `<git-common-dir>/<name>/target-check.json` | The shared server asks the repository's command once for every page; the push asks for its own commit |
| Remote host | `<git-common-dir>/<name>/remote.json` | Read on every request, so the running server accepts or drops the proxy's name at once; machine-specific, so never in the repository's configuration |

## Invariants

Keep these, whatever your stack.

1. **Approval is bound to the reviewed content, not to commits.** The
   approval revision hashes each file's path, before/after bytes and mode.
   Another worktree advancing the target, or committing the same content, keeps
   the approval valid. A content change the reviewer didn't see invalidates it.
2. **Execution re-freezes content at every step.** Configured preparation runs
   before freezing content and expensive validation. Content is checked after
   the merge checks run, after staging and after committing. Any drift stops
   the attempt. Files can change while a long validation runs.
3. **A withdrawn approval never merges.** Every attempt rereads the request
   status under a lock before touching the index, and again before the merge
   command after a batch, because the leader can withdraw while its batch
   validates.
4. **The queue lock is held from validation through cleanup.** It isn't just
   held around the merge. Testing against a target that's about to move is
   wasted work. The execution itself holds it, and takes it only once the
   branch is ready, so an agent that prepares, fixes or forgot an approval
   holds up nobody. Ready approvals take it in the order they became ready.
   A merge command that outlives its worker still counts as holding it, for
   as long as an attempt can last. Preparing never moves the local target,
   because another approval may validate against it; at its turn an execution
   moves the prepared content onto the target it finds, or stops on a
   conflict. A batch validated as one stacked commit lets each member skip
   only the checks the batch ran, and only when its final tree is the one the
   batch validated for it. The batch forms when an execution holds its turn,
   on its prepared commit, from the approvals that are ready by then, with
   what their agents prepared. The first member always matches. A batch is
   only an optimization: one that cannot run leaves full validation, and the
   leader rechecks its frozen commit and target after the batch. A batch
   belongs to the process validating it. Once that process exits, the
   validator's process group is stopped first, because it may still hold a
   shared worktree. A record still validating then becomes failed and
   interrupted, and doesn't keep the approval from batching again. A
   withdrawal during the batch keeps the queue until the execution exits.
5. **The worker belongs to the conversation that wrote the change.** The
   provider, session and CLI path are recorded when the agent starts the review
   or an iteration. The approval freezes that choice. The tool never falls back
   to whichever CLI happens to be installed.
6. **Snapshots never touch the user's index or `HEAD`.** They're written with a
   private `GIT_INDEX_FILE`, so recording history is invisible to the branch.
7. **Interaction boundaries are recorded, never inferred.** Git can't
   reconstruct where one user request ended. Without a recorded baseline, the
   tool disables the thread scope rather than guessing.
8. **A review identity never changes meaning.** Links carry
   `?review=<identity>`, derived from the worktree path, branch, target and the
   worktree's creation time. Opening another worktree, or recreating one with the
   same name, never changes what an existing link shows.
9. **Nothing opens a browser.** Not the tool, and not the agents. The person
   opens review pages.
10. **Failure returns the same approval to pending.** Retries don't create new
    approvals or new iterations. The turn passes on, and the retry is ready
    again when its agent executes it again.
11. **The module graph diff reads manifests, never a build.** Each side's
    manifests are written to a temporary directory and read by the same
    command, so the base and the change compare on equal terms without
    checking anything out or running the build tool.
12. **The reviewer never shares the author's context and never writes.** It's
    a new session, of the other provider by default, limited to read tools or
    a read-only sandbox. Its findings are comments the author must answer
    before finishing; they never approve or block a merge on their own. A
    missing review is an explicit, recorded skip, never a silent one.
13. **The Summary quotes code; the agent only points at it.** Interface and
    key-code sections are line ranges that the tool resolves against the
    branch diff when the interaction finishes. A range that doesn't exist or
    touches no changed line is rejected, so the code a reviewer reads on the
    Summary is the code that ships. Diagrams render with Mermaid's strict
    security level and no click handlers or init directives.

The recorded CLI follows the actual ancestor agent binary (or an explicit
`CODEX_CLI_PATH`), since a desktop app and `PATH` can contain different Codex
versions. A stopped approval resumed by its same originating conversation may
refresh that CLI path; it never changes providers or conversations. Delivery
probes queue capabilities instead of guessing from a version number, and never
falls back to `exec resume` for an open desktop conversation.

Every attempt that ends without merging records `stoppedAt`, also when the
process died and something else noticed. `stopSeenAt` says that the approval's
own conversation learned of it, through `--wait-merge-request`,
`--merge-request` or a notice; another session asking doesn't count. The
delivery process outlives the conversation's turn and compares the two, so a
stopped merge always has someone who knows: its agent, or the person through
**Needs attention**. For a Claude turn it also reads when the agent last acted
from the turn's log, because `claude --resume` next to a running turn would be
a second writer: the turn is ended first, and only when it did nothing since.
A turn that acted after the stop and then ended chose to, for example to ask
the person something, and isn't sent back.

A restart pause can't reach a Claude turn that is running: `claude --resume`
from outside would start a second writer on the conversation, which is why
**Send to agent** waits for the turn to end. The pause notice therefore waits
in a file that a `PostToolUse` hook hands to that session after its next tool
call, and only the resume goes through the conversation command. The hook
checks for any notice in the shell before starting Python, because it runs
after every tool call of every session.

## Incidental choices

Replace these freely:

- **Python standard library and plain browser JavaScript.** These are about not
  having a build step, not about the languages.
- **Worktrunk for merging.** The default merge command is
  `wt merge --no-commit --no-rebase`, so the repository's merge hooks (lint,
  affected tests, cleanup) run in one place. Any command that merges a prepared,
  committed branch works. Keep-commits approvals need one that fast-forwards
  or merges the prepared tip without rewriting it; the tool squashes, not the
  command.
- **Jev for ranking.** Any evaluator that returns a 0–1 likelihood per question
  fits. The path-based fallback is always there.
- **Swift and Elixir for code navigation.** Definitions and callers come from
  `git grep` and regular expressions, one provider per language on each side:
  `NAVIGATION` in `server.py` indexes declarations and finds calls, and
  `NAVIGATION` in `definitions.mjs` picks which highlighted tokens link. Another
  language needs a grammar in `highlight.mjs` and both providers. Elixir finds
  the module around a line from indentation, which `mix format` guarantees.
- **Codex, Claude and Antigravity.** Supporting another agent means detecting its session,
  delivering the prompt to its originating conversation.

## Pitfalls

Each of these cost real debugging time.

- **Merging removes the code that's running.** The worktree that runs the server
  can be the one being merged. The server keeps its web assets in memory, and it
  copies `server.py`, `agent.py` and `connector_gate.py` to a versioned runtime directory in the Git
  common dir before it launches workers. Its own working directory can be gone
  too, and the Claude CLI refuses to start there even for `--help`, so its
  capability check and Desktop launch run in the review checkout.
- **The merge command deletes the worktree the worker runs in.** Worktrunk
  removes it in the background, so the directory can still exist after Git has
  stopped recognizing it. Everything after the merge command, such as reading
  the landed commit, runs Git against the common dir, never the worktree. Before
  the merge command the worker saves the prepared commit and target on the
  approval. If the worker still exits before recording the result, a working
  approval counts as merged once its worker's whole process group has exited and
  the target's first-parent history since the prepared target has the prepared
  commit, a merge of it, or a commit with its tree and message. The delivery,
  the queue and the next execution all record it, so the queue moves on and a
  scheduled push publishes that commit rather than a later one.
- **A target check that can't answer has failed.** A missing command, a crash or
  a timeout stops the push and shows why. Only exit status 0 lets a commit out,
  and only 75 keeps the push waiting, so nothing waits forever for a check that
  doesn't exist.
- **An approval can land without its worker.** A merge run from the agent's chat
  while the page approves the same branch removes the worktree, so the delivery
  fails and the approval needs attention for a change the target already has. A
  stopped approval therefore also counts as merged once a commit on the target's
  first-parent history since the approval holds every approved change, meaning
  that merging the approved snapshot into it changes nothing. Comparing trees or
  messages isn't enough: the other merge may rebase onto newer work and write its
  own message. Filtering the history by the approved paths misses a landing
  that follows a rename. Only a stopped approval is checked. One whose snapshot
  would still bring its change to the target's tip hasn't landed, even if an
  earlier commit had it: a revert took it back. The answer per commit is cached,
  because pages read the queue every few seconds.
- **A shell timeout can kill a merge halfway through validation.** The execution
  CLI launches a separate session with file-backed output and no inherited stdin.
  It records the worker PID before returning; repeated launches reuse a live
  worker. An exited PID returns the approval to pending. Agents wait on the saved
  request until completion instead of owning the merge's process lifetime.
- **Agents launched by agents inherit session markers.** A Claude session
  started from Codex has both `CLAUDECODE` and `CODEX_THREAD_ID` set. The nearest
  agent process in the ancestry decides which one is calling. Workers clear every
  inherited marker and set `<NAME>_HANDOFF`, so a worker can't overwrite the
  original conversation.
  The shared server carries the markers of whichever agent started it, so
  **Run…** clears them too; otherwise `--build-identity` would credit that
  agent with the build instead of the review's owner.
- **A fresh private index rehashes the whole worktree.** `read-tree HEAD` leaves
  no stat data, so `git add --all` read every tracked file and ran each Git LFS
  file through its filter: seconds per snapshot. Snapshots copy the worktree's
  index instead, with its mtime: Git compares entry mtimes with the index's own
  to catch files edited while it was written, and a copy stamped now would
  trust their stale stat data and miss same-size edits.
- **Each Git call costs a process.** On macOS `/usr/bin/git` is an xcrun shim
  that triples the cost of every call. The tool runs the binary from
  `git --exec-path` and reads a diff's files through one `ls-tree` per side and
  one `cat-file --batch`, instead of up to three calls per file.
- **Focus isn't attention.** A merge agent's background Chrome tab reported
  focus and counted a whole merge as review time. Time now needs real input in
  the last two minutes, and it stops once a merge is requested.
- **Recreated worktrees inherited merged reviews.** A worktree recreated with
  the name of a merged branch got the old review's status and comments. The
  identity now includes when the linked worktree was created, which comes from
  the `commondir` file's mtime. Only interactions that finished or began after
  that time carry over, so another agent's unfinished interaction in the old
  worktree can't block the new worktree's first `--begin-iteration`.
- **Resuming a running headless Claude session interrupts it.** The resume
  controls stay disabled until the worker exits. **Send to agent** resumes the
  originating conversation itself, so it waits until no interaction is pending
  and no previous review is still being handled.
- **Antigravity's send-message accepts any recipient.** A message to a
  missing conversation returns success and vanishes, so delivery checks the
  conversation with `get-conversation-metadata` first. `agentapi` also needs
  the running app's hub address and CSRF token, which change with every launch;
  delivery reads them from the hub file of a live process, never from a saved or
  inherited environment. The agent's command sandbox blocks loopback, so the
  launcher must run outside it to reach the server.
- **A desktop Codex chat already has a persistence writer.** Starting
  `codex exec resume` from another process conflicts with that writer even
  between turns. Send review feedback with `codex queue` instead. Successful
  queueing confirms delivery, not completion; the reply stays in the original
  chat. Failed deliveries make their comments retryable.
- **Tool upgrades must not break posted links.** A changed tool restarts an
  idle server on the same port and token. A merge in progress finishes on the old
  server first. The health endpoint reports the content version and the
  numeric `RELEASE`. A launcher whose release is older than the running
  server's reuses it instead of downgrading it, so a stale worktree can't
  replace a newer tool. Same-release launchers with different content still
  restart it, which keeps unreleased edits testable. Bump `RELEASE` with every
  `local-review-v*` tag. Launchers released before 0.7.0 don't compare
  releases and still replace a newer server.
- **One build reads every worktree's configuration.** The shared server and
  the merge workers it launches run one build for all worktrees, which can be
  older than a worktree's checkout: a same-release edit or a launcher released
  before 0.7.0 restarts it. Unknown settings fail only when the tool reads the
  repository it's checked out in, where they're typos; any other build skips
  them with a warning.
- **The Python that launched the server decides which CAs it trusts.** A
  python.org build has no CA bundle until its "Install Certificates" step runs,
  so every Jev request failed TLS verification and every file silently kept its
  fallback score. Jev requests trust the system bundle (`/etc/ssl/cert.pem` or
  the usual Linux paths) alongside Python's own store, empty or stale. Each
  run's `ranking` state counts fallbacks by reason (TLS, HTTP status, timeout,
  connection, invalid answer, or a diff kept local), the page shows them beside
  the fallback count, and the server log names them. Log details come only from
  network errors, with the key redacted; other errors log their type and line,
  because a malformed key ends up inside `http.client`'s `ValueError` text.
- **Git LFS pointers aren't images.** Compare the LFS objects when they're
  present locally. Report missing ones; never fetch them.
- **A simulator recording is only a movie once it's interrupted.**
  `simctl io recordVideo` writes the movie header when it receives SIGINT; a
  killed recorder leaves a file QuickTime can't open. The recorder runs in its
  own session so it outlives the agent's command, its PID is checked against
  its command line before it's signalled, and a demo is kept only after its
  movie header parses.
- **Video elements can't send headers.** The API token travels in a header,
  so a `<video>` can't use it. Demo URLs carry an HMAC of the review and demo
  IDs, keyed by the token; the token itself never enters a URL. The movie
  endpoint must answer byte ranges: Safari won't play a video without them,
  and no browser can seek.
  A demo's app log opens in a new tab, which can't send the header either,
  so its URL carries the same per-demo key.
- **A run outlives the server that started it.** A build runs in its own process
  group, so a restarted server can't learn its exit status. The page reports
  it as ended with an unknown result instead of guessing.
- **A modal dialog makes the rest of the page inert.** Comment mode has to work
  over open dialogs, so its composer is a modal dialog itself and its outline a
  manual popover with no pointer events: both sit in the top layer, and a
  plain overlay would sit underneath. It blocks page events at `window` in the
  capture phase, without stopping that target's other listeners, so review
  time still counts the input.
- **A proxy may forward either host.** `tailscale serve` and similar proxies
  pass the browser's `Host` or replace it with their target's. The server
  accepts both, and the remote name's `https://` origin with either, but never
  an `http://` origin for it: the phone's page is only ever served over HTTPS.
  A request carrying `Forwarded` or `X-Forwarded-*` headers is refused while
  no remote host is set, so turning remote access off holds even behind a
  proxy that rewrites `Host`. The token stays the only credential; reaching
  the proxy proves nothing.
- **Authorize the path you route.** `BaseHTTPRequestHandler` keeps an
  absolute-form target (`GET http://host/api/... HTTP/1.1`) as is, so a check
  on the raw target skipped the token while routing on the parsed path reached
  the API. Targets that aren't plain paths are refused before either.
- **Phone pages poll while someone taps.** Rebuilding a list on every poll
  replaces the row under a finger between touchstart and click, and the tap
  is lost. The overview rebuilds rows only when the reviews change and
  updates relative times in place.
- **The page holds the API token.** Its own links carry it in the fragment, so
  any markup or text copied into feedback can too. The saved context is
  scrubbed as a whole, not field by field. The CSP also rejects `data:` images,
  so the cursor is a served file.
- **The browser can't tell a script-driven scroll from a real one.**
  Programmatic scrolling and zero-distance pointer events don't count as input.

- **The default comparison has its own comments.** Comments belong to the
  scope they were written in, and Full review opens on **Merge base**. Agent
  findings are written to the scope the page opens with, with that view's
  fingerprints, or nobody sees them.
- **Allowing tools doesn't remove the others.** Claude's `--allowedTools` only
  pre-approves; the person's settings can still allow Edit or Bash, and even
  `git diff --output` writes files. The reviewer runs with `--restricted`,
  `--tools` limited to reading and no shell.
- **A headless Claude starts before its claude.ai connectors.** `claude --print`
  loads them in the background: one request fetches their list and gives up
  after about 12 s, and each connector then gets 30 s to connect. During a
  connector outage a delivered review ran its whole turn without Figma and
  stopped as blocked. `connector_gate.py` starts the CLI with stream-json
  input, which waits for its first message, and asks `mcp_status` until the
  connectors settle. It reconnects the failed ones with `mcp_reconnect` and
  relaunches the CLI, at most three times, when the list never arrived; a
  killed launch that got no prompt leaves no transcript. It then allows the
  connected connectors' tools with `apply_flag_settings`, since `--allowedTools`
  and `dontAsk` deny them otherwise and `mcp__*` allows nothing, and only then
  sends the prompt. If the list still never arrives, the prompt goes in anyway:
  the agent reports what it couldn't reach, as a desktop session would. The
  inbox passes `--hold` instead, which keeps the prompt until the person says
  otherwise; review and merge deliveries have no page to ask on. A merge
  request withdrawn while the gate waits is stopped before a relaunch or the
  prompt, since the wait can last minutes. Run as a script, the gate is the
  agent's parent for the whole run, which the inbox uses to keep one PID. The agent's stdout still goes straight to its log, so
  control answers are read back from there. An account that never had
  connectors waits once for the list and isn't relaunched;
  `claude-connectors.json` in the store remembers that it has some.
- **The CLI on `PATH` can lag behind the one agents run.** A desktop app's
  bundled Codex accepted a model the `PATH` copy rejected. The reviewer uses the
  executable this repository's agents last recorded, before `PATH`.

- **Queued delivery is not a completed merge.** Merge requests use the same
  original-conversation delivery as comments. A separate delivery process
  follows the approval until it finishes or is withdrawn, without holding the
  queue. Builds up to 0.33 held it there, and worktrees on an older build still
  execute that way: such an execution records no `readyAt`, so the delivery
  process takes the turn for it.
- **Agents polled a merge that had stopped for hours.** `--merge-request` failed
  outside the approval's worktree, and two agents looped over it from the main
  checkout with its error output hidden until their shell gave up, two hours
  each. Everything approved after them waited, because the queue belonged to
  the first approval and not to the first ready one. Hence one wait command
  that works everywhere, a turn taken when ready, and notices for stops.
- **Every poll read the whole store.** `/api/queue` and `/api/reviews` read
  every queued request and every saved review, over a thousand JSON files in a
  repository with hundreds of reviews, and the menu bar asks every two seconds.
  On a loaded machine those reads took up to 8 s. `read_polled_json` keeps each
  parsed file with its inode, size and modification time and opens only the
  files that changed, so a poll costs a `stat` per file.
