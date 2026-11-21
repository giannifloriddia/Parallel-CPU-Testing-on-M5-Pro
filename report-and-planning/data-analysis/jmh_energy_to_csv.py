#!/usr/bin/env python3
"""
Convert a JMH JSON result (with the EnergyProfiler's energy.power metric)
into two CSV files.

Usage:  python jmh_to_csv.py results.json [-o csv_out]

  raw_samples.csv  one row per fork/iteration: time_ms, power_W, energy_mJ
                   (keep this one for statistical tests and plots)
  summary.csv      one row per configuration: median time, std, mean power,
                   median energy, speedup and energy relative to `sequential`

energy_mJ = power_W * time_ms, computed per iteration.
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

TO_MS = {"s/op": 1e3, "ms/op": 1.0, "us/op": 1e-3, "ns/op": 1e-6}


def load(path):
    rows = []
    for b in json.loads(Path(path).read_text()):
        unit = b["primaryMetric"]["scoreUnit"]
        if unit not in TO_MS:
            print(f"[warn] skipping {b['benchmark']}: unit {unit}", file=sys.stderr)
            continue
        cls, _, method = b["benchmark"].rpartition(".")
        params = b.get("params") or {}
        threads = int(params.get("threadCount", 1))
        config = " ".join(f"{k}={v}" for k, v in params.items() if k != "threadCount")
        power = ((b.get("secondaryMetrics") or {}).get("energy.power") or {}).get("rawData")

        for f, times in enumerate(b["primaryMetric"]["rawData"]):
            p = power[f] if power and f < len(power) else None
            if p is not None and len(p) != len(times):
                print(f"[warn] {method} threads={threads} fork {f + 1}: "
                      f"{len(p)} power values for {len(times)} iterations; "
                      "energy left empty for this fork", file=sys.stderr)
                p = None
            for i, t in enumerate(times):
                t_ms = t * TO_MS[unit]
                w = p[i] if p else np.nan
                rows.append({"class": cls, "config": config, "method": method,
                             "threads": threads, "fork": f + 1, "iteration": i + 1,
                             "time_ms": t_ms, "power_W": w, "energy_mJ": w * t_ms})
    return pd.DataFrame(rows)


def summarize(raw, baseline):
    keys = ["class", "config", "method", "threads"]
    s = raw.groupby(keys, sort=False).agg(
        n=("time_ms", "size"),
        time_ms_median=("time_ms", "median"),
        time_ms_std=("time_ms", "std"),
        power_W_mean=("power_W", "mean"),
        energy_mJ_median=("energy_mJ", "median"),
        energy_mJ_std=("energy_mJ", "std"),
    ).reset_index()
    base = s.loc[s["method"] == baseline,
    ["class", "config", "time_ms_median", "energy_mJ_median"]]
    base = base.rename(columns={"time_ms_median": "_t", "energy_mJ_median": "_e"})
    s = s.merge(base, on=["class", "config"], how="left")
    s["speedup"] = s["_t"] / s["time_ms_median"]          # >1 = faster than baseline
    s["energy_vs_seq"] = s["energy_mJ_median"] / s["_e"]  # <1 = less energy than baseline
    return s.drop(columns=["_t", "_e"]).round(3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("json_file")
    ap.add_argument("-o", "--out", default="csv_out")
    ap.add_argument("--baseline", default="sequential")
    args = ap.parse_args()

    raw = load(args.json_file)
    if raw.empty:
        sys.exit("no usable benchmark data found")
    if raw["power_W"].isna().all():
        print("[warn] no power data found; energy columns will be empty", file=sys.stderr)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    #raw.to_csv(out / "raw_samples.csv", index=False)
    summarize(raw, args.baseline).to_csv(out / "summary.csv", index=False)
    print(f"wrote {out / 'raw_samples.csv'} and {out / 'summary.csv'}")


if __name__ == "__main__":
    main()