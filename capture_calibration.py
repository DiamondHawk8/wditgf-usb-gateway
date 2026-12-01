#!/usr/bin/env python3
"""Record raw STM32 heading-prototype data for later magnetic calibration.

Requires Python 3.10+ and pyserial==3.5. Uses the existing raw_sensor_test_v1
firmware; no firmware change or board reset is required. Close miniterm first.

Example:
  python capture_calibration.py --port COM6 --seconds 180 --out mag_sweep.csv

Slowly turn and tumble the board through many orientations in one location.
This collects data only: it does not calculate calibration or heading, publish
MQTT, or certify accuracy. Keep the raw sensor axes unchanged in the CSV.
host_elapsed_s is host monotonic elapsed time, NOT a UTC measurement timestamp.

Verified prototype: STM32L476G Discovery MB1184 C-02, LSM303C IDs 0x41/0x3D,
ST BSP 2.0.7. Six-pose observations give acceleration directions:
forward toward CN1 = +ay; right toward joystick edge = -ax; LCD-side up = +az.
Magnetic-axis alignment still requires validation with calibrated measurements.
USB behavior and power are not evidence about the final wearable's BLE/battery.
"""

import argparse
import csv
import math
from pathlib import Path
import sys
import time

UINT32_MASK = (1 << 32) - 1
HALF_RANGE = 1 << 31
MAX_LINE_BYTES = 512
SILENCE_LIMIT_S = 3.0
COLUMNS = ["host_elapsed_s", "seq", "acc_read_ms", "mag_read_ms",
           "ax", "ay", "az", "mx", "my", "mz"]


class CaptureError(Exception):
    """A capture cannot safely continue in this device session."""


class LineFramer:
    """Keep split lines across timeouts and discard oversized/initial fragments."""

    def __init__(self, discard_first=True):
        self.buffer = bytearray()
        self.discard = discard_first
        self.oversized = 0

    def feed(self, data):
        lines = []
        for byte in data:
            if byte == 10:
                if not self.discard:
                    lines.append(bytes(self.buffer).rstrip(b"\r"))
                self.buffer.clear()
                self.discard = False
            elif not self.discard:
                self.buffer.append(byte)
                if len(self.buffer) > MAX_LINE_BYTES:
                    self.buffer.clear()
                    self.discard = True
                    self.oversized += 1
        return lines


def parse_raw(line):
    """Return nine bounded integers, or None for non-RAW/malformed data."""
    fields = line.split(b",")
    if len(fields) != 10 or fields[0] != b"RAW":
        return None
    try:
        values = tuple(int(field.decode("ascii")) for field in fields[1:])
    except (ValueError, UnicodeDecodeError):
        return None
    if any(not 0 <= value <= UINT32_MASK for value in values[:3]):
        return None
    if any(not -32768 <= value <= 32767 for value in values[3:]):
        return None
    difference = abs(values[1] - values[2])
    if min(difference, (1 << 32) - difference) > 100:
        return None
    return values


class SampleTracker:
    def __init__(self):
        self.previous = None
        self.count = 0
        self.duplicates = 0
        self.sequence_gaps = 0
        self.minimum = None
        self.maximum = None
        self.first_acc_tick = None
        self.acc_elapsed_ms = 0

    def accept(self, sample):
        if self.previous is not None:
            steps = [(new - old) & UINT32_MASK
                     for new, old in zip(sample[:3], self.previous[:3])]
            if steps[0] == 0:
                if sample != self.previous:
                    raise CaptureError("Sequence repeated with changed data; restart the capture.")
                self.duplicates += 1
                return False
            if any(step == 0 or step >= HALF_RANGE for step in steps):
                raise CaptureError("Device sequence/time restarted or stopped advancing; restart the capture.")
            self.sequence_gaps += steps[0] - 1
            self.acc_elapsed_ms += steps[1]
        else:
            self.first_acc_tick = sample[1]
        self.previous = sample
        self.count += 1
        mag = sample[6:9]
        if self.minimum is None:
            self.minimum = list(mag)
            self.maximum = list(mag)
        else:
            self.minimum = [min(a, b) for a, b in zip(self.minimum, mag)]
            self.maximum = [max(a, b) for a, b in zip(self.maximum, mag)]
        return True


def capture(port, output, seconds, clock=time.monotonic, report=print):
    writer = csv.writer(output)
    writer.writerow(COLUMNS)
    output.flush()
    framer = LineFramer()
    tracker = SampleTracker()
    malformed = 0
    start = last_sample = clock()
    next_report = start + 5.0
    report("Recording. Slowly rotate and tumble through ALL orientations for the full duration.")
    report("Keep the board near one location, with cable slack. Do not reset or unplug it.")
    while clock() - start < seconds:
        chunk = port.read(min(max(port.in_waiting, 1), 4096))
        now = clock()
        for line in framer.feed(chunk):
            if line.startswith(b"BOOT,"):
                if tracker.count:
                    raise CaptureError("Board reset during capture. Collected rows were kept; repeat the sweep.")
                report(line.decode("ascii", errors="replace"))
                continue
            if line.startswith(b"ERROR,") or (line.startswith(b"INFO,") and b"init=FAIL" in line):
                raise CaptureError("Firmware reported: " + line.decode("ascii", errors="replace"))
            if line.startswith(b"INFO,"):
                report(line.decode("ascii", errors="replace"))
                continue
            if not line or line.startswith(b"COLUMNS,"):
                continue
            sample = parse_raw(line)
            if sample is None:
                malformed += 1
                continue
            if tracker.accept(sample):
                writer.writerow([f"{now - start:.6f}", *sample])
                output.flush()
                last_sample = now
        if now - last_sample >= SILENCE_LIMIT_S:
            raise CaptureError("No valid new RAW sample for 3 seconds. Check that the firmware is running.")
        if now >= next_report:
            report(f"{max(0, math.ceil(seconds - (now - start))):3d}s left | {tracker.count} samples")
            next_report = now + 5.0
    return tracker, malformed + framer.oversized


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", default="COM6")
    parser.add_argument("--seconds", type=float, default=180.0)
    parser.add_argument("--out", type=Path, default=None,
                        help="CSV filename; existing files are never overwritten")
    args = parser.parse_args(argv)
    if not math.isfinite(args.seconds) or args.seconds <= 0:
        parser.error("--seconds must be finite and greater than zero")
    output_path = (args.out or Path(time.strftime("mag_sweep_%Y%m%d_%H%M%S.csv"))).expanduser().resolve()
    if output_path.exists():
        parser.error(f"File already exists: {output_path}. Choose a new --out filename.")
    try:
        import serial
    except ImportError:
        print('Install pyserial in this environment: python -m pip install pyserial==3.5', file=sys.stderr)
        return 1
    if not hasattr(serial, "Serial"):
        print("The imported 'serial' module is not pyserial. Check for a local serial.py file or wrong package.", file=sys.stderr)
        return 1

    created = False
    try:
        with serial.Serial(args.port, 115200, timeout=0.2,
                           xonxoff=False, rtscts=False, dsrdtr=False) as port:
            with output_path.open("x", newline="", encoding="utf-8") as output:
                created = True
                port.reset_input_buffer()
                tracker, ignored = capture(port, output, args.seconds)
    except (serial.SerialException, OSError, CaptureError, KeyboardInterrupt) as error:
        message = "Stopped by Ctrl+C" if isinstance(error, KeyboardInterrupt) else str(error)
        print(f"Capture did not finish: {message}", file=sys.stderr)
        if created:
            print(f"Partial CSV retained at: {output_path}", file=sys.stderr)
        print("Close other serial terminals, check COM6, then retry with a new filename.", file=sys.stderr)
        return 1

    print(f"Saved {tracker.count} samples: {output_path}")
    print(f"Ignored malformed lines: {ignored}; duplicates: {tracker.duplicates}; sequence gaps: {tracker.sequence_gaps}")
    if tracker.minimum is not None:
        print(f"Raw magnetic minimum [x,y,z]: {tracker.minimum}")
        print(f"Raw magnetic maximum [x,y,z]: {tracker.maximum}")
    if tracker.acc_elapsed_ms:
        print(f"Mean rate from MCU timestamps: {(tracker.count - 1) * 1000 / tracker.acc_elapsed_ms:.2f} rows/s")
    print("Calibration status: UNCALIBRATED. This CSV still needs coverage checks, fitting, and validation.")
    if tracker.count < 300:
        print("Too few samples for the planned sweep; use 180 seconds and check the stream.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
