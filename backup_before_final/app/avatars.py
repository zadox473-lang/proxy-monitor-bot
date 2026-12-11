"""Profile pictures cached on disk (Instagram CDN links expire, so we keep our own copy)."""
from __future__ import annotations

import io
from pathlib import Path

from . import providers
from .config import cfg

DIR = Path(cfg.DB_PATH).parent / "avatars"


def path(target_id: int) -> Path:
    return DIR / f"{target_id}.jpg"


def load(target_id: int) -> bytes | None:
    p = path(target_id)
    return p.read_bytes() if p.exists() else None


async def save(target_id: int, url: str | None) -> bool:
    if not url or not str(url).startswith("https://"):
        return False
    raw = await providers.http.get_bytes(str(url))
    if not raw:
        return False
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        img.thumbnail((400, 400))
        DIR.mkdir(parents=True, exist_ok=True)
        img.save(path(target_id), "JPEG", quality=88)
        return True
    except Exception:
        return False


async def save_if_missing(target_id: int, url: str | None) -> None:
    if not path(target_id).exists():
        await save(target_id, url)

