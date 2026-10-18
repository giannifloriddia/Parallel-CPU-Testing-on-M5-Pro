import pandas as pd
import json

# Load the JMH JSON output
with open("./../../jmh_results_m5pro.json", "r") as f:
    jmh_data = json.load(f)

records = []

# Flatten the raw data arrays
for bench in jmh_data:
    benchmark_name = bench["benchmark"].split(".")[-1] # Gets just the method name
    threads = bench["params"]["threadCount"]

    # rawData is structured as a list of lists (one inner list per fork)
    # This unpacks all individual measurement iterations into a single flat list
    raw_samples = [val for fork in bench["primaryMetric"]["rawData"] for val in fork]

    for sample_time in raw_samples:
        records.append({
            "Benchmark": benchmark_name,
            "Threads": int(threads),
            "Time_ms": sample_time
        })

df = pd.DataFrame(records)

# Calculate Median, Mean, and Standard Deviation (std)
summary_stats = df.groupby(["Benchmark", "Threads"])["Time_ms"].agg(['median', 'mean', 'std']).reset_index()

print(summary_stats)