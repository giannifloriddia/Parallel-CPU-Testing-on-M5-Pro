#!/usr/bin/env python3
"""Join power summaries with JMH results into the final per-combination CSV.

Reads:
    power-results/power-summary.csv          (from parse_powermetrics.py)
    power-results/raw/<combo>.jmh.json       (from run_power_benchmarks.sh; one per combo)

Writes:
    power-results/power-results.csv

Derivation (all per combination):
    throughput      = 1 / t_op                       [op/s]   (JMH avgt score, ms)
    E_per_op        = P_mean_meas * t_op             [J/op]   <- headline efficiency number
    perf_per_watt   = throughput / P_mean_meas       [op/s/W]
    edp             = E_per_op * t_op                [J s / op^2] (lower = better balance)
    E_idle_sub      = (P_mean_meas - P_idle) * T_meas [J]     (run's energy above idle)

If a JMH score unit is not milliseconds (changed @OutputTimeUnit), pass --score-unit.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from pathlib import Path

FIELDS = [
    "combo", "workload", "strategy", "threadCount",
    "t_op_ms", "t_op_fork_sd_ms", "forks", "iterations_total",
    "n_meas_samples", "T_meas_s",
    "P_mean_meas_w", "P_sd_meas_w", "P_idle_w",
    "E_java_total_j", "E_meas_j",
    # per-cluster figures are ACTIVITY-BASED ESTIMATES on M5 Pro (no per-cluster
    # power rails reported by powermetrics on this hardware/OS)
    "E_fast_cluster_est_j", "E_slow_cluster_est_j",
    "act_share_slow_meas", "cluster_energy_share_slow",
    "n_cpus_fast", "n_cpus_slow",
    "E_idle_sub_j",
    "E_per_op_mJ", "E_per_op_idle_sub_mJ", "perf_per_watt", "edp_j_s",
    "verdict", "jmh_json",
]


def f(x, nd=4):
    try:
        v = float(x)
        return f"{v:.{nd}f}" if v == v else ""
    except (TypeError, ValueError):
        return ""


def jmh_metrics(path: Path, score_unit: str):
    data = json.loads(path.read_text())
    entry = data[0]  # each harness invocation runs exactly one benchmark cell
    bench_name = entry.get("benchmark", "?")
    pm = entry["primaryMetric"]
    score = float(pm["score"])            # avgt, per invocation
    unit_factor = {"ms": 1.0, "us": 1e-3, "s": 1e3, "ns": 1e-6}.get(score_unit)
    if unit_factor is None:
        sys.exit(f"unknown --score-unit '{score_unit}' (use ms|us|s|ns)")
    t_op_ms = score * unit_factor
    raw = pm.get("rawData") or []
    fork_means = [sum(fork) / len(fork) for fork in raw if fork]
    fork_sd = statistics.stdev(fork_means) * unit_factor if len(fork_means) > 1 else math.nan
    n_iters = sum(len(fork) for fork in raw)
    params = entry.get("params") or {}
    return {
        "bench_name": bench_name,
        "t_op_ms": t_op_ms,
        "fork_sd_ms": fork_sd,
        "forks": len(fork_means),
        "n_iters": n_iters,
        "threadCount": params.get("threadCount", ""),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw-dir", default=None)
    ap.add_argument("--score-unit", default="ms", choices=["ms", "us", "s", "ns"],
                    help="unit of the JMH primaryMetric score (project default: ms)")
    args = ap.parse_args()

    default_root = Path(__file__).resolve().parent.parent / "power-results"
    raw_dir = Path(args.raw_dir) if args.raw_dir else default_root / "raw"
    results_root = raw_dir.parent
    summary_csv = results_root / "power-summary.csv"
    out_csv = results_root / "power-results.csv"

    if not summary_csv.exists():
        sys.exit(f"ERROR: {summary_csv} missing — run parse_powermetrics.py first.")
    with open(summary_csv) as fh:
        rows = list(csv.DictReader(fh))
    # keep only the latest summary row per combo (re-parses overwrite older ones)
    latest = {}
    for r in rows:
        latest[r["name"]] = r

    out_rows = []
    for name, s in sorted(latest.items()):
        jmh_path = raw_dir / f"{name}.jmh.json"
        row = dict.fromkeys(FIELDS, "")
        row.update({
            "combo": name,
            "workload": s.get("workload", ""),
            "strategy": s.get("strategy", ""),
            "threadCount": s.get("threadCount", ""),
            "n_meas_samples": s.get("n_meas_samples", ""),
            "T_meas_s": s.get("T_meas_s", ""),
            "P_mean_meas_w": s.get("P_mean_meas_w", ""),
            "P_sd_meas_w": s.get("P_sd_meas_w", ""),
            "E_java_total_j": s.get("E_java_total_j", ""),
            "E_meas_j": s.get("E_meas_j", ""),
            "E_fast_cluster_est_j": s.get("E_fast_cluster_est_j", ""),
            "E_slow_cluster_est_j": s.get("E_slow_cluster_est_j", ""),
            "act_share_slow_meas": s.get("act_share_slow_meas", ""),
            "n_cpus_fast": s.get("n_cpus_fast", ""),
            "n_cpus_slow": s.get("n_cpus_slow", ""),
            "verdict": s.get("verdict", ""),
        })
        if not jmh_path.exists():
            row["verdict"] = "missing-jmh-json"
            out_rows.append(row)
            continue
        try:
            m = jmh_metrics(jmh_path, args.score_unit)
        except Exception as exc:
            row["verdict"] = f"jmh-parse-error({exc})"
            out_rows.append(row)
            continue

        row.update({
            "jmh_json": jmh_path.name,
            "threadCount": row["threadCount"] or m["threadCount"],
            "t_op_ms": f(m["t_op_ms"], 4),
            "t_op_fork_sd_ms": f(m["fork_sd_ms"], 4),
            "forks": m["forks"],
            "iterations_total": m["n_iters"],
        })

        try:
            p_mean = float(s["P_mean_meas_w"])
            t_op_s = m["t_op_ms"] / 1000.0
            idle_w = float(s["P_idle_before_w"]) if s.get("P_idle_before_w") else math.nan
            if s.get("P_idle_after_w"):
                idle_a = float(s["P_idle_after_w"])
                idle_w = (idle_w + idle_a) / 2 if idle_w == idle_w else idle_a
            row["P_idle_w"] = f(idle_w, 4)
            e_fast = float(s["E_fast_cluster_est_j"]) if s.get("E_fast_cluster_est_j") else math.nan
            e_slow = float(s["E_slow_cluster_est_j"]) if s.get("E_slow_cluster_est_j") else math.nan
            denom = (e_fast if e_fast == e_fast else 0.0) + (e_slow if e_slow == e_slow else 0.0)
            row["cluster_energy_share_slow"] = f(e_slow / denom, 3) if denom > 0 else ""
            row["E_idle_sub_j"] = s.get("E_idle_sub_j", "")

            e_op_j = p_mean * t_op_s                    # W * s = J per op
            row["E_per_op_mJ"] = f(e_op_j * 1000.0, 3)
            row["perf_per_watt"] = f((1.0 / t_op_s) / p_mean, 3)
            row["edp_j_s"] = f(e_op_j * t_op_s, 6)
            if idle_w == idle_w and not math.isnan(idle_w):
                p_net = max(p_mean - idle_w, 0.0)
                row["E_per_op_idle_sub_mJ"] = f(p_net * t_op_s * 1000.0, 3)
        except (KeyError, ValueError, ZeroDivisionError):
            pass  # columns stay empty; verdict carries the reason

        out_rows.append(row)

    with open(out_csv, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(out_rows)

    n_ok = sum(1 for r in out_rows if r["verdict"] == "ok")
    flagged = [r["combo"] for r in out_rows if r["verdict"] not in ("ok", "") and r["verdict"] != "ok"]
    print(f"power-results.csv: {len(out_rows)} combination(s), {n_ok} ok")
    if flagged:
        print("flagged rows (inspect before analysis):")
        for c in sorted(set(flagged)):
            print(f"  - {c}")


if __name__ == "__main__":
    main()
