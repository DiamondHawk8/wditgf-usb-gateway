"""Synchronous MQTT 5 publishing with bounded acknowledgment waits."""
import paho.mqtt.client as mqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from mqtt_common import Connection, encode


class GatewayConnection(Connection):
    def wait(self, predicate, timeout=2.0, check_connected=True):
        return super().wait(predicate, timeout, check_connected)

    def publish(self, topic, payload, retain=False, expiry=None):
        props = Properties(PacketTypes.PUBLISH)
        props.PayloadFormatIndicator = 1
        props.ContentType = 'application/json'
        if expiry is not None:
            props.MessageExpiryInterval = expiry
        info = self.client.publish(topic, encode(payload), qos=1, retain=retain, properties=props)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError(mqtt.error_string(info.rc))
        self.wait(lambda: info.mid in self.pubacks)
        return self.pubacks.pop(info.mid)
