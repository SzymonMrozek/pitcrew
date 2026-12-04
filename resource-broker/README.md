# resource-broker

Lets several worktrees build at once, as many as the Mac can take right now,
instead of queueing every build behind one global lock.

Worktrees isolate checkouts, Derived Data and simulators, but they still share
one CPU, one pool of memory and one thermal budget. A single exclusive "build
lock" keeps them from thrashing the host, at the price of every agent waiting
for every other agent's build, including the long stretches where a build links,
signs or scans dependencies on one core. The broker replaces that lock with
admission: each command says how heavy it is, and a per-user LaunchAgent admits
it when the host's cores, memory, swap and thermal state allow.

```bash
resource-broker share --weight heavy myapp-build xcodebuild build ...   # budgeted, many at once
resource-broker slot  --weight medium myapp-test 2 xcodebuild test ...   # at most 2, and budgeted
resource-broker lock  myapp-simulator-$UDID xcrun simctl install ...     # exclusive, never budgeted
resource-broker stop  myapp-build myapp-test                              # stop this directory's runs
resource-broker status                                                    # capacity, signals, holders, queue
resource-broker status --json                                             # the same, for programs
```

C17 on libSystem only: libdispatch, kqueue, libproc, Mach host statistics,
`notify`, `launch_activate_socket` and `posix_spawn`, with no other dependencies.
The binary is about 100 KB, wrapping a command adds about 3 ms, and a hold
round trip takes about a quarter of a millisecond.

## Commands

`lock`, `slot` and `share` run the command while holding a resource, and exit
with its status, or 128 plus the signal that ended it. SIGINT and SIGTERM go to
the command's whole process group; whatever survives `RESOURCE_BROKER_STOP_GRACE_SECONDS`
(15) gets SIGKILL, and the resource is held until everything the command
started is gone. If the broker goes away after granting and no broker confirms
it tracks the command within about five seconds, the command never runs and
the client exits 75.

| Command | Holders of the name | Host budget |
| --- | --- | --- |
| `lock <name>` | one | only with `--weight` |
| `slot <name> <count>` | up to `count`, on numbered slots | only with `--weight` |
| `share <name>` | any number | yes, `--weight medium` by default |

`--weight` is `heavy` (half the host's capacity), `medium` (a sixth), `light`
(nothing) or a number of cores. `--priority high`, or
`RESOURCE_BROKER_PRIORITY=high`, puts the command ahead of normal waiters, for
example a merge queue's checks.

`stop <name...>` stops the runs holding those names that were started from the
current directory, and only those. Runs from other directories are reported, not
touched. It exits 0 when it stopped something or nothing held the names.

`status` prints the capacity, the live signals, holders and the queue with the
reason each waiter waits. `status --json` prints the same state as one object:
cores in capacity units, memory in bytes and durations in seconds, with each
level's idle cores, each holder's measured cores and footprint, and the queue
in admission order with the kind of wait (`lock`, `slots`, `budget`, `behind`,
`external`). `coreScale` converts a holder's measured cores into capacity
units. Against an older broker it prints nothing and exits 1. The
[menu bar app](../menu-bar) reads it from the socket, where a `status` reply
carries it under `json` beside `text`. `round-trips [count]` measures hold round trips
against the running broker.

## Install

```bash
resource-broker/install.sh          # builds with make, then runs `resource-broker install`
resource-broker/install.sh --force  # reinstalls the same release, while working on the broker
```

`install` copies the binary to
`~/Library/Application Support/pitcrew/resource-broker/` and loads the LaunchAgent
`io.github.szymonmrozek.pitcrew.resource-broker`. launchd owns the socket
(`broker.sock` in the same directory) and starts the broker on the first
connection; it exits after ten idle minutes. Rerunning `install.sh` is
a no-op once this release or a newer one is loaded, so it can run on every
worktree creation. It never replaces a newer release. `uninstall` removes it.

[examples/](examples) has a build wrapper and mise tasks.

## Without the broker

The client never waits on a missing broker. With no socket, or no reply within
`RESOURCE_BROKER_CONNECT_TIMEOUT_MS` (5000), it takes `flock` files in the Git
common directory (or `RESOURCE_BROKER_LOCK_DIR`): `<name>.flock` for `lock` and
`share`, which then admits one command at a time, and `<name>-<n>.flock` for
slots. The broker takes the same files for the commands it admits, so
fallback clients and older file-lock scripts using those names exclude
correctly against broker-admitted commands.

## Admission

Capacity adds up the cores of every level the kernel reports
(`hw.perflevelN.name` and `physicalcpu`), counting a level named Efficiency as
0.5 and every other level as 1: 18 on a Mac with 6 Super and 12 Performance
cores, so `heavy` is 9, and 12 on a Mac with 6 Performance and 12 Efficiency
cores.

- **Always progress.** With nothing budgeted running, the first waiter starts.
- **Base.** Budgeted work up to the capacity starts on core counts alone: two
  heavy builds, plus tests, on that Mac.
- **Burst.** Up to twice the capacity, a waiter starts when the idle cores
  cover its weight. Idle time is sampled every second per CPU
  (`host_processor_info`) and weighted by level, and grants that have not
  shown their load yet count as busy: a grant ramps until its own processes
  have used half its weight, counting each measured core at the lowest level's
  weight, or for 15 seconds.
- **Measured holders.** Every second the broker sums the CPU time and
  physical footprint of each running command's process group and everything
  it started (`proc_pid_rusage`). `status` shows them, and the highest footprint of the
  last five runs of each name becomes what the next run is expected to take,
  in `broker.sock.profiles`. Before a name has run, a heavy weight expects
  4 GiB.
- **Memory.** A waiter needs available memory (free plus inactive pages,
  `vm_statistics64`) for what it expects, beyond what running commands
  expect but don't use yet. Elevated memory pressure
  (`DISPATCH_SOURCE_TYPE_MEMORYPRESSURE`) or swap growing by 256 MiB a minute
  stops bursts; critical pressure runs one budgeted command at a time.
- **Heat.** Heavy thermal pressure (`kOSThermalNotificationPressureLevelName`)
  stops bursts; throttling runs one budgeted command at a time.
- **Order.** High priority first, then arrival. A waiter the budget refuses
  holds back later waiters of the same or greater weight; lighter ones may
  pass it, unless it has high priority or has waited a minute.

## Measured

On a Mac with 6 Super and 12 Performance cores (capacity 18) while other agent
sessions built and tested (load average 10 to 25), each broker on a private
socket:

| Wrapping `/usr/bin/true` | Median | p90 |
| --- | --- | --- |
| nothing | 1.6 ms | 2.5 ms |
| broker `share --weight heavy` | 4.9 ms | 8.5 ms |
| client file-lock fallback | 4.6 ms | 7.8 ms |
| the earlier Swift client, `share --weight heavy` | 8.3 ms | 10.4 ms |

`round-trips 2000`: median 222 µs, p90 314 µs, p99 604 µs, the same as the
Swift broker; the difference above is the client's launch.

[benchmarks/simulate-builds.sh](benchmarks/simulate-builds.sh) starts six
synthetic builds at once. Each does a fixed amount of work: six workers each run
4 s worth of a loop, then one worker runs 6 s worth. The loop rate is calibrated
once, so both runs do the same work. Two rounds:

| Six builds at once | Batch | Queued, mean | Queued, max | Queued, total |
| --- | --- | --- | --- | --- |
| one exclusive file lock | 54.4 s, 62.5 s | 23.4 s, 26.1 s | 46.0 s, 52.2 s | 140.5 s, 156.4 s |
| broker, `--weight heavy` | 25.7 s, 30.6 s | 7.3 s, 8.4 s | 17.0 s, 20.1 s | 43.9 s, 50.5 s |
| broker, commands at `utility` QoS | 86.7 s, 103.5 s | 28.1 s, 32.9 s | 64.7 s, 74.7 s | 168.7 s, 197.7 s |

The last row is why commands keep the caller's QoS class; see
[ARCHITECTURE.md](ARCHITECTURE.md).

## Tests

```bash
make         # .build/cc/resource-broker, with -Wall -Wextra -Wpedantic -Werror
swift test   # Swift Testing over the same C sources
```

Admission rules, CPU numbering per level against the device tree, measured
process-group usage, the wire format, holder records, and an
in-process broker:
crashed and killed holders, commands that leave background workers, recovering
grants after a restart, lock files held outside the broker, priorities, and the
command-line client end to end. `serve --ignore-host-signals` admits on core
counts alone, for tests that need the same admissions on a busy host.
