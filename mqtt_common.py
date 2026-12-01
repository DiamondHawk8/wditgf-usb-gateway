"""Small, synchronous MQTT 5 wrapper. Passwords are prompted, never logged."""
import argparse
from collections import deque
from datetime import datetime, timezone
import json
import math
import re
import ssl
import time
import uuid

import paho.mqtt.client as mqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from heading_contract import DEVICE, STALE_SECONDS, presence, topics, utc_now

TELEMETRY, STATUS = topics(DEVICE)


def encode(payload):
    return json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()


def sample(session, seq, heading):
    return dict(schema_version=1, device_id=DEVICE, session_id=session, seq=seq,
                measured_at=utc_now(), heading_deg=heading,
                heading_reference="magnetic", source="simulator", status="ok")


def arguments(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--host", default="10.17.48.129")
    parser.add_argument("--port", type=int, default=8883)
    parser.add_argument("--cafile", default="ca.crt")
    return parser


class AuthenticationRejected(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(f"MQTT connection rejected: {reason}")


class Connection:
    """No background thread: callbacks run only while pump() is called."""
    def __init__(self, args, username=None, password=None, will=None, *, client_id=None, will_topic=STATUS):
        self.args = args
        self.connack = None
        self.connected = False
        self.disconnect_reason = None
        self.messages = deque(maxlen=2000)
        self.pubacks = {}
        self.subacks = {}
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=client_id or "swen549-" + uuid.uuid4().hex[:16],
                                  protocol=mqtt.MQTTv5, reconnect_on_failure=False)
        context = ssl.create_default_context(cafile=args.cafile)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.client.tls_set_context(context)
        if username is not None:
            self.client.username_pw_set(username, password)
        if will is not None:
            self.client.will_set(will_topic, encode(will), qos=1, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = lambda c, u, msg: self.messages.append(msg)
        self.client.on_publish = lambda c, u, mid, reason, props: self.pubacks.__setitem__(mid, reason)
        self.client.on_subscribe = lambda c, u, mid, reasons, props: self.subacks.__setitem__(mid, reasons)

    def _on_connect(self, client, userdata, flags, reason, properties):
        self.connack = reason
        self.connected = not reason.is_failure

    def _on_disconnect(self, client, userdata, flags, reason, properties):
        self.connected = False
        self.disconnect_reason = reason

    def open(self):
        props = Properties(PacketTypes.CONNECT)
        props.SessionExpiryInterval = 0
        self.client.connect(self.args.host, self.args.port, keepalive=10,
                            clean_start=True, properties=props)
        self.wait(lambda: self.connack is not None, check_connected=False)
        if self.connack.is_failure:
            self.close()
            raise AuthenticationRejected(self.connack)
        return self

    def pump(self, timeout=0.05):
        result = self.client.loop(timeout=timeout)
        if self.connack is not None and self.connack.is_failure:
            return  # open() reports the explicit CONNACK denial, not a network error.
        if result not in (mqtt.MQTT_ERR_SUCCESS, mqtt.MQTT_ERR_NO_CONN):
            raise ConnectionError(f"MQTT loop: {mqtt.error_string(result)}")

    def wait(self, predicate, timeout=8.0, check_connected=True):
        deadline = time.monotonic() + timeout
        while not predicate():
            self.pump()
            if predicate():
                return
            if check_connected and not self.connected:
                raise ConnectionError(f"Broker disconnected: {self.disconnect_reason}")
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for MQTT acknowledgment")

    def subscribe(self, topic):
        result, mid = self.client.subscribe(topic, qos=1)
        if result != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(mqtt.error_string(result))
        self.wait(lambda: mid in self.subacks)
        return self.subacks.pop(mid)

    def publish(self, topic, payload, retain=False, expiry=None):
        props = Properties(PacketTypes.PUBLISH)
        props.PayloadFormatIndicator = 1
        props.ContentType = "application/json"
        if expiry is not None:
            props.MessageExpiryInterval = expiry
        info = self.client.publish(topic, encode(payload), qos=1, retain=retain, properties=props)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(mqtt.error_string(info.rc))
        self.wait(lambda: info.mid in self.pubacks)
        return self.pubacks.pop(info.mid)

    def publish_allowed(self, *args, **kwargs):
        reason = self.publish(*args, **kwargs)
        if reason.is_failure:
            raise PermissionError(f"Publish rejected: {reason}")
        return reason

    def close(self):
        self.client.disconnect()
        # disconnect() flushes the small DISCONNECT packet in this synchronous mode.


def validate_sample(payload):
    """Return sample age; reject malformed or misleading measurements."""
    if not isinstance(payload, dict):
        raise ValueError("JSON must be an object")
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        raise ValueError("unsupported schema_version")
    if payload.get("device_id") != DEVICE:
        raise ValueError("device_id does not match subscribed topic")
    uuid.UUID(payload["session_id"])
    if type(payload.get("seq")) is not int or payload["seq"] < 0:
        raise ValueError("seq must be a nonnegative integer")
    if payload.get("heading_reference") != "magnetic":
        raise ValueError("unsupported heading reference")
    if payload.get("source") not in ("simulator", "usb_gateway", "ble_gateway"):
        raise ValueError("unknown source")
    status = payload.get("status")
    if status not in ("ok", "uncalibrated", "sensor_error"):
        raise ValueError("invalid sensor status")
    heading = payload.get("heading_deg")
    if status == "ok":
        if type(heading) not in (int, float) or not math.isfinite(heading) or not 0 <= heading < 360:
            raise ValueError("heading_deg must be finite and in [0, 360)")
    elif heading is not None:
        raise ValueError("unusable measurements must have heading_deg=null")
    stamp = payload["measured_at"]
    if not isinstance(stamp, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", stamp):
        raise ValueError("measured_at must be UTC in YYYY-MM-DDTHH:MM:SS.sssZ format")
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    age = (datetime.now(timezone.utc) - when).total_seconds()
    if age < -2:
        raise ValueError("timestamp is over two seconds in the future; check clocks")
    return age
