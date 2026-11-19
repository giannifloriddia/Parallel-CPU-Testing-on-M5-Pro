# Power-Efficiency Measurement Plan (macOS / Apple M5 Pro)

Goal: extend the existing JMH benchmark matrix with **energy measurements in Joules**
for every combination of (workload × strategy × threadCount), measured in a single
normal run of each combination on the heterogeneous CPU — the way the benchmarks will
actually be reported. The report can then compare configurations on speed, energy, and
energy-delay, and use the per-cluster power split to discuss Super-core vs
Performance-core behaviour inside each run.

---

## 0. Machine facts (verified on this unit)

```
machdep.cpu.brand_string: Apple M5 Pro
hw.ncpu: 15        hw.physicalcpu: 15        hw.logicalcpu: 15   (no SMT)
hw.perflevel0.physicalcpu: 5     <- fast cluster ("Super" cores)
hw.perflevel1.physicalcpu: 10    <- slow cluster (small cores; where
                                    taskpolicy -c background constrains work)
```

15 cores total: 5 fast + 10 slow. (Not 6+12 — that is a different chip bin.)
powermetrics names the clusters on this machine: **S-Cluster** (the 5 Super
cores = fast) and **P0-Cluster + P1-Cluster** (the 10 Performance cores = slow).
Verified limitation on this hardware/OS: powermetrics reports **only total
`CPU Power`** — no per-cluster power rails (unlike older M-series). Cluster
attribution in the harness output is therefore an **activity-based estimate**
from per-core busy time and frequency (labelled `_est_`), never presented as
measured power. All benchmarks run normally: threads are scheduled by macOS
across both clusters according to QoS and load. The energy measurement captures
the *real heterogeneous execution* of each combination.

---

## 1. What macOS gives you (and what it does not)

| Mechanism | What it reports | Usable? |
|---|---|---|
| `powermetrics --samplers cpu_power` | Per-cluster and per-core **power in mW**, sampled at a fixed interval (also per-core frequency & residency) | **Yes — this is the tool.** Needs `sudo`. |
| `powermetrics -f plist` | Same data as NUL-separated machine-readable plists (one plist per sample) | **Yes — used for parsing.** |
| `powermetrics --show-process-energy` ("Energy Impact") | Heuristic, *unitless* per-process metric | No — not joules, not publishable. |
| Intel Power Gadget / RAPL | x86-only | No — does not exist on Apple Silicon. |
| `pmset -g log` / battery amperage | Coarse, battery-only, slow sampling | No. |

Honest caveats for the report:

1. `powermetrics` power values are **Apple's model-based estimates**. Apple's help text
   says they must not be used to compare *between devices*; comparing configurations
   *on the same device, in the same session* is exactly the intended use and what this
   study does.
2. On this M5 Pro / macOS build, powermetrics reports **only total CPU power**, not
   per-cluster rails. We make this explicit rather than hidden: each combination runs
   **isolated**, one combination per JMH invocation, so total joules *are* that
   combination's execution; the fast/slow split is published as an activity-based
   estimate (per-core used time, frequency-weighted), clearly labelled `_est_`, and
   per-core core-second shares are kept in the raw samples as evidence.

There is no public mechanism to force threads onto one cluster only (`taskpolicy`
clamps only bias work *towards the slow cluster*); by decision, we do not attempt to —
the benchmarks are run normally, once, per combination.

---

## 2. How energy (Joules) is measured

Power is sampled; energy is the integral of power over time. `powermetrics` reports
average power `P_i` (mW or W) sustained over each sampling interval `Δt`
(e.g. 500 ms). Since 1 W × 1 s = 1 J:

```
E_total   = Σ_i  P_i × Δt            [J]     (trapezoidal sum over the window)
E_cluster = Σ_i  P_cluster,i × Δt    [J]     (same sum, per cluster rail)
```

For each combination we integrate **only over the JMH measurement-phase window**
(steady state), derived from the timestamped stdout of the JMH process:

- The wrapper pipes JMH's stdout through a timestamping loop (`date +%s.%N` prepended
  to every line). The transition from `# Warmup Iteration ...` lines to
  `Iteration ...` lines marks the start of the measurement phase; process exit marks
  its end.
- Power samples whose interval falls inside that window are summed; partial edge
  samples are dropped.

Reported per combination:

| Quantity | Definition | Unit |
|---|---|---|
| **Energy of the combination run** | `E = Σ P_i × Δt_i` over the measurement phase (Δt_i = each sample's own elapsed time) | **J** |
| Fast-cluster / slow-cluster energy | activity-based estimate (freq-weighted core-seconds share × E), labelled `_est` | J |
| Mean power during the phase | `P̄ = E / T` | W |
| **Energy per operation** | `E_op = E / ops = P̄ × t_op` (from the sibling JMH JSON) | **J/op** |
| Energy-delay product (optional) | `EDP = E_op × t_op` or `E × T` | J·s |
| Idle baseline | mean power over a ~5 s quiet capture just before the run | W |
| Idle-subtracted energy (secondary) | `(P̄ − P_idle) × T` | J |

`E_op` is the headline efficiency number: the real cost, in joules, of completing one
work unit with that configuration. The idle-subtracted variant is reported alongside,
because it credits faster runs with less idle-time overhead — the two can rank
configurations differently and that contrast is itself interesting.

The energy per op is computed as `P̄ × t_op` **in addition to** the direct window
integral: since warmup iterations execute the identical work, steady-state power is
the same in both phases, so this identity is robust to 500 ms sample/phase boundary
effects. Both whole-run joules (including warmup) and measurement-phase-only joules
are emitted, so the report can show either (documented, not silent).

Because the amount of *work* per measurement phase differs per run length, **always
also report the normalized `E_op` (J/op) next to any absolute joule figure**, and
state the per-run work size when comparing absolute joules.

---

## 3. Robustness and trustability

### Linkability: each combination's joules belong to that combination

The design guarantees the link, it does not have to be inferred:

1. **1 combination = 1 JMH invocation = 1 isolated run.** The orchestrator never runs
   two benchmarks at once; file naming ties the capture, the JMH JSON, and the
   timestamped stdout together
   (`<workload>.<strategy>.t<threads>.[jmh.json|powermetrics.plist|stdout.log]`).
2. **Capture window = run window.** Samples outside the start/stop timestamps are
   discarded; the measurement-phase window is cut from inside it.
3. **Idle baselines bracket every run** (~5 s before, sampled with the same tool). If
   the pre- and post-run baselines disagree beyond a tolerance (e.g. ±50 mW) the run
   is flagged — a contaminated capture is detected, not silently accepted.
4. **Every capture records per-core residency/frequency**, giving evidence that the
   benchmark actually executed (visible duty cycle on busy clusters) and a record of
   how execution was split across the two clusters for that threadCount.
5. A manifest CSV logs start/stop times, sample counts, phase windows, and the
   validation verdict for every run — the full audit trail.

### Trustability

- Same-device comparison is the intended use of these estimates; all runs share the
  same OS version, poll interval, power state (AC adapter), and happen in one
  collection session, so systematic bias largely cancels in *relative* comparisons —
  which is what the study reports.
- Repeatability is quantified, not assumed: the pilot (§5) requires the coefficient of
  variation of `P̄` and `E_op` across repeated same-combination runs to be small
  (target < 5%) before the full batch is trusted.
- Residual risks and mitigations: background system activity (quiet machine,
  bracketed baselines flag drift), thermal drift (fixed cooldowns; thermal sampler on;
  optionally reverse-ordered repeat pass), meter self-overhead (≈0.1–1% at 500 ms
  polling).

### Interpretation guardrails for the report

- Never compare absolute joules/watts across devices or add them to values from
  other papers: estimates, different measurement stacks.
- Both clusters drain power even when partially idle (leakage + housekeeping is part
  of the real cost of a configuration), which raw `E` includes and idle-subtracted
  energy partially removes — report both, don't hide either.
- On Apple Silicon, memory-heavy workloads can show elevated SoC power (memory-fabric
  refresh scales with traffic), so expect MatrixMultiplication to have a different
  J/op signature than Mandelbrot even at identical thread counts — a finding, not a
  bug.
- Absolute watt values are Apple estimates; where possible lead with relative
  statements ("configuration A used 1.7× the energy per op of B").

---

## 4. Automation plan

### 4.0 One-time setup

```bash
# Allow the meter (and only the meter's lifecycle) without a password prompt,
# enabling unattended runs. Remove with `sudo rm /etc/sudoers.d/powermetrics`
# after the study.
sudo tee /etc/sudoers.d/powermetrics >/dev/null <<'EOF'
giannifloriddia ALL=(ALL) NOPASSWD: /usr/bin/powermetrics
giannifloriddia ALL=(ALL) NOPASSWD: /usr/bin/pkill -TERM -x powermetrics
giannifloriddia ALL=(ALL) NOPASSWD: /usr/bin/pkill -KILL -x powermetrics
EOF
sudo chmod 440 /etc/sudoers.d/powermetrics
sudo visudo -c        # must validate before moving on
```

Phase 0 smoke test (locks the exact plist field names on this macOS build before the
parser is written):

```bash
sudo powermetrics --samplers cpu_power,thermal -i 500 -n 10
```

### 4.1 `power-harness/` (implemented)

```
power-harness/
├── run_power_benchmarks.sh      # orchestrator (the only thing you run by hand)
├── parse_powermetrics.py        # raw capture → per-combination samples + power-summary.csv
├── join_power_results.py        # power summary + JMH JSONs → power-results.csv
├── selftest.py                  # offline validation of parse+join math (no sudo needed)
└── README.md                    # setup, usage, validation protocol, troubleshooting
```

Raw outputs:

```
power-results/
└── raw/
    ├── manifest.csv
    ├── <workload>.<strategy>.t<threads>.powermetrics.plist
    ├── <workload>.<strategy>.t<threads>.jmh.json
    ├── <workload>.<strategy>.t<threads>.stdout.log      (timestamped)
    └── idle.<workload>.<strategy>.t<threads>.powermetrics.plist
```

### 4.2 Orchestrator logic

For each combination (single pass; no clamps, one run per combination):

1. Cooldown 15 s; capture ~5 s idle baseline (`sudo powermetrics ... -n 10`).
2. Start the meter in the background:

   ```bash
   sudo powermetrics --samplers cpu_power,thermal -i 500 -f plist \
        -o "$RAW/$name.powermetrics.plist" &
   sleep 1
   ```

3. Run exactly one combination, timestamping stdout for window marking
   (macOS `date` has no sub-second `%N`, so a single perl process stamps every
   line; the whole batch is wrapped in `caffeinate -i` so the machine never
   idles asleep mid-measurement):

   ```bash
   caffeinate -i java -jar target/benchmarks.jar "<Class>.<strategy>" \
        -p threadCount=$threads \
        -rf json -rff "$RAW/$name.jmh.json" \
        -f 2 -wi 3 -w 1s -i 5 -r 1s \
     2>&1 | perl -MTime::HiRes=time -ne 'printf "%.3f %s", time, $_' \
     > "$RAW/$name.stdout.log"
   ```

   Notes:
   - `sequential` runs without `-p threadCount` (no `ThreadPools` state).
   - `-f 2 -wi 3 -i 5` trims the annotation profile (`@Fork(5)`, 5+10 × 1 s) for the
     energy pass: energy averages converge over many 1-s samples of the same run;
     the pilot (§5) decides whether 2 forks suffice or the full profile is needed.
   - JMH's `-p threadCount=<n>` *replaces* the `@Param` list with this single value,
     so exactly one matrix cell runs per invocation; the harness' `THREADS`
     array must stay in sync with the `@Param` values (it validates against
     nothing).

4. Stop the meter gracefully (powermetrics flushes and exits on SIGTERM):

   ```bash
   sleep 1
   sudo pkill -TERM -x powermetrics
   ```

5. Append the run to `manifest.csv`; skip combinations whose raw files already exist
   (resume-ability).

### 4.3 Parser (`parse_powermetrics.py`)

- Reads the NUL-separated plists with `plistlib`; extracts per sample: wall-clock
  timestamp, per-cluster power (mW→W), CPU total, per-core residency/frequency,
  thermal-pressure events.
- Reads the `.stdout.log` to derive the whole-run window and the measurement-phase
  window; drops edge samples; sums `P_i × Δt` per rail.
- Emits per-sample CSV + per-combination summary row (E, E per rail, P̄, T, sample
  count, E_op, validation verdict: baseline drift, cluster activity observed).

### 4.4 Join step (`join_power_results.py`)

Merges per-combination power summary with the sibling JMH JSON (mean `t_op`, ops,
CI) and emits `power-results.csv`, one row per combination, ready for the existing
R / `analyze_jmh.py` / LaTeX pipeline. Suggested columns:

```
workload, strategy, threadCount,
t_op_ms, ops,                 # from JMH
T_meas_s,                     # measurement-phase width
P_mean_meas_w, P_sd_meas_w, P_idle_w,
E_java_total_j, E_meas_j,
E_fast_cluster_est_j, E_slow_cluster_est_j,   # activity-based estimates
act_share_slow_meas,          # core-seconds share on the small cores (evidence)
E_idle_sub_j,
E_per_op_mJ, perf_per_watt, edp,
cluster_energy_share_slow,    # est. fraction of energy from the slow cluster
anchor_offset_s, anchor_quality,
run_unix_start, run_unix_end, verdict
```

---

## 5. Verification & validation protocol (run BEFORE the full batch)

Each step is a go/no-go gate; do not start the full batch until all pass.

| # | Test | How | Pass criterion |
|---|---|---|---|
| V0 | Offline pipeline self-test | `python3 power-harness/selftest.py` (no sudo) | PASSES: synthetic capture with known ground truth reproduces P̄, E, E_fast/E_slow, J/op, perf/W, idle subtraction |
| V1 | Meter sane at idle | `sudo powermetrics --samplers cpu_power -i 500 -n 10` on a quiet machine | Plausible values (clusters in the tens–hundreds of mW, not 0, not maxed); exact field names recorded via `parse_powermetrics.py --inspect` |
| V2 | Meter responds to load | Capture idle → spawn N busy shells (`while :; do :; done &`); capture again; kill | Power ramps up with N and returns to baseline after kill; fast cluster ramps first at low N, slow cluster joins at high N |
| V3 | Window alignment | Pilot one combo with a quick profile (`-f 1 -wi 2 -r 3 -r 500ms`); plot per-sample power vs time with the measurement-phase window shaded | Power visibly elevated inside the window; back to baseline after; no samples misattributed |
| V4 | Repeatability | Run the same pilot combo 3× back-to-back | CoV of `P̄` and of `E_op` < 5% (else raise forks/iterations in the full profile) |
| V5 | End-to-end pipeline | 3 representative combos → orchestrator → parser → join → `power-results.csv` | Rows join correctly with JMH JSONs; `E_op ≈ P̄ × t_op` holds; units/scales sensible (e.g. 4 W × 10 s ≠ 0.4 J or 400 J) |
| V6 | Contamination detection | Deliberately start a background `yes > /dev/null` during one pilot capture, remove after | The bracketed-idle check flags the run (verdict != ok) — proves the guard works |
| V7 | Resume & robustness | Ctrl-C the orchestrator mid-batch once; rerun | Skips completed combos; no corrupted/orphan files; meter never left running (orchestrator trap kills it) |
| V8 | Methodology sanity | Compare 2 pilot configs expected to differ (e.g. sequential vs threadCount=24) | Faster-but-hotter or slower-but-cooler separation is visible in J/op — the measurement discriminates real effects |

V2 and V3 also produce a nice figure for the report: "raw power trace of one
combination run, with warmup/measurement/idle phases marked".

---

## 6. Combination matrix and schedule

| Dimension | Values | Count |
|---|---|---|
| Workload | MatrixMultiplication, PasswordHashing, Mandelbrot, JsonParsing | 4 |
| Strategy | sequential, staticPartitioning, dynamicChunking, workStealing | 4 |
| threadCount | 2, 5, 10, 12, 15, 20 (parallel strategies only) — aligned to the 5+10 layout: 5 = fast-cluster saturation, 6→12 hybrid, **15 = all cores**, 20 = oversubscription | 6 |

Runs: 4 sequential + 4×3×6 parallel = **76 runs, single pass**, normal scheduling.
With the trimmed profile (~13–15 × 1 s iterations per combo plus JVM/fork overhead
≈ 30–45 s benchmark) + ~20 s idle/cooldown/meter overhead per combo ≈ **1–1.5 h
unattended**. The full 5-fork/15-iteration annotation profile would give ~5–6 h; only
use it if V4 shows 2 forks are too noisy.

Optionally, a second pass in reverse order (another ~1 h) doubles as a thermal-drift
control and yields honest variability estimates for the report.

---

## 7. Implementation phases

| Phase | Deliverable | Effort |
|---|---|---|
| 0. Setup & smoke test | sudoers rule; live `cpu_power` capture inspected; plist field names frozen | 15 min |
| 1. Orchestrator | `run_power_benchmarks.sh` with timestamping, idle bracket, manifest, traps, resume | 1–2 h |
| 2. Parser + join | `parse_powermetrics.py`, `join_power_results.py` | 2–3 h |
| 3. Validation | Run V1–V8 of §5 on pilot data; decide final fork profile | 30–60 min |
| 4. Full collection | Single 76-combo batch (~1–1.5 h) | unattended |
| 5. Analysis integration | Extend R/Python analysis + report: J/op vs threadCount per strategy/workload, cluster energy share, EDP, energy-vs-speed Pareto plots | 1–2 h |

---

## 8. Risk register

| Risk | Mitigation |
|---|---|
| powermetrics output format differs from expectations on this OS build | Phase 0 / V1 runs the tool *before* the parser exists; plist format is the stable machine interface |
| Background system activity contaminates a capture | Bracketed idle baselines with drift tolerance (V6 proves detection); quiet-machine checklist |
| Thermal drift across a long batch | Cooldowns; optional reverse-order second pass; thermal samples retained |
| 2 forks too noisy for stable `P̄` | V4 gate; fall back to fuller JMH profile if needed |
| Sudoers rule too broad | Restricted to the single binary path; remove after the study (`sudo rm /etc/sudoers.d/powermetrics`) |
| Partial batch failure | Manifest + existing-file skip logic resumes from first missing combo; trap kills the meter on exit |
| Misinterpretation of absolutejoules in the report | Report emphasizes same-device relative comparisons and normalized J/op; guardrails section (§3) carried into report text |
