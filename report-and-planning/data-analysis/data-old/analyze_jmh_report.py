#!/usr/bin/env python3
"""Compact JMH analysis for a short (6-7 page) heterogeneous-CPU report.

The script is based on the v1.1 analysis logic, but deliberately emits only
report-focused tables and figures. It keeps JVM forks as the independent
replicates; measurement iterations nested inside each fork are not treated as
independent observations for hypothesis tests.

Workload classification (automatic):
  Uniform:     matrixMultiplication, passwordHashing
  Non-uniform: mandelbrot, jsonParsing

Example:
  python analyze_jmh_report.py results/ \\
      --super-core-calibration results-p-cores.json \\
      --efficiency-core-calibration results-e-cores.json \\
      --out-dir report_analysis

Dependencies: numpy, pandas, matplotlib, scipy
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import re
import sys
import textwrap
from collections import defaultdict
from dataclasses import dataclass, field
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
except ImportError as exc:
    raise SystemExit(
        f"Missing dependency: {getattr(exc, 'name', 'a required package')}. "
        "Install with: pip install numpy pandas matplotlib scipy"
    ) from exc

VERSION = "2.1-report"
DEFAULT_SEED = 20261116
DEFAULT_BOOTSTRAPS = 4000
THREAD_PARAM = "threadCount"
SUPER_CORES_DEFAULT = 6
EFFICIENCY_CORES_DEFAULT = 12
WORKLOADS = {
    "matrixmultiplication": ("matrixMultiplication", "Uniform"),
    "passwordhashing": ("passwordHashing", "Uniform"),
    "mandelbrot": ("mandelbrot", "Non-uniform"),
    "jsonparsing": ("jsonParsing", "Non-uniform"),
}
STRATEGY_ORDER = ["Static", "Dynamic", "Work-stealing"]
STRATEGY_ALIASES = {
    "static": "Static",
    "dynamic": "Dynamic",
    "work-stealing": "Work-stealing",
    "sequential": "Sequential",
}


def clean_float(value: Any) -> float | None:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def parse_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        x = float(str(value).strip())
        return int(x) if math.isfinite(x) and x.is_integer() else None
    except (TypeError, ValueError):
        return None


def expand_inputs(items: Iterable[str], recursive: bool = False) -> list[Path]:
    found: list[Path] = []
    for raw in items:
        p = Path(raw).expanduser()
        if p.is_dir():
            found.extend(p.rglob("*.json") if recursive else p.glob("*.json"))
        elif any(c in raw for c in "*?["):
            found.extend(Path(x) for x in glob.glob(raw) if Path(x).is_file())
        elif p.is_file():
            found.append(p)
        else:
            print(f"WARNING: input not found: {raw}", file=sys.stderr)
    unique = {str(p.resolve()): p.resolve() for p in found if p.is_file()}
    return sorted(unique.values(), key=lambda x: str(x).lower())


def infer_workload(benchmark: str, filename: str) -> tuple[str, str]:
    text = normalize(benchmark + " " + filename)
    hits = [(len(alias), name, category) for alias, (name, category) in WORKLOADS.items() if alias in text]
    if hits:
        _, name, category = sorted(hits, reverse=True)[0]
        return name, category
    # Retain unknown workloads instead of guessing their workload category.
    class_name = benchmark.rsplit(".", 1)[0].rsplit(".", 1)[-1] if benchmark else Path(filename).stem
    return class_name or Path(filename).stem, "Unclassified"


def infer_strategy(benchmark: str) -> str:
    method = benchmark.rsplit(".", 1)[-1]
    t = normalize(method)
    if "sequential" in t or t in {"seq", "baseline", "singlethreaded"}:
        return "Sequential"
    if "worksteal" in t or "stealing" in t:
        return "Work-stealing"
    if "dynamic" in t or "chunking" in t:
        return "Dynamic"
    if "static" in t or "partition" in t:
        return "Static"
    return "Other: " + (method or "unknown")


def raw_forks(raw: Any) -> list[list[float]]:
    if not isinstance(raw, list):
        return []
    out: list[list[float]] = []
    for fork in raw:
        if isinstance(fork, list):
            vals = [clean_float(v) for v in fork]
            vals = [v for v in vals if v is not None]
            if vals:
                out.append(vals)
    return out


@dataclass
class Config:
    group_id: str
    workload: str
    category: str
    benchmark_class: str
    params: dict[str, Any]
    mode: str
    unit: str
    strategy: str
    thread_count: int | None
    forks: list[list[float]] = field(default_factory=list)
    source_files: set[str] = field(default_factory=set)
    env: list[dict[str, Any]] = field(default_factory=list)

    @property
    def fork_medians(self) -> np.ndarray:
        return np.asarray([np.median(f) for f in self.forks if f], dtype=float)

    @property
    def all_values(self) -> np.ndarray:
        return np.asarray([x for fork in self.forks for x in fork], dtype=float)

    @property
    def config_id(self) -> str:
        return canon({"group_id": self.group_id, "strategy": self.strategy, "thread_count": self.thread_count})


def load_configs(files: list[Path], thread_param: str) -> tuple[dict[str, Config], list[str], list[dict[str, Any]]]:
    configs: dict[str, Config] = {}
    warnings: list[str] = []
    setup_rows: list[dict[str, Any]] = []
    for path in files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            warnings.append(f"Could not parse {path.name}: {exc}")
            continue
        records = payload if isinstance(payload, list) else [payload]
        for idx, rec in enumerate(records):
            if not isinstance(rec, dict):
                warnings.append(f"{path.name}, record {idx}: not a JSON object")
                continue
            benchmark = str(rec.get("benchmark", "")).strip()
            metric = rec.get("primaryMetric") or {}
            forks = raw_forks(metric.get("rawData") if isinstance(metric, dict) else None)
            if not benchmark or not forks:
                warnings.append(f"{path.name}, record {idx}: missing benchmark or usable primaryMetric.rawData; skipped")
                continue
            workload, category = infer_workload(benchmark, path.name)
            strategy = infer_strategy(benchmark)
            benchmark_class = benchmark.rsplit(".", 1)[0] if "." in benchmark else benchmark
            params = rec.get("params") or {}
            if not isinstance(params, dict):
                params = {"params_value": params}
            params = {str(k): v for k, v in params.items()}
            thread_count = parse_int(params.get(thread_param))
            fixed_params = {k: v for k, v in params.items() if k != thread_param}
            mode = str(rec.get("mode", "unknown")).lower()
            unit = str(metric.get("scoreUnit", "unknown"))
            group_id = canon({
                "workload": workload,
                "benchmark_class": benchmark_class,
                "fixed_params": fixed_params,
                "mode": mode,
                "unit": unit,
            })
            cfg_id = canon({"group_id": group_id, "strategy": strategy, "thread_count": thread_count})
            if cfg_id not in configs:
                configs[cfg_id] = Config(
                    group_id, workload, category, benchmark_class, fixed_params,
                    mode, unit, strategy, thread_count,
                )
            cfg = configs[cfg_id]
            cfg.forks.extend(forks)
            cfg.source_files.add(path.name)
            env = {
                "source_file": path.name,
                "benchmark": benchmark,
                "jmh_version": rec.get("jmhVersion"),
                "jdk_version": rec.get("jdkVersion"),
                "vm_name": rec.get("vmName"),
                "vm_version": rec.get("vmVersion"),
                "jvm_args": canon(rec.get("jvmArgs", [])),
                "mode": mode,
                "unit": unit,
                "jmh_threads": rec.get("threads"),
                "forks_declared": rec.get("forks"),
                "warmup_iterations": rec.get("warmupIterations"),
                "warmup_time": rec.get("warmupTime"),
                "measurement_iterations": rec.get("measurementIterations"),
                "measurement_time": rec.get("measurementTime"),
            }
            cfg.env.append(env)
            setup_rows.append({**env, "workload": workload, "workload_type": category, "strategy": strategy,
                               "worker_threads": thread_count, "fixed_params": canon(fixed_params)})
    return configs, warnings, setup_rows


def bootstrap_median_ci(values: np.ndarray, n_boot: int, rng: np.random.Generator) -> tuple[float, float]:
    if len(values) < 2:
        return np.nan, np.nan
    n = len(values)
    samples = rng.choice(values, size=(n_boot, n), replace=True)
    medians = np.median(samples, axis=1)
    lo, hi = np.percentile(medians, [2.5, 97.5])
    return float(lo), float(hi)


def bootstrap_speedup_ci(base: np.ndarray, par: np.ndarray, throughput: bool,
                         n_boot: int, rng: np.random.Generator) -> tuple[float, float]:
    if len(base) < 2 or len(par) < 2:
        return np.nan, np.nan
    bs = rng.choice(base, size=(n_boot, len(base)), replace=True)
    ps = rng.choice(par, size=(n_boot, len(par)), replace=True)
    bm = np.median(bs, axis=1)
    pm = np.median(ps, axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = pm / bm if throughput else bm / pm
    ratio = ratio[np.isfinite(ratio)]
    if not len(ratio):
        return np.nan, np.nan
    lo, hi = np.percentile(ratio, [2.5, 97.5])
    return float(lo), float(hi)


def is_throughput(mode: str) -> bool:
    return mode in {"thrpt", "throughput"}


def match_baseline(cfg: Config, all_configs: dict[str, Config]) -> tuple[Config | None, str | None]:
    """Match a workload-specific sequential record using shared fixed params.

    Sequential records may omit strategy-only parameters (e.g. chunkSize).
    Every parameter present in the sequential baseline must match the parallel
    configuration. Baselines are never borrowed from a different workload.
    """
    candidates = []
    for other in all_configs.values():
        if other.strategy != "Sequential":
            continue
        if (other.workload, other.benchmark_class, other.mode, other.unit) != (
            cfg.workload, cfg.benchmark_class, cfg.mode, cfg.unit
        ):
            continue
        if not other.params:
            if cfg.params:
                continue  # parameter-free baselines cannot safely identify problem size
        if all(str(cfg.params.get(k)) == str(v) for k, v in other.params.items()):
            candidates.append(other)
    if len(candidates) == 1:
        return candidates[0], None
    if not candidates:
        return None, "No matching workload-specific sequential baseline"
    return None, f"Ambiguous sequential baseline ({len(candidates)} candidates)"


def summarize(configs: dict[str, Config], n_boot: int, seed: int) -> tuple[pd.DataFrame, dict[str, Config], dict[str, Config]]:
    rng = np.random.default_rng(seed)
    rows = []
    by_id = {c.config_id: c for c in configs.values()}
    # Avoid repeated baseline matching warnings in the summary builder.
    baseline_for: dict[str, Config] = {}
    baseline_errors: dict[str, str] = {}
    for cfg in configs.values():
        if cfg.strategy != "Sequential" and cfg.thread_count is not None:
            base, error = match_baseline(cfg, configs)
            if base:
                baseline_for[cfg.config_id] = base
            elif error:
                baseline_errors[cfg.config_id] = error
    for cfg in configs.values():
        fm = cfg.fork_medians
        if len(fm) == 0:
            continue
        q1, median, q3 = np.percentile(fm, [25, 50, 75])
        lo, hi = bootstrap_median_ci(fm, n_boot, rng)
        row = {
            "workload": cfg.workload,
            "workload_type": cfg.category,
            "benchmark_class": cfg.benchmark_class,
            "fixed_params": canon(cfg.params),
            "strategy": cfg.strategy,
            "thread_count": cfg.thread_count,
            "mode": cfg.mode,
            "unit": cfg.unit,
            "n_independent_forks": len(fm),
            "n_measurements_nested": int(sum(len(x) for x in cfg.forks)),
            "median": float(median),
            "mean_of_fork_medians": float(np.mean(fm)),
            "sd_of_fork_medians": float(np.std(fm, ddof=1)) if len(fm) > 1 else np.nan,
            "q1_fork_median": float(q1),
            "q3_fork_median": float(q3),
            "iqr_fork_median": float(q3 - q1),
            "median_ci95_low": lo,
            "median_ci95_high": hi,
            "source_files": ";".join(sorted(cfg.source_files)),
        }
        base = baseline_for.get(cfg.config_id)
        if base is not None:
            bm = base.fork_medians
            throughput = is_throughput(cfg.mode)
            if len(bm) and np.median(bm) > 0 and median > 0:
                speedup = float(median / np.median(bm) if throughput else np.median(bm) / median)
                slo, shi = bootstrap_speedup_ci(bm, fm, throughput, n_boot, rng)
            else:
                speedup, slo, shi = np.nan, np.nan, np.nan
            row.update({
                "sequential_baseline_median": float(np.median(bm)) if len(bm) else np.nan,
                "speedup_vs_sequential": speedup,
                "speedup_ci95_low": slo,
                "speedup_ci95_high": shi,
                "nominal_thread_efficiency": speedup / cfg.thread_count if cfg.thread_count else np.nan,
                "baseline_forks": len(bm),
            })
        else:
            row.update({"sequential_baseline_median": np.nan, "speedup_vs_sequential": np.nan,
                        "speedup_ci95_low": np.nan, "speedup_ci95_high": np.nan,
                        "nominal_thread_efficiency": np.nan, "baseline_forks": 0})
            if cfg.config_id in baseline_errors:
                row["baseline_note"] = baseline_errors[cfg.config_id]
        rows.append(row)
    out = pd.DataFrame(rows)
    if not out.empty:
        out = out.sort_values(["workload_type", "workload", "strategy", "thread_count"], na_position="first")
    return out, baseline_for, baseline_errors


def cliffs_delta(a: np.ndarray, b: np.ndarray) -> float:
    if len(a) == 0 or len(b) == 0:
        return np.nan
    diff = a[:, None] - b[None, :]
    return float((np.sum(diff > 0) - np.sum(diff < 0)) / diff.size)


def holm_adjust(p_values: list[float]) -> list[float]:
    valid = sorted([(i, p) for i, p in enumerate(p_values) if np.isfinite(p)], key=lambda x: x[1])
    result = [np.nan] * len(p_values)
    running = 0.0
    m = len(valid)
    for rank, (idx, p) in enumerate(valid):
        running = max(running, min(1.0, (m - rank) * p))
        result[idx] = running
    return result


def strategy_tests(configs: dict[str, Config], alpha: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    groups: dict[tuple[str, int], list[Config]] = defaultdict(list)
    for c in configs.values():
        if c.strategy in STRATEGY_ORDER and c.thread_count is not None:
            groups[(c.group_id, c.thread_count)].append(c)
    omnibus_rows, pair_rows = [], []
    for (group_id, tc), members in groups.items():
        members = [m for m in members if len(m.fork_medians) >= 2]
        if len(members) < 2:
            continue
        labels = [m.strategy for m in members]
        arrays = [m.fork_medians for m in members]
        try:
            kw = stats.kruskal(*arrays, nan_policy="omit")
            p_kw, h_kw = float(kw.pvalue), float(kw.statistic)
        except ValueError:
            p_kw, h_kw = np.nan, np.nan
        first = members[0]
        common = {"workload": first.workload, "workload_type": first.category,
                  "benchmark_class": first.benchmark_class, "fixed_params": canon(first.params),
                  "thread_count": tc}
        omnibus_rows.append({**common, "test": "Kruskal-Wallis", "groups": "; ".join(labels),
                             "h_statistic": h_kw, "p_value": p_kw,
                             "significant_at_0_05": bool(np.isfinite(p_kw) and p_kw < alpha),
                             "n_forks_per_group": "; ".join(f"{m.strategy}:{len(m.fork_medians)}" for m in members)})
        if not (np.isfinite(p_kw) and p_kw < alpha):
            continue
        raw_pairs = []
        for a, b in __import__("itertools").combinations(members, 2):
            test = stats.mannwhitneyu(a.fork_medians, b.fork_medians, alternative="two-sided", method="auto")
            raw_pairs.append({**common, "group_a": a.strategy, "group_b": b.strategy,
                              "n_forks_a": len(a.fork_medians), "n_forks_b": len(b.fork_medians),
                              "u_statistic": float(test.statistic), "p_value": float(test.pvalue),
                              "cliffs_delta_a_minus_b": cliffs_delta(a.fork_medians, b.fork_medians)})
        adjusted = holm_adjust([r["p_value"] for r in raw_pairs])
        for row, p_adj in zip(raw_pairs, adjusted):
            row["p_value_holm"] = p_adj
            row["significant_after_holm"] = bool(np.isfinite(p_adj) and p_adj < alpha)
            pair_rows.append(row)
    return pd.DataFrame(omnibus_rows), pd.DataFrame(pair_rows)


def core_calibration(super_path: Path | None, efficiency_path: Path | None,
                     n_boot: int, seed: int) -> tuple[pd.DataFrame, pd.DataFrame, float | None, list[str]]:
    warnings: list[str] = []
    empty = pd.DataFrame()
    if (super_path is None) != (efficiency_path is None):
        raise ValueError("Pass both --super-core-calibration and --efficiency-core-calibration, or neither.")
    if super_path is None:
        return empty, empty, None, ["No core calibration JSONs supplied; heterogeneous model comparison will be skipped."]

    def read_one(path: Path, label: str) -> tuple[dict[str, Any], list[list[float]]]:
        payload = json.loads(path.read_text(encoding="utf-8"))
        records = payload if isinstance(payload, list) else [payload]
        found = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            metric = rec.get("primaryMetric") or {}
            forks = raw_forks(metric.get("rawData") if isinstance(metric, dict) else None)
            if rec.get("benchmark") and forks:
                found.append((rec, metric, forks))
        if len(found) != 1:
            raise ValueError(f"{path.name}: expected one calibration benchmark with rawData; found {len(found)}")
        rec, metric, forks = found[0]
        return {"benchmark": rec.get("benchmark"), "mode": str(rec.get("mode", "unknown")).lower(),
                "unit": metric.get("scoreUnit", "unknown"), "params": rec.get("params") or {},
                "score": clean_float(metric.get("score")), "score_ci": metric.get("scoreConfidence"),
                "jmh": rec.get("jmhVersion"), "jdk": rec.get("jdkVersion"),
                "jvm": rec.get("vmVersion"), "jvm_args": rec.get("jvmArgs"),
                "warmup": (rec.get("warmupIterations"), rec.get("warmupTime")),
                "measurement": (rec.get("measurementIterations"), rec.get("measurementTime"))}, forks

    s_meta, s_forks = read_one(super_path, "super-core")
    e_meta, e_forks = read_one(efficiency_path, "efficiency-core")
    if (s_meta["benchmark"], s_meta["mode"], s_meta["unit"], canon(s_meta["params"])) != (
        e_meta["benchmark"], e_meta["mode"], e_meta["unit"], canon(e_meta["params"])
    ):
        raise ValueError("Calibration files must use the same benchmark, mode, unit and parameters; only launch/QoS method should differ.")
    if s_meta["mode"] not in {"avgt", "average_time"}:
        raise ValueError(f"Calibration JMH mode is {s_meta['mode']!r}; expected average-time mode 'avgt'.")
    for field_name in ("jdk", "jvm", "jvm_args", "warmup", "measurement"):
        if s_meta.get(field_name) != e_meta.get(field_name):
            warnings.append(f"Calibration environment differs between core classes for {field_name}.")
    sfm = np.asarray([np.median(f) for f in s_forks], dtype=float)
    efm = np.asarray([np.median(f) for f in e_forks], dtype=float)
    if not len(sfm) or not len(efm) or np.median(sfm) <= 0 or np.median(efm) <= 0:
        raise ValueError("Calibration fork medians must be positive.")
    ts, te = float(np.median(sfm)), float(np.median(efm))
    ratio_time, r = te / ts, ts / te
    rng = np.random.default_rng(seed)
    if len(sfm) >= 2 and len(efm) >= 2:
        b_s = rng.choice(sfm, size=(n_boot, len(sfm)), replace=True)
        b_e = rng.choice(efm, size=(n_boot, len(efm)), replace=True)
        b_r = np.median(b_s, axis=1) / np.median(b_e, axis=1)
        b_rt = 1 / b_r
        r_lo, r_hi = np.percentile(b_r, [2.5, 97.5])
        rt_lo, rt_hi = np.percentile(b_rt, [2.5, 97.5])
    else:
        r_lo = r_hi = rt_lo = rt_hi = np.nan
        warnings.append("Fewer than two independent forks in a calibration group; no bootstrap CI.")

    # The JMH scoreConfidence field in an exported record can be damaged by a
    # stale/incompatible export. We use rawData fork medians and explicitly flag
    # an interval that does not even contain its own primaryMetric.score.
    for label, meta in (("super-core", s_meta), ("efficiency-core", e_meta)):
        ci = meta.get("score_ci")
        score = meta.get("score")
        if isinstance(ci, list) and len(ci) == 2 and score is not None:
            low, high = clean_float(ci[0]), clean_float(ci[1])
            if low is not None and high is not None and not (low <= score <= high):
                warnings.append(f"{label} calibration: JMH scoreConfidence {ci} does not contain primaryMetric.score {score}; analysis uses rawData fork medians instead.")

    score_ratio = (e_meta["score"] / s_meta["score"]
                   if s_meta.get("score") and e_meta.get("score") and s_meta["score"] > 0 else np.nan)
    cal_rows = [{
        "benchmark": s_meta["benchmark"], "unit": s_meta["unit"],
        "super_core_forks": len(sfm), "efficiency_core_forks": len(efm),
        "super_core_median_time": ts, "efficiency_core_median_time": te,
        "execution_time_ratio_E_over_S": ratio_time,
        "primaryMetric_score_ratio_E_over_S": score_ratio,
        "primaryMetric_score_throughput_r": (1.0 / score_ratio) if np.isfinite(score_ratio) and score_ratio > 0 else np.nan,
        "execution_time_ratio_ci95_low": rt_lo, "execution_time_ratio_ci95_high": rt_hi,
        "efficiency_core_relative_throughput_r": r,
        "throughput_ratio_ci95_low": r_lo, "throughput_ratio_ci95_high": r_hi,
        "super_core_source": super_path.name, "efficiency_core_source": efficiency_path.name,
        "placement_super": "default QoS (no taskpolicy wrapper)",
        "placement_efficiency": "taskpolicy -c background",
    }]
    fork_rows = []
    for label, path, forks, medians in (("Super cores", super_path, s_forks, sfm),
                                        ("Efficiency cores", efficiency_path, e_forks, efm)):
        for idx, (fork, median) in enumerate(zip(forks, medians), start=1):
            fork_rows.append({"core_class": label, "source_file": path.name,
                              "fork_index": idx, "fork_median": float(median),
                              "iterations_in_fork": len(fork), "unit": s_meta["unit"]})
    return pd.DataFrame(cal_rows), pd.DataFrame(fork_rows), r, warnings


def model_capacity(t: int, r: float | None, super_cores: int, efficiency_cores: int) -> tuple[float, float]:
    total = super_cores + efficiency_cores
    homogeneous = float(min(max(t, 1), total))
    if r is None:
        return homogeneous, np.nan
    heterogeneous = float(min(t, super_cores) + min(max(t - super_cores, 0), efficiency_cores) * r)
    return homogeneous, max(1.0, heterogeneous)


def fit_serial_fraction(capacity: np.ndarray, speedups: np.ndarray) -> float:
    def objective(s: float) -> float:
        pred = 1.0 / (s + (1.0 - s) / capacity)
        return float(np.mean((speedups - pred) ** 2))
    result = minimize_scalar(objective, bounds=(0.0, 0.999999), method="bounded")
    return float(result.x)


def amdahl_cross_validation(summary: pd.DataFrame, r: float | None,
                            super_cores: int, efficiency_cores: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    model_rows, pred_rows = [], []
    if summary.empty or "speedup_vs_sequential" not in summary:
        return pd.DataFrame(), pd.DataFrame()
    valid = summary[np.isfinite(summary["speedup_vs_sequential"]) & summary["thread_count"].notna()]
    by_cols = ["workload", "workload_type", "benchmark_class", "fixed_params", "mode", "unit", "strategy"]
    for keys, frame in valid.groupby(by_cols, dropna=False):
        frame = frame.sort_values("thread_count")
        frame = frame.drop_duplicates("thread_count", keep="first")
        ts = frame["thread_count"].astype(int).to_numpy()
        ys = frame["speedup_vs_sequential"].astype(float).to_numpy()
        if len(ts) < 4 or len(set(ts)) < 4 or r is None:
            continue
        caps = [model_capacity(int(t), r, super_cores, efficiency_cores) for t in ts]
        c_h = np.asarray([x[0] for x in caps], dtype=float)
        c_he = np.asarray([x[1] for x in caps], dtype=float)
        yhat_h = np.full(len(ys), np.nan)
        yhat_he = np.full(len(ys), np.nan)
        for i in range(len(ys)):
            train = np.arange(len(ys)) != i
            if train.sum() < 3:
                continue
            sh = fit_serial_fraction(c_h[train], ys[train])
            she = fit_serial_fraction(c_he[train], ys[train])
            yhat_h[i] = 1.0 / (sh + (1.0 - sh) / c_h[i])
            yhat_he[i] = 1.0 / (she + (1.0 - she) / c_he[i])
            pred_rows.append({
                "workload": keys[0], "workload_type": keys[1], "benchmark_class": keys[2],
                "fixed_params": keys[3], "mode": keys[4], "unit": keys[5], "strategy": keys[6], "held_out_threads": int(ts[i]),
                "observed_speedup": float(ys[i]), "homogeneous_prediction": float(yhat_h[i]),
                "heterogeneous_prediction": float(yhat_he[i]),
                "homogeneous_abs_error": abs(float(ys[i] - yhat_h[i])),
                "heterogeneous_abs_error": abs(float(ys[i] - yhat_he[i])),
            })
        if np.all(np.isfinite(yhat_h)) and np.all(np.isfinite(yhat_he)):
            rmse_h = float(np.sqrt(np.mean((ys - yhat_h) ** 2)))
            rmse_he = float(np.sqrt(np.mean((ys - yhat_he) ** 2)))
            improvement = ((rmse_h - rmse_he) / rmse_h * 100) if rmse_h > 0 else np.nan
            model_rows.append({
                "workload": keys[0], "workload_type": keys[1], "benchmark_class": keys[2],
                "fixed_params": keys[3], "mode": keys[4], "unit": keys[5], "strategy": keys[6], "thread_count_points": len(ts),
                "homogeneous_LOO_CV_RMSE": rmse_h, "heterogeneous_LOO_CV_RMSE": rmse_he,
                "heterogeneous_RMSE_improvement_pct": improvement,
                "lower_CV_error_model": "Heterogeneous" if rmse_he < rmse_h else "Homogeneous",
            })
    return pd.DataFrame(model_rows), pd.DataFrame(pred_rows)


def choose_plot_profiles(configs: dict[str, Config]) -> dict[str, str]:
    """Choose the best-covered fixed-parameter profile for each workload's figures."""
    profiles: dict[str, list[Config]] = defaultdict(list)
    for cfg in configs.values():
        if cfg.strategy != "Sequential" and cfg.thread_count is not None:
            profiles[cfg.group_id].append(cfg)
    scored: dict[str, list[tuple[tuple[int, int, int], str]]] = defaultdict(list)
    for gid, members in profiles.items():
        workload = members[0].workload
        strategies = {m.strategy for m in members if m.strategy in STRATEGY_ORDER}
        threads = {m.thread_count for m in members}
        score = (len(strategies), len(threads), len(strategies) * len(threads))
        scored[workload].append((score, gid))
    return {workload: sorted(candidates, reverse=True)[0][1] for workload, candidates in scored.items()}


def make_speedup_figure(configs: dict[str, Config], summary: pd.DataFrame,
                        profiles: dict[str, str], r: float | None,
                        super_cores: int, efficiency_cores: int, out_dir: Path) -> Path | None:
    selected = [(w, gid) for w, gid in profiles.items() if any(c.group_id == gid for c in configs.values())]
    if not selected:
        return None
    category_order = {"Uniform": 0, "Non-uniform": 1, "Unclassified": 2}
    selected.sort(key=lambda x: (category_order.get(next((c.category for c in configs.values() if c.workload == x[0]), "Unclassified"), 2), x[0]))
    ncols = 2
    nrows = math.ceil(len(selected) / ncols)
    fig, axes = plt.subplots(nrows, ncols, figsize=(12, 4.1 * nrows), squeeze=False)
    for ax, (workload, gid) in zip(axes.flat, selected):
        members = [c for c in configs.values() if c.group_id == gid and c.strategy != "Sequential"]
        rows = summary[(summary["workload"] == workload) & (summary["benchmark_class"] == members[0].benchmark_class if members else False)]
        if members:
            params = canon(members[0].params)
            rows = rows[(rows["fixed_params"] == params) & (rows["mode"] == members[0].mode) & (rows["unit"] == members[0].unit)]
        for strategy in STRATEGY_ORDER:
            fr = rows[rows["strategy"] == strategy].sort_values("thread_count")
            fr = fr[np.isfinite(fr["speedup_vs_sequential"])]
            if fr.empty:
                continue
            ax.plot(fr["thread_count"], fr["speedup_vs_sequential"], marker="o", linewidth=1.7, label=strategy)
            lo = fr["speedup_vs_sequential"] - fr["speedup_ci95_low"]
            hi = fr["speedup_ci95_high"] - fr["speedup_vs_sequential"]
            if np.all(np.isfinite(lo)) and np.all(np.isfinite(hi)):
                ax.errorbar(fr["thread_count"], fr["speedup_vs_sequential"], yerr=[lo, hi], fmt="none", capsize=2, alpha=.7)
        tmax = int(rows["thread_count"].max()) if not rows.empty and rows["thread_count"].notna().any() else 0
        if tmax:
            xx = np.arange(1, tmax + 1)
            ax.plot(xx, np.minimum(xx, super_cores + efficiency_cores), linestyle="--", color="gray", alpha=.7, label="Ideal homogeneous capacity")
            if r is not None:
                cap = [model_capacity(int(t), r, super_cores, efficiency_cores)[1] for t in xx]
                ax.plot(xx, cap, linestyle=":", color="black", alpha=.8, label="Idealized heterogeneous capacity")
            ax.axvline(super_cores, linestyle="-.", color="gray", alpha=.5, linewidth=1)
            ax.axvline(super_cores + efficiency_cores, linestyle="-.", color="gray", alpha=.35, linewidth=1)
        cats = members[0].category if members else "Unclassified"
        ax.set_title(f"{workload} ({cats})", fontsize=10)
        ax.set_xlabel("Application worker threads")
        ax.set_ylabel("Speedup vs workload's sequential baseline")
        ax.grid(alpha=.22)
        ax.set_ylim(bottom=0)
    for ax in axes.flat[len(selected):]:
        ax.set_visible(False)
    handles, labels = axes.flat[0].get_legend_handles_labels()
    if handles:
        fig.legend(handles, labels, loc="lower center", bbox_to_anchor=(.5, .065), ncol=min(5, len(labels)), frameon=False)
    fig.suptitle("Scalability by workload (95% bootstrap CI across independent forks)", y=.995, fontsize=13)
    fig.text(.5, .015, "Vertical markers: 6 super cores and 18 total physical cores. Capacity curves are idealized references, not predictions of macOS thread placement.", ha="center", fontsize=8)
    fig.tight_layout(rect=[0, .13, 1, .96])
    path = out_dir / "figures" / "speedup_by_workload.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    return path


def choose_display_threads(available: list[int]) -> list[int]:
    if not available:
        return []
    chosen = []
    for target in (6, 18, 24):
        if available:
            nearest = min(available, key=lambda t: abs(t - target))
            if nearest not in chosen:
                chosen.append(nearest)
    return sorted(chosen)


def make_distribution_figure(configs: dict[str, Config], profiles: dict[str, str], out_dir: Path) -> Path | None:
    """Plot only parallel configurations, using independent per-workload y ranges.

    Sequential baselines are intentionally excluded because their much larger
    times flatten the parallel boxplots. They remain visible in the speedup
    figure and the report tables. Whiskers span the observed fork-median range
    (rather than 1.5 IQR) because each configuration usually has few forks.
    """
    selected = []
    for workload, gid in profiles.items():
        members = [c for c in configs.values() if c.group_id == gid]
        if members:
            selected.append((workload, gid, members))
    if not selected:
        return None
    category_order = {"Uniform": 0, "Non-uniform": 1, "Unclassified": 2}
    selected.sort(key=lambda x: (category_order.get(x[2][0].category, 2), x[0]))
    ncols, nrows = 2, math.ceil(len(selected) / 2)
    fig, axes = plt.subplots(nrows, ncols, figsize=(12, 4.4 * nrows), squeeze=False)
    rng = np.random.default_rng(DEFAULT_SEED)
    for ax, (workload, gid, members) in zip(axes.flat, selected):
        parallel = [c for c in members if c.strategy in STRATEGY_ORDER and c.thread_count is not None]
        available = sorted({int(c.thread_count) for c in parallel})
        show_threads = choose_display_threads(available)
        plot_configs = []
        for t in show_threads:
            # Keep a stable strategy order within each selected thread count.
            plot_configs.extend(sorted(
                [c for c in parallel if c.thread_count == t],
                key=lambda c: STRATEGY_ORDER.index(c.strategy),
            ))
        if not plot_configs:
            ax.set_visible(False)
            continue
        values = [c.fork_medians for c in plot_configs]
        positions = np.arange(1, len(values) + 1)
        ax.boxplot(
            values, positions=positions, widths=.62, showfliers=False, whis=(0, 100),
            boxprops={"linewidth": 1.35}, medianprops={"linewidth": 1.7},
            whiskerprops={"linewidth": 1.15}, capprops={"linewidth": 1.15},
        )
        for x, vals in zip(positions, values):
            if len(vals):
                ax.scatter(
                    np.full(len(vals), x) + rng.uniform(-.075, .075, len(vals)),
                    vals, s=34, alpha=.85, zorder=3,
                )
        abbreviations = {"Static": "S", "Dynamic": "D", "Work-stealing": "WS"}
        labels = [f"{abbreviations.get(c.strategy, c.strategy)}{c.thread_count}" for c in plot_configs]
        ax.set_xticks(positions)
        ax.set_xticklabels(labels, rotation=0, ha="center", fontsize=8)
        ax.set_title(f"{workload} ({members[0].category})", fontsize=10)
        ax.set_ylabel(f"Fork-median execution time ({members[0].unit})")
        # Each workload has its own scale; sequential baselines are deliberately
        # excluded, so the axis focuses on differences among parallel schedulers.
        finite = np.concatenate([v[np.isfinite(v)] for v in values if len(v)]) if any(len(v) for v in values) else np.array([])
        if len(finite):
            vmin, vmax = float(np.min(finite)), float(np.max(finite))
            span = vmax - vmin
            pad = max(span * .18, abs(vmin) * .025, 1e-9)
            ax.set_ylim(max(0, vmin - pad), vmax + pad)
        ax.grid(axis="y", alpha=.22)
        n_values = sorted({len(v) for v in values})
        n_label = str(n_values[0]) if len(n_values) == 1 else f"{min(n_values)}–{max(n_values)}"
        ax.text(.99, .98, f"forks/config: {n_label}", transform=ax.transAxes,
                ha="right", va="top", fontsize=8, color="dimgray")
    for ax in axes.flat[len(selected):]:
        ax.set_visible(False)
    fig.suptitle("Parallel execution-time distributions at selected thread counts", y=.995, fontsize=13)
    fig.text(.5, .015,
             "S = static; D = dynamic; WS = work-stealing; suffix = worker threads. "
             "Sequential baselines are shown in the speedup figure, not here.",
             ha="center", fontsize=8)
    fig.tight_layout(rect=[0, .05, 1, .96])
    path = out_dir / "figures" / "selected_fork_distributions.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    return path


def make_model_figure(model_df: pd.DataFrame, profiles: dict[str, str], out_dir: Path) -> Path | None:
    if model_df.empty:
        return None
    selected = []
    for workload, gid in profiles.items():
        members = model_df[model_df["workload"] == workload]
        if not members.empty:
            selected.append(workload)
    category_order = {"Uniform": 0, "Non-uniform": 1, "Unclassified": 2}
    selected = sorted(set(selected), key=lambda w: (category_order.get(str(model_df.loc[model_df.workload == w, "workload_type"].iloc[0]), 2), w))
    if not selected:
        return None
    nrows, ncols = math.ceil(len(selected) / 2), 2
    fig, axes = plt.subplots(nrows, ncols, figsize=(12, 4.1 * nrows), squeeze=False)
    for ax, workload in zip(axes.flat, selected):
        fr = model_df[model_df["workload"] == workload]
        # Prefer only the profile selected for the main speedup figure.
        gid = profiles.get(workload)
        # Recover by benchmark class / fixed params from the profile group id.
        # group id is canonical JSON, so parsing is safe and deterministic.
        if gid:
            info = json.loads(gid)
            fr = fr[(fr["benchmark_class"] == info["benchmark_class"])
                    & (fr["fixed_params"] == canon(info["fixed_params"]))
                    & (fr["mode"] == info["mode"])
                    & (fr["unit"] == info["unit"])]
        if fr.empty:
            ax.text(.5, .5, "Not enough thread counts for LOO-CV", ha="center", va="center", transform=ax.transAxes)
            ax.set_title(workload)
            continue
        strategies = [s for s in STRATEGY_ORDER if s in set(fr["strategy"])]
        x = np.arange(len(strategies))
        width = .36
        h = [float(fr.loc[fr["strategy"] == s, "homogeneous_LOO_CV_RMSE"].iloc[0]) for s in strategies]
        he = [float(fr.loc[fr["strategy"] == s, "heterogeneous_LOO_CV_RMSE"].iloc[0]) for s in strategies]
        ax.bar(x - width / 2, h, width, label="Homogeneous")
        ax.bar(x + width / 2, he, width, label="Heterogeneous")
        ax.set_xticks(x)
        ax.set_xticklabels(strategies, rotation=15, ha="right", fontsize=8)
        ax.set_ylabel("Leave-one-thread-count-out RMSE")
        cat = str(fr["workload_type"].iloc[0])
        ax.set_title(f"{workload} ({cat})", fontsize=10)
        ax.grid(axis="y", alpha=.22)
    for ax in axes.flat[len(selected):]:
        ax.set_visible(False)
    handles, labels = axes.flat[0].get_legend_handles_labels()
    if handles:
        fig.legend(handles, labels, loc="lower center", ncol=2, frameon=False)
    fig.suptitle("Amdahl model comparison using held-out thread counts (lower RMSE is better)", y=.995, fontsize=13)
    fig.tight_layout(rect=[0, .04, 1, .96])
    path = out_dir / "figures" / "amdahl_model_cv_rmse.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    return path


def make_calibration_figure(fork_df: pd.DataFrame, cal_df: pd.DataFrame, out_dir: Path) -> Path | None:
    if fork_df.empty or cal_df.empty:
        return None
    names = ["Super cores", "Efficiency cores"]
    values = [fork_df.loc[fork_df.core_class == n, "fork_median"].to_numpy() for n in names]
    if any(len(v) == 0 for v in values):
        return None
    fig, ax = plt.subplots(figsize=(6.8, 4.8))
    pos = [1, 2]
    ax.boxplot(
        values, positions=pos, widths=.5, showfliers=False, whis=(0, 100),
        boxprops={"linewidth": 1.4}, medianprops={"linewidth": 1.8},
        whiskerprops={"linewidth": 1.2}, capprops={"linewidth": 1.2},
    )
    rng = np.random.default_rng(DEFAULT_SEED)
    for x, vals in zip(pos, values):
        ax.scatter(np.full(len(vals), x) + rng.uniform(-.065, .065, len(vals)),
                   vals, s=48, zorder=3)
    row = cal_df.iloc[0]
    ax.set_xticks(pos)
    ax.set_xticklabels(names)
    # Core-class measurements differ by about 5x. A logarithmic axis preserves
    # both distributions and makes the ratio visually interpretable.
    ax.set_yscale("log")
    from matplotlib.ticker import FuncFormatter, LogLocator, NullFormatter
    ax.yaxis.set_major_locator(LogLocator(base=10, subs=(1.0, 2.0, 5.0)))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda y, _: f"{y:,.0f}"))
    ax.yaxis.set_minor_formatter(NullFormatter())
    all_vals = np.concatenate(values)
    ax.set_ylim(float(np.min(all_vals)) / 1.35, float(np.max(all_vals)) * 1.35)
    ax.set_ylabel(f"Median execution time per fork ({row['unit']}; log scale)")
    ax.set_title("Independent core-class calibration")
    ax.grid(axis="y", which="both", alpha=.22)
    rt = float(row["execution_time_ratio_E_over_S"])
    r = float(row["efficiency_core_relative_throughput_r"])
    ax.text(.025, .97, f"E/S time = {rt:.3f}×\nE-core relative throughput r = {r:.3f}",
            transform=ax.transAxes, ha="left", va="top", fontsize=9,
            bbox={"facecolor": "white", "edgecolor": "none", "alpha": .8, "pad": 3})
    fig.tight_layout()
    path = out_dir / "figures" / "core_calibration.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    return path


def select_key_rows(summary: pd.DataFrame, super_cores: int) -> pd.DataFrame:
    """Keep each workload baseline and configurations at/above the P-core boundary."""
    if summary.empty:
        return summary
    frame = summary.copy()
    mask = (frame["strategy"] == "Sequential") | (
        frame["thread_count"].notna() & (frame["thread_count"] >= super_cores)
    )
    cols = [
        "workload", "workload_type", "strategy", "thread_count", "median",
        "iqr_fork_median", "median_ci95_low", "median_ci95_high",
        "speedup_vs_sequential", "speedup_ci95_low", "speedup_ci95_high",
        "n_independent_forks", "unit", "fixed_params",
    ]
    return frame.loc[mask, cols].sort_values(
        ["workload_type", "workload", "strategy", "thread_count"], na_position="first"
    )


def cleanup_previous_outputs(out_dir: Path) -> None:
    """Remove stale files generated by this script, preserving user metadata and unknown files."""
    generated_tables = [
        # Earlier v2 exports (now redundant or superseded by compact tables).
        "key_results.csv", "strategy_omnibus.csv", "strategy_pairwise.csv",
        "amdahl_cv.csv", "amdahl_cv_predictions.csv", "core_calibration.csv",
        "core_calibration_forks.csv", "experimental_setup.csv", "figure_profiles.csv",
        # Current compact outputs, to avoid stale files when a later run has no
        # calibration/model comparison available.
        "report_results.csv", "strategy_tests_omnibus.csv", "strategy_tests_pairwise.csv",
        "amdahl_model_comparison.csv", "core_calibration_summary.csv", "report.md",
    ]
    for name in generated_tables:
        path = out_dir / name
        if path.is_file():
            path.unlink()
    figure_dir = out_dir / "figures"
    for name in ("core_calibration.png", "speedup_by_workload.png",
                 "selected_fork_distributions.png", "amdahl_model_cv_rmse.png"):
        path = figure_dir / name
        if path.is_file():
            path.unlink()


def md_table(df: pd.DataFrame, cols: list[str], max_rows: int = 40) -> str:
    if df.empty:
        return "_No comparable results available._"
    d = df.reindex(columns=cols).head(max_rows).copy()
    def fmt(v: Any) -> str:
        if pd.isna(v):
            return "—"
        if isinstance(v, (float, np.floating)):
            return f"{float(v):.3f}"
        return str(v).replace("|", "\\|")
    headers = list(d.columns)
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in d.itertuples(index=False, name=None):
        lines.append("| " + " | ".join(fmt(v) for v in row) + " |")
    if len(df) > max_rows:
        lines.append(f"\n_First {max_rows} rows shown; see CSV for all results._")
    return "\n".join(lines)


def write_metadata_template(path: Path) -> None:
    if path.exists():
        return
    template = {
        "cpu_model": "Apple M5 Pro (verify exact machine)",
        "super_core_count": SUPER_CORES_DEFAULT,
        "efficiency_core_count": EFFICIENCY_CORES_DEFAULT,
        "ram_gb": 24,
        "os_name": "macOS",
        "os_version": None,
        "power_mode": None,
        "plugged_in": None,
        "background_apps_minimized": None,
        "temperature_logged": None,
        "run_order_randomized_or_interleaved": None,
        "notes": "Fill in actual conditions; do not infer them from JMH JSON.",
    }
    path.write_text(json.dumps(template, indent=2), encoding="utf-8")


def read_metadata(path: Path | None, out_dir: Path) -> dict[str, Any]:
    if path:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Metadata file must contain a JSON object.")
        # Also accept the nested metadata layout generated by toolkit v1.1.
        if isinstance(data.get("hardware"), dict):
            merged = dict(data)
            hardware = dict(data["hardware"])
            for old, new in (("performance_core_count", "super_core_count"),):
                if old in hardware and new not in hardware:
                    hardware[new] = hardware[old]
            merged.update(hardware)
            return merged
        return data
    template_path = out_dir / "metadata_template.json"
    write_metadata_template(template_path)
    return json.loads(template_path.read_text(encoding="utf-8"))


def make_report(out_dir: Path, files: list[Path], configs: dict[str, Config], summary: pd.DataFrame,
                omnibus: pd.DataFrame, pairwise: pd.DataFrame, model_df: pd.DataFrame,
                cal_df: pd.DataFrame, warnings: list[str], profiles: dict[str, str],
                metadata: dict[str, Any], setup_rows: list[dict[str, Any]],
                bootstrap_n: int, seed: int, super_cores: int) -> None:
    workloads = sorted({c.workload for c in configs.values()})
    rows = []
    for w in workloads:
        cs = [c for c in configs.values() if c.workload == w]
        rows.append({
            "workload": w, "type": cs[0].category,
            "strategies": ", ".join(sorted({c.strategy for c in cs})),
            "thread counts": ", ".join(map(str, sorted({c.thread_count for c in cs if c.thread_count is not None}))),
            "profiles": len({c.group_id for c in cs}),
            "forks/config (min-max)": f"{min(len(c.fork_medians) for c in cs)}-{max(len(c.fork_medians) for c in cs)}",
        })
    # Compact report tables: separate each workload baseline and show only
    # speedup at the six-core boundary, full physical-core count, and oversubscription.
    baseline_table = summary[summary["strategy"] == "Sequential"].copy() if not summary.empty else pd.DataFrame()
    speedup_pivot_rows = []
    if not summary.empty:
        parallel_rows = summary[(summary["strategy"] != "Sequential") & summary["thread_count"].notna()]
        for (workload, category, strategy), frame in parallel_rows.groupby(["workload", "workload_type", "strategy"]):
            row = {"workload": workload, "type": category, "strategy": strategy}
            for tc in (6, 18, 24):
                vals = frame.loc[frame["thread_count"] == tc, "speedup_vs_sequential"]
                row[f"speedup_{tc}T"] = float(vals.iloc[0]) if len(vals) else np.nan
            speedup_pivot_rows.append(row)
    speedup_table = pd.DataFrame(speedup_pivot_rows)
    test_summary = omnibus[omnibus["thread_count"].isin([super_cores, 18, 24])].copy() if not omnibus.empty else pd.DataFrame()
    profile_rows = []
    for workload, gid in profiles.items():
        members = [c for c in configs.values() if c.group_id == gid]
        if members:
            profile_rows.append({
                "workload": workload, "type": members[0].category,
                "fixed parameters": canon(members[0].params), "mode": members[0].mode,
                "unit": members[0].unit,
                "strategies": ", ".join(sorted({c.strategy for c in members if c.strategy in STRATEGY_ORDER})),
                "thread counts": ", ".join(map(str, sorted({c.thread_count for c in members if c.thread_count is not None}))),
            })
    setup_df = pd.DataFrame(setup_rows)
    def unique_setup(column: str, transform=None) -> str:
        if setup_df.empty or column not in setup_df:
            return "not recorded"
        vals = []
        for val in setup_df[column].dropna().tolist():
            rendered = transform(val) if transform else str(val)
            if rendered not in vals:
                vals.append(rendered)
        return "; ".join(vals) if vals else "not recorded"
    setup_compact = pd.DataFrame([
        {"Setting": "JMH version", "Value": unique_setup("jmh_version")},
        {"Setting": "JDK version", "Value": unique_setup("jdk_version")},
        {"Setting": "JVM flags", "Value": unique_setup("jvm_args")},
        {"Setting": "JMH threads per fork", "Value": unique_setup("jmh_threads")},
        {"Setting": "Declared forks", "Value": unique_setup("forks_declared")},
        {"Setting": "Warm-up", "Value": unique_setup("warmup_iterations", lambda x: str(x)) + " × " + unique_setup("warmup_time")},
        {"Setting": "Measurement", "Value": unique_setup("measurement_iterations", lambda x: str(x)) + " × " + unique_setup("measurement_time")},
    ])
    figure_lines = []
    for path in sorted((out_dir / "figures").glob("*.png")):
        figure_lines.append(f"- `{path.relative_to(out_dir)}`")
    total_forks = sum(len(c.fork_medians) for c in configs.values())
    all_jdks = sorted({str(e.get("jdk_version")) for c in configs.values() for e in c.env if e.get("jdk_version")})
    meta_lines = [f"- CPU: {metadata.get('cpu_model', 'not supplied')}",
                  f"- Core configuration: {metadata.get('super_core_count', SUPER_CORES_DEFAULT)} super + {metadata.get('efficiency_core_count', EFFICIENCY_CORES_DEFAULT)} efficiency cores",
                  f"- RAM: {metadata.get('ram_gb', 'not supplied')} GB",
                  f"- OS: {metadata.get('os_name', 'not supplied')} {metadata.get('os_version') or ''}".strip(),
                  f"- JDK version(s) found in JMH JSON: {', '.join(all_jdks) if all_jdks else 'not recorded'}",
                  f"- Fork-level independent observations retained: {total_forks}"]
    lines = [
        "# Compact JMH analysis outputs", "",
        "This is an analysis aid, not a drafted project report. Outputs are intentionally limited to report-ready figures, compact result tables, statistical comparisons, model-comparison summary, and the metadata template. Raw measurements remain in the original JMH JSON inputs.", "",
        "## Workload coverage", "",
        md_table(pd.DataFrame(rows), ["workload", "type", "strategies", "thread counts", "profiles", "forks/config (min-max)"]), "",
        "**Interpretation of workload categories:** matrix multiplication and password hashing are classified as uniform; Mandelbrot and JSON parsing as non-uniform, following the experiment description supplied by the author. Analyze each kernel separately first. Do not pool their raw execution times. Use the category labels to organize the plots and discuss whether patterns are consistent across the two examples in each category; two workloads per category are not enough to claim a general category-wide effect.", "",
        "## Experimental setup details to report", "", *meta_lines, "",
        md_table(setup_compact, ["Setting", "Value"], max_rows=10), "",
        "Confirm the actual JDK/OS versions and execution conditions in `metadata_template.json`; JMH JSON cannot establish randomization, temperature, background load or actual per-thread P/E placement.", "",
        "## Fixed-parameter profiles used by the figures", "",
        md_table(pd.DataFrame(profile_rows), ["workload", "type", "fixed parameters", "mode", "unit", "strategies", "thread counts"], max_rows=10), "",
        "## Core calibration", "",
    ]
    if not cal_df.empty:
        lines.append(md_table(cal_df, ["super_core_forks", "efficiency_core_forks", "super_core_median_time", "efficiency_core_median_time", "execution_time_ratio_E_over_S", "execution_time_ratio_ci95_low", "execution_time_ratio_ci95_high", "efficiency_core_relative_throughput_r", "throughput_ratio_ci95_low", "throughput_ratio_ci95_high", "primaryMetric_score_ratio_E_over_S", "primaryMetric_score_throughput_r", "unit"]))
        lines.append("")
        lines.append("The model uses `r = T_super / T_efficiency` (relative E-core throughput), the reciprocal of the E/S execution-time ratio. The primaryMetric.score ratio is shown only as a cross-check; the reported calibration estimate is calculated from the median of independent fork medians. The calibration assumes the taskpolicy background-QoS run is representative of efficiency-core execution; it is not hardware affinity or a direct trace of the core used by each instruction.")
    else:
        lines.append("No calibration JSON pair supplied. The calibrated heterogeneous model and its comparison will be omitted.")
    lines += ["", "## Main results: representative thread counts", "",
        "Sequential baseline (median of independent fork medians):", "",
        md_table(baseline_table, ["workload", "median", "iqr_fork_median", "median_ci95_low", "median_ci95_high", "n_independent_forks", "unit"], max_rows=10), "",
        "Speedup relative to each workload's own sequential baseline:", "",
        md_table(speedup_table, ["workload", "type", "strategy", "speedup_6T", "speedup_18T", "speedup_24T"], max_rows=20), "",
        "`report_results.csv` contains sequential baselines plus all configurations at and above the super-core boundary, with median, IQR, bootstrap CI and speedup. The 6-thread point marks the super-core boundary; 18 threads uses all physical cores; 24 threads is oversubscription.", "",
        "## Statistical comparisons", "",
        "Kruskal–Wallis compares scheduling strategies at fixed workload, fixed parameters and worker count. When significant, pairwise Mann–Whitney U tests follow with Holm correction and Cliff's delta. Tests use one median per independent JVM fork, not each nested measurement iteration. The table below focuses on the super-core boundary, 18 threads and 24 threads. Full retained comparisons are in `strategy_tests_omnibus.csv` and `strategy_tests_pairwise.csv`.", "",
        md_table(test_summary, ["workload", "workload_type", "thread_count", "groups", "h_statistic", "p_value", "significant_at_0_05"], max_rows=20), "",
        "Pairwise details with adjusted p-values and Cliff's delta: `strategy_tests_pairwise.csv`.", "",
        "## Amdahl model comparison", "",
    ]
    if not model_df.empty:
        lines.append("The script compares homogeneous and heterogeneous models using leave-one-thread-count-out cross-validation. Lower RMSE indicates lower error on held-out thread-count configurations.")
        lines.append("")
        lines.append(md_table(model_df, ["workload", "strategy", "thread_count_points", "homogeneous_LOO_CV_RMSE", "heterogeneous_LOO_CV_RMSE", "heterogeneous_RMSE_improvement_pct", "lower_CV_error_model"], max_rows=40))
        lines.append("")
        lines.append("The compact model summary is also saved as `amdahl_model_comparison.csv`. Individual held-out predictions are not exported; they can be regenerated from the original JMH JSON inputs.")
    else:
        lines.append("Not enough matching sequential baselines, thread-count points or calibration information to evaluate the models. Check that each workload has its own sequential baseline, at least four thread-count points, and valid core calibration data.")
    lines += ["", "## Figure files", "", *figure_lines, "",
        "For the short report, prioritize: (1) `core_calibration.png`; (2) `speedup_by_workload.png`; and (3) `amdahl_model_cv_rmse.png`. Include `selected_fork_distributions.png` only if space permits. The calibration plot uses a logarithmic y-axis. The distribution figure excludes sequential baselines and uses an independent y range for each workload, so the parallel scheduler boxes are not compressed by the slower sequential time.", "",
        "## Data-quality notes and limitations", ""]
    if warnings:
        lines.extend(f"- {w}" for w in warnings)
    else:
        lines.append("- No automatic data-quality warnings were raised.")
    parallel_fork_counts = [len(cfg.fork_medians) for cfg in configs.values() if cfg.strategy != "Sequential" and cfg.thread_count is not None]
    if parallel_fork_counts and min(parallel_fork_counts) < 30:
        lines.append(f"- The smallest parallel configuration has {min(parallel_fork_counts)} independent JVM forks. Each fork contains nested measurement iterations; do not count those iterations as independent replicates. Confirm how the proposal's 'at least 30 repetitions' is operationalized (independent forks versus within-fork iterations) and report both counts explicitly.")
    no_baseline = summary[summary["speedup_vs_sequential"].isna() & (summary["strategy"] != "Sequential")] if not summary.empty else pd.DataFrame()
    if not no_baseline.empty:
        lines.append(f"- {len(no_baseline)} parallel configurations have no matching workload-specific sequential baseline; speedup/model comparisons for these are omitted.")
    lines += [
        "- The heterogeneous capacity curve assumes workers use the six super cores first, then up to twelve efficiency cores. macOS QoS does not guarantee this exact placement; interpret the curve as an idealized reference, not observed affinity.",
        "- The homogeneous capacity is capped at 18 physical cores. The 24-thread point is oversubscription, not 24 physical cores.",
        "- Load imbalance and per-thread core placement cannot be inferred from these JMH exports unless separately instrumented.",
        "- If several problem sizes/chunk sizes exist for one workload, every combination remains separate in the analysis. The figures select the fixed-parameter profile with the broadest strategy/thread-count coverage; state the selected values in the report using the profile table above.",
        "", "## Reproducibility", "",
        f"Script version: `{VERSION}`. Bootstrap resamples: `{bootstrap_n}`; seed: `{seed}`.",
        "Kept outputs: `report.md`, `metadata_template.json`, `report_results.csv`, `strategy_tests_omnibus.csv`, `strategy_tests_pairwise.csv`, `amdahl_model_comparison.csv` (when available), `core_calibration_summary.csv` (when available), and the report figures. The script does not export intermediate fork-level, metadata-per-record, or model-prediction CSVs; raw measurements remain in the original JSON files.",
        "Input files:", *[f"- `{p.name}`" for p in files], "",
    ]
    (out_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    p = argparse.ArgumentParser(description="Compact report-focused analysis of JMH JSON benchmark results.")
    p.add_argument("inputs", nargs="+", help="JMH JSON files, directories or glob patterns")
    p.add_argument("--out-dir", default="report_analysis", help="Output directory")
    p.add_argument("--metadata", type=Path, help="Optional JSON with actual machine/experiment metadata")
    p.add_argument("--super-core-calibration", type=Path, help="Sequential calibration JMH JSON, default QoS")
    p.add_argument("--efficiency-core-calibration", type=Path, help="Sequential calibration JMH JSON, taskpolicy -c background")
    p.add_argument("--thread-param", default=THREAD_PARAM, help=f"Application worker-count parameter (default: {THREAD_PARAM})")
    p.add_argument("--bootstrap-resamples", type=int, default=DEFAULT_BOOTSTRAPS)
    p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p.add_argument("--alpha", type=float, default=.05)
    p.add_argument("--recursive", action="store_true", help="Search input directories recursively")
    p.add_argument("--no-distribution-figure", action="store_true", help="Skip optional selected-fork distribution figure")
    args = p.parse_args()
    if args.bootstrap_resamples < 500:
        p.error("Use at least 500 bootstrap resamples.")
    if not 0 < args.alpha < 1:
        p.error("--alpha must be between 0 and 1")
    if (args.super_core_calibration is None) != (args.efficiency_core_calibration is None):
        p.error("Pass both core calibration JSON files, or neither.")

    out = args.out_dir.expanduser() if isinstance(args.out_dir, Path) else Path(args.out_dir).expanduser()
    out = out.resolve()
    files = expand_inputs(args.inputs, args.recursive)
    excluded = set()
    if args.metadata:
        excluded.add(args.metadata.expanduser().resolve())
    if args.super_core_calibration:
        excluded.add(args.super_core_calibration.expanduser().resolve())
        excluded.add(args.efficiency_core_calibration.expanduser().resolve())
    files = [f for f in files if f.resolve() not in excluded and out not in f.resolve().parents]
    if not files:
        p.error("No main JMH JSON inputs found.")
    out.mkdir(parents=True, exist_ok=True)
    cleanup_previous_outputs(out)
    try:
        configs, warnings, setup_rows = load_configs(files, args.thread_param)
        if not configs:
            p.error("No benchmark records with primaryMetric.rawData were found.")
        cal_df, cal_forks, r, cal_warnings = core_calibration(
            args.super_core_calibration, args.efficiency_core_calibration,
            args.bootstrap_resamples, args.seed,
        )
        warnings.extend(cal_warnings)
        metadata = read_metadata(args.metadata, out)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        p.error(str(exc))

    s_core = parse_int(metadata.get("super_core_count")) or SUPER_CORES_DEFAULT
    e_core = parse_int(metadata.get("efficiency_core_count")) or EFFICIENCY_CORES_DEFAULT
    summary, baseline_for, baseline_errors = summarize(configs, args.bootstrap_resamples, args.seed)
    omnibus, pairwise = strategy_tests(configs, args.alpha)
    model_df, model_pred = amdahl_cross_validation(summary, r, s_core, e_core)
    profiles = choose_plot_profiles(configs)
    found_workloads = {c.workload for c in configs.values()}
    expected_names = {entry[0] for entry in WORKLOADS.values()}
    missing_names = sorted(expected_names - found_workloads)
    if missing_names:
        warnings.append("Expected four named workloads (matrixMultiplication, passwordHashing, mandelbrot, jsonParsing); not found in current input: " + ", ".join(missing_names))
    for c in configs.values():
        if c.category == "Unclassified":
            warnings.append(f"Could not infer uniform/non-uniform category for workload '{c.workload}'. Check benchmark/package or JSON filename.")
            break


    fig_paths = []
    if not cal_forks.empty:
        path = make_calibration_figure(cal_forks, cal_df, out)
        if path: fig_paths.append(path)
    for path in [make_speedup_figure(configs, summary, profiles, r, s_core, e_core, out)]:
        if path: fig_paths.append(path)
    if not args.no_distribution_figure:
        path = make_distribution_figure(configs, profiles, out)
        if path: fig_paths.append(path)
    path = make_model_figure(model_df, profiles, out)
    if path: fig_paths.append(path)

    # Export only the compact data needed to write/check the report. Raw fork
    # measurements already remain available in the input JMH JSON files.
    report_results = select_key_rows(summary, s_core)
    report_omnibus = omnibus[omnibus["thread_count"] >= s_core].copy() if not omnibus.empty else omnibus
    report_pairwise = pairwise[pairwise["thread_count"] >= s_core].copy() if not pairwise.empty else pairwise
    report_results.to_csv(out / "report_results.csv", index=False)
    report_omnibus.to_csv(out / "strategy_tests_omnibus.csv", index=False)
    report_pairwise.to_csv(out / "strategy_tests_pairwise.csv", index=False)
    if not model_df.empty:
        model_df.to_csv(out / "amdahl_model_comparison.csv", index=False)
    if not cal_df.empty:
        cal_df.to_csv(out / "core_calibration_summary.csv", index=False)
    make_report(out, files, configs, summary, omnibus, pairwise, model_df, cal_df,
                warnings, profiles, metadata, setup_rows, args.bootstrap_resamples, args.seed, s_core)

    print(f"Compact analysis complete: {out}")
    print(f"Main JSON files: {len(files)} | configurations: {len(configs)} | workloads: {len({c.workload for c in configs.values()})}")
    print(f"Independent JVM forks: {sum(len(c.fork_medians) for c in configs.values())}")
    if r is not None:
        print(f"Core calibration: E/S execution-time ratio={1/r:.6f}; relative E-core throughput r={r:.6f}")
    print(f"Report summary: {out / 'report.md'}")
    print(f"Figures: {out / 'figures'}")
    print(f"Warnings: {len(warnings)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
