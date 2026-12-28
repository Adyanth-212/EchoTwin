# EchoTwin telemetry v2

Contract for [#19](https://github.com/Adyanth-212/EchoTwin/issues/19), pending relay review.
The [proposal](../docs/telemetry-platform-proposal.pdf) covers the transport,
storage and replay rules on pages 3–6. Proposed defaults for review are
`ECHOTWIN_TELEMETRY_V2=0`, one node per batch, 100 snapshots, 65,536 bytes
and the receipt and archive policies below. Set the flag to `1` to enable both
HTTP routes. When disabled, both routes return HTTP 404.

## One snapshot per sample

Send UTF-8 JSON to `POST /v2/telemetry/batch` with `Content-Type: application/json`
and a device credential. The relay persists the snapshot before sending.

```json
{
  "schema_version": "2.0",
  "snapshots": [
    {
      "node_id": "node_1",
      "boot_id": "550e8400-e29b-41d4-a716-446655440000",
      "sample_id": 42,
      "device_uptime_ms": 42170,
      "captured_at": "2026-12-01T10:00:00.000Z",
      "mode": "live",
      "readings": {"temperature": 30.3, "humidity": 60.2, "vibration_magnitude": 0.0367}
    }
  ]
}
```

- The credential authorizes the node and its room. The server resolves the
  room. All snapshots in one batch must use the same node.
- Firmware generates a fresh UUID per boot. Use lowercase hyphenated UUID
  text and keep it stable across serial reconnects. Increment `sample_id`
  once per snapshot within the boot. Both counters are nonnegative integers
  through 9,007,199,254,740,991. Uptime is elapsed device milliseconds.
- The host assigns `captured_at` once at capture, in UTC with exactly three
  fractional digits and a trailing `Z`. The API records `received_at` and
  the writer records `ingested_at`. The hypertable uses capture time.
- Use up to eight keys from the [v1 sensor and unit table](mqtt_and_ws.md#1-mqtt-message-esp32---backend).
  Values are finite numbers in those fixed units. Use integer values 1–5 for
  `aqi` and 0 or 1 for `vibration_trip`. A missing reading may be
  absent or null. Zero is a measurement. An empty object still records a
  sample for sequence tracking. A snapshot maps to one row per numeric value.
- Preserve all fields on retry, including mode. The [load generator](../backend/app/generator.py)
  uses a short boot token and relative seconds internally.
  Its HTTP adapter needs a stable UUID per simulated boot, a recorded UTC
  run origin plus elapsed seconds for capture time, elapsed milliseconds
  for uptime and an explicit mode. Persist the mapping across retries.

## Admission and retries

Validate the full request before one atomic Redis stream append. Reject
duplicate JSON keys, non-finite values, unknown fields and invalid dates.
Enforce the byte limit on the UTF-8 body before parsing. Check node
authorization and freshness for every item. The [batch schema](telemetry_v2.schema.json)
covers structure. Enable format validation for dates and UUIDs.

At admission, live readings may be up to 300 seconds old or 60 seconds
ahead by default. Authorized replay permits historical imports up to seven
days old with the same future tolerance. Reject older identities explicitly
using capture age. Keep registry identities for at least the replay horizon.
Queue delay after admission does not trigger a second freshness check.
Historical imports preserve event time and must never replace newer status.

| Response | Relay action |
|---|---|
| 202 | Persist the receipt. Redis buffered the entire batch. Wait for storage confirmation. |
| 400 | Invalid JSON, schema, timestamps or mixed nodes. Surface the error and hold the batch. |
| 401 | Missing, invalid or revoked credential. Refresh credentials before retrying. |
| 403 | Node, room or replay permission denied. Resolve authorization first. |
| 413 | Body or snapshot count exceeds the limit. Split into smaller batches preserving each snapshot. If one snapshot exceeds the limit, hold it for inspection. |
| 415 | Unsupported content type. Use JSON. |
| 429 | Node quota reached. Respect `Retry-After` in seconds. |
| 503 | Global saturation or Redis unavailable. Respect `Retry-After` in seconds. |

Check body size before decoding and snapshot count before validating individual
items. Return `{"error":"replay_expired"}` with HTTP 400 when capture age
exceeds seven days, including retries. Use `{"error":"live_stale"}` for
live samples outside the five-minute window but within seven days.

For timeouts or lost responses, retry the identical batch with capped
exponential backoff and jitter. Each successful append may issue a new
receipt. The writer handles duplicate snapshots. An expired live retry
requires explicit operator handling. Changing mode changes the payload.

## Receipt lookup

The [receipt schema](telemetry_v2.schema.json) defines the `accepted` and
`receipt_status` response shapes under `$defs`. An accepted batch returns
HTTP 202 with an opaque ID, for example
`{"receipt_id":"r_01"}`. Poll `GET /v2/telemetry/receipts/{receipt_id}`
with the same node authorization. HTTP 200 returns one entry per submitted
position, in order, including repeated identities.

```json
{
  "receipt_id": "r_01",
  "snapshots": [
    {"node_id":"node_1","boot_id":"550e8400-e29b-41d4-a716-446655440000","sample_id":42,"status":"committed"}
  ]
}
```

- `buffered` means accepted and awaiting a final result.
- `committed` means the transaction committed or an identical snapshot was already stored.
- `quarantined` means the writer durably recorded a conflict or permanent failure.
- `unknown` means the outcome cannot be confirmed. A missing or expired
  receipt returns HTTP 404. A temporary lookup failure returns HTTP 503
  with `Retry-After`. In either case retain all unresolved items.

Only committed or quarantined entries permit spool cleanup. Check the
receipt ID, count and ordered identities against the submitted batch before
acting. A mismatch leaves the batch unresolved. Keep acknowledged records
until #27 provides lookup.

For #21, the proposed fallback is to archive unresolved records after seven
days from capture, retaining their payloads and receipts for inspection.
Use a configurable 256 MiB archive cap per relay. If the next record would
exceed the cap, keep it in the spool, report capacity exhaustion and pause
new admissions when the spool fills. Count any deliberate loss. Archive
transfer requires a durable write before removing the active copy.

## Snapshot identity and canonical hash

The identity is `(node_id, boot_id, sample_id)`. For #28, remove null
entries from a copy of `readings` and retain all seven snapshot fields.
Serialize the snapshot alone using [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785.html).
Sort keys recursively by UTF-16 code units and use ECMAScript binary64
number formatting. For example, `60.0` becomes `60`, negative zero becomes
`0` and `0.0000001` becomes `1e-7`. Hash the exact UTF-8 bytes without
a trailing newline using SHA-256 and store lowercase hexadecimal.
The [vectors](fixtures/canonical-hashes.json) include the canonical text
and digest for each case.

After checking expiry, register a new identity once. An existing identity
with the same hash is a duplicate and produces no extra rows or jobs.
A different hash, including changed time, mode, uptime or readings,
requires quarantine with the original stored snapshot preserved. Commit
the result before acknowledging the stream entry.

## Legacy v1

The [v1 contract](mqtt_and_ws.md) still governs the MQTT topic
`echotwin/sensors/<node_id>`, four required fields and dashboard messages.
The [legacy schema](mqtt_v1.schema.json) also accepts the optional
`sample_id` and `boot_id` sent by the load generator. These fields support
benchmark comparisons. The existing v1 parser preserves the raw payload.
For #60, wrap the four required fields in a separate internal envelope with
`kind: legacy_v1`, `received_at` and `source: mqtt`. Preserve optional
metadata in the raw payload. Route it through shared admission
to the legacy stream and storage path. Old captures without boot identity
stay legacy. Never invent IDs or run v2 identity validation on v1 traffic.
Legacy traffic has no deduplication or sequence-gap guarantees.

## Check the contract

From the repository root in a Python virtual environment, run

```shell
python -m pip install -r schemas/requirements-test.txt
python -m unittest discover -s schemas -p test_contract.py
```

The tests validate [payload fixtures](fixtures/telemetry.json),
[invalid wire inputs](fixtures/invalid-wire.json), [receipts](fixtures/receipts.json), size limits and hash
vectors offline. The example dates illustrate syntax. Use current UTC
capture times when testing live admission.
