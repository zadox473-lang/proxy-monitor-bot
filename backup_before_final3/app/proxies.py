"""Proxy pool: parse proxy.txt, test alive/dead, pick, auto-heal."""
from __future__ import annotations

import asyncio
import random
import time

from . import providers
from .db import DB

TEST_URL = "https://api.ipify.org"


def parse_proxy(line: str) -> str | None:
    """Accepts: ip:port | user:pass@ip:port | ip:port:user:pass | scheme://... (http, https, socks5)"""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "://" in line:
        scheme, rest = line.split("://", 1)
        if scheme.lower() not in ("http", "https", "socks5", "socks5h", "socks4"):
            return None
        return f"{scheme.lower()}://{rest}" if rest else None
    if "@" in line:
        return f"http://{line}"
    parts = line.split(":")
    if len(parts) == 2 and parts[1].isdigit():
        return f"http://{parts[0]}:{parts[1]}"
    if len(parts) == 4 and parts[1].isdigit():
        ip, port, user, pw = parts
        return f"http://{user}:{pw}@{ip}:{port}"
    return None


def mask(url: str) -> str:
    if "@" in url:
        scheme, rest = url.split("://", 1)
        return f"{scheme}://***@{rest.split('@', 1)[1]}"
    return url


class ProxyPool:
    def __init__(self, db: DB):
        self.db = db

    async def add_many(self, text: str) -> dict:
        added = dup = bad = 0
        for line in text.splitlines():
            if not line.strip() or line.strip().startswith("#"):
                continue
            url = parse_proxy(line)
            if not url:
                bad += 1
                continue
            _, n = await self.db.x("INSERT OR IGNORE INTO proxies(url) VALUES(?)", (url,))
            if n:
                added += 1
            else:
                dup += 1
        return {"added": added, "duplicates": dup, "invalid": bad}

    async def stats(self) -> dict:
        rows = await self.db.q("SELECT alive, COUNT(*) c FROM proxies GROUP BY alive")
        alive = sum(r["c"] for r in rows if r["alive"])
        dead = sum(r["c"] for r in rows if not r["alive"])
        return {"total": alive + dead, "alive": alive, "dead": dead}

    async def pick(self, exclude: list[str] | None = None) -> str | None:
        rows = await self.db.q("SELECT url FROM proxies WHERE alive=1")
        urls = [r["url"] for r in rows if r["url"] not in (exclude or [])]
        return random.choice(urls) if urls else None

    async def mark(self, url: str, ok: bool, latency: float | None = None, err: str | None = None) -> None:
        if ok:
            await self.db.x(
                "UPDATE proxies SET alive=1, ok=ok+1, fail=0, latency=?, last_check=?, last_error=NULL WHERE url=?",
                (latency, int(time.time()), url))
        else:
            await self.db.x(
                "UPDATE proxies SET fail=fail+1, alive=CASE WHEN fail+1>=3 THEN 0 ELSE alive END, "
                "last_check=?, last_error=? WHERE url=?", (int(time.time()), (err or "")[:200], url))

    async def test_one(self, url: str) -> bool:
        t0 = time.time()
        r = await providers.http.get(TEST_URL, params={"format": "json"}, proxy=url, timeout=10)
        ok = r.status == 200 and r.error is None
        # manual/auto test: a single failure marks it dead right away (3-strike rule is for live traffic)
        if ok:
            await self.mark(url, True, round((time.time() - t0) * 1000))
        else:
            await self.db.x("UPDATE proxies SET alive=0, fail=fail+1, last_check=?, last_error=? WHERE url=?",
                            (int(time.time()), (r.error or f"HTTP {r.status}")[:200], url))
        return ok

    async def test_all(self, concurrency: int = 20) -> dict:
        rows = await self.db.q("SELECT url FROM proxies")
        sem = asyncio.Semaphore(concurrency)

        async def one(u):
            async with sem:
                return await self.test_one(u)

        res = await asyncio.gather(*(one(r["url"]) for r in rows)) if rows else []
        alive = sum(1 for x in res if x)
        return {"tested": len(res), "alive": alive, "dead": len(res) - alive}

    async def purge_dead(self) -> int:
        _, n = await self.db.x("DELETE FROM proxies WHERE alive=0")
        return n
