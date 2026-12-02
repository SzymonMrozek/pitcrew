#!/usr/bin/env bash
# Starts N synthetic builds at once, first behind one exclusive file lock (one build at a time), then through the
# broker as heavy consumers, and reports how long builds queued and how long the batch took.
# A synthetic build does a fixed amount of work: CORES workers each run PARALLEL seconds' worth of a loop
# (compilation), then one worker runs SERIAL seconds' worth (linking, code signing, dependency scanning). The loop
# rate is calibrated once, before either run, so both runs do the same work however busy the host is.
#   benchmarks/simulate-builds.sh [builds=6] [cores=6] [parallel=4] [serial=6]
set -euo pipefail

client="${RESOURCE_BROKER_CLIENT:-$HOME/Library/Application Support/pitcrew/resource-broker/resource-broker}"
builds="${1:-6}"
cores="${2:-6}"
parallel="${3:-4}"
serial="${4:-6}"
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
export RESOURCE_BROKER_LOCK_DIR="$scratch"

now() { perl -MTime::HiRes=time -e 'printf "%.3f\n", time'; }

rate="$(perl -MTime::HiRes=time -e '$start = time; for (1..20_000_000) {} printf "%d", 20_000_000 / (time - $start)')"
parallel_work=$((rate * parallel))
serial_work=$((rate * serial))

build_script='
  start="$(perl -MTime::HiRes=time -e "printf \"%.3f\", time")"
  for _ in $(seq "$1"); do perl -e "for (1..shift) {}" "$2" & done
  wait
  perl -e "for (1..shift) {}" "$3"
  printf "%s %s\n" "$start" "$(perl -MTime::HiRes=time -e "printf \"%.3f\", time")" > "$4"
'

run() {
  local mode="$1"
  shift
  local begin
  begin="$(now)"
  for index in $(seq "$builds"); do
    "$@" bash -c "$build_script" build "$cores" "$parallel_work" "$serial_work" "$scratch/$mode-$index" > "$scratch/$mode-$index.log" 2>&1 &
  done
  wait
  perl -e '
    my ($mode, $begin, $count, $prefix) = @ARGV;
    my (@waits, $finish);
    for my $index (1..$count) {
      open(my $file, "<", "$prefix-$index") or die "build $index left no timings\n";
      my ($start, $end) = split " ", <$file>;
      push @waits, $start - $begin;
      $finish = $end if !defined $finish || $end > $finish;
    }
    my $total = 0; $total += $_ for @waits;
    my @sorted = sort { $a <=> $b } @waits;
    printf "%-22s batch %6.1f s   queued: mean %5.1f s, max %5.1f s, total %6.1f s\n",
      $mode, $finish - $begin, $total / $count, $sorted[-1], $total;
  ' "$mode" "$begin" "$builds" "$scratch/$mode"
}

echo "$builds builds, each $cores workers x ${parallel}s of work then one worker x ${serial}s ($rate loop iterations per second)"
RESOURCE_BROKER_SOCKET="$scratch/none.sock" run "exclusive file lock" "$client" lock simulated-build
run "broker (heavy)" "$client" share --weight heavy simulated-build
"$client" status | sed -n '2,3p'
