import gzip
import json
import tempfile
import unittest
from pathlib import Path

from analyze import analyze, key, offers, percentiles


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.expected = [dict(node_id="node_1", sensor=str(i), value=i, sample_id=0,
                              boot_id="abc", captured_at=0) for i in range(8)]
        self.wire = [dict(item, timestamp="2026-01-01T00:00:00+00:00") for item in self.expected]
        self.sent = [dict(wire=w, started=0.1, planned=0, status="done") for w in self.wire]

    def test_nearest_rank(self):
        self.assertEqual(percentiles([]), [None] * 3)
        self.assertEqual(percentiles(range(1, 101)), [50000, 95000, 99000])
        self.assertEqual(percentiles([0.001]), [1, 1, 1])

    def test_timezones_and_sensors(self):
        alternate = dict(self.wire[0], timestamp="2026-01-01T05:30:00+05:30")
        self.assertEqual(key(self.wire[0]), key(alternate))
        self.assertNotEqual(key(self.wire[1]), key(alternate))

    def test_legacy_collision_even_with_distinct_sample_ids(self):
        extra = dict(self.expected[0], sample_id=1)
        record = dict(wire=dict(self.wire[0], sample_id=1))
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            offers(self.expected + [extra], self.sent + [record])

    def test_manifest_drift(self):
        self.sent[0]["wire"]["value"] = -1
        with self.assertRaisesRegex(ValueError, "Manifest"):
            offers(self.expected, self.sent)

    def test_drain_duplicate_rejection_and_loss_are_distinct(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            run = dict(start=0, arguments=dict(warmup=0, seconds=1, nodes=1), interruptions=[])
            (folder / "run.json").write_text(json.dumps(run))

            def write(name, rows):
                with gzip.open(folder / (name + ".jsonl.gz"), "wt") as stream:
                    for row in rows:
                        print(json.dumps(row), file=stream)

            write("manifest", self.expected)
            write("publisher", self.sent)
            events = [dict(payload=w, received=0.2, committed=0.3, returned=0.4)
                      for w in self.wire[:7]]
            events[5].update(committed=None)
            events[6].update(committed=1.1, returned=1.2)
            events.append(events[0])
            write("listener", events)
            rows = [dict(raw_data=e["payload"], time=e["payload"]["timestamp"], **e["payload"])
                    for e in events if e["committed"]]
            write("stored", rows)
            result = analyze(folder)
            self.assertEqual(result["committed"], 6)
            self.assertEqual(result["final_rows"], 7)
            self.assertEqual(result["duplicates"], 1)
            self.assertEqual(result["rejected"], 1)
            self.assertEqual(result["acked_missing"], 2)
            self.sent[0]["started"] += 290
            write("publisher", self.sent)
            with self.assertRaisesRegex(ValueError, "Clock discontinuity"):
                analyze(folder)
            self.sent[0]["started"] = 0.1
            write("publisher", self.sent)
            write("stored", rows[:-1])
            with self.assertRaisesRegex(ValueError, "readback"):
                analyze(folder)
