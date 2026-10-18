#!/usr/bin/env bash
#
# Randomized, interleaved benchmark session.
#
# Implements the methodology from the project proposal and
# 02_empirical_experimentation.pdf: >= 30 repetitions per configuration,
# randomly interleaved, so thermal drift / background load does not
# correlate with configuration order. Each round shuffles the order of
# every configuration and runs each one as an independent JVM (fork), so
# a configuration's samples are spread across the whole session instead
# of running back to back.
#
# With @Measurement(iterations = 6) and ROUNDS=5 this yields 30 raw
# samples per configuration, exported as JSON (one file per configuration
# per round) in results/, ready for the pandas/scipy analysis (median,
# bootstrap CI, Mann-Whitney U, Cliff's delta).
#
# Usage:
#   mvn -DskipTests package   # or build target/benchmarks.jar from the IDE
#   ./run-benchmarks.sh
set -euo pipefail

JAR=${JAR:-target/benchmarks.jar}
OUT=${OUT:-results}
ROUNDS=${ROUNDS:-5}

# Keep in sync with @Param on WorkloadBenchmark.ThreadPools
THREADS=(1 2 6 10 14 18 24)

# Workload classes to run (add Mandelbrot, PageRank, ... here later)
WORKLOADS=(
  com.giannifloriddia.uniform.matrixMultiplication.MatrixMultiplication
)

STRATEGIES=(staticPartitioning dynamicChunking workStealing)

[ -f "$JAR" ] || { echo "benchmark jar not found: $JAR (run: mvn -DskipTests package)" >&2; exit 1; }
mkdir -p "$OUT"

# One entry per JMH invocation: "include-regex|result-tag|extra-args".
# sequential takes no ThreadPools state, so it runs once per round without
# the threadCount parameter.
configs=()
for w in "${WORKLOADS[@]}"; do
  base=${w##*.}
  configs+=("$w.sequential|${base}_sequential|")
  for s in "${STRATEGIES[@]}"; do
    for t in "${THREADS[@]}"; do
      configs+=("$w.$s|${base}_${s}_t${t}|-p threadCount=$t")
    done
  done
done

echo "${#configs[@]} configurations x $ROUNDS rounds -> $OUT/"

for round in $(seq 1 "$ROUNDS"); do
  printf '%s\n' "${configs[@]}" | sort -R | while IFS='|' read -r include tag extra; do
    echo "=== round $round/$ROUNDS: $tag"
    # shellcheck disable=SC2086
    java -jar "$JAR" "$include" $extra -f 1 -rf json -rff "$OUT/round${round}_${tag}.json"
  done
done

echo "Done. 30 raw samples per configuration are in $OUT/*.json"
