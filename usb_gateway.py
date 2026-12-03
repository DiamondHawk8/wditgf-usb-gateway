#!/usr/bin/env python3
"""Publish STM32 USB heading readings to the heading/v1 MQTT topics."""
import argparse
from getpass import GetPassWarning, getpass
import math
from pathlib import Path
import ssl
import sys
import uuid
import warnings

from gateway_runtime import GatewayClockError, run_gateway, run_stream, stop_time
from heading_alignment import load_offset, reset_offset, set_offset
from heading_contract import DEVICE, topics
from publisher_auth import AccountApi, AccountError, AccountServiceUnavailable, BrokerCredentials


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--mode', choices=('managed', 'static'),
                      help='Select API-issued leases or static broker credentials (default: static)')
    mode.add_argument('--dry-run', action='store_true', help='Print USB telemetry as JSON')
    mode.add_argument('--set-heading-offset', type=float, metavar='DEGREES',
                      help='Save a signed alignment for --device-id and exit')
    mode.add_argument('--show-heading-offset', action='store_true', help='Inspect the alignment and exit')
    mode.add_argument('--reset-heading-offset', action='store_true', help='Restore zero alignment and exit')
    p.add_argument('--serial-port', '--port', dest='serial_port', default='COM6', help='USB port (default: COM6)')
    p.add_argument('--device-id', default=DEVICE, help=f'Device ID for the MQTT topics (default: {DEVICE})')
    p.add_argument('--cafile', type=Path, default=Path.home() / 'swen549-heading-client' / 'ca.crt',
                   help='CA that signs the MQTT broker certificate')
    p.add_argument('--seconds', type=float, default=0, help='Total run time across connections. 0 runs until Ctrl+C')

    managed = p.add_argument_group('Managed mode')
    managed.add_argument('--api-url', help='Final HTTPS API base URL, including the prefix if applicable')
    managed.add_argument('--login', help='Login of the account that owns the device')
    managed.add_argument('--api-cafile', type=Path, help='Optional CA for a privately issued API certificate')

    static = p.add_argument_group('Static mode')
    static.add_argument('--host', help='Certificate-matching MQTT host (default: 10.17.48.129)')
    static.add_argument('--mqtt-port', type=int, help='MQTT/TLS port (default: 8883)')
    static.add_argument('--username', help='Static MQTT username (default: gateway-demo)')
    return p


def validate_options(p, args):
    try:
        topics(args.device_id)
    except ValueError as error:
        p.error(str(error))
    if not math.isfinite(args.seconds) or args.seconds < 0:
        p.error('--seconds must be finite and nonnegative')
    if args.mqtt_port is not None and not 1 <= args.mqtt_port <= 65535:
        p.error('--mqtt-port must be between 1 and 65535')
    if args.mode == 'managed' and (not args.api_url or not args.login or not args.login.strip()):
        p.error('--mode managed requires --api-url and --login')
    if args.mode != 'managed' and any(value is not None for value in (args.api_url, args.login, args.api_cafile)):
        p.error('--api-url, --login and --api-cafile require --mode managed')
    if args.mode != 'static' and any(value is not None for value in (args.host, args.mqtt_port, args.username)):
        p.error('--host, --mqtt-port and --username require --mode static')


def prompt_password(prompt):
    try:
        with warnings.catch_warnings():
            # In a redirected terminal, getpass can fall back to visible input.
            warnings.simplefilter('error', GetPassWarning)
            return getpass(prompt)
    except (GetPassWarning, EOFError):
        raise AccountError('Use an interactive terminal that can hide password entry.') from None


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    configuring_alignment = (args.set_heading_offset is not None or args.show_heading_offset or args.reset_heading_offset)
    if args.mode is None and not args.dry_run and not configuring_alignment:
        args.mode = 'static'
    validate_options(p, args)
    try:
        if args.set_heading_offset is not None:
            offset = set_offset(args.device_id, args.set_heading_offset)
        else:
            if args.reset_heading_offset:
                reset_offset(args.device_id)
            offset = load_offset(args.device_id)
    except ValueError as error:
        p.error(str(error))
    except OSError:
        p.error('Could not access the local heading alignment settings.')
    if configuring_alignment:
        print(f'{args.device_id} heading offset: {offset:+g} degrees')
        return 0

    try:
        import serial
        if not args.dry_run:
            from mqtt_transport import GatewayConnection
    except ImportError:
        p.error('Install dependencies with python -m pip install -r requirements.txt')

    try:
        if args.dry_run:
            run_stream(args, None, str(uuid.uuid4()), serial.Serial, stop_time(args.seconds), heading_offset=offset)
            return 0

        if not args.cafile.is_file():
            p.error('MQTT CA certificate not found. Use --cafile to specify the broker CA certificate.')
        ssl.create_default_context(cafile=str(args.cafile))

        if args.mode == 'managed':
            api = AccountApi(args.api_url, args.api_cafile)
            session = api.sign_in(args.login.strip(), prompt_password('Account password: '))

            def acquire_credentials():
                return api.publisher_session(session, args.device_id)
        else:
            static_credentials = BrokerCredentials(
                host=args.host or '10.17.48.129',
                port=args.mqtt_port or 8883,
                username=args.username or 'gateway-demo',
                password=prompt_password('Static MQTT password: '),
            )

            def acquire_credentials():
                return static_credentials

        return run_gateway(args, acquire_credentials, serial.Serial, GatewayConnection, heading_offset=offset)
    except KeyboardInterrupt:
        return 0
    except AccountServiceUnavailable as error:
        print(f'ACCOUNT API UNAVAILABLE | {error}', file=sys.stderr)
    except AccountError as error:
        print(f'ACCOUNT ERROR | {error}', file=sys.stderr)
    except GatewayClockError as error:
        print(f'ERROR | {error}', file=sys.stderr)
    except (OSError, ValueError):
        print('CONFIGURATION ERROR | Check the serial port and the TLS CA files.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
