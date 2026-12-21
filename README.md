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
| 🖼️ **X slide posts** | Multi-photo **and mixed photo/video** posts — including the author's own thread — arrive as one Telegram album. |
| 📸 **Instagram & YouTube posts** | Instagram `/p/` carousels and YouTube community posts with multiple images arrive as photo albums. |
| 🎙️ **`/mp3`** | Prefix any link with `/mp3` to extract audio only. |
| 📸 **`/dp`** | Instagram profile-picture downloader. |
| 📝 **Captions & threads** | Post text, author signature and full self-reply chains are preserved. |
| 🌐 **Guest Mode** | Mention the bot *inside any chat* — it replies right there (Bot API 10.0). |
| 👥 **Multi-user panel** | Grant/revoke access for other users from `/panel`. |
| 📊 **Usage stats & limits** | Per-user download/byte counters, plus admin-chosen rate limits. |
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
4. **Multi-slide posts** → `answerGuestQuery` can build exactly **one** message, and a
   guest chat id is *not* addressable with the normal Bot API (PTB: the guest chat
   "may not coincide with other existing bot chats sharing the same identifier"), so
   posting an album to that id lands in a different chat. The reply therefore shows
   slide 1 with the count spelled out — `📸 N اسلاید — همه با دکمهٔ «📥 دریافت در پیوی»` —
   and the deep-link button is what delivers the full album in the private chat.

> **Privacy by design:** guest content is **never** pushed into any chat — not the
> admin's, not the guest's, not even the mentioning chat, whose id cannot be trusted to
> resolve to the chat you are looking at. Telegram fetches the public URL itself, so the
> single inline reply is the only place a guest result ever appears. The deep-link
> button stays on the message for everything that does not fit in one message: full
> albums, expired or geo-blocked streams, files over the bot upload limit.

## Admin panel — multi-user access

The bot ships with a small access-control layer:

* **Main admin** — `ALLOWED_USER_ID`. Only this account can open the panel, add or
  remove users, and publish to the channel.
* **Panel users** — persisted in `users.json` next to `bot.py` (git-ignored).
* **Env users** — `ALLOWED_USER_IDS`, for accounts you'd rather keep out of the file.

| Command | Who | What |
|---|---|---|
| `/panel` | admin | Interactive panel: users, usage stats, limits, disk |
| `/add <id>` | admin | Grant access — or reply to the user's message with `/add` |
| `/del <id>` | admin | Revoke access (the main admin can never be removed) |
| `/users` | admin | Current allow-list |
| `/stats` | admin | Usage of every user · `/stats <id>` · `/stats disk` |
| `/limit <id> <preset>` | admin | Apply / change a user's rate limit |
| `/resetusage <id\|all>` | admin | Zero the counters (the policy stays) |
| `/mystats` | **everyone** | Your own usage and remaining budget |
| `/whoami` | **everyone** | Shows your numeric Telegram id — how a stranger asks for access |
| `/cancel` | everyone | Aborts a pending `/add` / `/del` input |

A user who is not allowed yet gets their numeric id automatically on `/start`,
so they can hand it straight to the admin.

### Usage stats & per-user limits

Every finished delivery is counted in `usage.json` (git-ignored, next to
`bot.py`): lifetime totals, per-kind counters and a rolling event log used for
the last-hour / last-24h windows. The admin decides **who** is limited, with
`limits.json` holding the policy and **two independent counters**:

* **attempts** — requests that passed the gate (cooldown + hourly cap);
* **events** — successful deliveries with their real byte size (daily count +
  MB budget).

Strategies, checked in order: cooldown between requests, rolling-hour request
cap, rolling-24h download count, rolling-24h MB budget, and one download at a
time per user. New users are **unlimited** until the admin opts them in.

| Preset | Per hour | Per 24h | MB / 24h | Cooldown |
|---|---|---|---|---|
| `off` | — | — | — | — |
| `light` | 10 | 30 | 300 | 10 s |
| `medium` | 5 | 15 | 150 | 30 s |
| `strict` | 2 | 5 | 40 | 120 s |
| `custom` | `min(day, 10)` | your value | your value | your value |

```bash
/limit 123456789 medium
/limit 123456789 custom 10 100 30   # per day, MB, seconds
/limit 123456789 off
/stats 123456789
/mystats
```

The main admin (`ALLOWED_USER_ID`) is exempt by default so the owner can never
lock himself out; set `XD_LIMIT_ADMIN=1` to apply limits to the admin too.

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
# Quote cards (RTL Persian/Arabic + emoji) additionally need Pillow and,
# on the host, Noto fonts so Persian and emoji render as glyphs, not boxes:
#   pip install Pillow
#   sudo apt install -y fonts-noto-core fonts-noto-color-emoji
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
| `XD_USAGE_FILE` | `usage.json` next to `bot.py` | Usage counters / event log. |
| `XD_LIMITS_FILE` | `limits.json` next to `bot.py` | Per-user limit policy. |
| `XD_LIMIT_ADMIN` | `0` | Set `1` to apply limits to the main admin too. |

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
├── usage.json           # runtime counters (git-ignored)
├── limits.json          # per-user limit policy (git-ignored)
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
* پست اسلایدی X (چند عکس، ترکیب عکس و ویدیو، و ادامهٔ توییتِ خود نویسنده) → همهٔ اسلایدها به‌صورت یک آلبوم
* پست اسلایدی اینستاگرام (`/p/...`) و پست کامیونیتی یوتیوب (`/post/...`) → همهٔ عکس‌ها/اسلایدها به‌صورت آلبوم (با @منشن: عکس اول + شمارش اسلایدها و دکمهٔ «دریافت در پیوی» برای آلبوم کامل)
* `/mp3` قبل از لینک → فقط صدا
* `/dp username` → عکس پروفایل اینستاگرام
* توی هر چتی ربات رو `@منشن` کن → همون‌جا جواب می‌ده و فایل رو هم نمایش می‌ده

### پنل مدیریت کاربران

| دستور | توضیح |
|---|---|
| `/panel` | پنل مدیریت (کاربران، آمار، محدودیت‌ها، دیسک) |
| `/add <شناسه>` | افزودن کاربر — یا ریپلای `/add` روی پیام کاربر |
| `/del <شناسه>` | حذف کاربر |
| `/users` | فهرست کاربران مجاز |
| `/stats` | آمار مصرف همه · `/stats <شناسه>` · `/stats disk` |
| `/limit <شناسه> <پریست>` | تعیین/تغییر سقف مصرف کاربر |
| `/resetusage <شناسه\|all>` | صفر کردن شمارنده‌ها (سیاست محدودیت می‌ماند) |
| `/mystats` | مصرف و سقف خودت (برای همه) |
| `/whoami` | نمایش شناسهٔ عددی خودت (برای همه) |
| `/cancel` | لغو عملیات در جریان |

کاربران در فایل `users.json` (کنار `bot.py` و خارج از گیت) ذخیره می‌شن.

### آمار مصرف و سقف هر کاربر

مدیر برای هر کاربر تصمیم می‌گیرد سقف داشته باشد یا نه؛ کاربر جدید تا وقتی
مدیر او را محدود نکند **بی‌سقف** است. دو شمارندهٔ مستقل نگه‌داری می‌شود:

* **درخواست‌ها** — هر درخواستی که از گیت رد شود (فاصلهٔ زمانی + سقف ساعتی)؛
* **تحویل‌ها** — هر دانلود موفق با حجم واقعی (سقف روزانه + بودجهٔ مگابایت).

ترتیب بررسی: فاصلهٔ بین درخواست‌ها، سقف درخواست در ساعت، تعداد دانلود در ۲۴
ساعت، بودجهٔ مگابایت در ۲۴ ساعت، و فقط یک دانلود هم‌زمان برای هر کاربر.

| پریست | در ساعت | در ۲۴ ساعت | مگابایت | فاصله |
|---|---|---|---|---|
| `off` | — | — | — | — |
| `light` | ۱۰ | ۳۰ | ۳۰۰ | ۱۰ ثانیه |
| `medium` | ۵ | ۱۵ | ۱۵۰ | ۳۰ ثانیه |
| `strict` | ۲ | ۵ | ۴۰ | ۱۲۰ ثانیه |
| `custom` | `min(روزانه, 10)` | مقدار شما | مقدار شما | مقدار شما |

```bash
/limit 123456789 medium
/limit 123456789 custom 10 100 30   # روزانه، مگابایت، ثانیه
/limit 123456789 off
/stats 123456789
/mystats
```

مدیر اصلی (`ALLOWED_USER_ID`) به‌صورت پیش‌فرض معاف است تا خودش قفل نشود؛ با
`XD_LIMIT_ADMIN=1` محدودیت روی مدیر هم اعمال می‌شود. وضعیت در فایل‌های
`usage.json` و `limits.json` (خارج از گیت) ذخیره می‌شود.

### حافظه

کل فضای هاست **۵۰۰ مگابایت** در نظر گرفته شده و اسکریپت نگهداری بر اساس همین
سهمیه تنظیم شده: سقف ۱۰۰ مگابایت برای دانلودها، حذف فایل‌های بی‌استفاده بعد از
۲۰ دقیقه، چرخش لاگ‌ها، و پاک‌سازی اضطراری وقتی مصرف از ۴۵۰ مگابایت بگذره.

</div>

---

## License

Released under the [MIT License](LICENSE).
