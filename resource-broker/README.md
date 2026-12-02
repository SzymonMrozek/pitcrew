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
```

Swift with Darwin APIs only: no Foundation, no dependencies. The client starts
in about as long as `/usr/bin/true`, and a hold round trip takes about a
millisecond.

## Commands

`lock`, `slot` and `share` run the command while holding a resource, and exit
with its status, or 128 plus the signal that ended it. SIGINT and SIGTERM go to
the command's whole process group; whatever survives `RESOURCE_BROKER_STOP_GRACE_SECONDS`
(15) gets SIGKILL, and the resource is held until everything the command
started is gone.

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
reason each waiter waits. `round-trips [count]` measures hold round trips
against the running broker.

## Install

```bash
resource-broker/install.sh          # builds with swift build -c release, then runs `resource-broker install`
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

Capacity counts a performance core as 1 and an efficiency core as 0.5
(`hw.perflevel0/1.physicalcpu`): 12 on a Mac with 6 + 12 cores, so `heavy` is 6.

- **Always progress.** With nothing budgeted running, the first waiter starts.
- **Base.** Budgeted work up to the capacity starts on core counts alone: two
  heavy builds, plus tests, on that Mac.
- **Burst.** Up to twice the capacity, a waiter starts when the CPU idle time
  sampled every second (`host_statistics`) covers its weight, after
  subtracting grants from the last 15 seconds that the samples can't show yet.
- **Memory.** A waiter needs free memory (`vm_statistics64`) for its share of
  4 GiB per heavy weight, beyond what recent grants will still take. Elevated
  memory pressure (`DispatchSource.makeMemoryPressureSource`) or growing swap
  stops bursts; critical pressure runs one budgeted command at a time.
- **Heat.** Heavy thermal pressure (`OSThermalNotification`) stops bursts;
  throttling runs one budgeted command at a time.
- **Order.** High priority first, then arrival. A waiter the budget refuses
  holds back later waiters of the same or greater weight; lighter ones may
  pass it.

## Measured

On an M-series Mac with 6 performance and 12 efficiency cores while about eight
agent sessions built, tested and ran simulators (load average 50 to 70, memory
pressure elevated, thermal pressure moderate to heavy):

| Wrapping `/usr/bin/true` | Median | p90 |
| --- | --- | --- |
| nothing | 9.6 ms | 32 ms |
| broker `share --weight heavy` | 10.8 ms | 14 ms |
| client file-lock fallback | 10.0 ms | 14 ms |
| a Python `flock` wrapper | 61 ms | 86 ms |

`round-trips 2000`: median 1.1 ms, p90 3.4 ms, p99 8.9 ms.

[benchmarks/simulate-builds.sh](benchmarks/simulate-builds.sh) starts six
synthetic builds at once, each keeping six cores busy for 4 s and then one core
for 6 s:

| Six builds at once | Batch | Queued, mean | Queued, max | Queued, total |
| --- | --- | --- | --- | --- |
| one exclusive file lock | 60.2 s | 25.3 s | 50.2 s | 151.8 s |
| broker, `--weight heavy` | 30.2 s | 10.0 s | 20.1 s | 60.1 s |

The other agents kept the CPU busy and thermal pressure stayed heavy, so the
broker never burst past its base of two heavy builds; on a quieter host it
admits up to four.

## Tests

```bash
swift test
```

Admission rules, the wire format, holder records, and an in-process broker:
crashed and killed holders, reclaiming after a restart, lock files held outside
the broker, priorities, and the command-line client end to end.
