# Listener outage findings

This local Windows run used simulated readings from the existing QoS 0 mock publisher.

The source baseline is `e378170fca39d03f8cd0dbdf384a6cabb87bb8ee`, tagged locally as `baseline-v1-windows-issue18`.

| Interval | Publish attempts | Matched database rows | Unmatched attempts |
|---|---|---|---|
| Before kill | 1256 | 1256 | 0 |
| Kill to restart command | 120 | 0 | 120 |
| After restart command | 128 | 120 | 8 |

The kill and restart commands were recorded 76.02 seconds apart. The unmatched attempts remained absent from the database export taken after recovery. New readings resumed appearing after restart.

The publisher log contains 1504 attempts. The uncapped database export contains 1376 rows in the run interval. The comparison matches node, sensor, value and timestamp. The stored export contains 0 duplicate comparison keys.

The original REST export was capped at 500 rows. Use `stored-readings-full.csv` for this result. Publisher prints establish attempts and do not establish broker receipt. Command timestamps include startup delay before the listener reconnects.

The current MQTT listener subscribes at default QoS 0 and uses a clean session. There is no application backlog replay on restart. These code and configuration details are consistent with the observed gap.

## Evidence

- `publisher.log` records simulated publish attempts.
- `events.log` records kill and restart command times in UTC.
- `services.log` records backend restart and broker disconnection/reconnection.
- `stored-readings-full.csv` is the uncapped SQL export for the run interval.
- `comparison.json` records counts and comparison boundaries.
- `unmatched-readings.json` lists the attempts absent from the stored export.

Database and serial-bridge outage experiments remain pending.
