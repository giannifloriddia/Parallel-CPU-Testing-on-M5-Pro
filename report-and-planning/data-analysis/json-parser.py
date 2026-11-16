import pandas as pd
import json

# 1. Load the JMH JSON file
with open("./../data/uniform/matrix-multiplication/matrixMultiplication.json", "r") as f:
    jmh_data = json.load(f)

records = []

# 2. Extract Data
for entry in jmh_data:
    strategy = entry["benchmark"].split(".")[-1]
    
    params = entry.get("params", {})
    threads = int(params.get("threadCount", 1))
    
    raw_data = entry.get("primaryMetric", {}).get("rawData", [])
    flat_times = [time for fork in raw_data for time in fork]
    
    for t in flat_times:
        records.append({
            "Strategy": strategy,
            "Threads": threads,
            "Time_ms": t
        })

df = pd.DataFrame(records)

# 3. Statistical Analysis
seq_median = df[df["Strategy"] == "sequential"]["Time_ms"].median()

summary = df.groupby(["Strategy", "Threads"])["Time_ms"].agg(
    median="median", 
    mean="mean", 
    std="std", 
    count="count"
).reset_index()

summary["Speedup"] = seq_median / summary["median"]
summary["Efficiency"] = summary["Speedup"] / summary["Threads"]

# 4. Save to CSV and display
#output_filename = "parsed_summary_m5pro.csv"
#summary.to_csv(output_filename, index=False)

#print(f"Data successfully saved to {output_filename}")
print(summary.to_markdown(index=False))