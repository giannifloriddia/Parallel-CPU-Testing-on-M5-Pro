# Energy measurement — how it works

Energy is measured from *inside* the benchmark: `EnergyProfiler`
(`../../src/main/java/com/giannifloriddia/energy/EnergyProfiler.java`) is a JMH
profiler that runs `powermetrics` around every trial's measurement phase and
reports mean CPU power as the `energy.power` secondary metric — aligned with
each trial by construction, aggregated across iterations and forks by JMH
itself, exported in the result JSON like any metric.

On this M5 Pro, powermetrics reports **total CPU power only** (Apple's
model-based estimates, mW resolution, no per-cluster rails) — the reported
watts are whole-system CPU power during the trial, so keep the machine
otherwise quiet.

## One-time setup

```bash
# passwordless sudo for the meter (lets the forked JVMs start it)
sudo tee /etc/sudoers.d/powermetrics >/dev/null <<'EOF'
giannifloriddia ALL=(ALL) NOPASSWD: /usr/bin/powermetrics
EOF
sudo chmod 440 /etc/sudoers.d/powermetrics
sudo visudo -c   # must print "parsed OK"

mvn -DskipTests package
```

(EnergyProfiler only invokes `/usr/bin/powermetrics` via `sudo -n`; remove the rule
with `sudo rm /etc/sudoers.d/powermetrics` after the study.)

## Collect + convert

```bash
# collect — your usual command plus -prof (whole matrix in one run)
caffeinate -i java -jar target/benchmarks.jar \
    -prof com.giannifloriddia.energy.EnergyProfiler \
    "jsonParsing" "mandelbrot" "passwordHashing" "matrixMultiplication" \
    -rf json -rff power-results/energy-matrix.json

# convert into the analysis CSV
python3 power-harness/jmh_energy_to_csv.py power-results/energy-matrix.json
```

Output (`../../power-results/energy-results.csv`), one row per combination:

| column | meaning |
|---|---|
| `t_op_ms` | mean time per op (primary JMH result) |
| `power_w` | mean CPU power during measurement iterations (`energy.power`) |
| `E_per_op_mJ` | **energy per operation** = power × t_op (one op = one full workload execution → the joules of that combination run) |
| `perf_per_watt` | throughput per watt = (1/t_op)/power |
| `edp_j_s` | energy-delay product = E_per_op × t_op |

CSV columns feed the existing R / Python analysis unchanged. Only `verdict`
rows ≠ `ok` need attention (`no-energy-metric` = profiler missing from the run).

## Quick sanity checks (before trusting the full batch)

1. **Meter works**: run any single benchmark with `-prof ...EnergyProfiler
   -f 1 -wi 2 -i 3 -r 500ms` → iteration lines show `energy.power: <watts>`;
   plausible values: ~0.2–1 W idle-ish, single core busy ~2–8 W, all cores ~20 W+.
2. **Repeatability**: run the same combo twice with the intended full profile;
   `power_w` should be within ~5%.
3. **Sanity contrast**: compare sequential vs t20 — power should clearly
   separate (J/op may or may not); if every combination reports the same
   watts, something is wrong.
4. **Quiet machine**: sporadic outliers → check `sudo powermetrics
   --samplers tasks -i 500 -n 5` for background load, rerun affected combos.

## Notes / limitations (carry into the report)

- powermetrics values are Apple's estimates: valid for same-device relative
  comparisons (this study), not cross-device absolute claims.
- Trials run back-to-back (no cooldowns): small thermal carry-over between
  adjacent trials; forks × iterations average it out. Speed results were
  collected the same way, so the two datasets are consistent.
- Watts include the SoC's idle floor (no idle-subtracted variant — keep whole
  comparisons on `E_per_op`; it is fair because every combination pays the
  same floor only for the time it runs, which is part of its real cost).
- Warmup iterations are excluded by design (power is a rate).
- With `@Fork(N)` every fork re-measures; JMH aggregates.
