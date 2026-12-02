"""Collect busy time from the sources listed in the config.

Sources are your own: an ICS file or the private ICS feed URL of your own
calendar, a local YAML/JSON file of busy periods, or Google Calendar free/busy
with your own OAuth token. Results are cached in the state store so slot
finding keeps working offline between syncs.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
import yaml

from .adapters.gcal import GCalError, GoogleFreeBusy
from .config import CalendarSource, Config
from .ics import ICSError, busy_intervals
from .timeutil import Interval, TimeError, parse_dt, to_iso

log = logging.getLogger(__name__)


class BusySourceError(RuntimeError):
    """Raised when a configured busy source cannot be read."""


@dataclass
class SyncResult:
    by_source: dict[str, list[Interval]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def intervals(self) -> list[Interval]:
        return [item for items in self.by_source.values() for item in items]


def read_busy_file(path: Path, cfg: Config, window: Interval) -> list[Interval]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BusySourceError(f"cannot read {path}: {exc}") from exc
    try:
        data: Any = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError) as exc:
        raise BusySourceError(f"{path}: invalid data ({exc})") from exc
    items = data.get("busy", []) if isinstance(data, dict) else data or []
    out: list[Interval] = []
    for index, item in enumerate(items):
        try:
            start = parse_dt(str(item["start"]), cfg.business.zone)
            end = parse_dt(str(item["end"]), cfg.business.zone)
            interval = Interval(start, end)
        except (KeyError, TypeError, TimeError) as exc:
            raise BusySourceError(f"{path}: entry {index} is invalid ({exc})") from exc
        if interval.overlaps(window):
            out.append(interval)
    return out


def read_ics_source(
    source: CalendarSource, cfg: Config, window: Interval, session: Any = None
) -> list[Interval]:
    if source.url:
        if not source.url.startswith(("https://", "http://", "webcal://")):
            raise BusySourceError(f"{source.name}: unsupported URL scheme")
        url = source.url.replace("webcal://", "https://", 1)
        try:
            resp = (session or requests).get(url, timeout=30)
            resp.raise_for_status()
            text = resp.text
        except requests.RequestException as exc:
            raise BusySourceError(f"{source.name}: fetch failed ({exc})") from exc
    else:
        try:
            text = cfg.resolve(source.path).read_text(encoding="utf-8")
        except OSError as exc:
            raise BusySourceError(f"{source.name}: cannot read {source.path} ({exc})") from exc
    try:
        return busy_intervals(text, window, cfg.business.zone)
    except ICSError as exc:
        raise BusySourceError(f"{source.name}: {exc}") from exc


def collect_busy(
    cfg: Config,
    window: Interval,
    *,
    session: Any = None,
    gcal_factory: Any = None,
    now: datetime | None = None,
) -> SyncResult:
    """Read every source. One failing source is reported, not fatal."""
    result = SyncResult()
    for source in cfg.sources:
        try:
            if source.type == "ics":
                found = read_ics_source(source, cfg, window, session)
            elif source.type == "file":
                found = read_busy_file(cfg.resolve(source.path), cfg, window)
            else:
                factory = gcal_factory or (
                    lambda token_file: GoogleFreeBusy(token_file, session=session, now=now)
                )
                client = factory(source.token_file or "~/.config/booking-autopilot/gcal-token.json")
                found = client.busy(source.calendar_id, window)
        except (BusySourceError, GCalError) as exc:
            log.warning("busy source %s failed: %s", source.name, exc)
            result.errors[source.name] = str(exc)
            continue
        result.by_source[source.name] = found
    return result


def serialize(intervals: list[Interval]) -> list[dict]:
    return [interval.to_dict() for interval in sorted(intervals)]


def deserialize(items: list[dict]) -> list[Interval]:
    return [Interval(parse_dt(item["start"]), parse_dt(item["end"])) for item in items]


def merge_into_cache(
    cache: dict, result: SyncResult, window: Interval, synced_at: datetime
) -> dict:
    """Update the busy cache. A source that failed keeps its last good data.

    Dropping a failed source's busy time would make that time look free and
    invite double bookings, so stale data is kept and flagged instead.
    """
    sources = dict(cache.get("sources") or {})
    for name, intervals in result.by_source.items():
        sources[name] = {
            "synced_at": to_iso(synced_at),
            "window": window.to_dict(),
            "intervals": serialize(intervals),
            "error": "",
        }
    for name, error in result.errors.items():
        previous = dict(sources.get(name) or {"intervals": [], "synced_at": ""})
        previous["error"] = error
        sources[name] = previous
    return {"synced_at": to_iso(synced_at), "sources": sources}


def cached_intervals(cache: dict) -> list[Interval]:
    out: list[Interval] = []
    for entry in (cache.get("sources") or {}).values():
        out.extend(deserialize(entry.get("intervals") or []))
    return out
