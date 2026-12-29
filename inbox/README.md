# inbox

One local page for the work that arrives without you asking: crashes from
Sentry, action items from meetings you record with Superwhisper and GitLab work
items another team has published its side of. Each item
gets researched by a coding agent, which says how likely it is to be
worth doing, why, what already covers it and what it would need to know from
you. Items with no open questions can start on their own: the inbox opens an
agent session in the repository's main checkout, as you would, and that agent
sets up its own worktree the way the repository says and writes a plan. It
implements only after you approve that plan. Nothing in the inbox merges.

It's a Python standard-library server and plain browser JavaScript. There's no
build step and no dependency to install.

- **Sources:** Sentry issues (new, regressed or busy ones, from the query you
  set), Superwhisper meeting recordings, and GitLab work items with a label you
  name, such as a backend contract marked ready. Dictation is ignored. You can
  also add a task by hand.
- **One item per signal:** the same Sentry issue updates its item instead of
  adding another. A dismissed crash comes back only if Sentry marks it
  regressed or its events double. A GitLab work item goes back to research when
  someone else comments on it, edits its description or adds the label; while a
  session works on it, the news only shows in its history. Closing it in GitLab
  moves a waiting item to Done, and withdrawing its label holds it back until
  it's published again.
- **A full page for one task:** the expand button at the top of a task, or `f`,
  gives it the whole window, with its score and history beside it. ⌘-click
  opens it in a tab of its own, and Copy link there copies the full page's
  address. `esc` or the browser's Back returns to the list.
- **Full access, like your own sessions:** every agent the inbox starts runs
  with permission checks bypassed (Claude Code's
  `--dangerously-skip-permissions`, Codex's
  `--dangerously-bypass-approvals-and-sandbox`) and loads your settings, hooks,
  MCP servers and skills, so it can run the same commands and reach the same
  services you can. Research and planning are told not to change files; only
  their prompts hold them to it. Turning a meeting transcript into action
  items is the exception: it gets no tools, since the transcript holds what
  other people said.
- **Research:** a fresh agent session reads the stack
  trace, the code, recent commits, the open worktrees and the other items. It
  returns a likelihood, the reasons and evidence, work already done, open
  questions, an approach as numbered steps with a diagram of the modules it
  touches, the likely files and a size, and the work still left as subtasks.
- **Subtasks:** research leaves out what's already done and prefers one
  subtask for everything left. It splits only parts that are unrelated or too
  big to review together. An item with one subtask is ready to start as usual.
  A split item waits under **Needs you**, and each subtask has its own
  **Start**, which turns it into an item of its own with the shared research,
  its own worktree, plan and review.
- **A page that separates who said what:** a list of items like an issue
  tracker's, grouped by status, and a detail panel where the original task,
  the score, what an agent wrote and what you wrote each have their own color
  and label. File paths and commits link to the repository's web page.
- **Comments on any fragment:** select text in the task, the research, the
  score or a plan and comment on it. Research comments go to the next research
  run; plan comments go to the planning agent with your next reply or approval.
  Each comment says where it goes and, once sent, when an agent read it.
- **A score you can check:** for crashes, 0.6 × the agent's likelihood + 0.4 ×
  a signal from Sentry's own numbers (events, users, level, status, recency),
  each part shown. A calibration table shows how often you took on items in
  each score band.
- **Nothing left to do:** an item whose research leaves no subtask, because a
  commit, an open worktree or another item already handles all of it, waits
  under **Needs you** for you to dismiss it.
- **Questions first:** answer an item's questions on the page and it's
  researched again with your answers.
- **Automatic start, plan first:** when it's on, a ready item starts only if
  every check passes: no open questions, score at or above the threshold, work
  left to do, a free slot, the daily limit, fewer open worktrees than the limit,
  room on the host (from [resource-broker](../resource-broker)) and no open
  worktree touching the same files. The page lists each check for each item.
- **Waits for its connectors:** a started session gets its prompt only once
  your claude.ai connectors have loaded. When one named in
  `kickoff.require-connectors` is missing, or the whole list is, the item says
  what it waits for and why, and checks again every few minutes. **Retry now**
  checks at once; **Start anyway** goes on without them. A server you add with
  `claude mcp add --scope user` counts as well as the claude.ai connector of
  that name. Research runs don't wait.
- **You approve the plan:** a started item gets an agent session in the main
  checkout, on a branch the inbox names. It sets up its own worktree, fixing
  what's in the way like any session would, and only plans. Approve, or reply and get a revised plan. Approval
  resumes the same session to implement, following the repository's own
  agent instructions, so the change reaches your usual review.
- **Or skip the plan:** **Start: implement**, next to **Start: plan it** on an
  item and on each subtask, opens the same session but implements straight
  away, for work that doesn't need a plan. Automatic starts always plan.
- **A conversation with the session:** the item shows every run of its session,
  what the inbox or you sent and what Claude said, with its tool calls folded.
  Once the session has had a run, write to it whenever no run is going: the
  message resumes the session as typing into it would, and the item goes back
  to where it waited when Claude answers.
- **Attachments, as they are now:** documents the session makes for you, such
  as an API contract or a design note, show on the item. They are the files in
  the item's folder (`<store>/attachments/<item>/`, which the session's first
  prompt names) and the Markdown, images, PDFs and similar files it wrote
  outside every checkout of the repository. The page reads each from disk when
  it changes, so an edit shows without a new run; a file deleted since shows the
  copy the session wrote.

## Requirements

- Python 3.11 or later and Git
- Claude Code (`claude`) for kickoff; Claude Code or Codex for research
- `sentry-cli login` or `SENTRY_AUTH_TOKEN`, for the Sentry source
- Superwhisper with meeting recording, for the meeting source
- [`glab`](https://gitlab.com/gitlab-org/cli), signed in, for the GitLab source
- Optional: [resource-broker](../resource-broker), for the host check

## Run it

```bash
python3 path/to/inbox/server.py --repo path/to/repo start    # in the background
python3 path/to/inbox/server.py --repo path/to/repo serve    # in this terminal
```

Both print a URL on `127.0.0.1`; open it yourself. A background server writes
its output to `server.log` in the store; `kill` the `pid` in the store's
`server.json` to stop it. The port and the token in
the URL persist in the store, so the link keeps working after a restart. Only
one server runs per store; a second `serve` prints the running one's URL.

**Copy link**, at the top of a task, copies an address that opens the page on
that task. It carries the token, and works only on this computer.

After a restart of the Mac, the [menu bar app](../menu-bar) starts the inbox
again when it opens, so turn on its **Launch at login**. It runs the `launcher`
from the repository's main checkout, as the last server recorded it (`restart`
in `server.json`). An inbox that has never
run, or whose repository has no [local-review](../local-review) store, isn't started.

The server restarts itself within seconds of its own code or page changing,
such as after a submodule update, and serves the page it started with until
then, so the page and the server are always the same version. It waits for research under way, and keeps running the old code if
the new code doesn't start.

```bash
python3 path/to/inbox/server.py --repo . url        # the running server's page
python3 path/to/inbox/server.py --repo . add "Retry failed uploads" --text "From the support thread"
python3 path/to/inbox/server.py --repo . poll sentry
```

State lives in `<git-common-dir>/<name>/`: one JSON file per item, the source
and meeting records, settings, agent logs and the server's port and token.
Nothing is committed.

The [menu bar app](../menu-bar) finds a running inbox through the store's
`server.json`, which names the tool as `inbox`, and reads `/api/summary`: each
of the page's groups with its count, every item that needs you, is in review
or has an agent on it, the five best-scored ready items, and sources whose
last poll failed.

## Configure it

`<repo>/.config/inbox.toml`, or `--config <file>`. Unknown keys are errors.
See [examples/inbox.toml](examples/inbox.toml).

| Setting | Default | Meaning |
| --- | --- | --- |
| `name` | `inbox` | Store folder in the Git common directory |
| `port` | `8740` | First port; later runs reuse the saved one |
| `target` | `main` | Branch whose history research reads and worktrees diff against |
| `web` | from `origin` | Repository web address for file and commit links; GitHub and GitLab layouts |
| `launcher` | `python3 <path>/server.py start` | Shell command that starts the server in the background from the main checkout, for the menu bar app |
| `triage.agent` | `claude` | `claude` or `codex` |
| `triage.model`, `triage.cli` | | Optional model and CLI path |
| `triage.timeout` | `900` | Seconds per research run |
| `sources.sentry.org`, `.project` | | Required for the Sentry source |
| `sources.sentry.query` | `is:unresolved` | Sentry search for the issues to read |
| `sources.sentry.period`, `.limit`, `.min-events` | `14d`, `25`, `1` | Window, page size and the fewest events worth an item |
| `sources.sentry.interval` | `600` | Seconds between polls |
| `sources.superwhisper.recordings` | `~/Documents/superwhisper/recordings` | Where Superwhisper saves recordings |
| `sources.superwhisper.since-days` | `7` | How far back the first poll reads; later polls read only new meetings |
| `sources.gitlab.project`, `.labels` | | Required for the GitLab source: the project's path, and the labels an item must all have |
| `sources.gitlab.skip-labels` | `[]` | An item with any of these waits on the other side, so it isn't added, and one already here is held under Closed as Snoozed, until the label goes |
| `sources.gitlab.url`, `.cli` | `https://gitlab.com`, `glab` on `PATH` | GitLab instance and CLI path |
| `sources.gitlab.limit`, `.interval` | `50`, `600` | Most recently updated items read per poll (at most 100), and seconds between polls |
| `kickoff.auto` | `false` | First value of the page's automatic start switch |
| `kickoff.threshold` | `0.8` | Lowest score that may start on its own |
| `kickoff.branch` | `inbox/{slug}-{short}` | Branch the agent puts its worktree on; `{slug}`, `{id}` and `{short}` (the ID's first 6 characters) are filled in. Keep `{short}` or `{id}`: two items with similar titles would otherwise share a branch |
| `kickoff.max-running`, `.max-per-day`, `.max-worktrees` | `2`, `4`, `8` | Limits for automatic starts |
| `kickoff.require-connectors` | `[]` | Servers a started session can't do without, such as `["Figma"]`; with none, it waits only for the connector list |
| `kickoff.min-idle-cores` | `2.0` | Idle cores resource-broker must report |
| `kickoff.broker` | the LaunchAgent's client | resource-broker client path |

## Test it

```bash
cd inbox
python3 -m unittest discover -s tests
node --test tests/*.test.mjs
```

Tests use temporary stores and repositories, fake HTTP and fake agents.
