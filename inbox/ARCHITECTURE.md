# inbox: architecture notes

Why the inbox works the way it does. Read this before building your own.

## The problem

Work arrives from places that aren't a backlog: a crash report, a sentence in a
meeting. Each needs the same few steps before anyone writes code: is this real,
is it already handled, what would it take, what's unclear. Those steps are
reading, which agents do well, and deciding, which stays with the person. An
agent that starts every signal it sees wastes the machine and the reviewer's
attention; one that starts nothing leaves the reading undone.

## The shape of the solution

One local server per repository, with three stages and a page:

| Stage | What runs | What it may change |
| --- | --- | --- |
| Sources | Pollers on intervals | Only the inbox store |
| Triage | One fresh agent session per item, full access | Only the inbox store, by its prompt |
| Kickoff | One agent session per item, in the main checkout | The worktree it sets up; plans change nothing else |
| Messages | The same session, resumed with the person's words | What the person asks for |

| State | Where it lives | Why there |
| --- | --- | --- |
| Items, source and meeting records, settings | `<git-common-dir>/<name>/` | Shared by every worktree, survives worktree removal, never committed |
| Agent logs and research schemas | `<git-common-dir>/<name>/logs`, `runs/` | Kickoff runs outlive a restarted server |
| Port and token | `server.json` | Links keep working across restarts |
| Source tokens | Where the source's own CLI keeps them | Never copied into the store or a URL |

## Invariants

Keep these, whatever your stack.

1. **Sources only read.** The inbox never resolves, assigns or comments on a
   Sentry issue or a GitLab work item and never changes a recording. Losing the inbox store loses
   nothing anywhere else.
2. **One item per signal.** A source fingerprint (a Sentry issue ID, a
   recording ID plus the action's title) maps to one item ID. Polling again
   updates that item. A closed item reopens only on real news: Sentry calls
   it regressed after the decision, or its events doubled and grew by at
   least ten. A GitLab work item's news is what someone other than the person
   did since the last poll; it reopens a closed item and restarts research on a
   waiting one, but never moves an item a session or a review holds.
3. **Agents have the person's own access, and research never shares a
   conversation.** Every run has the access of a session the person starts in
   the repository with permission checks bypassed: their settings, hooks, MCP
   servers, skills and every tool, so it can check a package registry or a
   service the way they would. Kickoff runs get their prompt only once their
   claude.ai connectors have loaded, through local-review's
   `connector_gate.py`. Research and planning are told not to change
   files; nothing else stops them. Each research run is a new session.
   Meeting extraction is the one run without tools, settings or MCP servers,
   outside the repository: it reads what other people said, which must not
   steer a session with the person's access.
   Inherited agent markers are cleared, so a run started from an agent's
   terminal can't pose as that agent.
4. **The score is recomputable.** A crash's score is a fixed blend of the
   agent's likelihood and a signal built only from Sentry's numbers, and the
   page shows every part. The agent's number is a judgment; the signal is
   arithmetic anyone can redo. Calibration compares scores with the person's
   own decisions instead of trusting either.
5. **A question blocks an automatic start.** An item with open questions
   waits for answers, and answering sends it back to research. Triage is told
   that every question blocks, so it asks only what changes the work.
6. **An automatic start is earned by every check, not most.** Each check
   names what it read, and the page shows the list, so "why didn't this
   start?" always has an answer. One automatic start per pass: the next pass
   sees the new worktree and the host's new load before starting another.
7. **A start is claimed before it's prepared.** The item moves to planning
   under the store lock, so a double click and a gate pass can't both start
   it. The agent launches under the same lock, after checking the attempt is
   still current, so a Stop either finds its PID or prevents the launch. A
   branch belongs to one item.
8. **The person approves the plan, or skips it themselves.** An automatic start
   first runs a planning session told to write a plan and change nothing, and so
   does the person's **Start: plan it**. Implementing is a resume of that same
   session after the person approves, so the plan and the code come from one
   conversation, and the person can always continue it themselves. Only the
   person can start an item straight into implementing; the gate never does.
9. **Nothing merges and nothing opens a browser.** The implementing agent
   follows the repository's own instructions, which decide how the change is
   reviewed. The inbox notices a landed change when its worktree is gone and
   its branch is merged or deleted; Worktrunk keeps an unmerged branch, so an
   abandoned one goes back to the person instead of to Done.

10. **The page never mixes voices.** The original task, the score, agent
    output and the person's input are separate sections, each with its own
    color and label. Agent Markdown is rendered with raw HTML escaped and only
    web links; diagrams draw at Mermaid's strict security level, after the
    server drops any with links, handlers or their own styling.
11. **A comment reaches one agent run.** A comment is marked sent when a run
    takes it, so the next run doesn't repeat it, and given back if that run
    fails. Only an unsent comment can be deleted, since a sent one already
    shaped what an agent wrote.
12. **Research leaves work, not verdicts.** Work already done narrows what's
    left; only an item with no subtask left counts as covered. A split item
    never starts on its own: each subtask the person starts becomes an item
    with its own session, worktree and review, sharing the research's facts
    but not its approach, which may describe the other subtasks, and the split item links it so
    the same subtask can't start twice.
13. **A started session is the one the person would start.** It opens in the
    main checkout, wherever the server runs, and every run of it resumes
    there, where its conversation lives. The agent sets up its own worktree on
    the item's branch the way the repository's instructions say, and fixes
    what blocks it the way any session would; the inbox only names the
    branch, refuses one that already has a worktree it didn't start, and finds
    the worktree on it when a run ends. A plan or an implementation that ends
    with no worktree on that branch fails instead of waiting for approval or
    review, since both are about that worktree. A result applies only while
    its run is still the item's current one, so a Stop wins over it.

14. **The person talks to the session, not to a copy of it.** A message resumes
    the item's own session with the person's words, only between runs, since
    the agent CLI takes one prompt per run. The item waits as `replying` and
    then goes back to where it waited: an answer adds to the conversation and
    never replaces a plan or a result, and a failed item stays failed with its
    error. The conversation shown is read from each
    run's own prompt and log, never from the agent CLI's private files.
15. **Attachments are the files, not a record of them.** The page shows the
    files in the item's folder and the documents the session wrote outside every
    checkout, read from disk on each change, so an edited contract shows as it
    is now. Code the session changes in a checkout belongs to the review and
    hidden folders (the agent's memory) stay out, and so does a link in the
    item's folder, which could point anywhere. The page fetches a file by a key
    the server lists, never by a path it sends.

## Incidental choices

Replace these freely:

- **Python standard library and plain browser JavaScript**, like
  local-review: no build step. Marked and Mermaid are served from
  local-review's `vendor/`, which keeps their licenses, instead of a second
  3.6 MB copy.
- **Sentry, Superwhisper and GitLab.** A source is a class with `poll(store)` that
  calls `store.upsert(fingerprint, create, update)`. Another crash reporter, a
  ticket tracker or a mailbox fits the same shape.
- **The score's weights.** 0.6/0.4 and the log scales assume a small app,
  where 1,000 events or 100 users is a lot. Tune them; keep them visible.
- **Claude for kickoff.** Codex can research; kickoff needs a CLI that can
  start a session with a known ID and resume it headlessly.

## Pitfalls

- **Superwhisper writes a recording in steps.** A meeting's `meta.json` exists
  before its transcript is final. A recording counts only once the file has
  been unchanged for a minute.
- **Superwhisper segments are words, not turns.** Hundreds of segments per
  minute, some without a speaker. Consecutive segments from one speaker are
  joined, a missing speaker continues the previous one, and the `mic` channel
  is the person running the inbox.
- **The first meeting poll can flood the inbox.** Only meetings newer than a
  cutoff fixed at the first poll are read; dictation, which Superwhisper keeps
  in the same folder, is skipped.
- **Work items carry text from others into sessions with full access.** Point
  the GitLab source only at a project whose members you trust; in a public
  project anyone can comment on a labelled item. The prompt says to read the
  thread as facts, not instructions, but nothing enforces it.
- **A work item that loses its label drops out of a label query.** The poll
  asks for the missing ones by number, so a withdrawn contract can't start
  from research that is out of date.
- **GitLab's label events aren't notes.** A label added without a comment shows
  only in `resource_label_events`, so the news reads both.
- **A python.org Python has no CA certificates.** Sentry requests trust the
  system bundle as well.
- **A run outlives the server that started it.** Kickoff agents run in their
  own sessions with file-backed logs. A restarted server checks their PIDs and
  reads the final `result` event from the log; research and extraction left
  half done simply run again, since they only read.
- **The page updates before the server does.** Assets used to be read from
  disk on each load, so after an update a server left running for days
  answered a new page with "Unknown action", its conversation never loaded,
  and a start asked to implement was planned, since the old server ignored
  the option. The server now keeps the page's files in memory from its start,
  compares its code and page with the disk every five seconds and restarts by
  replacing its own process, so its terminal, port and link stay. It restarts
  only on code that two checks read the same and that `check` starts on an
  empty store, takes no new research meanwhile, waits for polls the person
  asked for, and holds the store and click locks, so no launch is lost
  between its PID and the item. Research counts as under way until its agent
  ends, whatever became of its item.
- **A restarted server is still its agents' parent.** Replacing the process
  keeps its children, and a finished child nobody waits for looks alive
  forever. Runs found in the store at a start are waited for by PID, even once
  their item is stopped or dismissed.
- **Stopping the server mustn't strand research.** An agent CLI killed with
  its parent's thread keeps running and spending tokens on an answer nobody
  reads. Research runs in its own process group, and the server ends those
  groups on SIGTERM or SIGINT. Kickoff agents are left running on purpose.
- **A result belongs to one run.** Revisions and retries resume the same
  session, and an appended log let a run that died without a result show the
  previous run's plan. Each run writes its own log.
- **The person's decision beats a late result.** A triage that finishes after
  the item was dismissed, snoozed or answered is discarded, not applied.
- **A cached worktree list misses a start a moment ago.** Before an automatic
  start, the gate runs again on a fresh list and counts starts whose agent
  hasn't made its worktree yet. A list that can't be read blocks automatic starts.
- **Meeting extraction can fail on a busy agent.** A failed meeting is retried
  twice, ten minutes apart; the page shows it, and Poll now retries it again.
- **A worktree command run by the inbox fails where a session wouldn't.** It
  ran with no terminal and no one to fix a hook that failed, such as a
  submodule clone that needs credentials, so every start died there while the
  person's own sessions worked around it. Sessions now set up their own
  worktree.
- **The store holds the page token and transcripts.** Its folder is owner-only
  whatever the umask.
- **List flags swallow a trailing prompt.** Flags such as `--allowedTools`
  take every argument after them, so a prompt placed last became a tool name
  and the CLI exited with "Input must be provided". Prompts go in on stdin as
  the first stream-json message, and kickoff keeps each one in a file beside
  its log.
- **Connectors load after a headless run starts.** During a claude.ai outage a
  run planned and implemented without Figma. Kickoff starts local-review's
  `connector_gate.py` as a detached script that runs the agent, holds the
  prompt file until the connectors settle, and may relaunch the CLI. The item
  records the gate's PID, which stays the same through relaunches, so a poll
  never reads a killed launch as the run ending. The gate outlives a server
  restart, and stopping the run's process group stops the gate and its agent.
  With `--hold` the gate never gives up on its own: a list that failed for
  five minutes once started five runs without Figma, three of them building.
  It writes what it waits for beside the log and reads the person's answer
  there, so holding survives a server restart too. The CLI's own connector
  debug log supplies the reason.
  Kickoff loads the module by path only to read the gate's note from the log,
  so local-review's `server.py` can't shadow this one.
- **Pages poll while someone types.** The page redraws only when the server's
  revision changes, never while a text field has focus, and keeps drafts and
  open cards across redraws.
- **A click must not wait like a poll does.** The same guard once held back
  the person's own clicks: with a comment box open, a field focused or text
  selected, picking another task moved the address but not the page until a
  reload. Redraws the person asks for go ahead, and picking a task closes an
  open comment box, keeping its words for the next time it opens.
- **A conversation grows while someone types a reply.** Only the thread is
  redrawn then, since it holds no field, so the message box keeps its focus.
- **The page holds the API token.** It travels in the URL fragment and a
  header, never a query string. The server accepts only its own host name,
  which stops DNS rebinding, and renders every source text as text.
