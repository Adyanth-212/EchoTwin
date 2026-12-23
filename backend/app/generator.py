import argparse
import csv
import hashlib
import importlib.metadata
import ipaddress
import json
import os
import platform
import random
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse
from datetime import datetime, timezone
from pathlib import Path

import paho.mqtt.client as mqtt


def positive_int(text):
    # argparse type: rejects 0 and negative numbers with a clear error.
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more, got " + text)
    return value


parser = argparse.ArgumentParser(description="Generate simulated sensor load and send it over MQTT or HTTP.")
parser.add_argument("--nodes", type = positive_int, help = "Number of nodes to generate.", required = True)

# Exactly one of --duration or --limit must be given, never both.
run_length = parser.add_mutually_exclusive_group(required = True)
run_length.add_argument("--duration", type = positive_int, help = "How long to run, in seconds.")
run_length.add_argument("--limit", type = positive_int, help = "How many samples each node sends before stopping.")

parser.add_argument("--target", type = str, choices = ["mqtt", "http"], default = "mqtt", help = "Target to send messages to.")
parser.add_argument("--seed", type = int, required = True, help = "Seed for all generated data. Same seed gives the same manifest.")
parser.add_argument("--out-dir", type = Path, default = Path("runs"), help = "Folder for this run's output files (manifest, run metadata, timings).")

parser.add_argument("--qos", type = int, choices = [0, 1, 2], default = 0, help = "MQTT QoS level for publishing.")
parser.add_argument("--broker-host", type = str, default = "localhost", help = "MQTT broker host.")
parser.add_argument("--broker-port", type = int, default = 1883, help = "MQTT broker port.")
parser.add_argument("--api-url", type = str, default = "http://localhost:8000", help = "Base URL for the HTTP target (not used until #23).")
parser.add_argument("--missing-rate", type = float, default = 0.0, help = "Chance (0 to 1) that a sensor reading is left out of a snapshot.")


# The 8 ESP32 sensors from schemas/mqtt_and_ws.md. A list, not a set, so the
# order is fixed: every run draws random numbers for the sensors in this order.
SENSOR_NAMES = [
    "temperature",
    "humidity",
    "eco2",
    "tvoc",
    "aqi",
    "surface_temp",
    "vibration_magnitude",
    "vibration_trip",
]

# (low, high) for the sensors that are plain decimal numbers.
FLOAT_RANGES = {
    "temperature": (20.0, 28.0),
    "humidity": (30.0, 60.0),
    "eco2": (400.0, 800.0),
    "tvoc": (0.0, 200.0),
    "surface_temp": (20.0, 30.0),
    "vibration_magnitude": (0.0, 2.0),
}

# Chance that the SW-420 vibration switch is tripped in a given snapshot.
TRIP_CHANCE = 0.05


def make_node(seed, number):
    node_id = "node_" + str(number)

    # Each node gets its own generator, seeded from the run seed AND its own id.
    # A string seed is turned into numbers the same way on every run (Python's
    # hash() is not, so it is never used here). Because node_1's seed doesn't
    # depend on how many nodes there are, node_1's data is the same for any N.
    rng = random.Random(str(seed) + ":" + node_id)

    # The first draw from the node's generator becomes its boot_id:
    # 32 random bits written as 8 hex characters, e.g. "a7f3c91e".
    boot_id = format(rng.getrandbits(32), "08x")

    return {
        "node_id": node_id,
        "boot_id": boot_id,
        "sample_id": 0,
        "rng": rng,
    }


def make_reading(rng, sensor):
    if sensor == "aqi":
        # 1-3 is normal air. 4 and 5 trigger warnings in app/rules.py.
        return rng.randint(1, 3)
    if sensor == "vibration_trip":
        return 1 if rng.random() < TRIP_CHANCE else 0
    low, high = FLOAT_RANGES[sensor]
    return round(rng.uniform(low, high), 2)


def make_snapshot(node, missing_rate):
    rng = node["rng"]
    readings = {}

    for sensor in SENSOR_NAMES:
        is_missing = rng.random() < missing_rate
        # Always draw the value, even for a missing sensor, so the number of
        # draws per snapshot never changes. That way a different missing_rate
        # changes which sensors are absent but never shifts the other values.
        value = make_reading(rng, sensor)
        if not is_missing:
            readings[sensor] = value

    snapshot = {
        "node_id": node["node_id"],
        "boot_id": node["boot_id"],
        "sample_id": node["sample_id"],
        # Relative time: seconds since the run started. One snapshot per
        # second, so this equals sample_id. No wall clock, so it's deterministic.
        "captured_at": node["sample_id"],
        "readings": readings,
    }

    node["sample_id"] += 1
    return snapshot


# One snapshot per node per second, like the real ESP32's serial report.
SAMPLE_INTERVAL_SECONDS = 1.0

# How long to wait at the end for messages that haven't finished yet.
FINISH_TIMEOUT_SECONDS = 10.0


def new_timing_record(snapshot, sensor, planned):
    # One record per message. All times are time.perf_counter() readings: a monotonic clock
    # (never jumps) with sub-microsecond resolution. On Windows,
    # time.monotonic() only ticks every ~15.6 ms, too coarse for latency.
    return {
        "node_id": snapshot["node_id"],
        "boot_id": snapshot["boot_id"],
        "sample_id": snapshot["sample_id"],
        "sensor": sensor,
        "mid": None,
        "status": "pending",
        "planned": planned,
        "started": None,
        "finished": None,
    }


class MqttSender:
    # Publishes one MQTT message per reading and records when each one
    # started and finished.
    #
    # paho runs the network in a background thread (loop_start). publish()
    # only queues the message and returns immediately, so a slow broker never
    # holds up the schedule. paho calls _on_publish from that background thread
    # when a message is done; we match it to its record using the message id
    # (mid) that publish() returned.

    def __init__(self, host, port, qos):
        self.host = host
        self.port = port
        self.qos = qos

        # Shared between the main thread and paho's thread, so every access is
        # under this lock. The lock is never held while calling into paho, which
        # could otherwise deadlock against paho's own internal locks.
        self.lock = threading.Lock()
        self.pending = {}         # mid -> record, published but not finished yet
        self.early_finishes = {}  # mid -> (finished, failed), when paho finished
                                  # a message before publish() had even returned

        self.connected = threading.Event()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_publish = self._on_publish

    def start(self):
        try:
            self.client.connect(self.host, self.port, keepalive = 30)
        except OSError as error:
            raise SystemExit(
                "Could not reach the MQTT broker at "
                + self.host + ":" + str(self.port) + ": " + str(error)
            )
        self.client.loop_start()

        # connect() only sends the request. Wait until the broker accepts it,
        # otherwise the first messages could be sent before we're connected.
        if not self.connected.wait(timeout = 10):
            self.client.loop_stop()
            raise SystemExit("The MQTT broker did not accept the connection within 10 seconds.")
        print("Connected to MQTT broker at " + self.host + ":" + str(self.port) + ", QoS " + str(self.qos))

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            print("MQTT connection refused: " + str(reason_code), file = sys.stderr)
        else:
            self.connected.set()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected.clear()
        if reason_code.is_failure:
            print("MQTT disconnected unexpectedly: " + str(reason_code), file = sys.stderr)

    def _on_publish(self, client, userdata, mid, reason_code, properties):
        # Runs on paho's thread. QoS 0: the message was written to the network.
        # QoS 1+: the broker acknowledged it.
        finished = time.perf_counter()
        failed = reason_code.is_failure
        with self.lock:
            record = self.pending.pop(mid, None)
            if record is None:
                self.early_finishes[mid] = (finished, failed)
            else:
                record["finished"] = finished
                record["status"] = "failed" if failed else "done"

    def send_snapshot(self, snapshot, planned, records):
        topic = "echotwin/sensors/" + snapshot["node_id"]
        # One real UTC timestamp per snapshot: all its readings were "taken"
        # together. This goes in the message only, never in the manifest.
        timestamp = datetime.now(timezone.utc).isoformat()

        for sensor, value in snapshot["readings"].items():
            payload = json.dumps({
                "node_id": snapshot["node_id"],
                "sensor": sensor,
                "value": value,
                "timestamp": timestamp,
                "sample_id": snapshot["sample_id"],
                "boot_id": snapshot["boot_id"],
            })
            record = new_timing_record(snapshot, sensor, planned)
            records.append(record)

            record["started"] = time.perf_counter()
            info = self.client.publish(topic, payload, qos = self.qos)
            record["mid"] = info.mid

            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                record["status"] = "error: " + mqtt.error_string(info.rc)
                continue

            with self.lock:
                early = self.early_finishes.pop(info.mid, None)
                if early is not None:
                    record["finished"], failed = early
                    record["status"] = "failed" if failed else "done"
                    continue
                # paho reuses message ids after 65535. If this id is still
                # waiting, that older message never finished.
                stale = self.pending.get(info.mid)
                if stale is not None:
                    stale["status"] = "lost (message id reused)"
                self.pending[info.mid] = record

    def wait_for_all(self, timeout):
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            with self.lock:
                if not self.pending:
                    return
            time.sleep(0.05)
        with self.lock:
            for record in self.pending.values():
                record["status"] = "timeout"
            self.pending.clear()

    def stop(self):
        self.client.disconnect()
        self.client.loop_stop()

    def describe(self):
        # Settings that change what the timings mean, for run.json.
        return {
            "target": "mqtt",
            "host": self.host,
            "port": self.port,
            "qos": self.qos,
            "finished_means": (
                "written to the network (QoS 0, no broker confirmation)"
                if self.qos == 0
                else "acknowledged by the broker"
            ),
            "paho_version": importlib.metadata.version("paho-mqtt"),
            # At QoS 1+, paho holds back messages beyond this many unacked
            # ones, which shows up as extra latency.
            "max_inflight_messages": self.client.max_inflight_messages,
            "max_queued_messages": self.client.max_queued_messages,
        }


class HttpStubSender:
    # Placeholder for the v2 HTTP batch target. POST /v2/telemetry/batch
    # doesn't exist yet (issue #23), so nothing is sent: every message is
    # recorded as "not_sent" so the run still produces a timings file.

    def __init__(self, api_url):
        self.api_url = api_url

    def start(self):
        print("HTTP target is a stub until #23 lands: nothing will be sent to " + self.api_url)

    def send_snapshot(self, snapshot, planned, records):
        for sensor in snapshot["readings"]:
            record = new_timing_record(snapshot, sensor, planned)
            record["status"] = "not_sent"
            records.append(record)

    def wait_for_all(self, timeout):
        pass

    def stop(self):
        pass

    def describe(self):
        host = urlparse(self.api_url).hostname or self.api_url
        return {
            "target": "http",
            "host": host,
            "api_url": self.api_url,
            "finished_means": "nothing is sent yet (stub until #23)",
        }


def run_schedule(nodes, rounds, missing_rate, sender, records, on_snapshot = None, clock = time.perf_counter, sleep = time.sleep):
    # Open-loop schedule: round k is due at start + k seconds, no matter how
    # long earlier rounds took. If we're early, sleep until it's due. If we're
    # late, send right away and let the timings show the lateness. Never
    # "sleep 1 second after the work", which would let a slow system quietly
    # send less (coordinated omission).
    #
    # on_snapshot, if given, sees every snapshot before it is sent (the
    # manifest writer uses it), so the manifest lists what we *meant* to send
    # even if sending fails. clock and sleep are parameters so tests can pass
    # a fake clock.
    start = clock()
    for round_index in range(rounds):
        planned = start + round_index * SAMPLE_INTERVAL_SECONDS
        wait = planned - clock()
        if wait > 0:
            sleep(wait)
        for node in nodes:
            snapshot = make_snapshot(node, missing_rate)
            if on_snapshot is not None:
                on_snapshot(snapshot)
            sender.send_snapshot(snapshot, planned, records)
    return start


# Manifest: one line per reading we intend to send, in this key order. It
# contains nothing that changes between runs (no wall clock, no timings), so
# the same arguments and seed always produce a byte-identical file.
MANIFEST_FIELDS = ["node_id", "boot_id", "sample_id", "sensor", "value", "captured_at"]


def manifest_lines(snapshot):
    lines = []
    for sensor, value in snapshot["readings"].items():
        entry = {
            "node_id": snapshot["node_id"],
            "boot_id": snapshot["boot_id"],
            "sample_id": snapshot["sample_id"],
            "sensor": sensor,
            "value": value,
            "captured_at": snapshot["captured_at"],
        }
        # Compact separators and a fixed key order: same input, same bytes.
        lines.append(json.dumps(entry, separators = (",", ":")) + "\n")
    return lines


def open_manifest(path):
    # newline="\n" stops Windows from writing "\r\n", so a manifest made on
    # Windows is byte-identical to one made on Linux or macOS.
    return path.open("w", encoding = "utf-8", newline = "\n")


def sha256_of_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


TIMING_FIELDS = [
    "node_id",
    "boot_id",
    "sample_id",
    "sensor",
    "mid",
    "status",
    "planned_s",
    "started_s",
    "finished_s",
    "request_latency_ms",
    "schedule_delay_ms",
]


# Fixed decimals so small numbers never turn into scientific notation (7.8e-05).
def seconds_since(start, moment):
    return "" if moment is None else format(moment - start, ".6f")


def milliseconds_between(earlier, later):
    return "" if earlier is None or later is None else format((later - earlier) * 1000, ".3f")


def write_timings(path, records, start):
    # Times are written as seconds since the run started, which is easier to
    # read than raw clock readings. Latency = started -> finished.
    # Schedule delay = planned -> finished, which includes any time spent
    # running late before the message was even started.
    with path.open("w", newline = "", encoding = "utf-8") as file:
        writer = csv.DictWriter(file, fieldnames = TIMING_FIELDS)
        writer.writeheader()
        for record in records:
            writer.writerow({
                "node_id": record["node_id"],
                "boot_id": record["boot_id"],
                "sample_id": record["sample_id"],
                "sensor": record["sensor"],
                "mid": "" if record["mid"] is None else record["mid"],
                "status": record["status"],
                "planned_s": seconds_since(start, record["planned"]),
                "started_s": seconds_since(start, record["started"]),
                "finished_s": seconds_since(start, record["finished"]),
                "request_latency_ms": milliseconds_between(record["started"], record["finished"]),
                "schedule_delay_ms": milliseconds_between(record["planned"], record["finished"]),
            })


def latency_stats(values):
    # median / p95 / max in milliseconds, or None when there's nothing to measure.
    if not values:
        return None
    ordered = sorted(values)
    p95_index = max(0, int(round(0.95 * len(ordered))) - 1)
    return {
        "count": len(ordered),
        "median_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[p95_index], 3),
        "max_ms": round(ordered[-1], 3),
    }


def summarize(records):
    statuses = {}
    for record in records:
        statuses[record["status"]] = statuses.get(record["status"], 0) + 1
    done = [r for r in records if r["status"] == "done"]
    return {
        "messages": len(records),
        "statuses": statuses,
        "request_latency": latency_stats([(r["finished"] - r["started"]) * 1000 for r in done]),
        "schedule_delay": latency_stats([(r["finished"] - r["planned"]) * 1000 for r in done]),
    }


def print_summary(summary):
    print("Messages: " + str(summary["messages"]) + " " + str(summary["statuses"]))
    for label, key in (("Request latency", "request_latency"), ("Schedule delay ", "schedule_delay")):
        stats = summary[key]
        if stats is not None:
            print(
                label + " ms: median " + str(stats["median_ms"])
                + ", p95 " + str(stats["p95_ms"])
                + ", max " + str(stats["max_ms"])
            )


# ---------------------------------------------------------------------------
# Run metadata (run.json). Every helper is best effort: if something can't be
# found out on this machine it is recorded as null, never guessed.
# ---------------------------------------------------------------------------

def run_command(command, cwd = None):
    try:
        result = subprocess.run(
            command, cwd = cwd, capture_output = True, text = True, timeout = 10, check = True
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip()


def git_info():
    repo = Path(__file__).resolve().parent
    commit = run_command(["git", "rev-parse", "HEAD"], cwd = repo)
    if commit is None:
        return {"commit": None, "dirty": None}
    status = run_command(["git", "status", "--porcelain"], cwd = repo)
    # "dirty" means uncommitted changes, so the commit alone doesn't fully
    # describe the code that ran.
    return {"commit": commit, "dirty": bool(status) if status is not None else None}


def total_memory_bytes():
    try:
        if sys.platform == "win32":
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(MemoryStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return status.ullTotalPhys
            return None
        if sys.platform == "darwin":
            output = run_command(["sysctl", "-n", "hw.memsize"])
            return int(output) if output else None
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return None


def cpu_model():
    if sys.platform == "darwin":
        return run_command(["sysctl", "-n", "machdep.cpu.brand_string"])
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
    return platform.processor() or None


def docker_info():
    # Docker Desktop runs containers in a VM, so the engine's CPUs/RAM (not the
    # host's) are what the broker and backend actually get.
    engine = run_command(["docker", "info", "--format", "{{.NCPU}}|{{.MemTotal}}|{{.ServerVersion}}"])
    if not engine or engine.count("|") != 2:
        return {"available": False}
    cpus, memory, version = engine.split("|")
    containers = []
    names = run_command(["docker", "ps", "--format", "{{.Names}}"])
    for name in (names.splitlines() if names else []):
        details = run_command([
            "docker", "inspect", "--format",
            "{{.Config.Image}}|{{.HostConfig.Memory}}|{{.HostConfig.NanoCpus}}",
            name,
        ])
        if not details or details.count("|") != 2:
            continue
        image, memory_limit, nano_cpus = details.split("|")
        containers.append({
            "name": name,
            "image": image,
            # 0 means no limit was set for this container.
            "memory_limit_bytes": int(memory_limit) or None,
            "cpu_limit": (int(nano_cpus) / 1e9) or None,
        })
    return {
        "available": True,
        "server_version": version,
        "engine_cpus": int(cpus),
        "engine_memory_bytes": int(memory),
        "running_containers": containers,
    }


TAILSCALE_RANGE = ipaddress.ip_network("100.64.0.0/10")


def classify_network(host):
    # Where the target is, relative to this machine. Tailscale hands out
    # addresses in 100.64.0.0/10 and MagicDNS names end in .ts.net.
    try:
        address = ipaddress.ip_address(socket.gethostbyname(host))
    except (OSError, ValueError):
        return {"host": host, "address": None, "kind": "unknown"}
    if address.is_loopback:
        kind = "local (same machine)"
    elif address in TAILSCALE_RANGE or host.endswith(".ts.net"):
        kind = "tailnet"
    elif address.is_private:
        kind = "lan"
    else:
        kind = "other"
    return {"host": host, "address": str(address), "kind": kind}


def collect_run_metadata(args, sender, run_dir, started_at):
    disk = shutil.disk_usage(run_dir)
    target = sender.describe()
    return {
        "started_at_utc": started_at.isoformat(),
        "arguments": {key: (str(value) if isinstance(value, Path) else value) for key, value in args.items()},
        "seeds": {
            "run_seed": args["seed"],
            # How each node's generator is seeded, so anyone can reproduce one node.
            "node_seed_scheme": "random.Random(str(run_seed) + ':' + node_id)",
        },
        "generator": {
            "sample_interval_seconds": SAMPLE_INTERVAL_SECONDS,
            "sensors": SENSOR_NAMES,
            "float_ranges": FLOAT_RANGES,
            "aqi_range": [1, 3],
            "trip_chance": TRIP_CHANCE,
            "clock": "time.perf_counter",
        },
        "target": target,
        "network": classify_network(target["host"]),
        "git": git_info(),
        "machine": {
            "os": platform.platform(),
            "python": platform.python_version(),
            "cpu_model": cpu_model(),
            "cpu_count": os.cpu_count(),
            "memory_bytes": total_memory_bytes(),
            "disk_total_bytes": disk.total,
            "disk_free_bytes": disk.free,
        },
        "docker": docker_info(),
    }


def make_run_dir(out_dir, started_at, args):
    # Each run gets its own folder, e.g. runs/20261224T101503Z_seed42_mqtt_n3,
    # so runs never overwrite each other. "-2", "-3"... if two start in the
    # same second.
    base = (
        started_at.strftime("%Y%m%dT%H%M%SZ")
        + "_seed" + str(args["seed"])
        + "_" + args["target"]
        + "_n" + str(args["nodes"])
    )
    out_dir.mkdir(parents = True, exist_ok = True)
    attempt = 1
    while True:
        name = base if attempt == 1 else base + "-" + str(attempt)
        run_dir = out_dir / name
        try:
            run_dir.mkdir()
            return run_dir
        except FileExistsError:
            attempt += 1


def main(argv = None):
    # argv=None reads the real command line; tests pass a list instead.
    args = vars(parser.parse_args(argv))

    node_array = []
    for i in range(1, args["nodes"] + 1):
        node_array.append(make_node(args["seed"], i))

    # One round per second, so --duration 30 and --limit 30 both mean 30
    # snapshots per node. Counting rounds instead of checking the clock keeps
    # the amount of data fixed, so the manifest only depends on the arguments.
    if args["limit"] is not None:
        rounds = args["limit"]
    else:
        rounds = args["duration"]

    if args["target"] == "mqtt":
        sender = MqttSender(args["broker_host"], args["broker_port"], args["qos"])
    else:
        sender = HttpStubSender(args["api_url"])

    sender.start()

    started_at = datetime.now(timezone.utc)
    run_dir = make_run_dir(args["out_dir"], started_at, args)
    manifest_path = run_dir / "manifest.jsonl"
    timings_path = run_dir / "timings.csv"
    print("Run folder: " + str(run_dir))
    print("Sending " + str(rounds) + " snapshots per node for " + str(args["nodes"]) + " nodes")

    # Gather the machine details before sending so the slow Docker/git calls
    # don't happen while we're being timed.
    metadata = collect_run_metadata(args, sender, run_dir, started_at)

    records = []
    completed = False
    manifest_count = [0]  # a list so the inner function can update it
    start = time.perf_counter()
    with open_manifest(manifest_path) as manifest:
        def write_to_manifest(snapshot):
            lines = manifest_lines(snapshot)
            manifest.writelines(lines)
            manifest_count[0] += len(lines)

        try:
            start = run_schedule(node_array, rounds, args["missing_rate"], sender, records, on_snapshot = write_to_manifest)
            completed = True
        except KeyboardInterrupt:
            print("Stopped early with Ctrl+C. Keeping everything recorded so far.")
        finally:
            sender.wait_for_all(FINISH_TIMEOUT_SECONDS)
            sender.stop()

    write_timings(timings_path, records, start)
    summary = summarize(records)

    metadata["ended_at_utc"] = datetime.now(timezone.utc).isoformat()
    metadata["completed"] = completed
    metadata["manifest"] = {
        "file": manifest_path.name,
        "sha256": sha256_of_file(manifest_path),
        "readings": manifest_count[0],
    }
    metadata["results"] = summary
    with (run_dir / "run.json").open("w", encoding = "utf-8", newline = "\n") as file:
        json.dump(metadata, file, indent = 2)
        file.write("\n")

    print_summary(summary)
    print("Manifest sha256: " + metadata["manifest"]["sha256"])
    print("Wrote manifest.jsonl, timings.csv and run.json to " + str(run_dir))
    return run_dir


if __name__ == "__main__":
    main()
