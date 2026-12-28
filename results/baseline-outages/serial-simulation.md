# Simulated Serial bridge outage procedure

The simulated device emits fixture-based `[SERIAL_DATA]` records over TCP
on `127.0.0.1:8765`. The wrapper adapts pyserial's Serial factory to its TCP
transport and calls the existing `serial_to_mqtt.run_bridge()` function.
Parsing, local JSONL and CSV capture, timestamp assignment, MQTT publishing,
disconnect handling and reconnect handling use the baseline bridge code.

This experiment measures the software bridge with simulated Serial input.
Physical USB behaviour, serial baud timing, ESP32 resets, power loss and
real sensor measurements remain unverified.

The helper verification captured ten records. Nine were captured while
MQTT was connected, producing 72 queued readings, all matched in storage.
The initial record was captured before MQTT connected and stayed local.
The evidence is in `serial-helper-check/verification.json`.

## Prepare three PowerShell windows

Open each window at the root of your checkout, then run the following.

```powershell
$lab = "results\baseline-outages"
$run = "$lab\serial-01"
```

## Window 1 starts the simulated device

```powershell
New-Item -ItemType Directory -Path "$run\captures"
.\.venv\Scripts\python.exe -u "$lab\simulate_serial_device.py" |
    Tee-Object "$run\device.log"
```

Leave this running through both bridge processes.

## Window 2 starts the bridge

```powershell
.\.venv\Scripts\python.exe -u "$lab\run_simulated_bridge.py" --label before_restart --output-dir "$run\captures" 2>&1 |
    Tee-Object "$run\bridge-before.log"
```

Wait for `mqtt=connected`, `queued=8` and an increasing valid count.
Let it capture healthy input for about 15 seconds.

## Window 3 stops the broker

```powershell
$compose = @("--env-file", ".env", "-p", "echotwin-issue18", "-f", "backend/docker-compose.yml")
"Broker stop requested: $([DateTime]::UtcNow.ToString('o'))" |
    Add-Content "$run\events.log"
docker compose @compose stop mosquitto
```

Observe Window 2. Once it reports `mqtt=offline` and `queued=0`, keep it
running for at least 15 seconds. Confirm the valid capture count increases.

## Restart the bridge while the broker is stopped

Press Ctrl+C in Window 2. Record the restart from Window 3.

```powershell
"Bridge restart while broker offline: $([DateTime]::UtcNow.ToString('o'))" |
    Add-Content "$run\events.log"
Get-ChildItem "$run\captures" -File |
    Get-FileHash -Algorithm SHA256 |
    Export-Csv "$run\before-restart-hashes.csv" -NoTypeInformation
```

Run this in Window 2.

```powershell
.\.venv\Scripts\python.exe -u "$lab\run_simulated_bridge.py" --label after_restart --output-dir "$run\captures" 2>&1 |
    Tee-Object "$run\bridge-after.log"
```

Keep it running offline for at least 15 seconds. Confirm the valid count
increases while `queued=0`.

## Window 3 restores the broker

```powershell
"Broker start requested: $([DateTime]::UtcNow.ToString('o'))" |
    Add-Content "$run\events.log"
docker compose @compose start mosquitto
```

Allow both the bridge and backend MQTT client to reconnect. Check current
readings twice, a few seconds apart, and confirm timestamps advance.

```powershell
Invoke-RestMethod 'http://localhost:8000/sensor-readings?limit=8'
```

Once fresh readings are flowing, keep capturing for another 30 seconds.
Then press Ctrl+C in Window 2, followed by Window 1.

## Window 3 saves evidence

```powershell
docker compose @compose logs --timestamps --no-color |
    Set-Content "$run\services.log"
docker compose @compose exec -T postgres psql -X -U echotwin -d echotwin `
    -c "COPY (SELECT time, node_id, room_id, sensor, value FROM sensor_readings ORDER BY time) TO STDOUT WITH CSV HEADER" |
    Set-Content "$run\stored-readings-full.csv"
Get-ChildItem "$run\captures" -File |
    Get-FileHash -Algorithm SHA256 |
    Export-Csv "$run\after-restart-hashes.csv" -NoTypeInformation
```

Compare each capture record's mapped MQTT readings with database rows using
node, sensor, value and host timestamp. Classify connected, offline before
restart and offline after restart separately from the bridge logs. Compare
the hashes for the original capture files to verify their contents survived
the bridge restart. Broker PUBACK counts indicate broker acknowledgements.
Database rows establish stored readings.

Record whether offline captures appear in storage after reconnection. If
fresh readings fail to resume, preserve logs before changing service state.
