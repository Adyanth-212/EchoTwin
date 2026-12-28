"""Run the existing bridge with pyserial's TCP transport for this experiment."""

import sys
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "esp32-firmware/tools"))

import serial
import serial_to_mqtt


def open_simulated_serial(port, baudrate, timeout):
    return serial.serial_for_url(port, baudrate=baudrate, timeout=timeout)


def main():
    args = serial_to_mqtt.parse_args([
        "--port", "socket://127.0.0.1:8765",
        "--broker-host", "localhost",
    ] + sys.argv[1:])
    print("[SIMULATION] ESP32 input arrives over a local TCP socket", flush=True)
    print("[SIMULATION] Existing bridge capture and MQTT code will run", flush=True)
    with patch("serial.Serial", open_simulated_serial):
        return serial_to_mqtt.run_bridge(args)


if __name__ == "__main__":
    raise SystemExit(main())
