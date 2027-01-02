"""Run everything in ONE process: Telegram bot + scheduler + userbot + admin panel.

    python main.py
"""
from __future__ import annotations

import asyncio
import logging
import sys

from app import util
from app.bot import build as build_bot
from app.config import cfg, validate
from app.db import DB
from app.engine import Engine
from app.feed import Feed
from app.proxies import ProxyPool
from app.scheduler import Scheduler
from app.userbot import Userbot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for _noisy in ("httpx", "httpcore"):                     # their INFO lines print full request URLs (API URLs, usernames) into the log
    logging.getLogger(_noisy).setLevel(logging.WARNING)
log = logging.getLogger("main")


async def amain() -> None:
    # DB calls and card rendering share asyncio's default thread pool (only ~6 threads on a small VPS):
    # under load, button presses waited in that queue. A bigger pool removes the wait.
    from concurrent.futures import ThreadPoolExecutor
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=32, thread_name_prefix="sm"))
    db = DB(cfg.DB_PATH)
    util.set_tz(await db.sget("timezone", cfg.TIMEZONE))
    proxies = ProxyPool(db)
    userbot = Userbot(db)
    engine = Engine(db, proxies, userbot)
    bot, dp = build_bot(db, engine)
    from app.bot import ctx
    ctx.feed = Feed(db, engine, bot)
    engine.on_check = ctx.feed.on_check
    await userbot.start()
    from app.premium import setup as premium_setup
    await premium_setup(bot, db, dp)
    from app.plans import setup as plans_setup
    await plans_setup(db, dp)
    from app import trial as trial_mod
    await trial_mod.setup(db)
    from app import testalert as ta_mod
    await ta_mod.setup(db)
    from app import audit as audit_mod
    await audit_mod.setup(db)
    from app import usercustom as usercustom_mod
    await usercustom_mod.setup(db)

    sched = Scheduler(db, engine, proxies)
    tasks = [
        asyncio.create_task(sched.run(), name="scheduler"),
        asyncio.create_task(dp.start_polling(bot, handle_signals=False), name="bot"),
        asyncio.create_task(ctx.feed.run(), name="feed"),
        asyncio.create_task(trial_mod.run(bot, db), name="trial"),
        asyncio.create_task(ta_mod.run(bot, db), name="testalert"),
    ]
    if cfg.PANEL_ENABLED:       # optional web panel (off by default; admin panel is inside the bot: /admin)
        import uvicorn
        from app.admin import create_app
        app = create_app(db, engine, proxies, userbot)
        server = uvicorn.Server(uvicorn.Config(app, host=cfg.PANEL_HOST, port=cfg.PANEL_PORT, log_level="warning"))
        tasks.append(asyncio.create_task(server.serve(), name="panel"))
        log.info("Web panel: http://%s:%s", cfg.PANEL_HOST, cfg.PANEL_PORT)
    from app.broadcast import startup_notice
    notice = asyncio.create_task(startup_notice(bot, db), name="startup-notice")
    log.info("Bot started — admin panel: send /admin to your bot")
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for d in done:
            if d.exception():
                log.error("%s crashed: %r", d.get_name(), d.exception())
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await userbot.stop()
        await bot.session.close()


def main() -> None:
    errs = validate()
    if errs:
        print("❌ .env problems:\n - " + "\n - ".join(errs), file=sys.stderr)
        sys.exit(1)
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
