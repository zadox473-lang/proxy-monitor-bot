# Social Monitor (private Telegram bot + Admin Panel)

Instagram (ID / reel / story) • Facebook (account / reel) • TikTok (account / video) • Telegram channels
Ban / removal hote hi detailed alert + time frame. Sab ek hi process me: **bot + scheduler + userbot + admin panel**.

## Setup (VPS)
```bash
cd social_monitor
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # sirf BOT_TOKEN, ADMIN_IDS, PRIVATE_IG_API bharo
python main.py
```
Admin panel **bot ke andar** hai: bot ko `/admin` bhejo (ya Main Menu → 🛠 Admin Panel). Web panel optional hai (`PANEL_ENABLED=1`, tab ADMIN_PASSWORD + SECRET_KEY chahiye).
24x7 ke liye `social-monitor.service` (systemd) use karo.

## /admin me ye sab hota hai
1. **🔑 API & Keys**: SocialCrawl / HasData key (pehle test, pass hone par hi save), Private API URL + test.
2. **⏱ Intervals**: har platform/type ka time (preset buttons ya custom `5m` / `2h`).
3. **⚙️ Settings**: fails before alert, retry delay, recovery watch, private API via proxy.
4. **🌐 Proxies**: proxy.txt file bhejo (ya paste) → alive/dead test, list, delete dead.
5. **🤖 Userbot**: api_id/api_hash ([my.telegram.org](https://my.telegram.org)) + phone → OTP (+2FA). Code `1-2-3-4-5` format me bhejna (seedha bhejne par Telegram block karta hai).
6. **👥 Users**: allow/block, limit, ID se add. Naye user ki request admin ko Allow/Reject button ke saath aati hai.

## Ban detection flow
1. Check fail → turant alert NAHI. Default 60s baad re-check (Settings me badal sakte ho).
2. `consecutive fails` (default 2) poore → Instagram account ke liye **SocialCrawl → HasData** se confirm.
3. Confirm = alert (followers/following/posts last known + Time Frame since watch + source).
4. Timeout / bad key / no credits / proxy error = **error**, kabhi ban nahi maana jaata (sirf admin ko warning).
5. Banned account chalta rehta hai (recovery watch, default 30 min) → wapas aaya to **BACK ONLINE** + downtime.
6. Story: IDs me time embedded hota hai, isliye "kitna time bacha" exact. 24h se pehle gayi = REMOVED EARLY, baad me = EXPIRED (ban nahi).

## Jo abhi supported NAHI hai (honest)
- **TikTok story / Facebook story**: SocialCrawl docs me endpoint hi nahi hai → bot me "(soon)" dikhta hai.
- Facebook reel: by-URL reel endpoint nahi, `/facebook/post` try karta hai (best effort).
- Facebook/TikTok ke "not found" ka exact error format docs me nahi — isliye 404 = gone maana, 2 baar lagatar aane par alert.
- HasData ka response format docs me poora nahi — "ok" tabhi jab profile fields mile, "gone" sirf HTTP 404 pe.

## Credits (cost)
SocialCrawl: profile 1, post 1, **stories 5**. HasData profile ~10. Story interval chhota mat rakho (15 min ≈ 480 credits/din per handle).

## Proxies kahan use hote hain
Tumhari private API ka call proxy se bhejne ka option (Settings → checkbox, default OFF). Dhyan: proxy sirf *tumhare server tak ka* route badalta hai,
API ka apna Instagram-facing IP nahi. Agar tumhari API `proxy` parameter leti hai to batao — 1 line me add ho jayega.

## Tests
`python tests/test_engine.py` • `python tests/test_botadmin.py` • `python tests/smoke_admin.py`

## Future edits ka map
| Kya badalna hai | File |
|---|---|
| Alert text / format | `app/notify.py` |
| Buttons / colors | `app/keyboards.py` |
| Bot flow | `app/bot.py` |
| Ban logic / consecutive fails | `app/engine.py` (`process`) |
| Naya platform / API endpoint | `app/providers.py` + `app/engine.py` (`run_check`, `normalize_target`) |
| Admin panel (bot me) | `app/bot_admin.py` |
| Web panel (optional) | `app/admin.py`, `app/templates/` |
