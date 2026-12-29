"""Primary devices, named places, freshness, and request_fresh_location."""

import asyncio
import json
import sys
import types
from zoneinfo import ZoneInfo

import httpx
import pytest

from fake_recorder import HOME, NOW, OFFICE, FakeRecorder, _rec, as_httpx_handler
from owntracks_mcp import geo
from owntracks_mcp.client import RecorderClient
from owntracks_mcp.config import ConfigError, Place, Settings, recorder_env
from owntracks_mcp.mqtt_cmd import (
    REPORT_LOCATION_PAYLOAD,
    MqttCommandPublisher,
    MqttPublishError,
    command_topic,
)
from owntracks_mcp.reminders import ReminderStore
from owntracks_mcp.service import OwnTracksService

NOW_TS = int(NOW.timestamp())


class FakePublisher:
    """Records publishes; optionally installs a new Recorder fix per publish."""

    def __init__(self, fake, on_publish=None, error=None):
        self.fake = fake
        self.on_publish = on_publish
        self.error = error
        self.calls = []

    async def publish_report_location(self, user, device):
        self.calls.append((user, device))
        if self.error:
            raise self.error
        if self.on_publish:
            self.on_publish(self.fake, user, device)
        return f"owntracks/{user}/{device}/cmd"


def make(publisher=None, store=None, **overrides):
    fake = FakeRecorder()
    settings = Settings(url="http://recorder.test", timezone=ZoneInfo("Europe/Berlin"), **overrides)
    client = RecorderClient(settings, transport=httpx.MockTransport(as_httpx_handler(fake)))
    mono = [1000.0]

    async def sleeper(seconds):
        mono[0] += seconds

    svc = OwnTracksService(
        settings,
        client,
        clock=lambda: NOW,
        store=store,
        publisher=publisher or FakePublisher(fake),
        sleeper=sleeper,
        monotonic=lambda: mono[0],
    )
    return fake, svc, mono


def allowed(**overrides):
    base = dict(
        report_location_allow=frozenset({("nico", "pixel")}),
        mqtt_enabled=True,
        mqtt_host="mqtt.test",
        mqtt_identity_map={("nico", "pixel"): ("nico", "pixel")},
        report_location_poll_interval_s=1,
    )
    base.update(overrides)
    return base


# -- configuration ------------------------------------------------------------


def test_defaults_are_off_and_empty_allowlist_means_nobody():
    s = Settings.from_env({"OWNTRACKS_URL": "http://x"})
    assert s.mqtt_enabled is False
    assert s.report_location_allow == frozenset()
    assert not s.report_location_allowed("nico", "pixel")
    assert s.primary_devices == {} and s.places == {}


def test_config_parses_primary_places_allowlist_and_mqtt():
    s = Settings.from_env({
        "OWNTRACKS_URL": "http://x",
        "OWNTRACKS_PRIMARY_DEVICES_JSON": '{"Anna": "iphone"}',
        "OWNTRACKS_PLACES_JSON": '{"home": {"lat": 51.96, "lon": 7.62, "radius_m": 200},'
        ' "school": {"lat": 51.95, "lon": 7.60}}',
        "OWNTRACKS_REPORT_LOCATION_ALLOW": "nico/pixel, anna/*",
        "OWNTRACKS_MQTT_IDENTITY_MAP_JSON": '{"amalash/ipad-pro": "amalash/iPad Pro"}',
        "OWNTRACKS_MQTT_ENABLED": "true",
        "OWNTRACKS_MQTT_HOST": "mqtt.test",
        "OWNTRACKS_MQTT_USERNAME": "cmd",
        "OWNTRACKS_MQTT_PASSWORD": "mqtt-secret",
    })
    assert s.primary_device_for("ANNA") == "iphone"
    assert s.place_named("HOME").radius_m == 200
    assert s.place_named("school").radius_m == 150  # default
    # Allowlist matches the exact MQTT identity, case-sensitively.
    assert s.report_location_allowed("nico", "pixel")
    assert not s.report_location_allowed("NICO", "Pixel")
    assert s.report_location_allowed("anna", "anything")
    assert s.report_location_target("amalash", "ipad-pro") == ("amalash", "iPad Pro")
    assert s.report_location_target("AMALASH", "IPAD-PRO") == ("amalash", "iPad Pro")
    assert s.report_location_target("amalash", "iphone") is None
    assert not s.report_location_allowed("bob", "pixel")


@pytest.mark.parametrize("env", [
    {"OWNTRACKS_PRIMARY_DEVICES_JSON": "not json"},
    {"OWNTRACKS_PRIMARY_DEVICES_JSON": '["anna"]'},
    {"OWNTRACKS_PRIMARY_DEVICES_JSON": '{"anna": ""}'},
    {"OWNTRACKS_PLACES_JSON": '{"home": {"lat": 999, "lon": 0}}'},
    {"OWNTRACKS_PLACES_JSON": '{"home": {"lat": 1}}'},
    {"OWNTRACKS_PLACES_JSON": '{"home": {"lat": 1, "lon": 2, "radius_m": 1}}'},
    {"OWNTRACKS_REPORT_LOCATION_ALLOW": "*"},
    {"OWNTRACKS_REPORT_LOCATION_ALLOW": "*/pixel"},
    {"OWNTRACKS_REPORT_LOCATION_ALLOW": "nico"},
    {"OWNTRACKS_REPORT_LOCATION_ALLOW": "nico/pi#xel"},
    {"OWNTRACKS_MQTT_ENABLED": "true"},  # no host
    {"OWNTRACKS_MQTT_ENABLED": "maybe", "OWNTRACKS_MQTT_HOST": "h"},
    {"OWNTRACKS_MQTT_PASSWORD": "secret-without-user"},
    {"OWNTRACKS_REPORT_LOCATION_ALLOW": "anna/iPhone, anna/iphone"},  # case collision
    {"OWNTRACKS_MQTT_IDENTITY_MAP_JSON": '{"a/b": "a/B", "a/c": "a/b"}'},  # colliding targets
    {"OWNTRACKS_MQTT_IDENTITY_MAP_JSON": '{"a/b": "a/b", "a/c": "a/b"}'},  # duplicate target
    {"OWNTRACKS_MQTT_IDENTITY_MAP_JSON": '{"a/b": "a/*"}'},
    {"OWNTRACKS_MQTT_IDENTITY_MAP_JSON": '{"ab": "a/b"}'},
])
def test_config_rejects_bad_values(env):
    with pytest.raises(ConfigError):
        Settings.from_env({"OWNTRACKS_URL": "http://x", **env})


def test_recorder_env_never_persists_mqtt_password():
    env = recorder_env({
        "OWNTRACKS_URL": "http://x",
        "OWNTRACKS_PASSWORD": "recorder-secret",
        "OWNTRACKS_MQTT_ENABLED": "true",
        "OWNTRACKS_MQTT_HOST": "mqtt.test",
        "OWNTRACKS_MQTT_USERNAME": "cmd-user",
        "OWNTRACKS_MQTT_PASSWORD": "mqtt-secret",
        "OWNTRACKS_REPORT_LOCATION_ALLOW": "nico/pixel",
        "OWNTRACKS_PLACES_JSON": "{}",
        "UNRELATED": "nope",
    })
    assert "mqtt-secret" not in json.dumps(env)
    assert not any(k.startswith(("OWNTRACKS_MQTT_", "OWNTRACKS_REPORT_LOCATION_")) for k in env)
    # The checker still gets what it needs to read the Recorder.
    assert env["OWNTRACKS_URL"] == "http://x"
    assert env["OWNTRACKS_PASSWORD"] == "recorder-secret"


# -- freshness and places -------------------------------------------------------


@pytest.mark.parametrize("age,expected", [
    (None, "unknown"), (0, "fresh"), (300, "fresh"), (301, "recent"),
    (3600, "recent"), (3601, "stale"), (-60, "fresh"), (-3600, "unknown"),
])
def test_freshness_thresholds(age, expected):
    assert geo.freshness(age) == expected


@pytest.mark.parametrize("distance,acc,expected", [
    (0, 12, "inside"), (138, 12, "inside"), (140, 12, "uncertain"),
    (150, 12, "uncertain"), (163, 12, "outside"), (10_000, 12, "outside"),
    (0, None, "uncertain"), (0, -5, "uncertain"), (0, float("nan"), "uncertain"),
    (0, float("inf"), "uncertain"),
])
def test_place_status_honours_accuracy(distance, acc, expected):
    assert geo.place_status(distance, 150, acc) == expected


async def test_last_location_reports_freshness_and_places():
    places = {
        "home": Place("home", *HOME, 150),
        "office": Place("office", *OFFICE, 150),
        # ~150 m north of the office: the accuracy circle straddles the edge.
        "edge": Place("edge", OFFICE[0] + 0.00135, OFFICE[1], 150),
    }
    _, svc, _ = make(places=places)
    loc = (await svc.last_location("nico"))["locations"][0]
    assert loc["freshness"] == "stale"  # nico's last fix is 3 h old
    by_name = {p["name"]: p["status"] for p in loc["places"]}
    assert by_name == {"office": "inside", "edge": "uncertain", "home": "outside"}
    assert loc["at_places"] == ["office"]

    listed = await svc.list_places()
    assert [p["name"] for p in listed["places"]] == ["edge", "home", "office"]


async def test_list_places_empty_is_honest():
    _, svc, _ = make()
    out = await svc.list_places()
    assert out["places"] == [] and "OWNTRACKS_PLACES_JSON" in out["note"]


async def test_distance_to_named_place():
    _, svc, _ = make(places={"office": Place("office", *OFFICE, 150)})
    out = await svc.distance(user="nico", place="Office")
    assert out["target"] == "office"
    assert out["results"][0]["distance_km"] == 0
    assert out["results"][0]["position_freshness"] == "stale"
    with pytest.raises(ValueError, match="Unknown place"):
        await svc.distance(user="nico", place="moon")


# -- primary devices --------------------------------------------------------------


async def test_primary_device_represents_person():
    _, svc, _ = make(primary_devices={"anna": "iphone"})
    locs = (await svc.last_location("anna"))["locations"]
    assert [(loc["device"], loc["is_primary"]) for loc in locs] == [("iphone", True)]

    everyone = (await svc.last_location())["locations"]
    assert {(loc["user"], loc["device"]) for loc in everyone} == {
        ("anna", "iphone"), ("nico", "pixel"),
    }

    devices = await svc.list_devices()
    anna = next(u for u in devices["users"] if u["user"] == "anna")
    assert anna["primary_device"] == "iphone"

    # History no longer needs a device choice for anna.
    hist = await svc.history("anna", None, "today", None)
    assert hist["device"] == "iphone"


async def test_explicit_device_overrides_primary():
    _, svc, _ = make(primary_devices={"anna": "iphone"})
    locs = (await svc.last_location("anna", "ipad"))["locations"]
    assert [(loc["device"], loc["is_primary"]) for loc in locs] == [("ipad", False)]


async def test_unknown_primary_device_is_a_config_error():
    _, svc, _ = make(primary_devices={"anna": "watch"})
    with pytest.raises(ValueError, match="OWNTRACKS_PRIMARY_DEVICES_JSON"):
        await svc.last_location("anna")


# -- request_fresh_location --------------------------------------------------------


async def test_request_denied_when_allowlist_empty():
    fake, svc, _ = make(
        mqtt_enabled=True, mqtt_host="mqtt.test",
        mqtt_identity_map={("nico", "pixel"): ("nico", "pixel")},
    )
    out = await svc.request_fresh_location("nico", "pixel")
    assert out["outcome"] == "not_allowlisted"
    assert out["request_sent"] is False and out["verified"] is False
    assert svc.publisher.calls == []


async def test_request_denied_when_mqtt_disabled():
    fake, svc, _ = make(
        report_location_allow=frozenset({("nico", "pixel")}),
        mqtt_identity_map={("nico", "pixel"): ("nico", "pixel")},
    )
    out = await svc.request_fresh_location("nico", "pixel")
    assert out["outcome"] == "mqtt_disabled"
    assert out["request_sent"] is False
    assert svc.publisher.calls == []


async def test_request_already_fresh_short_circuits():
    # anna/iphone's fix is 120 s old: fresh, so no command is sent.
    _, svc, _ = make(
        report_location_allow=frozenset({("anna", "*")}),
        mqtt_enabled=True, mqtt_host="mqtt.test",
        mqtt_identity_map={("anna", "iphone"): ("anna", "iphone")},
    )
    out = await svc.request_fresh_location("anna", "iphone")
    assert out["outcome"] == "already_fresh"
    assert out["request_sent"] is False and out["verified"] is False
    assert out["location"]["freshness"] == "fresh"
    assert svc.publisher.calls == []


async def test_request_verified_by_requested_trigger():
    def respond(fake, user, device):
        # t="r" fix, timestamped slightly before our send time (clock skew):
        # the requested trigger is what verifies it.
        fake.last[(user, device)] = _rec(NOW_TS - 10, *HOME, user, device, t="r")

    fake = FakeRecorder()
    _, svc, _ = make(publisher=FakePublisher(fake, respond), **allowed())
    svc.client = RecorderClient(
        svc.settings, transport=httpx.MockTransport(as_httpx_handler(fake))
    )
    out = await svc.request_fresh_location("nico", wait_seconds=5)
    assert out["outcome"] == "verified" and out["verified"] is True
    assert out["verification"] == "requested_trigger"
    assert out["request_sent"] is True
    assert svc.publisher.calls == [("nico", "pixel")]


async def test_request_verified_by_post_request_fix():
    def respond(fake, user, device):
        fake.last[(user, device)] = _rec(NOW_TS + 5, *HOME, user, device, t="p")

    fake = FakeRecorder()
    _, svc, _ = make(publisher=FakePublisher(fake, respond), **allowed())
    svc.client = RecorderClient(
        svc.settings, transport=httpx.MockTransport(as_httpx_handler(fake))
    )
    out = await svc.request_fresh_location("nico", wait_seconds=5)
    assert out["outcome"] == "verified"
    assert out["verification"] == "post_request_fix_observed"


async def test_request_timeout_is_honestly_unverified():
    def late_old_fix(fake, user, device):
        # A fix generated before the request, arriving late: not verification.
        baseline = fake.last[(user, device)]["tst"]
        fake.last[(user, device)] = _rec(baseline + 60, *HOME, user, device, t="p")

    fake = FakeRecorder()
    _, svc, _ = make(publisher=FakePublisher(fake, late_old_fix), **allowed())
    svc.client = RecorderClient(
        svc.settings, transport=httpx.MockTransport(as_httpx_handler(fake))
    )
    out = await svc.request_fresh_location("nico", wait_seconds=3)
    assert out["outcome"] == "timeout_unverified"
    assert out["request_sent"] is True and out["verified"] is False
    assert "does not prove the device is offline" in out["note"]
    assert out["location"]["freshness"] == "stale"


async def test_request_publish_failure_and_rate_limit():
    fake = FakeRecorder()
    publisher = FakePublisher(fake, error=MqttPublishError("broker unreachable"))
    _, svc, _ = make(publisher=publisher, **allowed())
    svc.client = RecorderClient(
        svc.settings, transport=httpx.MockTransport(as_httpx_handler(fake))
    )
    out = await svc.request_fresh_location("nico", wait_seconds=0)
    assert out["outcome"] == "publish_failed"
    assert out["request_sent"] is False and out["verified"] is False

    # A second attempt right away is rate-limited, even after a failure.
    out2 = await svc.request_fresh_location("nico", wait_seconds=0)
    assert out2["outcome"] == "rate_limited"
    assert out2["retry_after_seconds"] > 0
    assert len(publisher.calls) == 1


async def test_request_lock_serializes_concurrent_calls():
    fake = FakeRecorder()

    class SlowPublisher(FakePublisher):
        async def publish_report_location(self, user, device):
            await asyncio.sleep(0.05)
            fake.last[(user, device)] = _rec(NOW_TS, *HOME, user, device, t="r")
            return await super().publish_report_location(user, device)

    publisher = SlowPublisher(fake)
    _, svc, _ = make(publisher=publisher, **allowed())
    svc.client = RecorderClient(
        svc.settings, transport=httpx.MockTransport(as_httpx_handler(fake))
    )
    first, second = await asyncio.gather(
        svc.request_fresh_location("nico", wait_seconds=5),
        svc.request_fresh_location("nico", wait_seconds=5),
    )
    assert {first["outcome"], second["outcome"]} == {"verified", "already_fresh"}
    assert len(publisher.calls) == 1  # only one command was ever sent


async def test_status_has_no_secrets_and_no_fake_heartbeat():
    _, svc, _ = make(**allowed(mqtt_password="mqtt-secret"))
    status = await svc.status()
    assert "mqtt-secret" not in json.dumps(status)
    assert status["report_location"]["mqtt_enabled"] is True
    assert status["report_location"]["allowlist_entries"] == 1
    assert not any("online" in k or "heartbeat" in k for k in json.dumps(status).split('"'))


# -- MQTT publisher -----------------------------------------------------------------


def test_command_topic_and_payload():
    s = Settings(url="http://x", mqtt_topic_prefix="owntracks")
    assert command_topic(s, "nico", "pixel") == "owntracks/nico/pixel/cmd"
    assert json.loads(REPORT_LOCATION_PAYLOAD) == {"_type": "cmd", "action": "reportLocation"}
    with pytest.raises(MqttPublishError):
        command_topic(s, "nico", "pi#xel")


def test_mqtt_publish_is_qos1_non_retained(monkeypatch):
    published = {}

    class FakeInfo:
        def wait_for_publish(self, timeout=None):
            published["wait_timeout"] = timeout

        def is_published(self):
            return True

    class FakeClient:
        def __init__(self, *args, **kwargs):
            published["client_kwargs"] = kwargs
            self.on_connect = None

        def username_pw_set(self, username, password):
            published["auth"] = (username, password)

        def connect(self, host, port, keepalive=0):
            published["connect"] = (host, port)

        def loop_start(self):
            self.on_connect(self, None, None, 0, None)

        def publish(self, topic, payload, qos=0, retain=False):
            published["publish"] = (topic, payload, qos, retain)
            return FakeInfo()

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    fake_mqtt = types.ModuleType("paho.mqtt.client")
    fake_mqtt.Client = FakeClient
    fake_mqtt.CallbackAPIVersion = types.SimpleNamespace(VERSION2=2)
    fake_mqtt.MQTTv311 = 4
    for name in ("paho", "paho.mqtt", "paho.mqtt.client"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["paho.mqtt.client"] = fake_mqtt

    settings = Settings(
        url="http://x", mqtt_enabled=True, mqtt_host="mqtt.test", mqtt_port=1883,
        mqtt_username="cmd", mqtt_password="mqtt-secret",
    )
    publisher = MqttCommandPublisher(settings)
    topic = asyncio.run(publisher.publish_report_location("nico", "pixel"))
    first_id = published["client_kwargs"]["client_id"]
    assert topic == "owntracks/nico/pixel/cmd"
    topic_arg, payload, qos, retain = published["publish"]
    asyncio.run(publisher.publish_report_location("anna", "iphone"))
    # One-shot connections must not share a client id (session takeover).
    assert published["client_kwargs"]["client_id"] != first_id
    assert first_id.startswith("owntracks-mcp-")
    assert (topic_arg, qos, retain) == ("owntracks/nico/pixel/cmd", 1, False)
    assert json.loads(payload) == {"_type": "cmd", "action": "reportLocation"}


# -- reminders with named places / primary devices ------------------------------------


async def test_reminder_uses_named_place_and_primary_device(tmp_path):
    store = ReminderStore(tmp_path)
    _, svc, _ = make(
        store=store,
        primary_devices={"anna": "iphone"},
        places={"school": Place("school", 48.14, 11.58, 250)},
    )
    out = await svc.create_reminder("Pick up the kids", "school", user="anna")
    assert out["created"]["place"] == "school"
    reminder = store.read()["reminders"][0]
    assert reminder["device"] == "iphone"
    assert reminder["place"] == {
        "kind": "circle", "lat": 48.14, "lon": 11.58, "radius_m": 250, "label": "school",
    }


# -- GPT review regressions -------------------------------------------------------


async def test_request_uses_exact_mqtt_identity_mapping():
    """Recorder 'ipad-pro' subscribes as MQTT 'iPad Pro': command the latter."""
    fake = FakeRecorder()
    fake.devices["amalash"] = ["ipad-pro"]
    fake.last[("amalash", "ipad-pro")] = _rec(NOW_TS - 7200, *HOME, "amalash", "ipad-pro")

    def respond(f, user, device):
        f.last[("amalash", "ipad-pro")] = _rec(NOW_TS, *HOME, "amalash", "ipad-pro", t="r")

    publisher = FakePublisher(fake, respond)
    _, svc, _ = make(
        publisher=publisher,
        report_location_allow=frozenset({("amalash", "iPad Pro")}),
        mqtt_enabled=True, mqtt_host="mqtt.test",
        mqtt_identity_map={("amalash", "ipad-pro"): ("amalash", "iPad Pro")},
        report_location_poll_interval_s=1,
    )
    svc.client = RecorderClient(
        svc.settings, transport=httpx.MockTransport(as_httpx_handler(fake))
    )
    out = await svc.request_fresh_location("amalash", "ipad-pro", wait_seconds=5)
    assert out["outcome"] == "verified"
    assert publisher.calls == [("amalash", "iPad Pro")]  # exact case + space
    assert out["topic"] == "owntracks/amalash/iPad Pro/cmd"
    assert out["mqtt_device"] == "iPad Pro"


async def test_request_fail_closed_without_identity_mapping():
    _, svc, _ = make(
        report_location_allow=frozenset({("nico", "pixel")}),
        mqtt_enabled=True, mqtt_host="mqtt.test",
        # no mqtt_identity_map: Recorder name must not be guessed as topic
    )
    out = await svc.request_fresh_location("nico", "pixel")
    assert out["outcome"] == "identity_unmapped"
    assert out["request_sent"] is False and out["publish_state"] == "not_sent"
    assert svc.publisher.calls == []


async def test_request_allowlist_is_exact_case_on_mapped_target():
    _, svc, _ = make(
        report_location_allow=frozenset({("amalash", "ipad pro")}),  # wrong case
        mqtt_enabled=True, mqtt_host="mqtt.test",
        mqtt_identity_map={("amalash", "ipad-pro"): ("amalash", "iPad Pro")},
    )
    svc.client = RecorderClient(
        svc.settings,
        transport=httpx.MockTransport(as_httpx_handler(_amalash_fake())),
    )
    out = await svc.request_fresh_location("amalash", "ipad-pro")
    assert out["outcome"] == "not_allowlisted"
    assert svc.publisher.calls == []


def _amalash_fake():
    fake = FakeRecorder()
    fake.devices["amalash"] = ["ipad-pro"]
    fake.last[("amalash", "ipad-pro")] = _rec(NOW_TS - 7200, *HOME, "amalash", "ipad-pro")
    return fake


@pytest.mark.parametrize("rec,baseline,expected", [
    # Delayed requested fix from yesterday, newer than an even older baseline.
    ({"lat": 1, "lon": 2, "tst": NOW_TS - 86400, "t": "r"}, NOW_TS - 90000, None),
    # Backwards timestamp, even with t:r.
    ({"lat": 1, "lon": 2, "tst": NOW_TS - 7200, "t": "r"}, NOW_TS - 3600, None),
    # Same second as baseline: never verifies.
    ({"lat": 1, "lon": 2, "tst": NOW_TS - 3600, "t": "r"}, NOW_TS - 3600, None),
    # Far-future timestamp with a non-requested trigger.
    ({"lat": 1, "lon": 2, "tst": NOW_TS + 3600, "t": "p"}, NOW_TS - 3600, None),
    # Absent baseline + old requested fix.
    ({"lat": 1, "lon": 2, "tst": NOW_TS - 86400, "t": "r"}, None, None),
    # Absent baseline + fresh requested fix.
    ({"lat": 1, "lon": 2, "tst": NOW_TS - 5, "t": "r"}, None, "requested_trigger"),
    # Modest device clock skew: t:r stamped 60 s before send, newer than baseline.
    ({"lat": 1, "lon": 2, "tst": NOW_TS - 60, "t": "r"}, NOW_TS - 3600, "requested_trigger"),
    # Whole-second tst in the send second (sent_at has a fractional part).
    ({"lat": 1, "lon": 2, "tst": NOW_TS, "t": "p"}, NOW_TS - 3600, "post_request_fix_observed"),
    # Invalid coordinates / non-finite time.
    ({"lat": 999, "lon": 2, "tst": NOW_TS, "t": "r"}, NOW_TS - 3600, None),
    ({"lat": 1, "lon": 2, "tst": float("inf"), "t": "r"}, NOW_TS - 3600, None),
])
def test_verification_label_windows(rec, baseline, expected):
    label = geo.verification_label(
        rec, baseline_tst=baseline, sent_at=NOW_TS + 0.7, now_ts=NOW_TS + 1
    )
    assert label == expected


async def test_request_publish_unknown_is_not_claimed_sent_or_unsent():
    fake = FakeRecorder()
    publisher = FakePublisher(
        fake, error=MqttPublishError("PUBACK lost", publish_state="unknown")
    )
    _, svc, _ = make(publisher=publisher, **allowed())
    svc.client = RecorderClient(
        svc.settings, transport=httpx.MockTransport(as_httpx_handler(fake))
    )
    out = await svc.request_fresh_location("nico", wait_seconds=0)
    assert out["outcome"] == "publish_unverified"
    assert out["request_sent"] is None  # unknown, honestly
    assert out["publish_state"] == "unknown" and out["verified"] is False
    # Rate limit still applies: no immediate retry of an uncertain publish.
    out2 = await svc.request_fresh_location("nico", wait_seconds=0)
    assert out2["outcome"] == "rate_limited"
    assert len(publisher.calls) == 1


async def test_request_recorder_outage_after_puback():
    fake = FakeRecorder()
    state = {"published": False}

    def handler(request):
        if state["published"] and request.url.path.endswith("/last"):
            return httpx.Response(500, text="recorder down")
        status, body = fake.handle(request.url.path, request.url.query.decode())
        return httpx.Response(status, content=json.dumps(body).encode(),
                              headers={"content-type": "application/json"})

    def respond(f, user, device):
        state["published"] = True

    _, svc, _ = make(publisher=FakePublisher(fake, respond), **allowed())
    svc.client = RecorderClient(svc.settings, transport=httpx.MockTransport(handler))
    out = await svc.request_fresh_location("nico", wait_seconds=5)
    assert out["outcome"] == "verification_unavailable"
    assert out["request_sent"] is True
    assert out["publish_state"] == "broker_acknowledged"
    assert out["verified"] is False
