"""One-shot MQTT publisher for the OwnTracks ``reportLocation`` command.

This is the only place the server talks MQTT, and it only ever publishes a
single command message: ``{"_type": "cmd", "action": "reportLocation"}`` to
``<prefix>/<user>/<device>/cmd`` at QoS 1, non-retained. QoS 1 means the
*broker* acknowledged the message; it does not mean the phone received it,
let alone acted on it. Callers must verify the effect in the Recorder and
must not treat a successful publish as a device heartbeat.

There is no persistent connection and no heartbeat: each request opens a
connection, publishes, waits for the broker PUBACK, and disconnects.
"""

from __future__ import annotations

import asyncio
import json
from typing import Protocol

from .config import Settings, _valid_topic_segment

REPORT_LOCATION_PAYLOAD = json.dumps({"_type": "cmd", "action": "reportLocation"})


class MqttPublishError(ValueError):
    """The command could not be published. Message is meant for the agent.

    Never includes credentials.
    """


class ReportLocationPublisher(Protocol):
    async def publish_report_location(self, user: str, device: str) -> str:
        """Publish reportLocation; return the topic used. Raise on failure."""
        ...


def command_topic(settings: Settings, user: str, device: str) -> str:
    if not _valid_topic_segment(user) or not _valid_topic_segment(device):
        raise MqttPublishError(
            f"User/device {user!r}/{device!r} cannot be used in an MQTT topic; not publishing."
        )
    return f"{settings.mqtt_topic_prefix}/{user}/{device}/cmd"


class MqttCommandPublisher:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def publish_report_location(self, user: str, device: str) -> str:
        topic = command_topic(self.settings, user, device)
        # paho is blocking; keep it off the event loop.
        await asyncio.to_thread(self._publish_sync, topic)
        return topic

    def _publish_sync(self, topic: str) -> None:
        s = self.settings
        try:
            import paho.mqtt.client as mqtt
        except ImportError as exc:  # pragma: no cover - dependency declared in pyproject
            raise MqttPublishError(
                "paho-mqtt is not installed, so reportLocation cannot be published."
            ) from exc

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=s.mqtt_client_id,
            protocol=mqtt.MQTTv311,
        )
        if s.mqtt_username:
            client.username_pw_set(s.mqtt_username, s.mqtt_password)
        if s.mqtt_tls:
            client.tls_set()
        import threading

        connected = threading.Event()
        connect_rc: list[object] = []

        def _on_connect(_client, _userdata, _flags, reason_code, _properties=None):
            connect_rc.append(reason_code)
            connected.set()

        client.on_connect = _on_connect
        try:
            client.connect(s.mqtt_host, s.mqtt_port, keepalive=30)
        except Exception as exc:
            raise MqttPublishError(
                f"Could not connect to the MQTT broker at {s.mqtt_host}:{s.mqtt_port}: {exc}"
            ) from exc
        try:
            client.loop_start()
            if not connected.wait(timeout=max(5.0, s.timeout)):
                raise MqttPublishError(
                    f"The MQTT broker at {s.mqtt_host}:{s.mqtt_port} did not answer the connect."
                )
            rc = connect_rc[0] if connect_rc else None
            if rc is not None and int(getattr(rc, "value", rc)) != 0:
                raise MqttPublishError(
                    f"The MQTT broker refused the connection (reason code {rc}). "
                    "Check OWNTRACKS_MQTT_USERNAME / OWNTRACKS_MQTT_PASSWORD."
                )
            info = client.publish(topic, REPORT_LOCATION_PAYLOAD, qos=1, retain=False)
            info.wait_for_publish(timeout=max(5.0, s.timeout))
            if not info.is_published():
                raise MqttPublishError(
                    "The MQTT broker did not acknowledge the reportLocation command "
                    f"on {topic} (QoS 1 PUBACK not received)."
                )
        except MqttPublishError:
            raise
        except Exception as exc:
            raise MqttPublishError(f"Publishing reportLocation to {topic} failed: {exc}") from exc
        finally:
            try:
                client.loop_stop()
            finally:
                client.disconnect()
