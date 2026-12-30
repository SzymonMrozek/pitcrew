# local-review

A local code review page and merge queue for work done in git worktrees,
most of it by coding agents. You review a worktree's diff in the browser,
comment, and click **Approve & merge**. The tool then hands the merge back to
the Codex, Claude or Antigravity session that wrote the change. That agent rebases, handles
your comments, validates, squashes to one commit (or [keeps the branch's
commits](#keep-commits) when the agent prepared a series) and merges with
[Worktrunk](https://github.com/max-sixty/worktrunk). Approvals from different
worktrees wait in one queue, so merges never race each other.

It's a Python standard-library server and plain browser JavaScript. There's no
build step, no dependency to install, and no hosting.

![A review of an agent's branch in a mock coffee-ordering app. Files are ranked by importance and tagged with their module, the interface file is prioritized, one file is marked viewed, and an inline comment asks the agent to handle a failed reorder.](images/changes.png)

- **The diff you'd actually review:** the branch against its merge base, plus
  staged, unstaged and untracked files.
- **Summary first:** the review opens on what was asked and what was built,
  the behavior rules, flow diagrams, the interface and key code quoted from the
  diff, and what to check in the running app.
- **Importance ranking:** files sort by importance. Optionally,
  [Jev](#importance-ranking-with-jev) scores each diff.
- **Snapshots:** old, new and a pixel diff side by side, preloaded and scrolled
  as one feed.
- **Per-interaction history:** each user request to an agent is saved as an
  immutable before/after snapshot you can review on its own.
- **Agent review:** before you see a change, a different agent reviews it in a
  fresh, read-only session, and the author fixes and answers each finding.
- **Demo recordings:** agents record the running app on the worktree's
  simulator, one movie per scenario, and you play them on the page or in
  QuickTime Player.
- **Run:** build and launch the worktree's app on a device or simulator you
  pick, without leaving the review.
- **Code navigation:** search, jump to definition and callers, for Swift and Elixir.
- **A merge queue** with private snapshots of pending approvals. Agents starting
  new work can see what's about to land and build on it.
- **Active review time:** counted only while you're actually interacting with
  the page.

## Requirements

- Python 3.11 or later and Git
- [Worktrunk](https://github.com/max-sixty/worktrunk) (`wt`) for merging, or
  another merge command you configure
- Codex CLI, Claude Code or Antigravity, to hand approvals to
- macOS with Xcode, only for **Open Simulator** and demo recording

## Run it

Run it from the worktree you want to review:

```bash
python3 path/to/local-review/server.py
```

It prints a URL on `127.0.0.1`. Open it yourself; nothing opens a browser
automatically. Every worktree of a repository shares one server, on port 8732
at first. Its port and token persist in the Git common directory, so links stay
valid across restarts and reboots once you launch the tool again.

`--base <branch>` reviews against a local branch other than `main`, and
`--repo <path>` a worktree other than the current directory. Run
`--help` for every command.

Most projects wrap the launcher, for example as a `mise` task, a Makefile
target or a script. Set `launcher` in the [configuration](#configuration) to
that command. The merge agent and the queue page give out commands built from
it.

Below, `review` stands for your launcher.

## Use it with agents

Coding agents start the review, record interaction boundaries and complete
approved merges. Add [examples/AGENTS.md](examples/AGENTS.md) to your
repository's agent instructions and adapt the commands. In short:

```bash
review --queue                          # what's pending, before starting a task
review --begin-iteration turn-3 --request "Improve snapshot navigation"
# ... the agent edits and validates ...
review --finish-iteration turn-3 --summary "Improved snapshot navigation" \
  --title "feat(review): add snapshot navigation" \
  --description-file /absolute/path/to/description.txt \
  --summary-file /absolute/path/to/summary.json
```

`--finish-iteration` prints the full review URL and a link to this iteration.
The agent includes both in its reply. Titles must be Conventional Commits; the
title and description describe the whole branch, because they become the final
commit. An agent that prepared the branch as a series of commits passes
`--keep-commits` to land them as they are instead; see [Keep commits](#keep-commits).

Agents must never open review or queue pages themselves, in any browser. If
they do, a background tab can count as your review time, and the page can
trigger actions you didn't take. The tool doesn't open browsers either.

## Reviewing

- **Filters.** Localization, tests, project manifests, generated Protocol Buffers
  and gRPC code, and `mix.lock` are hidden by default.
  **Defaults** can also hide views or match extra exclusion globs (`*` and `?`
  match across slashes). Expand **Filtered out** in the sidebar to see what's
  hidden and why. Snapshot images stay visible, even when they live next to tests.
- **Feeds.** **Changes**, **Snapshots** and **Assets** are continuous scrolling
  feeds. **Changes** holds code and other text files. **Assets** holds images,
  everything inside `.xcassets` catalogs, PDFs, fonts, media and other binary
  files. **File types** on either feed picks which extensions it shows, like
  GitHub's file filter; the choice is kept per feed in this browser. `J`/`K`
  move between files and `S` toggles snapshots. Marking a file viewed, with its
  checkbox, **Viewed → next** or `V`, jumps to the next unreviewed file, wrapping
  to the top. It's always explicit, never automatic on scroll.
- **Snapshots** show old, new and a highlighted pixel diff (exact RGBA,
  including size changes) for images matching `files.snapshot`. Use the
  appearance selector to see only `.light` or `.dark` snapshots. All
  appearances includes snapshots with no appearance suffix. Other images
  are in **Assets**. The default looks under `__Snapshots__`.
  Set `files.snapshot` to match your snapshot directories if you use another
  layout, such as `ReferenceImages_64`.

  ![The Snapshots feed for the same mock app: the order history screen before and after a Reorder button was added, with changed pixels highlighted in the third column.](images/snapshots.png)

  Click an image to inspect it. Missing Git LFS
  objects are reported; the tool never downloads them.
- **Stats.** The **Stats** tab totals changed files and added, removed and net
  lines for the selected scope, with a breakdown by kind (code, views, tests,
  generated code and so on) and by file extension. Filtered files count only
  while **Show filtered files** is on. The header shows the unfiltered totals.
  Binary and oversized files count as files without lines.
- **Context.** Gap rows reveal 20 more lines at a time, or the whole gap.
  **Show full file** expands every gap. Expanded lines take comments too.
- **Comments.** Click a line number to comment on it, or drag across line
  numbers for a range. **⌘Enter** saves. Comments and viewed marks are stored
  locally per scope. A file that changes loses its viewed mark, and its old
  comments are marked outdated. Unresolved comments don't block a merge. The
  agent receives all of them with the approval. Click a comment’s file and line
  to jump to its location in **Changes**, revealing filtered files and collapsed
  context. Outdated comments open the current file with a notice; files no
  longer in the selected scope have no jump target.
- **Code navigation.** Names declared in the repository link to their
  definitions, closest first: same file, same module, nearest path. Declared
  function names open their callers. **Search code** (⇧⌘F) searches the diff,
  the changed files or the whole project.

  | Language | Jump to definition | Callers |
  | --- | --- | --- |
  | Swift | Type names, except in `import` lines | Names in `func` declarations: calls by name |
  | Elixir | Modules, and functions called as `Alias.fun(` or `fun(`; partial aliases such as `Articles` match `Later.Articles` | Names in `def`, `defp` and `defmacro`: `Alias.fun` calls to that module, captures and pipes, and unqualified calls inside it |
- **Modules.** When you configure module patterns, each file shows its module
  and target, with one stable color per module.
- **Markdown** files offer **Preview Markdown**. Raw HTML is shown as text, and
  remote images aren't loaded.
- **Tool feedback** is an inbox for the review tool itself, separate from code
  comments. `review --feedback` lists open entries, `review --feedback 15` the
  latest 15, and `review --implement-feedback <id>` marks one shipped and
  `review --reopen-feedback <id>` returns it to the inbox.
- **Comment mode.** ⇧⌘C or Ctrl+Shift+C, or **Comment on the page** in Tool
  feedback, turns the cursor into a comment bubble. Click any part of the page,
  dialogs included, and write a note; nothing you click runs. The note goes to
  the Tool feedback inbox with what was under the pointer: tab, dialog, named
  component path, selector, text, markup, file and line, and the view's scope,
  layout and filters. `--feedback` prints it, so an agent can read the latest
  notes and find the code they mean. Esc finishes.

  A note is about the **content** or the **interface**. Anything somebody wrote
  or computed starts on Content and quotes itself with where it came from:
  summary sections: scope items, rules, focus items, flows, design, device checks and minor changes (`agent-summary`), a finding
  (`agent-review`), an iteration summary (`agent-iteration`), a demo title
  (`agent-demo`) and a Read first row (`ranking`). So "too much detail for a
  summary" reaches the instructions that produced the card, not the code that
  draws it. Renderers opt in with `data-content="source:field"`.
- **Tab title.** The browser tab shows the originating agent's thread title,
  read from local Codex, Claude or Antigravity logs.

### Summary

The review opens on **Summary**: the change on one screen, ordered by what a
reviewer most often has to send back. Its content comes from the agent's
summary; code on it is quoted from the diff, never retyped.

- **Headline**, and for a later interaction what changed since the person
  last looked (`since`).
- **Asked and built** (`scope`): what was asked and done, what the agent added
  without being asked, what existing behavior it removed or changed, and what
  it left undone.
- **Behavior rules** (`rules`): when something happens, what the app does, and
  who decided it: the request, the design, existing behavior or the agent.
  Rules the agent decided are highlighted.
- **Check before approving** (`focus`): open questions for the reviewer.
- **Unresolved agent review:** the first three unresolved important findings,
  with a link to the rest on **Comments**.
- **Flows** (`flows`): Mermaid diagrams of the runtime path, such as a
  sequence of async calls or a bug's reproduction path. The older `design`
  graph still draws, as a flowchart whose nodes open their files.
- **Interface** and **Key code** (`interface`, `snippets`): line ranges the
  agent points at. `--finish-iteration` quotes them from the branch diff,
  including files inside a submodule at its old and new commits, and rejects
  a range that runs past the file or touches no changed line. When a quoted
  file changes after the summary was written, the full review marks the quote
  as outdated.
- **Check in the running app** (`device`): motion, keyboard and layout
  behavior to verify, each with a button that plays its demo recording on the
  Summary from the second it shows, whichever interaction recorded it.
- **Everything else**, folded: minor changes (`rest`), any change cards
  (`changes`), stats, the [module graph](#module-graph), the files to read
  first and lines by module. It starts open for a summary without `scope`.

**Include test changes** adds unit tests and snapshots to the stats, a
**Covered by** column to the rules and a **Tests** list of the tests each
changed file adds. The choice is remembered in this browser. Diagrams use a
vendored copy of Mermaid at its strict security level, loaded the first time
a Summary draws one.

Stats follow the selected scope and **Show filtered files**. The agent's
summary always describes the whole branch; an iteration scope shows the one
written when that interaction finished.

The agent writes the summary as JSON and passes it with
`--finish-iteration --summary-file`:

```json
{
  "headline": "Reorder retries a failed `OrderService` call once",
  "since": "Retries once instead of twice; the error shows the retry count",
  "scope": {
    "asked": [{"text": "A failed reorder retries before showing the error", "files": ["Sources/ReorderInteractor.swift"]}],
    "extra": [{"text": "The error message shows how many times it tried"}],
    "removed": [{"text": "The Retry button on the error is gone; the retry is automatic"}],
    "deferred": [{"text": "Backoff between attempts"}]
  },
  "rules": [
    {"when": "The first call fails", "then": "Retry once, immediately", "decidedBy": "request", "tests": ["retriesOnce"]},
    {"when": "The retry fails", "then": "Show the error with no Retry button", "decidedBy": "agent"}
  ],
  "focus": ["Is an automatic retry safe for a payment that may have gone through?"],
  "flows": [{"title": "Reorder", "mermaid": "sequenceDiagram\n  View->>Interactor: reorder()\n  Interactor->>OrderService: await place(order)\n  OrderService-->>Interactor: failure\n  Interactor->>OrderService: await place(order)"}],
  "interface": [{"file": "Sources/OrderService.swift", "start": 4, "end": 9}],
  "snippets": [{"file": "Sources/ReorderInteractor.swift", "start": 31, "end": 38, "why": "The retry runs inside the same task, so cancelling the screen cancels it"}],
  "device": [{"text": "The error appears once, after the retry", "demo": "Reorder fails twice", "at": 6}],
  "rest": ["Analytics event `reorder_retried`", "Copy for the new error message"]
}
```

Every section is optional except `headline` and either `scope.asked` or
`changes`. The tool rejects a summary that won't read well at a glance: a
headline over 120 characters, text over 160 characters or on several lines,
more than 6 items in a `scope` list, 8 rules, 5 `focus` items, 2 flows,
4 `interface` and 3 `snippets` ranges of at most 40 lines, 5 `device` checks
or 12 `rest` items, 5 tests per rule, unknown fields, and filler such as "seamless", "robust" or
"comprehensive" in prose; code in backticks and node labels aren't checked.
`decidedBy` is `request`, `design`, `existing` or `agent`. A flow is Mermaid
source of at most 4000 characters that starts with `flowchart`, `graph`,
`sequenceDiagram`, `stateDiagram`, `stateDiagram-v2` or `classDiagram`, with no
`click` handlers, links, `%%{init}%%` directives, styling (`classDef`, `class`,
`style`, `linkStyle`, `:::`) or `;`, which Mermaid reads as a line break. A code range takes `file`,
`start`, `end` and `side` (`new` by default, or `old` for removed code);
`snippets` also take a `why`. A `device` check's `demo` names a recording by
title or ID, and `at` is the second it shows.

`changes` and `design` keep their earlier format: changes are `added`,
`changed`, `removed` or `fixed` with their files, at most 12. Design nodes
take `kind` (`module`, `type`, `protocol`, `view`, `service`, `data` or
`external`), `status` (`added`, `changed`, `removed` or `unchanged`), an
optional `note` and `file`; at most 20 nodes and 40 edges, and an optional
`title`. Text in `backticks` renders as code.

#### Module graph

Set `[module-graph]` to diff your module dependencies. When a scope changes a
file matching `manifests`, the tool writes every matching file from each side
of the comparison into a temporary directory and runs `command` there, with
`{root}` replaced by that directory. The command prints:

```json
{"nodes": [{"id": "HomeImplementation", "module": "Home", "group": "Scenes"}],
 "edges": [{"from": "HomeImplementation", "to": "HomeInterface"}]}
```

Nodes are build targets; `module` and `group` default to the ID and nothing.
An edge to an ID that isn't a node adds that node. The command reads only the
manifests it's given, never the worktree's build, so both sides compare on
equal terms and the result is cached until a manifest changes. A failing
command shows its error on the tab.

### Importance ranking with Jev

Files sort by one 0–100 importance score. Path is the tie-breaker.

Without an evaluator, scores come from the path and are labeled
**Fallback**. Localization, tests and manifests rank lowest, views low, and
code matching `files.important` (services, repositories, auth and similar)
high. Generated code, asset catalog metadata and edits limited to standalone
Swift line comments also rank low, including on prioritized paths. Comment
edits with possible tool directives, multiline literals or changes to file
mode use normal ranking.

With `JEV_API_KEY` in the server's environment, Jev (Typesafe's evaluation
API at `api.typesafe.ai`) scores each actual diff with three evaluators: business logic and correctness,
performance, and significant UI changes. The score is the highest of the three,
and the page shows each signal. Large diffs are scored in bounded parts, taking
the maximum.

Some files never leave the machine and keep fallback scores:

- diffs that mention passwords, secrets, credentials, API keys or DSNs
- text files over 2 MB, or with oversized lines
- generated code, such as `*.pb.swift`; review its schema instead
- `Contents.json` in asset catalog folders, image sets and app icon sets,
  and recognized Swift comment-only diffs
- images outside the Snapshots feed, and the pixels of snapshot images

Results are cached by content and by your evaluation preferences, which you
edit under **Defaults**.

When files keep fallback scores, the toolbar says why next to the count, for
example `Jev · 0/34 scored · 34 fallback: TLS certificate not trusted`, and
the server log adds the error. Reasons are a TLS failure, an HTTP status, a
timeout, a failed connection, an invalid answer, or a diff kept local. The
server trusts the system CA bundle alongside its Python's own, so the Python
that launched it doesn't matter.

**Priority paths** never score below 95, whatever the evaluator says. Use them
for code that defines contracts, such as module interfaces. Ecto migrations
under `priv/repo/migrations/` are priority paths by default.

**Data models** never score below 85. A diff of plain type declarations can look
routine to an evaluator, but every screen and service built on those types
depends on it. `files.model` matches `models/`, `entities/` and `dto/`
directories, and files named like `*Model`, `*Content`, `*State`, `*Entity` or
`*DTO`. Views, tests and generated code are never data models.

## Agent review

You shouldn't be the first to read an agent's diff. Before finishing an
interaction, the authoring agent runs:

```bash
review --agent-review          # this interaction's changes
review --agent-review full     # the whole branch against its merge base
```

It starts a reviewer agent in a new session that knows nothing about how the
change was written. Changed submodules are expanded into the diff it gets. By default it's the other provider: Codex reviews Claude's
changes and Claude reviews Codex's, because a different model misses
different things. The reviewer gets the diff, the user's request for the
interaction and the repository's review policy, `REVIEW.md` at the root (or
three built-in passes: bugs, security and compliance with the request). It can
read the diff and the worktree, but can't edit, stage, build or run the
review tool. Claude runs in restricted mode with only Read, Glob and Grep, and
ignores your settings files, so their allow rules can't widen that. Codex runs
in its read-only sandbox. Both return findings through a JSON schema.

Each finding becomes a comment on the Full review with an **Agent review**
badge, the reviewer, severity, and pass. **Hide agent reviews** hides these
comments in the feeds and Comments tab. Nits are capped (5 by default).
Click a finding's location to jump to the reported line. For a finding
inside a changed submodule, the link opens the exact source at the commit
the reviewer saw. A finding about a file outside the diff, such as a caller,
is marked **not in this diff**. The command waits up to `--wait` seconds (540 by default) and prints
the result as JSON. The reviewer runs detached, so a shell timeout doesn't stop
it; run the command again to keep waiting. Each interaction gets one
completed review. Calling the command again returns the same review even after
the author edits the diff. If the reviewer fails to produce a report, the
command can start a replacement. A standalone full-branch review remains
available outside an open interaction.

The author then fixes what's needed and answers every finding:

```bash
review --reply-comment <id> --reply "Guarded the transfer." --resolve
review --reply-comment <id> --reply "Kept: the API requires it."
```

Replies appear under each comment on the page. `--finish-iteration` refuses
to finish while a review is still running or any finding has no reply. When
the repository has review instructions, it also refuses an interaction that
changed reviewable files unless its agent review finished, and says why the
last attempt failed. The author applies fixes and closes the interaction. If
no reviewer can run, `review --skip-agent-review "<reason>"` records why, and
the interaction keeps the reason. Findings never approve or block a merge, and
**Send to agent** leaves them out: they're the author's to answer. Your own
comments work as before.

**Reply** under an answered comment or a finding continues the thread: your
reply reopens the comment, and the next **Send to agent** delivers it with the
earlier replies, so the agent answers in context.

The reviewer CLI is `CODEX_CLI_PATH` for Codex, otherwise the executable this
repository's agents last ran from, such as a desktop app's bundled Codex, then
`PATH`. If
the reviewer's CLI isn't installed, the command fails rather than falling back
to the author's provider, whose blind spots it shares; set `reviewer` to choose
one explicitly. Antigravity can't review: it has no read-only mode or report
schema, so Claude reviews its changes under `opposite`. Logs, diffs and reports are kept in
`<git-common-dir>/<name>/agent-reviews/`.

## Open the conversation

**Open in Codex** links to `codex://threads/<id>`, the Codex thread that wrote
the change, so you can copy or bookmark the link. **Open in Claude** runs
`claude --desktop --resume <session>` in the review's worktree and opens that
conversation in Claude Desktop. It needs macOS and a Claude CLI with `--desktop`.
Antigravity conversations have no link yet.

## Send a review to the agent

**Send to agent** hands your review back without approving it. It sends to the
Codex, Claude or Antigravity conversation that wrote the change, in the same worktree,
with every new unresolved comment from all review scopes and
an optional note. The agent treats it as a new request: it records an
interaction, makes the changes and replies to each comment. It never merges.
Codex uses `codex queue` so an open desktop chat keeps its existing writer.
The launcher records the ancestor Codex executable, including the desktop app's
bundled CLI, rather than assuming the executable on `PATH` is the same one.
An explicit `CODEX_CLI_PATH` takes precedence.
A Claude conversation, like every Claude agent the tool starts, gets the
message only once its claude.ai connectors have loaded, so it can use Figma,
Notion and the rest as a desktop session would; see `connector_gate.py`. Before sending, delivery checks
that this saved executable supports `queue --thread --message`; unsupported
CLIs leave actionable retry instructions instead of trying to resume a desktop
chat with a second persistence writer. Resuming a stopped approval from the
same provider and conversation refreshes its CLI path without changing its
approval or content. Other conversations cannot rebind it.
The page confirms delivery; follow the reply in the original chat and refresh
to review what changed. Claude resumes in the background and its reply appears
on the page when it finishes.

Antigravity runs each agent command with `ANTIGRAVITY_CONVERSATION_ID` and
`ANTIGRAVITY_AGENTAPI_EXE`, so the launcher records that conversation as the
origin. Delivery messages it with `agentapi send-message`, which starts a turn
when the conversation is idle and joins the running one otherwise. Antigravity
must be open: delivery reads the running app's address and token from
`~/.gemini/antigravity/daemon/hub_*.json`, since both change with every launch.
`send-message` accepts any recipient without an error, so delivery first checks
the conversation with `get-conversation-metadata` and fails, keeping the review
or approval for retry, when it's gone. Like Codex, success means delivered.
Antigravity's command sandbox blocks loopback connections, so the launcher
can't reach the review server from a sandboxed command. Let the agent run the
launcher outside the sandbox, for example by always allowing its command prefix.

Each comment is sent once and marked **sent to agent**. Failed deliveries return
their comments to the unsent list so you can retry. Resolve or add comments
and send again for the next round. The button stays disabled while the agent is
mid-request (an interaction is recorded as begun but not finished), while it
handles the previous review, and once a merge is requested.

## Discard a branch

**Discard…** drops work you don't want: it asks the conversation that wrote
the change, the way **Send to agent** does, to stop its background commands,
remove the worktree with its uncommitted files, delete the unmerged branch and
remove the resources created for it, such as its simulator, through the
repository's worktree tool so its removal hooks run. It never merges, and it
leaves the target and every other branch and worktree alone. `[discard]
instructions` in the configuration adds repository rules, such as the exact
removal command.

Nothing is sent by accident: the button opens a confirmation that names what
goes, and its **Discard branch** button stays disabled until you type the
branch name. The server checks the typed name again. The page shows the
request like a sent review, and the saved review stays readable once the
worktree is gone, which also drops it from the overview. A refusal shows in the
dialog.

Discard is unavailable for the same reasons as **Send to agent**; while a merge
is requested, running or done, or a withdrawn one is still stopping; for the
repository's main checkout and a review of a branch against itself; and from
the saved review of an earlier worktree recreated at the same path. Codex and
Antigravity confirm only that the request is queued, so **Approve & merge**
stays unavailable until the worktree is gone. To take the request back, send
the agent a note with **Send to agent**.

## Pause for a restart

Before restarting the Mac, `--prepare-restart` asks every agent whose review
is **Agent working** or answering a sent review to stop at a safe point: start
nothing long, stop its background commands, leave the worktree and the open
interaction as they are, and end its turn with a note of what remains. It
records them in `<git-common-dir>/<name>/restart.json` and prints them as
JSON, with the approvals still merging, which a restart interrupts.

```bash
review --prepare-restart        # before the restart
review --resume-after-restart   # after it
```

Codex and Antigravity conversations get the notice the way **Send to agent**
reaches them. A running Claude turn takes no message from outside, so the
notice waits in `~/.local/state/local-review/restart-pause/<session>.json`
until `restart_hook.py`, a `PostToolUse` hook, hands it to that session after
its next tool call. A session in one long command reads it when the command
ends. Register the hook in the repository's `.claude/settings.json`; the shell
test keeps it free while no notice waits:

```json
{"hooks": {"PostToolUse": [{"hooks": [{"type": "command", "command":
  "for notice in \"$HOME\"/.local/state/local-review/restart-pause/*.json; do [ -e \"$notice\" ] && [ -f \"$CLAUDE_PROJECT_DIR/<path>/local-review/restart_hook.py\" ] && exec python3 \"$CLAUDE_PROJECT_DIR/<path>/local-review/restart_hook.py\"; break; done; exit 0"}]}]}}
```

After the restart, `--resume-after-restart` starts the shared review server,
then asks each agent it paused to continue, the way **Send to agent** does:
Claude resumes in the background, Codex and Antigravity get a queued message.
It skips a Claude session that is still mid-turn, which never stopped, and a
review that is no longer live in the same worktree and branch, and drops
notices no session picked up. Both commands wait up to 15 seconds for Codex
and Antigravity deliveries, so their report says whether each was queued; a
resumed Claude turn runs in the background. Running it again retries only the
deliveries that failed or were interrupted, such as an Antigravity
conversation before the app was open; the rest get one message. The shared server records the repository's
launcher and main checkout in `shared-server.json` (`restart`); without a
configured launcher, that is `server.py` at the same path in the main
checkout, which outlives the worktree that started the server. So the
[menu bar app](../menu-bar) can run both commands while no server runs.

## Approve and merge

**Approve & merge** shows a summary of the full branch. **Ask agent to merge**
saves a durable approval and sends the request to the conversation that wrote
the change, just like **Send to agent** for review comments. The button itself doesn't stage, commit or merge
anything. You can add optional **Additional merge instructions** in the confirmation
dialog. They are saved with the approval and sent to the agent on delivery and
retries, separately from the commit title and description.

When the button is disabled, the reason sits beside it: the agent is mid-request
or still handling the previous review, a merge is already requested, running or
done, the worktree is gone, there is nothing to merge, or a submodule has
uncommitted changes. The server decides this in one place and returns it as
`mergeBlocker`.

The delivery process queues the request into the original Codex chat, messages
the original Antigravity conversation or resumes the original Claude
conversation, as soon as fewer than `merge.parallel` approvals are being
prepared (see [Merge queue](#merge-queue)). Follow the progress and reply there.
The agent then:

1. rebases onto the local target
2. reads the full diff and your comments, then fixes what's needed: failing
   checks, conflicts, actionable comments
3. runs `review --execute-merge-request <id>` with a final commit title and
   description, which waits for the merges that were ready earlier
4. waits for the result with `review --wait-merge-request <id>`

Approval covers the corrections needed to finish the task. Routine fixes and a
moving target don't need fresh approval. A changed diff that you didn't
approve does: approval is tied to the reviewed files' paths, contents and
modes, not to the target's commit.

Execution:

1. checks that the approval is still pending, on the intended branch and target
2. runs matching `merge.prepare` commands (for example formatting), then freezes their output
3. runs each configured merge check whose paths match, such as launching the app
4. checks for content drift and stages the prepared files
5. backs up the branch tip to `refs/wt-backup/<branch>`
6. squashes to one commit with your description as its body, or, for a
   [keep-commits](#keep-commits) approval, keeps the branch's commits and
   amends anything uncommitted into the last one
7. runs the merge command (`wt merge <target> --no-commit --no-rebase` by
   default), which runs your Worktrunk hooks and removes the worktree

The execution CLI starts a detached process and returns its `mergePid` and
`executionLog`. It survives the launching shell's timeout or exit; repeating
execution while its PID is alive returns the existing process.

`review --wait-merge-request <id>` returns as soon as the merge lands (exit
status 0) or stops (1), and prints why it stopped. It also notices a process
that died without recording anything. After `--wait <seconds>`, 7200 by
default, it gives up with 3. It works from every checkout of the repository,
so it also answers once the merge removed the approval's own worktree, and so
does `--merge-request <id>`, which prints the whole request. The request's
`waitCommand` runs the server's own copy of the tool, so it also works where
the checked-out build is older.

It never pushes. A failed attempt returns the same approval to pending, so the
agent fixes the cause and retries, while the next ready approval merges. An
agent that misses the failure [is told](#merge-queue). An attempt whose process exited after its
merge landed is recorded as merged from the target's history.

The review page shows delivery and merge status. The original conversation
contains the agent's progress and reply. Successful Codex or Antigravity delivery means the
request was delivered; the approval stays pending until the agent executes it.
Delivery failures keep the same approval available for retry with
`review --resume-merge-request <id>`. Older approvals retain their saved worker
behavior and logs.

### Keep commits

Some branches read better as a series, such as a flow built one screen per
commit. An agent that prepared one says so when it finishes the interaction:

```bash
review --finish-iteration turn-4 --keep-commits --summary "Split the flow per screen" \
  --title "feat(withdraw): add the withdraw flow" --description-file /absolute/path/to/description.txt
```

The flag sets the mode for the next approval, so the agent passes it on every
interaction that should still land as a series; an interaction without it
returns the branch to squashing. The review page shows the mode before you
approve: **Approve & merge · 9 commits**, and the confirmation lists each
commit. The approval records the mode and commits you saw. If the agent changes
the mode or the commits after the page loaded, approving is refused until you
refresh. The merge agent may still fold corrections into the series afterwards,
as it may correct a squashed merge.

Execution for a keep-commits approval differs from the steps above in four places:

- **Commits.** The branch must hold at least one commit, have no merge
  commits, and title every commit as a Conventional Commit. Nothing is
  squashed. Anything uncommitted at execution, including files written by
  `merge.prepare`, is amended into the last commit, so the series always ends
  in the content the checks validated. The `--title` and `--description` the
  agent executes with summarize the series in the queue and are not written
  into any commit.
- **A moved target.** Each commit is replayed onto the new target, keeping its
  author, date and message, and uncommitted content stays uncommitted, staged,
  on the replayed tip. The worktree is untouched until every commit applies, and a
  conflict stops with the usual *Rebase, resolve, validate and retry the same
  request* error.
- **Merging.** The default merge command, `wt merge <target> --no-commit
  --no-rebase`, already fast-forwards the target to the prepared tip without
  squashing. A `wt merge` command without `--no-commit` or `--no-squash` is
  refused before anything runs. When the target doesn't contain the branch tip
  afterwards, the attempt fails if the target didn't move. If the command
  landed the content rewritten, the approval is recorded as merged with what
  landed and a warning, because the command may have removed the worktree.
- **The record.** The approval lists every landed commit in `mergedCommits`,
  oldest first. It counts as merged once the target contains the branch tip,
  including when the worker exited after the merge command landed it.

Merge checks, content-drift checks and batches apply unchanged: a batch
validates the series' final tree, and the leader skips the batched checks only
when its tip has the tree the batch validated.

You can withdraw an approval while it's pending, and while its merge batch
validates. A withdrawal during the batch stops the execution before the merge
command runs, and the approval keeps the queue until that execution exits. You
can approve the worktree again once it has. Any preparation the agent already
did stays in the worktree.

## Merge queue

**Merge queue** opens the repository's queue: approvals in the order they are
expected to merge, ones that need attention, and the last 20 merges.

![The standalone merge queue page: one approval validating and merging, one waiting second, and recently merged branches below.](images/queue.png)

`review --queue` prints it as JSON
without starting a server. `review --queue-page` prints the URL of a standalone
page.

Approvals merge in the order they are ready, not in the order they were
approved. An approval is ready when its agent executed it. Then it takes the
queue's one lock from validation through cleanup, so two merges never run at
the same time. Until then it holds up nobody: a slow preparation, a failed
attempt or a conflict costs only that approval its turn. The queue shows each
one as **Waiting to be prepared**, **Preparing**, **Ready**, **Validating &
merging** or **Merge stopped · agent fixing it**.

An approval whose agent gave up moves to **Needs attention**. If its
approved changes reach the target without it, such as by a merge run from the
agent's chat, the approval is recorded as merged with the commit that brought
them and leaves **Needs attention** on its own. One whose changes landed in part
or with other content stays until you restart it or approve again. Once the same
review is approved again, only the newer approval counts: the blocked one leaves
**Needs attention**, whatever becomes of the newer one, and its record stays in
the queue's history.
A keep-commits approval's card lists the commits it lands, and once merged the
commits that landed.

**Push** sends `main` to its upstream (or the same branch on `origin`) from
the shared review server once the queue is empty; the button names the
destination. **Push after this** on a waiting approval pushes that approval's
target as soon as it leaves the queue: the commit its merge produced, or the
target as it is when the approval was blocked. One push is scheduled at a time;
a new one replaces it. The push runs the repository's pre-push hooks without a
terminal, so it needs credentials that work non-interactively. Its result and
output stay on the page and in `review --queue`.

Slow checks can run on `main` after merges instead of before each one. Set
`merge.target-check` to the command that knows their result for a commit:

```toml
[merge]
target-check = ["scripts/main-checks.sh", "{commit}"]
```

It runs in the primary checkout and must answer within a minute, so it reports
on a run instead of being one. Exit status 0 means the commit passed, 75 that
the result isn't there yet, and anything else that it failed; what it prints is
shown. A due push of `main` waits until its commit passed, and fails with the
output when it failed. The queue page and the menu bar show the result for the
latest `main` with or without a scheduled push. The command is asked again every
10 seconds until the commit passed, so it is also the place to start a run that
is missing. Merges never wait for it. Pushes made outside the page don't ask it;
call the same command from the repository's pre-push hook for those.

- **Agents prepare in parallel.** An approval goes to its agent once fewer
  than `merge.parallel` approvals (3 by default) are being prepared, first
  approved first; a ready one no longer counts. The agent of a stopped merge
  goes on at once even when others took its place, so the number can briefly
  be higher, but nobody else starts until it is lower. Every agent leaves the
  local target alone, because another approval may be validating against it:
  it doesn't integrate the target's upstream, and says when that has commits
  the target lacks. At its turn, a target
  that moved meanwhile is merged into the prepared content (uncommitted files
  included) when that needs no conflict resolution and moves no submodule pin;
  otherwise the approval returns to pending for the agent to rebase and
  execute again. The queue's `current` in `review --queue` names the approval
  that merges, and is null when none does.
- **Stopped merges go back to their agent.** When an attempt stops and the
  conversation hasn't asked for the request within `merge.stalled-after`
  seconds (300 by default, 0 turns this off), it is told why. A Claude turn
  that is still waiting is ended first, together with the commands it runs,
  and the conversation resumes with the reason. One that did something else
  since the stop gets six times as long, because it may be fixing it. A turn
  that ended before its merge stopped resumes right away. Codex and
  Antigravity conversations get a message, which is sent again when that
  fails. After five notices the approval moves to **Needs attention**.
- **Pickup timeout.** A Codex or Antigravity conversation that hasn't inspected its delivered
  approval with `--merge-request <id>` after `merge.pickup-timeout` seconds
  (600 by default, 0 waits forever) moves to **Needs attention**, and another
  approval is prepared.
- **Batches.** With `[merge.batch] max` above 1, an execution that holds its
  turn, after its prepare checks and final commit, stacks the approvals that
  are ready behind it onto that prepared commit in queue order with
  `git merge-tree`, up to `max` and stopping at the first conflict. Each joins
  with the content its agent prepared, not with the approved snapshot, and the
  first member's tree is exactly the one it merges. Approvals still being
  prepared stay out, because their content would change after the batch. When at least two stack, `command`
  validates the stacked commit once (`{commit}`, `{target}`) while the queue
  shows **Validating batch**. Each member then
  merges as usual; when the batch passed and a member's final commit has the
  exact tree validated for its position, the merge command runs with `env`
  added (`{batch}` is the batch ID), for example to skip a test suite the batch
  already ran. Any other tree, a withdrawn member, a failed batch or one that
  could not run merges with full validation. The leader merges only if its
  branch, commit, files and target are unchanged after the batch and its
  approval wasn't withdrawn meanwhile. `command` runs in its own process group.
  When the execution running a batch exits before it finishes, the batch's
  validator group is stopped and the batch is recorded as failed and
  interrupted. It then no longer shows as validating, and resuming the
  approval can form a new batch. Batches and
  their logs live in the state directory's
  `batches/`, and the stacked commit at `refs/<name>/batch/<id>`.

```toml
[merge]
pickup-timeout = 600
parallel = 3
stalled-after = 300

[merge.batch]
max = 4
command = ["scripts/validate-batch.sh", "{commit}", "{target}"]
env = { SKIP_FULL_TESTS = "1", MERGE_BATCH = "{batch}" }
```

Every pending approval has a private snapshot commit containing the complete
approved files, including uncommitted ones, on top of its merge base.
An agent starting dependent work can build on it:

```bash
review --queue
git diff <snapshotBase> refs/<name>/queue/<id> -- path/to/component
git merge --no-edit refs/<name>/queue/<id>   # in your own worktree
```

Wait for those dependencies to land before approving your own review, so their
changes don't show up in your diff.

**Restart merge**, on a **Needs attention** card and on the review page, sends
that approval to its conversation again, with no new approval. It waits for the failed attempt's agent to stop, and for
any other interaction or sent review that conversation is working on. Once the
worktree is gone, on another branch or approved again, the old approval can't
restart. `review --resume-merge-request <id>`, run from the request's worktree,
does the same for a stopped worker.

The shared server also answers `GET /api/queue` and `GET /api/reviews` with
the page's token in `X-Review-Token`, which the [menu bar app](../menu-bar)
reads. `/api/reviews` lists every review whose worktree still has its branch
checked out and that hasn't merged, latest activity first, each with a
`state`: `working` while the agent has an interaction open, `answering` while
a sent review reaches it, `ready` when the latest interaction finished and no
review page was active since, `open` once one was, `merging` while its
approval is queued and `attention` when the approval or the sent review
failed; its latest interaction says whether it `answersReview`, that is,
began after a review sent from the page and before any other interaction. A
review is listed from its first `--begin-iteration`.

## Overview and phone access

**Overview** (`review --overview-page` prints its URL) is the repository's
reviews and merge queue on one page, sized for a phone: what the menu bar app
shows, for one repository. **Reviews** lists every review that hasn't merged,
grouped by what it waits for: **Ready for review**, **Needs attention**,
**Agent working**, **In merge queue** and **Waiting for you**. A ready review
opens on its new interaction, any other on the whole branch. **Merge queue**
is the queue page's content, with its push actions. Both refresh every two
seconds while the page is visible.

Below 700 px wide, review pages show unified diffs, list files above the diff,
let the header scroll away so the diff gets the screen, and link back to the
overview from their header, which a Home Screen web app needs without a Back
button. The saved diff layout setting still applies to wider windows.

The server only listens on `127.0.0.1`. To reach it from a phone, put an HTTPS
proxy that runs on this Mac and only your devices can reach in front of it,
then tell the server the name the proxy answers to. With your own
[Tailscale](https://tailscale.com) tailnet, on the Mac and the phone:

```bash
tailscale serve --bg 8732              # https://<mac>.<tailnet>.ts.net → 127.0.0.1:8732
review --remote-host <mac>.<tailnet>.ts.net
```

`--remote-host` prints `https://<host>/overview.html#<token>` to open on the
phone. Add it to the Home Screen to keep it one tap away; the page remembers
the token. `--remote-host off` stops accepting the name and refuses any
request a proxy marks as forwarded (`Forwarded` or `X-Forwarded-*`); stop the
proxy as well (`tailscale serve reset`), since one that strips those headers
can't be told apart from a local browser. The setting lives in
`remote.json` in the state directory, so it applies to the running server at
once and survives restarts. Use the port in the review URL if the server isn't
on 8732, and `host:port` when the proxy serves HTTPS on a port other than 443.
Never use `tailscale funnel` or any proxy that's reachable from the internet:
the token is all that guards approvals, merges, pushes and runs.

## Interaction history

**Review scope** offers:

- **Full review:** the live branch, using the selected comparison source.
- **This thread:** only the edits recorded by this chat's interactions.
  Dependencies imported between interactions stay out of it.
- **Each interaction:** immutable snapshots taken right before and after one
  user request, shown with that request and its summary.

**Compare against** is a separate control for Full review:

- **Merge base** (default): the live branch against its current merge base.
- **Branch start:** current contents against the commit recorded when Git
  created the branch. The tool retains that commit even after a rebase or
  reflog expiry. If the creation entry has already expired or was never present
  locally, this option is disabled. After a rebase it also shows the target
  changes the branch picked up.
- **Latest local main** (or the configured target): current contents directly
  against the target branch's latest local commit. Refresh picks up target
  updates; this does not fetch the remote.

Thread and interaction views use their recorded before/after snapshots, so
Compare against is disabled there. Returning to Full review restores the chosen
comparison source. Links preserve both selections. Approval always covers the
full branch diff against its merge base, regardless of the selected preview.

Snapshots are Git tree objects written through a private index and kept under
`refs/<name>/<review>/…`. The private index starts as a copy of the
worktree's index, so only changed files are hashed again. They include untracked files, deletions, modes and
symlinks, and never touch `HEAD` or your staging index. Nothing appears in
branch history. They survive worktree removal, and saved reviews of removed
worktrees stay readable.

## Open Simulator

**Open Simulator** boots the worktree's dedicated simulator if needed. Then it
selects that device in Xcode's Devices window, through
`devices:///manage/select?id=<udid>`. It reads the UDID from the worktree's
metadata file, for example one written by
[worktree-simulator](../worktree-simulator). It never falls back to another
device.

**Trigger Dev Menu** opens that same worktree simulator window, then sends a shake event using
`simctl spawn <udid> notifyutil -p com.apple.UIKit.SimulatorShake`. Launch the
app on the simulator first; the action reports an error if the simulator is
not booted or is unavailable. The app must handle shake events to open its
development menu.

## Run

**Run…** builds the worktree and launches it on a device or simulator you
choose, so you can try a change on your own phone before approving it. The
repository supplies two commands in `[run]`:

```toml
[run]
# Prints a JSON array of {id, name, kind, detail}.
destinations = ["scripts/run-app.py", "--list-destinations"]
# Runs in the worktree; {destination} becomes the chosen id.
command = ["make", "run", "DESTINATION={destination}"]
```

The dialog lists what `destinations` prints each time it opens. Choosing one
starts `command` in the background and shows its output. A run only accepts a
destination the listing command returned, runs one at a time per review, and
**Cancel** stops its whole process group. The last run's status and output are
kept in `<git-common-dir>/<name>/runs/`. Without `[run]`, the button stays
hidden.

## Build identity

Builds made by agents look alike: every local build reports the same version.
`--build-identity` gives each agent thread its own build number, so a crash
report or log line points back to the conversation that built the app:

```bash
review --build-identity
# {"number": 7, "provider": "claude", "sessionId": "6f1c…", "label": "claude:6f1c…"}
```

The thread is the agent running the command, or, from a plain terminal, a
merge worker or **Run…**, the agent that owns the worktree's review. A thread
gets the next free number the first time it asks and keeps it for every later
build. Numbers are shared by all worktrees and kept in `build-numbers.json` in
the state directory. Looking a number up never creates a review. **Run…**
tells the build which review it belongs to through `<NAME>_REVIEW_TARGET`.
Without any agent the command prints `null`. Pass the
number to the build as its build version and the label as a custom setting, for
example `CURRENT_PROJECT_VERSION` and an `Info.plist` key in Xcode.

## Demo recordings

A diff can't show that a screen works. For changes people will see, the agent
attaches demo recordings: one movie per scenario, such as the happy path, the
empty state or a failure. The **Demos** tab plays each one in a small player
on the page, with its length, size, device, appearance and the interaction that
recorded it. **Open in QuickTime Player** plays one at full size; **Open all**
opens each in its own window.

Agents record on the worktree's simulator, the same device **Open Simulator**
selects:

```bash
review --record-demo "Reorder from order history"
# ... the agent drives the app through the scenario ...
review --stop-demo
```

`--record-demo` switches the simulator to dark appearance, starts
`simctl io recordVideo` (H.264) in the background and returns once recording
has started. Pass `--appearance light` for a light scenario, or set
`[demos] appearance = "light"` to change the default. Stopping the recording
puts the simulator back in the appearance it had. `--stop-demo` interrupts it so it finishes
the movie, checks the file has a complete movie header, and attaches it.

Two more capture conditions keep recordings comparable:

- `--status-bar fixed` overrides the status bar with 9:41, full Wi-Fi and
  cellular signal and a full battery (`simctl status_bar override`), and
  clears the override when the recording stops. A device that already has a
  status bar override keeps it, untouched before and after, and the demo
  records `statusBar` as null. `live`, the default, leaves it alone.
- `--text-size SIZE` records at one of the content sizes `simctl ui
  content_size` accepts: `extra-small`, `small`, `medium`, `large`,
  `extra-large`, `extra-extra-large`, `extra-extra-extra-large` or an
  `accessibility-` size from `medium` to `extra-extra-extra-large`. Stopping
  puts the previous size back.

`[demos] status-bar` and `[demos] text-size` set the defaults; an empty
`text-size` leaves the device's own size. Like the appearance, a condition the
runtime doesn't support is recorded as it is, and a failed start puts back
every condition it changed. The **Demos** tab shows them beside the
appearance, such as `Dark · 9:41 status bar · Text accessibility-large`, and the
demo stores them as `statusBar` and `textSize` (null when untouched).

Set `[demos] verify` to check the build before every recording, so a demo
never shows a stale or broken app. It's a command list, run in the worktree
root with `{udid}` replaced by the simulator's UDID, right after the
simulator is found booted and before any condition changes:

```toml
[demos]
verify = ["scripts/verify-app.sh", "{udid}"]
```

A non-zero exit, or no exit within 180 seconds, refuses the recording with
the end of the command's output. On success, the last non-empty line it
prints, up to 300 characters, is stored on the demo as `verified`, such as
`MyApp 1.4 (212) installed from this worktree, launched in 0.9 s`, and the
**Demos** tab shows it with a check mark.

Set `[demos] log` to a unified logging predicate, such as
`subsystem == "com.example.myapp"`, to keep the app's log with each recording.
`--stop-demo` reads the simulator's matching log from the second the recording
started to the second it was stopped, before the device is restored
(`simctl spawn <udid> log show --style compact --info --start ... --end ... --predicate ...`,
for at most 60 seconds), and saves it next to the movie as `<demo id>.log`. A log
over 5 MB keeps its end, and its first line says so. A log that can't be read
never costs the movie: the demo is attached with a `logError` instead. The
demo records `log` as `{"file", "bytes", "lines"}`; `--demos` adds its
absolute `path`, and the **Demos** tab links **App log (N lines)**, which opens
it as plain text in a new tab. `--remove-demo` deletes it with the movie.
Other commands:

- `review --add-demo "<scenario>" --file /absolute/path/movie.mov` attaches a
  `.mov`, `.mp4` or `.m4v` recorded another way.
- `review --remove-demo <id>` deletes an outdated demo; `review --demos` lists
  them as JSON.
- `review --skip-demo "<reason>"` records why changes on UI paths need no demo,
  such as a refactor with no visible effect. The page shows the reason.

While a recording runs, the agent or its UI driver notes what it verified at
that second:

```bash
review --demo-check "Cart shows 3 items" --result pass
review --demo-check "Error banner appears" --result fail --detail "Banner stayed hidden after 5 s"
```

`--result` is `pass` or `fail`; the text takes 1–300 characters on one line
and `--detail` at most 2000. A check is stored with the seconds since the
recording started, and prints `{"attached": true, "demo": "<title>", "at": 6.4}`.
With nothing recording it prints `{"attached": false}` and still succeeds, so
drivers can call it unconditionally. `--stop-demo` attaches the checks to the
demo as `checks`, in time order, and `--demos` lists them. The **Demos** tab
lists each demo's checks under it with a pass or fail mark and a timestamp that
plays the recording from that second, and counts them, with failures, beside
its length. `--finish-iteration` reminds the agent of demos with failed checks;
like the other demo reminders, it never blocks a merge.

A demo belongs to the interaction that was in progress when it was recorded.
**Full diff** lists every demo, and an interaction or **This thread** lists the
ones recorded during it. Movies live in `<git-common-dir>/<name>/demos/`,
outside the diff and the approval, and survive worktree removal; delete that
directory to reclaim space.

Set `[demos] paths` to the paths whose changes people see. When such a file
changes (tests, generated code and manifests don't count) and the review has
neither a demo nor a reason, the **Demos** tab is flagged, **Approve & merge**
mentions it, and `--finish-iteration` prints a reminder. It never blocks a
merge: you decide whether the review needs one.

## Active review time

The header shows time spent actively reviewing. Time counts only when all of
these are true:

- the tab is visible
- the window has focus
- there was real mouse, keyboard, scroll or touch input in the last two minutes

It stops once a merge is requested, and saved merge views never count. Counters
are stored per scope and page visit, along with the counted intervals, and are
included in **Export comments**. Nothing is uploaded.

## Configuration

The tool reads `.config/local-review.toml` from the repository root.
`LOCAL_REVIEW_CONFIG` points somewhere else. Every key is optional;
[examples/local-review.toml](examples/local-review.toml) documents all of them.

| Key | Default | What it sets |
| --- | --- | --- |
| `name` | `local-review` | State directory in the Git common dir, ref namespace, and `<NAME>_HANDOFF`/`<NAME>_QUEUE_PID` variables |
| `title` | `Local` | Brand word in the page header and tab |
| `launcher` | `python3 <path>/server.py` | Command given to agents and on the queue page |
| `[files]` | iOS and Elixir defaults | Regexes for snapshot, image, asset-metadata, localization, generated, manifest, test and view files, `model` and `important` |
| `[[priority]]` | Ecto migrations | `pattern` and `label` for paths that never score below 95; setting any replaces the default |
| `[[modules]]` | none | JavaScript regexes with `name`, `group` and `target` named groups |
| `[simulator]` | `.worktree-simulator/simulator.env` | Metadata file and the keys holding the UDID and name |
| `[merge]` | `wt merge {target} --no-commit --no-rebase` | `command`, extra agent `instructions`, `pickup-timeout`, `parallel`, `stalled-after`, `target-check`, `[[merge.prepare]]` and `[[merge.checks]]` (each `paths`, `command`) and `[merge.batch]` (`max`, `command`, `env`) |
| `[discard]` | none | Extra `instructions` for the agent asked to discard its branch |
| `[demos]` | dark, live status bar, no paths | `paths` whose changes should come with a demo recording, the recording `appearance`, `status-bar` and `text-size`, the `verify` command run before each recording and the app `log` predicate |
| `[run]` | none | `destinations` and `command` for **Run…** |
| `[module-graph]` | none | `manifests` path regexes and the `command` that prints the module graph for **Summary** |
| `[agent-review]` | `opposite`, `REVIEW.md`, 5 | `reviewer` (`opposite`, `claude` or `codex`), review `instructions` path and the `nits` cap for `--agent-review` |

An unknown key is an error for the tool checked out in that repository. A
shared server or merge worker from another build skips it with a warning, so
adding a setting doesn't break worktrees pinned to an older version.

## Storage and security

Settings, scores, comments, approvals, demo recordings, logs and server metadata live in
`<git-common-dir>/<name>/`, outside version control. They're shared by all
worktrees and survive worktree removal. To stop the server, use the PID in
`shared-server.json` there.

The server binds to `127.0.0.1` only and checks `Host` and `Origin`, which must
name `127.0.0.1` or, once [configured](#overview-and-phone-access), the
remote host over HTTPS. It authenticates with a token kept in the URL fragment,
sent as a header. A video
element can't send that header, so each demo's URL carries its own key, derived
from the token, that only plays that movie and opens its app log. Code and
comments are rendered as text. Anyone with a review URL can use that review,
so keep it local.

## Limitations

- A rename shows as a deletion and an addition.
- Text files over 2 MB and other binary files need an editor.
- Pixel diffs are exact, not perceptual.
- Definitions and callers are text-based, for Swift and Elixir. They don't
  follow `alias ..., as:` or `import`, and can't tell overloads or arities apart.

## Tests

```bash
python3 tests/test_server.py
node --test tests/*.test.mjs
```

The server tests use throwaway Git repositories. One of them runs a real
Worktrunk merge in a disposable worktree, and is skipped when `wt` isn't
installed.

Read [ARCHITECTURE.md](ARCHITECTURE.md) before building your own.
