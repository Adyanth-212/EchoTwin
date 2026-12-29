#!/usr/bin/env bash
# Run from the repository root with PostgreSQL + TimescaleDB and mosquitto on PATH.
set -euo pipefail
here=results/E0
out=${1:?Pass a new output directory}
mkdir "$out"
work=$(mktemp -d /tmp/echotwin-e0.XXXXXXXX)
export PGHOST="$work" PGUSER=e0 PGPORT=55417 PGDATABASE=postgres
export MQTT_BROKER_HOST=127.0.0.1 MQTT_BROKER_PORT=18817
export PYTHONPATH=backend PYTHONUNBUFFERED=1
cleanup() {
    if [[ -n ${broker:-} ]]; then kill "$broker" 2>/dev/null || true; fi
    if [[ -f "$work/data/postmaster.pid" ]]; then pg_ctl -D "$work/data" -m fast -w stop; fi
    rm -rf "$work"
}
trap cleanup EXIT
initdb -D "$work/data" --locale=C -E UTF8 -A trust -U e0 > "$work/init.log"
pg_ctl -D "$work/data" -l "$work/pg.log" -w start \
    -o "-k $work -h '' -p $PGPORT -c shared_preload_libraries=timescaledb -c timescaledb.telemetry_level=off"
mosquitto -c "$here/mosquitto.conf" > "$work/mqtt.log" 2>&1 &
broker=$!
sleep 1
kill -0 "$broker" || { cat "$work/mqtt.log"; exit 1; }
mosquitto -h 2>/dev/null | head -1 > "$out/broker.txt"
python -m pip freeze > "$out/packages.txt"
for repeat in $(seq 1 "${REPEATS:-3}"); do
    for nodes in ${NODES:-1 4 10 outage}; do
        name="e0_${nodes}_$repeat"
        createdb "$name"
        export DATABASE_URL="postgresql+psycopg2://e0@/$name?host=$work&port=$PGPORT"
        kill -0 "$broker"
        if [[ $nodes == outage ]]; then
            LOADTEST_NODE_COUNT=4 python "$here/run.py" "$out/$name" --seconds 20 --outage
        else
            LOADTEST_NODE_COUNT=$nodes python "$here/run.py" "$out/$name" --seconds "${SECONDS_PER_RUN:-300}"
        fi
    done
done
