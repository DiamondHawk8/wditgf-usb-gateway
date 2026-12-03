"""Versioned, per-sample companion to the unchanged magnetic HEAD record."""
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class RelativeFrame:
    counters: tuple[int, int, int]
    revision: int
    state: str
    reference: float | None
    heading: float | None


def parse_relative(line):
    try:
        fields = line.decode('ascii').split(',')
        if len(fields) != 9 or fields[:2] != ['REL', '1']:
            return None
        seq, acc, mag, revision = (int(value) for value in fields[2:6])
        if any(not 0 <= n < 2**32 for n in (seq, acc, mag, revision)):
            return None
        state = fields[6]
        if state not in ('unreferenced', 'pending', 'ready', 'retry'):
            return None
        angles = [None if text == 'null' else float(text) for text in fields[7:]]
        if any(a is not None and (not math.isfinite(a) or not 0 <= a < 360) for a in angles):
            return None
        reference, heading = angles
        if (revision == 0) != (reference is None):
            return None
        if revision == 0 and (heading is not None or state == 'ready'):
            return None
        if state == 'unreferenced' and revision != 0:
            return None
        return RelativeFrame((seq, acc, mag), revision, state, reference, heading)
    except (ValueError, UnicodeError):
        return None


def matching_relative(frame, row):
    """Never attach a previous sample's reference or accept inconsistent angles."""
    if frame is None or frame.counters != row[0]:
        return None
    magnetic = row[1][0]
    usable = row[2] == 'ok' and magnetic is not None
    if not usable or frame.reference is None:
        return frame if frame.heading is None else None
    if frame.heading is None:
        return None
    expected = (magnetic - frame.reference) % 360
    error = abs((frame.heading - expected + 180) % 360 - 180)
    # Each firmware angle is rounded independently to 0.01 degree.
    return frame if error <= 0.031 else None
