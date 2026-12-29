<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo/pitcrew-lockup-dark.svg">
    <img alt="pitcrew" src="assets/logo/pitcrew-lockup-light.svg" width="440">
  </picture>
</h1>

The tools I built for my own iOS work, where one app is developed in many
places at once: several git worktrees, several simulators, several coding
agents.

They're public because seeing how a problem was already solved is often worth
more than starting from scratch. You don't need to adopt any of it. Each tool is
self-contained and optional.

| Tool | Problem it solves |
| --- | --- |
| [session-broker](session-broker) | Every simulator needs its own login, and rotating refresh tokens revoke each other. One local service shares the session and device ID across all simulators. |
| [local-review](local-review) | Agents write changes faster than you can review and merge them. A local review page ranks the diff and tracks each agent turn, after a second agent has reviewed it and with demo recordings of the running app. It also works from your phone. Approving hands the merge back to the agent that wrote the change, through one merge queue. |
| [repository-lint](repository-lint) | Custom Swift rules need syntax-aware checks, changed-line filtering and a cached runner outside the app dependency graph. |
| [build-distro](build-distro) | Ad hoc build distribution services cost money or keep your builds on their servers. A small self-hosted server takes IPAs from CI in resumable parallel parts and gives testers a live install page. |
| [resource-broker](resource-broker) | One global build lock makes every agent wait for every other agent's build, even while the Mac sits half idle. A native LaunchAgent admits as many builds as the cores, memory and thermal state allow, and releases a crashed holder the moment it exits. |
| [worktree-simulator](worktree-simulator) | Worktrees that share a simulator overwrite each other's app, Keychain and data. Each worktree gets its own device, created and deleted with it. |
| [menu-bar](menu-bar) | Whether a build waits for the Mac, a lock or the merge queue only shows when you ask the terminal. A menu bar app shows the CPU and memory split between brokered builds and everything else, who holds or waits for what, and each repository's merge queue. |
| [inbox](inbox) | Crashes and meeting action items need reading before anyone codes, and agents can do the reading. A local page researches each item with a read-only agent, scores whether it's worth doing, asks only what blocks it, and starts the clear ones as a plan in their own worktree for you to approve. |
| [design-canvas](design-canvas) | Design tools draw pictures of an iOS app and leave code to guess. An early canvas where every screen is a SwiftUI tree built from tokens and components, drawn with iOS's own look and inspectable by people and agents. |

I wrote about the workflow behind the session broker in
[Per-Worktree iOS Simulators with a Shared OAuth Session](https://mrozek.dev/posts/one-worktree-one-simulator-one-shared-session).

## Three ways to use this

**1. Run a tool as it is.** Pin a release tag and configure it from your own
repository: a Docker build from the tag, or this repository as a git submodule
checked out at it. Each tool's `examples/` folder shows exactly what to add.
Tags are per tool, for example `session-broker-v0.1.0`.

**2. Copy what you need.** Everything is MIT. Take one file, one pattern, or
one test.

**3. Have your agent build your own.** Your stack, naming and constraints are
different, and a version made for your project may fit better than mine. Point
your coding agent at the tool and its architecture notes:

```text
Build a simulator session broker for this project. Use
https://github.com/SzymonMrozek/pitcrew/tree/main/session-broker as a reference:
read its ARCHITECTURE.md first, keep the invariants it lists, and adapt the stack,
names and integration to this repository. Port the tests that describe the
behavior, then summarize what you changed and why.
```

## What each tool folder contains

| File | What it's for |
| --- | --- |
| `README.md` | What the tool does and how to run it. |
| `ARCHITECTURE.md` | Why it works this way: the decisions, the invariants that matter, what's incidental, and the pitfalls I hit. Read this one before building your own. |
| `examples/` | Integration code you can run or copy. design-canvas has none yet. |
| tests | The behavior, written down. Port them along with the idea. |

[AGENTS.md](AGENTS.md) tells coding agents how to read this repository.

## Status

I use these tools every day on a production iOS app. They change when my work
needs them to, and APIs can change before `1.0`. If you depend on one, pin a
tag. Issues and pull requests are welcome, but there's no support promise.

## Requirements

- Docker (Docker Desktop or Colima) for the session broker and build-distro
- Python 3.11+ and Git for local-review and inbox
- [Worktrunk](https://github.com/max-sixty/worktrunk), or another merge command you configure, for merging with local-review
- Codex, Claude Code or Antigravity for local-review's agent handoffs; Claude Code for the sessions inbox starts
- macOS with Xcode for the iOS examples, worktree-simulator and design-canvas
- macOS 13+ with a Swift 6 toolchain for repository-lint and resource-broker, and macOS 14+ for menu-bar

Each tool's README has the details, including optional tools and accounts.

## Repository hygiene

```bash
git config core.hooksPath .githooks
```

The pre-push hook runs [`scripts/check-forbidden-terms.sh`](scripts/check-forbidden-terms.sh)
against each pushed commit’s tree and commit metadata, using a private list of
terms in `~/.config/pitcrew/forbidden-terms` (one
regex per line, kept outside the repository). That's how names from my private
projects stay out of public commits. The same trick works if you publish your
own tools. Run `scripts/check-forbidden-terms.sh` without arguments to check
the current tracked files before committing. Test the guard with
`python3 -m unittest discover -s scripts/tests`.

## License

[MIT](LICENSE)
