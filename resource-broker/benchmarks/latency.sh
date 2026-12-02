#!/usr/bin/env bash
# Per-call overhead of wrapping `true`: bare, through the broker, through the client's file-lock fallback,
# and optionally through another wrapper given as arguments (for example a Python file-lock script).
#   benchmarks/latency.sh [iterations] [-- other wrapper prefix...]
set -euo pipefail

client="${RESOURCE_BROKER_CLIENT:-$HOME/Library/Application Support/pitcrew/resource-broker/resource-broker}"
iterations="${1:-200}"
shift || true
[ "${1:-}" = -- ] && shift
other=("$@")
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
export RESOURCE_BROKER_LOCK_DIR="$scratch"

measure() {
  perl -MTime::HiRes=time -e '
    my ($label, $n, @command) = @ARGV;
    my @samples;
    open(my $out, ">&", \*STDOUT);
    open(STDOUT, ">", "/dev/null");
    for (1..$n) {
      my $start = time;
      system(@command) == 0 or die "failed: @command\n";
      push @samples, (time - $start) * 1000;
    }
    open(STDOUT, ">&", $out);
    @samples = sort { $a <=> $b } @samples;
    printf "%-28s median %7.2f ms   p90 %7.2f ms\n", $label, $samples[$n / 2], $samples[int($n * 0.9)];
  ' "$1" "$iterations" "${@:2}"
}

measure "bare /usr/bin/true" /usr/bin/true
measure "broker ping" "$client" ping
measure "broker lock" "$client" lock latency-bench /usr/bin/true
measure "broker share (heavy)" "$client" share --weight heavy latency-bench-pool /usr/bin/true
RESOURCE_BROKER_SOCKET="$scratch/none.sock" \
  measure "client file-lock fallback" "$client" lock latency-bench /usr/bin/true
if [ "${#other[@]}" -gt 0 ]; then
  measure "other wrapper" "${other[@]}" /usr/bin/true
fi
