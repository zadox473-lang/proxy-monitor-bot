"""/storybot — use a Telegram downloader bot (via the userbot) to check Instagram stories.

  /storybot @botname        set the downloader bot
  /storybot off             back to SocialCrawl for stories
  /storybot test <link>     send a story link now and show what came back
"""
from __future__ import annotations

import re

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from .bot import Access, ctx
from .util import esc

router = Router()
router.message.middleware(Access())


@router.message(Command("storybot"))
async def cmd_storybot(m: Message, command: CommandObject, user: dict):
    if not user["is_admin"]:
        return
    args = (command.args or "").split(maxsplit=1)
    cur = await ctx.db.sget("story_bot")
    if not args:
        return await m.answer(
            f"🤖 <b>Story bot:</b> {('@' + esc(cur)) if cur else 'off (SocialCrawl will be used)'}\n\n"
            "<code>/storybot @botname</code> — set\n<code>/storybot off</code> — turn off\n"
            "<code>/storybot test &lt;story link&gt;</code> — run a test now")
    if args[0].lower() == "off":
        await ctx.db.sset("story_bot", None)
        return await m.answer("✅ Story bot turned off. Stories will now be checked via SocialCrawl.")
    if args[0].lower() == "test":
        if not cur:
            return await m.answer("Set a bot first with <code>/storybot @botname</code>.")
        if len(args) < 2:
            return await m.answer("Example: <code>/storybot test https://www.instagram.com/stories/user/123/</code>")
        wait = await m.answer("⏳ Sending the link to the bot (up to 45s)...")
        o = await ctx.engine.userbot.probe_story_via_bot(cur, args[1].strip())
        icon = {"ok": "✅ Story found (media received)", "gone": "❌ Not found / unavailable", "error": "⚠️ Check could not be completed"}.get(o.kind, o.kind)
        return await wait.edit_text(f"{icon}\n<i>{esc(o.detail)}</i>")
    name = args[0].lstrip("@")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
        return await m.answer("❌ Invalid bot username. Example: <code>/storybot @mybot</code>")
    await ctx.db.sset("story_bot", name)
    await ctx.db.sset("story_bot_started", None)
    await m.answer(f"✅ Story bot set: @{esc(name)}\nRun a test: <code>/storybot test &lt;story link&gt;</code>")
