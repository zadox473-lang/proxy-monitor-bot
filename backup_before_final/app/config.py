"""Environment config (.env). No third-party dependency needed."""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_env() -> None:
    p = BASE_DIR / ".env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()


def _ids(s: str) -> list[int]:
    return [int(x) for x in s.replace(" ", "").split(",") if x.lstrip("-").isdigit()]


class Config:
    BOT_TOKEN = os.getenv("BOT_TOKEN", "")
    ADMIN_IDS = _ids(os.getenv("ADMIN_IDS", ""))
    ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
    SECRET_KEY = os.getenv("SECRET_KEY", "")
    PANEL_ENABLED = os.getenv("PANEL_ENABLED", "0") == "1"      # optional web panel; admin panel lives in the bot
    PANEL_HOST = os.getenv("PANEL_HOST", "127.0.0.1")
    PANEL_PORT = int(os.getenv("PANEL_PORT", "8000"))
    DB_PATH = os.getenv("DB_PATH", str(BASE_DIR / "data" / "monitor.db"))
    PRIVATE_IG_API = os.getenv("PRIVATE_IG_API", "")
    TIMEZONE = os.getenv("TIMEZONE", "Asia/Kolkata")


cfg = Config()


def validate() -> list[str]:
    errs = []
    if not cfg.BOT_TOKEN or ":" not in cfg.BOT_TOKEN:
        errs.append("BOT_TOKEN missing/invalid in .env")
    if not cfg.ADMIN_IDS:
        errs.append("ADMIN_IDS missing in .env (your Telegram numeric id)")
    if cfg.PANEL_ENABLED:          # only needed for the optional web panel
        if len(cfg.ADMIN_PASSWORD) < 8 or cfg.ADMIN_PASSWORD.lower() in ("admin123", "password"):
            errs.append("ADMIN_PASSWORD must be 8+ chars and not a default value (web panel enabled)")
        if len(cfg.SECRET_KEY) < 24:
            errs.append("SECRET_KEY must be 24+ random chars (web panel enabled)")
    return errs

