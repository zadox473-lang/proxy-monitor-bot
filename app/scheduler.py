"""Background loop: runs due checks, auto-tests proxies, prunes history."""
from __future__ import annotations

import asyncio
import logging
import time

from .db import DB
from .engine import Engine
from .proxies import ProxyPool

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, db: DB, engine: Engine, proxies: ProxyPool):
        self.db, self.engine, self.proxies = db, engine, proxies
        self._running: set[int] = set()
        self._tasks: set[asyncio.Task] = set()
        self._last_proxy_test = 0.0
        self._last_prune = 0.0

    async def _run_one(self, tid: int, sem: asyncio.Semaphore) -> None:
        try:
            async with sem:
                await self.engine.process(tid)
        except Exception:
            log.exception("check failed for target %s", tid)
        finally:
            self._running.discard(tid)

    async def run(self) -> None:
        log.info("Scheduler started")
        while True:
            try:
                now = time.time()
                conc = await self.db.sget_int("concurrency", 5)
                sem = asyncio.Semaphore(max(1, conc))
                from . import trial as _tr
                extra_sql, extra_args = await _tr.due_filter(self.db, int(now))
                due = await self.db.q(
                    "SELECT id FROM targets WHERE is_active=1 AND paused=0" + extra_sql + " AND (next_check_at IS NULL OR next_check_at<=?) "
                    "ORDER BY next_check_at LIMIT 100", extra_args + (int(now),))
                for r in due:
                    tid = r["id"]
                    if tid in self._running:
                        continue
                    self._running.add(tid)
                    # claim: if the worker dies, it is retried after 5 minutes
                    await self.db.update("targets", tid, next_check_at=int(now + 300))
                    task = asyncio.create_task(self._run_one(tid, sem))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)

                mins = await self.db.sget_int("proxy_autotest_minutes", 30)
                if mins > 0 and now - self._last_proxy_test > mins * 60:
                    self._last_proxy_test = now
                    st = await self.proxies.stats()
                    if st["total"]:
                        res = await self.proxies.test_all()
                        if res["alive"] == 0:
                            await self.engine.alert_admin("proxies_dead", "⚠️ All proxies are DEAD! Add new ones in Admin Panel → Proxies.")
                if now - self._last_prune > 3600:
                    self._last_prune = now
                    await self.db.x("DELETE FROM history WHERE ts<?", (int(now - 30 * 86400),))
            except Exception:
                log.exception("scheduler loop error")
            await asyncio.sleep(5)
