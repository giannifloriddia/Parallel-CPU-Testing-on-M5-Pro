#!/usr/bin/env python3
"""
make_figures.py - Generate report figures from parse_jmh.py CSVs.

Focused on the two research questions:
  RQ1  Do static partitioning, dynamic chunking and work-stealing scale
       differently beyond the 5 super cores?  -> scalability + energy figures
  RQ2  Does a heterogeneity-aware Amdahl model (using measured s/e core
       speed ratio r) predict speedups better than the homogeneous model?
       -> model-fit figure + RMSE table (written to model_fit_rmse.csv)

Usage:
    python3 make_figures.py --summary csv_out/jmh_summary.csv \
                             --raw csv_out/jmh_raw.csv \
                             --outdir figs \
                             [--s-cores-json results-s-cores.json] \
                             [--e-cores-json results-e-cores.json] \
                             [--super-cores 5] [--e-cores 10] [--r 0.6]

Outputs (PNG 300dpi + PDF, vector, for LaTeX):
    scal_<kernel>.png/pdf      speedup vs threads, 3 strategies, CI bands,
                               homogeneous vs heterogeneous ideal curves
    energy_<kernel>.png/pdf    energy/op (J) vs threads + sequential baseline
    model_fit.<png/pdf>         grid (2 cols) of panels: measured best speedup
                               vs both models; RMSE per model printed + CSV
    dist_<kernel>.png/pdf      raw time distributions per strategy at the
                               highest common thread count (spread evidence)

The e-core effectiveness r (fraction of an s/super core's speed, < 1) is
auto-detected from the two calibration JMH JSONs, results-s-cores.json and
results-e-cores.json, when present next to this script or passed explicitly:
records are paired by (benchmark, params) and r = t_s / t_e (avgt mode).
Fallbacks: summary rows flagged s-core / e-core in the CSV, then --r.
Requires: matplotlib only.
"""

import argparse
import csv
import json
import math
import os
import statistics
import sys
from collections import defaultdict

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
except ImportError:
    sys.exit("matplotlib is required: pip install matplotlib")

STRATEGIES = ["staticPartitioning", "dynamicChunking", "workStealing"]
STRATEGY_LABEL = {"staticPartitioning": "static", "dynamicChunking": "dynamic",
                  "workStealing": "work-stealing"}
STRATEGY_STYLE = {
    "staticPartitioning": dict(color="#1f77b4", marker="o"),
    "dynamicChunking": dict(color="#ff7f0e", marker="s"),
    "workStealing": dict(color="#2ca02c", marker="^"),
}

KERNEL_LABEL = {
    "matrixMultiplication": "Matrix multiplication",
    "passwordHashing": "Password hashing",
    "mandelbrot": "Mandelbrot",
    "jsonParsing": "JSON parsing",
}


def to_float(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def pretty_kernel(k):
    return KERNEL_LABEL.get(k, k)


def load_summary(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_raw(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def param_key(row, skip=()):
    keys = {"N", "size", "chunkSize", "threadCount", "threads", "core",
            "coreClass", "coreType", "iterations", "length", "hashCount",
            "inputSize", "workSize"}
    parts = []
    for k, v in row.items():
        if k in keys and k not in skip and v not in (None, ""):
            parts.append(f"{k}={v}")
    return "|".join(sorted(parts))


# ---------------------------------------------------------------- utilities

def group_configs(rows):
    """Group summary rows per workload configuration (kernel + problem size)."""
    groups = defaultdict(list)
    for r in rows:
        if r["strategy"] == "sequential":
            continue
        key = (r["category"], r["kernel"], param_key(r, skip=("threadCount", "threads")))
        groups[key].append(r)
    return groups


TIME_UNIT_TO_MS = {
    "ns": 1e-6, "us": 1e-3, "µs": 1e-3, "ms": 1.0, "s": 1000.0,
}


def detect_r(rows, verbose=True):
    """Auto-detect e-core effectiveness r from s-core vs e-core flagged CSV rows.

    r is the fraction of an s/super core's speed that one e-core delivers,
    so for time-based metrics r = t_s / t_e (< 1 when e-cores are slower).
    """
    buckets = defaultdict(dict)
    for r in rows:
        cc = r.get("file_core_class", "")
        if cc not in ("s-core", "e-core"):
            continue
        key = (r["benchmark"], param_key(r, skip=("threadCount", "threads")))
        t = to_float(r.get("time_median_ms")) or to_float(r.get("time_mean_ms"))
        if t:
            buckets[key][cc] = t
    ratios = []
    for key, pair in buckets.items():
        if "s-core" in pair and "e-core" in pair and pair["e-core"] > 0:
            ratios.append(pair["s-core"] / pair["e-core"])
    if not ratios:
        if verbose:
            print("[r] No paired s-core/e-core records found in summary CSV.")
        return None
    r_est = statistics.median(ratios)
    if verbose:
        print(f"[r] e-core effectiveness r = {r_est:.3f} (t_s/t_e) "
              f"from {len(ratios)} paired calibration configs in the summary CSV.")
    return r_est


def _load_jmh_records(path):
    """Load a JMH result JSON (list or single object) into {pair_key: record}."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        data = [data]
    recs = {}
    for rec in data:
        key = (rec.get("benchmark", ""),
               json.dumps(rec.get("params", {}), sort_keys=True))
        recs[key] = rec
    return recs


def _jmh_cost(rec):
    """Cost of one record: median of rawData if present else score.

    For lower-is-better modes the value is converted to ms; for thrpt mode
    (higher is better) the raw throughput score is returned unchanged.
    """
    pm = rec.get("primaryMetric", {})
    raw = [v for fork in pm.get("rawData", []) or [] for v in fork]
    val = statistics.median(raw) if raw else pm.get("score")
    if val is None:
        return None
    if rec.get("mode", "avgt") != "thrpt":
        unit = pm.get("scoreUnit", "ms/op").split("/")[0].strip()
        val *= TIME_UNIT_TO_MS.get(unit, 1.0)
    return val


def detect_r_from_json(s_path, e_path, verbose=True):
    """Estimate e-core effectiveness r from the two calibration JMH JSONs.

    Pairs records by (benchmark, params) across the s-core and e-core files.
    Time-based modes: r = t_s / t_e.  Throughput mode: r = thrpt_e / thrpt_s.
    Returns the median pair ratio, or None if nothing pairs up.
    """
    s_recs = _load_jmh_records(s_path)
    e_recs = _load_jmh_records(e_path)
    ratios = []
    for key in sorted(set(s_recs) & set(e_recs)):
        s_val = _jmh_cost(s_recs[key])
        e_val = _jmh_cost(e_recs[key])
        if not s_val or not e_val or s_val <= 0 or e_val <= 0:
            continue
        s_thrpt = s_recs[key].get("mode", "avgt") == "thrpt"
        e_thrpt = e_recs[key].get("mode", "avgt") == "thrpt"
        if s_thrpt and e_thrpt:
            ratio = e_val / s_val
        else:
            ratio = s_val / e_val
        ratios.append(ratio)
        if verbose:
            print(f"  [calib] {key[0]} params={key[1]}: "
                  f"s-core={s_val:.3g} e-core={e_val:.3g} -> r={ratio:.3f}")
    if not ratios:
        if verbose:
            print("[r] No matching (benchmark, params) records between "
                  f"{os.path.basename(s_path)} and {os.path.basename(e_path)}.")
        return None
    r_est = statistics.median(ratios)
    if verbose:
        print(f"[r] e-core effectiveness r = {r_est:.3f} from {len(ratios)} paired "
              f"calibration record(s): {os.path.basename(s_path)} vs "
              f"{os.path.basename(e_path)}")
    return r_est


def ideal_hom(T, total):
    return min(T, total)


def ideal_het(T, sc, ec, r):
    t_super = min(T, sc)
    t_eff = max(0.0, min(T, sc + ec) - sc)
    return t_super + r * t_eff


def setup_style():
    plt.rcParams.update({
        "font.size": 8,
        "axes.titlesize": 8.5,
        "axes.labelsize": 8,
        "legend.fontsize": 7,
        "xtick.labelsize": 7.5,
        "ytick.labelsize": 7.5,
        "axes.linewidth": 0.6,
        "lines.linewidth": 1.2,
        "lines.markersize": 3.5,
        "figure.dpi": 120,
        "savefig.dpi": 300,
        "axes.spines.top": False,
        "axes.spines.right": False,
    })


def save(fig, outdir, name):
    for ext in ("png", "pdf"):
        fig.savefig(os.path.join(outdir, f"{name}.{ext}"), bbox_inches="tight")
    plt.close(fig)
    print(f"  wrote {name}.png / {name}.pdf")


# ------------------------------------------------------------------- RQ1

def fig_scalability(rows, outdir, super_cores, e_cores, r):
    for (category, kernel, size), cfgs in sorted(group_configs(rows).items()):
        fig, ax = plt.subplots(figsize=(3.35, 2.5))
        threads_all = sorted({to_float(c["threads"]) for c in cfgs})
        total = super_cores + e_cores

        xs = list(range(1, int(max(threads_all)) + 1))
        ax.plot(xs, [ideal_hom(t, total) for t in xs], "k--", lw=0.9,
                label="ideal (homogeneous)", zorder=1)
        if r is not None:
            ys = [ideal_het(t, super_cores, e_cores, r) for t in xs]
            ax.plot(xs, ys, "k:", lw=1.1,
                    label=f"ideal (heterogeneous, r={r:.2f})", zorder=1)

        for strat in STRATEGIES:
            pts = sorted(
                [(to_float(c["threads"]), c) for c in cfgs if c["strategy"] == strat
                 and to_float(c.get("speedup_median"))],
                key=lambda p: p[0])
            if not pts:
                continue
            x = [p[0] for p in pts]
            y = [to_float(p[1]["speedup_median"]) for p in pts]
            lo = [to_float(p[1].get("speedup_ci95_low")) or v for p, v in zip(pts, y)]
            hi = [to_float(p[1].get("speedup_ci95_high")) or v for p, v in zip(pts, y)]
            st = STRATEGY_STYLE[strat]
            ax.fill_between(x, lo, hi, color=st["color"], alpha=0.15, lw=0)
            ax.plot(x, y, color=st["color"], marker=st["marker"],
                    label=STRATEGY_LABEL[strat], zorder=3)

        ax.axvline(super_cores, color="0.5", lw=0.7, ls="-.", zorder=0)
        ax.text(super_cores, ax.get_ylim()[1] * 0.02, f" {super_cores} super cores",
                fontsize=6, color="0.35", va="bottom")
        ax.set_xlabel("threads")
        ax.set_ylabel("speedup (median, 95% CI)")
        ax.set_title(f"{pretty_kernel(kernel)} ({category})")
        ax.set_xticks([t for t in range(0, int(max(threads_all)) + 1, 2) if t > 0] or threads_all)
        ax.legend(frameon=False, loc="upper left", handlelength=1.6)
        ax.grid(True, lw=0.3, alpha=0.3)
        save(fig, outdir, f"scal_{kernel}")


def fig_energy(rows, outdir):
    for (category, kernel, size), cfgs in sorted(group_configs(rows).items()):
        seq = None
        for row in rows:
            if row["kernel"] == kernel and row["strategy"] == "sequential":
                e = to_float(row.get("energy_per_op_median_J"))
                if e:
                    seq = e
        fig, ax = plt.subplots(figsize=(3.35, 2.5))
        any_plotted = False
        for strat in STRATEGIES:
            pts = sorted(
                [(to_float(c["threads"]), c) for c in cfgs if c["strategy"] == strat
                 and to_float(c.get("energy_per_op_median_J"))],
                key=lambda p: p[0])
            if not pts:
                continue
            any_plotted = True
            x = [p[0] for p in pts]
            y = [to_float(p[1]["energy_per_op_median_J"]) for p in pts]
            lo = [to_float(p[1].get("energy_ci95_low_J")) or v for p, v in zip(pts, y)]
            hi = [to_float(p[1].get("energy_ci95_high_J")) or v for p, v in zip(pts, y)]
            st = STRATEGY_STYLE[strat]
            ax.fill_between(x, lo, hi, color=st["color"], alpha=0.15, lw=0)
            ax.plot(x, y, color=st["color"], marker=st["marker"],
                    label=STRATEGY_LABEL[strat])
        if not any_plotted:
            plt.close(fig)
            continue
        if seq:
            ax.axhline(seq, color="0.3", lw=0.9, ls="--",
                       label=f"sequential ({seq:.1f} J/op)")
        ax.set_xlabel("threads")
        ax.set_ylabel("energy per operation (J)")
        ax.set_title(f"{pretty_kernel(kernel)} ({category})")
        ax.legend(frameon=False, loc="upper right", handlelength=1.6)
        ax.grid(True, lw=0.3, alpha=0.3)
        save(fig, outdir, f"energy_{kernel}")


# ------------------------------------------------------------------- RQ2

def best_measured(group_rows):
    """Median speedup of the best strategy at each thread count."""
    per_t = defaultdict(list)
    for c in group_rows:
        s = to_float(c.get("speedup_median"))
        if s:
            per_t[to_float(c["threads"])].append(s)
    return sorted((t, max(v)) for t, v in per_t.items())


def fig_model_fit(rows, outdir, super_cores, e_cores, r, rmse_out):
    groups = sorted(group_configs(rows).items())
    if not groups:
        return
    n = len(groups)
    ncols = 2
    nrows = max(1, math.ceil(n / ncols))
    fig, axes = plt.subplots(nrows, ncols, figsize=(7.0, 2.6 * nrows),
                             squeeze=False)
    total = super_cores + e_cores
    rmse_rows = []
    for idx, ((category, kernel, size), cfgs) in enumerate(groups):
        ax = axes[idx // ncols][idx % ncols]
        meas = best_measured(cfgs)
        if not meas:
            ax.set_visible(False)
            continue
        x = [t for t, _ in meas]
        y = [s for _, s in meas]
        max_t = int(max(x))
        xs = list(range(1, max_t + 1))
        ax.plot(xs, [ideal_hom(t, total) for t in xs], "k--", lw=0.9,
                label="homogeneous model")
        hom = [ideal_hom(t, total) for t in x]
        rmse_hom = math.sqrt(sum((m - p) ** 2 for m, p in zip(y, hom)) / len(y))
        rmse_row = {"category": category, "kernel": kernel,
                    "RMSE_homogeneous": round(rmse_hom, 3), "RMSE_heterogeneous": ""}
        if r is not None:
            ax.plot(xs, [ideal_het(t, super_cores, e_cores, r) for t in xs],
                    "k:", lw=1.1, label=f"heterogeneous model (r={r:.2f})")
            het = [ideal_het(t, super_cores, e_cores, r) for t in x]
            rmse_het = math.sqrt(sum((m - p) ** 2 for m, p in zip(y, het)) / len(y))
            rmse_row["RMSE_heterogeneous"] = round(rmse_het, 3)
        ax.plot(x, y, color="#d62728", marker="D", ms=3, lw=0,
                label="measured (best strategy)")
        ax.axvline(super_cores, color="0.5", lw=0.7, ls="-.", zorder=0)
        ax.set_xlabel("threads")
        ax.set_ylabel("speedup")
        ax.set_title(pretty_kernel(kernel))
        ax.grid(True, lw=0.3, alpha=0.3)
        if idx == 0:
            ax.legend(frameon=False, loc="upper left", handlelength=1.6)
        rmse_rows.append(rmse_row)

    for idx in range(n, nrows * ncols):
        axes[idx // ncols][idx % ncols].set_visible(False)

    fig.suptitle("Measured speedup vs. homogeneous and heterogeneous model", y=1.0,
                 fontsize=9)
    save(fig, outdir, "model_fit")

    if rmse_rows:
        cols = ["category", "kernel", "RMSE_homogeneous", "RMSE_heterogeneous"]
        with open(rmse_out, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rmse_rows)
        print(f"  wrote {os.path.basename(rmse_out)}")
        print("\nRQ2 - model prediction error (lower is better):")
        for row in rmse_rows:
            het = row["RMSE_heterogeneous"]
            verdict = ""
            if het != "":
                verdict = ("  <- heterogeneous better" if het < row["RMSE_homogeneous"]
                           else "  <- homogeneous better")
            print(f"  {row['kernel']:<22} hom={row['RMSE_homogeneous']:<7} "
                  f"het={het if het != '' else 'n/a':<7}{verdict}")


# ------------------------------------------------------- distributions

def fig_distributions(raw_rows, outdir):
    data = defaultdict(lambda: defaultdict(list))  # kernel -> (strat,t) -> times
    meta = {}
    for row in raw_rows:
        kernel = row["kernel"]
        strat = row["strategy"]
        t = to_float(row.get("threadCount") or row.get("threads"))
        tm = to_float(row.get("time_ms"))
        if strat in STRATEGIES and t and tm:
            data[kernel][(strat, t)].append(tm)
            meta[kernel] = row["category"]
    for kernel, entries in sorted(data.items()):
        by_strat = defaultdict(set)
        for (strat, t) in entries:
            by_strat[strat].add(t)
        common = set.intersection(*by_strat.values()) if by_strat else set()
        if not common:
            continue
        t_max = max(common)
        strats = [s for s in STRATEGIES if (s, t_max) in entries]
        if len(strats) < 2:
            continue
        fig, ax = plt.subplots(figsize=(3.35, 2.3))
        series = [entries[(s, t_max)] for s in strats]
        bp = ax.boxplot(series, tick_labels=[STRATEGY_LABEL[s] for s in strats],
                        widths=0.5, patch_artist=True, showfliers=True,
                        medianprops=dict(color="k", lw=0.9))
        for patch, s in zip(bp["boxes"], strats):
            patch.set_facecolor(STRATEGY_STYLE[s]["color"])
            patch.set_alpha(0.35)
        ax.set_ylabel("time per op (ms)")
        ax.set_title(f"{pretty_kernel(kernel)} - raw, {int(t_max)} threads")
        ax.grid(True, axis="y", lw=0.3, alpha=0.3)
        save(fig, outdir, f"dist_{kernel}")


# ------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Generate report figures from JMH CSVs.")
    ap.add_argument("--summary", required=True, help="jmh_summary.csv from parse_jmh.py")
    ap.add_argument("--raw", default=None, help="jmh_raw.csv (enables distribution figs)")
    ap.add_argument("--outdir", default="figs")
    ap.add_argument("--super-cores", type=int, default=5)
    ap.add_argument("--e-cores", type=int, default=10)
    ap.add_argument("--s-cores-json", default=None,
                    help="JMH JSON with runs pinned to s/super cores "
                         "(default: results-s-cores.json next to this script)")
    ap.add_argument("--e-cores-json", default=None,
                    help="JMH JSON with runs pinned to e-cores "
                         "(default: results-e-cores.json next to this script)")
    ap.add_argument("--r", type=float, default=None,
                    help="e-core effectiveness r = t_s/t_e (overrides auto-detection)")
    args = ap.parse_args()

    setup_style()
    os.makedirs(args.outdir, exist_ok=True)
    rows = load_summary(args.summary)

    def default_json(name):
        for d in (os.path.dirname(os.path.abspath(__file__)), os.getcwd()):
            p = os.path.join(d, name)
            if os.path.isfile(p):
                return p
        return None

    s_json = args.s_cores_json or default_json("results-s-cores.json")
    e_json = args.e_cores_json or default_json("results-e-cores.json")

    r, r_src = args.r, "--r"
    if r is None and s_json and e_json:
        r = detect_r_from_json(s_json, e_json)
        r_src = f"{os.path.basename(s_json)} + {os.path.basename(e_json)}"
    elif r is None and (s_json or e_json):
        missing = "results-e-cores.json" if not e_json else "results-s-cores.json"
        print(f"[r] WARNING: found only one calibration JSON; {missing} missing, "
              "cannot pair s-core/e-core runs.")
    if r is None:
        r = detect_r(rows)
        r_src = "summary CSV file_core_class flags" if r is not None else None
    if r is None:
        print("[r] WARNING: r unknown; heterogeneous curve shown with r=0.6. "
              "Pass --r or provide the s/e-core calibration JSONs.")
        r, r_src = 0.6, "fallback default"
    print(f"[r] using r = {r:.4f} (source: {r_src})")

    print("\nRQ1 - scalability + energy figures:")
    fig_scalability(rows, args.outdir, args.super_cores, args.e_cores, r)
    fig_energy(rows, args.outdir)

    print("\nRQ2 - model fit figure:")
    fig_model_fit(rows, args.outdir, args.super_cores, args.e_cores, r,
                  os.path.join(args.outdir, "model_fit_rmse.csv"))

    if args.raw:
        print("\nRaw distributions (spread evidence):")
        fig_distributions(load_raw(args.raw), args.outdir)

    print("\nDone. Figures in:", os.path.abspath(args.outdir))


if __name__ == "__main__":
    main()