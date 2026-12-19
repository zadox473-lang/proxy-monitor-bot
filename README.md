# Social Monitor

Private Telegram bot that watches social accounts and tells you the moment something changes.

**Monitors:** Instagram (account, story, reel, blue tick), Facebook (account, reel), TikTok (account, reel),
Telegram channels and bots. Snapchat, X, YouTube, GitHub and Pinterest are planned.

**Highlights:** consecutive-fail confirmation, ban / removal / back-online alerts with exact time frames,
premium image cards, status feed to a channel or group, plans + referral + free trial, admin panel inside the bot
(`/admin`), settings backup / restore, broadcast.

## Setup
```
python3 -m venv myenv && source myenv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # fill BOT_TOKEN, OWNER ids, SECRET_KEY (24+ random chars)
python main.py            # or: systemctl enable --now social-monitor (see social-monitor.service)
```
All API keys, the private API URL, proxies and the userbot login are set inside the bot (`/admin`), never in the repo.
Never commit `.env`, `data/`, `*.db` or `*.session` files.
