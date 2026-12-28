import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

from app import generator
from app.generator import (
    FLOAT_RANGES,
    SENSOR_NAMES,
    MqttSender,
    classify_network,
    main,
    make_node,
    make_run_dir,
    make_snapshot,
    manifest_lines,
    open_manifest,
    run_schedule,
    write_timings,
)


# The folder that contains the app package this test imported, so the
# subprocesses below load exactly the same generator code.
APP_ROOT = Path(generator.__file__).resolve().parents[1]


def run_snapshots(seed, node_count, samples, missing_rate=0.0):
    # Same order the generator uses: every node makes one snapshot per round.
    nodes = [make_node(seed, number) for number in range(1, node_count + 1)]
    snapshots = []
    for _ in range(samples):
        for node in nodes:
            snapshots.append(make_snapshot(node, missing_rate))
    return snapshots


def only_node(snapshots, node_id):
    return [snapshot for snapshot in snapshots if snapshot["node_id"] == node_id]


class SeedDeterminismTests(unittest.TestCase):
    def test_same_seed_gives_identical_snapshots(self):
        self.assertEqual(run_snapshots(42, 3, 20), run_snapshots(42, 3, 20))

    def test_different_seed_gives_different_snapshots(self):
        self.assertNotEqual(run_snapshots(42, 3, 20), run_snapshots(43, 3, 20))

    def test_node_data_does_not_depend_on_node_count(self):
        alone = only_node(run_snapshots(42, 1, 20), "node_1")
        with_others = only_node(run_snapshots(42, 5, 20), "node_1")
        self.assertEqual(alone, with_others)

    def test_same_seed_matches_across_separate_python_processes(self):
        # Python randomises str hashing per process. Running twice with
        # different PYTHONHASHSEED values catches any accidental use of
        # hash() or set ordering in the generated data.
        script = (
            "import json\n"
            "from app.generator import make_node, make_snapshot\n"
            "nodes = [make_node(42, n) for n in range(1, 4)]\n"
            "for _ in range(10):\n"
            "    for node in nodes:\n"
            "        print(json.dumps(make_snapshot(node, 0.2)))\n"
        )
        outputs = []
        for hash_seed in ("1", "2"):
            python_path = os.pathsep.join(
                part for part in (str(APP_ROOT), os.environ.get("PYTHONPATH")) if part
            )
            env = dict(os.environ, PYTHONHASHSEED=hash_seed, PYTHONPATH=python_path)
            result = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            outputs.append(result.stdout)
        self.assertEqual(outputs[0], outputs[1])
        self.assertTrue(outputs[0])


class NodeIdentityTests(unittest.TestCase):
    def test_boot_id_is_eight_hex_characters(self):
        boot_id = make_node(42, 1)["boot_id"]
        self.assertEqual(len(boot_id), 8)
        int(boot_id, 16)  # raises ValueError if it isn't hex

    def test_boot_id_comes_from_the_seed(self):
        self.assertEqual(make_node(42, 1)["boot_id"], make_node(42, 1)["boot_id"])
        self.assertNotEqual(make_node(42, 1)["boot_id"], make_node(43, 1)["boot_id"])

    def test_each_node_gets_its_own_boot_id(self):
        boot_ids = {make_node(42, number)["boot_id"] for number in range(1, 11)}
        self.assertEqual(len(boot_ids), 10)

    def test_node_ids_start_at_one(self):
        self.assertEqual(make_node(42, 1)["node_id"], "node_1")

    def test_sample_id_counts_up_from_zero(self):
        snapshots = run_snapshots(42, 1, 5)
        self.assertEqual([s["sample_id"] for s in snapshots], [0, 1, 2, 3, 4])

    def test_captured_at_is_relative_seconds(self):
        for snapshot in run_snapshots(42, 2, 5):
            self.assertEqual(snapshot["captured_at"], snapshot["sample_id"])


class MissingSensorTests(unittest.TestCase):
    def test_no_missing_sensors_when_rate_is_zero(self):
        for snapshot in run_snapshots(42, 2, 20, missing_rate=0.0):
            self.assertEqual(list(snapshot["readings"]), SENSOR_NAMES)

    def test_missing_sensors_are_left_out_not_zeroed(self):
        for snapshot in run_snapshots(42, 2, 5, missing_rate=1.0):
            self.assertEqual(snapshot["readings"], {})

    def test_missing_rate_does_not_change_other_values(self):
        full = run_snapshots(42, 2, 50, missing_rate=0.0)
        partial = run_snapshots(42, 2, 50, missing_rate=0.3)
        dropped = 0
        for full_snapshot, partial_snapshot in zip(full, partial):
            for sensor, value in partial_snapshot["readings"].items():
                self.assertEqual(value, full_snapshot["readings"][sensor])
            dropped += len(full_snapshot["readings"]) - len(partial_snapshot["readings"])
        self.assertGreater(dropped, 0)


class ReadingValueTests(unittest.TestCase):
    def test_values_stay_in_their_ranges(self):
        for snapshot in run_snapshots(7, 3, 200):
            readings = snapshot["readings"]
            for sensor, (low, high) in FLOAT_RANGES.items():
                self.assertGreaterEqual(readings[sensor], low)
                self.assertLessEqual(readings[sensor], high)
            self.assertIn(readings["aqi"], (1, 2, 3))
            self.assertIn(readings["vibration_trip"], (0, 1))

    def test_float_values_have_at_most_two_decimals(self):
        for snapshot in run_snapshots(7, 2, 50):
            for sensor in FLOAT_RANGES:
                value = snapshot["readings"][sensor]
                self.assertEqual(value, round(value, 2))

    def test_snapshots_are_json_serialisable(self):
        # The manifest and MQTT payloads are JSON, so this must never fail.
        for snapshot in run_snapshots(42, 2, 5):
            json.dumps(snapshot)


class FakeClock:
    # Stands in for time.perf_counter and time.sleep. Time only moves when
    # something sleeps or a fake send "takes" time, so tests run instantly.
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeSender:
    # Records when each snapshot was planned and when it was actually handed
    # over, and can pretend each send takes a while.
    def __init__(self, clock, seconds_per_send = 0.0):
        self.clock = clock
        self.seconds_per_send = seconds_per_send
        self.sends = []

    def send_snapshot(self, snapshot, planned, records):
        self.sends.append({
            "node_id": snapshot["node_id"],
            "sample_id": snapshot["sample_id"],
            "planned": planned,
            "handed_over": self.clock.now,
        })
        self.clock.now += self.seconds_per_send


def run_fake_schedule(node_count, rounds, seconds_per_send):
    clock = FakeClock()
    sender = FakeSender(clock, seconds_per_send)
    nodes = [make_node(42, number) for number in range(1, node_count + 1)]
    start = run_schedule(nodes, rounds, 0.0, sender, [], clock = clock.clock, sleep = clock.sleep)
    return start, clock, sender


class OpenLoopScheduleTests(unittest.TestCase):
    def test_rounds_are_planned_exactly_one_second_apart(self):
        start, _, sender = run_fake_schedule(2, 5, seconds_per_send = 0.01)
        planned = sorted({send["planned"] - start for send in sender.sends})
        self.assertEqual(planned, [0.0, 1.0, 2.0, 3.0, 4.0])

    def test_every_node_sends_once_per_round(self):
        _, _, sender = run_fake_schedule(3, 4, seconds_per_send = 0.0)
        self.assertEqual(len(sender.sends), 12)
        for node_id in ("node_1", "node_2", "node_3"):
            samples = [s["sample_id"] for s in sender.sends if s["node_id"] == node_id]
            self.assertEqual(samples, [0, 1, 2, 3])

    def test_fast_sends_sleep_until_the_next_round_is_due(self):
        _, clock, sender = run_fake_schedule(1, 4, seconds_per_send = 0.25)
        # Each round takes 0.25s, so it sleeps the remaining 0.75s, not 1s.
        self.assertEqual(clock.sleeps, [0.75, 0.75, 0.75])
        for send in sender.sends:
            self.assertEqual(send["handed_over"], send["planned"])

    def test_schedule_does_not_drift(self):
        # Closed-loop "work then sleep(1)" would drift by 0.3s every round.
        start, _, sender = run_fake_schedule(1, 100, seconds_per_send = 0.3)
        last = sender.sends[-1]
        self.assertEqual(last["planned"] - start, 99.0)
        self.assertAlmostEqual(last["handed_over"], last["planned"], places = 9)

    def test_slow_sends_never_push_the_schedule_back(self):
        # Every send takes 2.5s, much longer than a round. Open-loop keeps the
        # planned times on the 1-second grid and stops sleeping; the lateness
        # shows up as handed_over - planned growing, instead of being hidden.
        start, clock, sender = run_fake_schedule(1, 4, seconds_per_send = 2.5)
        self.assertEqual([s["planned"] - start for s in sender.sends], [0.0, 1.0, 2.0, 3.0])
        self.assertEqual(clock.sleeps, [])
        lateness = [s["handed_over"] - s["planned"] for s in sender.sends]
        self.assertEqual(lateness, [0.0, 1.5, 3.0, 4.5])


class FakeReasonCode:
    def __init__(self, is_failure = False):
        self.is_failure = is_failure


class FakePublishInfo:
    def __init__(self, mid):
        self.mid = mid
        self.rc = generator.mqtt.MQTT_ERR_SUCCESS


class FakeMqttClient:
    # Replaces paho's client. finish_inside_publish makes the "message done"
    # callback fire before publish() returns, which a fast local broker can do.
    def __init__(self, sender, finish_inside_publish, mids = None):
        self.sender = sender
        self.finish_inside_publish = finish_inside_publish
        self.mids = list(mids) if mids else None
        self.next_mid = 1
        self.published = []

    def publish(self, topic, payload, qos = 0):
        if self.mids is not None:
            mid = self.mids.pop(0)
        else:
            mid = self.next_mid
            self.next_mid += 1
        self.published.append((topic, json.loads(payload), mid))
        if self.finish_inside_publish:
            self.sender._on_publish(None, None, mid, FakeReasonCode(), None)
        return FakePublishInfo(mid)


def sender_with_fake_client(finish_inside_publish, mids = None):
    sender = MqttSender("localhost", 1883, qos = 0)
    sender.client = FakeMqttClient(sender, finish_inside_publish, mids)
    return sender


class MqttSenderTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = make_snapshot(make_node(42, 1), 0.0)

    def test_one_message_per_reading_in_the_v1_shape(self):
        sender = sender_with_fake_client(finish_inside_publish = False)
        sender.send_snapshot(self.snapshot, planned = 0.0, records = [])
        published = sender.client.published
        self.assertEqual(len(published), len(SENSOR_NAMES))
        topic, payload, _ = published[0]
        self.assertEqual(topic, "echotwin/sensors/node_1")
        self.assertEqual(
            sorted(payload),
            ["boot_id", "node_id", "sample_id", "sensor", "timestamp", "value"],
        )
        self.assertTrue(payload["timestamp"].endswith("+00:00"))

    def test_finish_after_publish_returns_is_recorded(self):
        sender = sender_with_fake_client(finish_inside_publish = False)
        records = []
        sender.send_snapshot(self.snapshot, planned = 0.0, records = records)
        self.assertTrue(all(r["status"] == "pending" for r in records))
        for record in records:
            sender._on_publish(None, None, record["mid"], FakeReasonCode(), None)
        self.assertTrue(all(r["status"] == "done" for r in records))
        self.assertTrue(all(r["finished"] >= r["started"] for r in records))
        self.assertEqual(sender.pending, {})

    def test_finish_before_publish_returns_is_not_lost(self):
        sender = sender_with_fake_client(finish_inside_publish = True)
        records = []
        sender.send_snapshot(self.snapshot, planned = 0.0, records = records)
        self.assertTrue(all(r["status"] == "done" for r in records))
        self.assertEqual(sender.pending, {})
        self.assertEqual(sender.early_finishes, {})

    def test_failed_publish_is_marked_failed(self):
        sender = sender_with_fake_client(finish_inside_publish = False)
        records = []
        sender.send_snapshot(self.snapshot, planned = 0.0, records = records)
        sender._on_publish(None, None, records[0]["mid"], FakeReasonCode(is_failure = True), None)
        self.assertEqual(records[0]["status"], "failed")

    def test_unfinished_messages_time_out(self):
        sender = sender_with_fake_client(finish_inside_publish = False)
        records = []
        sender.send_snapshot(self.snapshot, planned = 0.0, records = records)
        sender.wait_for_all(timeout = 0.0)
        self.assertTrue(all(r["status"] == "timeout" for r in records))

    def test_reused_message_id_marks_the_old_message_lost(self):
        # paho wraps message ids after 65535; give two messages the same id.
        sender = sender_with_fake_client(finish_inside_publish = False, mids = [7] * len(SENSOR_NAMES))
        records = []
        sender.send_snapshot(self.snapshot, planned = 0.0, records = records)
        self.assertTrue(all(r["status"] == "lost (message id reused)" for r in records[:-1]))
        self.assertEqual(records[-1]["status"], "pending")


class TimingsFileTests(unittest.TestCase):
    def test_small_times_are_written_without_scientific_notation(self):
        import tempfile
        record = {
            "node_id": "node_1", "boot_id": "049615bf", "sample_id": 0,
            "sensor": "temperature", "mid": 1, "status": "done",
            "planned": 100.0, "started": 100.000078, "finished": 100.000375,
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "timings.csv"
            write_timings(path, [record], start = 100.0)
            row = path.read_text(encoding = "utf-8").splitlines()[1]
        self.assertNotIn("e-", row)
        self.assertEqual(
            row,
            "node_1,049615bf,0,temperature,1,done,0.000000,0.000078,0.000375,0.297,0.375",
        )


def write_fake_manifest(path, seed, node_count, rounds, missing_rate):
    # Runs the real scheduler and manifest writer with a fake clock and a
    # sender that sends nothing, so it's instant.
    clock = FakeClock()
    sender = FakeSender(clock)
    nodes = [make_node(seed, number) for number in range(1, node_count + 1)]
    with open_manifest(path) as manifest:
        run_schedule(
            nodes, rounds, missing_rate, sender, [],
            on_snapshot = lambda snapshot: manifest.writelines(manifest_lines(snapshot)),
            clock = clock.clock, sleep = clock.sleep,
        )
    return path.read_bytes()


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.dir = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def test_line_format_is_exact(self):
        snapshot = {
            "node_id": "node_1", "boot_id": "049615bf", "sample_id": 3, "captured_at": 3,
            "readings": {"temperature": 25.87, "aqi": 2},
        }
        self.assertEqual(manifest_lines(snapshot), [
            '{"node_id":"node_1","boot_id":"049615bf","sample_id":3,"sensor":"temperature","value":25.87,"captured_at":3}\n',
            '{"node_id":"node_1","boot_id":"049615bf","sample_id":3,"sensor":"aqi","value":2,"captured_at":3}\n',
        ])

    def test_same_seed_gives_byte_identical_manifest(self):
        first = write_fake_manifest(self.dir / "a.jsonl", 42, 3, 30, 0.2)
        second = write_fake_manifest(self.dir / "b.jsonl", 42, 3, 30, 0.2)
        self.assertEqual(hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest())

    def test_different_seed_gives_different_manifest(self):
        first = write_fake_manifest(self.dir / "a.jsonl", 42, 3, 30, 0.2)
        second = write_fake_manifest(self.dir / "b.jsonl", 43, 3, 30, 0.2)
        self.assertNotEqual(first, second)

    def test_one_line_per_reading_and_none_for_missing(self):
        data = write_fake_manifest(self.dir / "a.jsonl", 42, 2, 10, 0.0)
        self.assertEqual(len(data.splitlines()), 2 * 10 * len(SENSOR_NAMES))
        empty = write_fake_manifest(self.dir / "b.jsonl", 42, 2, 10, 1.0)
        self.assertEqual(empty, b"")

    def test_uses_unix_newlines_on_every_platform(self):
        data = write_fake_manifest(self.dir / "a.jsonl", 42, 1, 3, 0.0)
        self.assertNotIn(b"\r\n", data)


class RunFolderTests(unittest.TestCase):
    def test_runs_in_the_same_second_get_separate_folders(self):
        args = {"seed": 42, "target": "mqtt", "nodes": 3}
        started_at = datetime(2026, 12, 24, 10, 15, 3, tzinfo = timezone.utc)
        with tempfile.TemporaryDirectory() as folder:
            first = make_run_dir(Path(folder), started_at, args)
            second = make_run_dir(Path(folder), started_at, args)
        self.assertEqual(first.name, "20261224T101503Z_seed42_mqtt_n3")
        self.assertEqual(second.name, "20261224T101503Z_seed42_mqtt_n3-2")


def run_main_quietly(argv):
    with redirect_stdout(StringIO()):
        return main(argv)


class MainRunTests(unittest.TestCase):
    # Full runs through main(), using the HTTP stub target so no broker is
    # needed. --limit 1 means a single round, so there's no sleeping.
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.out_dir = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def run_once(self, seed = 42):
        return run_main_quietly([
            "--nodes", "4", "--limit", "1", "--seed", str(seed),
            "--missing-rate", "0.25", "--target", "http", "--out-dir", str(self.out_dir),
        ])

    def test_run_writes_all_three_files_into_its_own_folder(self):
        run_dir = self.run_once()
        self.assertEqual(run_dir.parent, self.out_dir)
        self.assertEqual(
            sorted(path.name for path in run_dir.iterdir()),
            ["manifest.jsonl", "run.json", "timings.csv"],
        )

    def test_run_json_records_the_run(self):
        run_dir = self.run_once()
        metadata = json.loads((run_dir / "run.json").read_text(encoding = "utf-8"))
        manifest = run_dir / "manifest.jsonl"
        self.assertTrue(metadata["completed"])
        self.assertEqual(metadata["arguments"]["seed"], 42)
        self.assertEqual(metadata["arguments"]["out_dir"], str(self.out_dir))
        self.assertEqual(metadata["manifest"]["sha256"], hashlib.sha256(manifest.read_bytes()).hexdigest())
        self.assertEqual(metadata["manifest"]["readings"], len(manifest.read_bytes().splitlines()))
        self.assertEqual(metadata["target"]["target"], "http")
        self.assertEqual(metadata["network"]["kind"], "local (same machine)")
        for key in ("git", "machine", "docker", "seeds", "generator", "results", "started_at_utc", "ended_at_utc"):
            self.assertIn(key, metadata)

    def test_two_runs_with_the_same_seed_have_identical_manifests(self):
        first = self.run_once(seed = 42)
        second = self.run_once(seed = 42)
        self.assertNotEqual(first, second)
        self.assertEqual(
            (first / "manifest.jsonl").read_bytes(),
            (second / "manifest.jsonl").read_bytes(),
        )

    def test_timings_has_one_row_per_manifest_line(self):
        run_dir = self.run_once()
        manifest_rows = len((run_dir / "manifest.jsonl").read_bytes().splitlines())
        timing_rows = len((run_dir / "timings.csv").read_text(encoding = "utf-8").splitlines()) - 1
        self.assertEqual(manifest_rows, timing_rows)


class NetworkClassificationTests(unittest.TestCase):
    def test_classifies_addresses(self):
        self.assertEqual(classify_network("127.0.0.1")["kind"], "local (same machine)")
        self.assertEqual(classify_network("100.101.102.103")["kind"], "tailnet")
        self.assertEqual(classify_network("192.168.1.20")["kind"], "lan")
        self.assertEqual(classify_network("8.8.8.8")["kind"], "other")


class LoadtestNodeMappingTests(unittest.TestCase):
    # config is read once at import, so each case imports it in a fresh
    # process with LOADTEST_NODE_COUNT set explicitly.
    def node_mapping(self, count):
        python_path = os.pathsep.join(
            part for part in (str(APP_ROOT), os.environ.get("PYTHONPATH")) if part
        )
        env = dict(os.environ, PYTHONPATH = python_path, LOADTEST_NODE_COUNT = count)
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run(
                [sys.executable, "-c", "import json; from app import config; print(json.dumps(config.NODE_ID_TO_ROOM_ID))"],
                capture_output = True, text = True, env = env, cwd = folder, check = True,
            )
        return json.loads(result.stdout)

    def test_off_by_default_keeps_only_the_real_node(self):
        self.assertEqual(self.node_mapping("0"), {"node_1": "corridor_a"})

    def test_extra_nodes_get_their_own_rooms(self):
        self.assertEqual(self.node_mapping("3"), {
            "node_1": "corridor_a",
            "node_2": "loadtest_node_2",
            "node_3": "loadtest_node_3",
        })


if __name__ == "__main__":
    unittest.main()
