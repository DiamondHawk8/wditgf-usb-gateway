from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gateway_runtime import telemetry
from head_stream import Reading, SerialSource
from monitor_heading import parse_head
from mqtt_common import validate_sample
from relative_heading import matching_relative, parse_relative


def head(seq, tick, heading='20.00', status='ok'):
    return f'HEAD,{seq},{tick},{tick},{heading},20.00,20.00,1.0,{status},fitted_unvalidated,level'.encode()


def rel(seq, tick, revision=1, state='ready', reference='350.00', angle='30.00'):
    return f'REL,1,{seq},{tick},{tick},{revision},{state},{reference},{angle}'.encode()


class Port:
    def __init__(self): self.data = bytearray()
    @property
    def in_waiting(self): return len(self.data)
    def read(self, count):
        data = bytes(self.data[:count]); del self.data[:count]; return data
    def reset_input_buffer(self): self.data.clear()
    def close(self): pass


class RelativeTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.port = Port()
        self.source = SerialSource('COM6', Mock(return_value=self.port), lambda: self.now)
        self.source.poll()
        self.port.data.extend(b'partial\n')
        self.source.poll()

    def feed(self, seq, tick, now, companion=True, **kwargs):
        self.now = now
        if companion: self.port.data.extend(rel(seq, tick, **kwargs)+b'\n')
        self.port.data.extend(head(seq, tick)+b'\n')
        return self.source.poll()

    def test_shared_reference_survives_advancing_samples_and_changes_on_rezero(self):
        self.feed(0, 100, .1)
        first, fault = self.feed(1, 300, .3)
        self.assertIsNone(fault)
        second, _ = self.feed(2, 500, .5)
        self.assertEqual(first.reference_id, second.reference_id)
        third, _ = self.feed(3, 700, .7, revision=2, reference='20.00', angle='0.00')
        self.assertNotEqual(second.reference_id, third.reference_id)

    def test_wrap_payload_and_alignment_cancel(self):
        frame = parse_relative(rel(1, 300))
        reading = Reading(1, 20., 'ok', 'ok', 'level', 'fitted_unvalidated', 5., 0., frame, 'epoch:1')
        p = telemetry('f1c8ce35-8e5e-4805-825c-97a95d85fb60', 1, reading,
                      datetime.now(timezone.utc), 5., heading_offset=15.)
        validate_sample(p)
        self.assertEqual(p['heading_deg'], 35.)
        self.assertEqual(p['heading_reference'], 'magnetic')
        self.assertEqual(p['relative']['reference_deg'], 5.)
        self.assertEqual(p['relative']['heading_deg'], 30.)

    def test_return_to_start(self):
        frame = parse_relative(rel(1, 300, angle='0.00'))
        row = parse_head(head(1, 300, heading='350.00'))
        self.assertIsNotNone(matching_relative(frame, row))

    def test_absent_companion_never_reuses_old_reference(self):
        self.feed(0, 100, .1)
        self.assertIsNotNone(self.feed(1, 300, .3)[0].relative)
        reading, _ = self.feed(2, 500, .5, companion=False)
        self.assertIsNone(reading.relative)
        self.assertIsNone(reading.reference_id)

    def test_split_companion_and_head(self):
        self.feed(0, 100, .1)
        self.now = .3
        raw = rel(1, 300)+b'\n'+head(1, 300)+b'\n'
        for chunk in (raw[:10], raw[10:45], raw[45:-10]):
            self.port.data.extend(chunk)
            self.assertIsNone(self.source.poll()[0])
        self.port.data.extend(raw[-10:])
        self.assertEqual(self.source.poll()[0].relative.heading, 30.)

    def test_boot_forces_new_reference_identity_even_if_revision_repeats(self):
        self.feed(0, 100, .1)
        old, _ = self.feed(1, 300, .3)
        self.port.data.extend(b'BOOT,heading_relative_v1\n')
        self.source.poll()
        self.feed(0, 100, .4)
        new, _ = self.feed(1, 300, .6)
        self.assertNotEqual(old.reference_id, new.reference_id)

    def test_new_transport_waits_for_new_pairs_but_does_not_rezero_board(self):
        self.feed(0, 100, .1)
        old, _ = self.feed(1, 300, .3)
        self.source.close()
        self.now = 1.4
        self.source.poll()
        self.port.data.extend(b'partial\n'); self.source.poll()
        self.assertIsNone(self.feed(20, 1500, 1.5)[0])
        new, _ = self.feed(21, 1700, 1.7)
        self.assertEqual(new.relative.reference, old.relative.reference)
        self.assertNotEqual(new.reference_id, old.reference_id)

    def test_mismatched_or_inconsistent_companions(self):
        row = parse_head(head(2, 500))
        self.assertIsNone(matching_relative(parse_relative(rel(1, 300)), row))
        self.assertIsNone(matching_relative(parse_relative(rel(2, 500, angle='90')), row))
        self.assertIsNone(matching_relative(parse_relative(rel(2, 500)), parse_head(head(2, 500, 'null', 'motion'))))

    def test_invalid_relative_values(self):
        for raw in [rel(1, 300).replace(b'REL,1,', b'REL,2,'),
                    rel(1, 300, reference='nan'), rel(1, 300, angle='360'),
                    rel(1, 300, revision=0), rel(1, 300, revision=-1),
                    rel(1, 300, state='unreferenced'), rel(1, 300, reference='null'),
                    rel(1, 300, state='unknown')]:
            with self.subTest(raw=raw): self.assertIsNone(parse_relative(raw))

    def test_unreferenced_and_sensor_fault_are_null_not_zero(self):
        frame = parse_relative(rel(1, 300, revision=0, state='pending', reference='null', angle='null'))
        r = Reading(1, 20., 'ok', 'ok', 'level', 'fitted_unvalidated', 5., 0., frame, None)
        p = telemetry('test', 1, r, monotonic_now=5.)
        self.assertEqual(p['heading_deg'], 20.)
        self.assertIsNone(p['relative']['heading_deg'])
        self.assertIsNone(p['relative']['reference_id'])
        error = parse_relative(rel(1, 300, state='retry', angle='null'))
        r = Reading(1, None, 'sensor_error', 'motion', 'level', 'fitted_unvalidated', 5., 0., error, 'epoch:1')
        p = telemetry('test', 2, r, monotonic_now=5.)
        self.assertIsNone(p['heading_deg'])
        self.assertIsNone(p['relative']['heading_deg'])
        self.assertNotIn('relative', telemetry('test', 3))


if __name__ == '__main__': unittest.main()
