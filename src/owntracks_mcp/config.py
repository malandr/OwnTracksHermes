"""Configuration, read from environment variables."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import tzinfo
from zoneinfo import ZoneInfo


class ConfigError(ValueError):
    pass


_UNRESOLVED = re.compile(r"^\$\{[^}]*\}$")

# Settings that must never be persisted to recorder.json for the reminder
# checker. The checker only reads from the Recorder; it never publishes MQTT
# commands, so it has no business holding the MQTT password (or any other
# MQTT / report-location setting). Least privilege, and a leaked checker
# config then cannot be used to command devices.
_NEVER_PERSIST_PREFIXES = ("OWNTRACKS_MQTT_", "OWNTRACKS_REPORT_LOCATION_")


def _clean_env(env: Mapping[str, str]) -> dict[str, str]:
    """Drop empty values and unresolved ``${VAR}`` placeholders.

    Hermes keeps a ``${VAR}`` reference literally when the variable is not set,
    which would otherwise be sent as a user name or password.
    """
    return {k: v for k, v in env.items() if v.strip() and not _UNRESOLVED.match(v.strip())}


def recorder_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """OWNTRACKS_* settings safe to persist for the reminder checker.

    MQTT and report-location settings are excluded on purpose: the checker
    never publishes commands, so the MQTT password must not land in
    recorder.json.
    """
    cleaned = _clean_env(os.environ if env is None else env)
    return {
        k: v
        for k, v in cleaned.items()
        if k.startswith("OWNTRACKS_") and not k.startswith(_NEVER_PERSIST_PREFIXES)
    }


def _parse_bool_or_path(value: str | None) -> bool | str:
    if value is None or value.strip() == "":
        return True
    v = value.strip()
    if v.lower() in ("1", "true", "yes", "on"):
        return True
    if v.lower() in ("0", "false", "no", "off"):
        return False
    return v  # path to a CA bundle


def _parse_bool(name: str, value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    v = value.strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, got {value!r}")


def _parse_number(name: str, value: str | None, default: float, *, lo: float, hi: float) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        number = float(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {value!r}") from exc
    if not lo <= number <= hi:
        raise ConfigError(f"{name} must be between {lo:g} and {hi:g}, got {value!r}")
    return number


def _parse_point(value: str | None) -> tuple[float, float] | None:
    if not value or not value.strip():
        return None
    try:
        lat_s, lon_s = value.split(",", 1)
        lat, lon = float(lat_s), float(lon_s)
    except ValueError as exc:
        raise ConfigError(f"OWNTRACKS_HOME must look like '51.96,7.62', got {value!r}") from exc
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ConfigError(f"OWNTRACKS_HOME is out of range: {value!r}")
    return lat, lon


def _parse_json(name: str, value: str | None) -> object:
    if value is None or not value.strip():
        return None
    try:
        return json.loads(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be valid JSON: {exc}") from exc


def _parse_primary_devices(value: str | None) -> dict[str, str]:
    """OWNTRACKS_PRIMARY_DEVICES_JSON: ``{"anna": "iphone", "nico": "pixel"}``.

    Keys are stored lower-cased; values keep their configured spelling and are
    matched against the Recorder's device list case-insensitively.
    """
    raw = _parse_json("OWNTRACKS_PRIMARY_DEVICES_JSON", value)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(
            'OWNTRACKS_PRIMARY_DEVICES_JSON must be a JSON object like {"anna": "iphone"}'
        )
    out: dict[str, str] = {}
    for user, device in raw.items():
        if not isinstance(user, str) or not user.strip():
            raise ConfigError("OWNTRACKS_PRIMARY_DEVICES_JSON keys must be non-empty user names")
        if not isinstance(device, str) or not device.strip():
            raise ConfigError(
                f"OWNTRACKS_PRIMARY_DEVICES_JSON[{user!r}] must be a non-empty device name"
            )
        out[user.strip().lower()] = device.strip()
    return out


@dataclass(frozen=True)
class Place:
    name: str
    lat: float
    lon: float
    radius_m: float = 150.0


def _parse_places(value: str | None) -> dict[str, Place]:
    """OWNTRACKS_PLACES_JSON: named circular places.

    Object form (preferred)::

        {"home": {"lat": 51.96, "lon": 7.62, "radius_m": 150},
         "school": {"lat": 51.95, "lon": 7.60}}

    A list of ``{"name": ..., "lat": ..., "lon": ..., "radius_m": ...}``
    objects is also accepted. ``radius_m`` defaults to 150.
    Keys are stored lower-cased; ``Place.name`` keeps the configured spelling.
    """
    raw = _parse_json("OWNTRACKS_PLACES_JSON", value)
    if raw is None:
        return {}
    entries: list[tuple[object, object]] = []
    if isinstance(raw, dict):
        entries = list(raw.items())
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict) or "name" not in item:
                raise ConfigError(
                    "OWNTRACKS_PLACES_JSON list entries must be objects with a 'name'"
                )
            entries.append((item["name"], item))
    else:
        raise ConfigError(
            'OWNTRACKS_PLACES_JSON must be a JSON object like '
            '{"home": {"lat": 51.96, "lon": 7.62, "radius_m": 150}}'
        )
    out: dict[str, Place] = {}
    for name, spec in entries:
        if not isinstance(name, str) or not name.strip():
            raise ConfigError("OWNTRACKS_PLACES_JSON place names must be non-empty strings")
        if not isinstance(spec, dict):
            raise ConfigError(f"OWNTRACKS_PLACES_JSON[{name!r}] must be an object with lat/lon")
        try:
            lat, lon = float(spec["lat"]), float(spec["lon"])
            radius = float(spec.get("radius_m", 150))
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(
                f"OWNTRACKS_PLACES_JSON[{name!r}] needs numeric lat, lon and optional radius_m"
            ) from exc
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ConfigError(f"OWNTRACKS_PLACES_JSON[{name!r}] coordinates are out of range")
        if not 25 <= radius <= 50_000:
            raise ConfigError(
                f"OWNTRACKS_PLACES_JSON[{name!r}] radius_m must be between 25 and 50000"
            )
        out[name.strip().lower()] = Place(name.strip(), lat, lon, radius)
    return out


def _valid_topic_segment(segment: str) -> bool:
    """A user/device name usable as one MQTT topic level (no wildcards)."""
    return bool(segment) and not any(c in segment for c in "/+#") and segment == segment.strip() \
        and all(ord(c) >= 0x20 for c in segment)


def _parse_allowlist(value: str | None) -> frozenset[tuple[str, str]]:
    """OWNTRACKS_REPORT_LOCATION_ALLOW: who may be sent reportLocation.

    Comma-separated ``user/device`` entries; ``user/*`` allows any device of
    that user. Empty/unset means **nobody** -- the write tool is off until a
    device is explicitly listed. There is deliberately no ``*`` (everyone)
    form. Entries name the exact MQTT identity (see
    OWNTRACKS_MQTT_IDENTITY_MAP_JSON) and matching is case-sensitive, because
    MQTT topics are: ``amalash/iPad Pro`` is not ``amalash/ipad-pro``.
    Entries that differ only by case are rejected as ambiguous.
    """
    if value is None or not value.strip():
        return frozenset()
    out: set[tuple[str, str]] = set()
    for entry in value.split(","):
        entry = entry.strip()
        if not entry:
            continue
        user, sep, device = entry.partition("/")
        user, device = user.strip(), device.strip()
        if not sep or not _valid_topic_segment(user) or user == "*":
            raise ConfigError(
                "OWNTRACKS_REPORT_LOCATION_ALLOW entries must look like 'user/device' "
                f"or 'user/*', got {entry!r}"
            )
        if device != "*" and not _valid_topic_segment(device):
            raise ConfigError(
                "OWNTRACKS_REPORT_LOCATION_ALLOW entries must look like 'user/device' "
                f"or 'user/*', got {entry!r}"
            )
        entry_pair = (user, device)
        for existing in out:
            if existing != entry_pair and (existing[0].lower(), existing[1].lower()) == (
                user.lower(), device.lower()
            ):
                raise ConfigError(
                    "OWNTRACKS_REPORT_LOCATION_ALLOW has case-colliding entries "
                    f"{existing[0]}/{existing[1]} and {user}/{device}; MQTT topics are "
                    "case-sensitive, so keep only the exact one"
                )
        out.add(entry_pair)
    return frozenset(out)


def _parse_identity_map(value: str | None) -> dict[tuple[str, str], tuple[str, str]]:
    """OWNTRACKS_MQTT_IDENTITY_MAP_JSON: Recorder identity -> exact MQTT identity.

    The Recorder's user/device names are not necessarily the MQTT topic
    identity: a device recorded as ``amalash/ipad-pro`` may subscribe to
    commands as ``amalash/iPad Pro`` (case-sensitive, with a space).
    Publishing to the Recorder name would silently command nobody, and a
    broker PUBACK would not reveal it. So every commanded device needs an
    explicit mapping::

        {"amalash/ipad-pro": "amalash/iPad Pro", "amalash/iphone": "amalash/iphone"}

    No mapping = fail closed, nothing is published. Keys are matched
    case-insensitively against the Recorder identity (Recorder names are
    resolved canonically first); values are the exact, case-sensitive MQTT
    user/device. Case-colliding keys or targets, and two Recorder identities
    mapping to the same target, are rejected as ambiguous.
    """
    raw = _parse_json("OWNTRACKS_MQTT_IDENTITY_MAP_JSON", value)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(
            'OWNTRACKS_MQTT_IDENTITY_MAP_JSON must be a JSON object like '
            '{"amalash/ipad-pro": "amalash/iPad Pro"}'
        )
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for key, target in raw.items():
        if not isinstance(key, str) or not isinstance(target, str):
            raise ConfigError(
                "OWNTRACKS_MQTT_IDENTITY_MAP_JSON keys and values must be 'user/device' strings"
            )
        k_user, k_sep, k_device = key.partition("/")
        t_user, t_sep, t_device = target.partition("/")
        k_user, k_device, t_user, t_device = (
            k_user.strip(), k_device.strip(), t_user.strip(), t_device.strip(),
        )
        if not k_sep or not _valid_topic_segment(k_user) or not _valid_topic_segment(k_device):
            raise ConfigError(
                f"OWNTRACKS_MQTT_IDENTITY_MAP_JSON key {key!r} must look like 'user/device'"
            )
        if not t_sep or not _valid_topic_segment(t_user) or not _valid_topic_segment(t_device) \
                or t_device == "*":
            raise ConfigError(
                f"OWNTRACKS_MQTT_IDENTITY_MAP_JSON[{key!r}] must be an exact MQTT "
                f"'user/device', got {target!r}"
            )
        for existing_key, existing_target in out.items():
            if (existing_key[0].lower(), existing_key[1].lower()) == (k_user.lower(), k_device.lower()):
                raise ConfigError(
                    "OWNTRACKS_MQTT_IDENTITY_MAP_JSON has duplicate/case-colliding keys "
                    f"for {k_user}/{k_device}"
                )
            if (existing_target[0].lower(), existing_target[1].lower()) == (
                t_user.lower(), t_device.lower()
            ):
                raise ConfigError(
                    "OWNTRACKS_MQTT_IDENTITY_MAP_JSON maps two Recorder identities to "
                    f"the same or case-colliding MQTT target {t_user}/{t_device}"
                )
        out[(k_user, k_device)] = (t_user, t_device)
    return out


@dataclass(frozen=True)
class Settings:
    url: str
    username: str | None = None
    password: str | None = None
    verify: bool | str = True
    timeout: float = 15.0
    timezone: tzinfo | None = None
    default_user: str | None = None
    default_device: str | None = None
    home: tuple[float, float] | None = None
    # Primary device per person: lower-cased user -> device name as configured.
    primary_devices: dict[str, str] = field(default_factory=dict)
    # Named places: lower-cased name -> Place.
    places: dict[str, Place] = field(default_factory=dict)
    # reportLocation (request_fresh_location). All off/empty by default.
    report_location_allow: frozenset[tuple[str, str]] = frozenset()
    report_location_timeout_s: float = 30.0
    report_location_poll_interval_s: float = 2.0
    report_location_min_interval_s: float = 60.0
    mqtt_enabled: bool = False
    mqtt_host: str | None = None
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    mqtt_tls: bool = False
    mqtt_topic_prefix: str = "owntracks"
    mqtt_client_id: str = "owntracks-mcp"
    # Recorder (user, device) -> exact MQTT (user, device). See parser above.
    mqtt_identity_map: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)

    @property
    def api_base(self) -> str:
        return f"{self.url}/api/0"

    def primary_device_for(self, user: str | None) -> str | None:
        if not user:
            return None
        return self.primary_devices.get(user.strip().lower())

    def place_named(self, name: str | None) -> Place | None:
        if not name:
            return None
        return self.places.get(name.strip().lower())

    def report_location_target(self, user: str, device: str) -> tuple[str, str] | None:
        """Exact MQTT identity for a Recorder identity, or None (fail closed)."""
        exact = self.mqtt_identity_map.get((user, device))
        if exact is not None:
            return exact
        matches = [
            target
            for (u, d), target in self.mqtt_identity_map.items()
            if u.lower() == user.lower() and d.lower() == device.lower()
        ]
        # Config validation rejects case-colliding keys, so at most one match.
        return matches[0] if len(matches) == 1 else None

    def report_location_allowed(self, mqtt_user: str, mqtt_device: str) -> bool:
        """Allowlist check against the exact, case-sensitive MQTT identity."""
        allow = self.report_location_allow
        return (mqtt_user, mqtt_device) in allow or (mqtt_user, "*") in allow

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = _clean_env(os.environ if env is None else env)

        url = (env.get("OWNTRACKS_URL") or "").strip().rstrip("/")
        if not url:
            raise ConfigError(
                "OWNTRACKS_URL is not set. Point it at your OwnTracks Recorder, "
                "e.g. http://localhost:8083"
            )
        if url.endswith("/api/0"):
            url = url[: -len("/api/0")]

        tz_name = (env.get("OWNTRACKS_TIMEZONE") or "").strip()
        try:
            tz = ZoneInfo(tz_name) if tz_name else None
        except Exception as exc:  # ZoneInfoNotFoundError, ValueError
            raise ConfigError(f"Unknown OWNTRACKS_TIMEZONE {tz_name!r}") from exc

        mqtt_enabled = _parse_bool("OWNTRACKS_MQTT_ENABLED", env.get("OWNTRACKS_MQTT_ENABLED"))
        mqtt_host = (env.get("OWNTRACKS_MQTT_HOST") or "").strip() or None
        if mqtt_enabled and not mqtt_host:
            raise ConfigError(
                "OWNTRACKS_MQTT_ENABLED is true but OWNTRACKS_MQTT_HOST is not set"
            )
        mqtt_port = int(
            _parse_number("OWNTRACKS_MQTT_PORT", env.get("OWNTRACKS_MQTT_PORT"), 1883, lo=1, hi=65535)
        )
        if env.get("OWNTRACKS_MQTT_PASSWORD") and not env.get("OWNTRACKS_MQTT_USERNAME"):
            raise ConfigError(
                "OWNTRACKS_MQTT_PASSWORD is set but OWNTRACKS_MQTT_USERNAME is not"
            )
        topic_prefix = (env.get("OWNTRACKS_MQTT_TOPIC_PREFIX") or "owntracks").strip().strip("/")
        if not topic_prefix or not all(
            _valid_topic_segment(seg) for seg in topic_prefix.split("/")
        ):
            raise ConfigError(
                "OWNTRACKS_MQTT_TOPIC_PREFIX must be a plain topic prefix like 'owntracks'"
            )

        return cls(
            url=url,
            username=env.get("OWNTRACKS_USERNAME") or None,
            password=env.get("OWNTRACKS_PASSWORD") or None,
            verify=_parse_bool_or_path(env.get("OWNTRACKS_VERIFY_SSL")),
            timeout=_parse_number("OWNTRACKS_TIMEOUT", env.get("OWNTRACKS_TIMEOUT"), 15, lo=0.1, hi=600),
            timezone=tz,
            default_user=env.get("OWNTRACKS_DEFAULT_USER") or None,
            default_device=env.get("OWNTRACKS_DEFAULT_DEVICE") or None,
            home=_parse_point(env.get("OWNTRACKS_HOME")),
            primary_devices=_parse_primary_devices(env.get("OWNTRACKS_PRIMARY_DEVICES_JSON")),
            places=_parse_places(env.get("OWNTRACKS_PLACES_JSON")),
            report_location_allow=_parse_allowlist(env.get("OWNTRACKS_REPORT_LOCATION_ALLOW")),
            report_location_timeout_s=_parse_number(
                "OWNTRACKS_REPORT_LOCATION_TIMEOUT_S",
                env.get("OWNTRACKS_REPORT_LOCATION_TIMEOUT_S"), 30, lo=0, hi=300,
            ),
            report_location_poll_interval_s=_parse_number(
                "OWNTRACKS_REPORT_LOCATION_POLL_INTERVAL_S",
                env.get("OWNTRACKS_REPORT_LOCATION_POLL_INTERVAL_S"), 2, lo=0.1, hi=60,
            ),
            report_location_min_interval_s=_parse_number(
                "OWNTRACKS_REPORT_LOCATION_MIN_INTERVAL_S",
                env.get("OWNTRACKS_REPORT_LOCATION_MIN_INTERVAL_S"), 60, lo=0, hi=86400,
            ),
            mqtt_enabled=mqtt_enabled,
            mqtt_host=mqtt_host,
            mqtt_port=mqtt_port,
            mqtt_username=env.get("OWNTRACKS_MQTT_USERNAME") or None,
            mqtt_password=env.get("OWNTRACKS_MQTT_PASSWORD") or None,
            mqtt_tls=_parse_bool("OWNTRACKS_MQTT_TLS", env.get("OWNTRACKS_MQTT_TLS")),
            mqtt_topic_prefix=topic_prefix,
            mqtt_client_id=(env.get("OWNTRACKS_MQTT_CLIENT_ID") or "owntracks-mcp").strip()
            or "owntracks-mcp",
            mqtt_identity_map=_parse_identity_map(env.get("OWNTRACKS_MQTT_IDENTITY_MAP_JSON")),
        )
