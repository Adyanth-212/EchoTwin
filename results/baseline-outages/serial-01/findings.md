# Simulated Serial bridge outage findings

The source baseline is `e378170fca39d03f8cd0dbdf384a6cabb87bb8ee`, tagged
locally as `baseline-v1-windows-issue18`. A fixture-based simulated ESP32
emitted structured Serial records over a local TCP socket. The existing
bridge ran with pyserial's TCP transport. Its parser, local capture,
timestamp assignment and MQTT publishing code executed from the baseline.

## Results

| Bridge process and MQTT state | Locally captured samples | Mapped sensor readings | Queued for MQTT | Matched stored readings |
|---|---|---|---|---|
| Before bridge restart, connected | 13 | 104 | 104 | 104 |
| Before bridge restart, offline | 67 | 536 | 0 | 0 |
| After bridge restart, offline | 28 | 224 | 0 | 0 |
| After bridge restart, connected | 164 | 1,312 | 1,312 | 1,312 |
| Total | 272 | 2,176 | 1,416 | 1,416 |

All 760 sensor readings mapped from offline captures remained absent from
the database export after reconnection. The offline category includes the
first sample captured before the initial MQTT connection was established.
Every captured sample mapped to eight v1 sensor messages.

The original JSONL and CSV capture files remain present and readable after
the bridge restart. They each contain 80 records with sample IDs 9 through
88. The second bridge process captured 192 records with sample IDs 97
through 288. The JSONL and CSV sample sequences match within each process.
The simulated source advanced by eight additional samples between bridge
processes. Those samples were absent from local capture and are separate
from the 760 locally captured readings absent from database storage.

The broker stop and start commands were recorded about 93.77 seconds apart.
The broker service log records shutdown and startup. The backend MQTT client
reconnected to the restarted broker, and fresh readings reached storage.
There are zero duplicate stored comparison keys for the captured readings.

## Explanation

The bridge writes each record to JSONL and CSV before calling
`publish_record()`. That function returns zero while disconnected. Starting
a new bridge process creates new capture files and does not scan previous
capture files for pending records. This code path is consistent with the
observed local-only captures and successful fresh ingestion on reconnection.

The bridge publishes at MQTT QoS 1. The backend subscribes at default QoS 0.
Broker acknowledgements establish MQTT broker receipt. The database export
establishes which mapped readings reached storage.

## Evidence and limits

- `device.log` records the simulated source's sample sequence and socket
  write attempts.
- `bridge-before.log` and `bridge-after.log` record each captured sample,
  MQTT connection state and queued counts.
- `captures/` contains each process's JSONL and CSV files.
- `events.log` records broker stop and start requests in UTC.
- `services.log` records broker shutdown, startup and backend reconnection.
- `stored-readings-full.csv` includes earlier experiments. Matching uses
  node, sensor, value and the exact capture host timestamp.
- `comparison.json` records counts, file hashes taken after the experiment,
  sample ranges and comparison limits.
- `offline-unmatched-readings.json` lists all 760 local-only readings.
- `connected-unmatched-readings.json` is empty.

The original captures remain readable. Before/after hashes were not recorded,
so this run establishes retained readable content and matching local formats.
The helpers replace the physical serial transport. USB behaviour, baud timing,
ESP32 resets, physical sensor readings and power-loss durability remain
unverified. Results cover this one simulated run and its post-reconnection
observation interval.
