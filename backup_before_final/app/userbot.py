"""Telethon userbot: OTP login (from the admin panel) + Telegram channel existence/accessibility checks.

Needs api_id / api_hash from https://my.telegram.org (stored in settings via Admin Panel).
"""
from __future__ import annotations

import asyncio
import logging
import time

from .db import DB
from .providers import Outcome

log = logging.getLogger(__name__)


class Userbot:
    def __init__(self, db: DB):
        self.db = db
        self.client = None
        self._pending: dict | None = None      # login in progress: {client, phone, hash}
        self._flood_until = 0.0
        self._lock = asyncio.Lock()
        self._probe_lock = asyncio.Lock()

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        api_id = await self.db.sget("tg_api_id")
        api_hash = await self.db.sget("tg_api_hash")
        sess = await self.db.sget("tg_session")
        if not (api_id and api_hash and sess):
            return
        try:
            from telethon import TelegramClient
            from telethon.sessions import StringSession
            c = TelegramClient(StringSession(sess), int(api_id), api_hash)
            await c.connect()
            if await c.is_user_authorized():
                self.client = c
                log.info("Userbot connected")
            else:
                await c.disconnect()
                log.warning("Userbot session no longer authorized — login again from Admin Panel")
        except Exception as e:
            log.warning("Userbot start failed: %s", e)

    async def stop(self) -> None:
        for c in (self.client, (self._pending or {}).get("client")):
            if c:
                try:
                    await c.disconnect()
                except Exception:
                    pass

    async def status(self) -> dict:
        if not self.client:
            return {"logged_in": False}
        try:
            me = await self.client.get_me()
            return {"logged_in": True, "name": f"{me.first_name or ''} {me.last_name or ''}".strip(),
                    "phone": me.phone, "username": me.username}
        except Exception as e:
            return {"logged_in": False, "error": str(e)}

    # ------------------------------------------------------------ OTP login
    async def send_code(self, api_id: str, api_hash: str, phone: str) -> str:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        async with self._lock:
            if self._pending and self._pending.get("client"):
                try:
                    await self._pending["client"].disconnect()
                except Exception:
                    pass
            c = TelegramClient(StringSession(), int(api_id), api_hash.strip())
            await c.connect()
            sent = await c.send_code_request(phone.strip())
            self._pending = {"client": c, "phone": phone.strip(), "hash": sent.phone_code_hash,
                             "api_id": api_id, "api_hash": api_hash.strip()}
            return "Code Telegram app me bheja gaya hai (login code)."

    async def verify(self, code: str = "", password: str = "") -> str:
        """Returns 'ok' | 'need_password' | raises Exception(message)."""
        from telethon import errors as te
        async with self._lock:
            if not self._pending:
                raise RuntimeError("Pehle phone number daal ke code mangwao.")
            c, phone = self._pending["client"], self._pending["phone"]
            try:
                if password and not code:
                    await c.sign_in(password=password)
                else:
                    await c.sign_in(phone=phone, code=code.strip(), phone_code_hash=self._pending["hash"])
            except te.SessionPasswordNeededError:
                return "need_password"
            except te.PhoneCodeInvalidError:
                raise RuntimeError("Code galat hai.")
            except te.PhoneCodeExpiredError:
                raise RuntimeError("Code expire ho gaya — dobara code mangwao.")
            except Exception as e:
                if type(e).__name__ == "PasswordHashInvalidError":
                    raise RuntimeError("2FA password galat hai.")
                raise
            sess = c.session.save()
            await self.db.sset("tg_session", sess)
            await self.db.sset("tg_api_id", str(self._pending["api_id"]))
            await self.db.sset("tg_api_hash", self._pending["api_hash"])
            self.client, self._pending = c, None
            return "ok"

    async def logout(self) -> None:
        if self.client:
            try:
                await self.client.log_out()
            except Exception:
                pass
        self.client = None
        await self.db.sset("tg_session", None)

    # ------------------------------------------------------------ channel check
    async def check_channel(self, norm: str) -> Outcome:
        if not self.client:
            return Outcome("error", "userbot", detail="Userbot logged in nahi hai (Admin Panel → Userbot)")
        if time.time() < self._flood_until:
            return Outcome("error", "userbot", detail=f"FloodWait active ({int(self._flood_until - time.time())}s left)")
        from telethon.tl import functions
        try:
            if norm.startswith("+"):
                res = await self.client(functions.messages.CheckChatInviteRequest(norm[1:]))
                title = getattr(res, "title", None) or getattr(getattr(res, "chat", None), "title", None)
                return Outcome("ok", "userbot", {"title": title, "subscribers": getattr(res, "participants_count", None)})

            res = await self.client(functions.contacts.ResolveUsernameRequest(username=norm))
            chats = list(getattr(res, "chats", []) or [])
            if not chats:
                return Outcome("gone", "userbot", detail="username exists but is not a channel/group")
            ch = chats[0]
            data = {"title": getattr(ch, "title", None), "username": getattr(ch, "username", None) or norm,
                    "subscribers": getattr(ch, "participants_count", None),
                    "scam": bool(getattr(ch, "scam", False)), "fake": bool(getattr(ch, "fake", False))}
            if data["subscribers"] is None:
                try:
                    full = await self.client(functions.channels.GetFullChannelRequest(ch))
                    data["subscribers"] = getattr(full.full_chat, "participants_count", None)
                except Exception:
                    pass
            if getattr(ch, "restricted", False):
                reasons = getattr(ch, "restriction_reason", None) or []
                why = ", ".join(f"{getattr(r, 'platform', '')}:{getattr(r, 'reason', '')}" for r in reasons) or "restricted"
                return Outcome("restricted", "userbot", data, detail=why)
            return Outcome("ok", "userbot", data)
        except Exception as e:
            name = type(e).__name__
            if name in ("UsernameNotOccupiedError", "UsernameInvalidError", "InviteHashExpiredError",
                        "InviteHashInvalidError", "ChannelInvalidError"):
                return Outcome("gone", "userbot", detail=name)
            if name in ("ChannelPrivateError", "ChannelBannedError") or "Banned" in name:
                return Outcome("inaccessible", "userbot", detail=name)
            if name == "FloodWaitError":
                secs = int(getattr(e, "seconds", 60))
                self._flood_until = time.time() + secs
                return Outcome("error", "userbot", detail=f"FloodWait {secs}s")
            return Outcome("error", "userbot", detail=f"{name}: {str(e)[:120]}")

    NOT_FOUND_WORDS = ("not found", "unavailable", "no media", "could not", "couldn't", "invalid", "private")

    async def probe_story_via_bot(self, bot_username: str, url: str, wait: int = 45) -> Outcome:
        if not self.client:
            return Outcome("error", "storybot", detail="Userbot logged in nahi hai (Admin → Userbot)")
        bot_username = bot_username.lstrip("@")
        async with self._probe_lock:
            try:
                if await self.db.sget("story_bot_started") != bot_username:
                    await self.client.send_message(bot_username, "/start")
                    await asyncio.sleep(4)
                    await self.db.sset("story_bot_started", bot_username)
                sent = await self.client.send_message(bot_username, url)
                deadline = time.time() + wait
                seen: set[int] = set()
                while time.time() < deadline:
                    await asyncio.sleep(2)
                    msgs = await self.client.get_messages(bot_username, limit=10, min_id=sent.id)
                    for m in sorted(msgs, key=lambda x: x.id):
                        if m.out or m.id in seen:
                            continue
                        seen.add(m.id)
                        if m.video or m.photo or m.gif or m.document:
                            return Outcome("ok", "storybot", {"live": True})
                        text = (m.raw_text or "").lower()
                        if any(w in text for w in self.NOT_FOUND_WORDS):
                            return Outcome("gone", "storybot", detail=(m.raw_text or "")[:100])
                return Outcome("error", "storybot", detail=f"bot ne {wait}s me jawab nahi diya")
            except Exception as e:
                name = type(e).__name__
                if name == "FloodWaitError":
                    self._flood_until = time.time() + int(getattr(e, "seconds", 60))
                return Outcome("error", "storybot", detail=f"{name}: {str(e)[:120]}")


    # ------------------------------------------------------------ story check via download bot
    async def check_story_via_bot(self, story_url: str, download_bot: str = "instagram_load_bot") -> Outcome:
        """
        Send story URL to @instagram_load_bot.
        - Media aaya  → alive (ok)
        - "Media not found or unavailable" → gone
        """
        if not self.client:
            return Outcome("error", "userbot", detail="Userbot logged in nahi hai")

        try:
            await self.client.send_message(download_bot, story_url)
            await asyncio.sleep(8)

            async for msg in self.client.iter_messages(download_bot, limit=6):
                text = (msg.text or "").lower()

                if "media not found" in text or "unavailable" in text:
                    return Outcome("gone", "story_bot", detail="Media not found or unavailable")

                if msg.media or msg.document or msg.video or msg.photo:
                    return Outcome("ok", "story_bot", detail="Media received")

                if any(x in text for x in [".mp4", "download", "story", "saved", "file"]):
                    return Outcome("ok", "story_bot", detail="Media text reply")

            return Outcome("error", "story_bot", detail="No response from download bot")

        except Exception as e:
            return Outcome("error", "story_bot", detail=f"{type(e).__name__}: {str(e)[:120]}")
