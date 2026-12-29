"""One E0 trial. Run via suite.sh against its private cluster and broker."""
import argparse
import gzip
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import text

from app import anomaly, config, db, generator, mqtt_listener

clock = time.perf_counter
WARMUP = 10
SEED = 1701


def write_rows(path, rows):
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        for row in rows:
            print(json.dumps(row, separators=(",", ":")), file=stream)


def database_settings():
    with db.engine.connect() as conn:
        settings = dict(conn.execute(text("""
            SELECT name, setting FROM pg_settings WHERE name IN
            ('server_version', 'shared_buffers', 'fsync', 'synchronous_commit',
             'full_page_writes', 'wal_level', 'wal_sync_method', 'block_size')
        """)).all())
        settings["timescaledb"] = conn.scalar(text(
            "SELECT extversion FROM pg_extension WHERE extname='timescaledb'"))
        return settings


def observe_visibility(row):
    # Independent READ COMMITTED statements. Stop after 5 s even during an outage.
    deadline = clock() + 5
    with db.engine.connect() as conn:
        while clock() < deadline:
            found = conn.scalar(text("""
                SELECT 1 FROM sensor_readings WHERE room_id='corridor_a'
                AND node_id=:node_id AND sensor=:sensor AND time=:timestamp
            """), row)
            if found:
                return clock()
            time.sleep(0.05)
    return None


class Listener:
    def __init__(self):
        self.client = None
        self.events = []
        self.subscribed = threading.Event()
        self.on_connect = mqtt_listener.on_connect
        self.on_message = mqtt_listener.on_message
        self.insert = db.insert_sensor_reading

    def connect(self, client, *args):
        client.on_subscribe = self.suback
        self.on_connect(client, *args)

    def suback(self, client, userdata, mid, codes, properties):
        if [code.value for code in codes] == [0]:
            self.subscribed.set()

    def receive(self, client, userdata, msg):
        received = clock()
        self.events.append(dict(received=received, committed=None, payload=msg.payload))
        self.on_message(client, userdata, msg)
        self.events[-1]["returned"] = clock()

    def commit(self, *args):
        # engine.begin() has exited successfully. Fusion still runs synchronously
        # in the original callback before this one listener can deliver again.
        self.insert(*args)
        self.events[-1]["committed"] = clock()

    def start(self):
        self.subscribed.clear()
        self.client = mqtt_listener.start_mqtt_listener()
        if not self.subscribed.wait(10):
            raise RuntimeError("No QoS 0 SUBACK")

    def stop(self):
        mqtt_listener.stop_mqtt_listener(self.client)
        self.client = None

    def interrupt(self, start):
        time.sleep(max(0, start + WARMUP + 7.5 - clock()))
        requested = clock()
        self.stop()
        stopped = clock()
        time.sleep(3)
        self.start()
        return dict(requested=requested, stopped=stopped, subscribed=clock())


def run(folder, seconds, outage):
    if not db.engine.url.database.startswith("e0_") or config.MQTT_BROKER_PORT != 18817:
        raise ValueError("Use the isolated services from suite.sh")
    folder.mkdir()
    db.init_db()
    count = config.LOADTEST_NODE_COUNT
    nodes = [generator.make_node(SEED, i + 1) for i in range(count)]
    sender = generator.MqttSender(config.MQTT_BROKER_HOST, config.MQTT_BROKER_PORT, 1)
    listener = Listener()
    records, manifest, wire, samples = [], [], [], []
    metadata = generator.collect_run_metadata(
        dict(nodes=count, seconds=seconds, warmup=WARMUP, seed=SEED,
             missing_rate=0, outage=outage), sender, folder, datetime.now(timezone.utc))
    metadata["database"] = database_settings()
    metadata["model_sha256"] = generator.sha256_of_file(anomaly.MODEL_PATH)
    publish = sender.client.publish

    def capture(topic, payload, qos):
        info = publish(topic, payload, qos=qos)
        wire.append(payload)
        return info

    def snapshot(data):
        manifest.extend(generator.manifest_lines(data))

    def watch(planned_snapshot, planned, timings):
        if outage and not timings:
            interruptions.append(pool.submit(listener.interrupt, planned))
        send(planned_snapshot, planned, timings)
        if planned_snapshot["node_id"] == "node_1" and planned_snapshot["sample_id"] % 10 == 0:
            first = len(wire) - len(planned_snapshot["readings"])
            samples.append((first, pool.submit(observe_visibility, json.loads(wire[first]))))

    send = sender.send_snapshot
    with (patch.object(mqtt_listener, "on_connect", listener.connect),
          patch.object(mqtt_listener, "on_message", listener.receive),
          patch.object(db, "insert_sensor_reading", listener.commit),
          patch.object(sender.client, "publish", capture),
          patch.object(sender, "send_snapshot", watch),
          ThreadPoolExecutor(max_workers=2) as pool):
        listener.start()
        sender.start()
        try:
            interruptions = []
            start = generator.run_schedule(nodes, WARMUP + seconds, 0, sender,
                                           records, snapshot)
            sender.wait_for_all(generator.FINISH_TIMEOUT_SECONDS)
            metadata["interruptions"] = [task.result() for task in interruptions]
            end = start + WARMUP + seconds
            time.sleep(max(0, end - clock()))
            while clock() < end + 120:
                last = listener.events[-1] if listener.events else {}
                if clock() - max(end, last.get("received", end)) >= 3:
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError("Listener did not drain")
        finally:
            sender.stop()
            listener.stop()

    metadata.update(start=start, stopped=clock())
    for index, future in samples:
        records[index]["visible"] = future.result()
    for item, payload in zip(records, wire, strict=True):
        item["wire"] = json.loads(payload)
    for event in listener.events:
        event["payload"] = json.loads(event["payload"])
    with db.engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT id, node_id, sensor, time, value, raw_data FROM sensor_readings ORDER BY id
        """)).mappings()
        write_rows(folder / "stored.jsonl.gz", (
            {**row, "time": row.time.astimezone(timezone.utc).isoformat()} for row in rows))
    write_rows(folder / "listener.jsonl.gz", listener.events)
    write_rows(folder / "publisher.jsonl.gz", records)
    with gzip.open(folder / "manifest.jsonl.gz", "wt", encoding="utf-8") as stream:
        stream.writelines(manifest)
    (folder / "run.json").write_text(json.dumps(metadata, indent=2) + "\n")
    print(folder, len(records), "published,", len(listener.events), "callbacks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--seconds", type=generator.positive_int, required=True)
    parser.add_argument("--outage", action="store_true")
    args = parser.parse_args()
    run(args.folder, args.seconds, args.outage)
