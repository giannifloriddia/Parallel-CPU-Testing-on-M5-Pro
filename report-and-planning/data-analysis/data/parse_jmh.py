"""Parse JMH JSON results into per-configuration CSV tables.

Reads every JMH JSON file in the same directory as this script (workloads
plus the two calibration files) and writes to ./output/:

  samples_long.csv    one row per raw JMH sample (input for the statistics)
  config_metrics.csv  one row per configuration: median, CI, power, J/op, speedup
  calibration.csv     S-core / E-core medians and the ratio r with a 95% CI

Run:  python3 parse_jmh.py
"""

import json
from pathlib import Path

import numpy as np
import pandas as pd

# Calibration runs (sequential matrix multiplication on each core class).
# Everything else that ends in .json in the script directory is a workload.
S_CORE_FILE = "results-s-cores.json"    # sequential run on S-cores
E_CORE_FILE = "results-e-cores.json"    # sequential run on E-cores (taskpolicy)

BOOTSTRAP_RESAMPLES = 10_000
RNG_SEED = 42            # fixed, so all CIs are reproducible run to run

BASE_DIR = Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "output"


# --- accessors over one JMH result entry ------------------------------------

def load_entries(path):
    """Return the list of result entries stored in a JMH JSON file."""
    with open(path) as f:
        return json.load(f)


def raw_samples(entry):
    """Flatten JMH rawData (one list of iterations per fork) into one array."""
    samples = []
    for fork in entry["primaryMetric"]["rawData"]:
        samples.extend(fork)
    return np.asarray(samples, dtype=float)


def strategy_of(entry):
    """Benchmark method name, e.g. 'staticPartitioning' or 'sequential'."""
    return entry["benchmark"].split(".")[-1]


def workload_of(entry):
    """Benchmark class name, e.g. 'MatrixMultiplication'."""
    return entry["benchmark"].split(".")[-2]


def thread_count_of(entry):
    """Thread-count parameter; sequential entries have none, use 1."""
    return int(entry.get("params", {}).get("threadCount", 1))


def mean_power_watts(entry):
    """Mean CPU power (W) recorded by the energy profiler, NaN if absent."""
    secondary = entry.get("secondaryMetrics") or {}
    power = secondary.get("energy.power")
    return float(power["score"]) if power else float("nan")


# --- bootstrap helpers --------------------------------------------------------

def bootstrap_median_ci(samples, rng):
    """95% confidence interval of the median (percentile bootstrap).

    Draws BOOTSTRAP_RESAMPLES samples with replacement, takes the median of
    each, and returns the 2.5th and 97.5th percentiles of those medians.
    Vectorized: one index matrix of shape (resamples, n) indexes all draws.
    """
    n = len(samples)
    idx = rng.integers(0, n, size=(BOOTSTRAP_RESAMPLES, n))
    medians = np.median(samples[idx], axis=1)
    return np.percentile(medians, [2.5, 97.5])


def bootstrap_ratio_ci(top_samples, bottom_samples, rng):
    """95% CI of (median of top) / (median of bottom); used for r and speedup.

    Resamples both arrays independently (the runs are independent), takes
    the median of each resample, and reports the 2.5/97.5 percentiles of the
    ratio, so the CI captures the uncertainty of both measurements.
    """
    n_top, n_bottom = len(top_samples), len(bottom_samples)
    top_idx = rng.integers(0, n_top, size=(BOOTSTRAP_RESAMPLES, n_top))
    bot_idx = rng.integers(0, n_bottom, size=(BOOTSTRAP_RESAMPLES, n_bottom))
    ratios = (np.median(top_samples[top_idx], axis=1)
              / np.median(bottom_samples[bot_idx], axis=1))
    return np.percentile(ratios, [2.5, 97.5])


# --- parsing ------------------------------------------------------------------

def parse_workload_file(path, rng):
    """Return (sample rows, config rows) for one workload JSON file.

    For every JMH entry it computes the descriptive statistics over the raw
    samples (median, bootstrap CI, mean, std, IQR), reads the mean power
    recorded by the energy profiler, and derives:
      - energy per operation: J/op = mean power (W) * median time (s)
      - speedup: median of the sequential baseline / median of this config,
        with a bootstrap CI of the ratio.
    """
    entries = load_entries(path)

    # Sequential baseline of this workload: needed for all speedups.
    seq = next(e for e in entries if strategy_of(e) == "sequential")
    seq_samples = raw_samples(seq)
    seq_median = float(np.median(seq_samples))

    sample_rows, config_rows = [], []

    for entry in entries:
        strategy = strategy_of(entry)
        threads = thread_count_of(entry)
        workload = workload_of(entry)
        samples = raw_samples(entry)

        # one row per raw sample: needed by the statistics script
        for fork_no, fork in enumerate(entry["primaryMetric"]["rawData"]):
            for it_no, ms in enumerate(fork):
                sample_rows.append(dict(workload=workload, strategy=strategy,
                                        threads=threads, fork=fork_no,
                                        iteration=it_no, ms=ms))

        ci_low, ci_high = bootstrap_median_ci(samples, rng)
        median = float(np.median(samples))
        power_w = mean_power_watts(entry)

        if strategy == "sequential":
            speedup, s_low, s_high = 1.0, 1.0, 1.0
        else:
            speedup = seq_median / median
            s_low, s_high = bootstrap_ratio_ci(seq_samples, samples, rng)

        config_rows.append(dict(
            workload=workload,
            strategy=strategy,
            threads=threads,
            n_samples=len(samples),
            median_ms=median,
            ci95_low_ms=ci_low,
            ci95_high_ms=ci_high,
            mean_ms=float(np.mean(samples)),
            std_ms=float(np.std(samples, ddof=1)),
            iqr_ms=float(np.percentile(samples, 75) - np.percentile(samples, 25)),
            mean_power_w=power_w,
            energy_j_per_op=power_w * median / 1000.0,   # W * s = J
            speedup=speedup,
            speedup_ci_low=s_low,
            speedup_ci_high=s_high,
        ))

    return sample_rows, config_rows


def parse_calibration(s_path, e_path, rng):
    """Medians of the S-core and E-core sequential runs and their ratio r.

    r = median(E-core time) / median(S-core time): how many times slower an
    E-core is for this kernel. The CI comes from bootstrap_ratio_ci over the
    two independent sample sets.
    """
    s_samples = raw_samples(load_entries(s_path)[0])
    e_samples = raw_samples(load_entries(e_path)[0])
    s_median = float(np.median(s_samples))
    e_median = float(np.median(e_samples))
    r = e_median / s_median
    r_low, r_high = bootstrap_ratio_ci(e_samples, s_samples, rng)
    return dict(s_median_ms=s_median, e_median_ms=e_median,
                r=r, r_ci95_low=r_low, r_ci95_high=r_high)


def main():
    rng = np.random.default_rng(RNG_SEED)
    OUT_DIR.mkdir(exist_ok=True)

    # every *.json except the two calibration files is a workload result
    workload_files = sorted(
        p for p in BASE_DIR.glob("*.json")
        if p.name not in (S_CORE_FILE, E_CORE_FILE)
    )

    all_sample_rows, all_config_rows = [], []
    for path in workload_files:
        sample_rows, config_rows = parse_workload_file(path, rng)
        all_sample_rows += sample_rows
        all_config_rows += config_rows
        print(f"parsed {path.name}: {len(config_rows)} configurations")

    pd.DataFrame(all_sample_rows).to_csv(OUT_DIR / "samples_long.csv", index=False)
    pd.DataFrame(all_config_rows).to_csv(OUT_DIR / "config_metrics.csv", index=False)

    s_path, e_path = BASE_DIR / S_CORE_FILE, BASE_DIR / E_CORE_FILE
    if s_path.exists() and e_path.exists():
        calib = parse_calibration(s_path, e_path, rng)
        pd.DataFrame([calib]).to_csv(OUT_DIR / "calibration.csv", index=False)
        print(f"calibration: r = {calib['r']:.2f} "
              f"[{calib['r_ci95_low']:.2f}, {calib['r_ci95_high']:.2f}]")
    else:
        print("warning: calibration files not found, calibration.csv not written")

    print(f"wrote samples_long.csv and config_metrics.csv to {OUT_DIR}")


if __name__ == "__main__":
    main()
