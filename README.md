# Parallelization Strategies on a Heterogeneous CPU (JMH + Energy Study)

A Java benchmark suite (built on [JMH](https://github.com/openjdk/jmh)) that compares
four parallelization strategies across four workloads on an Apple Silicon
heterogeneous CPU (Apple M5 Pro: 5 fast "S" cores + 10 slow "E" cores), measuring
both **execution time** and **CPU energy** (Joules per operation).

| Dimension | Values |
|---|---|
| Workload | `MatrixMultiplication`, `PasswordHashing` (uniform); `Mandelbrot`, `JsonParsing` (non-uniform) |
| Strategy | `sequential`, `staticPartitioning`, `dynamicChunking`, `workStealing` |
| threadCount | 2, 5, 10, 12, 15, 20 (parallel strategies only; 15 = all cores, 20 = oversubscription) |

## Project layout

```
src/main/java/com/giannifloriddia/
├── WorkloadBenchmark.java      # abstract base: the 4 strategies, JMH annotations
├── BenchmarkRunner.java        # optional main() runner
├── energy/EnergyProfiler.java  # JMH profiler: CPU power via macOS powermetrics
├── uniform/                    # uniform workloads (MatrixMultiplication, PasswordHashing)
└── nonUninform/                # non-uniform workloads (Mandelbrot, JsonParsing)
report-and-planning/            # project proposal, plan, reports
└── data-analysis/              # Python parsing + statistics (see below)
```

## Requirements

- **Java JDK 8 or newer** and **Maven** — required for the benchmarks.
- **macOS on Apple Silicon** — required *only* for the power/energy measurements,
  which rely on macOS's `powermetrics` tool (see below). The timing benchmarks run
  on any platform.
- **Python 3** with `pandas`, `numpy`, `scipy`, `matplotlib`, `seaborn` — for the
  data analysis.

## Installation

### Install Java and Maven (macOS, via Homebrew)

If you do not already have them, the easiest way on macOS is
[Homebrew](https://brew.sh):

```bash
brew install openjdk maven
```

Homebrew's `openjdk` is "keg-only", so Maven will not pick it up until you link
it (Apple Silicon paths shown; on Intel Macs use `/usr/local` instead of
`/opt/homebrew`):

```bash
# for the shell
export JAVA_HOME="/opt/homebrew/opt/openjdk"
export PATH="$JAVA_HOME/bin:$PATH"

# permanent (Java 21 — adjust to the version brew installed)
sudo ln -sfn /opt/homebrew/opt/openjdk/libexec/openjdk.jdk /Library/Java/JavaVirtualMachines/openjdk.jdk
```

Verify:

```bash
java -version   # should print the Homebrew JDK
mvn -version    # should report the same Java home
```

(If you prefer a cask JDK with a standard installer:
`brew install --cask temurin@21` — then no `JAVA_HOME` wiring is needed.)

### Build the benchmarks

```bash
# clone, then build the benchmark uber-JAR
mvn -DskipTests package
```

This produces `target/benchmarks.jar` (a shaded JAR with `org.openjdk.jmh.Main`
as its entry point).

## Running the benchmarks

Basic invocation (all workloads, all strategies and thread counts, JSON output):

```bash
java -jar target/benchmarks.jar \
    "MatrixMultiplication" "PasswordHashing" "Mandelbrot" "JsonParsing" \
    -rf json -rff results.json
```

Run a single combination (regexp include patterns):

```bash
java -jar target/benchmarks.jar "MatrixMultiplication.sequential" -t 1 -rf json -rff results.json
```

Useful JMH flags (also see the source annotations in `WorkloadBenchmark.java`):

- `-rf json -rff <file>` — write results to JSON (input for the analysis scripts)
- `-f <forks> -wi <n> -i <n> -r <time>` — forks / warmup / measurement iterations
- `-p threadCount=2,5,10` — override the `threadCount` benchmark parameter

### Calibration runs (S-cores vs E-cores)

To compare fast ("Super") and efficiency cores, run the same sequential benchmark
with and without pinning work to the background (efficiency) cluster:

```bash
# Super cores
java -jar target/benchmarks.jar "MatrixMultiplication.sequential" -t 1 -rf json -rff results-s-cores.json

# Efficiency cores (biased to the slow cluster)
taskpolicy -c background java -jar target/benchmarks.jar "MatrixMultiplication.sequential" -t 1 -rf json -rff results-e-cores.json
```

## Power / energy measurements — macOS only

Energy measurement uses the custom `EnergyProfiler`
(`src/main/java/com/giannifloriddia/energy/EnergyProfiler.java`), a JMH
`InternalProfiler` that samples whole-system CPU power with macOS's
`powermetrics` during each trial's measurement iterations and reports it as the
`energy.power` secondary metric (mean watts; energy per op = mean power x time/op).

> **Platform limitation:** `powermetrics` exists only on macOS, so the
> power/energy part of this study can only be reproduced on a Mac. The timing
> benchmarks have no such restriction.

One-time setup — a passwordless-sudo rule so the benchmark's forked JVMs can
start the meter (remove it with `sudo rm /etc/sudoers.d/powermetrics` afterwards).
Replace `giannifloriddia` with **your own Mac username** (the output of `whoami`):

```bash
sudo tee /etc/sudoers.d/powermetrics >/dev/null <<EOF
$(whoami) ALL=(ALL) NOPASSWD: /usr/bin/powermetrics
EOF
sudo chmod 440 /etc/sudoers.d/powermetrics
sudo visudo -c   # must print "parsed OK"
```

Collect the energy matrix (whole workload x strategy x threadCount matrix in one
run; `caffeinate` keeps the Mac awake for the ~1-1.5 h batch):

```bash
caffeinate -i java -jar target/benchmarks.jar \
    -prof com.giannifloriddia.energy.EnergyProfiler \
    "JsonParsing" "Mandelbrot" "PasswordHashing" "MatrixMultiplication" \
    -rf json -rff power-results/energy-matrix.json
```

Notes:

- `powermetrics` needs `sudo` and reports Apple's model-based power estimates:
  valid for same-device relative comparisons, not cross-device absolute claims.
- Keep the machine otherwise quiet during collection; background activity
  inflates the measured power.
- Warmup iterations are excluded by design (power is a rate).
- More details: `report-and-planning/power-measurement-plan.md` and
  `report-and-planning/data-analysis/README-ENERGY.md`.

## Data analysis

The Python pipeline lives in `report-and-planning/data-analysis/` (a local venv
with these packages may already exist there; to create one: `python3 -m venv venv`
&& `venv/bin/pip install pandas numpy scipy matplotlib seaborn`).

```bash
cd report-and-planning/data-analysis/data

# 0. Place the 6 JMH result JSONs in this folder (same folder as the scripts):
#    - the 4 workload results: MatrixMultiplication.json, PasswordHashing.json,
#      Mandelbrot.json, JsonParsing.json
#    - the 2 core-calibration runs: results-s-cores.json, results-e-cores.json

# 1. Parse the JMH JSON results into CSV tables
python3 parse_jmh.py

# 2. Statistics and figures (Cliff's delta, Kruskal-Wallis, MAPE, energy figures)
python3 analyze_results.py
```

Outputs land in `data/output/` (`samples_long.csv`, `config_metrics.csv`,
`calibration.csv`, figure PDFs, `key_numbers.txt`).