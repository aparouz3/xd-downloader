<div align="center">

# XD Downloader

**A self-hosted Telegram bot that downloads video & audio from 1000+ sites.**

[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Bot API](https://img.shields.io/badge/Telegram%20Bot%20API-10.0-2AABEE?logo=telegram&logoColor=white)](https://core.telegram.org/bots/api)
[![python-telegram-bot](https://img.shields.io/badge/python--telegram--bot-%E2%89%A522.8-2AABEE?logo=telegram&logoColor=white)](https://docs.python-telegram-bot.org/)
[![yt-dlp](https://img.shields.io/badge/engine-yt--dlp%20%2B%20ffmpeg-FF0000?logo=youtube&logoColor=white)](https://github.com/yt-dlp/yt-dlp)
[![License: MIT](https://img.shields.io/badge/license-MIT-4C9A42.svg)](LICENSE)

*YouTube · X/Twitter · Instagram · TikTok · Reddit · Facebook · Vimeo · SoundCloud · anything `yt-dlp` supports*

</div>

---

## Highlights

| | |
|---|---|
| 🎬 **Quality picker** | 480p / 720p / 1080p / Best, or a one-tap **⚡ Quick** mode that just delivers. |
| 🖼️ **X photo albums** | Multi-photo posts arrive as one Telegram album — no quality prompt. |
| 📸 **Instagram & YouTube posts** | Instagram `/p/` carousels and YouTube community posts with multiple images arrive as photo albums — including when the bot is only `@`-mentioned. |
| 🎙️ **`/mp3`** | Prefix any link with `/mp3` to extract audio only. |
| 📸 **`/dp`** | Instagram profile-picture downloader. |
| 📝 **Captions & threads** | Post text, author signature and full self-reply chains are preserved. |
| 🌐 **Guest Mode** | Mention the bot *inside any chat* — it replies right there (Bot API 10.0). |
| 👥 **Multi-user panel** | Grant/revoke access for other users from `/panel`. |
| 📤 **Channel publishing** | One button re-posts a result natively into your channel. |
| 🧹 **500 MB aware** | Housekeeping script keeps the whole account inside a 500 MB quota. |

---

## How a download works

```
user sends a link
      │
      ▼
┌──────────────┐   ⚡ Quick    ┌────────────────┐
│  mode check  ├──────────────▶  auto-download │──┐
└──────┬───────┘               └────────────────┘  │
       │ 🎬 Pro                                  ▼
       ▼                                    send video
┌──────────────┐                            (+ caption)
│quality picker│
└──────┬───────┘
       ▼
   yt-dlp → ffmpeg → Telegram (≤ 50 MB per file)
```

## Guest Mode — mention the bot anywhere

When someone `@mentions` the bot in a chat it is **not** a member of, Bot API 10.0
delivers a `guest_message` update and the bot answers **exactly once** via
`answerGuestQuery`:

1. **Cached already?** → the existing file is re-sent inline (a `file_id`, zero bandwidth).
2. **Otherwise** → an inline message with a **deep link** that carries the URL into the
   reader's private chat, where the normal flow finishes.
3. **Auto-upgrade** → in the background the bot resolves a *public stream URL*
   (`video.twimg.com` / `pbs.twimg.com` for X, `yt-dlp -g` elsewhere) and edits the
   very same inline message into the real video or photo with `editMessageMedia`.
4. **Multi-slide posts** → `answerGuestQuery` can build exactly **one** message, so a
   carousel can never be rendered inside the reply — that is why only the first slide
   used to show up. The whole set is posted instead as a media group **into the chat
   where the bot was mentioned** (`_guest_send_album`, public URLs, no download), and
   the inline reply becomes a `📸 N اسلاید آماده شد — پایین ⬇️` header. If Telegram
   refuses the album, it falls back to slide 1 with the slide count spelled out.

> **Privacy by design:** guest content is **never** pushed into a chat that did not ask
> for it — not the admin's, never a third party's. A single guest result appears only in
> the chat that requested it (Telegram fetches the public URL itself). The multi-slide
> album above is the one deliberate exception: it has exactly **one** destination, the
> chat that mentioned the bot, because an inline reply can hold only one media item.
> The deep-link button stays on the message as a manual fallback (expired or
> geo-blocked streams, files over the bot upload limit).

## Admin panel — multi-user access

The bot ships with a small access-control layer:

* **Main admin** — `ALLOWED_USER_ID`. Only this account can open the panel, add or
  remove users, and publish to the channel.
* **Panel users** — persisted in `users.json` next to `bot.py` (git-ignored).
* **Env users** — `ALLOWED_USER_IDS`, for accounts you'd rather keep out of the file.

| Command | Who | What |
|---|---|---|
| `/panel` | admin | Interactive panel: add / list / delete / refresh / status |
| `/add <id>` | admin | Grant access — or reply to the user's message with `/add` |
| `/del <id>` | admin | Revoke access (the main admin can never be removed) |
| `/users` | admin | Current allow-list |
| `/whoami` | **everyone** | Shows your numeric Telegram id — how a stranger asks for access |
| `/cancel` | everyone | Aborts a pending `/add` / `/del` input |

A user who is not allowed yet gets their numeric id automatically on `/start`,
so they can hand it straight to the admin.

---

## Quick start

### 1. Requirements

```bash
sudo apt update && sudo apt install -y ffmpeg python3 python3-pip git
```

### 2. Install

```bash
git clone https://github.com/aparouz3/xd-downloader.git
cd xd-downloader
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

### 3. Configure

```bash
export XD_BOT_TOKEN="123456:YOUR-BOT-TOKEN"
export ALLOWED_USER_ID="YOUR_TELEGRAM_USER_ID"
```

or put the token in `token.txt` (git-ignored) — `bot.py` reads either.

### 4. Run

```bash
python bot.py
```

### 5. Run as a service (optional)

```bash
sudo cp xd-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now xd-bot
journalctl -u xd-bot -f
```

---

## Configuration

### Bot

| Variable | Default | Description |
|---|---|---|
| `XD_BOT_TOKEN` | — | Bot token from [@BotFather](https://t.me/BotFather). |
| `ALLOWED_USER_ID` | `5669842121` | **Main admin** (numeric Telegram id). |
| `ALLOWED_USER_IDS` | *(empty)* | Extra allowed ids, separated by `,` ` ` or `;`. |
| `XD_DOWNLOAD_DIR` | `/root/xd-downloader/downloads` | Scratch directory for downloads. |

### Guest Mode

| Variable | Default | Description |
|---|---|---|
| `XD_GUEST_MODE` | `1` | Enable `@mention` replies in foreign chats. |
| `XD_GUEST_ALLOW_GROUPS` | `0` | Also respond inside groups/supergroups. |
| `XD_GUEST_DIRECT` | `1` | Serve an already-downloaded file inline when possible. |
| `XD_GUEST_DELIVER` | `1` | Auto-upgrade the reply with a public stream URL. |
| `XD_GUEST_QUALITY` | `1080p` | Height cap used while resolving guest streams. |
| `XD_GUEST_ALLOWED_IDS` | *(empty)* | Restrict guest summons to these ids only. |
| `XD_GUEST_DENY_NOTICE` | `0` | Reply to unauthorised mentions instead of staying silent. |
| `XD_GUEST_TOKEN_TTL` | `3600` | Lifetime (seconds) of a deep-link token. |

### Housekeeping (host side)

| Variable | Default | Description |
|---|---|---|
| `XD_QUOTA_KB` | `512000` | Account quota, 500 MB. |
| `XD_MAX_KB` | `102400` | Cap for the `downloads/` directory (100 MB). |
| `XD_MAX_AGE` | `20` | Minutes before an orphaned download is deleted. |
| `XD_EMERG_KB` | `460800` | 450 MB — trigger the emergency purge. |

---

## Disk management for a 500 MB quota

Shared cPanel accounts are usually quota-limited rather than space-limited, so
housekeeping (`xd_clean.sh`, pushed by `host_tool.py` and run every minute from
cron) is tuned for **500 MB total**:

1. **Orphan sweep** — downloads untouched for > 20 min are deleted (never touches
   an active transfer).
2. **Size cap** — `downloads/` is trimmed oldest-first down to **100 MB**.
3. **Log rotation** — `bot.log` capped at **2 MB**, the setup log at **256 KB**.
4. **Cache purge** — `pip`, `yt-dlp`, `__pycache__` and `tmp/` are cleared.
5. **Single instance** — stray bot processes are killed so `getUpdates` stays clean.
6. **Quota guard** — a whole-account `du` runs at most every **10 minutes**; at
   **450 MB (90 %)** an emergency purge kicks in and reports to the setup log.

---

## Project layout

```
xd-downloader/
├── bot.py               # the entire bot (config, guest mode, panel, pipeline)
├── requirements.txt     # python-telegram-bot, yt-dlp
├── xd-bot.service       # systemd unit
├── tests/
│   └── test_guest.py    # offline suite (no network, no Telegram)
├── README.md
└── LICENSE
```

Host-side pieces (deployed separately, never committed):

```
~/xd_probe.sh            # every-minute keep-alive + auto-deploy from GitHub
~/xd_clean.sh            # the 500 MB housekeeping above
~/xd-downloader/         # checkout + bot.log + downloads/
~/xd-venv/               # virtualenv
```

**Auto-deploy:** the watchdog cron pulls `main` once a minute and restarts the bot
only when the checked-out commit actually changes — pushing to GitHub is a deploy.

---

## Tests

An offline suite (no network, no Telegram) covers guest delivery, the deep-link
flow, access control and the admin panel:

```bash
python tests/test_guest.py
# FAILURES: none
```

---

## Notes & limits

* Telegram bots cap uploads at **50 MB** — higher qualities may be rejected; the
  bot tells you when that happens and keeps the deep-link button as a way out.
* `cookies.txt` next to `bot.py` (e.g. exported by *"Get cookies.txt LOCALLY"*)
  fixes YouTube/Instagram bot-checks from datacenter IPs.
* Keep `users.json`, `token.txt`, `cookies.txt` and `host_tool.py` out of git —
  they are already listed in `.gitignore`.

---

<div dir="rtl">

## راهنمای فارسی

ربات تلگرامی شخصی برای دانلود ویدیو و صدا از یوتیوب، X، اینستاگرام، تیک‌تاک،
ردیت و هر سایتی که `yt-dlp` ساپورت کنه — با موتور `yt-dlp` + `ffmpeg`.

### نصب

```bash
git clone https://github.com/aparouz3/xd-downloader.git
cd xd-downloader
pip install -r requirements.txt
export XD_BOT_TOKEN="توکن_ربات"
export ALLOWED_USER_ID="آیدی_عددی_شما"
python bot.py
```

### استفاده

* لینک بفرست → انتخاب کیفیت (یا حالت ⚡ سریع برای تحویل خودکار)
* پست اسلایدی اینستاگرام (`/p/...`) و پست کامیونیتی یوتیوب (`/post/...`) → همهٔ عکس‌ها/اسلایدها به‌صورت آلبوم، حتی وقتی فقط با @منشن توی چت بخوایشون
* `/mp3` قبل از لینک → فقط صدا
* `/dp username` → عکس پروفایل اینستاگرام
* توی هر چتی ربات رو `@منشن` کن → همون‌جا جواب می‌ده و فایل رو هم نمایش می‌ده

### پنل مدیریت کاربران

| دستور | توضیح |
|---|---|
| `/panel` | پنل مدیریت (افزودن/حذف/فهرست/وضعیت) |
| `/add <شناسه>` | افزودن کاربر — یا ریپلای `/add` روی پیام کاربر |
| `/del <شناسه>` | حذف کاربر |
| `/users` | فهرست کاربران مجاز |
| `/whoami` | نمایش شناسهٔ عددی خودت (برای همه) |
| `/cancel` | لغو عملیات در جریان |

کاربران در فایل `users.json` (کنار `bot.py` و خارج از گیت) ذخیره می‌شن.

### حافظه

کل فضای هاست **۵۰۰ مگابایت** در نظر گرفته شده و اسکریپت نگهداری بر اساس همین
سهمیه تنظیم شده: سقف ۱۰۰ مگابایت برای دانلودها، حذف فایل‌های بی‌استفاده بعد از
۲۰ دقیقه، چرخش لاگ‌ها، و پاک‌سازی اضطراری وقتی مصرف از ۴۵۰ مگابایت بگذره.

</div>

---

## License

Released under the [MIT License](LICENSE).
