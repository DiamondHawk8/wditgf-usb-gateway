"""USB measurement publishing and the lifecycle of each broker connection."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import ssl
import sys
import time
import uuid

from head_stream import SerialSource
from heading_alignment import align_heading
from heading_contract import DEVICE, STALE_SECONDS, presence, stamp, topics
from publisher_auth import AccountError, AccountServiceUnavailable


HEARTBEAT_SECONDS = 10.0
MAX_RETRY_SECONDS = 10.0
# MQTT 5 CONNACK codes for unavailable, busy, and connection-rate-limited brokers.
TEMPORARY_CONNACK_CODES = {136, 137, 159}


class ExpiredSample(ValueError):
    pass


class GatewayClockError(RuntimeError):
    pass


def telemetry(session, seq, reading=None, now=None, monotonic_now=None, *, device_id=DEVICE, heading_offset=0.0):
    """Timestamp a reading using the estimated acquisition time at the board."""
    when = now or datetime.now(timezone.utc)
    status, heading = 'sensor_error', None
    if reading is not None:
        mono = time.monotonic() if monotonic_now is None else monotonic_now
        age = reading.estimated_delay + max(0.0, mono - reading.received_mono)
        if age >= STALE_SECONDS:
            raise ExpiredSample('Sample expired before publication.')
        when -= timedelta(seconds=age)
        status, heading = reading.status, reading.heading
        if status == 'ok' and heading is not None:
            heading = align_heading(heading, heading_offset)
    payload = dict(schema_version=1, device_id=device_id, session_id=session, seq=seq,
                measured_at=stamp(when), heading_deg=heading,
                heading_reference='magnetic', source='usb_gateway', status=status)
    if reading is not None and reading.relative is not None:
        relative = reading.relative
        reference = (align_heading(relative.reference, heading_offset)
                     if relative.reference is not None else None)
        payload['relative'] = dict(
            heading_deg=((heading - reference) % 360
                         if status == 'ok' and heading is not None and reference is not None else None),
            reference_deg=reference,
            reference_id=reading.reference_id,
            zero_state=relative.state,
        )
    return payload


class Publisher:
    """Sequence numbers and timestamps belong to one MQTT connection."""

    def __init__(self, session, connection=None, *, device_id=DEVICE, heading_offset=0.0):
        self.session = session
        self.connection = connection
        self.device_id = device_id
        self.heading_offset = heading_offset
        self.topic = topics(device_id)[0]
        self.seq = 0
        self.unavailable = False
        self.last_stamp = ''

    def send(self, reading=None, reason=''):
        if reading is None and self.unavailable:
            return
        try:
            payload = telemetry(self.session, self.seq, reading,
                                device_id=self.device_id, heading_offset=self.heading_offset)
        except ExpiredSample:
            return
        if payload['measured_at'] < self.last_stamp:
            # Rounding or estimated delay can move a reading backwards.
            if reading is not None:
                return
            raise GatewayClockError('UTC clock moved backwards. Correct the PC clock and restart.')

        if self.connection is None:
            print(json.dumps(payload, separators=(',', ':'), allow_nan=False), flush=True)
        else:
            self.connection.publish_allowed(self.topic, payload, retain=False, expiry=int(STALE_SECONDS))
            if reading is None:
                print(f'UNAVAILABLE | {reason}', flush=True)
            else:
                published_heading = payload['heading_deg']
                heading = '--' if published_heading is None else f'{published_heading:.2f}'
                print(f'PUBLISHED | heading={heading} | status={reading.status} '
                      f'| diagnostic={reading.diagnostic} | mode={reading.mode} '
                      f'| cal={reading.calibration} | board_seq={reading.board_seq} '
                      f'| seq={self.seq}', flush=True)
                if 'relative' in payload:
                    relative = payload['relative']
                    angle = relative['heading_deg']
                    shown = '--' if angle is None else f'{angle:.2f}'
                    print(f'RELATIVE | angle={shown} | zero={relative["zero_state"]} '
                          f'| reference={relative["reference_id"]}', flush=True)
        self.seq += 1
        self.last_stamp = payload['measured_at']
        self.unavailable = payload['status'] != 'ok'


def run_stream(args, connection, session, serial_factory, stop_at, credentials=None, *, heading_offset=0.0):
    """Run a stream until its deadline. Return true when the lease needs renewal."""
    # Opening the serial port inside each MQTT session flushes its input and
    # resets the framer and advancing-row check before any heading is published.
    source = SerialSource(args.serial_port, serial_factory, clock=time.monotonic)
    publisher = Publisher(session, connection, device_id=args.device_id, heading_offset=heading_offset)
    status_topic = topics(args.device_id)[1]
    next_status = time.monotonic()

    def should_stop():
        if time.monotonic() >= stop_at:
            return True
        return credentials is not None and credentials.renewal_due()

    try:
        while not should_stop():
            if connection is not None:
                connection.pump(0.01)
                if not connection.connected:
                    raise ConnectionError('Broker connection lost.')
                if should_stop():
                    break
                if time.monotonic() >= next_status:
                    status = presence(session, 'online', 'connected', device_id=args.device_id)
                    connection.publish_allowed(status_topic, status, retain=True)
                    next_status = time.monotonic() + HEARTBEAT_SECONDS
            reading, fault = source.poll()
            if should_stop():
                break
            if fault:
                output = sys.stderr if connection is None else sys.stdout
                print(f'SOURCE | {fault}', flush=True, file=output)
                publisher.send(reason=fault)
            if reading is not None:
                publisher.send(reading)
            if source.port is None:
                time.sleep(0.05)
    finally:
        source.close()
    return time.monotonic() < stop_at


def stop_time(seconds):
    return time.monotonic() + seconds if seconds else float('inf')


def _close_connection(connection, credentials, session, device_id, status_topic, reason):
    try:
        if connection.connected and not credentials.expired():
            status = presence(session, 'offline', reason, device_id=device_id)
            connection.publish_allowed(status_topic, status, retain=True)
    except (OSError, RuntimeError):
        # The viewer's independent freshness timer still makes the reading unavailable.
        pass
    finally:
        try:
            connection.close()
        except OSError:
            pass


def run_gateway(args, acquire_credentials, serial_factory, connection_factory, *, heading_offset=0.0):
    from mqtt_common import AuthenticationRejected

    status_topic = topics(args.device_id)[1]
    stop_at = stop_time(args.seconds)
    delay = 1.0

    while time.monotonic() < stop_at:
        connection = None
        credentials = None
        session = str(uuid.uuid4())
        close_reason = 'connection_lost'
        try:
            credentials = acquire_credentials()
            if time.monotonic() >= stop_at:
                break
            if credentials.expired():
                raise ConnectionError('Lease expired before connecting.')
            endpoint = SimpleNamespace(host=credentials.host, port=credentials.port, cafile=str(args.cafile))
            will = presence(session, 'offline', 'connection_lost', timestamp=False, device_id=args.device_id)
            connection = connection_factory(
                endpoint, credentials.username, credentials.password, will=will,
                client_id=credentials.client_id, will_topic=status_topic,
            )
            # A fresh client per socket never replays another connection's outbound queue.
            connection.client.max_queued_messages_set(8)
            connection.client.max_inflight_messages_set(4)
            connection.open()
            print(f'MQTT CONNECTED | verified TLS | source=usb_gateway | session={session}', flush=True)
            delay = 1.0
            renew = run_stream(args, connection, session, serial_factory, stop_at, credentials,
                               heading_offset=heading_offset)
            close_reason = 'clean_shutdown'
            if not renew:
                break
            print('MQTT LEASE | renewing publisher credentials', flush=True)
            # Finish the old status before acquiring and opening the next connection.
            continue
        except KeyboardInterrupt:
            close_reason = 'clean_shutdown'
            break
        except AccountServiceUnavailable:
            print(f'ACCOUNT API UNAVAILABLE | retrying in {delay:.0f}s', flush=True)
        except AccountError as error:
            print(f'ACCOUNT ERROR | {error}', file=sys.stderr)
            return 1
        except AuthenticationRejected as error:
            if credentials is not None and credentials.expired():
                print('MQTT LEASE | expired during connection setup, requesting fresh credentials', flush=True)
            elif (credentials is not None and credentials.expiry is not None and
                  error.reason.value in TEMPORARY_CONNACK_CODES):
                print(f'MQTT UNAVAILABLE | broker temporarily refused the connection, retrying in {delay:.0f}s',
                      flush=True)
            else:
                print('CONFIGURATION ERROR | MQTT broker rejected the connection credentials.', file=sys.stderr)
                return 1
        except PermissionError:
            print('CONFIGURATION ERROR | MQTT broker denied publication to the device.', file=sys.stderr)
            return 1
        except ssl.SSLError:
            print('CONFIGURATION ERROR | MQTT TLS failed. Check the broker CA and certificate hostname.',
                  file=sys.stderr)
            return 1
        except OSError:
            print(f'MQTT UNAVAILABLE | retrying with a new connection in {delay:.0f}s', flush=True)
        except GatewayClockError as error:
            print(f'ERROR | {error}', file=sys.stderr)
            return 1
        finally:
            if connection is not None and credentials is not None:
                _close_connection(connection, credentials, session, args.device_id, status_topic, close_reason)

        retry_in = min(delay, stop_at - time.monotonic())
        if retry_in <= 0:
            break
        try:
            time.sleep(retry_in)
        except KeyboardInterrupt:
            break
        delay = min(delay * 2.0, MAX_RETRY_SECONDS)

    print('Gateway stopped.', flush=True)
    return 0
