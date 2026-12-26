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
            return "The login code was sent to your Telegram app."

    async def verify(self, code: str = "", password: str = "") -> str:
        """Returns 'ok' | 'need_password' | raises Exception(message)."""
        from telethon import errors as te
        async with self._lock:
            if not self._pending:
                raise RuntimeError("Request a login code first by entering your phone number.")
            c, phone = self._pending["client"], self._pending["phone"]
            try:
                if password and not code:
                    await c.sign_in(password=password)
                else:
                    await c.sign_in(phone=phone, code=code.strip(), phone_code_hash=self._pending["hash"])
            except te.SessionPasswordNeededError:
                return "need_password"
            except te.PhoneCodeInvalidError:
                raise RuntimeError("Incorrect code.")
            except te.PhoneCodeExpiredError:
                raise RuntimeError("The code has expired — request a new code.")
            except Exception as e:
                if type(e).__name__ == "PasswordHashInvalidError":
                    raise RuntimeError("Incorrect 2FA password.")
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
            return Outcome("error", "userbot", detail="Telegram UB is not logged in (Admin Panel → Telegram UB)")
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

    # ------------------------------------------------------------ Telegram bot check
    async def check_bot(self, norm: str) -> Outcome:
        if not self.client:
            return Outcome("error", "userbot", detail="Telegram UB is not logged in (Admin Panel → Telegram UB)")
        if time.time() < self._flood_until:
            return Outcome("error", "userbot", detail=f"FloodWait active ({int(self._flood_until - time.time())}s left)")
        from telethon.tl import functions
        try:
            res = await self.client(functions.contacts.ResolveUsernameRequest(username=norm))
            uid = getattr(getattr(res, "peer", None), "user_id", None)
            u = next((x for x in (getattr(res, "users", None) or []) if getattr(x, "id", None) == uid), None) if uid else None
            if u is None:
                return Outcome("gone", "userbot", detail="this username is not a bot any more (it is a channel / group)")
            if getattr(u, "deleted", False):
                return Outcome("gone", "userbot", detail="account deleted")
            if not getattr(u, "bot", False):
                return Outcome("gone", "userbot", detail="this username now belongs to a normal user, not a bot")
            data = {"title": getattr(u, "first_name", None), "username": getattr(u, "username", None) or norm,
                    "scam": bool(getattr(u, "scam", False)), "fake": bool(getattr(u, "fake", False))}
            if getattr(u, "restricted", False):
                reasons = getattr(u, "restriction_reason", None) or []
                why = ", ".join(f"{getattr(r, 'platform', '')}:{getattr(r, 'reason', '')}" for r in reasons) or "restricted"
                return Outcome("restricted", "userbot", data, detail=why)
            return Outcome("ok", "userbot", data)
        except Exception as e:
            name = type(e).__name__
            if name in ("UsernameNotOccupiedError", "UsernameInvalidError"):
                return Outcome("gone", "userbot", detail=name)
            if name == "FloodWaitError":
                secs = int(getattr(e, "seconds", 60))
                self._flood_until = time.time() + secs
                return Outcome("error", "userbot", detail=f"FloodWait {secs}s")
            return Outcome("error", "userbot", detail=f"{name}: {str(e)[:120]}")

    # ------------------------------------------------------------ story check through a Telegram downloader bot
    NOT_FOUND_WORDS = ("not found", "unavailable", "no media", "could not", "couldn't", "invalid", "private")

    async def probe_story_via_bot(self, bot_username: str, url: str, wait: int = 90) -> Outcome:
        """Send the story link to a downloader bot with the userbot.
        media (video/photo/file) came back -> alive ("ok");  'Media not found or unavailable' -> "gone";
        bot silent / any error -> "error" (never counted as removal)."""
        if not self.client:
            return Outcome("error", "storybot", detail="Telegram UB is not logged in (Admin → Telegram UB)")
        bot_username = bot_username.lstrip("@")
        async with self._probe_lock:                       # one request at a time to that bot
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
                    for m in sorted(msgs, key=lambda x: x.id):          # oldest first
                        if m.out or m.id in seen:
                            continue
                        seen.add(m.id)
                        if m.video or m.photo or m.gif or m.document:
                            log.info("storybot %s: media received -> ALIVE", bot_username)
                            return Outcome("ok", "storybot", {"live": True})
                        text = (m.raw_text or "").lower()
                        log.info("storybot %s: text reply %r", bot_username, text[:80])
                        if any(w in text for w in self.NOT_FOUND_WORDS):
                            return Outcome("gone", "storybot", detail=(m.raw_text or "")[:100])
                        # anything else ("Downloading...", ads) -> keep waiting
                log.warning("storybot %s: no usable reply in %ss", bot_username, wait)
                return Outcome("error", "storybot", detail=f"bot did not respond within {wait}s")
            except Exception as e:
                name = type(e).__name__
                log.warning("storybot probe failed: %s: %s", name, e)
                if name == "FloodWaitError":
                    self._flood_until = time.time() + int(getattr(e, "seconds", 60))
                return Outcome("error", "storybot", detail=f"{name}: {str(e)[:120]}")
