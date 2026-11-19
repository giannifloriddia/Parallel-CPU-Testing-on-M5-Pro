#!/usr/bin/env python3
"""Parse powermetrics plist captures from the energy harness into CSVs.

Inputs (per combination, all produced by run_power_benchmarks.sh):
    <combo>.powermetrics.plist   NUL-separated plist samples (powermetrics -f plist)
    <combo>.stdout.log           JMH stdout, every line prefixed "<unix_ts_frac> "
    idle.<combo>.before/after.plist   idle baseline captures
    manifest.csv                 timestamps + file paths for every combo

Outputs:
    <combo>.samples.csv           one row per power sample (audit trail / traces)
    power-summary.csv             one row per combination (consumed by join_power_results.py)

Timing model (verified on this machine):
  - powermetrics skips a partial first interval, so samples are NOT aligned
    with process launch; the true meter start is estimated from the observed
    power steps at java start/exit (two independent estimates, cross-checked).
  - sample widths come from each sample's own "elapsed_ns" (~514-525 ms at
    -i 500), and energy integrates P * elapsed per sample.
  - JMH prints '# Warmup Iteration N' / 'Iteration N' lines AFTER each
    iteration completes, so each sample is labelled by the first phase
    marker at or after its midpoint (right-boundary semantics).

Confirmed data structure (Mac17,9 / M5 Pro, macOS 25G342): see extract_sample.
Per-cluster POWER rails are NOT reported on this hardware; cluster figures
in the output are ACTIVITY-BASED ESTIMATES (per-core used time, freq-weighted).

Usage:
    python3 parse_powermetrics.py --inspect raw/<combo>.powermetrics.plist
    python3 parse_powermetrics.py                 # parse every manifest combo
    python3 parse_powermetrics.py --name mandelbrot.workStealing.t5
"""
from __future__ import annotations

import argparse
import csv
import math
import plistlib
import re
import sys
from pathlib import Path

JMH_TS_RE = re.compile(r"^(\d+(?:\.\d+)?)\s+(.*)$")
WARMUP_RE = re.compile(r"^#\s*Warmup\s+Iteration")
MEAS_RE = re.compile(r"^Iteration\s+\d")
CLUSTER_RE = re.compile(r"^([A-Za-z0-9]+)\s*-?\s*[Cc]luster\s+[Pp]ower")
CORE_RE = re.compile(r"^CPU\s+(\d+)\s+[Pp]ower")

MAX_CORE = 16


def nan(x):
    return isinstance(x, float) and math.isnan(x)


def parse_power_value(v):
    """Legacy flat values: ints/floats in mW, or strings like '123 mW'."""
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)", v)
        if not m:
            return None
        val = float(m.group(1))
        if "mW" not in v and re.search(r"(?<![mk])W\b", v):
            val *= 1000.0
        return val
    return None


def load_plist_stream(path: Path):
    """powermetrics -f plist writes one binary plist per sample, NUL-separated."""
    data = path.read_bytes()
    plists = []
    for chunk in data.split(b"\x00"):
        if not chunk.strip():
            continue
        try:
            plists.append(plistlib.loads(chunk))
        except Exception:
            try:
                plists.append(plistlib.loads(chunk.strip(b"\x00")))
            except Exception:
                continue
    return plists


def classify_cluster(name: str):
    """S-Cluster = fast (Super cores); P0/P1 = slow (Performance); E* = slow."""
    n = name.upper()
    if n.startswith("S"):
        return "fast"
    if n.startswith("E"):
        return "slow"
    if n.startswith("P"):
        return "slow"
    return "other"


def extract_cpu_activity(cpu: dict, elapsed_ns: int):
    """Per-core busy time and frequency-weighted activity from dvfm states."""
    used_ns = 0
    fw3 = 0.0  # sum(freq_MHz^3 * used_ns): crude dynamic-energy weight
    for st in cpu.get("dvfm_states") or []:
        u = st.get("used_ns") or 0
        f = st.get("freq") or 0.0
        used_ns += u
        fw3 += f ** 3 * u
    frac = (used_ns / elapsed_ns) if elapsed_ns else math.nan
    return used_ns, fw3, frac


def extract_sample(plist_samples):
    """Normalize one plist stream into flat per-sample dicts."""
    out = []
    for i, sample in enumerate(plist_samples):
        s = {"idx": i, "p_total_mw": math.nan, "p_gpu_mw": math.nan,
             "cores": {}, "clusters": {},
             "used_ns": {"fast": 0, "slow": 0, "other": 0},
             "fw3": {"fast": 0.0, "slow": 0.0, "other": 0.0},
             "n_cpus": {"fast": 0, "slow": 0, "other": 0},
             "elapsed_ns": 0}
        if not isinstance(sample, dict):
            out.append(s)
            continue
        elapsed_ns = sample.get("elapsed_ns") or 0
        s["elapsed_ns"] = elapsed_ns
        proc = sample.get("processor")

        if isinstance(proc, dict):
            cp = proc.get("cpu_power")
            if isinstance(cp, (int, float)):
                s["p_total_mw"] = float(cp)
            gp = proc.get("gpu_power")
            if isinstance(gp, (int, float)):
                s["p_gpu_mw"] = float(gp)
            for cl in proc.get("clusters") or []:
                cname = cl.get("name", "?")
                kind = classify_cluster(cname)
                s["n_cpus"][kind] += len(cl.get("cpus") or [])
                used_total = 0
                for cpu in cl.get("cpus") or []:
                    used_ns, fw3, frac = extract_cpu_activity(cpu, elapsed_ns)
                    used_total += used_ns
                    s["cores"][cpu.get("cpu", -1)] = frac
                    s["fw3"][kind] += fw3
                s["used_ns"][kind] += used_total
                s["clusters"][cname] = used_total
        else:
            # legacy flat-format fallback (older macOS builds)
            flat = {}

            def walk(obj, prefix=""):
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        key = f"{prefix}.{k}" if prefix else str(k)
                        flat[key] = v
                        if isinstance(v, dict):
                            walk(v, key)
                elif isinstance(obj, list):
                    for j, item in enumerate(obj):
                        walk(item, f"{prefix}[{j}]")
            walk(sample)
            fast = slow = other = 0.0
            any_power = False
            for key, val in flat.items():
                last = key.split(".")[-1]
                m = CLUSTER_RE.match(last)
                if m:
                    mw = parse_power_value(val)
                    if mw is None:
                        continue
                    any_power = True
                    kind = classify_cluster(m.group(1))
                    if kind == "fast":
                        fast += mw
                    elif kind == "slow":
                        slow += mw
                    else:
                        other += mw
                    continue
                cm = CORE_RE.match(last)
                if cm:
                    mw = parse_power_value(val)
                    if mw is not None:
                        s["cores"].setdefault(int(cm.group(1)), mw / 1000.0)
            if any_power:
                s["p_total_mw"] = fast + slow + other
        out.append(s)
    return out


def mean(xs):
    xs = [x for x in xs if x is not None and not (isinstance(x, float) and math.isnan(x))]
    return sum(xs) / len(xs) if xs else math.nan


def sd(xs):
    xs = [x for x in xs if x is not None and not (isinstance(x, float) and math.isnan(x))]
    if len(xs) < 2:
        return math.nan
    mu = sum(xs) / len(xs)
    return math.sqrt(sum((x - mu) ** 2 for x in xs) / (len(xs) - 1))


def parse_stdout_phases(log_path: Path, java_start: float, java_end: float):
    """JMH progress lines -> phase boundary events.

    JMH prints '# Warmup Iteration N: ...' and 'Iteration N: ...' AFTER each
    iteration completes, so each sample is labelled by the first event at or
    after its midpoint (right-boundary labelling; see classify())."""
    events = [(java_start, "pre")]
    with open(log_path, "r", errors="replace") as fh:
        for line in fh:
            m = JMH_TS_RE.match(line.strip())
            if not m:
                continue
            ts, text = float(m.group(1)), m.group(2)
            kind = None
            if WARMUP_RE.match(text):
                kind = "warmup"
            elif MEAS_RE.match(text):
                kind = "meas"
            if kind:
                if events and events[-1][1] == kind:
                    events[-1] = (ts, kind)   # run of same phase: keep latest end
                else:
                    events.append((ts, kind))
    events.append((java_end, "post"))
    if not any(k == "meas" for _, k in events):
        idx = max(i for i, (_, k) in enumerate(events) if k == "pre") + 1
        events.insert(idx, (java_start, "meas"))
    return events


def classify(sample_mid_ts: float, events):
    """First event at/after the sample midpoint labels the sample."""
    for ts, kind in events:
        if ts >= sample_mid_ts:
            return kind
    return "post"


SUMMARY_FIELDS = ["name", "workload", "strategy", "threadCount",
                  "n_samples_total", "n_meas_samples", "T_meas_s",
                  "P_mean_meas_w", "P_sd_meas_w", "P_gpu_mean_meas_w",
                  "P_mean_java_w", "n_samples_java_window",
                  "E_java_total_j", "E_meas_j",
                  "n_cpus_fast", "n_cpus_slow",
                  "act_used_s_fast_meas", "act_used_s_slow_meas",
                  "act_share_slow_meas",
                  "E_fast_cluster_est_j", "E_slow_cluster_est_j",
                  "E_idle_sub_j", "P_idle_before_w", "P_idle_after_w",
                  "P_lead_mean_w", "P_tail_mean_w",
                  "anchor_offset_s", "anchor_quality",
                  "verdict", "cluster_names",
                  "run_unix_start", "run_unix_end"]


def parse_combo(row, raw_dir, interval_ms, summary_rows, samples_out,
                drift_tol_mw=50.0, lead_tol_mw=150.0, min_meas_samples=3,
                busy_thr_mw=250.0):
    name = row["name"]
    cap = raw_dir / row["capture_plist"]
    log = raw_dir / row["stdout_log"]
    idle_b = raw_dir / row["idle_before_plist"]
    idle_a = raw_dir / row["idle_after_plist"]

    meter_start_manifest = float(row["meter_start"])
    java_start = float(row["java_start"])
    java_end = float(row["java_end"])
    dt = interval_ms / 1000.0

    samples = extract_sample(load_plist_stream(cap))
    if not samples:
        print(f"  ERROR {name}: no samples parsed from {cap.name}", file=sys.stderr)
        return

    # true per-sample durations (powermetrics intervals are ~= but not exactly
    # -i; e.g. ~514-525 ms at -i 500)
    els = [(s["elapsed_ns"] / 1e9) if s["elapsed_ns"] else dt for s in samples]
    starts = []          # elapsed offsets of each sample's start
    acc = 0.0
    for el in els:
        starts.append(acc)
        acc += el
    total_span = acc

    # ---------- idle baselines (needed for the busy-threshold) ----------
    idle_before_mw, idle_after_mw = math.nan, math.nan
    for path, which in ((idle_b, "b"), (idle_a, "a")):
        if path.exists():
            vals = [s["p_total_mw"] for s in extract_sample(load_plist_stream(path))
                    if not nan(s["p_total_mw"])]
            if which == "b":
                idle_before_mw = mean(vals)
            else:
                idle_after_mw = mean(vals)
    idle_mean_mw = (mean([idle_before_mw, idle_after_mw])
                    if not nan(idle_before_mw) and not nan(idle_after_mw)
                    else (idle_before_mw if not nan(idle_before_mw) else idle_after_mw))

    # ---------- estimate the true meter start ----------
    # powermetrics skips a partial first interval => samples are offset from
    # process launch. Use the observed power steps at java start/exit:
    powers = [s["p_total_mw"] for s in samples]
    quiet_mw = idle_mean_mw if not nan(idle_mean_mw) else min(
        (p for p in powers if not nan(p)), default=0.0)
    thr = quiet_mw + busy_thr_mw
    busy_idx = [i for i, p in enumerate(powers) if not nan(p) and p > thr]
    anchor_quality = "guess"
    offset = 0.0
    if busy_idx:
        k, e = busy_idx[0], busy_idx[-1]
        # absolute true-start estimates from each end of the java window
        o1 = (java_start - starts[k]) - meter_start_manifest
        o2 = (java_end - (starts[e] + els[e])) - meter_start_manifest
        if o2 < o1 - (els[e] + els[k]) - dt:  # nonsensical ordering
            o2 = o1
        offset = max(0.0, min(3.0, (o1 + o2) / 2.0))
        anchor_quality = "ok" if abs(o1 - o2) <= 2.0 else "drift"
    meter_start = meter_start_manifest + offset

    for s, st, el in zip(samples, starts, els):
        s["el_s"] = el
        s["t_start"] = meter_start + st
        s["t_mid"] = meter_start + st + el / 2

    events = parse_stdout_phases(log, java_start, java_end)
    for s in samples:
        s["phase"] = classify(s["t_mid"], events)

    # ---------- per-sample CSV (audit trail) ----------
    if samples_out:
        with open(raw_dir / f"{name}.samples.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["sample_idx", "t_mid_unix", "phase",
                        "p_cpu_total_mw", "p_gpu_mw", "elapsed_s",
                        "used_frac_fast", "used_frac_slow", "used_frac_other"]
                       + [f"core{i}_used_frac" for i in range(MAX_CORE)])
            for s in samples:
                el = s["elapsed_ns"] if s["elapsed_ns"] else interval_ms * 1e6
                w.writerow(
                    [s["idx"], f"{s['t_mid']:.3f}", s["phase"],
                     "" if nan(s["p_total_mw"]) else f"{s['p_total_mw']:.1f}",
                     "" if nan(s["p_gpu_mw"]) else f"{s['p_gpu_mw']:.1f}",
                     f"{el / 1e9:.3f}",
                     f"{s['used_ns']['fast'] / el:.4f}" if el else "",
                     f"{s['used_ns']['slow'] / el:.4f}" if el else "",
                     f"{s['used_ns']['other'] / el:.4f}" if el else ""]
                    + ["" if s["cores"].get(i) is None else f"{s['cores'][i]:.4f}"
                       for i in range(MAX_CORE)])

    # ---------- aggregation ----------
    def window_stats(pred):
        sel = [s for s in samples if pred(s)]
        n = len(sel)
        tot = [s["p_total_mw"] for s in sel if not nan(s["p_total_mw"])]
        gpu = [s["p_gpu_mw"] for s in sel if not nan(s["p_gpu_mw"])]
        span = sum(s["el_s"] for s in sel)
        e_j = sum(s["p_total_mw"] / 1000.0 * s["el_s"] for s in sel
                  if not nan(s["p_total_mw"]))
        used_fast = sum(s["used_ns"]["fast"] for s in sel) / 1e9 if sel else math.nan
        used_slow = sum(s["used_ns"]["slow"] for s in sel) / 1e9 if sel else math.nan
        used_other = sum(s["used_ns"]["other"] for s in sel) / 1e9 if sel else math.nan
        fw3_fast = sum(s["fw3"]["fast"] for s in sel) if sel else math.nan
        fw3_slow = sum(s["fw3"]["slow"] for s in sel) if sel else math.nan
        fw3_other = sum(s["fw3"]["other"] for s in sel) if sel else math.nan
        fw3_all = (fw3_fast if not nan(fw3_fast) else 0.0) + \
                  (fw3_slow if not nan(fw3_slow) else 0.0) + \
                  (fw3_other if not nan(fw3_other) else 0.0)
        est_share_fast = fw3_fast / fw3_all if fw3_all > 0 else math.nan
        est_share_slow = fw3_slow / fw3_all if fw3_all > 0 else math.nan
        used_all = (used_fast if not nan(used_fast) else 0.0) + \
                   (used_slow if not nan(used_slow) else 0.0) + \
                   (used_other if not nan(used_other) else 0.0)
        return {
            "n": n, "T_s": span,
            "p_mean_w": mean(tot) / 1000.0 if tot else math.nan,
            "p_sd_w": sd(tot) / 1000.0 if tot else math.nan,
            "p_gpu_mean_w": mean(gpu) / 1000.0 if gpu else math.nan,
            "e_j": e_j,
            "used_fast_s": used_fast, "used_slow_s": used_slow,
            "act_share_slow": used_slow / used_all if used_all > 0 else math.nan,
            "est_share_fast": est_share_fast, "est_share_slow": est_share_slow,
        }

    meas = window_stats(lambda s: s["phase"] == "meas")
    java = window_stats(lambda s: java_start - s["el_s"] / 2 <= s["t_mid"]
                        <= java_end + s["el_s"] / 2)
    pre = window_stats(lambda s: s["t_mid"] < java_start - s["el_s"] / 2)
    post = window_stats(lambda s: s["t_mid"] > java_end + s["el_s"] / 2)

    # ---------- verdict ----------
    issues = []
    if row["status"] != "ok":
        issues.append(f"java-rc={row['java_rc']}")
    if meas["n"] < min_meas_samples:
        issues.append(f"few-meas-samples({meas['n']})")
    if anchor_quality != "ok":
        issues.append("anchor-uncertain")
    if not busy_idx:
        issues.append("no-load-step")
    if not nan(idle_before_mw) and not nan(idle_after_mw):
        if abs(idle_before_mw - idle_after_mw) > drift_tol_mw:
            issues.append("baseline-drift")
    if pre["n"] > 0 and not nan(pre["p_mean_w"]) and not nan(idle_mean_mw):
        if pre["p_mean_w"] * 1000 > idle_mean_mw + lead_tol_mw:
            issues.append("contaminated-lead")
    if nan(meas["p_mean_w"]):
        issues.append("no-power-parsed")
    verdict = "ok" if not issues else ";".join(issues)

    e_idle_sub_j = ((meas["p_mean_w"] - idle_mean_mw / 1000.0) * meas["T_s"]
                    if not nan(meas["p_mean_w"]) and not nan(idle_mean_mw) else math.nan)

    cluster_names = ";".join(sorted({c for s in samples for c in s["clusters"]})) or "unknown"
    n_cpus_fast = max((s["n_cpus"]["fast"] for s in samples if s["n_cpus"]["fast"]),
                      default=math.nan)
    n_cpus_slow = max((s["n_cpus"]["slow"] for s in samples if s["n_cpus"]["slow"]),
                      default=math.nan)

    def fj(x, nd=2):
        return f"{x:.{nd}f}" if not nan(x) else ""

    summary_rows.append({
        "name": name,
        "workload": row["workload"], "strategy": row["strategy"], "threadCount": row["threads"],
        "n_samples_total": len(samples),
        "n_meas_samples": meas["n"], "T_meas_s": fj(meas["T_s"]),
        "P_mean_meas_w": fj(meas["p_mean_w"], 4),
        "P_sd_meas_w": fj(meas["p_sd_w"], 4),
        "P_gpu_mean_meas_w": fj(meas["p_gpu_mean_w"], 4),
        "P_mean_java_w": fj(java["p_mean_w"], 4),
        "n_samples_java_window": java["n"],
        "E_java_total_j": fj(java["e_j"]),
        "E_meas_j": fj(meas["e_j"]),
        "n_cpus_fast": n_cpus_fast, "n_cpus_slow": n_cpus_slow,
        "act_used_s_fast_meas": fj(meas["used_fast_s"], 3),
        "act_used_s_slow_meas": fj(meas["used_slow_s"], 3),
        "act_share_slow_meas": fj(meas["act_share_slow"], 4),
        "E_fast_cluster_est_j": fj(meas["e_j"] * meas["est_share_fast"]
                                   if not nan(meas["est_share_fast"]) else math.nan, 4),
        "E_slow_cluster_est_j": fj(meas["e_j"] * meas["est_share_slow"]
                                   if not nan(meas["est_share_slow"]) else math.nan, 4),
        "E_idle_sub_j": fj(e_idle_sub_j),
        "P_idle_before_w": fj(idle_before_mw / 1000.0, 4) if not nan(idle_before_mw) else "",
        "P_idle_after_w": fj(idle_after_mw / 1000.0, 4) if not nan(idle_after_mw) else "",
        "P_lead_mean_w": fj(pre["p_mean_w"]) if pre["n"] else "",
        "P_tail_mean_w": fj(post["p_mean_w"]) if post["n"] else "",
        "anchor_offset_s": f"{offset:.3f}",
        "anchor_quality": anchor_quality,
        "verdict": verdict,
        "cluster_names": cluster_names,
        "run_unix_start": row["java_start"], "run_unix_end": row["java_end"],
    })
    print(f"  {name}: meas_samples={meas['n']} "
          f"P_mean={fj(meas['p_mean_w'], 3)}W (sd {fj(meas['p_sd_w'], 3)}) "
          f"E_meas={fj(meas['e_j'], 1)}J act_slow={fj(meas['act_share_slow'], 3)} "
          f"anchor=+{offset:.2f}s "
          f"verdict={verdict}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw-dir", default=None,
                    help="raw/ directory (default: <repo>/power-results/raw)")
    ap.add_argument("--name", default=None, help="parse a single combo (manifest name)")
    ap.add_argument("--interval-ms", type=float, default=500,
                    help="powermetrics -i used at capture time")
    ap.add_argument("--no-samples-csv", action="store_true")
    ap.add_argument("--inspect", metavar="PLIST", default=None,
                    help="print the key/value structure of the first 2 samples and exit")
    args = ap.parse_args()

    default_raw = Path(__file__).resolve().parent.parent / "power-results" / "raw"
    raw_dir = Path(args.raw_dir) if args.raw_dir else default_raw

    if args.inspect:
        plists = load_plist_stream(Path(args.inspect))
        print(f"{len(plists)} sample(s) in {args.inspect}")
        for i, p in enumerate(plists[:2]):
            flat = {}

            def walk(obj, prefix=""):
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        key = f"{prefix}.{k}" if prefix else str(k)
                        flat[key] = v
                        if isinstance(v, dict):
                            walk(v, key)
                elif isinstance(obj, list):
                    for j, item in enumerate(obj):
                        walk(item, f"{prefix}[{j}]")
            walk(p)
            print(f"--- sample {i} ({len(flat)} keys) ---")
            for k, v in sorted(flat.items()):
                print(f"  {k} = {v}")
        return

    manifest = raw_dir / "manifest.csv"
    if not manifest.exists():
        sys.exit(f"ERROR: {manifest} not found — run run_power_benchmarks.sh first.")
    with open(manifest) as fh:
        rows = list(csv.DictReader(fh))
    if args.name:
        rows = [r for r in rows if r["name"] == args.name]
    rows = [r for r in rows if r["status"] == "ok"]
    if not rows:
        sys.exit("No matching combos in manifest.")

    summary_rows = []
    for row in rows:
        try:
            parse_combo(row, raw_dir, args.interval_ms,
                        summary_rows, samples_out=not args.no_samples_csv)
        except Exception as exc:
            print(f"  ERROR {row['name']}: {exc}", file=sys.stderr)

    if not summary_rows:
        sys.exit("Nothing parsed.")
    out_csv = raw_dir.parent / "power-summary.csv"
    exists = out_csv.exists()
    with open(out_csv, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=SUMMARY_FIELDS)
        if not exists:
            w.writeheader()
        w.writerows(summary_rows)
    print(f"\nAppended {len(summary_rows)} row(s) -> {out_csv}")


if __name__ == "__main__":
    main()
