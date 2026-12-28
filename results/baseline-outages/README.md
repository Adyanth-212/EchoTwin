# Issue 18 Windows baseline

This procedure measures the existing v1 MQTT path on one Windows laptop.
The source baseline is `e378170fca39d03f8cd0dbdf384a6cabb87bb8ee`.
The local source tag is `baseline-v1-windows-issue18`.
Listener, database and simulated Serial bridge outage results are recorded
below. Physical ESP32 and USB behaviour remain unverified.
The local healthy-path check stored all eight attempted mock readings and
returned one room-status record. Its evidence is in `setup-smoke/result.json`.
All 14 existing serial-tool unit tests passed on Windows.

## Local setup

To review these results from a fresh clone after the branch and baseline
tag have been published, use the following commands. The branch contains
the baseline source plus the procedures, helpers, raw evidence and learning
note. The tag identifies the source commit used for the experiments.

```powershell
git clone https://github.com/Adyanth-212/EchoTwin.git
cd EchoTwin
git checkout issue-18-windows
git rev-parse 'baseline-v1-windows-issue18^{commit}'
```

The last command should report
`e378170fca39d03f8cd0dbdf384a6cabb87bb8ee`.

Use Docker Desktop with Linux containers and WSL 2. Run the commands below
in PowerShell from this checkout's root.
Open a fresh PowerShell terminal after Docker installation so its command
directory is available on PATH.

Create the ignored local `.env` file with these experiment settings.

```powershell
@'
COMPOSE_PROJECT_NAME=echotwin-issue18
SERVER_IP=127.0.0.1
FRONTEND_IP=127.0.0.1
FIRMWARE_LAPTOP_IP=127.0.0.1
MQTT_BROKER_HOST=127.0.0.1
MQTT_BROKER_PORT=1883
POSTGRES_HOST=postgres
POSTGRES_PORT=5432
POSTGRES_DB=echotwin
POSTGRES_USER=echotwin
POSTGRES_PASSWORD=changeme
SENSOR_TIMESTAMP_MAX_AGE_SECONDS=300
SENSOR_TIMESTAMP_FUTURE_TOLERANCE_SECONDS=60
CORS_ALLOWED_ORIGINS=http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173
TAILSCALE_OLLAMA_URL=
'@ | Set-Content .env
```

The recorded container image digests are in `setup-smoke/image-digests.jsonl`.
The resolved configuration is in `setup-smoke/compose.redacted.json`.
The source Compose file uses moving image tags. Record the image digests
of a reproduction run when comparing its behaviour with this baseline.

```powershell
docker compose --env-file .env -p echotwin-issue18 -f backend/docker-compose.yml up -d --build
docker compose --env-file .env -p echotwin-issue18 -f backend/docker-compose.yml ps
Invoke-RestMethod http://localhost:8000/health
Invoke-RestMethod http://localhost:8000/db-health
```

The Windows publisher connects to `localhost:1883`. Inside Compose, FastAPI
connects to `mosquitto:1883` and `postgres:5432`. Optional Ollama is disabled
by an empty `TAILSCALE_OLLAMA_URL` in the ignored local `.env`.

Install the publisher and serial dependencies in the local virtual environment.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r results/baseline-outages/setup-smoke/publisher-requirements.txt
```

## Evidence to capture

Create a separate run directory for each experiment. Record the source SHA,
the local baseline tag, Windows and WSL versions, Docker versions, image IDs
and digests, sanitized resolved Compose configuration, and start/end times
in UTC. The source uses moving image tags, so image digests are needed for
reproduction. Save publisher output, timestamped service logs, periodic
`docker stats --no-stream` output, and database exports covering the run.
Review configuration and logs for credentials before committing them.

## Healthy run first

In a second PowerShell terminal at the checkout root, start the existing mock.
Use a separate publisher log for each experiment. Keep that publisher running
through the experiment's failure and recovery intervals.

```powershell
.\.venv\Scripts\python.exe -u backend/mocks/mock_mqtt_publisher.py
```

Save the output with `Tee-Object` into the experiment's run directory.
Confirm that fresh readings appear at `http://localhost:8000/sensor-readings`
and `http://localhost:8000/room-status` before injecting failures.
The mock uses default MQTT QoS 0. The serial bridge publishes at QoS 1,
while the current backend subscribes at default QoS 0. Record the producer
used for each run.

## Listener outage

Record a healthy interval, then kill the FastAPI container while publishing.
Capture actual container start/finish times and logs to measure the outage
duration.

```powershell
docker compose --env-file .env -p echotwin-issue18 -f backend/docker-compose.yml kill -s SIGKILL fastapi
docker compose --env-file .env -p echotwin-issue18 -f backend/docker-compose.yml up -d fastapi
```

After recovery, export stored readings and compare the exact v1 payloads
with the publisher log. The REST endpoint caps exports at 500 rows. For a
longer run, export the entire run interval directly from `sensor_readings`
using PostgreSQL `COPY (SELECT ...) TO STDOUT WITH CSV HEADER` through
`docker compose ... exec -T postgres psql -X -U echotwin -d echotwin`.
Preserve node, sensor, timestamp, and value when matching. Count duplicate
occurrences separately. A publisher print records a publish attempt.
Database rows establish which readings were stored.

## Database outage

While publishing, record healthy statistics and stop the database for
180 seconds. During the outage, collect FastAPI logs, container state and
memory samples. Then start the database and observe ingestion recovery.

```powershell
docker compose --env-file .env -p echotwin-issue18 -f backend/docker-compose.yml stop postgres
# Record the outage start. Keep collecting logs and memory for 180 seconds.
docker compose --env-file .env -p echotwin-issue18 -f backend/docker-compose.yml start postgres
```

Compare publisher output with stored readings for the healthy, outage and
recovery intervals. Record whether recovery requires restarting FastAPI.
The current callback writes directly to the database and has no application
retry around that write. Observe the actual failure before drawing conclusions.

## Serial bridge restart while disconnected

For the hardware-free Windows procedure, follow `serial-simulation.md`.
It uses `simulate_serial_device.py` and `run_simulated_bridge.py` in this
folder. The verified helpers run the baseline bridge with pyserial's TCP
transport. Record this as simulated Serial evidence.

For later hardware validation, use an attached ESP32 and its Windows COM port. Run
`.\.venv\Scripts\python.exe -m serial.tools.list_ports -v` to identify it.
Stop Mosquitto, keep capturing structured Serial records, and restart the
bridge while the broker is still offline. Use distinct capture labels before
and after the restart. Restart Mosquitto and compare both local captures
with the database.

```powershell
.\.venv\Scripts\python.exe -u esp32-firmware/tools/serial_to_mqtt.py --port COM_PORT --broker-host localhost --label baseline_offline --output-dir results/baseline-outages/serial-captures
```

Replace `COM_PORT` with the detected port. Record whether opening the serial
port resets the ESP32. Keep hardware-backed and simulated evidence identified
in the findings. Source inspection shows that `publish_record()` returns
without publishing when disconnected and does not read old capture files
on restart. Local capture files are flushed, with no explicit fsync.

## Timestamp policy and findings

The default admission window rejects timestamps older than 300 seconds or
more than 60 seconds ahead. Record the configured values used in each run.
Any later manual replay must account for this freshness check.

| Experiment | Evidence | Observed outcome |
|---|---|---|
| Healthy local path | `setup-smoke/result.json` | Eight attempted readings matched eight stored readings; room status available |
| Listener kill/restart | `listener-01/findings.md` and `listener-01/comparison.json` | 1,504 publish attempts, 1,376 matched stored rows, 128 unmatched during outage and startup |
| Multi-minute database outage | `database-01/findings.md`, `comparison.json`, and `manual-recovery.json` within that run folder | 688 attempts, 120 stored, 568 unmatched; MQTT thread exited; API restart restored fresh ingestion |
| Simulated Serial bridge restart while disconnected | `serial-01/findings.md` and `serial-01/comparison.json` | 272 captured samples; 1,416 connected readings stored; 760 offline readings remained local and absent from storage after reconnection |

After the experiments, write the learning note in `docs/learning/outage.md`
using the observed results and review the findings with the issue's reviewer.
