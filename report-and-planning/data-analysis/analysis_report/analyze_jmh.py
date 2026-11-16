#!/usr/bin/env python3
"""Analyze one or more JMH JSON result files for a parallel-performance report.

Designed for JMH JSON exports whose primaryMetric contains nested rawData:
    rawData = [[measurements from fork 1], [measurements from fork 2], ...]

The outer list is treated as independent JVM forks. Measurement iterations
inside a fork are retained for descriptive statistics and hierarchical
bootstrap confidence intervals, but are NOT treated as independent replicates
for hypothesis tests (to avoid pseudo-replication).

Usage:
    python analyze_jmh.py results/*.json --out-dir analysis_report
    python analyze_jmh.py ./results --out-dir analysis_report
    python analyze_jmh.py a.json b.json c.json d.json --metadata metadata.json

Dependencies:
    pip install numpy pandas matplotlib scipy
"""
from __future__ import annotations

import argparse
import copy
import itertools
import json
import math
import re
import sys
import glob
import textwrap
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

try:
    import numpy as np
    import pandas as pd
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from scipy import stats
    from scipy.optimize import minimize_scalar
except ImportError as exc:  # pragma: no cover - exercised only without deps
    missing = getattr(exc, "name", "a required package")
    raise SystemExit(
        f"Missing dependency: {missing}. Install dependencies with:\n"
        "    pip install numpy pandas matplotlib scipy"
    ) from exc


SCRIPT_VERSION = "1.1"
DEFAULT_THREAD_PARAM = "threadCount"
DEFAULT_EXPECTED_THREAD_COUNTS = set(range(1, 19)) | {24}
DEFAULT_BOOTSTRAPS = 3000
DEFAULT_SEED = 20261116

METADATA_TEMPLATE: dict[str, Any] = {
    "study": {
        "title": "Scheduling strategies on a heterogeneous-core CPU",
        "workload_description": None,
        "planned_jdk_version": "21",
        "run_order_randomized_or_interleaved": None,
        "repetitions_target": 30,
        "notes": None,
    },
    "hardware": {
        "cpu_model": None,
        "super_core_count": 6,
        "efficiency_core_count": 12,
        "performance_core_count": None,
        "core_counts_source": "Project proposal (6 super + 12 efficiency cores); verify against the actual machine",
        "ram_gb": None,
        "os_name": None,
        "os_version": None,
        "power_mode": None,
        "plugged_in": None,
        "cpu_affinity_controlled": None,
        "temperature_logging": None,
        # r is E-core throughput / super-core throughput, NOT E/S execution time.
        "core_speed_ratio_r": 0.1930711769226593,
        "core_speed_ratio_measurement": "Derived from the user-supplied sequential calibration times below; replace with rawData-derived calibration by passing both calibration JSON files",
        "super_core_calibration_execution_time": 821.22885043,
        "efficiency_core_calibration_execution_time": 4253.5031045,
        "core_calibration_execution_time_unit": "Not stated in the message; confirm from JMH scoreUnit in calibration JSON",
        "core_calibration_execution_time_ratio_e_over_s": 5.179437013535073,
        "core_calibration_source": "User-supplied results for MatrixMultiplication.sequential; super-core run without taskpolicy and efficiency-core run with taskpolicy -c background",
    },
    "validity": {
        "background_apps_minimized": None,
        "machine_shared": None,
        "benchmark_order_recorded": None,
        "load_imbalance_measured": None,
        "energy_measured": None,
        "known_threats": None,
    },
}


@dataclass
class Fork:
    source_file: str
    record_index: int
    fork_index: int
    values: list[float]


@dataclass
class Configuration:
    group_id: str
    group_label: str
    benchmark_class: str
    mode: str
    unit: str
    base_params: dict[str, Any]
    strategy: str
    thread_count: int | None
    forks: list[Fork] = field(default_factory=list)
    source_files: set[str] = field(default_factory=set)
    jmh_scores: list[float] = field(default_factory=list)
    score_errors: list[float] = field(default_factory=list)
    score_confidences: list[list[float]] = field(default_factory=list)
    metadata_records: list[dict[str, Any]] = field(default_factory=list)

    @property
    def fork_values(self) -> list[list[float]]:
        return [f.values for f in self.forks if f.values]

    @property
    def fork_medians(self) -> np.ndarray:
        return np.asarray([np.median(f.values) for f in self.forks if f.values], dtype=float)

    @property
    def all_values(self) -> np.ndarray:
        vals = [v for fork in self.forks for v in fork.values]
        return np.asarray(vals, dtype=float)


@dataclass
class AnalysisData:
    configurations: dict[str, Configuration]
    input_files: list[Path]
    skipped_records: list[str]
    warnings: list[str]
    record_count: int
    usable_record_count: int


@dataclass
class CalibrationRun:
    label: str
    path: Path
    benchmark: str
    mode: str
    unit: str
    params: dict[str, Any]
    fork_values: list[list[float]]
    fork_medians: np.ndarray
    scores: list[float]
    environment: dict[str, Any]


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def safe_float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def parse_thread_count(value: Any) -> int | None:
    if value is None:
        return None
    try:
        number = float(str(value).strip())
        if not math.isfinite(number) or not number.is_integer():
            return None
        return int(number)
    except (TypeError, ValueError):
        return None


def strategy_from_benchmark(benchmark: str) -> str:
    method = benchmark.rsplit(".", 1)[-1]
    token = re.sub(r"[^a-z0-9]", "", method.lower())
    if "worksteal" in token:
        return "Work stealing"
    if "dynamic" in token and ("chunk" in token or "schedul" in token):
        return "Dynamic chunking"
    if "static" in token and ("partition" in token or "schedul" in token):
        return "Static partitioning"
    if "sequential" in token or token in {"seq", "baseline", "singlethreaded"}:
        return "Sequential"
    # A readable fallback keeps unfamiliar benchmark methods analyzable.
    return re.sub(r"(?<!^)(?=[A-Z])", " ", method).replace("_", " ").strip().title()


def safe_label(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return canonical_json(value)
    return str(value)


def expand_inputs(inputs: Iterable[str], recursive: bool = False) -> list[Path]:
    found: list[Path] = []
    for raw in inputs:
        path = Path(raw).expanduser()
        if path.is_dir():
            iterator = path.rglob("*.json") if recursive else path.glob("*.json")
            found.extend(p for p in iterator if p.is_file())
        elif any(ch in raw for ch in "*?["):
            # pathlib glob handles shell-unexpanded patterns on Windows too.
            found.extend(Path(p) for p in glob.glob(raw) if Path(p).is_file())
        elif path.is_file():
            found.append(path)
        else:
            print(f"WARNING: input not found, skipping: {raw}", file=sys.stderr)
    # Stable de-duplication
    unique: dict[str, Path] = {}
    for p in found:
        unique[str(p.resolve())] = p.resolve()
    return sorted(unique.values(), key=lambda p: str(p).lower())


def extract_raw_forks(raw_data: Any) -> list[list[float]]:
    if not isinstance(raw_data, list):
        return []
    forks: list[list[float]] = []
    for fork in raw_data:
        if not isinstance(fork, list):
            continue
        values = [safe_float(v) for v in fork]
        clean = [v for v in values if v is not None]
        if clean:
            forks.append(clean)
    return forks


def load_jmh_files(files: list[Path], thread_param: str) -> AnalysisData:
    configs: dict[str, Configuration] = {}
    skipped: list[str] = []
    warnings: list[str] = []
    record_count = 0
    usable_record_count = 0

    for path in files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            warnings.append(f"Could not read {path.name}: {exc}")
            continue

        records = payload if isinstance(payload, list) else [payload]
        if not isinstance(records, list):
            warnings.append(f"{path.name}: JSON root is not a JMH record or list.")
            continue

        for idx, record in enumerate(records):
            record_count += 1
            if not isinstance(record, dict):
                skipped.append(f"{path.name} record {idx}: record is not a JSON object")
                continue

            benchmark = str(record.get("benchmark", "")).strip()
            metric = record.get("primaryMetric") or {}
            if not benchmark or not isinstance(metric, dict):
                skipped.append(f"{path.name} record {idx}: missing benchmark or primaryMetric")
                continue

            raw_forks = extract_raw_forks(metric.get("rawData"))
            if not raw_forks:
                skipped.append(
                    f"{path.name} record {idx}: no usable primaryMetric.rawData; "
                    "score-only records are not included in distributional analysis"
                )
                continue

            strategy = strategy_from_benchmark(benchmark)
            benchmark_class = benchmark.rsplit(".", 1)[0] if "." in benchmark else benchmark
            mode = str(record.get("mode", "unknown"))
            unit = str(metric.get("scoreUnit", "unknown"))
            params = record.get("params") or {}
            if not isinstance(params, dict):
                params = {"params_value": params}
            params = {str(k): v for k, v in params.items()}
            thread_count = parse_thread_count(params.get(thread_param))
            base_params = {k: v for k, v in params.items() if k != thread_param}

            environment_signature = {
                "jmhVersion": record.get("jmhVersion"),
                "jdkVersion": record.get("jdkVersion"),
                "vmName": record.get("vmName"),
                "vmVersion": record.get("vmVersion"),
                "jvmArgs": record.get("jvmArgs"),
                "jmhThreads": record.get("threads"),
                "forks": record.get("forks"),
                "warmupIterations": record.get("warmupIterations"),
                "warmupTime": record.get("warmupTime"),
                "warmupBatchSize": record.get("warmupBatchSize"),
                "measurementIterations": record.get("measurementIterations"),
                "measurementTime": record.get("measurementTime"),
                "measurementBatchSize": record.get("measurementBatchSize"),
            }
            group_payload = {
                "benchmark_class": benchmark_class,
                "mode": mode,
                "unit": unit,
                "base_params": base_params,
                "jmh_environment": environment_signature,
            }
            group_id = canonical_json(group_payload)
            group_label = (
                f"{benchmark_class} | {mode} | {unit} | "
                f"fixed params: {canonical_json(base_params)}"
            )
            config_payload = {
                "group_id": group_id,
                "strategy": strategy,
                "thread_count": thread_count,
            }
            config_id = canonical_json(config_payload)

            if config_id not in configs:
                configs[config_id] = Configuration(
                    group_id=group_id,
                    group_label=group_label,
                    benchmark_class=benchmark_class,
                    mode=mode,
                    unit=unit,
                    base_params=base_params,
                    strategy=strategy,
                    thread_count=thread_count,
                )
            config = configs[config_id]
            config.source_files.add(path.name)
            config.metadata_records.append({
                "jmhVersion": record.get("jmhVersion"),
                "jdkVersion": record.get("jdkVersion"),
                "vmName": record.get("vmName"),
                "vmVersion": record.get("vmVersion"),
                "jvmArgs": record.get("jvmArgs"),
                "jmhThreads": record.get("threads"),
                "forks": record.get("forks"),
                "warmupIterations": record.get("warmupIterations"),
                "warmupTime": record.get("warmupTime"),
                "measurementIterations": record.get("measurementIterations"),
                "measurementTime": record.get("measurementTime"),
                "measurementBatchSize": record.get("measurementBatchSize"),
                "warmupBatchSize": record.get("warmupBatchSize"),
            })

            score = safe_float(metric.get("score"))
            if score is not None:
                config.jmh_scores.append(score)
            score_error = safe_float(metric.get("scoreError"))
            if score_error is not None:
                config.score_errors.append(score_error)
            usable_record_count += 1
            score_ci = metric.get("scoreConfidence")
            if isinstance(score_ci, list) and len(score_ci) == 2:
                low, high = safe_float(score_ci[0]), safe_float(score_ci[1])
                if low is not None and high is not None:
                    config.score_confidences.append([low, high])

            for fork_idx, values in enumerate(raw_forks):
                config.forks.append(Fork(path.name, idx, fork_idx, values))

    if not configs:
        warnings.append("No usable JMH records with primaryMetric.rawData were found.")
    return AnalysisData(configs, files, skipped, warnings, record_count, usable_record_count)


def descriptive_statistics(config: Configuration, n_boot: int, rng: np.random.Generator) -> dict[str, Any]:
    values = config.all_values
    fork_medians = config.fork_medians
    if values.size == 0:
        return {}
    q1, median, q3 = np.percentile(values, [25, 50, 75])
    if len(config.fork_values) >= 2 and n_boot > 0:
        boot = hierarchical_bootstrap_median(config.fork_values, n_boot, rng)
        ci_low, ci_high = np.percentile(boot, [2.5, 97.5])
    else:
        ci_low = ci_high = np.nan

    return {
        "benchmark_class": config.benchmark_class,
        "fixed_params": canonical_json(config.base_params),
        "mode": config.mode,
        "strategy": config.strategy,
        "thread_count": config.thread_count,
        "unit": config.unit,
        "source_files": "; ".join(sorted(config.source_files)),
        "independent_forks": len(config.fork_values),
        "measurement_iterations_total": int(values.size),
        "iterations_per_fork_min": min((len(x) for x in config.fork_values), default=0),
        "iterations_per_fork_max": max((len(x) for x in config.fork_values), default=0),
        "mean": float(np.mean(values)),
        "standard_deviation": float(np.std(values, ddof=1)) if values.size > 1 else np.nan,
        "median": float(median),
        "q1": float(q1),
        "q3": float(q3),
        "iqr": float(q3 - q1),
        "p95": float(np.percentile(values, 95)),
        "minimum": float(np.min(values)),
        "maximum": float(np.max(values)),
        "coefficient_of_variation_pct": (
            float(np.std(values, ddof=1) / np.mean(values) * 100)
            if values.size > 1 and np.mean(values) != 0 else np.nan
        ),
        "fork_median_mean": float(np.mean(fork_medians)) if fork_medians.size else np.nan,
        "fork_median_sd": float(np.std(fork_medians, ddof=1)) if fork_medians.size > 1 else np.nan,
        "median_bootstrap_ci95_low": float(ci_low),
        "median_bootstrap_ci95_high": float(ci_high),
        "jmh_score_mean_across_records": float(np.mean(config.jmh_scores)) if config.jmh_scores else np.nan,
        "jmh_score_error_mean_across_records": float(np.mean(config.score_errors)) if config.score_errors else np.nan,
        "jmh_threads_values": ";".join(sorted({str(x.get("jmhThreads")) for x in config.metadata_records})),
        "jdk_versions": ";".join(sorted({str(x.get("jdkVersion")) for x in config.metadata_records if x.get("jdkVersion") is not None})),
        "jmh_versions": ";".join(sorted({str(x.get("jmhVersion")) for x in config.metadata_records if x.get("jmhVersion") is not None})),
    }


def hierarchical_bootstrap_median(
    forks: list[list[float]], n_boot: int, rng: np.random.Generator
) -> np.ndarray:
    """Resample JVM forks, then iterations within each sampled fork."""
    clean = [np.asarray(f, dtype=float) for f in forks if len(f)]
    if len(clean) < 2:
        return np.asarray([], dtype=float)
    out = np.empty(n_boot, dtype=float)
    n_forks = len(clean)
    for b in range(n_boot):
        chosen = rng.integers(0, n_forks, size=n_forks)
        sample_parts = []
        for ix in chosen:
            fork = clean[int(ix)]
            sample_parts.append(rng.choice(fork, size=fork.size, replace=True))
        out[b] = float(np.median(np.concatenate(sample_parts)))
    return out


def hierarchical_bootstrap_speedup(
    baseline: Configuration,
    parallel: Configuration,
    is_throughput: bool,
    n_boot: int,
    rng: np.random.Generator,
) -> tuple[float, float]:
    base_forks = [np.asarray(x, dtype=float) for x in baseline.fork_values if x]
    par_forks = [np.asarray(x, dtype=float) for x in parallel.fork_values if x]
    if len(base_forks) < 2 or len(par_forks) < 2:
        return np.nan, np.nan
    ratios = np.empty(n_boot, dtype=float)
    for b in range(n_boot):
        base_ix = rng.integers(0, len(base_forks), size=len(base_forks))
        par_ix = rng.integers(0, len(par_forks), size=len(par_forks))
        base_sample = np.concatenate([
            rng.choice(base_forks[int(i)], size=base_forks[int(i)].size, replace=True)
            for i in base_ix
        ])
        par_sample = np.concatenate([
            rng.choice(par_forks[int(i)], size=par_forks[int(i)].size, replace=True)
            for i in par_ix
        ])
        base_med = float(np.median(base_sample))
        par_med = float(np.median(par_sample))
        if base_med <= 0 or par_med <= 0:
            ratios[b] = np.nan
        else:
            ratios[b] = par_med / base_med if is_throughput else base_med / par_med
    ratios = ratios[np.isfinite(ratios)]
    if ratios.size == 0:
        return np.nan, np.nan
    return tuple(float(x) for x in np.percentile(ratios, [2.5, 97.5]))


def cliffs_delta(a: Iterable[float], b: Iterable[float]) -> float:
    """Cliff's delta, positive when group A tends to have larger values."""
    aa = np.asarray(list(a), dtype=float)
    bb = np.asarray(list(b), dtype=float)
    if not aa.size or not bb.size:
        return np.nan
    # Pairwise comparison is fine for the small number of independent forks.
    diff = aa[:, None] - bb[None, :]
    return float((np.sum(diff > 0) - np.sum(diff < 0)) / diff.size)


def holm_adjust(p_values: list[float]) -> list[float]:
    """Holm-Bonferroni family-wise adjustment, preserving original order."""
    n = len(p_values)
    adjusted = [np.nan] * n
    valid = [(i, p) for i, p in enumerate(p_values) if p is not None and math.isfinite(p)]
    valid.sort(key=lambda item: item[1])
    running = 0.0
    m = len(valid)
    for rank, (original_idx, p) in enumerate(valid):
        candidate = min(1.0, (m - rank) * p)
        running = max(running, candidate)
        adjusted[original_idx] = running
    return adjusted


def run_omnibus_and_posthoc(
    grouped: list[tuple[str, np.ndarray]],
    family: str,
    context: dict[str, Any],
    alpha: float,
    omnibus_rows: list[dict[str, Any]],
    pairwise_rows: list[dict[str, Any]],
) -> None:
    valid = [(label, vals) for label, vals in grouped if len(vals) >= 2]
    if len(valid) < 2:
        return
    try:
        test = stats.kruskal(*(vals for _, vals in valid), nan_policy="omit")
        p = float(test.pvalue)
        stat = float(test.statistic)
    except (ValueError, FloatingPointError) as exc:
        p, stat = np.nan, np.nan
        reason = str(exc)
    else:
        reason = ""
    omnibus_rows.append({
        **context,
        "family": family,
        "test": "Kruskal-Wallis",
        "groups": "; ".join(label for label, _ in valid),
        "group_count": len(valid),
        "forks_per_group": "; ".join(f"{label}: {len(vals)}" for label, vals in valid),
        "statistic": stat,
        "p_value": p,
        "significant_at_alpha": bool(p < alpha) if math.isfinite(p) else False,
        "posthoc_run": bool(math.isfinite(p) and p < alpha),
        "note": reason or ("Post-hoc tests run only after a significant omnibus test."),
    })
    if not (math.isfinite(p) and p < alpha):
        return

    raw_rows: list[dict[str, Any]] = []
    for (name_a, a), (name_b, b) in itertools.combinations(valid, 2):
        try:
            test2 = stats.mannwhitneyu(a, b, alternative="two-sided", method="auto")
            p2, u_stat = float(test2.pvalue), float(test2.statistic)
        except (ValueError, FloatingPointError):
            p2, u_stat = np.nan, np.nan
        raw_rows.append({
            **context,
            "family": family,
            "group_a": name_a,
            "group_b": name_b,
            "n_forks_a": len(a),
            "n_forks_b": len(b),
            "test": "Mann-Whitney U (two-sided)",
            "u_statistic": u_stat,
            "p_value": p2,
            "cliffs_delta_a_minus_b": cliffs_delta(a, b),
            "delta_interpretation": (
                "Positive delta: A tends to have larger/slower latency than B; "
                "negative delta: A tends to have smaller/faster latency than B."
            ),
        })
    adjusted = holm_adjust([r["p_value"] for r in raw_rows])
    for row, p_adj in zip(raw_rows, adjusted):
        row["p_value_holm"] = p_adj
        row["significant_after_holm"] = bool(math.isfinite(p_adj) and p_adj < alpha)
        pairwise_rows.append(row)


def run_sequential_comparisons(
    grouped_configs: list[Configuration],
    baseline: Configuration,
    group_context: dict[str, Any],
    alpha: float,
    pairwise_rows: list[dict[str, Any]],
) -> None:
    rows: list[dict[str, Any]] = []
    base = baseline.fork_medians
    if len(base) < 2:
        return
    for config in grouped_configs:
        if config.strategy == "Sequential" or len(config.fork_medians) < 2:
            continue
        try:
            test = stats.mannwhitneyu(base, config.fork_medians, alternative="two-sided", method="auto")
            p, u = float(test.pvalue), float(test.statistic)
        except (ValueError, FloatingPointError):
            p, u = np.nan, np.nan
        rows.append({
            **group_context,
            "family": "parallel-vs-sequential",
            "group_a": "Sequential",
            "group_b": (
                f"{config.strategy} ({config.thread_count} threads)"
                if config.thread_count is not None else config.strategy
            ),
            "n_forks_a": len(base),
            "n_forks_b": len(config.fork_medians),
            "test": "Mann-Whitney U (two-sided)",
            "u_statistic": u,
            "p_value": p,
            "cliffs_delta_a_minus_b": cliffs_delta(base, config.fork_medians),
            "delta_interpretation": (
                "Positive delta: sequential fork medians tend to be slower than parallel; "
                "negative delta: sequential tends to be faster."
            ),
        })
    adjusted = holm_adjust([r["p_value"] for r in rows])
    for row, p_adj in zip(rows, adjusted):
        row["p_value_holm"] = p_adj
        row["significant_after_holm"] = bool(math.isfinite(p_adj) and p_adj < alpha)
        pairwise_rows.append(row)


def is_throughput_mode(mode: str) -> bool:
    return mode.strip().lower() in {"thrpt", "throughput"}


def build_derived_tables(
    configs: dict[str, Configuration],
    n_boot: int,
    seed: int,
    alpha: float,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, dict[str, dict[str, Any]]]:
    rng = np.random.default_rng(seed)
    summary_rows: list[dict[str, Any]] = []
    scalability_rows: list[dict[str, Any]] = []
    omnibus_rows: list[dict[str, Any]] = []
    pairwise_rows: list[dict[str, Any]] = []
    summary_by_id: dict[str, dict[str, Any]] = {}

    for config_id, config in configs.items():
        row = descriptive_statistics(config, n_boot, rng)
        row["config_id"] = config_id
        row["group_id"] = config.group_id
        summary_rows.append(row)
        summary_by_id[config_id] = row

    by_group: dict[str, list[tuple[str, Configuration]]] = defaultdict(list)
    for config_id, config in configs.items():
        by_group[config.group_id].append((config_id, config))

    for group_id, entries in by_group.items():
        group_configs = [c for _, c in entries]
        exemplar = group_configs[0]
        context = {
            "benchmark_class": exemplar.benchmark_class,
            "fixed_params": canonical_json(exemplar.base_params),
            "mode": exemplar.mode,
            "unit": exemplar.unit,
        }
        parallel = [c for c in group_configs if c.strategy != "Sequential" and c.thread_count is not None]
        baselines = [c for c in group_configs if c.strategy == "Sequential"]
        baseline = baselines[0] if baselines else None

        # RQ1: compare scheduling strategies at each equal worker count.
        by_thread: dict[int, list[Configuration]] = defaultdict(list)
        for config in parallel:
            by_thread[config.thread_count].append(config)
        for thread_count, same_thread in sorted(by_thread.items()):
            grouped = [(c.strategy, c.fork_medians) for c in same_thread]
            run_omnibus_and_posthoc(
                grouped,
                family=f"strategies-at-{thread_count}-threads",
                context={**context, "thread_count": thread_count},
                alpha=alpha,
                omnibus_rows=omnibus_rows,
                pairwise_rows=pairwise_rows,
            )

        # Scaling: compare thread-count configurations within each strategy.
        by_strategy: dict[str, list[Configuration]] = defaultdict(list)
        for config in parallel:
            by_strategy[config.strategy].append(config)
        for strategy, strategy_configs in by_strategy.items():
            grouped = [
                (f"{strategy} ({c.thread_count} threads)", c.fork_medians)
                for c in sorted(strategy_configs, key=lambda x: x.thread_count or -1)
            ]
            run_omnibus_and_posthoc(
                grouped,
                family=f"scaling-{strategy.lower().replace(' ', '-')}",
                context={**context, "strategy": strategy},
                alpha=alpha,
                omnibus_rows=omnibus_rows,
                pairwise_rows=pairwise_rows,
            )

        # Compare every parallel configuration to the common sequential baseline.
        if baseline is not None:
            run_sequential_comparisons(parallel, baseline, context, alpha, pairwise_rows)

        # Speedup and nominal thread efficiency against the sequential baseline.
        for config in parallel:
            sm = summary_by_id[canonical_json({
                "group_id": config.group_id,
                "strategy": config.strategy,
                "thread_count": config.thread_count,
            })]
            base_median = float(np.median(baseline.all_values)) if baseline is not None and baseline.all_values.size else np.nan
            par_median = float(np.median(config.all_values)) if config.all_values.size else np.nan
            throughput = is_throughput_mode(config.mode)
            if baseline is not None and base_median > 0 and par_median > 0:
                speedup = par_median / base_median if throughput else base_median / par_median
                ci_low, ci_high = hierarchical_bootstrap_speedup(
                    baseline, config, throughput, n_boot, rng
                )
            else:
                speedup = ci_low = ci_high = np.nan
            tc = config.thread_count
            scalability_rows.append({
                **context,
                "strategy": config.strategy,
                "thread_count": tc,
                "unit": config.unit,
                "parallel_median": par_median,
                "parallel_median_ci95_low": sm["median_bootstrap_ci95_low"],
                "parallel_median_ci95_high": sm["median_bootstrap_ci95_high"],
                "sequential_median": base_median,
                "speedup_vs_sequential": speedup,
                "speedup_bootstrap_ci95_low": ci_low,
                "speedup_bootstrap_ci95_high": ci_high,
                "nominal_thread_efficiency": speedup / tc if math.isfinite(speedup) and tc else np.nan,
                "independent_forks": len(config.fork_values),
                "sequential_forks": len(baseline.fork_values) if baseline else 0,
                "speedup_definition": (
                    "parallel throughput / sequential throughput" if throughput
                    else "sequential latency / parallel latency"
                ),
            })

    summary_df = pd.DataFrame(summary_rows)
    scalability_df = pd.DataFrame(scalability_rows)
    omnibus_columns = ["benchmark_class", "fixed_params", "mode", "unit", "thread_count", "strategy", "family", "test", "groups", "group_count", "forks_per_group", "statistic", "p_value", "significant_at_alpha", "posthoc_run", "note"]
    pairwise_columns = ["benchmark_class", "fixed_params", "mode", "unit", "thread_count", "strategy", "family", "group_a", "group_b", "n_forks_a", "n_forks_b", "test", "u_statistic", "p_value", "cliffs_delta_a_minus_b", "delta_interpretation", "p_value_holm", "significant_after_holm"]
    omnibus_df = pd.DataFrame(omnibus_rows).reindex(columns=omnibus_columns)
    pairwise_df = pd.DataFrame(pairwise_rows).reindex(columns=pairwise_columns)
    if not summary_df.empty:
        summary_df = summary_df.sort_values(["benchmark_class", "strategy", "thread_count"], na_position="first")
    if not scalability_df.empty:
        scalability_df = scalability_df.sort_values(["benchmark_class", "strategy", "thread_count"])
    return summary_df, scalability_df, omnibus_df, pairwise_df, summary_by_id


def slugify(value: str, max_len: int = 90) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("_ .")
    return (value or "benchmark")[:max_len]


def group_slug(config: Configuration) -> str:
    fixed = "_".join(f"{k}-{v}" for k, v in sorted(config.base_params.items()))
    return slugify(f"{config.benchmark_class}_{fixed}_{config.mode}")


def make_group_plots(
    configs: dict[str, Configuration],
    summary_df: pd.DataFrame,
    scalability_df: pd.DataFrame,
    out_dir: Path,
) -> list[dict[str, str]]:
    figures_dir = out_dir / "figures"
    figures_dir.mkdir(parents=True, exist_ok=True)
    generated: list[dict[str, str]] = []
    by_group: dict[str, list[Configuration]] = defaultdict(list)
    for config in configs.values():
        by_group[config.group_id].append(config)

    for group_id, group_configs in by_group.items():
        exemplar = group_configs[0]
        slug = group_slug(exemplar)
        short_benchmark = exemplar.benchmark_class.rsplit(".", 1)[-1]
        title = textwrap.fill(
            f"{short_benchmark} | {exemplar.mode} | {exemplar.unit} | fixed params: {canonical_json(exemplar.base_params)}",
            78,
        )

        # Distribution plot: one plotted observation is one independent JVM-fork median.
        plot_configs = sorted(
            group_configs,
            key=lambda c: (c.strategy == "Sequential", c.thread_count if c.thread_count is not None else 0, c.strategy),
        )
        values = [c.fork_medians for c in plot_configs]
        short_names = {
            "Dynamic chunking": "Dynamic",
            "Static partitioning": "Static",
            "Work stealing": "Steal",
            "Sequential": "Sequential",
        }
        labels = [
            f"{short_names.get(c.strategy, c.strategy)}\n{'seq' if c.thread_count is None else f'T={c.thread_count}'}"
            for c in plot_configs
        ]
        if any(len(v) for v in values):
            fig_w = max(10, min(18, 0.9 * len(labels) + 4))
            fig, ax = plt.subplots(figsize=(fig_w, 6.2))
            positions = np.arange(1, len(values) + 1)
            bp = ax.boxplot(values, positions=positions, patch_artist=True, showfliers=False, widths=0.58)
            for box in bp["boxes"]:
                box.set_alpha(0.22)
            rng = np.random.default_rng(DEFAULT_SEED)
            for x, vals in zip(positions, values):
                if len(vals):
                    jitter = rng.uniform(-0.09, 0.09, len(vals))
                    ax.scatter(np.full(len(vals), x) + jitter, vals, s=34, alpha=0.85, zorder=3)
            ax.set_xticks(positions)
            ax.set_xticklabels(labels, rotation=28, ha="right", fontsize=8)
            ax.set_ylabel(f"Fork-median {exemplar.unit}")
            ax.set_title("Latency/score distribution by configuration\n" + title)
            ax.grid(axis="y", alpha=0.25)
            ax.text(
                0.01, -0.19,
                "Each point = median of one independent JMH JVM fork; iterations within a fork are clustered.",
                transform=ax.transAxes, fontsize=8, va="top",
            )
            fig.tight_layout()
            path = figures_dir / f"{slug}_fork_distributions.png"
            fig.savefig(path, dpi=180, bbox_inches="tight")
            plt.close(fig)
            generated.append({"group_id": group_id, "kind": "fork_distributions", "path": str(path.relative_to(out_dir))})

        scale = scalability_df[scalability_df["benchmark_class"] == exemplar.benchmark_class].copy() if not scalability_df.empty else pd.DataFrame()
        if not scale.empty:
            scale = scale[scale["fixed_params"] == canonical_json(exemplar.base_params)]
            scale = scale[(scale["mode"] == exemplar.mode) & (scale["unit"] == exemplar.unit)]

        if not scale.empty:
            # Median latency/score against worker count.
            fig, ax = plt.subplots(figsize=(9.5, 5.8))
            for strategy, frame in scale.groupby("strategy"):
                frame = frame.sort_values("thread_count")
                ax.plot(frame["thread_count"], frame["parallel_median"], marker="o", linewidth=1.8, label=strategy)
                low = frame["parallel_median"] - frame["parallel_median_ci95_low"]
                high = frame["parallel_median_ci95_high"] - frame["parallel_median"]
                if np.all(np.isfinite(low)) and np.all(np.isfinite(high)):
                    ax.errorbar(frame["thread_count"], frame["parallel_median"], yerr=[low, high], fmt="none", capsize=3, alpha=0.7)
            ax.set_xlabel("Application worker threads")
            ax.set_ylabel(f"Median {exemplar.unit} (lower is better for average-time benchmarks)")
            ax.set_title("Latency/score scaling\n" + title)
            ax.grid(alpha=0.25)
            ax.legend()
            fig.tight_layout()
            path = figures_dir / f"{slug}_latency_scaling.png"
            fig.savefig(path, dpi=180, bbox_inches="tight")
            plt.close(fig)
            generated.append({"group_id": group_id, "kind": "latency_scaling", "path": str(path.relative_to(out_dir))})

            # Speedup against sequential baseline, with a nominal linear reference.
            valid_speed = scale[np.isfinite(scale["speedup_vs_sequential"])]
            if not valid_speed.empty:
                fig, ax = plt.subplots(figsize=(9.5, 5.8))
                for strategy, frame in valid_speed.groupby("strategy"):
                    frame = frame.sort_values("thread_count")
                    ax.plot(frame["thread_count"], frame["speedup_vs_sequential"], marker="o", linewidth=1.8, label=strategy)
                    lo = frame["speedup_vs_sequential"] - frame["speedup_bootstrap_ci95_low"]
                    hi = frame["speedup_bootstrap_ci95_high"] - frame["speedup_vs_sequential"]
                    if np.all(np.isfinite(lo)) and np.all(np.isfinite(hi)):
                        ax.errorbar(frame["thread_count"], frame["speedup_vs_sequential"], yerr=[lo, hi], fmt="none", capsize=3, alpha=0.7)
                max_tc = int(valid_speed["thread_count"].max())
                ideal_x = np.arange(1, max_tc + 1)
                ax.plot(ideal_x, ideal_x, linestyle="--", linewidth=1.2, label="Ideal linear speedup")
                ax.set_xlabel("Application worker threads")
                ax.set_ylabel("Speedup vs sequential baseline")
                ax.set_title("Scalability / speedup\n" + title)
                ax.grid(alpha=0.25)
                ax.legend()
                fig.tight_layout()
                path = figures_dir / f"{slug}_speedup.png"
                fig.savefig(path, dpi=180, bbox_inches="tight")
                plt.close(fig)
                generated.append({"group_id": group_id, "kind": "speedup", "path": str(path.relative_to(out_dir))})

                # Efficiency = speedup / requested worker-thread count (not core-weighted efficiency).
                fig, ax = plt.subplots(figsize=(9.5, 5.8))
                for strategy, frame in valid_speed.groupby("strategy"):
                    frame = frame.sort_values("thread_count")
                    ax.plot(frame["thread_count"], frame["nominal_thread_efficiency"] * 100, marker="o", linewidth=1.8, label=strategy)
                ax.axhline(100, linestyle="--", linewidth=1.0)
                ax.set_xlabel("Application worker threads")
                ax.set_ylabel("Nominal thread efficiency (%)")
                ax.set_title("Parallel efficiency = speedup / worker threads\n" + title)
                ax.grid(alpha=0.25)
                ax.legend()
                ax.text(
                    0.01, -0.18,
                    "This is thread-count efficiency; it is not heterogeneity-aware core-speed efficiency unless core speeds are calibrated.",
                    transform=ax.transAxes, fontsize=8, va="top",
                )
                fig.tight_layout()
                path = figures_dir / f"{slug}_efficiency.png"
                fig.savefig(path, dpi=180, bbox_inches="tight")
                plt.close(fig)
                generated.append({"group_id": group_id, "kind": "efficiency", "path": str(path.relative_to(out_dir))})

                hetero = valid_speed[np.isfinite(valid_speed.get("heterogeneity_adjusted_efficiency", np.nan))]
                if not hetero.empty:
                    fig, ax = plt.subplots(figsize=(9.5, 5.8))
                    for strategy, frame in hetero.groupby("strategy"):
                        frame = frame.sort_values("thread_count")
                        ax.plot(frame["thread_count"], frame["heterogeneity_adjusted_efficiency"] * 100, marker="o", linewidth=1.8, label=strategy)
                    ax.axhline(100, linestyle="--", linewidth=1.0)
                    ax.set_xlabel("Application worker threads")
                    ax.set_ylabel("Efficiency relative to calibrated core capacity (%)")
                    ax.set_title("Heterogeneity-aware core efficiency\n" + title)
                    ax.grid(alpha=0.25)
                    ax.legend()
                    fig.tight_layout()
                    path = figures_dir / f"{slug}_heterogeneous_efficiency.png"
                    fig.savefig(path, dpi=180, bbox_inches="tight")
                    plt.close(fig)
                    generated.append({"group_id": group_id, "kind": "heterogeneity_aware_efficiency", "path": str(path.relative_to(out_dir))})

    return generated


def parse_expected_counts(raw: str | None) -> set[int] | None:
    if raw is None or raw.strip().lower() in {"", "none", "off"}:
        return None
    result: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            result.update(range(int(start), int(end) + 1))
        else:
            result.add(int(part))
    return result


def build_audit(
    data: AnalysisData,
    configs: dict[str, Configuration],
    expected_counts: set[int] | None,
    metadata: dict[str, Any],
) -> tuple[list[str], pd.DataFrame]:
    notes = list(data.warnings)
    notes.extend(data.skipped_records)
    coverage_rows: list[dict[str, Any]] = []
    by_group: dict[str, list[Configuration]] = defaultdict(list)
    for config in configs.values():
        by_group[config.group_id].append(config)

    for group_configs in by_group.values():
        exemplar = group_configs[0]
        strategy_counts: dict[str, set[int]] = defaultdict(set)
        for c in group_configs:
            if c.strategy != "Sequential" and c.thread_count is not None:
                strategy_counts[c.strategy].add(c.thread_count)
        under_replicated = [
            f"{c.strategy} (T={c.thread_count if c.thread_count is not None else 'sequential'}: n={len(c.fork_values)})"
            for c in group_configs if len(c.fork_values) < 30
        ]
        if under_replicated:
            notes.append(
                f"{exemplar.benchmark_class}: fewer than 30 independent JVM forks for: "
                f"{'; '.join(under_replicated)}. The proposal's 30-repetition target is not established "
                "by counting nested measurement iterations as independent runs."
            )
        for strategy, observed in sorted(strategy_counts.items()):
            missing = sorted(expected_counts - observed) if expected_counts is not None else []
            coverage_rows.append({
                "benchmark_class": exemplar.benchmark_class,
                "fixed_params": canonical_json(exemplar.base_params),
                "strategy": strategy,
                "observed_thread_counts": ",".join(map(str, sorted(observed))),
                "expected_thread_counts": ",".join(map(str, sorted(expected_counts))) if expected_counts is not None else "not specified",
                "missing_thread_counts": ",".join(map(str, missing)),
                "coverage_complete": not missing if expected_counts is not None else np.nan,
            })
            if missing:
                notes.append(
                    f"{exemplar.benchmark_class} / {strategy}: missing expected worker-thread counts "
                    f"{', '.join(map(str, missing))}. Check whether these configurations are intentionally omitted."
                )
        if not any(c.strategy == "Sequential" for c in group_configs):
            notes.append(f"{exemplar.benchmark_class}: no sequential baseline found; speedup and efficiency cannot be calculated.")

    # JMH runtime metadata consistency and proposal-vs-observed JDK comparison.
    metadata_records = [m for c in configs.values() for m in c.metadata_records]
    for key in ["jmhVersion", "jdkVersion", "vmName", "vmVersion", "jvmArgs", "warmupIterations", "measurementIterations", "forks"]:
        values = {canonical_json(m.get(key)) for m in metadata_records if m.get(key) is not None}
        if len(values) > 1:
            notes.append(f"Inconsistent JMH metadata across records for {key}: {', '.join(sorted(values))}")

    observed_jdks = sorted({str(m.get("jdkVersion")) for m in metadata_records if m.get("jdkVersion") is not None})
    planned_jdk = (metadata.get("study") or {}).get("planned_jdk_version")
    if planned_jdk and observed_jdks and any(str(v).split(".")[0] != str(planned_jdk).split(".")[0] for v in observed_jdks):
        notes.append(
            f"JDK consistency check: metadata says planned JDK {planned_jdk}, while JSON records contain "
            f"{', '.join(observed_jdks)}. Confirm whether the proposal or experiment setup should be updated."
        )

    if not metadata.get("hardware") or not (metadata.get("hardware") or {}).get("cpu_model"):
        notes.append("CPU model is not present in JMH JSON and has not been supplied in metadata; add it to metadata_template.json.")
    for field_name in ["ram_gb", "os_name", "os_version", "power_mode", "temperature_logging", "cpu_affinity_controlled"]:
        if (metadata.get("hardware") or {}).get(field_name) in (None, ""):
            notes.append(f"Hardware/environment field '{field_name}' is not available; document it in metadata_template.json.")
    for field_name in ["run_order_randomized_or_interleaved", "background_apps_minimized", "machine_shared", "known_threats"]:
        section = "study" if field_name == "run_order_randomized_or_interleaved" else "validity"
        if (metadata.get(section) or {}).get(field_name) in (None, ""):
            notes.append(f"Experimental-validity field '{field_name}' is not available; document it in metadata_template.json.")

    # Unique notes, stable order.
    notes = list(dict.fromkeys(notes))
    return notes, pd.DataFrame(coverage_rows)


def write_metadata_template(path: Path) -> None:
    if not path.exists():
        path.write_text(json.dumps(METADATA_TEMPLATE, indent=2), encoding="utf-8")


def load_metadata(path: Path | None, out_dir: Path) -> dict[str, Any]:
    if path is not None:
        try:
            user_data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(user_data, dict):
                raise ValueError("metadata root must be a JSON object")
            metadata = user_data
        except Exception as exc:
            raise SystemExit(f"Could not read metadata file {path}: {exc}") from exc
    else:
        template_path = out_dir / "metadata_template.json"
        write_metadata_template(template_path)
        metadata = copy.deepcopy(METADATA_TEMPLATE)
    apply_summary_calibration(metadata)
    return metadata


def get_efficiency_core_count(hardware: dict[str, Any]) -> int | None:
    """Accept the current efficiency_core_count key and the legacy performance_core_count key."""
    value = hardware.get("efficiency_core_count")
    if value in (None, ""):
        value = hardware.get("performance_core_count")
    return parse_thread_count(value)


def apply_summary_calibration(metadata: dict[str, Any]) -> None:
    """Derive r from the two supplied single-core execution times when available.

    The user-facing time ratio is T_E / T_S. The model needs relative throughput
    r = (1/T_E) / (1/T_S) = T_S / T_E, so r is the reciprocal of that time ratio.
    """
    hardware = metadata.setdefault("hardware", {})
    if not isinstance(hardware, dict):
        raise ValueError("metadata.hardware must be a JSON object")
    t_super = safe_float(hardware.get("super_core_calibration_execution_time"))
    t_eff = safe_float(hardware.get("efficiency_core_calibration_execution_time"))
    if t_super is not None and t_eff is not None and t_super > 0 and t_eff > 0:
        time_ratio = t_eff / t_super
        throughput_ratio = t_super / t_eff
        hardware["core_calibration_execution_time_ratio_e_over_s"] = time_ratio
        hardware["core_speed_ratio_r"] = throughput_ratio


def read_calibration_run(path: Path, label: str) -> CalibrationRun:
    """Read one JMH JSON calibration export and require one comparable workload."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Could not read {label} calibration JSON {path}: {exc}") from exc
    records = payload if isinstance(payload, list) else [payload]
    grouped: dict[str, dict[str, Any]] = {}
    for idx, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        metric = record.get("primaryMetric") or {}
        if not isinstance(metric, dict):
            continue
        benchmark = str(record.get("benchmark", "")).strip()
        mode = str(record.get("mode", "unknown")).lower()
        unit = str(metric.get("scoreUnit", "unknown"))
        params = record.get("params") or {}
        if not isinstance(params, dict):
            params = {"params_value": params}
        params = {str(k): v for k, v in params.items()}
        signature = canonical_json({"benchmark": benchmark, "mode": mode, "unit": unit, "params": params})
        forks = extract_raw_forks(metric.get("rawData"))
        if not benchmark or not forks:
            continue
        group = grouped.setdefault(signature, {
            "benchmark": benchmark, "mode": mode, "unit": unit, "params": params,
            "fork_values": [], "scores": [], "environment": {}, "record_indices": []
        })
        group["fork_values"].extend(forks)
        score = safe_float(metric.get("score"))
        if score is not None:
            group["scores"].append(score)
        group["record_indices"].append(idx)
        for key in ("jmhVersion", "jdkVersion", "vmName", "vmVersion", "jvmArgs", "threads",
                    "forks", "warmupIterations", "warmupTime", "measurementIterations", "measurementTime"):
            if record.get(key) is not None:
                group["environment"].setdefault(key, set()).add(canonical_json(record.get(key)))

    if not grouped:
        raise ValueError(
            f"{path.name}: no JMH records with primaryMetric.rawData were found. "
            "Calibration requires rawData so fork-level variation can be retained."
        )
    if len(grouped) != 1:
        details = [f"{g['benchmark']} mode={g['mode']} params={canonical_json(g['params'])}" for g in grouped.values()]
        raise ValueError(
            f"{path.name}: expected exactly one calibration workload/parameter combination, found {len(grouped)}: "
            + "; ".join(details)
            + ". Run separate calibration files for each workload size or pass a file containing only the intended calibration."
        )
    group = next(iter(grouped.values()))
    if group["mode"] not in {"avgt", "average_time"}:
        raise ValueError(f"{path.name}: calibration mode is {group['mode']!r}; expected JMH average-time mode 'avgt'.")
    fork_values = group["fork_values"]
    medians = np.asarray([np.median(values) for values in fork_values if values], dtype=float)
    return CalibrationRun(
        label=label, path=path, benchmark=group["benchmark"], mode=group["mode"], unit=group["unit"],
        params=group["params"], fork_values=fork_values, fork_medians=medians,
        scores=group["scores"], environment=group["environment"],
    )


def prepare_core_calibration(
    super_path: Path | None,
    efficiency_path: Path | None,
    metadata: dict[str, Any],
    n_boot: int,
    seed: int,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any], list[str]]:
    """Compute the E/S execution-time ratio and model throughput ratio r.

    If JMH calibration files are supplied, use per-fork medians and a bootstrap
    CI. Otherwise use the two execution-time values stored in metadata (the
    current template contains the values provided by the user).
    """
    hardware = metadata.setdefault("hardware", {})
    notes: list[str] = []
    raw_rows: list[dict[str, Any]] = []
    info: dict[str, Any] = {
        "source": "metadata values",
        "super_core_file": None,
        "efficiency_core_file": None,
        "benchmark": "MatrixMultiplication.sequential (user supplied)",
        "mode": "not supplied",
        "unit": hardware.get("core_calibration_execution_time_unit", "not recorded"),
        "fixed_params": "not recorded",
        "super_core_forks": None,
        "efficiency_core_forks": None,
        "super_core_median_time": safe_float(hardware.get("super_core_calibration_execution_time")),
        "efficiency_core_median_time": safe_float(hardware.get("efficiency_core_calibration_execution_time")),
        "execution_time_ratio_e_over_s": safe_float(hardware.get("core_calibration_execution_time_ratio_e_over_s")),
        "throughput_ratio_r_efficiency_over_super": safe_float(hardware.get("core_speed_ratio_r")),
        "throughput_ratio_r_ci95_low": np.nan,
        "throughput_ratio_r_ci95_high": np.nan,
        "execution_time_ratio_e_over_s_ci95_low": np.nan,
        "execution_time_ratio_e_over_s_ci95_high": np.nan,
        "super_core_score": None,
        "efficiency_core_score": None,
        "placement_method_super": "java ... (default QoS / placement)",
        "placement_method_efficiency": "taskpolicy -c background",
    }

    if (super_path is None) != (efficiency_path is None):
        raise ValueError("Pass both --super-core-calibration and --efficiency-core-calibration, or neither.")

    if super_path is not None and efficiency_path is not None:
        super_run = read_calibration_run(super_path, "super-core")
        efficiency_run = read_calibration_run(efficiency_path, "efficiency-core")
        signature_super = (super_run.benchmark, super_run.mode, super_run.unit, canonical_json(super_run.params))
        signature_eff = (efficiency_run.benchmark, efficiency_run.mode, efficiency_run.unit, canonical_json(efficiency_run.params))
        if signature_super != signature_eff:
            raise ValueError(
                "The super-core and efficiency-core calibration files do not describe the same benchmark, mode, "
                "score unit, and params. Calibrations must change only the placement/QoS method.\n"
                f"Super: {signature_super}\nEfficiency: {signature_eff}"
            )
        for key in ("jdkVersion", "vmVersion", "jvmArgs", "threads", "warmupIterations", "measurementIterations"):
            a = super_run.environment.get(key, set())
            b = efficiency_run.environment.get(key, set())
            if a and b and a != b:
                notes.append(f"Core calibration environment differs for {key}: super={sorted(a)}, efficiency={sorted(b)}")

        t_super = float(np.median(super_run.fork_medians))
        t_eff = float(np.median(efficiency_run.fork_medians))
        if t_super <= 0 or t_eff <= 0:
            raise ValueError("Calibration medians must be positive to calculate a time/throughput ratio.")
        time_ratio = t_eff / t_super
        ratio_r = t_super / t_eff
        ci_low = ci_high = np.nan
        time_ci_low = time_ci_high = np.nan
        if len(super_run.fork_medians) >= 2 and len(efficiency_run.fork_medians) >= 2:
            rng = np.random.default_rng(seed)
            boot_r = np.empty(n_boot, dtype=float)
            for i in range(n_boot):
                s = rng.choice(super_run.fork_medians, size=len(super_run.fork_medians), replace=True)
                e = rng.choice(efficiency_run.fork_medians, size=len(efficiency_run.fork_medians), replace=True)
                e_med, s_med = float(np.median(e)), float(np.median(s))
                boot_r[i] = s_med / e_med if e_med > 0 else np.nan
            boot_r = boot_r[np.isfinite(boot_r)]
            if boot_r.size:
                ci_low, ci_high = np.percentile(boot_r, [2.5, 97.5])
                time_ci_low, time_ci_high = 1.0 / ci_high, 1.0 / ci_low
        else:
            notes.append("Core calibration has fewer than two independent JVM forks in at least one core class; no bootstrap CI was calculated.")

        info = {
            "source": "JMH rawData from the two calibration JSON files",
            "super_core_file": super_run.path.name,
            "efficiency_core_file": efficiency_run.path.name,
            "benchmark": super_run.benchmark,
            "mode": super_run.mode,
            "unit": super_run.unit,
            "fixed_params": canonical_json(super_run.params),
            "super_core_forks": len(super_run.fork_medians),
            "efficiency_core_forks": len(efficiency_run.fork_medians),
            "super_core_median_time": t_super,
            "efficiency_core_median_time": t_eff,
            "execution_time_ratio_e_over_s": time_ratio,
            "throughput_ratio_r_efficiency_over_super": ratio_r,
            "throughput_ratio_r_ci95_low": ci_low,
            "throughput_ratio_r_ci95_high": ci_high,
            "execution_time_ratio_e_over_s_ci95_low": time_ci_low,
            "execution_time_ratio_e_over_s_ci95_high": time_ci_high,
            "super_core_score": float(np.median(super_run.scores)) if super_run.scores else np.nan,
            "efficiency_core_score": float(np.median(efficiency_run.scores)) if efficiency_run.scores else np.nan,
            "placement_method_super": "default task QoS (no taskpolicy wrapper)",
            "placement_method_efficiency": "taskpolicy -c background",
        }
        for label, run in (("Super cores", super_run), ("Efficiency cores", efficiency_run)):
            for fork_idx, fork_median in enumerate(run.fork_medians, start=1):
                raw_rows.append({
                    "core_class": label, "source_file": run.path.name,
                    "fork_index_one_based": fork_idx,
                    "fork_median_execution_time": float(fork_median),
                    "measurement_iterations_in_fork": len(run.fork_values[fork_idx - 1]),
                    "score_unit": run.unit,
                })
        hardware["super_core_calibration_execution_time"] = t_super
        hardware["efficiency_core_calibration_execution_time"] = t_eff
        hardware["core_calibration_execution_time_unit"] = super_run.unit
        hardware["core_calibration_execution_time_ratio_e_over_s"] = time_ratio
        hardware["core_speed_ratio_r"] = ratio_r
        hardware["core_speed_ratio_measurement"] = "Calculated from the ratio of median JMH fork times: r = T_super / T_efficiency"
        hardware["core_calibration_source"] = f"{super_run.path.name}; {efficiency_run.path.name}"
        notes.append(
            "Core calibration derived from JMH fork medians. The execution-time ratio is T_E/T_S; "
            "the heterogeneous model uses its reciprocal, r = E-core throughput / super-core throughput = T_S/T_E."
        )
    else:
        apply_summary_calibration(metadata)
        t_super = safe_float(hardware.get("super_core_calibration_execution_time"))
        t_eff = safe_float(hardware.get("efficiency_core_calibration_execution_time"))
        if t_super is not None and t_eff is not None and t_super > 0 and t_eff > 0:
            notes.append("Core calibration currently uses the two user-supplied summary execution times only; there is no fork-level distribution or calibration confidence interval. Pass both calibration JSON files to calculate these from rawData.")
            info["super_core_median_time"] = t_super
            info["efficiency_core_median_time"] = t_eff
            info["execution_time_ratio_e_over_s"] = t_eff / t_super
            info["throughput_ratio_r_efficiency_over_super"] = t_super / t_eff
            info["unit"] = hardware.get("core_calibration_execution_time_unit", "not recorded")
            info["source"] = hardware.get("core_calibration_source", "metadata values")
        else:
            info["execution_time_ratio_e_over_s"] = np.nan
            info["throughput_ratio_r_efficiency_over_super"] = safe_float(hardware.get("core_speed_ratio_r"))
            notes.append("No core-class calibration values were supplied; heterogeneity-aware model will be skipped.")

    calibration_df = pd.DataFrame([info])
    raw_df = pd.DataFrame(raw_rows, columns=[
        "core_class", "source_file", "fork_index_one_based", "fork_median_execution_time",
        "measurement_iterations_in_fork", "score_unit"
    ])
    return calibration_df, raw_df, info, notes


def make_core_calibration_plot(calibration_raw_df: pd.DataFrame, calibration_info: dict[str, Any], out_dir: Path) -> dict[str, str] | None:
    if calibration_raw_df.empty:
        return None
    fig, ax = plt.subplots(figsize=(7.5, 5.2))
    order = ["Super cores", "Efficiency cores"]
    values = [
        calibration_raw_df.loc[calibration_raw_df["core_class"] == name, "fork_median_execution_time"].dropna().to_numpy()
        for name in order
    ]
    try:
        ax.boxplot(values, tick_labels=order, showfliers=True, widths=0.5)
    except TypeError:  # Matplotlib < 3.9
        ax.boxplot(values, labels=order, showfliers=True, widths=0.5)
    rng = np.random.default_rng(DEFAULT_SEED)
    for x, vals in enumerate(values, start=1):
        if len(vals):
            ax.scatter(x + rng.uniform(-0.07, 0.07, len(vals)), vals, s=34, zorder=3)
    ax.set_ylabel(f"Median JMH execution time per fork ({calibration_info.get('unit', 'unit not recorded')})")
    ratio = calibration_info.get("execution_time_ratio_e_over_s")
    r = calibration_info.get("throughput_ratio_r_efficiency_over_super")
    if safe_float(ratio) is not None and safe_float(r) is not None:
        ax.set_title(f"Core-class calibration: E/S time = {float(ratio):.3f}×; throughput r = {float(r):.3f}")
    else:
        ax.set_title("Core-class calibration by independent JVM fork")
    ax.grid(axis="y", alpha=0.25)
    ax.text(0.01, -0.2, "Each point represents one independent JVM fork median; lower execution time is faster.",
            transform=ax.transAxes, fontsize=8, va="top")
    fig.tight_layout()
    figures_dir = out_dir / "figures"
    figures_dir.mkdir(parents=True, exist_ok=True)
    path = figures_dir / "core_class_calibration.png"
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    return {"kind": "core_class_calibration", "path": str(path.relative_to(out_dir))}


def add_heterogeneity_efficiency(scalability_df: pd.DataFrame, metadata: dict[str, Any]) -> pd.DataFrame:
    """Add core-capacity-normalized efficiency when an independent r is supplied."""
    result = scalability_df.copy()
    result["heterogeneous_capacity_super_core_units"] = np.nan
    result["heterogeneity_adjusted_efficiency"] = np.nan
    hardware = metadata.get("hardware") or {}
    ratio_r = safe_float(hardware.get("core_speed_ratio_r"))
    super_cores = parse_thread_count(hardware.get("super_core_count"))
    efficiency_cores = get_efficiency_core_count(hardware)
    if ratio_r is None or ratio_r <= 0 or super_cores is None or efficiency_cores is None or result.empty:
        return result
    capacities = result["thread_count"].apply(
        lambda t: model_capacity(int(t), super_cores, efficiency_cores, ratio_r)
    )
    result["heterogeneous_capacity_super_core_units"] = capacities
    result["heterogeneity_adjusted_efficiency"] = result["speedup_vs_sequential"] / capacities
    return result


def model_capacity(thread_count: int, super_cores: int, efficiency_cores: int, ratio_r: float) -> float:
    """Capacity in super-core units assuming workers use super cores first, then E cores."""
    active_super = min(thread_count, super_cores)
    active_efficiency = min(max(thread_count - super_cores, 0), efficiency_cores)
    return float(active_super + active_efficiency * ratio_r)


def fit_amdahl_models(
    scalability_df: pd.DataFrame,
    metadata: dict[str, Any],
    out_dir: Path,
) -> tuple[pd.DataFrame, list[dict[str, str]]]:
    model_columns = [
        "benchmark_class", "fixed_params", "strategy", "super_core_count", "efficiency_core_count",
        "efficiency_to_super_core_throughput_ratio_r", "homogeneous_fitted_serial_fraction", "homogeneous_rmse",
        "heterogeneous_fitted_serial_fraction", "heterogeneous_rmse",
        "rmse_improvement_heterogeneous_minus_homogeneous", "thread_counts",
    ]
    hardware = metadata.get("hardware") or {}
    r = safe_float(hardware.get("core_speed_ratio_r"))
    super_cores = parse_thread_count(hardware.get("super_core_count"))
    efficiency_cores = get_efficiency_core_count(hardware)
    if r is None or r <= 0 or super_cores is None or efficiency_cores is None or scalability_df.empty:
        return pd.DataFrame(columns=model_columns), []

    rows: list[dict[str, Any]] = []
    figures: list[dict[str, str]] = []
    for (benchmark, fixed_params, strategy), frame in scalability_df.groupby(["benchmark_class", "fixed_params", "strategy"]):
        frame = frame[np.isfinite(frame["speedup_vs_sequential"])].sort_values("thread_count")
        if len(frame) < 2:
            continue
        ns = frame["thread_count"].astype(int).to_numpy()
        observed = frame["speedup_vs_sequential"].astype(float).to_numpy()
        hetero_cap = np.asarray([model_capacity(int(n), super_cores, efficiency_cores, r) for n in ns], dtype=float)
        homo_cap = ns.astype(float)

        def fit(capacity: np.ndarray) -> tuple[float, float, np.ndarray]:
            def loss(serial_fraction: float) -> float:
                predicted = 1.0 / (serial_fraction + (1.0 - serial_fraction) / capacity)
                return float(np.mean((observed - predicted) ** 2))
            result = minimize_scalar(loss, bounds=(0.0, 0.999999), method="bounded")
            serial = float(result.x)
            pred = 1.0 / (serial + (1.0 - serial) / capacity)
            rmse = float(np.sqrt(np.mean((observed - pred) ** 2)))
            return serial, rmse, pred

        homo_serial, homo_rmse, homo_pred = fit(homo_cap)
        hetero_serial, hetero_rmse, hetero_pred = fit(hetero_cap)
        rows.append({
            "benchmark_class": benchmark,
            "fixed_params": fixed_params,
            "strategy": strategy,
            "super_core_count": super_cores,
            "efficiency_core_count": efficiency_cores,
            "efficiency_to_super_core_throughput_ratio_r": r,
            "homogeneous_fitted_serial_fraction": homo_serial,
            "homogeneous_rmse": homo_rmse,
            "heterogeneous_fitted_serial_fraction": hetero_serial,
            "heterogeneous_rmse": hetero_rmse,
            "rmse_improvement_heterogeneous_minus_homogeneous": homo_rmse - hetero_rmse,
            "thread_counts": ",".join(map(str, ns)),
        })

        slug = slugify(f"amdahl_{benchmark}_{strategy}_{fixed_params}")
        fig, ax = plt.subplots(figsize=(8.5, 5.5))
        ax.scatter(ns, observed, s=45, label="Observed median speedup", zorder=3)
        ax.plot(ns, homo_pred, marker="s", linestyle="--", label=f"Homogeneous Amdahl (RMSE={homo_rmse:.3f})")
        ax.plot(ns, hetero_pred, marker="^", linestyle="-.", label=f"Heterogeneous Amdahl (RMSE={hetero_rmse:.3f})")
        ax.set_xlabel("Application worker threads")
        ax.set_ylabel("Speedup vs sequential baseline")
        ax.set_title(f"Amdahl model comparison\n{benchmark}\n{strategy}")
        ax.grid(alpha=0.25)
        ax.legend()
        ax.text(
            0.01, -0.2,
            f"Heterogeneous capacity assumes the first {super_cores} workers use super cores, then up to {efficiency_cores} workers use efficiency cores at r={r:g} (E-core throughput / super-core throughput).",
            transform=ax.transAxes, fontsize=8, va="top",
        )
        fig.tight_layout()
        path = out_dir / "figures" / f"{slug}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(path, dpi=180, bbox_inches="tight")
        plt.close(fig)
        figures.append({"kind": "amdahl_model_comparison", "path": str(path.relative_to(out_dir))})

    return pd.DataFrame(rows, columns=model_columns), figures


def metadata_table(configs: dict[str, Configuration], metadata: dict[str, Any]) -> pd.DataFrame:
    records = [m for c in configs.values() for m in c.metadata_records]
    rows: list[dict[str, Any]] = []
    keys = [
        ("JMH version", "jmhVersion"), ("JDK version", "jdkVersion"),
        ("VM name", "vmName"), ("VM version", "vmVersion"),
        ("JMH harness threads (top-level)", "jmhThreads"),
        ("JVM arguments", "jvmArgs"), ("JMH forks per record", "forks"),
        ("Warm-up iterations", "warmupIterations"), ("Warm-up time", "warmupTime"),
        ("Measurement iterations", "measurementIterations"), ("Measurement time", "measurementTime"),
        ("Measurement batch size", "measurementBatchSize"),
    ]
    for label, key in keys:
        values = sorted({safe_label(m.get(key)) for m in records if m.get(key) is not None})
        rows.append({"item": label, "value": "; ".join(values) if values else "Not recorded"})
    study = metadata.get("study") or {}
    for key, label in [
        ("title", "Study title"), ("planned_jdk_version", "Planned JDK version"),
        ("repetitions_target", "Target repetitions per configuration"),
        ("run_order_randomized_or_interleaved", "Run order randomized/interleaved"),
        ("workload_description", "Workload description"),
    ]:
        rows.append({"item": label, "value": safe_label(study.get(key)) if study.get(key) is not None else "Not recorded"})
    hardware = metadata.get("hardware") or {}
    for key, label in [
        ("cpu_model", "CPU model"), ("super_core_count", "Super-core count"),
        ("efficiency_core_count", "Efficiency-core count"),
        ("performance_core_count", "Legacy efficiency-core count field"),
        ("ram_gb", "RAM (GB)"),
        ("os_name", "Operating system"), ("os_version", "OS version"),
        ("power_mode", "Power mode"), ("plugged_in", "Plugged in"),
        ("cpu_affinity_controlled", "CPU affinity controlled"),
        ("temperature_logging", "Temperature logging"),
        ("core_speed_ratio_r", "Calibrated efficiency/super throughput ratio r (T_super/T_efficiency)"),
        ("super_core_calibration_execution_time", "Super-core sequential calibration execution time"),
        ("efficiency_core_calibration_execution_time", "Efficiency-core sequential calibration execution time"),
        ("core_calibration_execution_time_ratio_e_over_s", "Efficiency/super execution-time ratio (T_E/T_S)"),
        ("core_calibration_execution_time_unit", "Core-calibration score unit"),
        ("core_calibration_source", "Core-calibration source"),
        ("core_speed_ratio_measurement", "Core-speed ratio derivation"),
        ("core_counts_source", "Core-count source"),
    ]:
        rows.append({"item": label, "value": safe_label(hardware.get(key)) if hardware.get(key) is not None else "Not recorded"})
    validity = metadata.get("validity") or {}
    for key, label in [
        ("background_apps_minimized", "Background apps minimized"),
        ("machine_shared", "Machine shared with other workloads"),
        ("benchmark_order_recorded", "Benchmark order recorded"),
        ("load_imbalance_measured", "Load imbalance measured"),
        ("energy_measured", "Energy measured"),
        ("known_threats", "Known threats to validity"),
    ]:
        rows.append({"item": label, "value": safe_label(validity.get(key)) if validity.get(key) is not None else "Not recorded"})
    return pd.DataFrame(rows)


def format_num(value: Any, digits: int = 3) -> str:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(x):
        return "—"
    return f"{x:.{digits}f}"


def markdown_table(df: pd.DataFrame, columns: list[str], max_rows: int = 80) -> str:
    if df.empty:
        return "_No results available._"
    data = df[columns].head(max_rows).copy()
    headers = [str(c) for c in columns]
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for _, row in data.iterrows():
        vals = []
        for col in columns:
            val = row[col]
            if pd.isna(val):
                val = "—"
            elif isinstance(val, (float, np.floating)):
                val = f"{float(val):.3f}"
            text = str(val).replace("|", "\\|").replace("\n", " ")
            vals.append(text)
        lines.append("| " + " | ".join(vals) + " |")
    if len(df) > max_rows:
        lines.append(f"\n_Showing first {max_rows} of {len(df)} rows; see the CSV file for all rows._")
    return "\n".join(lines)


def make_report(
    out_dir: Path,
    data: AnalysisData,
    configs: dict[str, Configuration],
    summary_df: pd.DataFrame,
    scalability_df: pd.DataFrame,
    omnibus_df: pd.DataFrame,
    pairwise_df: pd.DataFrame,
    coverage_df: pd.DataFrame,
    audit_notes: list[str],
    metadata: dict[str, Any],
    figures: list[dict[str, str]],
    model_df: pd.DataFrame,
    calibration_df: pd.DataFrame,
    alpha: float,
    n_boot: int,
    seed: int,
    thread_param: str,
    expected_thread_counts: set[int] | None,
) -> None:
    now = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    total_forks = sum(len(c.fork_values) for c in configs.values())
    total_measurements = sum(int(c.all_values.size) for c in configs.values())
    input_lines = "\n".join(f"- `{p.name}`" for p in data.input_files)
    strategy_names = sorted({c.strategy for c in configs.values()})
    group_names = sorted({c.benchmark_class for c in configs.values()})

    # Executive overview based on median speedup; this is descriptive, not a significance claim.
    best_line = "No sequential-relative speedup could be calculated."
    if not scalability_df.empty:
        finite = scalability_df[np.isfinite(scalability_df["speedup_vs_sequential"])]
        if not finite.empty:
            best = finite.sort_values("speedup_vs_sequential", ascending=False).iloc[0]
            best_line = (
                f"Highest observed median speedup: **{best['strategy']} at {int(best['thread_count'])} threads**, "
                f"{best['speedup_vs_sequential']:.2f}× (95% hierarchical-bootstrap CI "
                f"[{format_num(best['speedup_bootstrap_ci95_low'])}×, {format_num(best['speedup_bootstrap_ci95_high'])}×]). "
                "This is the best observed configuration in these files, not proof that it is universally best."
            )

    setup = metadata_table(configs, metadata)
    report = [
        "# JMH empirical performance analysis",
        "",
        f"Generated: {now}  ",
        f"Script version: {SCRIPT_VERSION}",
        "",
        "## 1. Executive summary",
        "",
        f"- Input JSON files: **{len(data.input_files)}**",
        f"- JMH records encountered: **{data.record_count}**; records with usable raw measurements: **{data.usable_record_count}**; grouped configurations: **{len(configs)}**; skipped records: **{len(data.skipped_records)}**",
        f"- Benchmark groups: **{len(group_names)}**",
        f"- Strategies found: **{', '.join(strategy_names) if strategy_names else 'none'}**",
        f"- Independent JVM forks retained: **{total_forks}**",
        f"- Raw measurement iterations retained: **{total_measurements}**",
        f"- Statistical significance threshold: **α = {alpha:g}**",
        f"- Hierarchical bootstrap resamples: **{n_boot}**; random seed: **{seed}**",
        f"- Application worker-count parameter: **`params.{thread_param}`**",
        "",
        best_line,
        "",
        "## 2. Input files",
        "",
        input_lines or "_No input files._",
        "",
        "## 3. Experimental setup recorded in JMH / metadata",
        "",
        markdown_table(setup, ["item", "value"]),
        "",
        "### Interpretation of JMH fields",
        "",
        "- The top-level JMH `threads` field is the number of threads used by the JMH harness. The application worker count is read from `params.threadCount` (or the name passed with `--thread-param`). These are not interchangeable.",
        "- `primaryMetric.rawData` is preserved by fork. The outer list is treated as separate JVM forks; the measurements within each fork remain clustered.",
        "- The JMH aggregate `score` is retained for audit, but all distributional statistics are calculated from `rawData` rather than treating `score` as a repeated observation.",
        "",
        "## 4. Methodology and statistical treatment",
        "",
        "- **Descriptive statistics:** mean, standard deviation, median, quartiles, IQR, 95th percentile, min/max, and coefficient of variation.",
        "- **Confidence intervals:** 95% percentile intervals from a hierarchical bootstrap that resamples JVM forks, then measurement iterations within sampled forks. This preserves the nested structure better than treating all iterations as independent.",
        "- **Independent unit for hypothesis tests:** the median of each JVM fork. The 10 measurement iterations within a fork do not count as 10 independent JVM replications.",
        "- **Omnibus comparisons:** Kruskal–Wallis tests across strategy groups at a fixed worker count, and across worker counts within a strategy.",
        "- **Post-hoc comparisons:** two-sided Mann–Whitney U tests are run only when the corresponding Kruskal–Wallis test is significant; Holm correction is applied within each family.",
        "- **Sequential comparisons:** parallel configurations are also compared with the sequential baseline using two-sided Mann–Whitney U tests; Holm correction is applied across all parallel-vs-sequential comparisons within the benchmark/fixed-parameter group.",
        "- **Effect size:** Cliff's delta is reported alongside p-values. For latency, positive delta means group A tends to take longer (slower) than group B; negative means group A tends to be faster.",
        "- **Speedup:** for average-time/latency benchmarks, `sequential median / parallel median`; for throughput mode, `parallel throughput median / sequential throughput median`.",
        "- **Nominal thread efficiency:** `speedup / application worker thread count`. When independently calibrated core counts and core-speed ratio r are supplied, the script also computes heterogeneity-aware efficiency as `speedup / effective core capacity`, where effective capacity is expressed in super-core units.",
        "",
        "This follows the empirical-experimentation guidance to show distributions, report median and spread rather than only means, use non-parametric tests for potentially skewed timing data, report effect size and confidence intervals, and correct for multiple comparisons.",
        "",
        "## 5. Figures (visual results first)",
        "",
    ]
    if figures:
        for fig in figures:
            report.append(f"- [{fig['kind']}]({fig['path']})")
    else:
        report.append("_No figures could be generated from the available data._")
    report.extend([
        "",
        "The fork-distribution plot shows one point per independent JVM fork (the fork median), not one point per measurement iteration. Other plots show the median across raw measurements with hierarchical-bootstrap confidence intervals where available.",
        "",
        "## 6. Configuration-level descriptive results",
        "",
        markdown_table(
            summary_df,
            ["strategy", "thread_count", "independent_forks", "measurement_iterations_total", "mean", "standard_deviation", "median", "q1", "q3", "iqr", "p95", "median_bootstrap_ci95_low", "median_bootstrap_ci95_high", "unit"],
            max_rows=100,
        ),
        "",
        "Full results: `configuration_summary.csv`.",
        "",
        "## 7. Scalability results",
        "",
        markdown_table(
            scalability_df,
            ["strategy", "thread_count", "parallel_median", "sequential_median", "speedup_vs_sequential", "speedup_bootstrap_ci95_low", "speedup_bootstrap_ci95_high", "nominal_thread_efficiency", "heterogeneous_capacity_super_core_units", "heterogeneity_adjusted_efficiency", "unit"],
            max_rows=100,
        ),
        "",
        "Full results: `scalability.csv`.",
        "",
        "## 8. Hypothesis tests and effect sizes",
        "",
        "### Omnibus tests",
        "",
        markdown_table(
            omnibus_df,
            ["benchmark_class", "family", "groups", "statistic", "p_value", "significant_at_alpha", "posthoc_run"],
            max_rows=100,
        ),
        "",
        "### Pairwise tests (including Holm adjustment and Cliff's delta)",
        "",
        markdown_table(
            pairwise_df,
            ["benchmark_class", "family", "group_a", "group_b", "n_forks_a", "n_forks_b", "p_value", "p_value_holm", "significant_after_holm", "cliffs_delta_a_minus_b"],
            max_rows=120,
        ),
        "",
        "Full tables: `omnibus_tests.csv` and `pairwise_tests.csv`. A p-value is not the probability that a hypothesis is true; statistical significance does not by itself establish practical importance.",
        "",
        "## 9. Heterogeneous Amdahl model (optional)",
        "",
    ])
    if not model_df.empty:
        report.append(markdown_table(
            model_df,
            ["benchmark_class", "strategy", "efficiency_to_super_core_throughput_ratio_r", "homogeneous_fitted_serial_fraction", "homogeneous_rmse", "heterogeneous_fitted_serial_fraction", "heterogeneous_rmse", "rmse_improvement_heterogeneous_minus_homogeneous"],
            max_rows=100,
        ))
        report.append("")
        report.append("The heterogeneous model requires an independently calibrated `core_speed_ratio_r`, `super_core_count`, and `efficiency_core_count` (or the legacy `performance_core_count` key). Here r means efficiency-core throughput divided by super-core throughput, i.e. T_super/T_efficiency for the same sequential workload. The capacity model assumes workers use the super-core pool first and then the efficiency-core pool; this is a simplifying placement model, not measured per-thread core affinity.")
    else:
        report.append("Not fitted: provide both core-class calibration times (or both calibration JSONs), plus the actual super-core and efficiency-core counts. Do not estimate r from the parallel speedup observations being explained.")
    report.extend([
        "",
        "## 10. Super-core / efficiency-core calibration",
        "",
    ])
    if not calibration_df.empty and safe_float(calibration_df.iloc[0].get("throughput_ratio_r_efficiency_over_super")) is not None:
        report.append(markdown_table(
            calibration_df,
            ["source", "super_core_file", "efficiency_core_file", "benchmark", "mode", "unit", "fixed_params",
             "super_core_forks", "efficiency_core_forks", "super_core_median_time", "efficiency_core_median_time",
             "execution_time_ratio_e_over_s", "execution_time_ratio_e_over_s_ci95_low",
             "execution_time_ratio_e_over_s_ci95_high", "throughput_ratio_r_efficiency_over_super",
             "throughput_ratio_r_ci95_low", "throughput_ratio_r_ci95_high"],
            max_rows=10,
        ))
        report.append("")
        report.append("The supplied execution-time ratio is **T_E / T_S** (efficiency-core time divided by super-core time). The heterogeneous Amdahl model requires relative throughput, so it uses the reciprocal: **r = T_S / T_E = E-core throughput / super-core throughput**. A value r below 1 means one efficiency core provides less throughput than one super core.")
    else:
        report.append("No usable core-class calibration is available. The heterogeneous Amdahl model was not enabled.")
    report.extend([
        "",
        "The super-core calibration used the default launch policy; the efficiency-core calibration used `taskpolicy -c background`. This is a QoS placement method, not a per-thread affinity trace: macOS uses QoS together with workload and system conditions when deciding P/E placement. State this as a limitation. See Apple's explanation: https://developer.apple.com/news/?id=vk3m204o.",
        "",
        "## 11. Coverage, data quality, and threats to validity",
        "",
        "### Thread-count coverage",
        "",
        markdown_table(coverage_df, ["benchmark_class", "strategy", "observed_thread_counts", "expected_thread_counts", "missing_thread_counts", "coverage_complete"], max_rows=100),
        "",
        "### Notes and warnings",
        "",
    ])
    if audit_notes:
        report.extend(f"- {note}" for note in audit_notes)
    else:
        report.append("- No automatic data-quality warnings were raised.")
    report.extend([
        "",
        "### Important items not inferable from these JMH JSON files alone",
        "",
        "- CPU model, core topology, RAM, OS version, power mode, plugged-in state, temperature/thermal behavior, background activity, CPU affinity, and whether the machine was shared.",
        "- Whether benchmark configurations were actually randomized/interleaved in execution order.",
        "- Per-thread busy time/load imbalance and energy, unless these are supplied separately. Core-class speed calibration is supplied separately; the `taskpolicy -c background` command influences scheduling but does not itself record which cores actually executed each instruction.",
        "- Whether the benchmark code excludes I/O from the timed region and consumes results to prevent dead-code elimination; this requires code/harness inspection, not the result JSON.",
        "",
        "These items should be completed in `metadata_template.json` (or a copy passed with `--metadata`) and discussed as threats to validity. A single machine's results should not be generalized to all heterogeneous CPUs without qualification.",
        "",
        "## 12. Reproducibility",
        "",
        "Example command:",
        "```bash",
        "python analyze_jmh.py path/to/json_folder --out-dir analysis_report --metadata metadata.json",
        "```",
        "",
        f"The analysis used {n_boot} bootstrap resamples and seed {seed}. Expected worker counts for the coverage audit: {', '.join(map(str, sorted(expected_thread_counts))) if expected_thread_counts is not None else 'not specified'}. Record the script version, input filenames, metadata file, and command line when reproducing a report.",
        "",
    ])

    (out_dir / "report.md").write_text("\n".join(report), encoding="utf-8")


def save_csv(df: pd.DataFrame, path: Path) -> None:
    if df.empty:
        # Keep a useful empty file with a header rather than omitting the deliverable.
        df.to_csv(path, index=False)
    else:
        df.to_csv(path, index=False)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Analyze JMH JSON files and generate empirical-performance tables, statistics, and figures."
    )
    parser.add_argument("inputs", nargs="+", help="JMH JSON files, directories, or glob patterns")
    parser.add_argument("--out-dir", default="analysis_report", help="Output directory (default: analysis_report)")
    parser.add_argument("--metadata", type=Path, default=None, help="Optional JSON file with hardware/environment metadata")
    parser.add_argument("--super-core-calibration", type=Path, default=None, help="JMH JSON from the sequential run on super cores (without taskpolicy)")
    parser.add_argument("--efficiency-core-calibration", type=Path, default=None, help="JMH JSON from the sequential run with taskpolicy -c background")
    parser.add_argument("--thread-param", default=DEFAULT_THREAD_PARAM, help=f"JMH params key for application worker count (default: {DEFAULT_THREAD_PARAM})")
    parser.add_argument(
        "--expected-thread-counts", default="1-18,24",
        help="Expected worker counts for coverage audit; use 'none' to disable (default: 1-18,24, following the proposal)",
    )
    parser.add_argument("--bootstrap-resamples", type=int, default=DEFAULT_BOOTSTRAPS, help=f"Hierarchical bootstrap repetitions (default: {DEFAULT_BOOTSTRAPS})")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"Random seed for reproducible bootstrap (default: {DEFAULT_SEED})")
    parser.add_argument("--alpha", type=float, default=0.05, help="Significance threshold (default: 0.05)")
    parser.add_argument("--recursive", action="store_true", help="Search input directories recursively for JSON files")
    args = parser.parse_args()

    if args.bootstrap_resamples < 200:
        parser.error("--bootstrap-resamples should be at least 200 for a reasonably stable percentile interval")
    if not (0 < args.alpha < 1):
        parser.error("--alpha must be between 0 and 1")
    if (args.super_core_calibration is None) != (args.efficiency_core_calibration is None):
        parser.error("Pass both --super-core-calibration and --efficiency-core-calibration, or neither.")

    out_dir = Path(args.out_dir).expanduser().resolve()
    files = expand_inputs(args.inputs, recursive=args.recursive)
    files = [p for p in files if out_dir not in p.resolve().parents and p.resolve() != out_dir]
    excluded_paths = set()
    if args.metadata is not None:
        excluded_paths.add(args.metadata.expanduser().resolve())
    if args.super_core_calibration is not None:
        excluded_paths.add(args.super_core_calibration.expanduser().resolve())
        excluded_paths.add(args.efficiency_core_calibration.expanduser().resolve())
    files = [p for p in files if p.resolve() not in excluded_paths]
    if not files:
        parser.error("No input JSON files found. Pass file paths, a directory, or a glob pattern outside the output directory.")

    out_dir.mkdir(parents=True, exist_ok=True)
    metadata = load_metadata(args.metadata, out_dir)
    try:
        calibration_df, calibration_raw_df, calibration_info, calibration_notes = prepare_core_calibration(
            args.super_core_calibration.expanduser().resolve() if args.super_core_calibration else None,
            args.efficiency_core_calibration.expanduser().resolve() if args.efficiency_core_calibration else None,
            metadata, args.bootstrap_resamples, args.seed,
        )
    except ValueError as exc:
        parser.error(str(exc))
    expected = parse_expected_counts(args.expected_thread_counts)

    data = load_jmh_files(files, args.thread_param)
    if not data.configurations:
        print("No usable benchmark records found. Check the JSON files and primaryMetric.rawData.", file=sys.stderr)
        for warning in data.warnings + data.skipped_records:
            print(f"- {warning}", file=sys.stderr)
        return 2

    summary_df, scalability_df, omnibus_df, pairwise_df, _ = build_derived_tables(
        data.configurations,
        n_boot=args.bootstrap_resamples,
        seed=args.seed,
        alpha=args.alpha,
    )
    scalability_df = add_heterogeneity_efficiency(scalability_df, metadata)
    audit_notes, coverage_df = build_audit(data, data.configurations, expected, metadata)
    audit_notes.extend(calibration_notes)
    figures = make_group_plots(data.configurations, summary_df, scalability_df, out_dir)
    calibration_figure = make_core_calibration_plot(calibration_raw_df, calibration_info, out_dir)
    if calibration_figure:
        figures.append(calibration_figure)
    model_df, model_figures = fit_amdahl_models(scalability_df, metadata, out_dir)
    figures.extend(model_figures)

    save_csv(summary_df, out_dir / "configuration_summary.csv")
    save_csv(scalability_df, out_dir / "scalability.csv")
    save_csv(omnibus_df, out_dir / "omnibus_tests.csv")
    save_csv(pairwise_df, out_dir / "pairwise_tests.csv")
    save_csv(coverage_df, out_dir / "thread_count_coverage.csv")
    save_csv(metadata_table(data.configurations, metadata), out_dir / "experimental_setup.csv")
    save_csv(model_df, out_dir / "amdahl_model_comparison.csv")
    save_csv(calibration_df, out_dir / "core_calibration.csv")
    save_csv(calibration_raw_df, out_dir / "core_calibration_fork_measurements.csv")

    # Keep a flattened copy of the raw measurements, preserving fork and iteration IDs.
    raw_rows = []
    for config in data.configurations.values():
        for fork in config.forks:
            for iteration_index, value in enumerate(fork.values, start=1):
                raw_rows.append({
                    "source_file": fork.source_file,
                    "record_index_zero_based": fork.record_index,
                    "fork_index_zero_based": fork.fork_index,
                    "measurement_iteration_one_based": iteration_index,
                    "benchmark_class": config.benchmark_class,
                    "fixed_params": canonical_json(config.base_params),
                    "strategy": config.strategy,
                    "thread_count": config.thread_count,
                    "mode": config.mode,
                    "score_unit": config.unit,
                    "measurement_value": value,
                })
    raw_df = pd.DataFrame(raw_rows)
    save_csv(raw_df, out_dir / "raw_measurements.csv")

    make_report(
        out_dir, data, data.configurations, summary_df, scalability_df,
        omnibus_df, pairwise_df, coverage_df, audit_notes, metadata,
        figures, model_df, calibration_df, args.alpha, args.bootstrap_resamples, args.seed,
        args.thread_param, expected,
    )

    print(f"Analysis complete: {out_dir}")
    print(f"Input files: {len(files)} | JMH records: {data.record_count} | usable records: {data.usable_record_count} | configurations: {len(data.configurations)}")
    print(f"Independent JVM forks: {sum(len(c.fork_values) for c in data.configurations.values())}")
    print(f"Raw measurement iterations: {sum(int(c.all_values.size) for c in data.configurations.values())}")
    print(f"Report: {out_dir / 'report.md'}")
    print(f"Figures: {out_dir / 'figures'}")
    if safe_float(calibration_info.get("throughput_ratio_r_efficiency_over_super")) is not None:
        print(
            "Core calibration: "
            f"T_E/T_S={float(calibration_info['execution_time_ratio_e_over_s']):.6f}; "
            f"r=E-core throughput/super-core throughput={float(calibration_info['throughput_ratio_r_efficiency_over_super']):.6f}"
        )
    if args.metadata is None:
        print(f"Metadata template created: {out_dir / 'metadata_template.json'} (fill it in and rerun with --metadata)")
    if audit_notes:
        print(f"Audit notes: {len(audit_notes)} (see report.md)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
