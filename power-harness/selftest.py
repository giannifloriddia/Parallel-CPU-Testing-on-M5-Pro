#!/usr/bin/env python3
"""Offline self-test for the power harness. No sudo, no benchmark runs needed.

Generates synthetic powermetrics-style captures (real M5-Pro plist structure:
processor.cpu_power + S/P0/P1 clusters with per-cpu dvfm activity) with KNOWN
ground truth for one fake combination, runs parse_powermetrics.py +
join_power_results.py against them, and checks the derived numbers (phases,
mean power, joules, J/op, perf/W, cluster estimates) against expected values.

Usage:
    python3 power-harness/selftest.py            # runs in a temp dir, cleans up
"""
from __future__ import annotations

import csv
import json
import math
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HARNESS = Path(__file__).resolve().parent
INTERVAL_MS = 500
DT = INTERVAL_MS / 1000.0
T0 = 1000.0            # synthetic meter_start (unix time)
JAVA_START, JAVA_END = 1001.0, 1009.0
# JMH prints warmup/measurement markers AFTER each iteration COMPLETES:
# java starts at 1001; 3 warmup iterations complete at 1002/1003/1004;
# 5 measurement iterations complete at 1005..1009; java exits at 1009.
# (power/workload phases: pre < 1001, warmup < 1004, meas <= 1009, post)
WARMUP_TS = [1002.0, 1003.0, 1004.0]
MEAS_TS = [1005.0, 1006.0, 1007.0, 1008.0, 1009.0]
ELAPSED_NS = INTERVAL_MS * 1_000_000

# ground truth (totals in mW)
P_PRE, P_WARM, P_MEAS, P_POST = 300, 2200, 4000, 500
T_OP_MS = 250.0
N_SAMPLES = 26
# synthetic activity: S-Cluster = 5 Super cores (fast), P0+P1 = 10 slow cores;
# single dvfm state at 1000 MHz: used_ns per cpu per 500 ms sample
USED_FAST_NS = 200_000_000   # 40% busy per fast core
USED_SLOW_NS = 50_000_000    # 10% busy per slow core
EXPECTED = {
    # fast used: 5 x 200ms = 1000 ms; slow used: 10 x 50ms = 500 ms per sample
    "act_share_slow": 500 / 1500,          # 1/3 (time-based)
    "fw3_share_slow": (10 * 1000**3 * USED_SLOW_NS) /
                      (10 * 1000**3 * USED_SLOW_NS + 5 * 1000**3 * USED_FAST_NS),  # 1/3
    "idle_before_w": 0.30,
    "idle_after_w": 0.32,
}


def plist_stream(path: Path, samples):
    parts = [plistlib.dumps(s) for s in samples]
    path.write_bytes(b"\x00".join(parts) + b"\x00")


def make_sample(total_mw: int, used_ns: int):
    """One powermetrics sample in the real Mac17,9 plist structure."""
    def cpu(i):
        return {"cpu": i, "freq_hz": 1.5e9, "idle_ns": ELAPSED_NS - used_ns,
                "idle_ratio": 1 - used_ns / ELAPSED_NS, "down_ns": 0, "down_ratio": 0.0,
                "dvfm_states": [{"freq": 1000, "used_ns": used_ns,
                                 "used_ratio": used_ns / ELAPSED_NS}]}
    return {
        "elapsed_ns": ELAPSED_NS,
        "processor": {
            "cpu_power": total_mw, "gpu_power": 10, "ane_power": 0,
            "combined_power": total_mw + 10,
            "clusters": [
                {"name": "P0-Cluster", "cpus": [cpu(i) for i in range(0, 5)],
                 "freq_hz": 1.1e9, "idle_ns": 0, "idle_ratio": 0, "down_ns": 0,
                 "down_ratio": 0.0, "dvfm_states": []},
                {"name": "P1-Cluster", "cpus": [cpu(i) for i in range(5, 10)],
                 "freq_hz": 1.1e9, "idle_ns": 0, "idle_ratio": 0, "down_ns": 0,
                 "down_ratio": 0.0, "dvfm_states": []},
                {"name": "S-Cluster", "cpus": [cpu(i) for i in range(10, 15)],
                 "freq_hz": 2.1e9, "idle_ns": 0, "idle_ratio": 0, "down_ns": 0,
                 "down_ratio": 0.0, "dvfm_states": []},
            ],
        },
    }


def build_inputs(raw: Path):
    combo = "mandelbrot.workStealing.t5"

    def phase_of(t_mid):
        if t_mid < JAVA_START:
            return "pre"
        if t_mid < MEAS_TS[0] - 1.0:      # warmups complete up to 1004
            return "warmup"
        if t_mid <= JAVA_END:
            return "meas"
        return "post"

    usage = {"pre": 0, "warmup": USED_FAST_NS // 2, "meas": USED_FAST_NS, "post": 0}
    usage_slow = {"pre": 0, "warmup": USED_SLOW_NS // 2, "meas": USED_SLOW_NS, "post": 0}

    samples = []
    for i in range(N_SAMPLES):
        t_mid = T0 + i * DT + DT / 2
        ph = phase_of(t_mid)
        s = make_sample({"pre": P_PRE, "warmup": P_WARM, "meas": P_MEAS,
                         "post": P_POST}[ph], usage[ph])
        # scale per-cpu activity per cluster kind (fast: S-Cluster = cpus 10..14)
        proc = s["processor"]
        for cl in proc["clusters"]:
            is_fast = cl["name"].startswith("S")
            u = usage[ph] if is_fast else usage_slow[ph]
            for c in cl["cpus"]:
                c["dvfm_states"] = [{"freq": 1000, "used_ns": u,
                                     "used_ratio": u / ELAPSED_NS}] if u else []
                c["idle_ns"] = ELAPSED_NS - u
                c["idle_ratio"] = 1 - u / ELAPSED_NS
        samples.append(s)
    plist_stream(raw / f"{combo}.powermetrics.plist", samples)

    plist_stream(raw / f"idle.{combo}.before.plist",
                 [make_sample(300, 0)] * 3)
    plist_stream(raw / f"idle.{combo}.after.plist",
                 [make_sample(320, 0)] * 3)

    # expected measurement samples: t_mid in [last warmup completion, java exit]
    n_meas_expected = sum(1 for i in range(N_SAMPLES)
                          if WARMUP_TS[-1] <= T0 + i * DT + DT / 2 <= JAVA_END)
    EXPECTED["n_meas"] = n_meas_expected
    EXPECTED["E_meas_j"] = P_MEAS / 1000.0 * n_meas_expected * DT
    EXPECTED["E_per_op_mJ"] = (P_MEAS / 1000.0) * (T_OP_MS / 1000.0) * 1000.0
    EXPECTED["perf_per_watt"] = (1 / (T_OP_MS / 1000.0)) / (P_MEAS / 1000.0)

    lines = []
    for i, t in enumerate(WARMUP_TS):
        lines.append(f"{t:.3f} # Warmup Iteration {i + 1}: 300.123 ms/op")
    for i, t in enumerate(MEAS_TS):
        lines.append(f"{t:.3f} Iteration {i + 1}: 260.123 ms/op")
    lines.append(f"{JAVA_END:.3f} # Run complete.")
    (raw / f"{combo}.stdout.log").write_text("\n".join(lines) + "\n")

    jmh = [{
        "benchmark": "com.giannifloriddia.nonUninform.mandelbrot.Mandelbrot.workStealing",
        "mode": "avgt",
        "params": {"threadCount": "5"},
        "primaryMetric": {"score": T_OP_MS, "scoreError": 1.2,
                          "rawData": [[250.0, 251.0], [249.0, 250.0]]},
    }]
    (raw / f"{combo}.jmh.json").write_text(json.dumps(jmh))

    header = ("name,workload,strategy,threads,meter_start,java_start,java_end,java_rc,"
              "idle_before_plist,idle_after_plist,capture_plist,jmh_json,stdout_log,status")
    (raw / "manifest.csv").write_text(
        header + "\n"
        f"{combo},mandelbrot,workStealing,5,{T0},{JAVA_START},{JAVA_END},0,"
        f"idle.{combo}.before.plist,idle.{combo}.after.plist,"
        f"{combo}.powermetrics.plist,{combo}.jmh.json,{combo}.stdout.log,ok\n")


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stdout)
        print(r.stderr, file=sys.stderr)
        sys.exit(f"FAILED: {' '.join(cmd)}")
    return r.stdout


def close(a, b, tol, what):
    if a is None or (isinstance(a, float) and math.isnan(a)):
        raise SystemExit(f"FAIL {what}: got {a!r}")
    if not (abs(a - b) <= tol):
        raise SystemExit(f"FAIL {what}: got {a:.6f}, expected {b:.6f} (tol {tol})")
    print(f"  ok  {what}: {a:.4f} ~ {b:.4f}")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="ph-selftest-"))
    raw = tmp / "raw"
    raw.mkdir()
    try:
        build_inputs(raw)
        run([sys.executable, str(HARNESS / "parse_powermetrics.py"),
             "--raw-dir", str(raw), "--no-samples-csv"])
        run([sys.executable, str(HARNESS / "join_power_results.py"),
             "--raw-dir", str(raw)])

        with open(raw.parent / "power-summary.csv") as fh:
            s = list(csv.DictReader(fh))[-1]
        with open(raw.parent / "power-results.csv") as fh:
            j = list(csv.DictReader(fh))[-1]

        if s["verdict"] != "ok":
            raise SystemExit(f"FAIL verdict: expected ok, got {s['verdict']!r}")
        print("  ok  verdict: ok")
        close(float(s["n_meas_samples"]), EXPECTED["n_meas"], 0, "n_meas_samples")
        close(float(s["P_mean_meas_w"]), P_MEAS / 1000.0, 1e-6, "P_mean_meas_w")
        close(float(s["E_meas_j"]), EXPECTED["E_meas_j"], 1e-6, "E_meas_j")
        close(float(s["E_fast_cluster_est_j"]),
              EXPECTED["E_meas_j"] * (1 - EXPECTED["fw3_share_slow"]), 1e-3,
              "E_fast_cluster_est_j")
        close(float(s["E_slow_cluster_est_j"]),
              EXPECTED["E_meas_j"] * EXPECTED["fw3_share_slow"], 1e-3,
              "E_slow_cluster_est_j")
        close(float(s["act_share_slow_meas"]), EXPECTED["act_share_slow"], 1e-3,
              "act_share_slow_meas")
        close(float(s["n_cpus_fast"]), 5, 0, "n_cpus_fast")
        close(float(s["n_cpus_slow"]), 10, 0, "n_cpus_slow")
        if "S-Cluster" not in s["cluster_names"] or "P0-Cluster" not in s["cluster_names"]:
            raise SystemExit(f"FAIL cluster_names: {s['cluster_names']!r}")
        print(f"  ok  cluster_names: {s['cluster_names']}")

        close(float(j["t_op_ms"]), T_OP_MS, 1e-9, "t_op_ms (JMH score passthrough)")
        close(float(j["E_per_op_mJ"]), EXPECTED["E_per_op_mJ"], 1e-6, "E_per_op_mJ")
        close(float(j["perf_per_watt"]), EXPECTED["perf_per_watt"], 1e-6, "perf_per_watt")
        close(float(j["cluster_energy_share_slow"]), EXPECTED["fw3_share_slow"],
              1e-3, "cluster_energy_share_slow (est)")
        close(float(j["P_idle_w"]),
              (EXPECTED["idle_before_w"] + EXPECTED["idle_after_w"]) / 2, 1e-6, "P_idle_w")
        close(float(j["E_per_op_idle_sub_mJ"]),
              (P_MEAS / 1000.0 - 0.31) * T_OP_MS / 1000.0 * 1000.0, 1e-6,
              "E_per_op_idle_sub_mJ")
        print("\nSELFTEST PASSED — parse + join produce the expected numbers.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
