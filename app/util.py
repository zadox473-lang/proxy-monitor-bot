from __future__ import annotations

import html
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import cfg

_tz_name = cfg.TIMEZONE


def set_tz(name: str) -> None:
    global _tz_name
    try:
        ZoneInfo(name)
        _tz_name = name
    except Exception:
        pass


def now() -> float:
    return time.time()


def esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=False)


def fmt_duration(seconds: float | int | None) -> str:
    """9h 7m 21s  (days shown when >= 24h: 2d 3h 7m 21s)"""
    if seconds is None:
        return "N/A"
    s = max(0, int(seconds))
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m, sec = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if d or h:
        parts.append(f"{h}h")
    parts += [f"{m}m", f"{sec}s"]
    return " ".join(parts)


def fmt_dt(ts: float | int | None) -> str:
    if not ts:
        return "N/A"
    try:
        tz = ZoneInfo(_tz_name)
    except Exception:
        tz = None
    return datetime.fromtimestamp(ts, tz).strftime("%d %b %Y • %I:%M:%S %p")


def fmt_num(v) -> str:
    if v is None:
        return "N/A"
    try:
        return f"{int(v):,}"
    except (TypeError, ValueError):
        return str(v)
