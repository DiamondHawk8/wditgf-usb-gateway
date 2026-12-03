"""Validate advancing STM32 HEAD readings from USB serial."""
from dataclasses import dataclass, replace
import time
import uuid

from capture_calibration import LineFramer
from monitor_heading import parse_head
from relative_heading import RelativeFrame, matching_relative, parse_relative

UINT32 = 2**32
SILENCE_SECONDS = 3.0
MAX_LAG_SECONDS = 0.75
KNOWN_STATUSES = {
    'ok', 'tilt_required', 'motion', 'field_out_of_range', 'forward_vertical',
    'weak_horizontal_field', 'bad_input', 'uncalibrated',
}


@dataclass(frozen=True)
class Reading:
    board_seq: int
    heading: float | None
    status: str
    diagnostic: str
    mode: str
    calibration: str
    received_mono: float
    estimated_delay: float
    relative: RelativeFrame | None = None
    reference_id: str | None = None


class SourceTracker:
    """Reject replay, reset and delayed source time; qualify after each reset.

    MCU ticks are relative time, never UTC. After flushing the transport, anchor
    the first row to host monotonic time, then require another advancing row at
    a plausible cadence. Positive accumulated host/source skew is carried as
    estimated transport delay, rather than giving delayed data a new timestamp.
    This bounds detected backlog; a device without a clock/handshake cannot prove
    absence of a constant hidden transport delay on initial connection.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.previous = None
        self.anchor_host = None
        self.elapsed = 0.0
        self.last_accepted = None

    def accept(self, row, now):
        counters, angles, diagnostic, calibration, mode = row
        if diagnostic not in KNOWN_STATUSES:
            self.reset()
            return None, 'unknown firmware status'
        if self.previous is None:
            self.previous = counters
            self.anchor_host = now
            return None, None
        steps = [(new - old) % UINT32 for new, old in zip(counters, self.previous)]
        if steps[0] == 0:
            if counters != self.previous:
                self.reset()
                return None, 'sequence repeated with different source times'
            return None, None  # Duplicates never extend freshness.
        if any(step == 0 or step >= UINT32 // 2 for step in steps):
            self.reset()
            return None, 'source counters restarted or stopped advancing'
        self.elapsed += steps[2] / 1000.0
        self.previous = counters
        skew = (now - self.anchor_host) - self.elapsed
        if abs(skew) >= MAX_LAG_SECONDS:
            self.reset()
            return None, 'source timing/backlog discontinuity'
        # Reject instant bursts during startup; keep waiting for real-time rows.
        if now - self.anchor_host < 0.15:
            return None, None
        self.last_accepted = now
        status = ('ok' if diagnostic == 'ok' else
                  'uncalibrated' if diagnostic == 'uncalibrated' else 'sensor_error')
        return Reading(counters[0], angles[0] if status == 'ok' else None,
                       status, diagnostic, mode, calibration, now, max(0.0, skew)), None


class SerialSource:
    """Single owner of COM6. Reopen on USB loss, flush on long host pauses/bursts."""

    def __init__(self, port_name, serial_factory, clock=time.monotonic):
        self.port_name = port_name
        self.serial_factory = serial_factory
        self.clock = clock
        self.port = None
        self.framer = LineFramer()
        self.tracker = SourceTracker()
        self.next_open = 0.0
        self.last_poll = None
        self.last_progress = self.clock()
        self.last_notice = None
        self.relative_pending = None
        self.reference_epoch = str(uuid.uuid4())

    def _clear_relative(self):
        self.relative_pending = None
        self.reference_epoch = str(uuid.uuid4())

    def _notice(self, text):
        if text == self.last_notice:
            return None
        self.last_notice = text
        return text

    def _flush(self, now):
        self.port.reset_input_buffer()
        self.framer = LineFramer()  # Discard the first possibly partial line.
        self.tracker.reset()
        self._clear_relative()
        self.last_progress = now

    def close(self):
        port = self.port
        self.port = None
        if port is not None:
            try:
                port.close()
            except OSError:
                # Windows may already have invalidated the handle on USB removal.
                pass

    def poll(self):
        """Return (Reading or None, fault/transition text or None)."""
        now = self.clock()
        try:
            if self.port is None:
                if now < self.next_open:
                    return None, None
                self.next_open = now + 1.0
                self.port = self.serial_factory(self.port_name, 115200, timeout=0.05,
                                               xonxoff=False, rtscts=False, dsrdtr=False)
                self._flush(now)
                self.last_poll = now
                return None, self._notice('USB opened; waiting for fresh advancing HEAD rows')
            if self.last_poll is not None and now - self.last_poll >= MAX_LAG_SECONDS:
                self._flush(now)
                self.last_poll = now
                return None, self._notice('host pause; discarded serial backlog')
            waiting = self.port.in_waiting
            if waiting > 4096:
                self._flush(now)
                self.last_poll = now
                return None, self._notice('serial backlog exceeded buffer limit')
            chunk = self.port.read(max(1, waiting))
            now = self.clock()
            self.last_poll = now
            old_oversized = self.framer.oversized
            lines = self.framer.feed(chunk)
            # Never stamp an entire queued burst as measurements taken now.
            if (sum(line.startswith(b'HEAD,') for line in lines) > 1 or
                    self.framer.oversized != old_oversized):
                self._flush(now)
                return None, self._notice('batched/oversized serial data discarded')
            reading = None
            fault = None
            for line in lines:
                if (line.startswith((b'BOOT,', b'ERROR,')) or
                        (line.startswith(b'INFO,') and b'init=FAIL' in line)):
                    self.tracker.reset()
                    self._clear_relative()
                    reading = None
                    fault = 'board reset/error: ' + line.decode('ascii', errors='replace')
                elif line.startswith(b'REL,'):
                    self.relative_pending = parse_relative(line)
                elif line.startswith(b'HEAD,'):
                    row = parse_head(line)
                    relative = self.relative_pending
                    self.relative_pending = None  # A companion is used at most once.
                    if row is None:
                        self.tracker.reset()
                        self._clear_relative()
                        reading, fault = None, 'malformed HEAD row'
                    else:
                        reading, problem = self.tracker.accept(row, now)
                        if reading is not None:
                            relative = matching_relative(relative, row)
                            identity = (f'{self.reference_epoch}:{relative.revision}'
                                        if relative is not None and relative.revision else None)
                            reading = replace(reading, relative=relative, reference_id=identity)
                        if problem:
                            fault = problem
                            self._flush(now)
            if fault:
                return None, self._notice(fault)
            if reading is not None:
                self.last_progress = now
                self.last_notice = None
                return reading, None
            if now - self.last_progress >= SILENCE_SECONDS:
                self._flush(now)
                return None, self._notice('no fresh advancing HEAD data for 3 seconds')
            return None, None
        except OSError as exc:
            self.close()
            self.tracker.reset()
            self._clear_relative()
            self.last_poll = None
            self.next_open = self.clock() + 1.0
            return None, self._notice(f'USB unavailable ({self.port_name}): {exc}')
