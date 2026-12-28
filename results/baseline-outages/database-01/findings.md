# Database outage findings

This Windows baseline used simulated sensor values from the existing QoS 0
mock publisher. The source commit is
`e378170fca39d03f8cd0dbdf384a6cabb87bb8ee`, tagged locally as
`baseline-v1-windows-issue18`.

| Interval | Publish attempts | Matched stored readings | Unmatched attempts |
|---|---|---|---|
| Before the stop command | 120 | 120 | 0 |
| Stop command to database readiness | 352 | 0 | 352 |
| After database readiness | 216 | 0 | 216 |
| Total | 688 | 120 | 568 |

The stop and start commands were recorded 216.59 seconds apart. PostgreSQL
reported readiness after restart, and the publisher continued for another
133.98 seconds. All 216 attempts in that recovery interval remained absent
from the database export.

## Failure mechanism

The service log records an exception in
`paho-mqtt-client-echotwin-backend`. The traceback passes through the MQTT
message handler and database insertion, ending with a database connection
error reporting that the stopped `postgres` host could not be resolved.
The exception terminated the MQTT thread. The broker later disconnected
the backend client for exceeding its keepalive timeout.

FastAPI's HTTP process continued responding to `/health` with HTTP 200.
The saved log contains 36 such successful checks after the MQTT thread
exception. The existing health check therefore continued passing while
MQTT ingestion had stopped.

## Memory observations

Docker stats reported 128.8 MiB for FastAPI before the outage. Across 18
outage samples, container memory ranged from 125.3 to 129.2 MiB, ending at
128.6 MiB. The samples show bounded memory over this measured interval.
The listener thread had exited during the outage.

## Evidence and interpretation

- `publisher.log` contains 688 publish attempts with their exact payloads.
- `events.log` records the stop and start commands in UTC.
- `services.log` contains the database restart, exception traceback, HTTP
  health checks and broker timeout.
- `memory.log` contains the baseline and 18 outage memory samples.
- `memory-samples.json` contains the extracted FastAPI memory measurements.
- `stored-readings-full.csv` includes earlier experiments. This analysis
  filters to the current publisher's time interval and matches node,
  sensor, value and timestamp.
- `comparison.json` contains the counts and boundaries.
- `unmatched-readings.json` lists the 568 attempts absent from storage.

The stored rows have zero duplicate comparison keys in the run interval.
Publisher prints establish attempts without confirming broker delivery.
The recovery observation ends with the last simulated reading. Results
describe one local run and the configured MQTT and database behaviour.

## Manual recovery

After preserving the original experiment files, the local FastAPI container
was manually restarted. A fresh batch of eight simulated readings then
matched eight stored rows. The API database check returned `connected`.
This records successful recovery through an API restart. In the original
run, ingestion stayed stopped throughout the 133.98-second observation
after database readiness.

`before-manual-recovery.json` records HTTP health, database connectivity and
stale readings before intervention. `manual-recovery-events.log` records
the intervention time. `manual-recovery.json` contains the fresh payloads
and their matched stored rows. The original outage CSV and logs remain the
evidence for the original run.
