"""Business logic behind the MCP tools, independent of the MCP SDK."""

from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from . import geo
from . import reminders as rem
from .client import RecorderClient
from .config import Settings
from .mqtt_cmd import MqttCommandPublisher, MqttPublishError, ReportLocationPublisher

ME = "me"


class LookupError_(ValueError):
    """User/device could not be resolved. Message is meant for the agent."""


class OwnTracksService:
    def __init__(
        self,
        settings: Settings,
        client: RecorderClient,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        store: rem.ReminderStore | None = None,
        recorder_env: dict[str, str] | None = None,
        publisher: ReportLocationPublisher | None = None,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self.client = client
        self.clock = clock
        self.store = store
        # OWNTRACKS_* settings handed to the cron checker (see ReminderStore).
        # recorder_env() has already stripped MQTT/report-location settings.
        self.recorder_env = recorder_env or {}
        self.publisher = publisher or MqttCommandPublisher(settings)
        self._sleeper = sleeper
        self._monotonic = monotonic
        # Per-device serialization + rate limiting for reportLocation.
        self._request_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._last_request_at: dict[tuple[str, str], float] = {}

    # -- resolution ---------------------------------------------------------

    async def _resolve_user(self, user: str | None) -> str:
        s = self.settings
        if user is None or user.strip().lower() in ("", ME):
            if s.default_user:
                return s.default_user
            users = await self.client.list_users()
            if len(users) == 1:
                return users[0]
            raise LookupError_(
                f"Please specify which user. Known users: {', '.join(users) or '(none)'}. "
                "(Tip: set OWNTRACKS_DEFAULT_USER so 'me' works.)"
            )
        users = await self.client.list_users()
        if user in users:
            return user
        for u in users:
            if u.lower() == user.strip().lower():
                return u
        raise LookupError_(f"Unknown user {user!r}. Known users: {', '.join(users) or '(none)'}")

    async def _resolve_device(self, user: str, device: str | None) -> str:
        devices = await self.client.list_devices(user)
        if device:
            if device in devices:
                return device
            for d in devices:
                if d.lower() == device.strip().lower():
                    return d
            raise LookupError_(
                f"User {user!r} has no device {device!r}. Devices: {', '.join(devices) or '(none)'}"
            )
        primary = self.settings.primary_device_for(user)
        if primary:
            for d in devices:
                if d.lower() == primary.lower():
                    return d
            if not devices:
                return primary
            raise LookupError_(
                f"Primary device {primary!r} configured for {user!r} "
                "(OWNTRACKS_PRIMARY_DEVICES_JSON) is not known to the Recorder. "
                f"Devices: {', '.join(devices)}"
            )
        if self.settings.default_device and user == self.settings.default_user:
            if self.settings.default_device in devices or not devices:
                return self.settings.default_device
        if len(devices) == 1:
            return devices[0]
        if not devices:
            raise LookupError_(f"User {user!r} has no devices with recorded data.")
        raise LookupError_(
            f"User {user!r} has several devices, please pick one: {', '.join(devices)}"
        )

    def _fmt(self, rec: dict[str, Any], now: datetime) -> dict[str, Any]:
        out = geo.format_location(rec, tz=self.settings.timezone, now=now, home=self.settings.home)
        user, device = geo.user_device_from(rec)
        primary = self.settings.primary_device_for(user)
        if primary:
            out["is_primary"] = bool(device) and device.lower() == primary.lower()
        if self.settings.places and out.get("lat") is not None and out.get("lon") is not None:
            acc = geo.num(rec.get("acc"))
            places = []
            for place in self.settings.places.values():
                distance = geo.haversine_m(out["lat"], out["lon"], place.lat, place.lon)
                places.append(
                    {
                        "name": place.name,
                        "status": geo.place_status(distance, place.radius_m, acc),
                        "distance_m": round(distance),
                        "radius_m": place.radius_m,
                    }
                )
            places.sort(key=lambda p: p["distance_m"])
            out["places"] = places
            out["at_places"] = [p["name"] for p in places if p["status"] == "inside"]
        return out

    # -- tools ----------------------------------------------------------------

    async def status(self) -> dict[str, Any]:
        s = self.settings
        out: dict[str, Any] = {
            "recorder_url": s.url,
            "auth": "basic" if s.username else "none",
            "timezone": str(geo.local_tz(s.timezone)),
            "default_user": s.default_user,
            "default_device": s.default_device,
            "home_configured": s.home is not None,
            "primary_devices": dict(s.primary_devices),
            "places": sorted(p.name for p in s.places.values()),
            "freshness_thresholds_s": {
                "fresh_max_age": geo.FRESH_MAX_AGE_S,
                "recent_max_age": geo.RECENT_MAX_AGE_S,
            },
            # Configuration only. There is no persistent MQTT connection and
            # no device heartbeat, so nothing here claims a device is online.
            "report_location": {
                "mqtt_enabled": s.mqtt_enabled,
                "mqtt_host_configured": s.mqtt_host is not None,
                "allowlist_entries": len(s.report_location_allow),
                "identity_map_entries": len(s.mqtt_identity_map),
                "timeout_s": s.report_location_timeout_s,
                "min_interval_s": s.report_location_min_interval_s,
            },
        }
        out["recorder_version"] = await self.client.version()
        out["users"] = await self.client.list_users()
        out["reachable"] = True
        if self.store is not None:
            data = self.store.read()
            out["reminders_file"] = str(self.store.path)
            out["active_reminders"] = sum(1 for r in data["reminders"] if r.get("active", True))
            out.update(rem.checker_health(data, self.clock().timestamp()))
        return out

    async def list_devices(self) -> dict[str, Any]:
        users = await self.client.list_users()
        result = []
        for u in users:
            entry: dict[str, Any] = {"user": u, "devices": await self.client.list_devices(u)}
            primary = self.settings.primary_device_for(u)
            if primary:
                entry["primary_device"] = primary
            result.append(entry)
        return {
            "users": result,
            "default_user": self.settings.default_user,
            "default_device": self.settings.default_device,
            "primary_devices": dict(self.settings.primary_devices),
        }

    async def list_places(self) -> dict[str, Any]:
        places = [
            {"name": p.name, "lat": p.lat, "lon": p.lon, "radius_m": p.radius_m}
            for p in sorted(self.settings.places.values(), key=lambda p: p.name.lower())
        ]
        out: dict[str, Any] = {"places": places}
        if not places:
            out["note"] = "No named places configured. Set OWNTRACKS_PLACES_JSON to define them."
        return out

    async def last_location(self, user: str | None = None, device: str | None = None) -> dict[str, Any]:
        now = self.clock()
        missing_primary: list[str] = []
        if user is None and device is None:
            records = await self.client.last()
            if self.settings.primary_devices:
                present = {
                    (geo.user_device_from(r)[0] or "").lower()
                    for r in records
                    if (primary := self.settings.primary_device_for(geo.user_device_from(r)[0]))
                    and (geo.user_device_from(r)[1] or "").lower() == primary.lower()
                }
                missing_primary = sorted(
                    u for u in self.settings.primary_devices if u not in present
                )
                # One entry per person: for users with a configured primary
                # device, only that device represents them; users without
                # one keep all their devices.
                records = [
                    r
                    for r in records
                    if not (primary := self.settings.primary_device_for(geo.user_device_from(r)[0]))
                    or (geo.user_device_from(r)[1] or "").lower() == primary.lower()
                ]
        else:
            u = await self._resolve_user(user)
            if device or self.settings.primary_device_for(u):
                d: str | None = await self._resolve_device(u, device)
            elif u == self.settings.default_user and self.settings.default_device:
                d = self.settings.default_device
            else:
                d = None  # all devices of this user
            records = await self.client.last(u, d)
        locations = [self._fmt(r, now) for r in records]
        locations.sort(key=lambda loc: loc.get("age_seconds", 1 << 62))
        if not locations:
            return {"locations": [], "note": "The Recorder has no location for this user/device yet."}
        out: dict[str, Any] = {"locations": locations}
        if missing_primary:
            out["note"] = (
                "No location from the primary device of: "
                + ", ".join(missing_primary)
                + " (other devices of theirs are not shown; ask for a device explicitly)."
            )
        return out

    async def history(
        self,
        user: str | None,
        device: str | None,
        start: str | None,
        end: str | None,
        max_points: int = 50,
        stay_radius_m: float = 150,
        stay_min_minutes: float = 10,
    ) -> dict[str, Any]:
        now = self.clock()
        tz = self.settings.timezone
        start_dt = geo.parse_time(start or "24h", tz=tz, now=now)
        end_dt = geo.parse_time(end, tz=tz, now=now, end_of_day=True)
        if end_dt <= start_dt:
            raise ValueError(f"'end' ({end_dt.isoformat()}) must be after 'start' ({start_dt.isoformat()}).")

        u = await self._resolve_user(user)
        d = await self._resolve_device(u, device)
        raw = await self.client.locations(
            u, d, start=geo.to_recorder_time(start_dt), end=geo.to_recorder_time(end_dt)
        )
        points = geo.clean_track(raw)
        # The Recorder works on whole files; enforce the exact window ourselves.
        lo, hi = start_dt.timestamp(), end_dt.timestamp()
        points = [p for p in points if lo <= p["tst"] <= hi]

        out: dict[str, Any] = {
            "user": u,
            "device": d,
            "start": start_dt.astimezone(geo.local_tz(tz)).isoformat(timespec="seconds"),
            "end": end_dt.astimezone(geo.local_tz(tz)).isoformat(timespec="seconds"),
            "point_count": len(points),
        }
        if not points:
            out["note"] = "No locations recorded in this time range."
            return out

        speeds = [geo.num(p.get("vel")) for p in points]
        speeds = [v for v in speeds if v is not None]
        out["distance_km"] = round(geo.track_distance_m(points) / 1000, 2)
        if speeds:
            out["max_speed_kmh"] = round(max(speeds))
        out["first"] = self._fmt(points[0], now)
        out["last"] = self._fmt(points[-1], now)

        stays = geo.detect_stays(points, radius_m=stay_radius_m, min_duration_s=stay_min_minutes * 60)
        out["stays"] = [
            {
                k: v
                for k, v in {
                    "from": geo.format_ts(s["start_tst"], tz),
                    "to": geo.format_ts(s["end_tst"], tz),
                    "duration_min": round(s["duration_s"] / 60),
                    "address": s["address"],
                    "regions": s["regions"] or None,
                    "lat": round(s["lat"], 6),
                    "lon": round(s["lon"], 6),
                    "map_url": geo.osm_url(s["lat"], s["lon"]),
                }.items()
                if v is not None
            }
            for s in stays
        ]

        max_points = max(0, min(int(max_points), 1000))
        sampled = geo.downsample(points, max_points)
        out["points"] = [_compact_point(p, tz) for p in sampled]
        if len(sampled) < len(points):
            out["points_note"] = f"Track thinned out to {len(sampled)} of {len(points)} points."
        return out

    async def distance(
        self,
        lat: float | None = None,
        lon: float | None = None,
        user: str | None = None,
        device: str | None = None,
        place: str | None = None,
    ) -> dict[str, Any]:
        if place:
            if lat is not None or lon is not None:
                raise ValueError("Give either a place name or lat/lon, not both.")
            named = self.settings.place_named(place)
            if named is None:
                known = ", ".join(sorted(p.name for p in self.settings.places.values())) or "(none)"
                raise ValueError(f"Unknown place {place!r}. Configured places: {known}.")
            lat, lon = named.lat, named.lon
            target = named.name
        elif lat is None or lon is None:
            if lat is not None or lon is not None:
                raise ValueError("Give both lat and lon, or neither (to measure from home).")
            # A configured "home" place also satisfies "how far from home".
            home_place = self.settings.place_named("home")
            if self.settings.home is not None:
                lat, lon = self.settings.home
            elif home_place is not None:
                lat, lon = home_place.lat, home_place.lon
            else:
                raise ValueError("No target given and OWNTRACKS_HOME is not configured.")
            target = "home"
        else:
            target = f"{lat:.6f},{lon:.6f}"

        locs = (await self.last_location(user, device))["locations"]
        results = []
        for loc in locs:
            if "lat" not in loc or "lon" not in loc:
                continue
            meters = geo.haversine_m(loc["lat"], loc["lon"], lat, lon)
            results.append(
                {
                    "user": loc.get("user"),
                    "device": loc.get("device"),
                    "distance_km": round(meters / 1000, 3),
                    "within_accuracy": meters <= loc.get("accuracy_m", 0),
                    "position_age": loc.get("age"),
                    "position_freshness": loc.get("freshness"),
                    "position_timestamp": loc.get("timestamp"),
                    "address": loc.get("address"),
                }
            )
        results.sort(key=lambda r: r["distance_km"])
        return {"target": target, "results": [{k: v for k, v in r.items() if v is not None} for r in results]}

    async def reverse_geocode(self, lat: float, lon: float) -> dict[str, Any]:
        hit = await self.client.reverse_geocode(lat, lon)
        base = {"lat": lat, "lon": lon, "map_url": geo.osm_url(lat, lon)}
        if not hit:
            return {
                **base,
                "found": False,
                "note": "Not in the Recorder's geocache (only places the Recorder has already geocoded are known).",
            }
        return {**base, "found": True, "address": hit.get("addr"), "country_code": hit.get("cc")}

    # -- request a fresh fix (write: MQTT reportLocation) ----------------------

    async def request_fresh_location(
        self,
        user: str | None = None,
        device: str | None = None,
        wait_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Ask a device for a fresh fix via MQTT ``reportLocation``, then verify.

        This is a write/command operation, not a read. Safety rails, in order:

        1. The Recorder identity must have an explicit MQTT identity mapping
           (OWNTRACKS_MQTT_IDENTITY_MAP_JSON; Recorder names are not
           necessarily MQTT topic identities), the exact mapped identity must
           be on OWNTRACKS_REPORT_LOCATION_ALLOW (empty = nobody,
           case-sensitive), and MQTT must be explicitly enabled; otherwise
           nothing is published and the outcome says so.
        2. Per-device lock: concurrent requests for one device serialize, so
           the second one sees the first one's result.
        3. Already-fresh short-circuit: a fix <= 300 s old is returned as-is
           without commanding the device.
        4. Per-device rate limit (OWNTRACKS_REPORT_LOCATION_MIN_INTERVAL_S).
        5. Publish QoS 1, non-retained. A broker PUBACK only proves the
           broker took the message -- never that the phone received it.
        6. Poll the Recorder. ``verified`` is true only for a valid fix
           strictly newer than the pre-request baseline, not implausibly
           future-dated, that either carries the requested trigger
           (``t: "r"``, within a bounded clock-skew window) or was
           timestamped at/after the request second. A delayed older fix --
           even an old ``t: "r"`` -- does not verify anything. Publish
           outcomes distinguish not-sent / unknown (lost PUBACK, never
           auto-retry) / broker-acknowledged.
        7. On timeout the result is honestly ``timeout_unverified`` with the
           last known location. It does not claim the device is offline:
           there is no heartbeat, and silence proves nothing either way.
        """
        if wait_seconds is None:
            wait = self.settings.report_location_timeout_s
        else:
            wait = float(wait_seconds)
            if not 0 <= wait <= 300:
                raise ValueError("wait_seconds must be between 0 and 300.")
        u = await self._resolve_user(user)
        d = await self._resolve_device(u, device)
        key = (u.lower(), d.lower())
        lock = self._request_locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._request_fresh_location_locked(u, d, key, wait)

    async def _request_fresh_location_locked(
        self, u: str, d: str, key: tuple[str, str], wait: float
    ) -> dict[str, Any]:
        s = self.settings
        # request_sent: True = broker acknowledged, False = definitely not
        # sent, None = publish attempted but outcome unknown (lost PUBACK).
        base: dict[str, Any] = {
            "user": u, "device": d, "request_sent": False,
            "publish_state": "not_sent", "verified": False,
        }

        target = s.report_location_target(u, d)
        if target is None:
            return {
                **base,
                "outcome": "identity_unmapped",
                "note": (
                    f"No MQTT identity mapping is configured for Recorder device "
                    f"{u}/{d} (OWNTRACKS_MQTT_IDENTITY_MAP_JSON), so nothing was "
                    "published. The Recorder name is not necessarily the MQTT "
                    "command topic identity, and guessing could command nobody "
                    "while looking successful."
                ),
            }
        mqtt_user, mqtt_device = target
        base["mqtt_user"], base["mqtt_device"] = mqtt_user, mqtt_device

        if not s.report_location_allowed(mqtt_user, mqtt_device):
            return {
                **base,
                "outcome": "not_allowlisted",
                "note": (
                    f"MQTT identity {mqtt_user}/{mqtt_device} is not on "
                    "OWNTRACKS_REPORT_LOCATION_ALLOW (exact, case-sensitive), so no "
                    "reportLocation command was sent. An empty allowlist means nobody "
                    "may be commanded."
                ),
            }
        if not s.mqtt_enabled:
            return {
                **base,
                "outcome": "mqtt_disabled",
                "note": (
                    "MQTT is disabled (OWNTRACKS_MQTT_ENABLED is not true), so no "
                    "reportLocation command was sent."
                ),
            }

        baseline = await self._current_record(u, d)
        baseline_tst = geo.num(baseline.get("tst")) if baseline else None
        if baseline is not None and baseline_tst is not None:
            age = self.clock().timestamp() - baseline_tst
            if geo.freshness(age) == "fresh":
                return {
                    **base,
                    "outcome": "already_fresh",
                    "location": self._fmt(baseline, self.clock()),
                    "note": (
                        f"Existing fix is already fresh ({int(max(age, 0))} s old, "
                        f"<= {geo.FRESH_MAX_AGE_S} s), so no command was sent and the "
                        "device's responsiveness was not tested."
                    ),
                }

        last_at = self._last_request_at.get(key)
        if last_at is not None and s.report_location_min_interval_s > 0:
            elapsed = self._monotonic() - last_at
            if elapsed < s.report_location_min_interval_s:
                retry_after = math.ceil(s.report_location_min_interval_s - elapsed)
                out = {
                    **base,
                    "outcome": "rate_limited",
                    "retry_after_seconds": retry_after,
                    "note": (
                        f"A reportLocation request for {u}/{d} was already sent recently; "
                        f"rate limit is one per {s.report_location_min_interval_s:g} s. "
                        "No new command was sent."
                    ),
                }
                if baseline is not None:
                    out["location"] = self._fmt(baseline, self.clock())
                return out

        sent_at = self.clock().timestamp()
        # Record the attempt before publishing so a failing broker/device
        # cannot be hammered by immediate retries -- including the
        # publish-outcome-unknown case, which must never auto-retry.
        self._last_request_at[key] = self._monotonic()
        try:
            topic = await self.publisher.publish_report_location(mqtt_user, mqtt_device)
        except MqttPublishError as exc:
            unknown = exc.publish_state == "unknown"
            out = {
                **base,
                "outcome": "publish_unverified" if unknown else "publish_failed",
                "request_sent": None if unknown else False,
                "publish_state": exc.publish_state,
                "note": str(exc)
                + (
                    " Do not retry immediately; the command may already have "
                    "been accepted."
                    if unknown
                    else ""
                ),
            }
            if baseline is not None:
                out["location"] = self._fmt(baseline, self.clock())
            return out

        deadline = self._monotonic() + wait
        latest = baseline
        while True:
            try:
                record = await self._current_record(u, d)
            except Exception as exc:  # Recorder unreachable after PUBACK
                out = {
                    **base,
                    "outcome": "verification_unavailable",
                    "request_sent": True,
                    "publish_state": "broker_acknowledged",
                    "topic": topic,
                    "note": (
                        "reportLocation was published and broker-acknowledged "
                        "(QoS 1), but the Recorder could not be checked for a "
                        f"verifying fix ({exc}). Whether the device responded "
                        "is unknown; do not resend immediately."
                    ),
                }
                if latest is not None:
                    out["location"] = self._fmt(latest, self.clock())
                return out
            if record is not None:
                latest = record
                label = geo.verification_label(
                    record,
                    baseline_tst=baseline_tst,
                    sent_at=sent_at,
                    now_ts=self.clock().timestamp(),
                )
                if label is not None:
                    return {
                        **base,
                        "outcome": "verified",
                        "request_sent": True,
                        "publish_state": "broker_acknowledged",
                        "verified": True,
                        "verification": label,
                        "topic": topic,
                        "location": self._fmt(record, self.clock()),
                        "note": (
                            "The Recorder received a new fix carrying the "
                            "requested trigger after the request; that -- not "
                            "the MQTT publish -- is the verification."
                            if label == "requested_trigger"
                            else "A new fix timestamped at/after the request was "
                            "observed in the Recorder. That verifies a fresh "
                            "fix, though a scheduled fix in the same second "
                            "cannot be proven to be caused by the command."
                        ),
                    }
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                break
            await self._sleeper(min(s.report_location_poll_interval_s, remaining))

        out = {
            **base,
            "outcome": "timeout_unverified",
            "request_sent": True,
            "publish_state": "broker_acknowledged",
            "topic": topic,
            "waited_seconds": wait,
            "note": (
                f"reportLocation was published (QoS 1, broker-acknowledged) but no "
                f"qualifying new fix reached the Recorder within {wait:g} s. This is "
                "unverified: it does not prove the device is offline, asleep, or "
                "unreachable, and the location below is only the last known fix."
            ),
        }
        if latest is not None:
            out["location"] = self._fmt(latest, self.clock())
        return out

    # -- location reminders ---------------------------------------------------

    def _require_store(self) -> rem.ReminderStore:
        if self.store is None:
            raise ValueError("Reminders are not available (no data directory configured).")
        return self.store

    async def _current_record(self, user: str, device: str | None) -> dict[str, Any] | None:
        return rem.pick_record(await self.client.last(user, device), device)

    async def create_reminder(
        self,
        text: str,
        place: str,
        trigger: str = "enter",
        user: str | None = None,
        device: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
        radius_m: float = 150,
        repeat: bool = False,
        expires: str | None = None,
    ) -> dict[str, Any]:
        store = self._require_store()
        now = self.clock()
        text = (text or "").strip()
        if not text:
            raise ValueError("The reminder needs a text.")
        trig = rem.TRIGGERS.get((trigger or "").strip().lower())
        if trig is None:
            raise ValueError("trigger must be 'arrive' or 'leave'.")
        if not 25 <= radius_m <= 50_000:
            raise ValueError("radius_m must be between 25 and 50000.")

        name = (place or "").strip()
        if (lat is None) != (lon is None):
            raise ValueError("Give both lat and lon, or neither.")
        named_place = self.settings.place_named(name) if lat is None else None
        if lat is not None:
            place_def: dict[str, Any] = {
                "kind": "circle", "lat": lat, "lon": lon, "radius_m": radius_m, "label": name or None,
            }
        elif named_place is not None:
            # A configured named place (OWNTRACKS_PLACES_JSON) wins over an
            # OwnTracks region of the same name: it was configured explicitly.
            place_def = {
                "kind": "circle", "lat": named_place.lat, "lon": named_place.lon,
                "radius_m": named_place.radius_m, "label": named_place.name,
            }
        elif name.lower() == "home":
            if self.settings.home is None:
                raise ValueError("OWNTRACKS_HOME is not configured; give lat/lon for home instead.")
            place_def = {
                "kind": "circle", "lat": self.settings.home[0], "lon": self.settings.home[1],
                "radius_m": radius_m, "label": "home",
            }
        elif name:
            place_def = {"kind": "region", "name": name}
        else:
            raise ValueError("Give a place: an OwnTracks region name, 'home', or a label plus lat/lon.")

        u = await self._resolve_user(user)
        # A person's primary device is the one reminders watch; without a
        # primary (and no explicit device) the checker uses the freshest fix.
        d = (
            await self._resolve_device(u, device)
            if device or self.settings.primary_device_for(u)
            else None
        )
        expires_tst = None
        if expires:
            expires_tst = geo.parse_time(
                expires, tz=self.settings.timezone, now=now, end_of_day=True, future=True
            ).timestamp()
            if expires_tst <= now.timestamp():
                raise ValueError("'expires' is in the past.")

        record = await self._current_record(u, d)
        inside = rem.is_inside(place_def, record) if record else None

        reminder = {
            "id": rem.new_id(),
            "text": text,
            "user": u,
            "device": d,
            "trigger": trig,
            "place": place_def,
            "repeat": bool(repeat),
            "expires_tst": expires_tst,
            "created_tst": now.timestamp(),
            "active": True,
            "inside": inside,
            "fired_count": 0,
        }
        with store.transaction() as data:
            data["reminders"].append(reminder)
            health = rem.checker_health(data, now.timestamp())
        store.save_recorder_config(self.recorder_env)

        out: dict[str, Any] = {"created": rem.describe(reminder, self.settings.timezone)}
        notes = []
        if inside and trig == "enter":
            notes.append("Already there right now; the reminder fires on the next arrival.")
        if inside is False and trig == "leave":
            notes.append("Not there right now; the reminder fires after arriving and then leaving.")
        if named_place is not None:
            notes.append(
                f"Using the configured radius of {named_place.radius_m:g} m for '{named_place.name}'."
            )
        if place_def["kind"] == "region":
            notes.append(
                f"'{name}' must match a region defined in the OwnTracks app (case-insensitive)."
            )
        if not health["checker_running"]:
            notes.append(
                "Reminders are only delivered while the checker cron job runs. "
                "Set it up once with: owntracks-mcp setup-reminders"
            )
        if notes:
            out["notes"] = notes
        return out

    async def list_reminders(self, include_inactive: bool = False) -> dict[str, Any]:
        store = self._require_store()
        data = store.read()
        items = [
            rem.describe(r, self.settings.timezone)
            for r in data["reminders"]
            if include_inactive or r.get("active", True)
        ]
        return {"reminders": items, **rem.checker_health(data, self.clock().timestamp())}

    async def delete_reminder(self, reminder_id: str) -> dict[str, Any]:
        store = self._require_store()
        with store.transaction() as data:
            before = len(data["reminders"])
            data["reminders"] = [r for r in data["reminders"] if r["id"] != reminder_id.strip()]
            removed = before - len(data["reminders"])
        if not removed:
            raise ValueError(f"No reminder with id {reminder_id!r}. Use list_location_reminders.")
        return {"deleted": reminder_id}

    async def check_reminders(self) -> list[str]:
        """One checker pass. Returns the messages to deliver (usually none)."""
        store = self._require_store()
        now_ts = self.clock().timestamp()
        messages: list[str] = []
        with store.transaction() as data:
            checker = data["checker"]
            checker["last_run"] = now_ts
            reminders = data["reminders"]

            # Expire and prune.
            for r in reminders:
                if r.get("active", True) and r.get("expires_tst") and now_ts > r["expires_tst"]:
                    r["active"] = False
                    r["ended_tst"] = now_ts
            data["reminders"] = reminders = [
                r for r in reminders
                if r.get("active", True) or now_ts - r.get("ended_tst", now_ts) < rem.KEEP_INACTIVE_S
            ]
            active = [r for r in reminders if r.get("active", True)]
            if not active:
                return messages

            try:
                by_user = {u: await self.client.last(u) for u in {r["user"] for r in active}}
            except Exception as exc:  # RecorderError, network trouble
                checker["failures"] = checker.get("failures", 0) + 1
                if checker["failures"] >= rem.FAILURE_ALERT_THRESHOLD and not checker.get("alerted"):
                    checker["alerted"] = True
                    messages.append(
                        f"⚠️ OwnTracks reminders: the Recorder has been unreachable for "
                        f"{checker['failures']} checks in a row ({exc})."
                    )
                return messages
            if checker.get("alerted"):
                messages.append("✅ OwnTracks reminders: the Recorder is reachable again.")
            checker["failures"] = 0
            checker["alerted"] = False

            for r in active:
                record = rem.pick_record(by_user.get(r["user"], []), r.get("device"))
                if record is None:
                    continue
                current = rem.is_inside(r["place"], record)
                if rem.fires(r["trigger"], r.get("inside"), current):
                    messages.append(
                        rem.format_message(
                            r, record, tz=self.settings.timezone, default_user=self.settings.default_user
                        )
                    )
                    r["fired_count"] = r.get("fired_count", 0) + 1
                    r["last_fired_tst"] = now_ts
                    if not r.get("repeat"):
                        r["active"] = False
                        r["ended_tst"] = now_ts
                if current is not None:
                    r["inside"] = current
        return messages


def _compact_point(p: dict[str, Any], tz: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "t": geo.format_ts(p["tst"], tz),
        "lat": round(p["lat"], 6),
        "lon": round(p["lon"], 6),
    }
    vel = geo.num(p.get("vel"))
    if vel:
        out["kmh"] = round(vel)
    if p.get("addr"):
        out["addr"] = p["addr"]
    return out
