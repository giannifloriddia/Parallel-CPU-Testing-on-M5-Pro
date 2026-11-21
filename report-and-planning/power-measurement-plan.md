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

Power is sampled; energy is the integral of power over time. `powermetrics`
reports average CPU power (mW) over each sampling interval (250 ms at collection
time). Since 1 W × 1 s = 1 J:

```
E  = P̄ × T        [J] mean power × duration
E_op = P̄ × t_op   [J/op]  energy per workload execution
```

The `EnergyProfiler` runs its powermetrics capture **only during measurement
iterations** (JMH tells it trial phases natively): it starts the meter at the
first measurement iteration of a trial, reports the mean power of the samples
that arrived during each measurement iteration, and stops the meter at the
last one (shutdown-hook backstop). Warmup iterations are excluded — power is
a rate, so steady-state power transfers to every measured phase.

Per-iteration values are aggregated by JMH itself (over iterations and forks)
into the `energy.power` secondary metric — see the iteration lines during a
run: `energy.power: 11.760 W`.

Reported per combination:

| Quantity | Definition | Unit |
|---|---|---|
| **Energy per operation** | `E_op = P̄ × t_op` (P̄ = profiler's `energy.power`, t_op = primary JMH result) | **J/op** |
| **Mean power during measurement** | `P̄` (warmup excluded; one "op" = one full workload execution, so `E_op` is the joules of that combination run) | W |
| Energy-delay product | `EDP = E_op × t_op` | J·s |
| Idle baseline / idle-subtracted energy | *retired-path concepts* (see §4): watts here include the SoC's idle floor, which is part of the real cost of the time a configuration takes | — |

`E_op` is the headline efficiency number: the real cost, in joules, of completing one
work unit with that configuration. Since watts include the idle floor, a slower
configuration is honestly charged for the extra time it keeps the chip powered —
a fair, consistent accounting across the whole matrix.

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

1. **The profiler is aligned by JMH itself.** It starts powermetrics on the first
   measurement iteration and reports samples collected between measurement
   iterations only — the measurement window comes from JMH's own iteration
   driver, not from external timestamp reconstruction.
2. **Aggregation is JMH-native.** Per-iteration power values become the
   `energy.power` secondary metric, aggregated over iterations and forks, and
   exported in the result JSON next to the primary timing result — same file,
   same trial, same trial alignment.
3. **Warmups never contaminate.** The meter runs only while measurement
   iterations execute (power is a rate, so steady-state power transfers to
   all measured phases).

### Trustability

- Same-device comparison is the intended use of these estimates; all runs share the
  same OS version, poll interval, power state (AC adapter), and happen in one
  collection session, so systematic bias largely cancels in *relative* comparisons —
  which is what the study reports.
- Repeatability is quantified, not assumed: the pilot (§5) requires the coefficient of
  variation of `P̄` and `E_op` across repeated same-combination runs to be small
  (target < 5%) before the full batch is trusted.
- Residual risks and mitigations: background system activity (quiet machine; §5 V5
  demonstrates why), thermal/power carry-over between back-to-back trials (forks ×
  iterations average it; optionally a reversed-order second full run), meter
  self-overhead at 250 ms polling (contained, the meter's own CPU use is included
  in whole-system power by construction — same for every combination).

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

Two collection paths, same measurement principle (powermetrics samples
system-wide CPU power while the target combination runs isolated):

### Simplified (primary for this project): in-process JMH profiler

`EnergyProfiler` (custom `InternalProfiler`, in
`src/main/java/com/giannifloriddia/energy/`) starts `powermetrics` on the
first measurement iteration of every trial, parses samples as they arrive
(powermetrics writes one XML plist per sample), reports mean CPU power as the
`energy.power` secondary metric, and stops the meter at the trial's last
measurement iteration (shutdown-hook backstop). JMH aligns measurement to
trials by construction, aggregates over iterations and forks like any
secondary metric, and exports it in the result JSON.

Collection is then a single familiar invocation:

```bash
caffeinate -i java -jar target/benchmarks.jar \
    -prof com.giannifloriddia.energy.EnergyProfiler \
    "jsonParsing" "mandelbrot" "passwordHashing" "matrixMultiplication" \
    -rf json -rff power-results/energy-matrix.json
python3 power-harness/jmh_energy_to_csv.py power-results/energy-matrix.json
```

- Warmup excluded (power is a rate, measured only during measurement
  iterations).
- Trade-off vs the audit-grade path: no per-combination cooldowns or idle
  baselines (trials run back-to-back; small thermal carry-over), and no
  per-sample audit trail. For this study the simplicity wins.

### Audit-grade pipeline (retired)

#### 4.0 One-time setup

```bash
# Allow the meter without a password prompt (the profiler forks invoke it via
# `sudo -n`). Remove with `sudo rm /etc/sudoers.d/powermetrics` after the study.
sudo tee /etc/sudoers.d/powermetrics >/dev/null <<'EOF'
giannifloriddia ALL=(ALL) NOPASSWD: /usr/bin/powermetrics
EOF
sudo chmod 440 /etc/sudoers.d/powermetrics
sudo visudo -c        # must validate before moving on
```

The only remaining harness files:

```
power-harness/
├── jmh_energy_to_csv.py          # JMH JSON (with energy.power) → energy-results.csv
└── README.md                     # setup, usage, sanity checks, limitations
src/main/java/com/giannifloriddia/energy/EnergyProfiler.java
```

> History note: an earlier orchestrator-per-combination pipeline
> (idle baselines, cooldowns, per-sample audit CSVs, verdict flags) existed and
> was validated end-to-end, but was retired in favour of the in-process
> profiler for simplicity. Its methodology (idle-subtracted energy, bracketed
> baselines, per-cluster activity estimates) remains described above in §2–§3
> if a stricter replication is ever needed.

---

## 5. Verification & validation protocol (run BEFORE the full batch)

Each step is a go/no-go gate; do not start the full batch until all pass.
Concrete commands in `data-analysis/README.md` ("Quick sanity checks").

| # | Test | How | Pass criterion |
|---|---|---|---|
| V1 | Meter works | any single benchmark with `-prof ...EnergyProfiler -f 1 -wi 2 -i 3 -r 500ms` | iteration lines show `energy.power` with plausible watts (single core busy ~2–8 W, not 0, not maxed) |
| V2 | Meter responds to load | compare a sequential pilot vs `threadCount=20` of the same workload | power clearly separates between the two configurations |
| V3 | Repeatability | same pilot combo twice with the intended full profile | CoV of `power_w` and `E_per_op` < 5% (else raise forks/iterations) |
| V4 | End-to-end pipeline | pilot 3 combos → profiler → `jmh_energy_to_csv.py` | CSV rows join with the JMH JSONs; `E_per_op = power × t_op` holds; units/scales sensible |
| V5 | Contamination awareness | run one pilot with a background `yes > /dev/null` during it | that combo's `power_w` / J-per-op visibly inflate — the reason the report must state a quiet-machine requirement |

V1/V2 pilots also make a good report figure: per-iteration power printed
alongside per-iteration time for representative configurations.

---
---

## 6. Combination matrix and schedule

| Dimension | Values | Count |
|---|---|---|
| Workload | MatrixMultiplication, PasswordHashing, Mandelbrot, JsonParsing | 4 |
| Strategy | sequential, staticPartitioning, dynamicChunking, workStealing | 4 |
| threadCount | 2, 5, 10, 12, 15, 20 (parallel strategies only) — aligned to the 5+10 layout: 5 = fast-cluster saturation, 6→12 hybrid, **15 = all cores**, 20 = oversubscription | 6 |

Runs: 4 sequential + 4×3×6 parallel = **76 trials, single invocation** of the
usual JMH command with `-prof ...EnergyProfiler`. With the trimmed profile
(~10–15 × 1 s iterations per trial plus JVM/fork setup overhead ≈ 30–45 s per
trial) the whole matrix takes **~1–1.5 h unattended**; the full 5-fork/15-iteration
annotation profile would give ~5–6 h (use only if V3 shows 2 forks are too noisy).

Optionally, a second full run in reverse order doubles as a thermal-drift
control and yields honest variability estimates for the report.

---

## 7. Implementation status

| Phase | Deliverable | Status |
|---|---|---|
| 1. Profiler | `EnergyProfiler` (in-process powermetrics, `energy.power` secondary metric) | **done, smoke-tested on this machine** |
| 2. Converter | `jmh_energy_to_csv.py` → `energy-results.csv` (J/op, perf/W, EDP) | **done** |
| 3. Validation | V1–V5 pilots of §5; decide final fork profile | to do (~30 min) |
| 4. Full collection | single `-prof` invocation over the matrix (~1–1.5 h) | to do |
| 5. Analysis integration | Extend R/Python analysis + report: J/op vs threadCount per strategy/workload, EDP, energy-vs-speed Pareto plots | to do |

---

## 8. Risk register

| Risk | Mitigation |
|---|---|
| Background system activity contaminates a trial | Quiet-machine checklist (§5 V5 demonstrates the effect); rerun affected trials |
| Thermal/power carry-over between back-to-back trials | Forks × iterations average it; optional reversed-order second run; same property as the speed measurements |
| 2 forks too noisy for stable `power` | V3 gate; fall back to fuller JMH profile if needed |
| Sudoers rule too broad | Restricted to the single binary path; remove after the study (`sudo rm /etc/sudoers.d/powermetrics`) |
| Meter left running after an aborted run | Profiler stops the meter at trial end + JVM shutdown hook; check with `ps aux \| grep powermetrics`, kill with `sudo pkill -TERM -x powermetrics` |
| Misinterpretation of absolutejoules in the report | Report emphasizes same-device relative comparisons and normalized J/op; guardrails section (§3) carried into report text |
