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


def is_internal_url(url: str) -> bool:
    """True when the URL points at this machine or a private / link-local network (e.g. 127.0.0.1, 10.x, 192.168.x, 169.254.169.254 = cloud metadata).
    Only the owner may point an API at such an address; a delegated admin may not (it would let them probe the server's own network)."""
    import ipaddress
    import socket
    from urllib.parse import urlparse
    host = (urlparse(str(url).replace("{username}", "x")).hostname or "").lower()
    if not host or host in ("localhost", "metadata.google.internal") or host.endswith((".local", ".internal")):
        return True
    try:
        addrs = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addrs = {ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(host, None)}
        except OSError:
            return False                                           # unknown name: the API test will report it
    return any(a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_multicast or a.is_unspecified for a in addrs)


def esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=False)


def fmt_hms_long(seconds: float | int | None) -> str:
    """12hr 14min 14sec  (days first from 24h: 2d 3hr 7min 21sec) - used for 'Time Taken For Unban'."""
    if seconds is None:
        return "N/A"
    s = max(0, int(seconds))
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m, sec = divmod(rem, 60)
    return (f"{d}d " if d else "") + f"{h}hr {m}min {sec}sec"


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
