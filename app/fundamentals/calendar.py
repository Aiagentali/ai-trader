"""Economic calendar source — Forex Factory weekly JSON feed.

Fetches real scheduled macro events. Never fabricates fallback events:
if the feed cannot be reached or parsed, raises CalendarUnavailable so
the risk engine can fail closed around unknown news windows.
"""
import json
import urllib.request
from datetime import datetime, timezone
from typing import Optional

DEFAULT_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


class CalendarUnavailable(RuntimeError):
    """Raised when the live economic calendar cannot be fetched."""


def _map_impact(raw: str) -> str:
    val = (raw or "").strip().lower()
    if val == "high":
        return "HIGH"
    if val == "medium":
        return "MEDIUM"
    return "LOW"


def fetch_calendar(source_url: Optional[str] = None, timeout: int = 10, url: Optional[str] = None) -> list:
    """Fetch structured events from Forex Factory JSON. Raises CalendarUnavailable on error."""
    target_url = source_url or url or DEFAULT_CALENDAR_URL
    try:
        req = urllib.request.Request(
            target_url,
            headers={"User-Agent": "ai-trader/1.0 (+https://github.com/Aiagentali/ai-trader)"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_text = resp.read().decode("utf-8")
        items = json.loads(raw_text)
        if not isinstance(items, list):
            raise ValueError("calendar payload is not a list")
    except Exception as exc:
        raise CalendarUnavailable(f"Failed to fetch economic calendar from {target_url}: {exc}") from exc

    events = []
    for item in items:
        if not isinstance(item, dict):
            continue
        date_str = item.get("date")
        if not date_str:
            continue
        try:
            dt = datetime.fromisoformat(str(date_str).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt_utc = dt.astimezone(timezone.utc)
        except (ValueError, TypeError):
            continue  # Skip unparseable dates, never guess

        events.append({
            "event": str(item.get("title") or "Economic Event").strip(),
            "currency": str(item.get("country") or "").strip().upper(),
            "importance": _map_impact(item.get("impact")),
            "scheduled_time": dt_utc.isoformat(),
            "previous": item.get("previous") or None,
            "forecast": item.get("forecast") or None,
            "actual": item.get("actual") or None,
            "source": "forex_factory",
        })
    return events
