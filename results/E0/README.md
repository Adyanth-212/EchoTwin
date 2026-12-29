# E0 · MQTT baseline before performance changes

All **108,000 readings** from the nine uninterrupted windows were stored
exactly once in these runs. Latency rose as the generator sent more readings
in each one-second burst. At 80 readings/s the median p99 was **716 ms**.

## Results

Each row summarizes three runs. Rates and missing counts were identical
across repeats. Latency columns show the median of the three per-run
publish-to-commit percentiles. The last column gives the range of p99s.
[Full results by run](summary.csv) include schedule delay and SQL visibility.

| Nodes / condition | Seconds per run | Offered/s | Delivered/s | Committed/s | Missing per run | p50 ms | p95 ms | p99 ms | p99 range ms |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 300 | 8 | 8 | 8 | 0 / 2,400 | 58.4 | 93.8 | 96.5 | 96.2–97.4 |
| 4 | 300 | 32 | 32 | 32 | 0 / 9,600 | 162.6 | 281.5 | 296.3 | 294.5–296.6 |
| 10 | 300 | 80 | 80 | 80 | 0 / 24,000 | 367.8 | 676.7 | 715.7 | 710.0–721.9 |
| 4 / listener interrupted | 20 | 32 | 25.65 | 25.65 | 127 / 640 | 155.7 | 272.9 | 282.4 | 277.8–287.2 |

**What this table cannot prove.** 80 readings/s was the highest rate tested.
These trials do not establish a throughput ceiling or guarantee future
delivery. Outage percentiles include survivors only. They cannot describe
the delay of the missing readings.

### Where the readings went

In each interruption trial Mosquitto acknowledged all 640 QoS 1 publishes.
The backend received and committed 513. No callback rejected a measured
reading, and SQL showed no duplicate identities in any trial. The **127
missing readings (19.84%)** per trial split into two groups.

- 31 were published between the stop request at roughly 7.5 s and the
  listener finishing shutdown. Its network loop was still stopping when
  the next burst began.
- 96 were published from the completed stop to the replacement listener's
  SUBACK (3.007–3.012 s). None were replayed. The subscriber requested
  QoS 0 and started a clean session. A publisher PUBACK covers only the
  publisher-to-broker hop.

At 80 readings/s the median time between a commit and callback return
was 8.3–8.4 ms across trials. This includes computing and saving room
status. While the callback does that work, later readings in the burst
wait their turn. The traces show this serialization without isolating the
cost of each operation.

### Run selection

One 10-node trial failed the clock check after a sleep interruption.
We repeated it on a fresh cluster with the same settings. All 12 included
trials passed the clock check, manifest audit and SQL reconciliation.
The [CSV](summary.csv) contains aggregate results for each trial. Raw traces
and host metadata stay local to the machine running the suite.

## How to reproduce

Run the offline audit tests from the repository root.

```sh
python3.12 -m unittest discover -s results/E0
```

To measure again, install the [backend dependencies](../../backend/requirements.txt)
in a virtual environment. Put PostgreSQL 17 with TimescaleDB installed and
Mosquitto on PATH. Run as a non-root user with port 18817 free. Keep the host awake.
The suite needs about 50 minutes, creates a temporary local cluster on a private
Unix socket and starts a loopback-only broker. It stops both on exit. Each trial
gets a new database and a new Python process. Use a new output directory.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r backend/requirements.txt
mkdir -p runs
bash results/E0/suite.sh runs/e0
python results/E0/analyze.py runs/e0 > runs/e0/summary.csv
```

For a quick wiring check, prefix the suite command with
`REPEATS=1 NODES="1 outage" SECONDS_PER_RUN=10`. The outage trial is always 20 s.
To replace a failed 10-node trial use `NODES=10 REPEATS=1` and a new directory.

## What the numbers mean

- The [#16 generator](../../backend/app/generator.py) schedules one snapshot per
  node every second, with eight readings in a burst per node, seed 1701 and no
  missing sensors. A snapshot is eight separate publishes. Trials start after
  subscription confirmation. The first 10 s warm up the same tables, listener
  and model used for measurement.
- [run.py](run.py) wraps the actual listener and database call in the benchmark
  process. All event times are seconds on the same host's `time.perf_counter()`.
  The generator records the instant before Paho publish and the QoS 1 PUBACK.
  Delivery is entry to the listener callback. Commit is the return of
  `insert_sensor_reading` after the SQLAlchemy transaction exits successfully.
  Callback return includes synchronous `build_room_status`. This work delays
  the next message even though the current reading has already committed.
- For the measured cohort (scheduled after warm-up), each rate counts its
  own events inside the same half-open interval divided by window seconds.
  PUBACKs, final counts and percentiles include the drain. The harness waits
  for at least 3 s without a new callback after the window, with a 120 s
  limit, then stops the listener before reading every SQL row. Missing means
  absent at that cutoff. Duplicates are extra rows for one identity.
- Percentiles use nearest rank on the first successful commit per identity.
  The CSV also reports scheduled-to-commit delay and time from commit to
  callback return. Missing readings have no latency. Independently, one
  node_1 temperature reading every 10 s is queried immediately after its
  snapshot is sent, then at 50 ms sleep intervals for up to 5 s. Visibility
  times include query overhead and polling delay. This is a sparse check.
- [analyze.py](analyze.py) verifies the ordered manifest against the wire
  records. The join key is **node ID, sensor and UTC wire timestamp**.
  All sensors in a snapshot share a timestamp. Manifest `captured_at` is a
  relative offset. Optional `boot_id` and `sample_id` from #16 cross-check
  the payload but are unnecessary for the join. The audit fails on ambiguous
  generated keys, changed values, unexpected payloads or any disagreement
  between commit counts and stored rows per key. It also rejects runs when
  elapsed wire UTC and elapsed publish time diverge by over one second.
- Each local trial directory contains a manifest, publisher timings, listener
  events and SQL rows as compressed JSON lines. The run JSON includes the
  clock origin, outage boundaries and local environment. The example above
  writes these files under the repository's ignored `runs/` directory.

## Setup and limits

The suite exercised the unchanged backend at `191c53a` on `main-testing`.
One QoS 1 publisher sent readings through a local Mosquitto broker to the
[listener](../../backend/app/mqtt_listener.py). The listener uses QoS 0, a
clean session and fixed ID `echotwin-backend`. No competing client used that
ID. Publisher, listener and visibility probe shared one Python process.

PostgreSQL and TimescaleDB used the application's hypertables, indexes
and retention policies. Each reading had its own transaction with synchronous
commit enabled. TimescaleDB logged background worker allocation warnings
for retention jobs as the temporary databases accumulated. No generated row
was old enough for retention. The benchmark included the bundled isolation
forest and synchronous fusion. No CV events or WebSocket clients were active.

These results describe short runs on one host with fresh tables and bursty
simulated traffic. They cannot establish maximum sustained capacity, prove
crash durability or exactly-once delivery, isolate the cost of fusion, or
predict device-to-dashboard latency. The timer wrappers and visibility
queries add some overhead. No performance change was evaluated.
