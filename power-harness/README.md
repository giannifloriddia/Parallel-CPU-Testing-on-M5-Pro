# power-harness — energy measurement for the JMH benchmark matrix

Measures real energy (Joules) for every benchmark combination
(workload × strategy × threadCount) on this MacBook Pro M5 Pro, using
`powermetrics` (the only public power tool on Apple Silicon) around isolated
one-combination JMH runs.

The methodology, metrics and guardrails live in
[`../report-and-planning/power-measurement-plan.md`](../report-and-planning/power-measurement-plan.md).
This README is the operations manual: setup, run, validate, collect, analyze.

## Files

| File | Role |
|---|---|
| `run_power_benchmarks.sh` | Orchestrator: for each combo → idle baseline → start meter → `caffeinate java` (one combo, timestamped stdout) → stop meter → idle baseline → manifest row. Resumable. |
| `parse_powermetrics.py` | Capture files → per-sample CSVs + `power-summary.csv` (P̄, E, per-cluster E, verdicts). Has `--inspect` to discover the exact plist keys on this OS build. |
| `join_power_results.py` | `power-summary.csv` + JMH JSONs → **`power-results.csv`**: J/op, perf/W, EDP, cluster share, verdict — one row per combination. |
| `selftest.py` | Offline validation: synthetic captures with known ground truth run through parse+join; checks P̄, E, J/op, perf/W, idle subtraction. No sudo needed. |

Start any work session with:

```bash
python3 power-harness/selftest.py   # must print "SELFTEST PASSED"
```

## One-time setup (V0)

1. **Passwordless sudo for the meter** (lets the batch run unattended):

   ```bash
   sudo tee /etc/sudoers.d/powermetrics >/dev/null <<'EOF'
   giannifloriddia ALL=(ALL) NOPASSWD: /usr/bin/powermetrics
   giannifloriddia ALL=(ALL) NOPASSWD: /usr/bin/pkill -TERM -x powermetrics
   giannifloriddia ALL=(ALL) NOPASSWD: /usr/bin/pkill -KILL -x powermetrics
   EOF
   sudo chmod 440 /etc/sudoers.d/powermetrics
   sudo visudo -c   # must print "parsed OK"
   ```

   Remove it after the study: `sudo rm /etc/sudoers.d/powermetrics`.

2. **Rebuild the jar after any source change** (e.g. the `@Param` threadCount edit):

   ```bash
   mvn -DskipTests package
   ```

3. **Smoke test the meter and freeze the plist key names** (parser needs to see
   `<something>-Cluster Power` keys; `--inspect` prints whatever this macOS build
   actually emits):

   ```bash
   sudo powermetrics --samplers cpu_power -i 500 -n 10
   # then, after the first pilot capture exists:
   python3 power-harness/parse_powermetrics.py --inspect power-results/raw/<combo>.powermetrics.plist
   ```

## Running

```bash
# pilot (fast profile: 1 fork, 2 warmup + 3 meas iterations, short cooldowns)
./power-harness/run_power_benchmarks.sh --quick --workload mandelbrot --strategy workStealing --threads 5
python3 power-harness/parse_powermetrics.py
python3 power-harness/join_power_results.py

# full batch (~76 combos, ~1.5-2 h, unattended, resumable)
./power-harness/run_power_benchmarks.sh
python3 power-harness/parse_powermetrics.py
python3 power-harness/join_power_results.py
```

Filters: `--workload <name>` (repeatable), `--strategy <name>` (repeatable),
`--threads <csv>`; `--dry-run` prints commands without executing; `--force`
recollects already-done combos. Machine on AC, lid open or display asleep, close
heavy apps first. `caffeinate -i` wraps the whole batch so the Mac never sleeps
mid-run.

Keep `THREADS=(...)` in the script in sync with `@Param` in
`WorkloadBenchmark.java` (currently the 5+10-core-aware `{2, 5, 10, 12, 15, 20}`;
15 = all cores of the M5 Pro). **JMH does not validate `-p` values against
`@Param`** — a typo silently runs a wrong thread count — so this array is the
source of truth for the sweep.

## Outputs

```
power-results/
├── session.info                 chip, OS, profile, jar mtime (audit trail)
├── raw/
│   ├── manifest.csv             one row per combo: rc, timestamps, files, status
│   ├── <combo>.powermetrics.plist / .jmh.json / .stdout.log
│   ├── idle.<combo>.before/after.plist
│   └── <combo>.samples.csv      per-500ms power samples w/ phase tags (audit trail)
├── power-summary.csv            power/energy per combo + verdict
└── power-results.csv            final: t_op, J, J/op, perf/W, EDP, cluster share
```

Key columns of `power-results.csv`:

- `E_meas_j` — joules of the JMH measurement phase (the run's **actual energy**)
- `E_fast_cluster_est_j` / `E_slow_cluster_est_j` — where those joules went
  (estimated from per-core activity: on M5 Pro, powermetrics reports NO
  per-cluster power rails, only total `cpu_power`. S-Cluster = 5 Super cores =
  fast; P0/P1 = 10 Performance cores = slow)
- `act_share_slow_meas` — fraction of core-seconds of work on the small cores
- `E_per_op_mJ` — **energy per operation** (`P̄ × t_op`): the headline efficiency figure
- `perf_per_watt` — throughput per watt (`1/E_per_op`)
- `E_per_op_idle_sub_mJ` — idle-subtracted variant (removes the idle floor)
- `cluster_energy_share_slow` — est. fraction of the combo's energy from the small cores
- `anchor_offset_s` / `anchor_quality` — estimated meter-start offset (powermetrics
  skips a partial first interval; the parser anchors samples to the observed
  power steps at java start/exit)
- `verdict` — `ok`, or flagged issues (`baseline-drift`, `contaminated-lead`,
  `anchor-uncertain`, `few-meas-samples`, `java-failed`, ...). Only use `ok`
  rows in the report.

## Validation protocol — run before trusting the full batch

| # | What | Command (from repo root) | Pass when |
|---|---|---|---|
| V0 | offline pipeline math | `python3 power-harness/selftest.py` | prints `SELFTEST PASSED` |
| V1 | meter sane at idle | `sudo powermetrics --samplers cpu_power -i 500 -n 10` | tens–hundreds of mW per cluster, stable; record key names |
| V2 | meter tracks load | capture idle → `while :; do :; done &` ×N → capture → `kill %1 %2...` | power ramps with N, falls back after kill; fast cluster first, slow cluster joins at high N |
| V3 | window alignment | pilot one combo (`--quick ... --threads 5`), then plot `<combo>.samples.csv`: `p_total_mw` vs `t_mid_unix`, colored by `phase` | elevated only during `meas`, back to baseline before/after |
| V4 | repeatability | rerun same pilot combo 3× (`--force`), compare `P_mean_meas_w` / `E_per_op_mJ` | CoV < 5%; otherwise raise `FORKS`/`MEAS_ITERS` |
| V5 | end-to-end | pilot 3 combos → parse → join; open `power-results.csv` | rows join with the JMH JSONs, `E_per_op_mJ ≈ P_mean_meas_w × t_op_ms`, magnitudes sane (not 0.001× or 1000× off) |
| V6 | contamination guard | run one pilot combo with a background `yes > /dev/null` during it | that combo's verdict is flagged (`contaminated-lead` / `baseline-drift`) |
| V7 | resume & cleanup | Ctrl-C mid-pilot, rerun same command | done combos skipped, no orphan `powermetrics` (`pgrep powermetrics` empty), files consistent |
| V8 | sanity contrast | compare pilot `sequential` vs `t20` of same workload | J/op separates in a direction that makes sense (e.g. oversubscribed runs draw more watts) |

V2/V3 also yield a report-grade figure: raw power trace with phases marked.

## Troubleshooting

- **`cannot run powermetrics without a password prompt`** — sudoers rule missing/wrong
  (V0). Check with `sudo -n /usr/bin/powermetrics -i 100 -n 1 -o /dev/null`.
- **WARNING about the jar being older than `src/`** — `mvn -DskipTests package`
  (a stale jar silently measures the old `@Param` set).
- **`no-power-parsed` verdict** — the plist keys on this OS build don't match the
  parser's expectations: run `--inspect` on one capture and adjust `CLUSTER_RE` /
  `CORE_RE` in `parse_powermetrics.py`.
- **`contaminated-lead`** — the quiet samples before java started sit more than
  150 mW above the idle baseline. Marginal (~±200 mW) flags can happen with
  `--quick` pilots (3 s cooldown, 1-2 quiet samples); the default profile
  (15 s cooldown, 3 s lead-in) averages this out. If it appears in a full batch,
  treat it as real: find the load with
  `sudo powermetrics --samplers tasks -i 500 -n 5`, then `--force` rerun.
- **`anchor-uncertain`** — the two independent estimates of the meter-start
  offset (java ramp-in vs ramp-out) disagreed by > 2 s; inspect
  `<combo>.samples.csv` before trusting the run.
- **Meter left running** after an abort: `sudo pkill -TERM -x powermetrics`.
- **`few-meas-samples`** — combo ran too short for the poll interval; lower
  `PM_INTERVAL_MS` or lengthen iterations.

## Known limitations (carry into the report)

- `powermetrics` values are Apple's model estimates: same-device relative
  comparisons only (which is what the study reports).
- Power attribution is per-cluster (one rail figure per cluster), not per-thread.
- Energy figures include cluster idle/leakage cost — hence both raw and
  idle-subtracted columns.
