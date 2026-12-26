"""Premium image cards (Pillow only, bundled Inter font). Pure functions -> PNG bytes.

card_for_event(...)  alert / added cards for targets
profile_card(...)    user / owner dashboard card
"""
from __future__ import annotations

import io
import json
import time
import unicodedata
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

FONT_DIR = Path(__file__).parent / "assets" / "fonts"
S = 2                      # supersampling (draw 2x, downscale -> smooth edges)
W, H = 1080, 660
PAD = 48

ACCENT = {"red": (255, 82, 99), "green": (52, 211, 120), "amber": (255, 184, 48),
          "blue": (84, 146, 255), "purple": (176, 98, 255)}
PLATFORM_COLOR = {"instagram": (232, 62, 140), "facebook": (40, 128, 255),
                  "tiktok": (37, 244, 238), "telegram": (42, 171, 238),
                  "snapchat": (255, 221, 0), "x": (225, 230, 238), "youtube": (255, 56, 56),
                  "github": (190, 198, 212), "pinterest": (230, 0, 35)}
PLATFORM_NAME = {"instagram": "INSTAGRAM", "facebook": "FACEBOOK", "tiktok": "TIKTOK", "telegram": "TELEGRAM",
                 "snapchat": "SNAPCHAT", "x": "X (TWITTER)", "youtube": "YOUTUBE", "github": "GITHUB", "pinterest": "PINTEREST"}
TYPE_NAME = {"account": "ACCOUNT", "reel": "REEL / POST", "story": "STORY", "channel": "CHANNEL",
             "verify": "VERIFICATION", "bot": "BOT"}
BG_TOP, BG_BOT = (8, 11, 17), (17, 26, 38)
TXT, MUT = (238, 242, 248), (138, 150, 170)
LINE, TILE, TILE_LINE, CHIP = (44, 56, 74), (26, 36, 50), (50, 63, 82), (30, 41, 56)


def _mix(a, b, k):
    return tuple(int(x * k + y * (1 - k)) for x, y in zip(a, b))


# ------------------------------------------------------------------ helpers
_FONT_DIRS = [FONT_DIR, Path("/usr/share/fonts/opentype/inter"), Path("/usr/share/fonts/truetype/inter")]
_DEJAVU = Path("/usr/share/fonts/truetype/dejavu")


def _font_path(weight: str) -> str:
    for d in _FONT_DIRS:                                   # Inter (apt install fonts-inter)
        p = d / f"Inter-{weight}.otf"
        if p.exists():
            return str(p)
    bold = weight in ("SemiBold", "Bold", "ExtraBold")      # fallback: DejaVu (apt install fonts-dejavu-core)
    p = _DEJAVU / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")
    if p.exists():
        return str(p)
    raise RuntimeError("Font not found: run 'apt install -y fonts-inter fonts-dejavu-core'")


@lru_cache(maxsize=64)
def _font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_font_path(weight), int(size * S))


_LOOK = {**dict(zip("αβγδεηθικλμνξοπρστυφχψωσς", "abydehtiklmnxoprstufxyoos")),
         "ყ": "y", "ო": "o", "ρ": "p", "ꭰ": "d", "ᴘ": "p", "ʀ": "r", "ᴏ": "o", "ʏ": "y", "ᴀ": "a", "ʙ": "b",
         "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ꜰ": "f", "ɢ": "g", "ʜ": "h", "ɪ": "i", "ᴊ": "j", "ᴋ": "k", "ʟ": "l",
         "ᴍ": "m", "ɴ": "n", "ǫ": "q", "ꜱ": "s", "ᴛ": "t", "ᴜ": "u", "ᴠ": "v", "ᴡ": "w", "ᴢ": "z",
         "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y", "к": "k", "м": "m", "т": "t",
         "н": "h", "в": "b", "і": "i", "ѕ": "s"}


def clean(text, fallback: str = "") -> str:
    """Make arbitrary profile text safe for the bundled font: styled letters are mapped to plain ones,
    emoji / unsupported symbols are removed."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = "".join(_LOOK.get(ch, _LOOK.get(ch.lower(), ch) if ch.lower() in _LOOK else ch) for ch in s)
    out = []
    for ch in s:
        o = ord(ch)
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn", "So", "Mn"):
            continue
        if o < 0x250 or 0x2010 <= o <= 0x2027:
            out.append(ch)
    res = " ".join("".join(out).split())
    return res or fallback


def _fit(draw, text: str, weight: str, size: int, max_w: int, min_size: int = 18):
    while size > min_size and draw.textlength(text, font=_font(weight, size)) > max_w * S:
        size -= 2
    f = _font(weight, size)
    if draw.textlength(text, font=f) > max_w * S:           # still too long -> ellipsis
        while len(text) > 3 and draw.textlength(text + "…", font=f) > max_w * S:
            text = text[:-1]
        text += "…"
    return text, f


def _t(draw, xy, text, weight, size, fill, anchor="la", max_w=None, min_size=18):
    f = _font(weight, size)
    if max_w:
        text, f = _fit(draw, text, weight, size, max_w, min_size)
    draw.text((xy[0] * S, xy[1] * S), text, font=f, fill=fill, anchor=anchor)


def _rr(draw, box, r, fill=None, outline=None, width=1):
    x0, y0, x1, y1 = [v * S for v in box]
    draw.rounded_rectangle((x0, y0, x1, y1), radius=r * S, fill=fill, outline=outline, width=width * S)


def _background(accent, h=H):
    size = (W * S, h * S)
    grad = Image.linear_gradient("L").resize(size)
    bg = Image.composite(Image.new("RGB", size, BG_BOT), Image.new("RGB", size, BG_TOP), grad).convert("RGBA")
    glow = Image.new("RGBA", size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((W * S * 0.55, -h * S * 0.45, W * S * 1.25, h * S * 0.4), fill=accent + (70,))
    gd.ellipse((-W * S * 0.25, h * S * 0.75, W * S * 0.3, h * S * 1.3), fill=accent + (34,))
    glow = glow.filter(ImageFilter.GaussianBlur(110 * S // 2))
    out = Image.alpha_composite(bg, glow)
    dots = Image.new("RGBA", size, (0, 0, 0, 0))                       # subtle dot grid
    dd = ImageDraw.Draw(dots)
    for gx in range(36, W, 36):
        for gy in range(36, h, 36):
            dd.ellipse(((gx - 1) * S, (gy - 1) * S, (gx + 1) * S, (gy + 1) * S), fill=(255, 255, 255, 16))
    out = Image.alpha_composite(out, dots)
    bar = Image.new("RGBA", size, (0, 0, 0, 0))                        # glowing accent line at the top edge
    ImageDraw.Draw(bar).rounded_rectangle((W * S * 0.12, 0, W * S * 0.88, 6 * S), radius=3 * S, fill=accent + (255,))
    out = Image.alpha_composite(out, bar.filter(ImageFilter.GaussianBlur(5 * S)))
    return Image.alpha_composite(out, bar)


def _avatar(img, draw, cx, cy, d, accent, avatar_bytes, initial, gray=False):
    r = d // 2
    box = ((cx - r) * S, (cy - r) * S, (cx + r) * S, (cy + r) * S)
    halo = Image.new("RGBA", img.size, (0, 0, 0, 0))                    # soft glow behind the avatar
    ImageDraw.Draw(halo).ellipse((box[0] - 26 * S, box[1] - 26 * S, box[2] + 26 * S, box[3] + 26 * S), fill=accent + (90,))
    img.alpha_composite(halo.filter(ImageFilter.GaussianBlur(22 * S)))
    # ring
    draw.ellipse((box[0] - 9 * S, box[1] - 9 * S, box[2] + 9 * S, box[3] + 9 * S), outline=accent + (255,), width=4 * S)
    pic = None
    if avatar_bytes:
        try:
            pic = Image.open(io.BytesIO(avatar_bytes)).convert("RGB")
        except Exception:
            pic = None
    if pic is None:
        pic = Image.new("RGB", (d * S, d * S))
        pd = ImageDraw.Draw(pic)
        for y in range(d * S):
            k = y / (d * S)
            pd.line([(0, y), (d * S, y)], fill=tuple(int(a * (1 - k) + b * k) for a, b in zip(accent, (30, 40, 60))))
        pd.text((d * S // 2, d * S // 2), (initial or "?")[:1].upper(), font=_font("ExtraBold", int(d * 0.5)),
                fill=(255, 255, 255), anchor="mm")
    else:
        side = min(pic.size)
        pic = pic.crop(((pic.width - side) // 2, (pic.height - side) // 2, (pic.width + side) // 2, (pic.height + side) // 2))
        pic = pic.resize((d * S, d * S), Image.LANCZOS)
    if gray:
        pic = Image.blend(pic, pic.convert("L").convert("RGB"), 0.85)
    mask = Image.new("L", (d * S, d * S), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, d * S - 1, d * S - 1), fill=255)
    img.paste(pic, (box[0], box[1]), mask)


def _badge(draw, cx, cy, kind, color):
    r = 24
    draw.ellipse(((cx - r) * S, (cy - r) * S, (cx + r) * S, (cy + r) * S), fill=color + (255,), outline=(12, 16, 24, 255), width=5 * S)
    w = 5 * S
    if kind == "x":
        a = 9
        draw.line(((cx - a) * S, (cy - a) * S, (cx + a) * S, (cy + a) * S), fill=(255, 255, 255), width=w)
        draw.line(((cx - a) * S, (cy + a) * S, (cx + a) * S, (cy - a) * S), fill=(255, 255, 255), width=w)
    elif kind == "check":
        draw.line(((cx - 10) * S, cy * S, (cx - 3) * S, (cy + 8) * S, (cx + 11) * S, (cy - 8) * S), fill=(255, 255, 255), width=w, joint="curve")
    elif kind == "plus":
        draw.line(((cx - 10) * S, cy * S, (cx + 10) * S, cy * S), fill=(255, 255, 255), width=w)
        draw.line((cx * S, (cy - 10) * S, cx * S, (cy + 10) * S), fill=(255, 255, 255), width=w)
    elif kind == "clock":
        draw.ellipse(((cx - 11) * S, (cy - 11) * S, (cx + 11) * S, (cy + 11) * S), outline=(255, 255, 255), width=4 * S)
        draw.line((cx * S, (cy - 7) * S, cx * S, cy * S, (cx + 6) * S, (cy + 3) * S), fill=(255, 255, 255), width=3 * S)


def _tiles(draw, y, tiles, accent, h=112):
    n = len(tiles)
    gap = 18
    tw = (W - 2 * PAD - gap * (n - 1)) // n
    for i, (label, value, hl) in enumerate(tiles):
        x0 = PAD + i * (tw + gap)
        _rr(draw, (x0, y, x0 + tw, y + h), 20,
            fill=_mix(accent, (14, 20, 28), 0.2) if hl else TILE,
            outline=accent if hl else TILE_LINE, width=2 if hl else 1)
        if hl:
            _rr(draw, (x0 + 22, y + (5 if h < 104 else 10), x0 + 62, y + (8 if h < 104 else 14)), 2, fill=accent + (255,))
        small = h < 104
        _t(draw, (x0 + 22, y + (15 if small else 20)), label.upper(), "SemiBold", 17, accent if hl else MUT)
        _t(draw, (x0 + 22, y + (38 if small else 52)), str(value), "ExtraBold", 34 if small else 38, TXT, max_w=tw - 40, min_size=20)


def _progress(draw, y, frac, left_label, right_label, accent, done_color):
    x0, x1 = PAD, W - PAD
    _rr(draw, (x0, y, x1, y + 16), 8, fill=LINE)
    frac = max(0.0, min(1.0, frac))
    if frac > 0.01:
        _rr(draw, (x0, y, x0 + max(18, int((x1 - x0) * frac)), y + 16), 8, fill=done_color + (255,))
    mx = x0 + int((x1 - x0) * frac)
    draw.ellipse(((mx - 11) * S, (y - 5) * S, (mx + 11) * S, (y + 21) * S), fill=(255, 255, 255, 255))
    _t(draw, (x0, y + 34), left_label, "SemiBold", 19, TXT)
    _t(draw, (x1, y + 34), right_label, "SemiBold", 19, MUT, anchor="ra")


def _finish(img, h=H) -> bytes:
    out = img.convert("RGB").resize((W, h), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def stamp_test(png: bytes) -> bytes:
    """Return the card unchanged so a test alert looks identical to a real detection card."""
    return png


def render(*, accent: str, platform: str, tag: str, pill: str, headline: str, sub: str, name: str, handle: str,
           line3: str = "", tiles=(), progress=None, footer_left: str = "", footer_right: str = "",
           avatar: bytes | None = None, badge: str | None = None, gray: bool = False, byline: str = "") -> bytes:
    ac = ACCENT[accent]
    H_ = H                                   # every card shares one size, so editing a message in place never crops
    img = _background(ac, H_)
    d = ImageDraw.Draw(img, "RGBA")
    _rr(d, (14, 14, W - 14, H_ - 14), 34, outline=LINE, width=2)

    # top row: platform chip + status pill
    pc = PLATFORM_COLOR.get(platform, ac)
    chip_w = int(d.textlength(tag, font=_font("SemiBold", 20)) / S) + 64
    _rr(d, (PAD, 44, PAD + chip_w, 88), 22, fill=CHIP, outline=TILE_LINE)
    d.ellipse(((PAD + 20) * S, 60 * S, (PAD + 32) * S, 72 * S), fill=pc + (255,))
    _t(d, (PAD + 44, 66), tag, "SemiBold", 20, TXT, anchor="lm")
    pw = int(d.textlength(pill, font=_font("ExtraBold", 20)) / S) + 52
    _rr(d, (W - PAD - pw, 44, W - PAD, 88), 22, fill=ac + (255,))
    _t(d, (W - PAD - pw / 2, 66), pill, "ExtraBold", 20, (12, 16, 24), anchor="mm")

    # identity
    _avatar(img, d, PAD + 74, 190, 132, ac, avatar, name[:1] or handle[:1], gray=gray)
    if badge:
        _badge(d, PAD + 74 + 50, 190 + 50, badge, ac)
    tx = PAD + 74 + 66 + 40
    _t(d, (tx, 142), name, "ExtraBold", 46, TXT, max_w=W - tx - PAD, min_size=26)
    _t(d, (tx, 200), handle, "Medium", 28, MUT, max_w=W - tx - PAD, min_size=18)
    if line3:
        _t(d, (tx, 242), line3, "Regular", 21, MUT, max_w=W - tx - PAD, min_size=15)

    d.line((PAD * S, 292 * S, (W - PAD) * S, 292 * S), fill=LINE, width=S)

    # headline
    _t(d, (PAD, 318), headline, "ExtraBold", 60, ac, max_w=W - 2 * PAD, min_size=32)
    sub_w = W - 2 * PAD
    if byline:                                    # "Removed by <name>" chip, right side of the sub line
        bw = int(d.textlength(byline, font=_font("SemiBold", 20)) / S) + 44
        _rr(d, (W - PAD - bw, 371, W - PAD, 413), 21, fill=CHIP, outline=TILE_LINE)
        _t(d, (W - PAD - bw / 2, 392), byline, "SemiBold", 20, ac, anchor="mm")
        sub_w = W - 2 * PAD - bw - 20
    _t(d, (PAD, 392), sub, "Regular", 24, MUT, max_w=sub_w, min_size=16)

    if tiles:
        _tiles(d, 430 if progress else 440, tiles, ac, h=94 if progress else 112)
    if progress:
        _progress(d, 552, *progress, ac, ac)

    _t(d, (PAD, H_ - 38), footer_left, "Medium", 18, MUT, anchor="lm", max_w=W - 2 * PAD - 260, min_size=13)
    _t(d, (W - PAD, H_ - 38), footer_right or "SOCIAL MONITOR", "SemiBold", 17, MUT, anchor="rm")
    return _finish(img, H_)


# ------------------------------------------------------------------ event -> card
def _dt(ts) -> str:
    from .util import fmt_dt
    return fmt_dt(ts)


def _dur_long(sec) -> str:
    from .util import fmt_hms_long
    return fmt_hms_long(sec)


def _dur(sec) -> str:
    from .util import fmt_duration
    return fmt_duration(sec)


def _num(v) -> str:
    return "—" if v is None else f"{int(v):,}"


def _snap(t: dict, o) -> dict:
    snap = {}
    try:
        snap = json.loads(t.get("snapshot") or "{}")
    except Exception:
        pass
    if o is not None and getattr(o, "data", None):
        snap.update({k: v for k, v in o.data.items() if v is not None})
    return snap


def _identity(t: dict, snap: dict, meta: dict) -> tuple[str, str, str]:
    """name, handle line, extra line"""
    ty, p = t["ttype"], t["platform"]
    if ty == "story":
        h = meta.get("handle", "")
        return clean(snap.get("full_name") or t.get("display_name"), h) or h, f"@{h}", f"Story ID {meta.get('story_id', '')}"
    if ty in ("account", "verify"):
        u = snap.get("username") or t["norm"]
        if p == "facebook":
            return clean(snap.get("full_name") or t.get("display_name"), "Facebook page"), clean(t["value"].split("facebook.com/")[-1])[:40], ""
        return clean(snap.get("full_name") or t.get("display_name"), u), f"@{u}", ""
    if ty in ("channel", "bot"):
        u = snap.get("username") or t["norm"]
        return clean(snap.get("title") or t.get("display_name"), u), (f"@{u}" if not u.startswith("+") else "invite link"), ""
    owner = snap.get("owner") or ""
    return clean(owner, "Post / Reel") or "Post / Reel", t["value"].replace("https://", "")[:60], ""


def _byline(event: str, t: dict, extra: dict) -> str:
    by = (extra.get("_by") or "")[:16]
    if not by or event == "added":
        return ""
    if event == "back_online":
        lab = "Unbanned by"
    elif event == "changed":
        lab = "Watched by"
    else:
        st = extra.get("new_status")
        lab = ("Removed by" if t["ttype"] in ("story", "reel") and st in ("removed_early", "deleted")
               else "Banned by" if st == "banned" else "Watched by")
    return f"{lab} {by}"


def card_for_event(t: dict, event: str, o, extra: dict | None = None, avatar: bytes | None = None,
                   interval_min: int | None = None) -> bytes:
    extra = extra or {}
    meta = {}
    try:
        meta = json.loads(t.get("meta") or "{}")
    except Exception:
        pass
    snap = _snap(t, o)
    name, handle, line3 = _identity(t, snap, meta)
    p, ty = t["platform"], t["ttype"]
    tag = f"{PLATFORM_NAME.get(p, p.upper())}  ·  {TYPE_NAME.get(ty, ty.upper())}"
    src = {"private_api": "Private API", "private_api2": "Private API 2", "socialcrawl": "SocialCrawl", "hasdata": "HasData", "userbot": "Userbot",
           "storybot": "Story Bot", "timer": "Timer", "test": "Test", "profilebot": "Profile Bot"}.get(((o.source if o else "") or "").split(" ")[0], "API")
    fol, fing, posts = snap.get("followers", t.get("followers")), snap.get("following", t.get("following")), snap.get("posts", t.get("posts"))
    det = t.get("status_changed_at") or time.time()
    tf = _dur(det - t["added_at"])
    foot = f"Added {_dt(t['added_at'])}"
    hide = bool(extra.get("_hide"))                    # normal users never see the source / interval
    srcs = "" if hide else f"  ·  {src}"
    kw = dict(platform=p, tag=tag, name=name, handle=handle, line3=line3, avatar=avatar, byline=_byline(event, t, extra))

    if event == "added":
        tiles = [] if hide else [("Check every", f"{interval_min or '—'} min", True)]
        if ty == "verify":
            vv = snap.get("verified")
            tiles += [("Blue tick", "VERIFIED" if vv else ("NOT VERIFIED" if vv is False else "—"), False),
                      ("Followers", _num(fol), False), ("Posts", _num(posts), False)]
        elif ty == "bot":
            tiles += [("Bot status", "ONLINE", False)]
        elif ty == "account":
            tiles += [("Followers", _num(fol), False), ("Following", _num(fing), False), ("Posts", _num(posts), False)]
        elif ty == "channel":
            tiles += [("Subscribers", _num(snap.get("subscribers")), False)]
        elif ty == "story":
            left = max(0, meta.get("expires_at", 0) - time.time())
            tiles += [("Time left", _dur(left), False), ("Posted", _dt(meta.get("posted_at")).split(" • ")[-1][:8], False)]
        return render(accent="blue", pill="WATCHING", headline="ADDED TO WATCHLIST",
                      sub=("You will be alerted on any change" if hide else f"Details by {src}  ·  you will be alerted on any change"),
                      tiles=tiles, badge="plus",
                      footer_left=foot, **kw, **_story_prog(t, meta, ty))

    if event == "back_online":
        tiles = [("Time Taken For Unban", _dur_long(extra.get("downtime")), True)]
        if ty == "account":
            tiles += [("Followers", _num(fol), False), ("Following", _num(fing), False), ("Posts", _num(posts), False)]
        return render(accent="green", pill="RESTORED", headline="BACK ONLINE", sub="Account / content is live again",
                      tiles=tiles, badge="check", footer_left=f"Back at {_dt(time.time())}{srcs}", **kw)

    if event == "changed" and ty == "verify":
        gained = any("GAINED" in c for c in extra.get("changes", []))
        return render(accent="blue" if gained else "amber", pill="BLUE TICK" if gained else "TICK LOST",
                      headline="BLUE TICK GAINED" if gained else "BLUE TICK REMOVED",
                      sub="The account is now verified" if gained else "The account is no longer verified",
                      tiles=[("Watching for", _dur(time.time() - t["added_at"]), True),
                             ("Blue tick", "VERIFIED" if gained else "REMOVED", False),
                             ("Followers", _num(fol), False), ("Posts", _num(posts), False)],
                      badge="check" if gained else "x", footer_left=f"{foot}  →  {_dt(time.time())}{srcs}", **kw)

    if event == "changed":
        return render(accent="purple", pill="CHANGE", headline="PROFILE CHANGED",
                      sub="  ·  ".join(c.split(" ", 1)[-1] for c in extra.get("changes", [])),
                      tiles=[("Followers", _num(fol), False), ("Following", _num(fing), False), ("Posts", _num(posts), False)],
                      footer_left=_dt(time.time()), **kw)

    # event == "down"
    st = extra.get("new_status", t["status"])
    detected = f"Detected {_dt(det)}{srcs}" + (f"  ·  {extra['fails']} fails" if extra.get("fails") and not hide else "")
    tiles, prog = [("Time frame", tf, True)], {}
    if ty == "story":
        live = det - meta.get("posted_at", t["added_at"])
        if st == "removed_early":
            left = max(0, meta.get("expires_at", det) - det)
            tiles += [("Story was live", _dur(live), False), ("Was left", _dur(left), False)]
            prog = dict(progress=(live / 86400, f"Removed after {_dur(live)}", f"{_dur(left)} was left of 24h"))
            return render(accent="red", pill="REMOVED EARLY", headline="STORY REMOVED", sub="The story disappeared before its 24 hours were over",
                          tiles=tiles, badge="x", gray=True, footer_left=f"{foot}  →  {detected}", **kw, **prog)
        return render(accent="amber", pill="EXPIRED", headline="STORY EXPIRED", sub="24 hours completed — natural expiry (not a ban)",
                      tiles=[("Time frame", tf, True), ("Lived", "24h 0m 0s", False)], badge="clock",
                      progress=(1.0, "24h complete", "expired"), footer_left=f"{foot}  →  {detected}", **kw)
    if ty == "account":
        tiles += [("Followers", _num(fol), False), ("Following", _num(fing), False), ("Posts", _num(posts), False)]
        table = {"banned": ("red", "BANNED", "ACCOUNT BANNED", "Profile not found — banned, deleted or username changed", "x"),
                 "private": ("amber", "PRIVATE", "WENT PRIVATE", "Profile ab private ho gayi", "clock"),
                 "inaccessible": ("amber", "NO ACCESS", "NOT ACCESSIBLE", "The account cannot be accessed", "x"),
                 "restricted": ("amber", "RESTRICTED", "RESTRICTED", "The account has been restricted", "x")}
    elif ty == "bot":
        table = {"banned": ("red", "NOT FOUND", "BOT NOT FOUND", "Bot banned / deleted / username changed", "x"),
                 "inaccessible": ("amber", "NO ACCESS", "NOT ACCESSIBLE", "The bot cannot be accessed", "x"),
                 "restricted": ("amber", "RESTRICTED", "RESTRICTED", "Telegram applied a restriction", "x")}
    elif ty == "channel":
        tiles += [("Subscribers", _num(snap.get("subscribers")), False)]
        table = {"banned": ("red", "NOT FOUND", "CHANNEL NOT FOUND", "Channel banned / deleted / username changed", "x"),
                 "inaccessible": ("amber", "NO ACCESS", "NOT ACCESSIBLE", "Private, or banned for the userbot", "x"),
                 "restricted": ("amber", "RESTRICTED", "RESTRICTED", "Telegram ne restriction lagayi", "x")}
    else:
        tiles += [("Platform", PLATFORM_NAME.get(p, p).title(), False)]
        table = {"deleted": ("red", "DELETED", "POST REMOVED", "This reel / video is no longer available", "x")}
    ac, pill, head, sub, badge = table.get(st, ("red", st.upper(), st.upper(), "", "x"))
    return render(accent=ac, pill=pill, headline=head, sub=sub, tiles=tiles, badge=badge, gray=(ac == "red"),
                  footer_left=f"{foot}  →  {detected}", **kw)


def _story_prog(t, meta, ty):
    if ty != "story":
        return {}
    total = 86400
    done = max(0.0, min(total, time.time() - meta.get("posted_at", t["added_at"])))
    return {"progress": (done / total, f"{_dur(done)} elapsed", f"{_dur(total - done)} left")}


# ------------------------------------------------------------------ profile / owner card
def profile_card(name: str, uid, role: str, tiles: list[tuple[str, str]], status_line: str = "ONLINE",
                 avatar: bytes | None = None, sub: str = "", username: str | None = None, banner=None) -> bytes:
    ac = {"OWNER": ACCENT["purple"], "ADMIN": ACCENT["green"]}.get(role.upper(), ACCENT["blue"])
    badge = role.upper()
    if banner:
        ac = ACCENT.get(banner[3], ac)
        if len(banner) > 4 and banner[4] and badge not in ("OWNER", "ADMIN"):
            badge = banner[4]
    img = _background(ac)
    d = ImageDraw.Draw(img, "RGBA")
    _rr(d, (14, 14, W - 14, H - 14), 34, outline=LINE, width=2)
    _t(d, (PAD, 66), "SOCIAL MEDIA BAN STATUS TRACKER", "SemiBold", 19, MUT, anchor="lm")
    pw = int(d.textlength(badge, font=_font("ExtraBold", 20)) / S) + 52
    _rr(d, (W - PAD - pw, 44, W - PAD, 88), 22, fill=ac + (255,))
    _t(d, (W - PAD - pw / 2, 66), badge, "ExtraBold", 20, (12, 16, 24), anchor="mm")
    name = clean(name)
    if len(name) < 2:                                   # unreadable styled name -> fall back to @username
        name = clean(username) or name or "User"
    _avatar(img, d, PAD + 74, 200, 132, ac, avatar, name[:1])
    tx = PAD + 74 + 66 + 40
    _t(d, (tx, 150), name, "ExtraBold", 50, TXT, max_w=W - tx - PAD, min_size=28)
    who = (f"@{username}   ·   " if username else "") + f"ID {uid}"
    _t(d, (tx, 214), who, "Medium", 26, MUT, max_w=W - tx - PAD, min_size=16)
    if sub:
        _t(d, (tx, 258), sub, "Regular", 22, MUT, max_w=W - tx - PAD, min_size=14)
    d.line((PAD * S, 322 * S, (W - PAD) * S, 322 * S), fill=LINE, width=S)
    if banner:
        head, subl, prog, col = banner[:4]
        c = ACCENT.get(col, ac)
        _rr(d, (PAD, 346, PAD + 14, 380), 7, fill=c + (255,))
        _t(d, (PAD + 30, 344), head, "ExtraBold", 40, c, max_w=W - 2 * PAD - 30, min_size=24)
        _t(d, (PAD, 392), subl, "Medium", 21, TXT, max_w=W - 2 * PAD, min_size=14)
        if prog is not None:
            _rr(d, (PAD, 424, W - PAD, 434), 5, fill=LINE)
            if prog > 0.01:
                _rr(d, (PAD, 424, PAD + max(14, int((W - 2 * PAD) * min(1.0, prog))), 434), 5, fill=c + (255,))
    else:
        _t(d, (PAD, 344), "WELCOME BACK" if role.upper() in ("OWNER", "ADMIN") else "WELCOME", "ExtraBold", 40, TXT, max_w=W - 2 * PAD)
        _t(d, (PAD, 394), "Real-time ban & removal monitoring for Instagram, Facebook, TikTok and Telegram",
           "Regular", 21, MUT, max_w=W - 2 * PAD, min_size=15)
    _tiles(d, 448, [(a, b, i == 0) for i, (a, b) in enumerate(tiles[:4])], ac, h=104)
    d.ellipse((PAD * S, (H - 48) * S, (PAD + 16) * S, (H - 32) * S), fill=ACCENT["green"] + (255,))
    _t(d, (PAD + 28, H - 40), f"Global status: {status_line}", "SemiBold", 19, TXT, anchor="lm")
    _t(d, (W - PAD, H - 40), "SOCIAL MONITOR", "SemiBold", 17, MUT, anchor="rm")
    return _finish(img)


def section_card(title: str, sub: str = "", accent: str = "blue", tag: str = "SOCIAL MONITOR") -> bytes:
    """Header card for every menu / settings screen. Same size as all other cards (no cropping on edit)."""
    ac = ACCENT.get(accent, ACCENT["blue"])
    img = _background(ac, H)
    ring = Image.new("RGBA", img.size, (0, 0, 0, 0))                    # decorative rings
    rd = ImageDraw.Draw(ring)
    for k, a in ((300, 46), (220, 70), (140, 110)):
        cx, cy = (W - 170) * S, 380 * S
        rd.ellipse((cx - k * S, cy - k * S, cx + k * S, cy + k * S), outline=ac + (a,), width=3 * S)
    img = Image.alpha_composite(img, ring)
    d = ImageDraw.Draw(img, "RGBA")
    _rr(d, (14, 14, W - 14, H - 14), 34, outline=LINE, width=2)
    _t(d, (PAD, 66), tag, "SemiBold", 19, MUT, anchor="lm")
    _rr(d, (W - PAD - 150, 44, W - PAD, 88), 22, fill=CHIP, outline=TILE_LINE)
    d.ellipse(((W - PAD - 128) * S, 60 * S, (W - PAD - 116) * S, 72 * S), fill=ACCENT["green"] + (255,))
    _t(d, (W - PAD - 104, 66), "LIVE", "SemiBold", 18, TXT, anchor="lm")
    _t(d, (PAD, 232), clean(title, "Social Monitor"), "ExtraBold", 76, TXT, max_w=W - 2 * PAD - 80, min_size=36)
    _rr(d, (PAD, 340, PAD + 96, 348), 4, fill=ac + (255,))
    if sub:
        _t(d, (PAD, 392), clean(sub), "Regular", 28, MUT, max_w=W - 2 * PAD - 80, min_size=16)
    _t(d, (PAD, H - 38), "Real-time ban & removal monitoring", "Medium", 18, MUT, anchor="lm")
    _t(d, (W - PAD, H - 38), "SOCIAL MONITOR", "SemiBold", 17, MUT, anchor="rm")
    return _finish(img, H)
