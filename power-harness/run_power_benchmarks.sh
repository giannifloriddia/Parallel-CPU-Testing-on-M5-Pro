#!/usr/bin/env bash
# run_power_benchmarks.sh — energy harness for the JMH benchmark matrix.
# macOS / Apple Silicon. Runs each combination (workload x strategy x threadCount)
# in its own isolated JMH invocation, with powermetrics sampling CPU/cluster power
# around it, so every combination gets real Joules attributable to itself.
#
# Usage:
#   ./power-harness/run_power_benchmarks.sh                     # full batch
#   ./power-harness/run_power_benchmarks.sh --workload jsonParsing --threads 10
#   ./power-harness/run_power_benchmarks.sh --quick --strategy workStealing   # pilot
#   ./power-harness/run_power_benchmarks.sh --dry-run            # print commands only
#
# Requires (see power-harness/README.md):
#   - passwordless sudo for /usr/bin/powermetrics and /usr/bin/pkill (sudoers rule)
#   - target/benchmarks.jar rebuilt AFTER any source change (mvn package)
set -euo pipefail

# Keep the ORIGINAL argv before option parsing consumes it: this script re-execs
# itself under caffeinate below, and must forward the original flags.
ORIG_ARGS=("$@")

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# ---------------------------------------------------------------- config ----
JAR="${JAR:-$ROOT/target/benchmarks.jar}"
OUT_DIR="${OUT_DIR:-$ROOT/power-results}"
RAW_DIR="$OUT_DIR/raw"
MANIFEST="$RAW_DIR/manifest.csv"
SESSION_INFO="$OUT_DIR/session.info"

# file-name : JMH simple class name (keep in sync with src/)
WORKLOADS=(
  "matrixMultiplication:MatrixMultiplication"
  "passwordHashing:PasswordHashing"
  "mandelbrot:Mandelbrot"
  "jsonParsing:JsonParsing"
)
STRATEGIES=(staticPartitioning dynamicChunking workStealing)
THREADS=(2 5 10 12 15 20)   # keep in sync with @Param in WorkloadBenchmark.java

PM_BIN="/usr/bin/powermetrics"
PKILL_BIN="/usr/bin/pkill"
PM_SAMPLERS="cpu_power,thermal"
PM_INTERVAL_MS="${PM_INTERVAL_MS:-500}"
METER_LEADIN_S="${METER_LEADIN_S:-3}"    # meter runs this long before java starts
METER_LEADOUT_S="${METER_LEADOUT_S:-2}"  # meter runs this long after java exits
IDLE_SAMPLES="${IDLE_SAMPLES:-10}"        # 10 x 500ms = 5s idle baseline
COOLDOWN_S="${COOLDOWN_S:-15}"           # thermal settling between combos

# JMH profile for the energy pass (trimmed vs the 5-fork speed profile; the
# pilot V4 test decides whether these are stable enough)
FORKS="${FORKS:-2}"
WARMUP_ITERS="${WARMUP_ITERS:-3}"
MEAS_ITERS="${MEAS_ITERS:-5}"
ITER_TIME_S="${ITER_TIME_S:-1}"

FILTER_WORKLOADS=()
FILTER_STRATEGIES=()
FILTER_THREADS=()
QUICK=0
DRY_RUN=0
FORCE=0

cleanup() {
  if [ -n "${METER_PID:-}" ]; then
    kill -TERM "$METER_PID" 2>/dev/null || true
    sudo -n "$PKILL_BIN" -TERM -x powermetrics 2>/dev/null || true
    wait "$METER_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

usage() {
  sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'
  exit 1
}

# ------------------------------------------------------------------ args ----
while [ $# -gt 0 ]; do
  case "$1" in
    -w|--workload)      FILTER_WORKLOADS+=("$2"); shift 2 ;;
    -s|--strategy)      FILTER_STRATEGIES+=("$2"); shift 2 ;;
    -t|--threads)       for v in ${2//,/ }; do FILTER_THREADS+=("$v"); done; shift 2 ;;
    --quick)            QUICK=1; shift ;;
    --dry-run)          DRY_RUN=1; shift ;;
    --force)            FORCE=1; shift ;;
    -h|--help)          usage ;;
    *)                  echo "unknown option: $1" >&2; usage ;;
  esac
done

if [ "$QUICK" = "1" ]; then
  FORKS=1; WARMUP_ITERS=2; MEAS_ITERS=3
  IDLE_SAMPLES=4; COOLDOWN_S=3
fi
# Wrap the whole batch in caffeinate so the Mac never idles asleep mid-measurement.
if [ "$DRY_RUN" != "1" ] && [ -z "${POWER_HARNESS_NO_CAFFEINATE:-}" ]; then
  export POWER_HARNESS_NO_CAFFEINATE=1
  # ${arr[@]+...} idiom: macOS /bin/bash is 3.2, where expanding an empty array
  # under `set -u` is an unbound-variable error; $@ alone is not affected but
  # ORIG_ARGS may be an empty array when no flags are given.
  exec /usr/bin/caffeinate -i /bin/bash "$0" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
fi

# --------------------------------------------------------------- checks ----
if [ ! -f "$JAR" ]; then
  echo "ERROR: $JAR not found. Build it first:  mvn -DskipTests package" >&2
  exit 1
fi
if [ ! -x "$PM_BIN" ]; then
  echo "ERROR: $PM_BIN not found (this must run on macOS)." >&2
  exit 1
fi
JAR_AGE=$(( $(date +%s) - $(stat -f %m "$JAR") ))
NEWEST_SRC=$(find "$ROOT/src" -name '*.java' -newer "$JAR" | head -1)
if [ -n "$NEWEST_SRC" ]; then
  echo "WARNING: $NEWEST_SRC is newer than $JAR — rebuild with 'mvn -DskipTests package'" >&2
  echo "         (or the wrong benchmark set/params will be measured)" >&2
fi

# passwordless-sudo probe (sudoers rule must be installed, see README V0)
if [ "$DRY_RUN" != "1" ]; then
  if ! sudo -n "$PM_BIN" --samplers cpu_power -i 100 -n 1 -o /dev/null >/dev/null 2>&1; then
    echo "ERROR: cannot run powermetrics without a password prompt." >&2
    echo "       Install the sudoers rule from power-harness/README.md (section V0) and retry." >&2
    exit 1
  fi
fi

mkdir -p "$RAW_DIR"

# --------------------------------------------------------------- helpers ---
ts() { perl -MTime::HiRes=time -e 'printf("%.3f\n", time)'; }

manifest_ok() { # $1=combo name -> 0 if already collected successfully
  [ -f "$MANIFEST" ] && grep "^$1," "$MANIFEST" 2>/dev/null | grep -q ',ok$'
}

manifest_add() { # name,workload,strategy,threads,fields...,status
  local row="$1"
  if [ ! -f "$MANIFEST" ]; then
    echo "name,workload,strategy,threads,meter_start,java_start,java_end,java_rc,idle_before_plist,idle_after_plist,capture_plist,jmh_json,stdout_log,status" > "$MANIFEST"
  fi
  echo "$row" >> "$MANIFEST"
}

start_meter() { # $1 = output plist path
  sudo -n "$PM_BIN" --samplers "$PM_SAMPLERS" -i "$PM_INTERVAL_MS" -f plist \
       -o "$1" &
  METER_PID=$!
}

stop_meter() {
  kill -TERM "$METER_PID" 2>/dev/null || true
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    kill -0 "$METER_PID" 2>/dev/null || break
    sleep 0.5
  done
  if kill -0 "$METER_PID" 2>/dev/null; then
    sudo -n "$PKILL_BIN" -TERM -x powermetrics 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      kill -0 "$METER_PID" 2>/dev/null || break
      sleep 0.5
    done
    kill -0 "$METER_PID" 2>/dev/null && sudo -n "$PKILL_BIN" -KILL -x powermetrics 2>/dev/null || true
  fi
  METER_PID=""
}

idle_capture() { # $1 = output plist path (fixed sample count, exits by itself)
  sudo -n "$PM_BIN" --samplers "$PM_SAMPLERS" -i "$PM_INTERVAL_MS" \
       -n "$IDLE_SAMPLES" -f plist -o "$1" >/dev/null 2>&1
}

# ------------------------------------------------- enumerate the matrix ----
run_combo() { # workload(short) class(shortName) strategy threads(optional)
  local wl="$1" cls="$2" st="$3" th="${4:-}"
  local name
  if [ "$st" = "sequential" ]; then name="$wl.sequential"; else name="$wl.$st.t$th"; fi

  if [ "$FORCE" != "1" ] && manifest_ok "$name"; then
    echo "  [skip] $name (already in manifest)"
    COMBOS_DONE=$((COMBOS_DONE+1))
    return 0
  fi
  COMBOS_DONE=$((COMBOS_DONE+1))
  echo "  [$(printf '%2d/%2d' "$COMBOS_DONE" "$COMBOS_TOTAL")] $name"

  local cap="$RAW_DIR/$name.powermetrics.plist"
  local jmh="$RAW_DIR/$name.jmh.json"
  local log="$RAW_DIR/$name.stdout.log"
  local idle_b="$RAW_DIR/idle.$name.before.plist"
  local idle_a="$RAW_DIR/idle.$name.after.plist"

  #-java args
  local jargs=(java -jar "$JAR" "$cls.$st")
  [ "$st" != "sequential" ] && jargs+=(-p "threadCount=$th")
  jargs+=(-rf json -rff "$jmh" -f "$FORKS" -wi "$WARMUP_ITERS" -w "${ITER_TIME_S}s"
          -i "$MEAS_ITERS" -r "${ITER_TIME_S}s")

  if [ "$DRY_RUN" = "1" ]; then
    echo "    idle:  $PM_BIN --samplers $PM_SAMPLERS -i $PM_INTERVAL_MS -n $IDLE_SAMPLES -f plist -o idle.$name.[before|after].plist"
    echo "    meter: $PM_BIN --samplers $PM_SAMPLERS -i $PM_INTERVAL_MS -f plist -o ${cap##*/} (background)"
    echo "    java:  ${jargs[*]}  | timestamped -> ${log##*/}"
    return 0
  fi

  echo "    cooldown ${COOLDOWN_S}s"
  sleep "$COOLDOWN_S"

  idle_capture "$idle_b" || echo "    WARNING: idle-before capture failed" >&2

  local meter_start java_start java_end java_rc
  start_meter "$cap"
  meter_start=$(ts)
  sleep "$METER_LEADIN_S"

  java_start=$(ts)
  "${jargs[@]}" 2>&1 \
    | perl -MTime::HiRes=time -ne 'printf "%.3f %s", time, $_' > "$log" || true
  java_rc=${PIPESTATUS[0]}
  java_end=$(ts)

  sleep "$METER_LEADOUT_S"
  stop_meter
  idle_capture "$idle_a" || echo "    WARNING: idle-after capture failed" >&2

  local status="ok"
  if [ "$java_rc" != "0" ]; then
    status="java-failed"
    rm -f "$jmh"
  fi
  manifest_add "$name,$wl,$st,${th:--},$meter_start,$java_start,$java_end,$java_rc,$(basename "$idle_b"),$(basename "$idle_a"),$(basename "$cap"),$(basename "$jmh"),$(basename "$log"),$status"
  echo "    java rc=$java_rc  wall=$(echo "$java_end - $java_start" | bc -l | cut -c1-6)s  -> $status"
}

# build filtered lists
sel_workloads=()
for w in "${WORKLOADS[@]}"; do
  short="${w%%:*}"
  if [ "${#FILTER_WORKLOADS[@]}" -gt 0 ]; then
    match=0; for f in "${FILTER_WORKLOADS[@]}"; do [ "$f" = "$short" ] && match=1; done
    [ "$match" = "1" ] && sel_workloads+=("$w")
  else
    sel_workloads+=("$w")
  fi
done
sel_strategies=()
for s in "${STRATEGIES[@]}"; do
  if [ "${#FILTER_STRATEGIES[@]}" -gt 0 ]; then
    match=0; for f in "${FILTER_STRATEGIES[@]}"; do [ "$f" = "$s" ] && match=1; done
    [ "$match" = "1" ] && sel_strategies+=("$s")
  else
    sel_strategies+=("$s")
  fi
done
sel_threads=()
for t in "${THREADS[@]}"; do
  if [ "${#FILTER_THREADS[@]}" -gt 0 ]; then
    match=0; for f in "${FILTER_THREADS[@]}"; do [ "$f" = "$t" ] && match=1; done
    [ "$match" = "1" ] && sel_threads+=("$t")
  else
    sel_threads+=("$t")
  fi
done

# batch info (audit trail for the report)
if [ "$DRY_RUN" != "1" ] && [ ! -f "$SESSION_INFO" ]; then
  {
    echo "session_start_utc: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    uname -a
    sw_vers
    sysctl machdep.cpu.brand_string hw.ncpu hw.perflevel0.physicalcpu hw.perflevel1.physicalcpu
    echo "jar: $JAR  (mtime: $(stat -f %Sm "$JAR"))"
    echo "pm_interval_ms: $PM_INTERVAL_MS   idle_samples: $IDLE_SAMPLES"
    echo "jmh_profile: forks=$FORKS warmup=${WARMUP_ITERS}x${ITER_TIME_S}s meas=${MEAS_ITERS}x${ITER_TIME_S}s"
    echo "threads: ${THREADS[*]:-none} (sweep from @Param)"
  } > "$SESSION_INFO"
fi

# empty selection = nothing to do (filters matched nothing);
# also avoids bash-3.2 empty-array/set -u issues below
if [ "${#sel_workloads[@]}" -eq 0 ] || [ "${#sel_strategies[@]}" -eq 0 ] || [ "${#sel_threads[@]}" -eq 0 ]; then
  echo "Nothing selected: --workload/--strategy/--threads filters matched no combos." >&2
  echo "  known workloads: $(printf '%s ' "${WORKLOADS[@]%%:*}")" >&2
  echo "  known strategies: sequential ${STRATEGIES[*]}" >&2
  echo "  known threads: ${THREADS[*]}" >&2
  exit 0
fi

COMBOS_TOTAL=0; COMBOS_DONE=0
for w in "${sel_workloads[@]}"; do
  short="${w%%:*}"
  [ "$FORCE" != "1" ] && manifest_ok "$short.sequential" || COMBOS_TOTAL=$((COMBOS_TOTAL+1))
done
COMBOS_PER_WORKLOAD=$(( ${#sel_strategies[@]} * ${#sel_threads[@]} ))
COMBOS_TOTAL=$(( COMBOS_TOTAL + ${#sel_workloads[@]} * COMBOS_PER_WORKLOAD ))

echo "Energy harness: $( [ "$DRY_RUN" = "1" ] && echo 'DRY RUN' || echo 'collecting' ) $COMBOS_TOTAL combo(s)"
[ "$COMBOS_TOTAL" = "0" ] && exit 0
BATCH_START=$(date +%s)

for w in "${sel_workloads[@]}"; do
  short="${w%%:*}"; cls="${w##*:}"
  run_combo "$short" "$cls" "sequential" ""
  for s in "${sel_strategies[@]}"; do
    for t in "${sel_threads[@]}"; do
      run_combo "$short" "$cls" "$s" "$t"
    done
  done
done

echo "Batch wall time: $(( $(date +%s) - BATCH_START ))s"
if [ "$DRY_RUN" != "1" ]; then
  echo "Next steps:"
  echo "  python3 power-harness/parse_powermetrics.py   # capture files -> power-summary.csv + per-sample CSVs"
  echo "  python3 power-harness/join_power_results.py    # -> power-results.csv (J/op, perf/W, per-combination)"
fi
