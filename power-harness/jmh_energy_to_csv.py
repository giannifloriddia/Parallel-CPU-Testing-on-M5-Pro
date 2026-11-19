#!/usr/bin/env python3
"""Convert JMH result JSONs (collected with -prof EnergyProfiler) into a CSV
with energy per operation and perf/watt.

The profiler puts mean CPU power (W) into the "energy.power" secondary metric
of every benchmark. Combined with the primary avgt score (t_op), this is:

    E_per_op = power * t_op        (W * s = J per operation; one "op" = one
                                    full workload execution, so this IS the
                                    joules of the combination run)
    perf_per_watt = (1/t_op) / power

Usage:
    python3 jmh_energy_to_csv.py results-energy.json [-o energy-results.csv]
    python3 jmh_energy_to_csv.py a.json b.json --out combined.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

FIELDS = ["workload", "strategy", "threadCount",
          "t_op_ms", "power_w", "power_err_w", "forks",
          "E_per_op_mJ", "perf_per_watt", "edp_j_s", "verdict"]

UNIT_TO_MS = {"ns": 1e-6, "us": 1e-3, "ms": 1.0, "s": 1e3, "min": 6e4}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("jmh_json", nargs="+", help="JMH result JSON file(s)")
    ap.add_argument("-o", "--out", default=None)
    args = ap.parse_args()

    out_path = Path(args.out) if args.out else \
        Path(__file__).resolve().parent.parent / "power-results" / "energy-results.csv"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    rows = []
    for path in args.jmh_json:
        data = json.loads(Path(path).read_text())
        for entry in data:
            bench = entry["benchmark"]                    # com...Class.strategy
            parts = bench.split(".")
            strategy = parts[-1]
            bench_class = parts[-2]
            params = entry.get("params", {})
            threads = params.get("threadCount", "")

            pm = entry["primaryMetric"]
            unit = pm.get("scoreUnit", "ms")
            t_op_ms = float(pm["score"]) * UNIT_TO_MS.get(unit, 1.0)

            sec = entry.get("secondaryMetrics") or {}
            energy = sec.get("energy.power")
            if energy is None:
                rows.append({"workload": bench_class, "strategy": strategy,
                             "threadCount": threads, "t_op_ms": f"{t_op_ms:.4f}",
                             "verdict": "no-energy-metric (was -prof EnergyProfiler used?)"})
                continue
            power_w = float(energy["score"])
            t_op_s = t_op_ms / 1000.0
            e_per_op_mj = power_w * t_op_s * 1000.0
            rows.append({
                "workload": bench_class,
                "strategy": strategy,
                "threadCount": threads,
                "t_op_ms": f"{t_op_ms:.4f}",
                "power_w": f"{power_w:.4f}",
                "power_err_w": f"{energy.get('scoreError', float('nan')):.4f}",
                "forks": entry.get("forks", ""),
                "E_per_op_mJ": f"{e_per_op_mj:.3f}",
                "perf_per_watt": f"{(1.0 / t_op_s) / power_w:.4f}" if power_w > 0 else "",
                "edp_j_s": f"{(power_w * t_op_s) * t_op_s:.6f}",
                "verdict": "ok" if e_per_op_mj > 0 else "check-power",
            })

    with open(out_path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    n_ok = sum(1 for r in rows if r.get("verdict") == "ok")
    print(f"{out_path}: {len(rows)} row(s), {n_ok} with energy")
    flagged = [r for r in rows if r.get("verdict") != "ok"]
    for r in flagged:
        print(f"  flagged: {r['workload']}.{r['strategy']} t={r['threadCount']}: {r['verdict']}")


if __name__ == "__main__":
    main()
