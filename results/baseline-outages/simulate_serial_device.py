"""Emit fixture-based ESP32 Serial records over a local TCP connection."""

import json
import socket
import time
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "esp32-firmware/tools/tests/fixtures/representative_serial.txt"
PREFIX = "[SERIAL_DATA]"


def main():
    fixture_line = next(
        line for line in FIXTURE.read_text(encoding="utf-8").splitlines()
        if line.startswith(PREFIX)
    )
    template = json.loads(fixture_line[len(PREFIX):])
    started = time.monotonic()
    sample_id = 0
    client = None

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 8765))
        server.listen(1)
        server.settimeout(1)
        print("[SIMULATED DEVICE] Listening on 127.0.0.1:8765", flush=True)
        print("[SIMULATED DEVICE] One structured sample per second; Ctrl+C stops it", flush=True)
        try:
            while True:
                tick_started = time.monotonic()
                if client is None:
                    try:
                        client, _ = server.accept()
                        client.settimeout(1)
                        print("[SIMULATED DEVICE] Bridge connected", flush=True)
                    except socket.timeout:
                        pass

                record = dict(template)
                record["sample_id"] = sample_id
                record["device_uptime_ms"] = int((time.monotonic() - started) * 1000)
                record["aht21_temperature_c"] = 24.0 + (sample_id % 10) / 10
                payload = (PREFIX + json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
                delivered = False
                if client is not None:
                    try:
                        client.sendall(payload)
                        delivered = True
                    except OSError:
                        client.close()
                        client = None
                        print("[SIMULATED DEVICE] Bridge disconnected", flush=True)

                print("[SIMULATED DEVICE] sample=" + str(sample_id) + " socket_write=" + str(delivered), flush=True)
                sample_id += 1
                time.sleep(max(0, 1 - (time.monotonic() - tick_started)))
        except KeyboardInterrupt:
            print("\n[SIMULATED DEVICE] Stopped", flush=True)
        finally:
            if client is not None:
                client.close()


if __name__ == "__main__":
    main()
