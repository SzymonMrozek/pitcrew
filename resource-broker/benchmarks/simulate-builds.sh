#!/usr/bin/env bash
# Starts N synthetic builds at once, first behind one exclusive file lock (one build at a time), then through the
# broker as heavy consumers, and reports how long builds queued and how long the batch took.
# A synthetic build keeps CORES cores busy for PARALLEL seconds (compilation), then runs SERIAL seconds on
# one core or less (linking, code signing, dependency scanning).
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

build_script='
  start="$(perl -MTime::HiRes=time -e "printf \"%.3f\", time")"
  for _ in $(seq "$1"); do perl -e "\$end = time + shift; 1 while time < \$end" "$2" & done
  wait
  perl -e "\$end = time + shift; select(undef, undef, undef, 0.05) while time < \$end" "$3"
  printf "%s %s\n" "$start" "$(perl -MTime::HiRes=time -e "printf \"%.3f\", time")" > "$4"
'

run() {
  local mode="$1"
  shift
  local begin
  begin="$(now)"
  for index in $(seq "$builds"); do
    "$@" bash -c "$build_script" build "$cores" "$parallel" "$serial" "$scratch/$mode-$index" > "$scratch/$mode-$index.log" 2>&1 &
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

echo "$builds builds, each $cores cores x ${parallel}s then ${serial}s serial"
RESOURCE_BROKER_SOCKET="$scratch/none.sock" run "exclusive file lock" "$client" lock simulated-build
run "broker (heavy)" "$client" share --weight heavy simulated-build
"$client" status | sed -n '2,3p'
