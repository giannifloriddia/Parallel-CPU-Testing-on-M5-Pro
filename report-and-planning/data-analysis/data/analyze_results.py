"""Statistics and figures for the paper, from the CSVs parse_jmh.py produces.

Reads ./output/{samples_long.csv, config_metrics.csv, calibration.csv} and
writes to ./output/:

  table1_cliffs_delta.csv   Cliff's delta + Holm-corrected p-values (RQ1)
  kw_tests.csv              Kruskal-Wallis omnibus p-values per (workload, T)
  table2_mape.csv           model prediction error per workload (RQ2)
  implied_ratio.csv         per-workload implied r_eff + held-out predictions
  fig1_scalability.pdf      speedup vs threads, one panel per workload
  fig2_boxplots.pdf         time/op distributions at T=15, all workloads
  fig3_energy.pdf           energy per operation vs threads, all workloads
  key_numbers.txt           the headline numbers, formatted for the paper

Every statistic is one small named function. The Mann-Whitney and
Kruskal-Wallis tests call scipy.stats directly (standard implementations,
easy to confirm against the scipy documentation); Cliff's delta and the
Holm correction stay hand-written because scipy provides neither, and each
is a few auditable lines.

Run:  python3 analyze_results.py
"""

import math
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import kruskal, mannwhitneyu
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

BASE_DIR = Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "output"

S_CORES, E_CORES = 5, 10
THREADS = [2, 5, 10, 12, 15, 20]
KW_THREADS = [10, 12, 15, 20]      # where heterogeneity matters (T > 5)
TABLE1_THREADS = [15, 20]          # full chip, and oversubscription
STRATEGIES = ["staticPartitioning", "dynamicChunking", "workStealing"]
PAIRS = [("staticPartitioning", "dynamicChunking"),
         ("staticPartitioning", "workStealing"),
         ("dynamicChunking", "workStealing")]

WORKLOAD_ORDER = ["MatrixMultiplication", "PasswordHashing",
                  "Mandelbrot", "JsonParsing"]          # uniform first
STRATEGY_LABEL = {"staticPartitioning": "static",
                  "dynamicChunking": "dynamic",
                  "workStealing": "work stealing"}
STRATEGY_COLOR = {"staticPartitioning": "#1f77b4",
                  "dynamicChunking": "#2ca02c",
                  "workStealing": "#d62728"}
DISPLAY = {"MatrixMultiplication": "Matrix multiplication",
           "PasswordHashing": "Password hashing",
           "Mandelbrot": "Mandelbrot",
           "JsonParsing": "JSON parsing"}


def delta_label(d):
    """Verbal label for Cliff's delta (Romano et al. 2006 thresholds)."""
    d = abs(d)
    if d < 0.147:
        return "negligible"
    if d < 0.33:
        return "small"
    if d < 0.47:
        return "medium"
    return "large"


# --- statistics (scipy for the standard tests; hand-written elsewhere) -------

def cliffs_delta(x, y):
    """Cliff's delta = P(x > y) - P(x < y) over all n_x * n_y pairs.

    0 = complete overlap (no effect); +1 or -1 = total separation.
    On execution times, delta > 0 means x is SLOWER than y, because slower
    means larger times. Computed by brute force over the pair matrix, which
    is exact and cheap at 50 x 50 = 2500 comparisons. scipy has no Cliff's
    delta, hence the explicit implementation.
    """
    x, y = np.asarray(x), np.asarray(y)
    gt = np.sum(x[:, None] > y[None, :])
    lt = np.sum(x[:, None] < y[None, :])
    return (gt - lt) / (len(x) * len(y))


def mannwhitney_p(x, y):
    """Two-sided Mann-Whitney p-value. A thin wrapper over
    scipy.stats.mannwhitneyu with its defaults (rank-sum statistic,
    average ranks for ties, continuity correction), kept so the table code
    names the test it uses. alternative="two-sided" tests H0 that the two
    samples come from the same distribution.
    """
    return mannwhitneyu(x, y, alternative="two-sided").pvalue


def kruskal_p(groups):
    """Kruskal-Wallis omnibus p-value across the 3 strategies:
    scipy.stats.kruskal on the raw samples; it ranks all values together
    and applies the standard tie correction internally. Wrapper kept so the
    call site names the test.
    """
    return kruskal(*groups).pvalue


def holm_adjust(pvals):
    """Holm-Bonferroni: sort p ascending; compare p_(i) to alpha/(m-i).

    The returned adjusted p-values are (m-i) * p_(i), made monotone by
    taking a running maximum (so the sequence stays ordered) and clipped
    at 1. Keeps the original input order. Hand-written because scipy has
    no Holm correction.
    """
    m = len(pvals)
    order = np.argsort(pvals)
    adjusted = np.empty(m)
    running = 0.0
    for i, idx in enumerate(order):
        running = max(running, (m - i) * pvals[idx])
        adjusted[idx] = min(1.0, running)
    return adjusted


# --- models and error metric (RQ2) ---------------------------------------------

def ideal_hom(T):
    """Homogeneous ideal speedup: T identical cores."""
    return T


def ideal_het(T, r, s=S_CORES, e=E_CORES):
    """Heterogeneous ideal speedup.

    The first min(T, s) threads run on S-cores (count 1 each); threads
    beyond that run on E-cores (at most e of them), each worth 1/r of an
    S-core. Beyond s+e threads (oversubscription) the ideal stays flat.
    """
    return min(T, s) + min(max(T - s, 0), e) / r


def mape(predicted, observed):
    """Mean absolute percentage error, in percent:
    100 * mean( |predicted - observed| / observed )."""
    predicted, observed = np.asarray(predicted), np.asarray(observed)
    return 100.0 * np.mean(np.abs((predicted - observed) / observed))


# --- data access ------------------------------------------------------------

def samples_for(samples, workload, strategy, threads):
    """Raw time samples (ms) of one configuration, from samples_long.csv."""
    m = ((samples.workload == workload)
         & (samples.strategy == strategy)
         & (samples.threads == threads))
    return samples.loc[m, "ms"].to_numpy()


# --- tables -----------------------------------------------------------------

def build_table1(samples, workloads):
    """RQ1: per workload, Cliff's delta and Holm-corrected Mann-Whitney
    p-values for the three strategy pairs, at the reported thread counts.

    Sign convention: delta(a, b) on execution times, so a positive delta
    means the FIRST strategy of the pair is slower.
    """
    rows = []
    for wl in workloads:
        for T in TABLE1_THREADS:
            data = {s: samples_for(samples, wl, s, T) for s in STRATEGIES}
            if any(len(v) == 0 for v in data.values()):
                continue
            deltas = [cliffs_delta(data[a], data[b]) for a, b in PAIRS]
            pvals = [mannwhitney_p(data[a], data[b]) for a, b in PAIRS]
            adj = holm_adjust(pvals)
            row = dict(workload=wl, threads=T,
                       kw_p=f"{kruskal_p(list(data.values())):.2e}")
            for (a, b), d, pa in zip(PAIRS, deltas, adj):
                key = f"{STRATEGY_LABEL[a]}_vs_{STRATEGY_LABEL[b]}".replace(" ", "_")
                row[f"delta_{key}"] = round(float(d), 3)
                row[f"p_holm_{key}"] = f"{pa:.2e}"
                row[f"size_{key}"] = delta_label(d)
            rows.append(row)
    return pd.DataFrame(rows)


def build_kw_table(samples, workloads):
    """Kruskal-Wallis p-values for all (workload, T) where T > 5."""
    rows = []
    for wl in workloads:
        for T in KW_THREADS:
            data = [samples_for(samples, wl, s, T) for s in STRATEGIES]
            if any(len(v) == 0 for v in data):
                continue
            rows.append(dict(workload=wl, threads=T,
                             kw_p=f"{kruskal_p(data):.2e}"))
    return pd.DataFrame(rows)


def build_table2(cfg, workloads, r):
    """RQ2: MAPE of each ideal model against the median speedup of the
    dynamic-chunking strategy (the balanced reference), over all T.

    Using one fixed strategy as the reference avoids cherry-picking the
    best configuration; dynamic chunking is the balanced strategy.
    """
    rows = []
    for wl in workloads:
        sub = cfg[(cfg.workload == wl) & (cfg.strategy == "dynamicChunking")]
        sub = sub.sort_values("threads")
        observed = sub["speedup"].to_numpy()
        Ts = sub["threads"].to_numpy()
        hom = [ideal_hom(T) for T in Ts]
        het = [ideal_het(T, r) for T in Ts]
        rows.append(dict(
            workload=wl,
            mape_homogeneous_pct=round(mape(hom, observed), 1),
            mape_heterogeneous_pct=round(mape(het, observed), 1)))
    return pd.DataFrame(rows)


def build_implied_ratio(cfg):
    """RQ2 extra: per-workload implied ratio and its held-out predictions.

    r_eff = 10 / (S(15) - 5) is solved from the best strategy's median
    speedup at T = 15 alone; the heterogeneous ideal is then evaluated at
    T = 10 and T = 20 with that ratio and compared with the same strategy's
    measured speedup there. The T = 10 point is a genuine extrapolation
    (only half the E-cores are engaged, so it was not used to solve r_eff);
    at T = 20 the ideal curve is already flat, so pred_T20 == S(15) by
    construction and the comparison only tests that the ceiling saturates.
    """
    rows = []
    for wl in [w for w in WORKLOAD_ORDER if w in set(cfg["workload"])]:
        par = cfg[(cfg.workload == wl) & (cfg.threads == 15)
                  & (cfg.strategy != "sequential")]
        best = par.loc[par["speedup"].idxmax()]
        s15 = float(best["speedup"])
        r_eff = 10.0 / (s15 - 5.0)
        same = cfg[(cfg.workload == wl) & (cfg.strategy == best["strategy"])]
        m10 = float(same.loc[same.threads == 10, "speedup"].iloc[0])
        m20 = float(same.loc[same.threads == 20, "speedup"].iloc[0])
        rows.append(dict(
            workload=wl, strategy=best["strategy"],
            speedup_15=round(s15, 2), r_eff=round(r_eff, 3),
            pred_T10=round(ideal_het(10, r_eff), 2),
            measured_T10=round(m10, 2),
            pred_T20=round(ideal_het(20, r_eff), 2),
            measured_T20=round(m20, 2)))
    return pd.DataFrame(rows)


# --- figures ----------------------------------------------------------------

def _panel_grid(n):
    """Axis grid for F2/F3: one row for up to 2 workloads, a 2x2 grid for
    3-4 (same 7.0 in width as fig1). Returns (fig, visible_axes)."""
    if n <= 2:
        fig, axes = plt.subplots(1, n, figsize=(7.0, 2.8))
        return fig, list(np.atleast_1d(axes))
    fig, axes = plt.subplots(2, 2, figsize=(7.0, 5.2))
    axes = list(axes.flat)
    for ax in axes[n:]:
        ax.set_visible(False)
    return fig, axes[:n]


def fig1_scalability(cfg, r, workloads, path):
    """Speedup vs threads: 3 strategy lines with bootstrap CI bands, plus
    the two ideal curves (homogeneous S=T, heterogeneous 5+(T-5)/r)."""
    fig, axes = plt.subplots(2, 2, figsize=(7.0, 5.2), sharex=True)
    axes = list(axes.flat)
    for ax in axes[len(workloads):]:
        ax.set_visible(False)
    for i, (ax, wl) in enumerate(zip(axes, workloads)):
        for strategy in STRATEGIES:
            d = cfg[(cfg.workload == wl) & (cfg.strategy == strategy)]
            d = d.sort_values("threads")
            color = STRATEGY_COLOR[strategy]
            ax.plot(d.threads, d.speedup, "o-", color=color, markersize=3,
                    label=STRATEGY_LABEL[strategy])
            ax.fill_between(d.threads, d.speedup_ci_low, d.speedup_ci_high,
                            color=color, alpha=0.18, linewidth=0)
        Tc = np.linspace(2, 20, 200)
        ax.plot(Tc, Tc, "--", color="grey", linewidth=1,
                label="ideal homogeneous")
        ax.plot(Tc, [ideal_het(T, r) for T in Tc], ":", color="black",
                linewidth=1, label="ideal heterogeneous")
        ax.set_title(DISPLAY.get(wl, wl), fontsize=9)
        ax.set_xticks(THREADS)
        ax.grid(alpha=0.3)
        if i % 2 == 0:
            ax.set_ylabel("speedup", fontsize=9)
        if i >= 2 or len(workloads) <= 2:
            ax.set_xlabel("threads", fontsize=9)
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", ncol=5, fontsize=8,
               frameon=False)
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    fig.savefig(path)
    plt.close(fig)


def fig2_boxplots(samples, workloads, path):
    """Time/op distributions of the 3 strategies at T=15 (full chip), one
    panel per workload: shows the skew and outliers that justify the
    non-parametric tests."""
    fig, axes = _panel_grid(len(workloads))
    for i, (ax, wl) in enumerate(zip(axes, workloads)):
        data = [samples_for(samples, wl, s, 15) for s in STRATEGIES]
        if any(len(v) == 0 for v in data):
            continue
        ax.boxplot(data)
        ax.set_xticks([1, 2, 3])
        ax.set_xticklabels(["static", "dynamic", "work stealing"], fontsize=8)
        ax.set_title(DISPLAY.get(wl, wl), fontsize=9)
        if i % 2 == 0:
            ax.set_ylabel("time per op (ms)", fontsize=8)
        ax.grid(alpha=0.3, axis="y")
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def fig3_energy(cfg, workloads, path):
    """Energy per operation vs threads for the 3 strategies, one panel per
    workload, with the sequential baseline as a dashed reference line."""
    fig, axes = _panel_grid(len(workloads))
    for i, (ax, wl) in enumerate(zip(axes, workloads)):
        for strategy in STRATEGIES:
            d = cfg[(cfg.workload == wl) & (cfg.strategy == strategy)]
            d = d.sort_values("threads")
            ax.plot(d.threads, d.energy_j_per_op, "o-",
                    color=STRATEGY_COLOR[strategy], markersize=3,
                    label=STRATEGY_LABEL[strategy])
        seq = cfg[(cfg.workload == wl) & (cfg.strategy == "sequential")]
        if len(seq) and not seq.energy_j_per_op.isna().iloc[0]:
            ax.axhline(seq.energy_j_per_op.iloc[0], ls="--", color="grey",
                       linewidth=1, label="sequential")
        ax.set_title(DISPLAY.get(wl, wl), fontsize=9)
        if i % 2 == 0:
            ax.set_ylabel("J/op", fontsize=8)
        if i >= 2 or len(workloads) <= 2:
            ax.set_xlabel("threads", fontsize=8)
        ax.set_xticks(THREADS)
        ax.grid(alpha=0.3)
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", ncol=4, fontsize=8,
               frameon=False)
    fig.tight_layout(rect=(0, 0, 1, 0.92))
    fig.savefig(path)
    plt.close(fig)


# --- headline numbers ---------------------------------------------------------

def write_key_numbers(calibration, cfg, table1, table2, table_ir, r, path):
    """Collect the headline numbers in one text file, for the paper."""
    lines = []
    add = lines.append
    add("== Calibration ==")
    add(f"r = {r:.2f}  (95% CI [{calibration['r_ci95_low'].iloc[0]:.2f}, "
        f"{calibration['r_ci95_high'].iloc[0]:.2f}])")
    add(f"S-core median = {calibration['s_median_ms'].iloc[0]:.1f} ms, "
        f"E-core median = {calibration['e_median_ms'].iloc[0]:.1f} ms")
    add("")
    add("== Median speedup per (workload, strategy, threads) ==")
    sub = cfg[cfg.strategy != "sequential"][
        ["workload", "strategy", "threads", "speedup", "speedup_ci_low",
         "speedup_ci_high", "median_ms", "energy_j_per_op"]]
    add(sub.to_string(index=False, float_format=lambda v: f"{v:.2f}"))
    add("")
    add("== RQ1: Cliff's delta (positive = first strategy slower) ==")
    add(table1.to_string(index=False))
    add("")
    add("== RQ2: MAPE of ideal models vs dynamic-chunking speedup ==")
    add(table2.to_string(index=False))
    add("")
    add("== RQ2: implied ratio (from T = 15 alone) and held-out predictions ==")
    add(table_ir.to_string(index=False))
    add("")
    add("== Energy: sequential baseline J/op ==")
    seq = cfg[cfg.strategy == "sequential"][["workload", "energy_j_per_op"]]
    add(seq.to_string(index=False, float_format=lambda v: f"{v:.2f}"))
    text = "\n".join(str(x) for x in lines)
    print(text)
    with open(path, "w") as f:
        f.write(text + "\n")


# --- main ----------------------------------------------------------------------

def main():
    samples = pd.read_csv(OUT_DIR / "samples_long.csv")
    cfg = pd.read_csv(OUT_DIR / "config_metrics.csv")
    calibration = pd.read_csv(OUT_DIR / "calibration.csv")
    r = float(calibration["r"].iloc[0])

    workloads = [w for w in WORKLOAD_ORDER if w in set(cfg["workload"])]
    workloads += [w for w in pd.unique(cfg["workload"]) if w not in workloads]

    table1 = build_table1(samples, workloads)
    table1.to_csv(OUT_DIR / "table1_cliffs_delta.csv", index=False)
    build_kw_table(samples, workloads).to_csv(OUT_DIR / "kw_tests.csv", index=False)
    table2 = build_table2(cfg, workloads, r)
    table2.to_csv(OUT_DIR / "table2_mape.csv", index=False)
    table_ir = build_implied_ratio(cfg)
    table_ir.to_csv(OUT_DIR / "implied_ratio.csv", index=False)

    fig1_scalability(cfg, r, workloads, OUT_DIR / "fig1_scalability.pdf")
    fig2_boxplots(samples, workloads, OUT_DIR / "fig2_boxplots.pdf")
    fig3_energy(cfg, workloads, OUT_DIR / "fig3_energy.pdf")

    write_key_numbers(calibration, cfg, table1, table2, table_ir, r,
                      OUT_DIR / "key_numbers.txt")
    print(f"\nwrote tables and figures to {OUT_DIR}")


if __name__ == "__main__":
    main()
