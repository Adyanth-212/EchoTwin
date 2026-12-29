"""Reconcile E0 traces and emit one CSV row per trial. Standard library only."""
import argparse
import csv
import gzip
import json
import math
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


def read(folder, name):
    with gzip.open(folder / (name + ".jsonl.gz"), "rt", encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


def key(row):
    stamp = datetime.fromisoformat(row["timestamp"])
    if stamp.tzinfo is None:
        raise ValueError("Naive wire timestamp")
    return row["node_id"], row["sensor"], stamp.astimezone(timezone.utc)


def percentiles(values):
    ordered = sorted(values)
    return [round(1000 * ordered[math.ceil(q * len(ordered) / 100) - 1], 3)
            if ordered else None for q in (50, 95, 99)]


def offers(manifest, publisher):
    by_wire = {}
    samples = set()
    for expected, record in zip(manifest, publisher, strict=True):
        wire = record["wire"]
        identity = tuple(expected[k] for k in ("node_id", "boot_id", "sample_id", "sensor"))
        if identity in samples or key(wire) in by_wire:
            raise ValueError(f"Ambiguous generated identity {identity}")
        samples.add(identity)
        if any(expected[k] != wire.get(k) for k in expected if k != "captured_at"):
            raise ValueError(f"Manifest mismatch {identity}")
        by_wire[key(wire)] = record
    return by_wire


def analyze(folder):
    run = json.loads((folder / "run.json").read_text())
    args = run["arguments"]
    start = run["start"] + args["warmup"]
    end = start + args["seconds"]
    sent = offers(read(folder, "manifest"), read(folder, "publisher"))
    if len(sent) != args["nodes"] * (args["seconds"] + args["warmup"]) * 8:
        raise ValueError("Incomplete manifest")
    # macOS perf_counter may pause during sleep. Use UTC only to flag bad runs.
    first = next(iter(sent.values()))
    origin = key(first["wire"])[2]
    drift = max(abs((k[2] - origin).total_seconds() - (r["started"] - first["started"]))
                for k, r in sent.items())
    if drift > 1:
        raise ValueError(f"Clock discontinuity in {folder.name}: {drift:.3f} seconds")
    cohort = {k: r for k, r in sent.items() if start <= r["planned"] < end}
    if len(cohort) != args["nodes"] * args["seconds"] * 8:
        raise ValueError("Unexpected schedule")
    delivered, committed, stored = Counter(), Counter(), Counter()
    latency, scheduled, fusion = [], [], []
    received_in_window = committed_in_window = 0
    for event in read(folder, "listener"):
        k = key(event["payload"])
        if sent[k]["wire"] != event["payload"]:
            raise ValueError(f"Unexpected payload {k}")
        if k not in cohort:
            continue
        received = event["received"]
        if not cohort[k]["started"] <= received <= event["returned"]:
            raise ValueError(f"Invalid receive time {k}")
        delivered[k] += 1
        received_in_window += start <= received < end
        commit = event["committed"]
        if commit is None:
            continue
        if not received <= commit <= event["returned"]:
            raise ValueError(f"Invalid commit time {k}")
        committed[k] += 1
        committed_in_window += start <= commit < end
        if committed[k] == 1:
            latency.append(commit - cohort[k]["started"])
            scheduled.append(commit - cohort[k]["planned"])
            fusion.append(event["returned"] - commit)

    for row in read(folder, "stored"):
        k = key(dict(row, timestamp=row["time"]))
        if row["raw_data"] != sent[k]["wire"] or row["value"] != sent[k]["wire"]["value"]:
            raise ValueError(f"Stored value or raw payload mismatch {k}")
        if k in cohort:
            stored[k] += 1
    if committed != stored:
        raise ValueError("Commit probes disagree with SQL readback")

    missing = cohort.keys() - stored.keys()
    pubacks = {k for k, r in cohort.items() if r["status"] == "done"}
    samples = [r for r in cohort.values() if "visible" in r]
    seen = [r["visible"] - r["started"] for r in samples if r["visible"] is not None]
    result = dict(
        trial=folder.name, seconds=args["seconds"], requested=len(cohort),
        offered=sum(start <= r["started"] < end for r in cohort.values()),
        pubacks=len(pubacks), delivered=received_in_window, committed=committed_in_window,
        final_delivered=delivered.total(), rejected=delivered.total() - committed.total(),
        final_rows=stored.total(), duplicates=stored.total() - len(stored),
        missing=len(missing), acked_missing=len(missing & pubacks),
        clock_drift_ms=round(1000 * drift, 3),
        visibility_samples=len(samples), visible=len(seen),
    )
    for name, values in (("commit", latency), ("scheduled", scheduled),
                         ("post_commit", fusion), ("visible", seen)):
        for q, value in zip((50, 95, 99), percentiles(values)):
            result[f"{name}_p{q}_ms"] = value
    for stage in ("offered", "delivered", "committed"):
        result[stage + "_rps"] = round(result[stage] / args["seconds"], 3)

    result.update(offline_s=None, offline_offers=0, offline_missing=0, transition_missing=0)
    if run["interruptions"]:
        gap, = run["interruptions"]
        def during(begin):
            return {k for k, r in cohort.items() if gap[begin] <= r["started"] < gap["subscribed"]}
        offline = during("stopped")
        result.update(offline_s=round(gap["subscribed"] - gap["stopped"], 3),
                      offline_offers=len(offline), offline_missing=len(offline & missing),
                      transition_missing=len((during("requested") - offline) & missing))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    folders = sorted(args.directory.glob("e0_*"))
    if not folders:
        parser.error("no E0 trials found")
    for index, folder in enumerate(folders):
        result = analyze(folder)
        if not index:
            writer = csv.DictWriter(sys.stdout, fieldnames=result, lineterminator="\n")
            writer.writeheader()
        writer.writerow(result)


if __name__ == "__main__":
    main()
