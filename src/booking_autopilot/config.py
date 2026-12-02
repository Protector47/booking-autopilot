"""Config loading and validation.

The config is one YAML file that describes the business, its services, when
it is open, and where busy time comes from. Validation happens up front so a
typo in opening hours fails at load time with a clear message instead of
silently producing no slots.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from .timeutil import TimeError, get_zone, parse_duration, parse_hhmm

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
CHANNELS = ("email", "sms")
SOURCE_TYPES = ("ics", "file", "gcal")
DEFAULT_CONFIG_NAME = "booking-autopilot.yaml"


class ConfigError(ValueError):
    """Raised when the config file is missing or invalid."""


Window = tuple[time, time]


def parse_windows(values: Any, where: str) -> list[Window]:
    if values in (None, "", "closed"):
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        raise ConfigError(f"{where}: expected a list of 'HH:MM-HH:MM' windows")
    windows: list[Window] = []
    for raw in values:
        try:
            start_text, end_text = str(raw).split("-", 1)
            start, end = parse_hhmm(start_text), parse_hhmm(end_text)
        except (ValueError, TimeError) as exc:
            raise ConfigError(f"{where}: bad window '{raw}' ({exc})") from exc
        if end <= start:
            raise ConfigError(f"{where}: window '{raw}' ends before it starts")
        windows.append((start, end))
    windows.sort()
    for (_, prev_end), (next_start, _) in zip(windows, windows[1:], strict=False):
        if next_start < prev_end:
            raise ConfigError(f"{where}: windows overlap")
    return windows


def parse_week(raw: Any, where: str) -> dict[str, list[Window]]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: expected a mapping of weekday to windows")
    unknown = set(raw) - set(WEEKDAYS)
    if unknown:
        raise ConfigError(f"{where}: unknown weekday keys {sorted(unknown)}, use {WEEKDAYS}")
    return {day: parse_windows(raw.get(day), f"{where}.{day}") for day in WEEKDAYS}


def _duration(raw: Any, where: str, default: str) -> timedelta:
    try:
        return parse_duration(raw if raw is not None else default)
    except TimeError as exc:
        raise ConfigError(f"{where}: {exc}") from exc


@dataclass
class Business:
    name: str
    timezone: str
    zone: ZoneInfo
    email: str = ""
    phone: str = ""
    location: str = ""
    voice: str = ""
    manage_contact: str = ""


@dataclass
class Service:
    id: str
    name: str
    duration: timedelta
    buffer_before: timedelta = timedelta(0)
    buffer_after: timedelta = timedelta(0)
    capacity: int = 1
    price: str = ""
    location: str = ""
    hours: dict[str, list[Window]] | None = None
    description: str = ""
    slot_step: timedelta | None = None


@dataclass
class Availability:
    hours: dict[str, list[Window]]
    slot_step: timedelta = timedelta(minutes=15)
    min_notice: timedelta = timedelta(hours=2)
    max_advance: timedelta = timedelta(days=30)
    closures: set[date] = field(default_factory=set)
    overrides: dict[date, list[Window]] = field(default_factory=dict)


@dataclass
class CalendarSource:
    type: str
    path: str = ""
    url: str = ""
    calendar_id: str = "primary"
    token_file: str = ""
    name: str = ""


@dataclass
class Config:
    business: Business
    services: dict[str, Service]
    availability: Availability
    hold_ttl: timedelta = timedelta(minutes=15)
    reminder_offsets: list[timedelta] = field(
        default_factory=lambda: [timedelta(hours=24), timedelta(hours=2)]
    )
    channels: list[str] = field(default_factory=lambda: ["email"])
    llm_rewrite: bool = False
    sms_max_chars: int = 320
    waitlist_offer_ttl: timedelta = timedelta(hours=2)
    sources: list[CalendarSource] = field(default_factory=list)
    state_dir: Path = Path(".booking-autopilot")
    base_dir: Path = Path(".")
    templates: dict[str, dict[str, str]] = field(default_factory=dict)

    def service(self, service_id: str) -> Service:
        try:
            return self.services[service_id]
        except KeyError as exc:
            known = ", ".join(sorted(self.services)) or "none"
            raise ConfigError(f"unknown service '{service_id}' (known: {known})") from exc

    def resolve(self, path: str) -> Path:
        candidate = Path(path).expanduser()
        return candidate if candidate.is_absolute() else self.base_dir / candidate


def _parse_date(raw: Any, where: str) -> date:
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw))
    except ValueError as exc:
        raise ConfigError(f"{where}: expected YYYY-MM-DD, got '{raw}'") from exc


def _channels(raw: Any, where: str, default: list[str]) -> list[str]:
    if raw is None:
        return list(default)
    values = [raw] if isinstance(raw, str) else list(raw)
    bad = [value for value in values if value not in CHANNELS]
    if bad:
        raise ConfigError(f"{where}: unknown channels {bad}, use {CHANNELS}")
    return values


def parse_config(data: dict[str, Any], base_dir: Path | None = None) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("config root must be a mapping")
    biz = data.get("business") or {}
    if not biz.get("name"):
        raise ConfigError("business.name is required")
    tz_name = biz.get("timezone") or "UTC"
    try:
        zone = get_zone(tz_name)
    except TimeError as exc:
        raise ConfigError(f"business.timezone: {exc}") from exc
    business = Business(
        name=str(biz["name"]),
        timezone=tz_name,
        zone=zone,
        email=str(biz.get("email", "")),
        phone=str(biz.get("phone", "")),
        location=str(biz.get("location", "")),
        voice=str(biz.get("voice", "")),
        manage_contact=str(biz.get("manage_contact", "")),
    )

    avail_raw = data.get("availability") or {}
    if "hours" not in avail_raw:
        raise ConfigError("availability.hours is required")
    availability = Availability(
        hours=parse_week(avail_raw["hours"], "availability.hours"),
        slot_step=_duration(avail_raw.get("slot_step"), "availability.slot_step", "15m"),
        min_notice=_duration(avail_raw.get("min_notice"), "availability.min_notice", "2h"),
        max_advance=_duration(avail_raw.get("max_advance"), "availability.max_advance", "30d"),
        closures={
            _parse_date(item, "availability.closures") for item in avail_raw.get("closures") or []
        },
        overrides={
            _parse_date(key, "availability.overrides"): parse_windows(
                value, f"availability.overrides.{key}"
            )
            for key, value in (avail_raw.get("overrides") or {}).items()
        },
    )
    if availability.slot_step <= timedelta(0):
        raise ConfigError("availability.slot_step must be positive")

    services: dict[str, Service] = {}
    raw_services = data.get("services") or []
    if not raw_services:
        raise ConfigError("at least one service is required")
    for index, raw in enumerate(raw_services):
        where = f"services[{index}]"
        if not isinstance(raw, dict) or not raw.get("id"):
            raise ConfigError(f"{where}: each service needs an id")
        sid = str(raw["id"])
        if sid in services:
            raise ConfigError(f"{where}: duplicate service id '{sid}'")
        capacity = int(raw.get("capacity", 1))
        if capacity < 1:
            raise ConfigError(f"{where}: capacity must be at least 1")
        duration = _duration(raw.get("duration"), f"{where}.duration", "30m")
        if duration <= timedelta(0):
            raise ConfigError(f"{where}: duration must be positive")
        services[sid] = Service(
            id=sid,
            name=str(raw.get("name", sid)),
            duration=duration,
            buffer_before=_duration(raw.get("buffer_before"), f"{where}.buffer_before", "0m"),
            buffer_after=_duration(raw.get("buffer_after"), f"{where}.buffer_after", "0m"),
            capacity=capacity,
            price=str(raw.get("price", "")),
            location=str(raw.get("location", "")),
            hours=parse_week(raw["hours"], f"{where}.hours") if raw.get("hours") else None,
            description=str(raw.get("description", "")),
            slot_step=_duration(raw["slot_step"], f"{where}.slot_step", "15m")
            if raw.get("slot_step")
            else None,
        )

    holds = data.get("holds") or {}
    reminders = data.get("reminders") or {}
    messaging = data.get("messaging") or {}
    waitlist = data.get("waitlist") or {}

    offsets = [
        _duration(item, "reminders.offsets", "24h")
        for item in reminders.get("offsets", ["24h", "2h"])
    ]
    sources: list[CalendarSource] = []
    for index, raw in enumerate((data.get("calendar") or {}).get("sources") or []):
        where = f"calendar.sources[{index}]"
        kind = (raw or {}).get("type")
        if kind not in SOURCE_TYPES:
            raise ConfigError(f"{where}: type must be one of {SOURCE_TYPES}")
        source = CalendarSource(
            type=kind,
            path=str(raw.get("path", "")),
            url=str(raw.get("url", "")),
            calendar_id=str(raw.get("calendar_id", "primary")),
            token_file=str(raw.get("token_file", "")),
            name=str(raw.get("name", "")) or f"{kind}-{index}",
        )
        if kind in ("ics", "file") and not (source.path or source.url):
            raise ConfigError(f"{where}: needs a path or url")
        if kind == "file" and source.url:
            raise ConfigError(f"{where}: file sources read a local path only")
        sources.append(source)

    base = Path(base_dir or ".")
    state_dir = Path(str(data.get("state_dir", ".booking-autopilot"))).expanduser()
    if not state_dir.is_absolute():
        state_dir = base / state_dir

    sms_max = int(messaging.get("sms_max_chars", 320))
    if sms_max < 70:
        raise ConfigError("messaging.sms_max_chars must be at least 70")

    return Config(
        business=business,
        services=services,
        availability=availability,
        hold_ttl=_duration(holds.get("ttl"), "holds.ttl", "15m"),
        reminder_offsets=sorted(offsets, reverse=True),
        channels=_channels(messaging.get("channels"), "messaging.channels", ["email"]),
        llm_rewrite=bool(messaging.get("llm_rewrite", False)),
        sms_max_chars=sms_max,
        waitlist_offer_ttl=_duration(waitlist.get("offer_ttl"), "waitlist.offer_ttl", "2h"),
        sources=sources,
        state_dir=state_dir,
        base_dir=base,
        templates=_templates(messaging.get("templates")),
    )


def _templates(raw: Any) -> dict[str, dict[str, str]]:
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("messaging.templates must map a message kind to its parts")
    out: dict[str, dict[str, str]] = {}
    for kind, parts in raw.items():
        if not isinstance(parts, dict) or set(parts) - {"subject", "email", "sms"}:
            raise ConfigError(
                f"messaging.templates.{kind}: use only the keys subject, email and sms"
            )
        out[str(kind)] = {key: str(value) for key, value in parts.items()}
    return out


def load_config(path: str | Path) -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config not found: {path} (run 'booking-autopilot init' first)")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML ({exc})") from exc
    return parse_config(data, base_dir=path.resolve().parent)
