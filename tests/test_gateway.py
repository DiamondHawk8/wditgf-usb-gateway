import argparse
from datetime import datetime, timezone
import io
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from capture_calibration import LineFramer
from monitor_heading import parse_head
from head_stream import SerialSource, SourceTracker, Reading
from gateway_runtime import Publisher, telemetry
from usb_gateway import main
from mqtt_common import validate_sample


def line(seq, ticks, heading='90.00', status='ok'):
    return f'HEAD,{seq},{ticks},{ticks},{heading},90.00,90.00,3.7,{status},fitted_unvalidated,level'.encode()


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.tracker = SourceTracker()

    def put(self, seq, ticks, now, **kwargs):
        return self.tracker.accept(parse_head(line(seq, ticks, **kwargs)), now)

    def test_requires_advancing_real_time_rows(self):
        self.assertEqual(self.put(10, 1000, 4.0), (None, None))
        reading, problem = self.put(11, 1300, 4.3)
        self.assertIsNone(problem)
        self.assertEqual(reading.heading, 90)
        self.assertEqual(reading.calibration, 'fitted_unvalidated')

    def test_duplicate_cannot_refresh_timer(self):
        self.put(10, 1000, 4.0)
        self.put(11, 1300, 4.3)
        self.assertEqual(self.put(11, 1300, 6.0), (None, None))
        self.assertEqual(self.tracker.last_accepted, 4.3)

    def test_missed_boot_requalifies(self):
        self.put(10, 10000, 4.0)
        self.put(11, 10300, 4.3)
        self.assertIsNotNone(self.put(0, 100, 4.6)[1])
        self.assertIsNone(self.put(1, 400, 4.9)[0])
        self.assertIsNotNone(self.put(2, 700, 5.2)[0])

    def test_uint32_sequence_and_tick_rollover(self):
        self.put(2**32 - 1, 2**32 - 100, 4.0)
        reading, fault = self.put(0, 200, 4.3)
        self.assertIsNone(fault)
        self.assertIsNotNone(reading)

    def test_late_rows_not_restamped_as_fresh(self):
        self.put(1, 100, 0)
        reading, fault = self.put(2, 400, 2)
        self.assertIsNone(reading)
        self.assertIn('timing', fault)

    def test_burst_during_qualification_not_live(self):
        self.put(1, 100, 0)
        self.assertIsNone(self.put(2, 400, 0)[0])
        self.assertIsNone(self.put(3, 700, 0)[0])
        self.assertIsNotNone(self.put(4, 1000, 0)[1])

    def test_diagnostic_status_mapping(self):
        for diagnostic, expected in [('tilt_required','sensor_error'), ('motion','sensor_error'),
                                     ('uncalibrated','uncalibrated')]:
            with self.subTest(diagnostic=diagnostic):
                self.tracker.reset()
                self.put(0, 100, 0)
                reading, _ = self.put(1, 400, .3, heading='null', status=diagnostic)
                self.assertEqual(reading.status, expected)
                self.assertIsNone(reading.heading)

    def test_unknown_status_rejected(self):
        self.assertIsNotNone(self.put(0, 100, 0, heading='null', status='new_unmapped')[1])

    def test_bad_headings_and_unsynchronized_pairs(self):
        for value in ['nan', 'inf', '-1', '360', 'null']:
            self.assertIsNone(parse_head(line(0, 100, value)))
        self.assertIsNone(parse_head(line(0, 100).replace(b'100,100', b'100,900')))


class FakePort:
    def __init__(self):
        self.data = bytearray()
        self.flushes = 0
        self.closed = False

    @property
    def in_waiting(self):
        return len(self.data)

    def read(self, count):
        result = bytes(self.data[:count]); del self.data[:count]
        return result

    def reset_input_buffer(self):
        self.data.clear(); self.flushes += 1

    def close(self):
        self.closed = True


class SerialTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.port = FakePort()
        self.factory = Mock(return_value=self.port)
        self.source = SerialSource('COM6', self.factory, lambda: self.now)
        self.source.poll()
        self.port.data.extend(b'partial\r\n')
        self.source.poll()

    def feed(self, seq, tick, now):
        self.now = now
        self.port.data.extend(line(seq, tick) + b'\r\n')
        return self.source.poll()

    def test_split_line_and_normal_delivery(self):
        self.feed(0, 100, .1)
        self.now = .3
        raw = line(1, 400)
        self.port.data.extend(raw[:20]); self.assertIsNone(self.source.poll()[0])
        self.now = .4
        self.port.data.extend(raw[20:]+b'\n')
        self.assertEqual(self.source.poll()[0].heading, 90)

    def test_serial_burst_dropped(self):
        self.port.data.extend(line(1, 100)+b'\n'+line(2, 400)+b'\n')
        reading, fault = self.source.poll()
        self.assertIsNone(reading)
        self.assertIn('batched', fault)

    def test_pause_flushes_before_read(self):
        self.feed(0, 100, .1)
        self.port.data.extend(line(1, 400)+b'\n')
        self.now = 2
        reading, fault = self.source.poll()
        self.assertIsNone(reading)
        self.assertIn('host pause', fault)
        self.assertEqual(len(self.port.data), 0)

    def test_boot_and_error_invalidate(self):
        for diagnostic in [b'BOOT,heading_test_v1', b'ERROR,no_new_sensor_pair', b'INFO,init=FAIL']:
            self.port.data.extend(diagnostic+b'\n')
            self.assertIn('reset/error', self.source.poll()[1])

    def test_silence_timeout_without_blocking_host(self):
        self.feed(0, 100, .1)
        self.feed(1, 400, .4)
        fault = None
        for i in range(5, 36):
            self.now = i/10
            _, new_fault = self.source.poll()
            fault = new_fault or fault
        self.assertIn('3 seconds', fault)

    def test_missing_port_retries(self):
        self.source.close()
        self.factory.side_effect = OSError('port absent')
        self.now = 2
        self.assertIn('USB unavailable', self.source.poll()[1])
        self.factory.side_effect = None
        self.now = 3.1
        self.assertIn('USB opened', self.source.poll()[1])

    def test_unplug_reopens_even_when_closing_the_failed_handle_raises(self):
        self.feed(0, 100, .1)
        self.assertEqual(self.feed(1, 400, .4)[0].heading, 90)
        self.port.read = Mock(side_effect=OSError('USB unplugged'))
        self.port.close = Mock(side_effect=OSError('USB handle was already invalidated'))

        self.now = .5
        reading, fault = self.source.poll()
        self.assertIsNone(reading)
        self.assertIn('USB unavailable', fault)
        self.assertIsNone(self.source.port)

        self.port = FakePort()
        self.port.data.extend(line(900, 9000, heading='321.0') + b'\n')
        self.factory.return_value = self.port
        self.now = 1.6
        self.assertIn('USB opened', self.source.poll()[1])
        self.assertEqual(self.port.flushes, 1)
        self.assertEqual(self.port.data, b'')
        self.port.data.extend(b'partial\r\n')
        self.source.poll()
        self.assertIsNone(self.feed(0, 100, 1.7)[0])
        self.assertEqual(self.feed(1, 400, 2.0)[0].heading, 90)


class PayloadTests(unittest.TestCase):
    def reading(self, **changes):
        values = dict(board_seq=1, heading=359.9, status='ok', diagnostic='ok',
                      mode='level', calibration='fitted_unvalidated',
                      received_mono=5.0, estimated_delay=.2)
        values.update(changes)
        return Reading(**values)

    def test_contract_and_source_age(self):
        now = datetime.now(timezone.utc)
        payload = telemetry(str(uuid.uuid4()), 0, self.reading(), now, 5.1)
        self.assertGreaterEqual(validate_sample(payload), .299)
        self.assertEqual(payload['source'], 'usb_gateway')
        self.assertEqual(payload['status'], 'ok')

    def test_expired_sample_dropped(self):
        with self.assertRaises(ValueError):
            telemetry(str(uuid.uuid4()), 0, self.reading(), monotonic_now=8)

    def test_sensor_fault_has_null_heading(self):
        payload = telemetry(str(uuid.uuid4()), 1)
        validate_sample(payload)
        self.assertIsNone(payload['heading_deg'])

    def test_null_fault_is_not_repeated_and_sequence_advances(self):
        connection = Mock()
        publisher = Publisher(str(uuid.uuid4()), connection)
        with patch('gateway_runtime.time.monotonic', return_value=5), patch('sys.stdout', new=io.StringIO()):
            publisher.send(reason='USB absent')
            publisher.send(reason='still absent')
            publisher.send(self.reading(estimated_delay=0))
        self.assertEqual(connection.publish_allowed.call_count, 2)
        self.assertEqual(publisher.seq, 2)
        self.assertFalse(publisher.unavailable)
        call = connection.publish_allowed.call_args
        self.assertEqual(call.kwargs, dict(retain=False, expiry=3))

    def test_new_mqtt_connection_uses_new_uuid_and_client(self):
        instances = []
        def factory(*args, **kwargs):
            conn = Mock(connected=True)
            conn.will_payload = kwargs['will']
            instances.append(conn)
            return conn
        with patch.dict(sys.modules, {'serial': SimpleNamespace(Serial=Mock())}), \
             patch('mqtt_transport.GatewayConnection', side_effect=factory), \
             patch('usb_gateway.ssl.create_default_context'), \
             patch('usb_gateway.getpass', return_value='test-only'), \
             patch('usb_gateway.Path.is_file', return_value=True), \
             patch('gateway_runtime.time.sleep'), \
             patch('gateway_runtime.run_stream', side_effect=[ConnectionError('test drop'), False]), \
             patch('sys.stdout', new=io.StringIO()):
            self.assertEqual(main([]), 0)
        self.assertEqual(len(instances), 2)
        ids = [x.will_payload['session_id'] for x in instances]
        self.assertNotEqual(ids[0], ids[1])
        self.assertTrue(all(x.will_payload['timestamp'] is None for x in instances))


if __name__ == '__main__':
    unittest.main()
