from contextlib import redirect_stderr, redirect_stdout
from getpass import GetPassWarning
import io
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gateway_runtime import run_gateway
from heading_contract import topics
from mqtt_common import AuthenticationRejected
from publisher_auth import AccountError, AccountServiceUnavailable, BrokerCredentials, Expiration
from usb_gateway import main, prompt_password


DEVICE = 'owner-tracker'
TELEMETRY, STATUS = topics(DEVICE)


class Clock:
    def __init__(self):
        self.mono = 100.0
        self.utc = 1_800_000_000.0

    def advance(self, seconds):
        self.mono += seconds
        self.utc += seconds


class PacedPort:
    def __init__(self, clock):
        self.clock = clock
        self.pending = bytearray(self.row(9000, '321.0'))
        self.sequence = 0
        self.flushed = False
        self.closed = False

    @staticmethod
    def row(sequence, heading):
        ticks = (sequence + 1) * 200
        return (f'HEAD,{sequence},{ticks},{ticks},{heading},100.00,100.00,3.7,'
                'ok,fitted_unvalidated,level\r\n').encode()

    @property
    def in_waiting(self):
        if not self.pending:
            self.pending.extend(self.row(self.sequence, '123.0'))
            self.sequence += 1
        return len(self.pending)

    def read(self, count):
        self.clock.advance(0.2)
        data = bytes(self.pending[:count])
        del self.pending[:count]
        return data

    def reset_input_buffer(self):
        self.pending.clear()
        self.flushed = True

    def close(self):
        self.closed = True


class BrokerSocket:
    def __init__(self, client_id, will, events, drop, rejection=None):
        self.client_id = client_id
        self.will = will
        self.events = events
        self.drop = drop
        self.rejection = rejection
        self.connected = False
        self.pumps = 0
        self.messages = []
        self.client = Mock()

    def open(self):
        if self.rejection is not None:
            raise AuthenticationRejected(SimpleNamespace(value=self.rejection))
        self.connected = True
        self.events.append(('open', self.client_id))

    def pump(self, timeout):
        self.pumps += 1
        if self.drop and self.pumps == 6:
            self.connected = False
            self.events.append(('drop', self.client_id))

    def publish_allowed(self, topic, payload, **options):
        self.messages.append((topic, payload, options))
        if topic == STATUS:
            self.events.append((payload['state'], self.client_id))

    def close(self):
        self.connected = False
        self.events.append(('close', self.client_id))


class ManagedGatewayTests(unittest.TestCase):
    def run_scenario(self, *, seconds=7, drop=False, errors=None, first_rejection=None):
        clock = Clock()
        ports, sockets, calls, events = [], [], [], []
        errors = errors or {}

        def acquire():
            number = len(calls) + 1
            calls.append(clock.mono)
            events.append(('acquire', number))
            if number in errors:
                raise errors[number]
            return BrokerCredentials('tls-broker', 8883, f'user-{number}', f'secret-{number}',
                                     f'lease-{number}', Expiration(clock.utc + 6, clock.mono + 6), 2)

        def open_serial(*args, **kwargs):
            port = PacedPort(clock)
            ports.append(port)
            return port

        def connect(endpoint, username, password, *, will, client_id, will_topic):
            self.assertEqual((endpoint.host, endpoint.port, endpoint.cafile), ('tls-broker', 8883, 'ca.crt'))
            number = len(calls)
            self.assertEqual((username, password, client_id), (f'user-{number}', f'secret-{number}', f'lease-{number}'))
            self.assertEqual(will_topic, STATUS)
            self.assertEqual(will['device_id'], DEVICE)
            self.assertIsNone(will['timestamp'])
            rejection = first_rejection if not sockets else None
            socket = BrokerSocket(client_id, will, events, drop and not sockets, rejection)
            sockets.append(socket)
            return socket

        args = SimpleNamespace(serial_port='TEST-USB', device_id=DEVICE, cafile='ca.crt', seconds=seconds)
        output, errors_output = io.StringIO(), io.StringIO()
        with patch('gateway_runtime.time.monotonic', side_effect=lambda: clock.mono), \
             patch('gateway_runtime.time.time', side_effect=lambda: clock.utc), \
             patch('gateway_runtime.time.sleep', side_effect=clock.advance), \
             redirect_stdout(output), redirect_stderr(errors_output):
            result = run_gateway(args, acquire, open_serial, connect)
        self.assertNotIn('secret-', output.getvalue() + errors_output.getvalue())
        self.assertTrue(all(port.flushed and port.closed for port in ports))
        return result, sockets, calls, events, errors_output.getvalue()

    def assert_fresh_session(self, socket):
        telemetry = [(payload, options) for topic, payload, options in socket.messages if topic == TELEMETRY]
        headings = [payload['heading_deg'] for payload, _ in telemetry if payload['heading_deg'] is not None]
        self.assertTrue(headings)
        self.assertTrue(all(heading == 123 for heading in headings))
        for sequence, (payload, options) in enumerate(telemetry):
            self.assertEqual(payload['seq'], sequence)
            self.assertEqual(payload['device_id'], DEVICE)
            self.assertEqual(payload['session_id'], socket.will['session_id'])
            self.assertEqual(options, {'retain': False, 'expiry': 3})

    def test_renewal_finishes_old_presence_and_uses_a_new_lease_before_expiry(self):
        result, sockets, calls, events, _ = self.run_scenario()
        self.assertEqual(result, 0)
        self.assertEqual([socket.client_id for socket in sockets], ['lease-1', 'lease-2'])
        self.assertLess(calls[1] - calls[0], 6)
        self.assertNotEqual(sockets[0].will['session_id'], sockets[1].will['session_id'])
        self.assertLess(events.index(('offline', 'lease-1')), events.index(('close', 'lease-1')))
        self.assertLess(events.index(('close', 'lease-1')), events.index(('online', 'lease-2')))
        for socket in sockets:
            self.assert_fresh_session(socket)

    def test_disconnected_socket_is_replaced_with_a_fresh_lease_and_input(self):
        result, sockets, calls, events, _ = self.run_scenario(seconds=4.5, drop=True)
        self.assertEqual(result, 0)
        self.assertEqual(len(calls), 2)
        self.assertLess(events.index(('drop', 'lease-1')), events.index(('acquire', 2)))
        self.assertNotEqual(sockets[0].will['session_id'], sockets[1].will['session_id'])
        self.assert_fresh_session(sockets[1])
        self.assertNotIn(('offline', 'lease-1'), events)

    def test_denied_renewal_stops_after_closing_the_previous_socket(self):
        reason = AccountError('The account may no longer publish to this device. Check device ownership.')
        result, sockets, calls, events, errors = self.run_scenario(errors={2: reason})
        self.assertEqual(result, 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(sockets), 1)
        self.assertLess(events.index(('close', 'lease-1')), events.index(('acquire', 2)))
        self.assertIn('device ownership', errors)

    def test_a_transient_api_failure_retries_only_with_a_new_lease(self):
        failure = AccountServiceUnavailable('Transient test failure.')
        result, sockets, calls, events, _ = self.run_scenario(errors={2: failure})
        self.assertEqual(result, 0)
        self.assertEqual([socket.client_id for socket in sockets], ['lease-1', 'lease-3'])
        self.assertGreaterEqual(calls[2] - calls[1], 1)
        self.assertLess(events.index(('close', 'lease-1')), events.index(('open', 'lease-3')))

    def test_broker_restart_refusal_retries_with_a_fresh_lease(self):
        result, sockets, calls, events, _ = self.run_scenario(seconds=2.5, first_rejection=136)
        self.assertEqual(result, 0)
        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(calls[1] - calls[0], 1)
        self.assertEqual(sockets[0].messages, [])
        self.assertLess(events.index(('close', 'lease-1')), events.index(('open', 'lease-2')))
        self.assert_fresh_session(sockets[1])

    def test_mqtt_authorization_denial_ends_managed_publishing(self):
        result, sockets, calls, _, errors = self.run_scenario(first_rejection=135)
        self.assertEqual(result, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sockets[0].messages, [])
        self.assertIn('broker rejected the connection', errors)

    def test_api_options_require_explicit_managed_mode_and_cannot_be_mixed(self):
        for argv in (
                ['--mode', 'managed'],
                ['--api-url', 'https://api.example.test/', '--login', 'owner'],
                ['--mode', 'static', '--login', 'owner'],
                ['--mode', 'managed', '--api-url', 'https://api.example.test/', '--login', 'owner',
                 '--host', 'static.example.test'],
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as failure:
                    main(argv)
                self.assertEqual(failure.exception.code, 2)

    def test_managed_mode_prompts_for_the_owner_and_requests_a_lease_for_the_selected_device(self):
        credentials = BrokerCredentials('granted-broker', 8883, 'issued-user', 'issued-password', 'client-1')
        with patch.dict(sys.modules, {'serial': SimpleNamespace(Serial=Mock())}), \
             patch('usb_gateway.Path.is_file', return_value=True), \
             patch('usb_gateway.ssl.create_default_context'), \
             patch('usb_gateway.getpass', return_value='disposable-owner-password') as prompt, \
             patch('usb_gateway.AccountApi') as api, \
             patch('usb_gateway.run_gateway', return_value=0) as run:
            api.return_value.publisher_session.return_value = credentials
            self.assertEqual(main([
                '--mode', 'managed', '--port', 'COM9', '--device-id', DEVICE,
                '--api-url', 'https://api.example.test:8443/', '--login', 'test-owner', '--cafile', 'test.crt',
            ]), 0)
        prompt.assert_called_once_with('Account password: ')
        api.assert_called_once_with('https://api.example.test:8443/', None)
        sign_in = api.return_value.sign_in
        sign_in.assert_called_once_with('test-owner', 'disposable-owner-password')
        args, acquire_credentials, _, _ = run.call_args.args
        self.assertEqual(args.serial_port, 'COM9')
        self.assertEqual(args.cafile, Path('test.crt'))
        self.assertIs(acquire_credentials(), credentials)
        api.return_value.publisher_session.assert_called_once_with(sign_in.return_value, DEVICE)

    def test_insecure_password_prompt_fallback_is_refused(self):
        def insecure_prompt(_prompt):
            warnings.warn('Input would be visible', GetPassWarning)
        with patch('usb_gateway.getpass', side_effect=insecure_prompt):
            with self.assertRaisesRegex(AccountError, 'hide password'):
                prompt_password('Account password: ')


if __name__ == '__main__':
    unittest.main()
