#!/usr/bin/env python3
"""
parse_jmh.py - Convert JMH result JSONs into report-ready CSVs.

Usage:
    python3 parse_jmh.py MatrixMultiplication.json PasswordHashing.json ...
    python3 parse_jmh.py results/            # every *.json in the folder
    python3 parse_jmh.py --outdir csv_out *.json

Outputs (per run):
    <outdir>/jmh_raw.csv      one row per (fork, iteration): times, power, energy/op
    <outdir>/jmh_summary.csv  one row per (workload, strategy, threads, ...) config:
                               time stats, speedup, efficiency, power, energy/op (J),
                               energy ratio vs sequential, bootstrap 95% CIs

Speedup / energy-ratio baselines are the `sequential` benchmark of the same
workload and problem size (across all input files).
Only the Python standard library is required.
"""

import argparse
import csv
import glob
import json
import os
import random
import statistics
import re
import sys

TIME_UNIT_TO_MS = {
    "ns": 1e-6, "us": 1e-3, "\u00b5s": 1e-3, "ms": 1.0, "s": 1000.0,
}

CORE_TOKENS = {
    "s": "s-core", "sc": "s-core", "score": "s-core", "super": "s-core",
    "s-core": "s-core", "supercore": "s-core", "p": "s-core", "pcore": "s-core",
    "e": "e-core", "ec": "e-core", "ecore": "e-core", "eff": "e-core",
    "e-core": "e-core", "efficiency": "e-core",
}

PARAM_KEYS = ["N", "size", "chunkSize", "threadCount", "threads",
              "core", "coreClass", "coreType"]


def unit_to_ms_factor(unit):
    if not unit:
        return 1.0
    prefix = unit.split("/")[0].strip()
    return TIME_UNIT_TO_MS.get(prefix, 1.0)


def core_class_from_filename(path):
    """Guess s-core/e-core test group from the file name, e.g. 'SCore.json'."""
    tokens = re.split(r"[^A-Za-z0-9]+", os.path.splitext(os.path.basename(path))[0].lower())
    for tok in tokens:
        if tok in CORE_TOKENS:
            return CORE_TOKENS[tok]
    return ""


def parse_benchmark_name(full):
    """com.x.uniform.matrixMultiplication.MatrixMultiplication.dynamicChunking
       -> (category, kernel, strategy).  Falls back gracefully."""
    parts = full.split(".")
    strategy = parts[-1] if len(parts) >= 2 else ""
    if len(parts) >= 5:
        category, kernel = parts[-4], parts[-3]
    else:
        category, kernel = "", ""
    return category, kernel, strategy


def flatten_params(params):
    return dict(params)


def bootstrap_ci(values, stat_fn, n_boot=2000, seed=17):
    """Percentile bootstrap 95% CI of any statistic (median, ratio, ...)."""
    if not values:
        return None, None
    rng = random.Random(seed)
    stats = []
    k = len(values)
    for _ in range(n_boot):
        sample = [values[rng.randrange(k)] for _ in range(k)]
        stats.append(stat_fn(sample))
    stats.sort()
    return stats[int(0.025 * n_boot)], stats[int(0.975 * n_boot)]


def safe_div(a, b):
    if a is None or b in (None, 0):
        return None
    return a / b


def load_records(paths):
    records = []
    for path in paths:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data = [data]
        file_core = core_class_from_filename(path)
        for rec in data:
            bench = rec.get("benchmark", "")
            category, kernel, strategy = parse_benchmark_name(bench)
            params = flatten_params(rec.get("params", {}))
            pm = rec.get("primaryMetric", {})
            unit = pm.get("scoreUnit", "ms/op")
            f_ms = unit_to_ms_factor(unit)
            sec = rec.get("secondaryMetrics", {}) or {}
            power = sec.get("energy.power", {})
            esamp = sec.get("energy.samples", {})

            time_raw = pm.get("rawData", [])
            power_raw = power.get("rawData", [])

            # per (fork, iteration) rows; the power list of a fork can be
            # shorter than the time list (missing samples) -> fill with fork mean
            per_iter = []
            for fi, fork_times in enumerate(time_raw):
                fork_powers = power_raw[fi] if fi < len(power_raw) else []
                fork_mean_p = statistics.mean(fork_powers) if fork_powers else None
                for ii, t in enumerate(fork_times):
                    p = fork_powers[ii] if ii < len(fork_powers) else fork_mean_p
                    per_iter.append({
                        "fork": fi + 1,
                        "iteration": ii + 1,
                        "time_ms": t * f_ms,
                        "power_W": p,
                        "energy_J": safe_div(t * f_ms, 1000.0) * p if p is not None else None,
                    })

            times_ms = [r["time_ms"] for r in per_iter]
            powers = [r["power_W"] for r in per_iter if r["power_W"] is not None]
            energies = [r["energy_J"] for r in per_iter if r["energy_J"] is not None]

            records.append({
                "source_file": os.path.basename(path),
                "file_core_class": file_core,
                "benchmark": bench,
                "category": category,
                "kernel": kernel,
                "strategy": strategy,
                "params": params,
                "threads": int(params.get("threadCount", params.get("threads", 1)) or 1),
                "time_unit": unit,
                "time_score_ms": pm.get("score", 0.0) * f_ms,
                "time_error_ms": pm.get("scoreError", None),
                "time_ci_ms": [c * f_ms for c in (pm.get("scoreConfidence") or [None, None])],
                "time_pct_ms": {k: v * f_ms for k, v in (pm.get("scorePercentiles") or {}).items()},
                "power_score_W": power.get("score", None),
                "power_error_W": power.get("scoreError", None),
                "power_ci_W": power.get("scoreConfidence", None),
                "energy_samples": esamp.get("score", None),
                "per_iter": per_iter,
                "times_ms": times_ms,
                "powers_W": powers,
                "energies_J": energies,
            })
    return records


def all_param_keys(records):
    keys = set()
    for r in records:
        keys.update(r["params"])
    return sorted(keys)


def baseline_for(records):
    """Map (category, kernel, N-ish key) -> sequential record."""
    baselines = {}
    for r in records:
        if r["strategy"] == "sequential":
            key = (r["category"], r["kernel"], r["params"].get("N") or r["params"].get("size") or "")
            baselines[key] = r
    return baselines


def write_raw_csv(records, path):
    param_keys = all_param_keys(records)
    cols = (["source_file", "file_core_class", "category", "kernel", "strategy",
             "benchmark"] + param_keys +
            ["fork", "iteration", "time_ms", "time_s", "power_W", "energy_J_per_op",
             "time_unit"])
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in records:
            base = {
                "source_file": r["source_file"],
                "file_core_class": r["file_core_class"],
                "category": r["category"],
                "kernel": r["kernel"],
                "strategy": r["strategy"],
                "benchmark": r["benchmark"],
                "time_unit": r["time_unit"],
            }
            base.update(r["params"])
            for row in r["per_iter"]:
                out = dict(base)
                out.update({
                    "fork": row["fork"],
                    "iteration": row["iteration"],
                    "time_ms": round(row["time_ms"], 4),
                    "time_s": round(row["time_ms"] / 1000.0, 6),
                    "power_W": round(row["power_W"], 4) if row["power_W"] is not None else "",
                    "energy_J_per_op": round(row["energy_J"], 5) if row["energy_J"] is not None else "",
                })
                w.writerow(out)


def write_summary_csv(records, path):
    baselines = baseline_for(records)
    param_keys = all_param_keys(records)
    cols = (["source_file", "file_core_class", "category", "kernel", "strategy",
             "benchmark"] + param_keys +
            ["threads", "forks", "iterations",
             "time_mean_ms", "time_ci95_low_ms", "time_ci95_high_ms",
             "time_median_ms", "time_min_ms", "time_max_ms", "time_p90_ms",
             "power_mean_W", "power_ci95_low_W", "power_ci95_high_W",
             "energy_per_op_mean_J", "energy_per_op_median_J",
             "energy_ci95_low_J", "energy_ci95_high_J",
             "speedup_mean", "speedup_median",
             "speedup_ci95_low", "speedup_ci95_high",
             "efficiency_median", "efficiency_ci95_low", "efficiency_ci95_high",
             "energy_ratio_vs_seq", "power_ratio_vs_seq",
             "energy_samples_mean"])

    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in records:
            base = {
                "source_file": r["source_file"],
                "file_core_class": r["file_core_class"],
                "category": r["category"],
                "kernel": r["kernel"],
                "strategy": r["strategy"],
                "benchmark": r["benchmark"],
                "threads": r["threads"],
                "forks": len({row["fork"] for row in r["per_iter"]}),
                "iterations": len(r["times_ms"]),
            }
            base.update(r["params"])
            base["threadCount"] = base.get("threadCount", "")

            times = r["times_ms"]
            energies = r["energies_J"]
            base["time_mean_ms"] = round(r["time_score_ms"], 4)
            base["time_ci95_low_ms"] = round(r["time_ci_ms"][0], 4) if r["time_ci_ms"][0] is not None else ""
            base["time_ci95_high_ms"] = round(r["time_ci_ms"][1], 4) if r["time_ci_ms"][1] is not None else ""
            base["time_median_ms"] = round(statistics.median(times), 4) if times else ""
            base["time_min_ms"] = round(min(times), 4) if times else ""
            base["time_max_ms"] = round(max(times), 4) if times else ""
            p90 = r["time_pct_ms"].get("90.0")
            base["time_p90_ms"] = round(p90, 4) if p90 is not None else ""

            base["power_mean_W"] = round(r["power_score_W"], 4) if r["power_score_W"] is not None else ""
            if r["power_ci_W"]:
                base["power_ci95_low_W"] = round(r["power_ci_W"][0], 4)
                base["power_ci95_high_W"] = round(r["power_ci_W"][1], 4)

            # energy per operation (J) = power (W) * time (s)
            e_mean = safe_div(r["time_score_ms"], 1000.0) * r["power_score_W"] if r["power_score_W"] is not None else None
            base["energy_per_op_mean_J"] = round(e_mean, 5) if e_mean is not None else ""
            if energies:
                e_med = statistics.median(energies)
                lo, hi = bootstrap_ci(energies, statistics.median)
                base["energy_per_op_median_J"] = round(e_med, 5)
                base["energy_ci95_low_J"] = round(lo, 5)
                base["energy_ci95_high_J"] = round(hi, 5)

            # speedup vs sequential of the same workload + size
            size_key = r["params"].get("N") or r["params"].get("size") or ""
            seq = baselines.get((r["category"], r["kernel"], size_key))
            if seq is not None and r["strategy"] != "sequential":
                base["speedup_mean"] = round(safe_div(seq["time_score_ms"], r["time_score_ms"]) or 0.0, 4)
                seq_med = statistics.median(seq["times_ms"])
                par_med = statistics.median(times) if times else None
                sp_med = safe_div(seq_med, par_med)
                base["speedup_median"] = round(sp_med, 4) if sp_med else ""

                def med_ratio(sample):
                    return statistics.median(seq["times_ms"]) / statistics.median(sample)
                lo, hi = bootstrap_ci(times, med_ratio)
                base["speedup_ci95_low"] = round(lo, 4) if lo else ""
                base["speedup_ci95_high"] = round(hi, 4) if hi else ""

                base["efficiency_median"] = round(safe_div(sp_med, r["threads"]), 4) if sp_med else ""
                base["efficiency_ci95_low"] = round(safe_div(lo, r["threads"]), 4) if lo else ""
                base["efficiency_ci95_high"] = round(safe_div(hi, r["threads"]), 4) if hi else ""

                if seq["energies_J"] and energies:
                    e_ratio = statistics.median(seq["energies_J"]) / statistics.median(energies)
                    base["energy_ratio_vs_seq"] = round(e_ratio, 4)
                if seq["power_score_W"] is not None and r["power_score_W"] is not None:
                    base["power_ratio_vs_seq"] = round(seq["power_score_W"] / r["power_score_W"], 4)

            base["energy_samples_mean"] = r["energy_samples"] if r["energy_samples"] is not None else ""
            w.writerow(base)


def main():
    ap = argparse.ArgumentParser(description="Parse JMH JSON results into CSVs.")
    ap.add_argument("inputs", nargs="+", help="JMH result .json files or folders")
    ap.add_argument("--outdir", default="csv_out", help="output folder (default: csv_out)")
    ap.add_argument("--seed", type=int, default=17, help="bootstrap RNG seed")
    args = ap.parse_args()

    paths = []
    for p in args.inputs:
        if os.path.isdir(p):
            paths += sorted(glob.glob(os.path.join(p, "*.json")))
        else:
            paths.append(p)

    records = load_records(paths)
    if not records:
        sys.exit("No JMH records found in the given inputs.")

    os.makedirs(args.outdir, exist_ok=True)
    raw_path = os.path.join(args.outdir, "jmh_raw.csv")
    sum_path = os.path.join(args.outdir, "jmh_summary.csv")
    write_raw_csv(records, raw_path)
    write_summary_csv(records, sum_path)

    print(f"Parsed {len(records)} configurations from {len(set(r['source_file'] for r in records))} file(s).")
    print(f"Wrote:\n  {raw_path}\n  {sum_path}")
    print("\nConfigurations:")
    for r in sorted(records, key=lambda r: (r["category"], r["kernel"], r["strategy"], r["threads"])):
        print(f"  {r['category']}/{r['kernel']:<18} {r['strategy']:<18} threads={r['threads']:<3} "
              f"time={r['time_score_ms']:9.2f} ms  power={r['power_score_W']:6.2f} W")
    seq = sum(1 for r in records if r["strategy"] == "sequential")
    print(f"  (sequential baselines found: {seq})")


if __name__ == "__main__":
    main()