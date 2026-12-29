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
import secrets
from typing import Protocol

from .config import Settings, _valid_topic_segment

REPORT_LOCATION_PAYLOAD = json.dumps({"_type": "cmd", "action": "reportLocation"})


class MqttPublishError(ValueError):
    """The command could not be published. Message is meant for the agent.

    ``publish_state`` distinguishes what is actually known:
    ``"not_sent"`` -- publish was never attempted (bad topic, connect refused,
    paho missing), so the command definitely did not go out;
    ``"unknown"`` -- publish was attempted but the QoS 1 PUBACK was lost, so
    the broker (and possibly the device) may have accepted it. Callers must
    not claim either "sent" or "not sent" for the unknown case, and must not
    auto-retry it.
    Never includes credentials.
    """

    def __init__(self, message: str, *, publish_state: str = "not_sent"):
        super().__init__(message)
        if publish_state not in ("not_sent", "unknown"):
            raise ValueError(f"bad publish_state {publish_state!r}")
        self.publish_state = publish_state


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

        # Unique client id per one-shot connection: concurrent requests to
        # different devices (allowed by the per-device locks) must not take
        # over each other's MQTT session. The configured id is a prefix;
        # broker ACLs should key on the username or this prefix, not an
        # exact client id.
        client_id = f"{s.mqtt_client_id[:40]}-{secrets.token_hex(4)}"
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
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
        publish_attempted = False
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
            publish_attempted = True
            info = client.publish(topic, REPORT_LOCATION_PAYLOAD, qos=1, retain=False)
            info.wait_for_publish(timeout=max(5.0, s.timeout))
            if not info.is_published():
                raise MqttPublishError(
                    "The MQTT broker did not acknowledge the reportLocation command "
                    f"on {topic} (QoS 1 PUBACK not received), so whether it was "
                    "accepted is unknown.",
                    publish_state="unknown",
                )
        except MqttPublishError:
            raise
        except Exception as exc:
            if publish_attempted:
                # A failure after publish does not prove the broker or device
                # never saw the command.
                raise MqttPublishError(
                    f"Publishing reportLocation to {topic} failed after the publish "
                    f"was attempted ({exc}); whether it was accepted is unknown.",
                    publish_state="unknown",
                ) from exc
            raise MqttPublishError(
                f"Publishing reportLocation to {topic} failed before the publish "
                f"was attempted ({exc}); the command was not sent."
            ) from exc
        finally:
            try:
                client.loop_stop()
            finally:
                client.disconnect()
