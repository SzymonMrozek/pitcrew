# resource-broker: architecture notes

## The problem

Several worktrees of one app, each with its own agent, build and test on one
Mac. Separate Derived Data and simulators remove the correctness problems, but
compilers still share the cores, memory and thermal budget. A global exclusive
build lock protects the host and wastes it: builds spend much of their time on
one core (linking, signing, scanning, tool startup), and every agent waits for
all of it. In the setup this came from, agents spent more time waiting for the
lock than building.

## The shape of the solution

A per-user service that hands out named resources and a share of the host:

- **Client** (`lock`/`slot`/`share`): connects to a Unix socket, sends one hold
  request, prints why it waits, runs the command once granted, reports the
  command's PID, and exits with the command's status. The connection is the
  lease.
- **Broker** (`serve`): one serial dispatch queue. Read sources for the
  listener and each connection, an `EVFILT_PROC` source per running command,
  a memory pressure source, and a one-second timer that samples the CPU and
  reschedules while anything waits or runs.
- **LaunchAgent**: launchd owns the socket and starts the broker on demand
  (`launch_activate_socket`). Clients connect before the broker exists, during
  an upgrade, or after a crash; launchd queues them.

## Invariants

1. **A grant ends exactly when its holder is gone.** The holder is the client
   connection plus the command it reported, with every process left in the
   command's process group. A closed connection releases a waiting request at
   once, and a granted one as soon as its command's group is empty too: a
   killed client must not let the next build start while its `xcodebuild`, or
   a worker it backgrounded, still runs. No timeouts or heartbeats decide
   this; the kernel reports the events and `KERN_PROC_PGRP` the survivors.
   Processes that start their own session escape this, as they escape the
   shell's job control.
2. **Never block on the broker.** No socket or no first reply means the
   client takes the same `flock` files instead. Waiting for a grant can be
   long; waiting for the broker to answer cannot.
3. **The broker holds the lock files of what it admits.** An exclusive or slot
   grant holds `<name>.flock` or `<name>-<n>.flock`; a shared pool holds
   `<name>.flock` while any member runs. Fallback clients and older file-lock
   scripts then exclude correctly against broker grants, and the broker waits
   for a file someone else holds.
4. **Progress before policy.** With nothing budgeted running, the first waiter
   starts whatever the signals say. A host that can't fit one build gets one
   build at a time, like the lock it replaced, never zero.
5. **The base is guaranteed, the burst is earned.** Core counts alone admit up
   to the capacity; live idle time admits more. Elevated memory pressure,
   swapping and heavy thermal pressure only take away the burst.
6. **New grants count as busy until the samples see them.** A build takes
   seconds to ramp up; without discounting recent grants, one idle sample
   would admit a stampede.
7. **Equal or heavier waiters keep their order.** Lighter ones may pass a
   refused waiter (a test run past a build that needs more idle cores), but
   not one with high priority or one that has waited a minute, so a stream of
   light work can't starve a merge or a heavy build.
8. **`stop` only stops its own directory's runs.** An agent can end its stale
   build; it can't end another worktree's.
9. **Signals reach the whole run.** Commands start in their own session;
   SIGINT and SIGTERM go to the process group, and survivors get SIGKILL after
   a grace period. The resource stays held until all of them are gone.
10. **A command runs only once the broker tracks it.** The client spawns it
   suspended, reports its PID, and sends SIGCONT after the broker
   acknowledges. Otherwise a client killed in between would leave a running
   build the broker has never seen.

## Incidental choices

- **Swift without Foundation.** Foundation roughly doubles a small binary's
  launch time, and every build and test pays the client's launch. Dispatch,
  `posix_spawn`, `sysctl` and Mach host statistics cover everything; a small C
  target exposes `launch_activate_socket`, `notify` and `_NSGetExecutablePath`.
- **A Unix socket with netstring frames, not XPC.** Clients are short-lived
  command-line processes; a socket gives them a connect-or-fallback decision,
  peer PIDs (`LOCAL_PEERPID`), and works under launchd socket activation and in
  tests without a bundle or a registered Mach service.
- **Weights in cores, memory derived from weight.** Named weights are shares of
  capacity so the same wrapper fits different Macs. Per-command memory
  estimates would be more precise and much harder to keep honest.
- **The numbers.** Base 1x and burst 2x capacity, a 15 s ramp, 4 GiB per heavy
  build, 256 MiB of swap growth per minute. Tune them to your builds.

## Pitfalls

- **A process source registered after the process exits never fires.** The
  broker also checks `isRunning` when a connection closes and on every tick.
- **`waitpid` makes a zombie disappear, `kill(pid, 0)` doesn't.** Liveness
  checks read `p_stat` through `sysctl` so a zombie counts as gone.
- **launchd's socket path has a 104-byte limit.** Long home directories plus
  Application Support get close; `install` refuses a path that doesn't fit
  instead of failing at bootstrap.
- **Replacing the LaunchAgent kills the running broker.** The broker writes
  its live grants to `<socket>.state` whenever they change; a new broker
  restores those whose commands still run, with their lock files, before it
  admits anything. Granted clients reconnect and reclaim their grant without
  queueing (`reclaim`); waiting clients queue again. Without both, an upgrade
  or crash would let a second build start beside every running one.
- **A child inherits ignored signals.** The client ignores SIGINT and SIGTERM
  to forward them, so it must reset them to default for the command with
  `POSIX_SPAWN_SETSIGDEF`, or Ctrl-C would stop only the wrapper.
- **The client's lock file must outlive the client in fallback mode.** It's
  opened without `FD_CLOEXEC` so the command inherits it, as the broker keeps
  a killed client's grant while its command runs. The broker connection is the
  opposite: close-on-exec, so the command can't keep a lease alive.
- **Polling a lock file loses to blocking waiters.** When the file's holder
  releases it, the kernel wakes processes blocked in `flock`; one that only
  retries once a second almost never wins, and broker-admitted builds starve
  behind older file-lock clients. The broker blocks in `flock` on a background
  thread for a file it waits for, and closes it again if the budget then
  refuses the waiter.
- **Load average is the wrong signal.** It lags by a minute and counts threads
  blocked on I/O. CPU tick deltas over one second track what a new build would
  actually get.
