# Analyze an RTD Logger CSV in Google Colab

Export CSV from History, then upload it into the Colab runtime (or mount Drive and set `csv_path`). The example parses timestamps as timezone-aware values, filters an experiment, checks faults and time gaps, pivots channel values, and compares original and corrected temperatures.

```python
import pandas as pd
import matplotlib.pyplot as plt

# In Colab, uncomment to select a local CSV from your computer.
# from google.colab import files
# uploaded = files.upload()
# csv_path = next(iter(uploaded))
csv_path = "/content/rtd-export.csv"

df = pd.read_csv(csv_path)
df["timestamp_utc"] = pd.to_datetime(df["timestamp_utc"], utc=True)
# Export timestamps are ISO strings with an Asia/Jakarta UTC offset. Parse them
# as instants, then explicitly convert for local display and date filtering.
df["timestamp_local"] = pd.to_datetime(df["timestamp_local"], utc=True).dt.tz_convert("Asia/Jakarta")
df["cycle_id"] = pd.to_numeric(df["cycle_id"], errors="coerce")
df["sample_id"] = pd.to_numeric(df["sample_id"], errors="coerce")

print("Rows:", len(df), "channels:", sorted(df["channel"].dropna().unique()))
print("Fault rows:", int(df["fault"].fillna("").ne("").sum()))
print("Background rows (no experiment marker):", int(df["experiment_id"].isna().sum()))
print(df.loc[df["fault"].fillna("").ne(""), ["timestamp_local", "channel", "fault"]].head())

# Inspect gaps by channel. A gap greater than two seconds is only a review
# marker; read duration and host load can vary with the number of modules.
ordered = df.sort_values(["channel", "timestamp_utc", "sample_id"])
ordered["gap_s"] = ordered.groupby("channel")["timestamp_utc"].diff().dt.total_seconds()
print("Gaps over 2 seconds:")
print(ordered.loc[ordered["gap_s"] > 2, ["timestamp_local", "channel", "gap_s"]].head())

# Select an experiment ID printed by the CSV. Empty IDs are background logging.
experiments = sorted(df["experiment_id"].dropna().unique())
print("Experiment IDs:", experiments)
experiment_id = experiments[0] if experiments else None
view = df[df["experiment_id"] == experiment_id].copy() if experiment_id else df.copy()
view = view.sort_values(["cycle_id", "sample_id", "channel"])

# Wide tables are convenient for multi-channel analysis. Fault-only values stay
# missing instead of being silently replaced with zero.
raw_wide = view.pivot_table(index="cycle_id", columns="channel", values="temp_raw_c", aggfunc="first")
corrected_wide = view.pivot_table(index="cycle_id", columns="channel", values="temp_corrected_c", aggfunc="first")
# Keep the per-channel reading times alongside the cycle-based temperature pivots.
time_wide = view.pivot_table(index="cycle_id", columns="channel", values="timestamp_local", aggfunc="first")
display(raw_wide.head())

channel = "T01"
channel_rows = view[(view["channel"] == channel) & view["fault"].fillna("").eq("")]
fig, ax = plt.subplots(figsize=(12, 5))
ax.plot(channel_rows["timestamp_local"], channel_rows["temp_raw_c"], label="Original")
ax.plot(channel_rows["timestamp_local"], channel_rows["temp_corrected_c"], label="Corrected")
ax.set(title=f"{channel}: original and corrected", xlabel="Local time", ylabel="Temperature (°C)")
ax.legend()
ax.grid(True, alpha=0.3)
fig.autofmt_xdate()
plt.show()
```

Exports preserve all saved rows; the web graph may be downsampled for display. Group channel values by `cycle_id` when comparing readings from the same sequential acquisition cycle. `timestamp_local` remains the time of each individual channel reading, so use `time_wide` when the per-channel times matter; channels in a cycle are not simultaneous. The original Celsius column is the RTD conversion before user calibration, not ADC counts. Review fault and gap rows before computing averages. Local timestamp strings include their UTC offset. After parsing, the example explicitly converts them to Asia/Jakarta; UTC remains the unambiguous reference for joins and ordering.
