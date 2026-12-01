"""Read authorized headings; reject old, duplicated, malformed, or unusable readings."""
from getpass import getpass
import json
import time
from mqtt_common import Connection, STATUS, STALE_SECONDS, TELEMETRY, arguments, validate_sample


def main():
    args = arguments(__doc__).parse_args()
    conn = Connection(args, "viewer-demo", getpass("MQTT password for viewer-demo: "))
    session, seq = None, -1
    retired_sessions = set()
    freshest_timestamp = ""
    fresh_until = 0.0
    stale = True
    next_debug = 0.0
    try:
        conn.open()
        for topic in (TELEMETRY, STATUS):
            reasons = conn.subscribe(topic)
            if any(reason.is_failure for reason in reasons):
                raise PermissionError(f"Subscription rejected: {topic}: {reasons}")
        print("Connected with verified TLS. WAITING for a fresh heading...", flush=True)
        while True:
            conn.pump()
            if not conn.connected:
                raise ConnectionError("DISCONNECTED: broker unavailable; heading is not live")
            while conn.messages:
                message = conn.messages.popleft()
                try:
                    payload = json.loads(message.payload)
                    if message.topic == STATUS:
                        if not isinstance(payload, dict):
                            raise ValueError("status must be an object")
                        if payload.get("schema_version") != 1 or payload.get("device_id") != "demo-001":
                            raise ValueError("invalid status identity")
                        print(f"STATUS {payload.get('state')} reason={payload.get('reason')} "
                              f"retained={message.retain} timestamp={payload.get('timestamp')} "
                              "(availability only; fresh telemetry determines LIVE)", flush=True)
                        if payload.get("session_id") == session and payload.get("state") == "offline":
                            fresh_until = 0
                        continue
                    age = validate_sample(payload)
                    if message.retain:
                        raise ValueError("retained telemetry is forbidden by this contract")
                    if age >= STALE_SECONDS:
                        raise ValueError("reading already stale on arrival")
                    incoming = payload["session_id"]
                    if incoming in retired_sessions:
                        continue
                    if incoming != session:
                        if payload["measured_at"] < freshest_timestamp:
                            continue
                        if session is not None:
                            retired_sessions.add(session)
                        session, seq = incoming, -1
                    if payload["seq"] <= seq:
                        continue  # QoS 1 may produce duplicates; they don't refresh freshness.
                    if payload["measured_at"] < freshest_timestamp:
                        raise ValueError("measurement time moved backwards")
                    seq = payload["seq"]
                    freshest_timestamp = payload["measured_at"]
                    if payload["status"] != "ok":
                        fresh_until = 0
                        print(f"UNUSABLE: {payload['status']}", flush=True)
                        continue
                    fresh_until = time.monotonic() + min(STALE_SECONDS, STALE_SECONDS - age)
                    stale = False
                    print(f"LIVE seq={seq:5d} heading={payload['heading_deg']:6.2f} deg "
                          f"age={max(age, 0):.2f}s source={payload['source']} session={session[:8]}", flush=True)
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    print(f"IGNORED: {exc}", flush=True)
            if not stale and time.monotonic() >= fresh_until:
                print("STALE / UNAVAILABLE: no fresh usable heading. Last heading must not be treated as live.", flush=True)
                stale = True

    except KeyboardInterrupt:
        print("Viewer stopped.", flush=True)
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", flush=True)
        raise SystemExit(1)
