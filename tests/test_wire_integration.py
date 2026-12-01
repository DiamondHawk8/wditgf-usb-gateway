"""Actual pySerial + Paho + TLS against a minimal local MQTT 5 protocol peer.

This peer tests wire compatibility, not Mosquitto routing, ACLs or persistence.
Requires POSIX pseudo-terminals and OpenSSL; skips on Windows.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mqtt_common import STATUS, TELEMETRY, validate_sample
from paho.mqtt.properties import Properties
from paho.mqtt.packettypes import PacketTypes
from usb_gateway import main


def take(sock, length):
    result = b''
    while len(result) < length:
        chunk = sock.recv(length-len(result))
        if not chunk:
            raise EOFError()
        result += chunk
    return result


def packet(sock):
    header = take(sock, 1)[0]
    length, multiplier = 0, 1
    for _ in range(4):
        value = take(sock, 1)[0]
        length += (value & 127) * multiplier
        if not value & 128:
            return header, take(sock, length)
        multiplier *= 128
    raise ValueError('bad packet length')


def utf(data, offset):
    size = struct.unpack_from('!H', data, offset)[0]
    return data[offset+2:offset+2+size], offset+2+size


class Peer:
    def __init__(self, cert, key):
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(1)
        self.listener.settimeout(6)
        self.port = self.listener.getsockname()[1]
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert, key)
        self.messages = []
        self.will = None
        self.flags = None
        self.clean_start = None
        self.session_expiry = None
        self.errors = []
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        try:
            raw, _ = self.listener.accept()
            with raw, self.context.wrap_socket(raw, server_side=True) as sock:
                sock.settimeout(6)
                while True:
                    header, data = packet(sock)
                    kind = header >> 4
                    if kind == 1:
                        self.flags = data[7]
                        self.clean_start = bool(data[7] & 2)
                        props = Properties(PacketTypes.CONNECT)
                        _, count = props.unpack(data[10:])
                        self.session_expiry = props.SessionExpiryInterval
                        _, offset = utf(data, 10+count)
                        if self.flags & 4:
                            will_props = Properties(PacketTypes.WILLMESSAGE)
                            _, count = will_props.unpack(data[offset:])
                            topic, offset = utf(data, offset+count)
                            payload, offset = utf(data, offset)
                            self.will = (topic.decode(), json.loads(payload))
                        sock.sendall(b'\x20\x03\x00\x00\x00')
                    elif kind == 3:
                        topic, offset = utf(data, 0)
                        qos = (header >> 1) & 3
                        mid = data[offset:offset+2]
                        if qos:
                            offset += 2
                        props = Properties(PacketTypes.PUBLISH)
                        _, count = props.unpack(data[offset:])
                        payload = json.loads(data[offset+count:])
                        self.messages.append((topic.decode(), payload, qos, bool(header & 1), props))
                        if qos == 1:
                            sock.sendall(b'\x40\x02'+mid)
                    elif kind == 12:
                        sock.sendall(b'\xd0\x00')
                    elif kind == 14:
                        return
                    else:
                        raise AssertionError(f'unexpected packet: {kind}')
        except (EOFError, ssl.SSLError) as exc:
            self.errors.append(exc)
        except Exception as exc:
            self.errors.append(exc)
        finally:
            self.listener.close()


@unittest.skipUnless(os.name == 'posix' and shutil.which('openssl'), 'requires POSIX and OpenSSL')
class WireIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cert = str(Path(cls.tmp.name)/'test.crt')
        cls.key = str(Path(cls.tmp.name)/'test.key')
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes',
                        '-days','1','-subj','/CN=local-gateway-test',
                        '-addext','subjectAltName=IP:127.0.0.1',
                        '-keyout',cls.key,'-out',cls.cert],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_real_serial_to_tls_mqtt5(self):
        master, slave = os.openpty()
        path = os.ttyname(slave)
        peer = Peer(self.cert, self.key)
        stop = threading.Event()
        def writer():
            seq = 0
            while not stop.wait(.25):
                status = 'motion' if seq == 5 else 'ok'
                heading = 'null' if seq == 5 else '123.45'
                ticks = 100 + seq*250
                row = f'HEAD,{seq},{ticks},{ticks},{heading},123.45,123.45,3.7,{status},fitted_unvalidated,level\r\n'
                os.write(master, row.encode())
                seq += 1
        thread = threading.Thread(target=writer, daemon=True)
        peer.thread.start(); thread.start()
        output = io.StringIO()
        try:
            with patch('usb_gateway.getpass', return_value='local-test-only'), \
                 contextlib.redirect_stdout(output):
                result = main(['--mode','static','--serial-port',path,'--host','127.0.0.1',
                               '--mqtt-port',str(peer.port),'--cafile',self.cert,'--seconds','2.5'])
            self.assertEqual(result, 0, output.getvalue())
        finally:
            stop.set(); thread.join(2)
            os.close(master); os.close(slave)
            peer.thread.join(3)
        self.assertFalse(peer.errors, peer.errors)
        self.assertTrue(peer.clean_start)
        self.assertEqual(peer.session_expiry, 0)
        self.assertTrue(peer.flags & 32)  # Retained Will.
        self.assertEqual((peer.flags >> 3) & 3, 1)  # Will QoS 1.
        self.assertEqual(peer.will[0], STATUS)
        self.assertIsNone(peer.will[1]['timestamp'])
        self.assertEqual(peer.will[1]['reason'], 'connection_lost')
        telemetry = [msg for msg in peer.messages if msg[0] == TELEMETRY]
        self.assertGreaterEqual(len(telemetry), 5, output.getvalue())
        self.assertTrue(any(msg[1]['status'] == 'ok' for msg in telemetry))
        self.assertTrue(any(msg[1]['status'] == 'sensor_error' for msg in telemetry[1:]))
        for expected_seq, (_, payload, qos, retain, props) in enumerate(telemetry):
            validate_sample(payload)
            self.assertEqual(payload['seq'], expected_seq)
            self.assertEqual(payload['source'], 'usb_gateway')
            self.assertEqual(payload['session_id'], peer.will[1]['session_id'])
            self.assertEqual(qos, 1)
            self.assertFalse(retain)
            self.assertEqual(props.MessageExpiryInterval, 3)
        statuses = [msg for msg in peer.messages if msg[0] == STATUS]
        self.assertEqual(statuses[0][1]['state'], 'online')
        self.assertEqual(statuses[-1][1]['reason'], 'clean_shutdown')
        self.assertTrue(all(msg[3] for msg in statuses))

    def test_hostname_mismatch_is_fatal(self):
        peer = Peer(self.cert, self.key)
        peer.thread.start()
        with patch('usb_gateway.getpass', return_value='local-test-only'), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
            result = main(['--mode','static','--host','localhost','--mqtt-port',str(peer.port),
                           '--cafile',self.cert,'--seconds','0.1'])
        peer.thread.join(3)
        self.assertEqual(result, 1)
        self.assertIn('CONFIGURATION ERROR', errors.getvalue())
        self.assertEqual(peer.messages, [])


if __name__ == '__main__':
    unittest.main()
