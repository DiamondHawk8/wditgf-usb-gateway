"""Topic names and timestamps shared by the gateway and its static MQTT tools."""
from datetime import datetime, timezone
import re


DEVICE = 'demo-001'
STALE_SECONDS = 3.0
DEVICE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}')


def topics(device_id):
    if not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id):
        raise ValueError('Device ID must be 1 to 64 letters, digits, underscores or hyphens and begin with a letter or digit.')
    base = f'heading/v1/devices/{device_id}'
    return base + '/telemetry', base + '/status'


def stamp(when):
    return when.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def utc_now():
    return stamp(datetime.now(timezone.utc))


def presence(session, state, reason, timestamp=True, *, device_id=DEVICE):
    return dict(schema_version=1, device_id=device_id, session_id=session,
                state=state, reason=reason, timestamp=utc_now() if timestamp else None)
