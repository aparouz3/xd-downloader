#!/usr/bin/env python3
"""
XD Downloader Bot — Telegram video downloader.
Engine: yt-dlp (the same engine ReClip uses) + ffmpeg.

Flow:
  1. user sends a link  -> bot asks for quality (inline keyboard)
  2. user picks quality -> yt-dlp downloads -> bot delivers video/audio

Special case — X/Twitter multi-photo posts:
  photos are fetched via the fxtwitter API and delivered as one
  Telegram media group (album) — no quality picker needed.

Supports: YouTube, X/Twitter, Instagram, TikTok, Reddit, Facebook,
Vimeo, SoundCloud + 1000+ more sites (anything yt-dlp handles).

Guest Mode (Bot API 10.0): when the bot is @mentioned in a chat it is not a
member of (private chats included) it posts ONE reply there via
answerGuestQuery — either the already-cached media or a deep link that carries
the URL into the private chat, where the normal flow finishes the download.
On top of that the reply is upgraded in place: media that Telegram can fetch
directly (e.g. X photos) is set by URL; anything IP-locked (YouTube) is
downloaded in the background and briefly published under the account's
public web root so Telegram can fetch it, then the inline reply is edited
into the real video/photo (editMessageMedia). Guest content is NEVER sent
to any private chat — not the admin's, not the guest's.

Access control: the admin (ALLOWED_USER_ID) plus every user added from the
/admin panel (persisted in users.json next to this file).
"""

import asyncio
import glob
from itertools import count
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import urllib.request
import urllib.parse

from telegram import (Update, InlineKeyboardButton, InlineKeyboardMarkup,
                    InputMediaPhoto, InputMediaVideo, InputMediaAudio,
                    InputMediaDocument, KeyboardButton, ReplyKeyboardMarkup,
                    InlineQueryResultArticle, InputTextMessageContent,
                    InlineQueryResultVideo, InlineQueryResultPhoto,
                    InlineQueryResultCachedVideo, InlineQueryResultCachedAudio,
                    InlineQueryResultCachedPhoto,
                    InlineQueryResultCachedDocument)
from telegram.constants import ChatAction
from telegram.error import TelegramError
import html
import traceback

from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ── Config ──────────────────────────────────────────────────────────────
BOT_TOKEN = os.environ.get("XD_BOT_TOKEN", "8903556855:CHANGE_ME")
# The MAIN admin (owner's Telegram user id, NOT channel id). Everyone else
# is granted access from the /panel command (stored in users.json next to
# this file) or through the ALLOWED_USER_IDS env var.
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "5669842121"))
DOWNLOAD_DIR = os.environ.get("XD_DOWNLOAD_DIR", "/root/xd-downloader/downloads")
TG_FILE_LIMIT = 50 * 1024 * 1024  # bot API hard limit for video upload
DOC_LIMIT = 50 * 1024 * 1024      # same limit for document
TG_ALBUM_LIMIT = 10               # Telegram max items per media group
MOSAIC_MAX_SLIDES = 25             # slides stacked into one guest grid image

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# Resolve yt-dlp binary: PATH first (dev shells), then known venv installs.
# NOTE: on the cPanel host PATH can be empty under cron, so we also probe
# the venv locations explicitly instead of relying on shutil.which alone.
_YTDLP_CANDIDATES = [
    shutil.which("yt-dlp"),
    os.path.expanduser("~/xd-venv/bin/yt-dlp"),
    "/usr/local/lib/hermes-agent/venv/bin/yt-dlp",
    "/opt/alt/python312/bin/yt-dlp",
]
YTDLP = "yt-dlp"
for _c in _YTDLP_CANDIDATES:
    if _c and os.path.isfile(_c):
        YTDLP = _c
        break

_YT_PLAYER_RETRY = ["--extractor-args", "youtube:player_client=android_vr"]


def _is_youtube_url(url: str) -> bool:
    return "youtube.com" in url or "youtu.be" in url


def _ytdlp_run(cmd: list[str], timeout: int = 180):
    """Run yt-dlp once; for YouTube retry once with the android_vr client.

    YouTube regularly bot-blocks the default web client from datacenter IPs
    while android_vr keeps working — a transient refusal must not become a
    user-visible failure.
    """
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise
    url = cmd[-1]
    if (r.returncode != 0 and _is_youtube_url(url)
            and "--extractor-args" not in cmd):
        cmd2 = cmd[:-1] + _YT_PLAYER_RETRY + [url]
        log.info("yt-dlp failed (%s) — retrying with android_vr client",
                 redact_text((r.stderr or "").strip().splitlines()[-1]
                             if r.stderr else "no stderr"))
        r = subprocess.run(cmd2, capture_output=True, text=True, timeout=timeout)
    return r


# ffmpeg is used to mux separate DASH audio tracks (Instagram carousel videos).
_FFMPEG_CANDIDATES = [
    shutil.which("ffmpeg"),
    os.path.expanduser("~/xd-bin/ffmpeg"),
    "/home/vckubnvs/xd-bin/ffmpeg",
]
FFMPEG = "ffmpeg"
for _c in _FFMPEG_CANDIDATES:
    if _c and os.path.isfile(_c):
        FFMPEG = _c
        break

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
# httpx logs every getUpdates URL at INFO — which contains the bot token and
# fills bot.log fast. Keep only warnings/errors from the HTTP layer.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("xd-bot")

_COOKIES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
if not os.path.isfile(_COOKIES_FILE):
    log.warning("cookies.txt not found next to bot.py — YouTube/Instagram may fail on this IP")

URL_RE = re.compile(r"https?://\S+")
X_URL_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/[^/]+/status/(\d+)", re.IGNORECASE
)
FXTWITTER_API = "https://api.fxtwitter.com"
VXTWITTER_API = "https://api.vxtwitter.com"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
ACTIVE = set()               # chat ids currently downloading
PENDING_URL = {}             # chat_id -> {"url", "msg_id", "user_caption"} awaiting quality choice
# Download mode per chat: "quick" (auto 1080p-or-best, caption, no questions)
# or "pro" (send caption + author, then ask quality). Default = pro.
MODES = {}
# --- "ارسال به کانال" (share to channel) ---
SHARE_CHANNEL = "@twitteology"
SHARES: dict[str, dict] = {}   # key -> {chat_id, message_ids, kind}
_share_seq = count()
MODE_QUICK = "⚡ سریع"
MODE_PRO = "🎬 حرفه‌ای"
# Quick mode: 1080p first; the format selectors fall back to lower
# qualities (or best) automatically when 1080p doesn't exist.
QUICK_QUALITY = "1080p"

# ── Guest Mode (Bot API 10.0) ───────────────────────────────────────────
# With Guest Mode enabled in @BotFather's Mini App, the bot receives a
# "guest_message" update whenever someone mentions @username in a chat the
# bot is NOT a member of (private chats included) and may post exactly ONE
# reply there via answerGuestQuery. No history / member list access.
GUEST_MODE = os.environ.get("XD_GUEST_MODE", "1") == "1"
# Guest replies are allowed in private chats and groups alike.
GUEST_ALLOW_GROUPS = os.environ.get("XD_GUEST_ALLOW_GROUPS", "1") == "1"
# If the URL was downloaded before, re-send that file_id directly in the
# guest chat; otherwise (or if Telegram rejects it) fall back to a deep link.
GUEST_DIRECT = os.environ.get("XD_GUEST_DIRECT", "1") == "1"
# Reply with "private bot" to strangers instead of staying silent.
GUEST_DENY_NOTICE = os.environ.get("XD_GUEST_DENY_NOTICE", "0") == "1"
GUEST_TOKEN_PREFIX = "g_"
GUEST_TOKEN_TTL = int(os.environ.get("XD_GUEST_TOKEN_TTL", "3600"))
GUEST_MAX_TOKENS = 500
GUEST_COOLDOWN = 3.0            # seconds between two guest replies per user
# Media delivery (Bot API 10.0): the ONE allowed guest reply is posted instantly
# (article + button), then a background task downloads the file, drops it into
# the guest's PRIVATE chat and upgrades the guest reply — an editable inline
# message — into the real video/photo. Falls back to the deep-link button.
GUEST_DELIVER = os.environ.get("XD_GUEST_DELIVER", "1") == "1"
GUEST_QUALITY = os.environ.get("XD_GUEST_QUALITY", "1080p")
# Public media bridge for guest replies. Telegram cannot fetch
# YouTube's IP-locked stream URLs, and a guest reply may not upload a
# new file. So the downloaded file is briefly published under the
# account's public web root; Telegram fetches it over HTTPS from the
# account's real domain and the file is deleted a few minutes later.
# Nothing goes to a chat.
PUBLIC_MEDIA_DIR = os.environ.get(
    "XD_PUBLIC_MEDIA_DIR",
    os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "..", "public_html", "xdmedia")))
PUBLIC_BASE = os.environ.get(
    "XD_PUBLIC_BASE", "https://rebeliance.pouyan.it").rstrip("/")
PUBLIC_URL_TTL = int(os.environ.get("XD_PUBLIC_URL_TTL", "600"))


def _parse_id_set(raw: str) -> set[int]:
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


# ── Multi-user access (admin + users granted from /panel) ──────────────
# The admin (ALLOWED_USER_ID) is ALWAYS allowed. Every other allowed user
# lives in users.json beside this file (gitignored) and/or in ALLOWED_USER_IDS.
USERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.json")


def _load_extra_users() -> dict[int, str]:
    try:
        with open(USERS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.warning("users.json unreadable: %s", e)
        return {}
    out: dict[int, str] = {}
    for key, val in ((data or {}).get("users") or {}).items():
        if not str(key).lstrip("-").isdigit():
            continue
        name = val.get("name", "") if isinstance(val, dict) else str(val)
        out[int(key)] = str(name)
    return out


EXTRA_USERS: dict[int, str] = _load_extra_users()
ENV_EXTRA_IDS = _parse_id_set(os.environ.get("ALLOWED_USER_IDS", ""))


def allowed_ids() -> set[int]:
    """Everyone who may use the bot: admin + panel users + env users."""
    return {ALLOWED_USER_ID} | set(EXTRA_USERS) | ENV_EXTRA_IDS


def save_extra_users() -> None:
    payload = {"users": {str(k): {"name": v} for k, v in sorted(EXTRA_USERS.items())}}
    tmp = USERS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, USERS_FILE)


def add_extra_user(uid: int, name: str = "") -> bool:
    """Grant access. Returns False when the id is already allowed."""
    if uid in allowed_ids():
        return False
    EXTRA_USERS[uid] = name
    save_extra_users()
    return True


def remove_extra_user(uid: int) -> bool:
    """Revoke access. The main admin can never be removed."""
    if uid == ALLOWED_USER_ID or uid not in EXTRA_USERS:
        return False
    EXTRA_USERS.pop(uid, None)
    save_extra_users()
    return True


# ── Usage stats + per-user rate limits ─────────────────────────────────
# The admin decides per user how much downloading is acceptable. Two small
# JSON files next to bot.py (both gitignored) carry the state:
#
#   usage.json   — what each account actually received: lifetime totals,
#                  per-kind counters and a rolling event log (last 30 days,
#                  capped at 300 events) used for the last-hour / last-24h
#                  windows.
#   limits.json  — the policy: {"users": {"<uid>": "medium"}} (preset name)
#                  or a custom dict {"hour", "day", "mb_day", "cooldown"}.
#
# Two counters keep reporting honest:
#   * attempts — every request that passed the gate (cooldown + hourly cap),
#   * events   — successful deliveries with their real byte size (daily
#                count + MB budget). A delivery is counted after it is sent,
#                so a byte budget can overshoot by at most one delivery.
DATA_DIR = os.path.dirname(os.path.abspath(__file__))
USAGE_FILE = os.environ.get("XD_USAGE_FILE", os.path.join(DATA_DIR, "usage.json"))
LIMITS_FILE = os.environ.get("XD_LIMITS_FILE", os.path.join(DATA_DIR, "limits.json"))

# Strategies, in the order they are checked:
#   cooldown  — seconds between two requests (anti-spam)
#   hour      — max requests in a rolling hour
#   day       — max successful downloads in a rolling 24h
#   mb_day    — max bytes delivered in a rolling 24h
#   (concurrency is always 1: one download per user at a time)
LIMIT_PRESETS = {
    "off": None,
    "light": {"hour": 10, "day": 30, "mb_day": 300, "cooldown": 10},
    "medium": {"hour": 5, "day": 15, "mb_day": 150, "cooldown": 30},
    "strict": {"hour": 2, "day": 5, "mb_day": 40, "cooldown": 120},
}
PRESET_LABELS = {
    "off": "🚫 بدون سقف",
    "light": "🟢 سبک — ۳۰/روز · ۳۰۰MB · ۱۰s",
    "medium": "🟡 متوسط — ۱۵/روز · ۱۵۰MB · ۳۰s",
    "strict": "🔴 سخت — ۵/روز · ۴۰MB · ۲min",
}
# The main admin is exempt by default (the owner must never lock himself
# out); set XD_LIMIT_ADMIN=1 to apply limits to the admin too.
LIMIT_ADMIN = os.environ.get("XD_LIMIT_ADMIN", "0") == "1"
USAGE_EVENT_CAP = 300
USAGE_MAX_AGE = 30 * 86400

USAGE_LOCK = threading.Lock()
USAGE: dict = {"users": {}}
LIMITS: dict = {"users": {}}
_ATTEMPTS: dict[str, list[float]] = {}   # uid -> request timestamps (last hour)
_RUNNING: dict[str, int] = {}            # uid -> active downloads


def _load_state(path: str, default: dict) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return default
    except Exception as e:
        log.warning("%s unreadable: %s", path, e)
        return default
    return data if isinstance(data, dict) else default


def _save_state(path: str, payload: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


USAGE = _load_state(USAGE_FILE, {"users": {}})
if not isinstance(USAGE.get("users"), dict):
    USAGE = {"users": {}}
LIMITS = _load_state(LIMITS_FILE, {"users": {}})
if not isinstance(LIMITS.get("users"), dict):
    LIMITS = {"users": {}}


def _ukey(uid) -> str:
    return str(int(uid))


def fmt_bytes(n: float) -> str:
    n = float(n or 0)
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{int(n)} B"


def fmt_wait(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return f"{seconds // 3600}س {seconds % 3600 // 60}د"
    if seconds >= 60:
        return f"{seconds // 60}د {seconds % 60}ث"
    return f"{seconds}ث"


def _usage_rec(uid) -> dict:
    return USAGE["users"].setdefault(_ukey(uid), {
        "first": int(time.time()), "last": 0, "name": "",
        "total": {"n": 0, "bytes": 0, "fail": 0},
        "kinds": {}, "events": [],
    })


def record_usage(uid, kind: str, size: int = 0, ok: bool = True,
                 name: str = "") -> None:
    """Persist one finished delivery (or a failure) for ``uid``."""
    if not uid:
        return
    now = int(time.time())
    with USAGE_LOCK:
        rec = _usage_rec(uid)
        rec["last"] = now
        if name:
            rec["name"] = name
        if ok:
            rec["total"]["n"] = int(rec["total"].get("n", 0)) + 1
            rec["total"]["bytes"] = int(rec["total"].get("bytes", 0)) + int(size or 0)
            rec["kinds"][kind] = int(rec["kinds"].get(kind, 0)) + 1
            rec["events"].append([now, int(size or 0), kind])
            cutoff = now - USAGE_MAX_AGE
            rec["events"] = [e for e in rec["events"] if e[0] >= cutoff][-USAGE_EVENT_CAP:]
        else:
            rec["total"]["fail"] = int(rec["total"].get("fail", 0)) + 1
        try:
            _save_state(USAGE_FILE, USAGE)
        except Exception as e:
            log.warning("usage.json write failed: %s", e)


def usage_window(uid, seconds: int = 86400) -> tuple[int, int]:
    """(deliveries, bytes) inside the last ``seconds`` (default 24h)."""
    rec = USAGE["users"].get(_ukey(uid)) or {}
    cutoff = time.time() - seconds
    events = [e for e in rec.get("events", []) if e[0] >= cutoff]
    return len(events), sum(int(e[1]) for e in events)


def note_attempt(uid) -> None:
    """Remember a request that passed the gate (cooldown/hourly window)."""
    now = time.time()
    with USAGE_LOCK:
        hist = [t for t in _ATTEMPTS.get(_ukey(uid), []) if t > now - 3600]
        hist.append(now)
        _ATTEMPTS[_ukey(uid)] = hist[-200:]


def note_run_start(uid) -> None:
    if uid:
        k = _ukey(uid)
        _RUNNING[k] = _RUNNING.get(k, 0) + 1


def note_run_end(uid) -> None:
    if not uid:
        return
    k = _ukey(uid)
    left = _RUNNING.get(k, 0) - 1
    if left > 0:
        _RUNNING[k] = left
    else:
        _RUNNING.pop(k, None)


def preset_of(uid) -> str:
    """The preset name a user is on ('off' when no limit is set)."""
    if int(uid) == ALLOWED_USER_ID and not LIMIT_ADMIN:
        return "off"
    raw = LIMITS["users"].get(_ukey(uid))
    if not raw:
        return "off"
    if isinstance(raw, str):
        return raw if raw in LIMIT_PRESETS else "off"
    return "custom"


def get_limit(uid) -> dict | None:
    """The active caps for a user, or None when unlimited."""
    if int(uid) == ALLOWED_USER_ID and not LIMIT_ADMIN:
        return None
    raw = LIMITS["users"].get(_ukey(uid))
    if not raw:
        return None
    if isinstance(raw, str):
        return LIMIT_PRESETS.get(raw)
    return raw if isinstance(raw, dict) else None


def set_limit(uid, preset: str, custom: dict | None = None) -> bool:
    with USAGE_LOCK:
        if preset == "off":
            LIMITS["users"].pop(_ukey(uid), None)
        elif preset == "custom":
            LIMITS["users"][_ukey(uid)] = dict(custom or {})
        elif preset in LIMIT_PRESETS:
            LIMITS["users"][_ukey(uid)] = preset
        else:
            return False
        try:
            _save_state(LIMITS_FILE, LIMITS)
        except Exception as e:
            log.warning("limits.json write failed: %s", e)
            return False
    return True


def rate_status(uid) -> tuple[bool, str, int]:
    """(allowed, reason, retry_after_seconds) for a new request."""
    lim = get_limit(uid)
    if not lim:
        return True, "", 0
    now = time.time()
    with USAGE_LOCK:
        hist = [t for t in _ATTEMPTS.get(_ukey(uid), []) if t > now - 3600]
    cooldown = int(lim.get("cooldown") or 0)
    if cooldown and hist and now - hist[-1] < cooldown:
        left = cooldown - (now - hist[-1])
        return (False, f"⏳ خیلی سریع بود — تا {fmt_wait(left)} دیگه صبر کن.", int(left))
    hourly = int(lim.get("hour") or 0)
    if hourly and len(hist) >= hourly:
        left = 3600 - (now - hist[-hourly])
        return (False, f"⏳ سقف ساعتی پر شده ({hourly} درخواست). "
                       f"تا {fmt_wait(left)} دیگه آزاد می‌شه.", int(left))
    n24, b24 = usage_window(uid)
    daily = int(lim.get("day") or 0)
    if daily and n24 >= daily:
        return (False, f"📉 سقف روزانه‌ات پر شده ({daily} دانلود در ۲۴ ساعت).", 0)
    mb_day = int(lim.get("mb_day") or 0)
    if mb_day and b24 >= mb_day * 1024 * 1024:
        return (False, f"📉 سقف حجم روزانه‌ات پر شده "
                       f"({fmt_bytes(b24)} از {mb_day}MB در ۲۴ ساعت).", 0)
    if _RUNNING.get(_ukey(uid), 0) >= 1:
        return False, "⏳ یه دانلود از حسابت در جریانه — صبر کن تموم شه.", 5
    return True, "", 0


async def rate_gate(update: Update) -> bool:
    """False (and a Persian notice) when the user is over a cap."""
    user = update.effective_user
    if user is None:
        return True
    ok, why, _retry = rate_status(user.id)
    if not ok:
        try:
            await update.effective_message.reply_text(why)
        except Exception:
            pass
        return False
    note_attempt(user.id)
    return True


def actor_of(update: Update) -> tuple[int | None, str]:
    """(uid, display name) of whoever triggered this update."""
    user = update.effective_user
    if user is None:
        return None, ""
    return user.id, (user.full_name or user.username or "")


def usage_detail_text(uid) -> str:
    key = _ukey(uid)
    rec = USAGE["users"].get(key) or {}
    total = rec.get("total") or {}
    n24, b24 = usage_window(key, 86400)
    n7, b7 = usage_window(key, 7 * 86400)
    kinds = rec.get("kinds") or {}
    lim = get_limit(uid)
    name = EXTRA_USERS.get(int(uid)) or rec.get("name") or "—"
    lines = [f"📊 مصرف {name} · {uid}"]
    if not rec:
        lines.append("هنوز هیچ دانلودی ثبت نشده.")
    else:
        lines.append(f"امروز (۲۴ ساعت): {n24} دانلود · {fmt_bytes(b24)}")
        lines.append(f"۷ روز: {n7} دانلود · {fmt_bytes(b7)}")
        lines.append(f"کل: {total.get('n', 0)} دانلود · "
                     f"{fmt_bytes(total.get('bytes', 0))} · "
                     f"{total.get('fail', 0)} خطا")
        if kinds:
            lines.append("نوع: " + " · ".join(
                f"{k}={v}" for k, v in sorted(kinds.items())))
        if rec.get("last"):
            lines.append("آخرین فعالیت: "
                         + time.strftime("%Y-%m-%d %H:%M",
                                         time.localtime(rec["last"])))
    if lim:
        lines.append("")
        lines.append(f"⏱ محدودیت: ساعتی {lim.get('hour', 0)} · "
                     f"روزانه {lim.get('day', 0)} · "
                     f"{lim.get('mb_day', 0)}MB · "
                     f"cooldown {lim.get('cooldown', 0)}s")
        if lim.get("mb_day"):
            lines.append(f"باقی‌ماندهٔ حجم امروز: "
                         f"{fmt_bytes(max(0, lim['mb_day'] * 1024 * 1024 - b24))}")
    else:
        lines.append("\n⏱ محدودیت: ندارد")
    return "\n".join(lines)


def usage_summary_text() -> str:
    ids = sorted(allowed_ids())
    if not ids:
        return "کاربری ثبت نشده."
    lines = ["📊 آمار مصرف کاربران", ""]
    for i, uid in enumerate(ids, 1):
        n24, b24 = usage_window(uid, 86400)
        total = ((USAGE["users"].get(_ukey(uid)) or {}).get("total") or {})
        name = EXTRA_USERS.get(uid) or "—"
        lim = preset_of(uid)
        mark = "👑" if uid == ALLOWED_USER_ID else "•"
        lines.append(f"{mark} {i}. {name} · {uid}")
        lines.append(f"     امروز {n24} / {fmt_bytes(b24)} — "
                     f"کل {total.get('n', 0)} / {fmt_bytes(total.get('bytes', 0))} — "
                     f"{PRESET_LABELS.get(lim, lim)}")
    lines += ["", _disk_brief_line(),
              "جزئیات: /stats <شناسه> · دیسک: /stats disk"]
    return "\n".join(lines)


def limits_kb() -> InlineKeyboardMarkup:
    rows = []
    for uid in sorted(allowed_ids()):
        name = EXTRA_USERS.get(uid) or ("مدیر" if uid == ALLOWED_USER_ID else "—")
        rows.append([InlineKeyboardButton(
            f"{name} · {uid} · {preset_of(uid)}",
            callback_data=f"adm:lim:{uid}")])
    rows.append([InlineKeyboardButton("🔙 پنل", callback_data="adm:panel")])
    return InlineKeyboardMarkup(rows)


def limit_user_kb(uid) -> InlineKeyboardMarkup:
    cur = preset_of(uid)
    rows = [[InlineKeyboardButton(("✅ " if k == cur else "") + label,
                                  callback_data=f"adm:set:{uid}:{k}")]
            for k, label in PRESET_LABELS.items()]
    rows.append([InlineKeyboardButton("📊 آمار این کاربر",
                                      callback_data=f"adm:ustat:{uid}")])
    rows.append([InlineKeyboardButton("🔙 بازگشت", callback_data="adm:limits")])
    return InlineKeyboardMarkup(rows)


def _setup_log_lines(n: int = 60) -> list[str]:
    """Last lines of the host's xd-setup.log (one level above the checkout)."""
    path = os.path.join(os.path.dirname(DATA_DIR), "xd-setup.log")
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().splitlines()[-n:]
    except Exception:
        return []


def _downloads_size() -> tuple[int, int]:
    """(bytes, file count) of everything under DOWNLOAD_DIR; (0, 0) on error."""
    size = nfiles = 0
    try:
        for root, _dirs, files in os.walk(DOWNLOAD_DIR):
            for f in files:
                try:
                    size += os.path.getsize(os.path.join(root, f))
                    nfiles += 1
                except OSError:
                    pass
    except Exception:
        pass
    return size, nfiles


def _disk_brief_line() -> str:
    """One-line disk status for the stats report (never raises)."""
    try:
        usage = shutil.disk_usage(DOWNLOAD_DIR)
        pct = (usage.free * 100 // usage.total) if usage.total else 0
        size, nfiles = _downloads_size()
        return (f"💾 دیسک: {fmt_bytes(usage.free)} آزاد از "
                f"{fmt_bytes(usage.total)} ({pct}٪ آزاد) · "
                f"downloads: {nfiles} فایل {fmt_bytes(size)}")
    except Exception:
        return "💾 دیسک: نامشخص"


def disk_report_text() -> str:
    lines = ["💾 وضعیت دیسک", ""]
    try:
        usage = shutil.disk_usage(DOWNLOAD_DIR)
        pct = (usage.free * 100 // usage.total) if usage.total else 0
        lines.append(f"دیسک: {fmt_bytes(usage.free)} آزاد از "
                     f"{fmt_bytes(usage.total)} ({pct}٪ آزاد) · "
                     f"{fmt_bytes(usage.used)} استفاده‌شده")
    except Exception as e:
        lines.append(f"دیسک: نامشخص ({e})")
    size = 0
    nfiles = 0
    try:
        for root, _dirs, files in os.walk(DOWNLOAD_DIR):
            for f in files:
                try:
                    size += os.path.getsize(os.path.join(root, f))
                    nfiles += 1
                except OSError:
                    pass
        lines.append(f"downloads/: {nfiles} فایل · {fmt_bytes(size)}")
    except Exception:
        pass
    try:
        bot_log = os.path.join(os.path.dirname(DOWNLOAD_DIR), "bot.log")
        if os.path.isfile(bot_log):
            lines.append(f"bot.log: {fmt_bytes(os.path.getsize(bot_log))}")
    except Exception:
        pass
    clean = [ln for ln in _setup_log_lines() if "[clean]" in ln]
    if clean:
        lines.append("")
        lines.append("آخرین گزارش هاست (سهمیهٔ حساب):")
        lines.append(clean[-1].split("] ", 1)[-1])
    return "\n".join(lines)


# Guest summons: an explicit XD_GUEST_ALLOWED_IDS list wins, otherwise every
# allowed user may @mention the bot in a chat it is not a member of.
GUEST_ALLOWED_IDS = _parse_id_set(os.environ.get("XD_GUEST_ALLOWED_IDS", ""))
GUEST_TOKENS: dict[str, dict] = {}   # token -> {url, note, uid, ts}
GUEST_LAST: dict[int, float] = {}    # user id -> last guest reply timestamp
RETRY_JOBS: dict[str, dict] = {}     # key -> {uid, ts, spec} for "Try again" buttons
RETRY_TTL = 3600
RETRY_MAX = 300
FILE_CACHE: dict[str, dict] = {}     # url -> {kind, file_id, caption}
GUEST_INFLIGHT: set[str] = set()     # cache keys currently being delivered
_GUEST_TASKS: set = set()            # background delivery tasks (keep refs)
# run_ytdlp picks the NEWEST fresh file in DOWNLOAD_DIR, so two downloads at
# once can swap results — serialise them (guest delivery + private-chat flow).
DOWNLOAD_LOCK = threading.Lock()

def mode_kb(chat_id):
    return ReplyKeyboardMarkup(
        [[KeyboardButton(MODE_QUICK), KeyboardButton(MODE_PRO)]],
        resize_keyboard=True, one_time_keyboard=False,
        selective=True, input_field_placeholder="لینک بفرستید…")

def mode_of(chat_id):
    return MODES.get(chat_id, "pro")


def share_kb(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("📤 ارسال به کانال", callback_data=f"share:{key}")]])


def _share_payload(msgs) -> list[dict]:
    """Snapshot sent messages so the channel re-post needs no later fetching:
    file_id (media) or plain text + caption — identical rendering, zero re-download."""
    out = []
    for m in msgs:
        if m.video:
            # PTB Video has no supports_streaming attribute (it's a send-time
            # param only) — reading it raised AttributeError and silently
            # killed the share button on video posts.
            out.append({"kind": "video", "file_id": m.video.file_id,
                        "caption": m.caption,
                        "supports_streaming": getattr(m.video, "supports_streaming", True)})
        elif m.photo:
            out.append({"kind": "photo", "file_id": m.photo[-1].file_id, "caption": m.caption})
        elif m.audio:
            out.append({"kind": "audio", "file_id": m.audio.file_id,
                        "caption": m.caption or m.audio.title})
        elif m.document:
            out.append({"kind": "document", "file_id": m.document.file_id, "caption": m.caption})
        else:
            out.append({"kind": "text", "text": m.text or m.caption or ""})
    # Verbatim: the pro-mode 📬 author line belongs in the channel post too.
    return out


async def add_share(update, sent, kind: str) -> InlineKeyboardMarkup | None:
    """Pro mode only: snapshot 'sent' message(s) for a native channel re-post
    and return the share-button keyboard (None in quick mode).

    The button publishes into the admin's own channel, so non-admin users
    never see it."""
    if not is_owner(update):
        return None
    if not isinstance(sent, (list, tuple)):
        sent = [sent]
    key = str(next(_share_seq))
    while len(SHARES) > 200:
        SHARES.pop(next(iter(SHARES)))
    SHARES[key] = {"chat_id": update.effective_chat.id,
                   "message_ids": [m.message_id for m in sent],
                   "album": kind == "album", "multi_text": kind == "thread",
                   "payload": _share_payload(sent)}
    return share_kb(key)

# Quality presets: label -> yt-dlp -f selector (height caps keep under 50MB).
# IMPORTANT: prefer H.264 + AAC (avc1/mp4a). yt-dlp's default "bestvideo" on
# YouTube picks AV1 (or VP9+Opus), which Telegram cannot decode — the guest
# URL fetch then fails with a TelegramError and sends uploaded videos mute.
def _tg_fmt(height: int | None = None) -> str:
    h = f"[height<={height}]" if height else ""
    return (f"bestvideo{h}[vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
            f"bestvideo{h}[vcodec^=avc1]+bestaudio/"
            f"best{h}[vcodec^=avc1]/"
            f"bestvideo{h}+bestaudio/best{h}/best")


QUALITIES = {
    "480p":  _tg_fmt(480),
    "720p":  _tg_fmt(720),
    "1080p": _tg_fmt(1080),
    "Best":  _tg_fmt(),
    "360p":  _tg_fmt(360),
    "240p":  _tg_fmt(240),
    "144p":  _tg_fmt(144),
}

# Best-first quality ladder. When a rendition turns out to be larger than
# Telegram's 50MB upload cap the bot walks DOWN this list by itself instead
# of telling the user to go pick a lower quality again.
QUALITY_ORDER = ["Best", "1080p", "720p", "480p", "360p", "240p", "144p"]


def quality_ladder(quality: str) -> list[str]:
    """Steps strictly BELOW `quality`, best first (empty for the lowest one)."""
    if quality not in QUALITY_ORDER:
        quality = "720p"
    return QUALITY_ORDER[QUALITY_ORDER.index(quality) + 1:]


# ── Error reporting (user-visible + safe, server-side full) ─────────────
TG_MSG_LIMIT = 4096

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_BOT_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b")
_CRED_URL_RE = re.compile(r"(?i)(https?|socks5?h?)://[^/\s:@]+:[^/\s@]*@")
_COOKIE_RE = re.compile(r"--cookies\b\s+\S+")
_POSIX_PATH_RE = re.compile(
    r"/(?:home|root|tmp|var|usr|opt|etc|mnt|srv|proc|www|sbin|bin|lib|lib64"
    r"|boot|dev|run|media|snap|flatpak)(?:/[A-Za-z0-9._-]+)*/?")
_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")

_STAGE_LABELS = {
    "ytdlp-info": "استخراج اطلاعات",
    "ytdlp-download": "دانلود",
    "ffmpeg": "ادغام ffmpeg",
    "telegram-upload": "ارسال به تلگرام",
    "x-tweet": "پست X",
    "yt-post": "پست یوتیوب",
    "ig-post": "پست اینستاگرام",
}


def stage_label(stage: str) -> str:
    return _STAGE_LABELS.get(stage, stage)


def redact_text(s: str) -> str:
    """Strip ANSI/control noise and remove secrets before anything is shown
    to the user: bot token, credentialed URLs, cookies file, IPs, paths."""
    if not s:
        return ""
    s = _ANSI_RE.sub("", s)
    s = _BOT_TOKEN_RE.sub("<bot-token>", s)
    s = _CRED_URL_RE.sub(
        lambda m: m.group(0).split("://", 1)[0] + "://<user>:<pass>@", s)
    s = _COOKIE_RE.sub("--cookies <cookies-file>", s)
    s = _POSIX_PATH_RE.sub("<path>", s)
    s = _IP_RE.sub("<ip>", s)
    return s


def explain_error(exc: Exception, stage: str, detail: str = "",
                  limit: int = 1200) -> str:
    """User-visible, HTML-safe failure text. Full traceback goes to bot.log
    separately (log_failure); nothing here may carry a secret."""
    etype = type(exc).__name__
    body = detail or str(exc).strip() or repr(exc)
    body = html.escape(redact_text(body), quote=False)
    if len(body) > limit:
        body = body[:limit].rstrip() + "…"
    return "\n".join([
        f"❌ خطا ({stage_label(stage)}):",
        f"<b>نوع خطا:</b> {html.escape(etype)}",
        f"<b>پیام:</b> {body}",
    ])


def log_failure(stage: str, exc: Exception, url: str = "",
                extra: str = "") -> None:
    """Full traceback to the server log. Server log keeps the raw detail."""
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    log.error("download %s failed%s%s\n%s", stage,
              f" for {url}" if url else "",
              f"\n{extra}" if extra else "", tb)


class XDError(Exception):
    """Failure carrying its stage + user-safe detail; never swallow silently."""

    def __init__(self, stage: str, message: str, detail: str = ""):
        super().__init__(message)
        self.stage = stage
        self.detail = detail


# ── yt-dlp runner (blocking; runs in thread via asyncio.to_thread) ──────
def run_ytdlp_detail(url: str, quality: str, audio_only: bool
                     ) -> tuple[str | None, str | None, str]:
    """(local_path, error, post_caption). Raises XDError with the real
    yt-dlp stderr tail on failure instead of swallowing it."""
    out_template = os.path.join(DOWNLOAD_DIR, "%(id)s.%(ext)s")
    cmd = [
        YTDLP,
        "--no-playlist",
        "--no-warnings",
        "--restrict-filenames",
        "--socket-timeout", "30",
        "-o", out_template,
        "--max-filesize", "1900M",
    ]
    # Cookies file (e.g. cookies.txt from "Get cookies.txt LOCALLY" extension)
    # fixes YouTube/Instagram bot-checks on datacenter IPs.
    cookies_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
    if os.path.isfile(cookies_file):
        cmd += ["--cookies", cookies_file]
    if audio_only:
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "5"]
    else:
        fmt = QUALITIES.get(quality, QUALITIES["720p"])
        cmd += ["-f", fmt, "--merge-output-format", "mp4"]
    cmd.append(url)

    with DOWNLOAD_LOCK:
        try:
            r = _ytdlp_run(cmd, timeout=600)
        except subprocess.TimeoutExpired as exc:
            raise XDError("ytdlp-download",
                          "دانلود بیش از حد طول کشید (timeout)", str(exc) or "")
        if r.returncode != 0:
            lines = (r.stderr or "").strip().splitlines()
            tail = lines[-1] if lines else ""
            raise XDError("ytdlp-download", f"yt-dlp exit {r.returncode}",
                          tail or "بدون پیام خطا")

        # newest file in download dir, touched within the last 15 min
        fresh = [
            f for f in glob.glob(os.path.join(DOWNLOAD_DIR, "*"))
            if time.time() - os.path.getmtime(f) < 900
        ]
        if not fresh:
            return None, None, ""
        path = max(fresh, key=os.path.getmtime)
    return path, None, fetch_post_caption(url)


def run_ytdlp(url: str, quality: str, audio_only: bool) -> tuple[str | None, str | None, str]:
    """Returns (local_path, error, post_caption); failures are logged with a
    full traceback and returned as an HTML-safe, redacted error string."""
    try:
        return run_ytdlp_detail(url, quality, audio_only)
    except XDError as exc:
        log_failure(exc.stage, exc, url)
        return None, explain_error(exc, exc.stage, exc.detail), ""


def fetch_post_meta(url: str) -> tuple[str, str]:
    """(caption, uploader) via yt-dlp metadata-only call. Best-effort: '' on failure."""
    cmd = [YTDLP, "--no-playlist", "--no-warnings", "--skip-download",
           "--socket-timeout", "30", "-j", url]
    cookies_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
    if os.path.isfile(cookies_file):
        cmd = cmd[:2] + ["--cookies", cookies_file] + cmd[2:]
    try:
        r = _ytdlp_run(cmd, timeout=90)
        if r.returncode != 0:
            return "", ""
        info = json.loads(r.stdout.strip().splitlines()[-1])
        text = (info.get("description") or "").strip() or (info.get("title") or "").strip()
        author = (info.get("uploader") or info.get("channel") or info.get("creator") or "").strip()
        return sanitize_caption(text), sanitize_caption(author)
    except Exception:
        return "", ""


def fetch_post_caption(url: str) -> str:
    """Post caption only — see fetch_post_meta."""
    return fetch_post_meta(url)[0]


# ── X/Twitter multi-photo support (fxtwitter API, no auth) ─────────────
def fetch_x_tweet(tweet_id: str) -> dict | None:
    """Fetch tweet metadata from fxtwitter (fallback: vxtwitter). None on failure."""
    # fxtwitter/vxtwitter path shape: /:user/status/:id — user segment is
    # ignored by the API, but it must be present for the route to resolve.
    path = f"/i/status/{tweet_id}"
    for api in (FXTWITTER_API, VXTWITTER_API):
        try:
            req = urllib.request.Request(
                f"{api}{path}", headers={"User-Agent": BROWSER_UA}
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.load(resp)
        except Exception as e:
            log.warning("x api %s failed for %s: %s", api, tweet_id, e)
    return None


def _x_item_from_media(m: dict) -> dict | None:
    """Normalise one fxtwitter media entry (photo / video / gif)."""
    if not isinstance(m, dict):
        return None
    kind = (m.get("type") or "").lower()
    url = m.get("url")
    if not url:
        return None
    if kind == "photo":
        return {"type": "photo", "url": url,
                "width": m.get("width"), "height": m.get("height")}
    if kind in ("video", "gif"):
        # `media.all` reports renditions under `formats`, `media.videos` under
        # `variants` — accept both and keep only directly fetchable mp4s.
        raw = m.get("variants") or m.get("formats") or []
        variants = [v for v in raw if v.get("url") and (
            "video/mp4" in (v.get("content_type") or "")
            or (v.get("container") or "").lower() == "mp4"
            or ".mp4" in (v.get("url") or ""))]
        return {"type": "video", "url": url,
                "width": m.get("width"), "height": m.get("height"),
                "duration": m.get("duration"), "variants": variants}
    return None


def _x_items_from_tweet(tweet: dict) -> list[dict]:
    """Every media item of one tweet, in the post's own order."""
    media = (tweet or {}).get("media") or {}
    items = [i for i in (_x_item_from_media(m)
                         for m in (media.get("all") or [])) if i]
    if items:
        return items
    # Older/partial payloads: photos and videos are separate arrays.
    for p in media.get("photos") or []:
        it = _x_item_from_media({"type": "photo", **p})
        if it:
            items.append(it)
    for v in media.get("videos") or []:
        it = _x_item_from_media({"type": "video", **v})
        if it:
            items.append(it)
    return items


def x_media_items(tweet_id: str) -> list[dict]:
    """Ordered media of an X post: photos AND videos (fxtwitter, no auth)."""
    data = fetch_x_tweet(tweet_id)
    if not data:
        return []
    return _x_items_from_tweet(((data or {}).get("tweet")) or {})


def x_media_urls(tweet_id: str) -> tuple[list[str], int]:
    """Back-compat: (photo_urls, video_count) for an X post."""
    items = x_media_items(tweet_id)
    return ([i["url"] for i in items if i["type"] == "photo"],
            len([i for i in items if i["type"] == "video"]))


def x_thread_media_items(tweet_id: str) -> list[dict]:
    """Media attached to the author's OWN continuation tweets (slide threads).

    A "slide post" is often a thread: the root carries 0-1 images and the rest
    arrive in the author's self-replies. fxtwitter exposes that chain in
    ``tweet.thread`` (user-routed URL), so every slide can be collected.
    """
    handle = x_tweet_author_handle(tweet_id)
    if not handle:
        return []
    try:
        req = urllib.request.Request(
            f"https://api.fxtwitter.com/{handle}/status/{tweet_id}",
            headers={"User-Agent": BROWSER_UA})
        data = json.loads(
            urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore"))
    except Exception as e:
        log.warning("fxtwitter thread media failed for %s: %s", tweet_id, e)
        return []
    thread = ((data or {}).get("tweet") or {}).get("thread")
    if not isinstance(thread, list):
        return []
    items: list[dict] = []
    seen: set[str] = set()
    for t in thread:
        for it in _x_items_from_tweet(t):
            if it["url"] in seen:
                continue
            seen.add(it["url"])
            items.append(it)
    return items


def _quote_media_items(qquote: dict) -> list[dict]:
    """All media of a quoted post: its own + the author's thread (رشتو)."""
    items = _x_items_from_tweet(qquote)
    qid = str((qquote or {}).get("id") or "").strip()
    if re.fullmatch(r"\d+", qid):
        seen = {i["url"] for i in items}
        for it in x_thread_media_items(qid):
            if it["url"] not in seen:
                seen.add(it["url"])
                items.append(it)
    return items


def x_video_variants(tweet_id: str) -> list[dict]:
    """Return X post video variants (direct mp4s with bitrates) via fxtwitter/vxtwitter.

    Each entry: {"url", "bitrate", "duration", "width", "height"}.
    """
    data = fetch_x_tweet(tweet_id)
    if not data:
        return []
    media = ((data or {}).get("tweet") or {}).get("media") or {}
    return _x_video_variants_from_media(media)


def _x_video_variants_from_media(media: dict) -> list[dict]:
    """Variants of one tweet's ``media`` dict (works for quote payloads too)."""
    media = media or {}
    entries = list(media.get("videos") or [])
    for m in media.get("all") or []:
        if (m.get("type") or "").lower() in ("video", "gif") and m not in entries:
            entries.append(m)
    out = []
    for v in entries:
        duration = v.get("duration")
        width, height = v.get("width"), v.get("height")
        raw = v.get("variants") or v.get("formats") or []
        variants = [x for x in raw if x.get("url") and (
            "video/mp4" in (x.get("content_type") or "")
            or (x.get("container") or "").lower() == "mp4"
            or ".mp4" in (x.get("url") or ""))]
        if not variants and (v.get("url") or "").startswith("https://video.twimg.com"):
            variants = [{"url": v["url"], "bitrate": 0}]
        for x in variants:
            out.append({
                "url": x.get("url"),
                "bitrate": x.get("bitrate") or 0,
                "duration": duration,
                "width": width,
                "height": height,
            })
    return [x for x in out if x.get("url")]


def _pick_x_video_variant(variants: list[dict], max_bytes: int = 49_000_000) -> dict | None:
    """Pick the best video variant whose estimated size fits the Telegram 50MB bot limit."""
    if not variants:
        return None
    def est(v):
        return v["bitrate"] * (v.get("duration") or 60) / 8
    fitted = [v for v in variants if est(v) <= max_bytes]
    if fitted:
        return max(fitted, key=lambda v: est(v))
    return min(variants, key=lambda v: est(v))


def x_tweet_caption(tweet_id: str) -> str:
    """Caption (text) of an X post via fxtwitter. Empty string if unavailable."""
    data = fetch_x_tweet(tweet_id)
    tweet = (data or {}).get("tweet") or {}
    return (tweet.get("text") or "").strip()


AUTHOR_LINE_TMPL = "📬 @twitteology┆ {name}"

def author_line(name: str) -> str:
    """Signature author line appended below captions (handle/emoji constant)."""
    return AUTHOR_LINE_TMPL.format(name=name.strip()) if name and name.strip() else ""

# ── Quoted tweets ───────────────────────────────────────────────────────
# The main tweet's own caption stays on the main media; a quote rides along
# as a card (PV: its own photo; guest: a mosaic cell for photos, a text note
# for video). Deleted / private quotes never block the main tweet.


def _quote_state(tweet: dict | None) -> tuple[str, dict | None]:
    """Classify one tweet's ``quote`` field.

    ("none", None)      no quote attached
    ("unavailable", q)  tombstone / stub quote (deleted or private)
    ("ok", q)           usable quote object
    """
    q = (tweet or {}).get("quote")
    if not isinstance(q, dict):
        return "none", None
    if (q.get("type") or "").lower() in ("tombstone", "unknown"):
        return "unavailable", q
    author = q.get("author") or {}
    if not author.get("screen_name") and not (q.get("text") or "").strip():
        return "unavailable", q
    return "ok", q


def x_quote_state(tweet_id: str) -> tuple[str, dict | None]:
    """Look up an X post's quote state via fxtwitter; never raises."""
    try:
        data = fetch_x_tweet(tweet_id)
    except Exception:  # noqa: BLE001 - best-effort enrichment only
        log.exception("quote lookup failed for %s", tweet_id)
        return "none", None
    return _quote_state((data or {}).get("tweet") or {})


def _quote_caption(quote: dict | None) -> str:
    """Short attribution under a quote card."""
    if not isinstance(quote, dict):
        return "نقل قول"
    author = quote.get("author") or {}
    screen = author.get("screen_name") or ""
    name = author.get("name") or ""
    who = f"@{screen}" if screen else (name or "ناشناس")
    return f"نقل قول از {who}"


def _quote_text_note(quote: dict | None) -> str:
    """Guest caption note: attribution + the quote's own text, inline."""
    if not isinstance(quote, dict):
        return "↪️ نقل قول این پست موجود نیست (حذف‌شده یا محتوای خصوصی)."
    author = quote.get("author") or {}
    screen = author.get("screen_name") or ""
    name = author.get("name") or ""
    who = f"@{screen}" if screen else (name or "ناشناس")
    qtext = (quote.get("text") or "").strip()
    head = f"↪️ این پست نقل قول از {who} دارد"
    return f"{head}\n\n```\n{qtext}\n```" if qtext else head


def _quote_append(base: str | None, add: str) -> str:
    return (base + "\n\n" + add) if base else add


QUOTE_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "fonts")
_QUOTE_FONT_CACHE: dict[tuple[str, int], object] = {}
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF"
    "\U0000FE00-\U0000FE0F\U0000200D\U000020E3]+")


def _strip_emoji(text: str) -> str:
    return _EMOJI_RE.sub("", text or "").strip()


_PILLOW_LOCK = threading.Lock()
_PILLOW_STATE = {"tried": False, "ok": False}


def _ensure_pillow(install: bool = True) -> bool:
    """Make Pillow importable. On the cPanel host Pillow is not in the venv
    by default, so install it once with the running interpreter's pip."""
    try:
        import PIL  # noqa: F401
        _PILLOW_STATE.update(tried=True, ok=True)
        return True
    except Exception:  # noqa: BLE001
        pass
    if not install or _PILLOW_STATE["tried"]:
        return False
    with _PILLOW_LOCK:
        if _PILLOW_STATE["tried"]:
            return _PILLOW_STATE["ok"]
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--quiet",
                 "--disable-pip-version-check", "Pillow>=10.0"],
                capture_output=True, text=True, timeout=300)
            if proc.returncode != 0:
                log.info("pillow auto-install failed (%s): %s",
                         proc.returncode, (proc.stderr or "")[-300:])
        except Exception as exc:  # noqa: BLE001
            log.info("pillow auto-install error: %s", exc)
        try:
            import PIL  # noqa: F401
            ok = True
        except Exception:  # noqa: BLE001
            ok = False
        _PILLOW_STATE.update(tried=True, ok=ok)
        if ok:
            log.info("pillow auto-installed for %s", sys.executable)
        return ok


def _quote_font(name: str, size: int):
    _ensure_pillow()
    from PIL import ImageFont
    key = (name, size)
    f = _QUOTE_FONT_CACHE.get(key)
    if f is None:
        f = ImageFont.truetype(os.path.join(QUOTE_FONT_DIR, name), size)
        _QUOTE_FONT_CACHE[key] = f
    return f


def _rtl_wrap(draw, text: str, font, max_w: int) -> list[str]:
    """Greedy word-wrap using RTL-aware measurement (libraqm if present)."""
    lines: list[str] = []
    for para in (text or "").splitlines():
        para = para.strip()
        if not para:
            continue
        cur = ""
        for word in para.split():
            cand = f"{cur} {word}".strip()
            try:
                w = draw.textlength(cand, font=font, direction="rtl",
                                    language="fa")
            except Exception:  # noqa: BLE001 - no raqm: plain measure
                w = draw.textlength(cand, font=font)
            if cur and w > max_w:
                lines.append(cur)
                cur = word
            else:
                cur = cand
        if cur:
            lines.append(cur)
    return lines


def render_quote_card(quote: dict, out_path: str) -> bool:
    """Draw the quoted post as a clean white card image with proper RTL text.

    X's own OG card (jf.x.com/images/post/<id>.png) garbles Persian: words
    run left-to-right, lines left-align and long text fades to white. We
    render it ourselves with Pillow (libraqm ships in its wheels) and the
    bundled Vazirmatn font.
    """
    if not _ensure_pillow():
        log.info("quote render: Pillow missing")
        return False
    try:
        from PIL import Image, ImageDraw
    except Exception as exc:  # noqa: BLE001
        log.info("quote render: Pillow missing: %s", exc)
        return False
    raw = re.sub(r"<[^>]*>", "", str(quote.get("text") or ""))
    text = _strip_emoji(raw)
    author = quote.get("author") or {}
    name = _strip_emoji(str(author.get("name")
                            or author.get("screen_name") or ""))[:60]
    handle = ""
    if author.get("screen_name"):
        handle = "@" + _strip_emoji(str(author["screen_name"]))
    if not text and not name:
        return False
    try:
        body = _quote_font("Vazirmatn-Regular.ttf", 40)
        bold = _quote_font("Vazirmatn-Bold.ttf", 38)
        small = _quote_font("Vazirmatn-Regular.ttf", 32)
    except Exception as exc:  # noqa: BLE001
        log.info("quote render: font load failed: %s", exc)
        return False
    width = 1080
    pad = 56
    max_w = width - 2 * pad
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8), "#ffffff"))
    name_lines = _rtl_wrap(probe, name, bold, max_w)[:2] if name else []
    body_lines = _rtl_wrap(probe, text, body, max_w)
    line_h = 62
    head_h = 0
    if name:
        head_h = len(name_lines) * 54 + (48 if handle else 0) + 34
    height = pad + head_h + len(body_lines) * line_h + pad
    height = max(300, height)
    img = Image.new("RGB", (width, height), "#ffffff")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([3, 3, width - 4, height - 4], radius=28,
                        outline="#cfd9de", width=3)
    x_r = width - pad
    y = pad
    for ln in name_lines:
        d.text((x_r, y), ln, font=bold, fill="#0f1419", direction="rtl",
               language="fa", anchor="ra")
        y += 54
    if handle:
        d.text((x_r, y), handle, font=small, fill="#536471", anchor="ra")
        y += 48
    if name:
        y += 34
    for ln in body_lines:
        if y + line_h > height - pad + 6:
            break
        d.text((x_r, y), ln, font=body, fill="#0f1419", direction="rtl",
               language="fa", anchor="ra")
        y += line_h
    try:
        tmp = out_path + ".part"
        img.save(tmp, "PNG")
        os.replace(tmp, out_path)
        return True
    except Exception as exc:  # noqa: BLE001
        log.info("quote render: save failed (%s): %s", out_path, exc)
        return False


def _caption_html(text: str | None) -> str | None:
    """Turn ```fenced``` quote blocks into <pre> for parse_mode=HTML.

    Telegram only draws the code box when the caption is parsed as markup;
    everything outside the fences is HTML-escaped. An unclosed fence (the
    1024-char cut can eat the closing ```) still gets its </pre>.
    """
    if not text:
        return text
    parts = str(text).split("```")
    out = []
    for i, seg in enumerate(parts):
        seg = html.escape(seg, quote=False)
        if i % 2 == 1:
            seg = "<pre>" + seg + "</pre>"
        out.append(seg)
    return "".join(out)


def _quote_main_caption(qcap: str | None, main_cap: str | None,
                        qauthor: str | None = None,
                        limit: int = 1024) -> str:
    """MAIN post text, then a ``--`` line, then the quote text inside
    triple-backtick fences with the quote author's handle first in the box.

    The main post caption is ALWAYS kept whole; the quote text (often a long
    note tweet) is trimmed to whatever budget is left so Telegram's caption
    cap never swallows the main text.
    """
    qcap = (qcap or "").strip()
    main_cap = (main_cap or "").strip()
    qauthor = (qauthor or "").strip()
    if qauthor:
        qcap = f"{qauthor}\n{qcap}" if qcap else qauthor
    fence = ("```\n", "\n```")
    if not qcap:
        return main_cap[:limit]
    if not main_cap:
        inner = limit - len(fence[0]) - len(fence[1])
        if len(qcap) > inner:
            qcap = qcap[:inner - 1].rstrip() + "…"
        return fence[0] + qcap + fence[1]
    sep = "\n--\n"
    room = limit - len(main_cap) - len(sep) - len(fence[0]) - len(fence[1])
    if room < 20:
        return main_cap[:limit]
    if len(qcap) > room:
        qcap = qcap[:room - 1].rstrip() + "…"
    return main_cap + sep + fence[0] + qcap + fence[1]


def _quote_photo_keys(quote: dict) -> tuple[str, list[str]]:
    """Quote tweet id + photo media keys used to pull its images.

    fxtwitter serves tweet photos as ready-made JPEG cards at
    ``https://mosaic.fxtwitter.com/jpeg/<id>/<key>/<key>/...`` — no local
    image renderer, fonts or Pillow needed. One key per photo.
    """
    tid = str(quote.get("id") or "").strip()
    media = quote.get("media") or {}
    entries = media.get("all") or media.get("photos") or []
    keys = []
    for m in entries:
        if not isinstance(m, dict) or m.get("type") != "photo":
            continue
        url = m.get("url") or ""
        key = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1].split(".")[0]
        if key and re.fullmatch(r"[A-Za-z0-9_-]+", key):
            keys.append(key)
    return tid, keys


def fetch_quote_card(quote: dict, out_path: str) -> bool:
    """Save the quoted tweet's photos as one JPEG at ``out_path``.

    Uses fxtwitter's mosaic (tweet-images) endpoint directly; when the quote
    has no photos at all, falls back to X's own rendered post card
    (jf.x.com/images/post/<id>.png) so even a text-only quote still shows
    up as an image. Returns False when neither works.
    """
    tid, keys = _quote_photo_keys(quote)
    if tid and keys:
        url = ("https://mosaic.fxtwitter.com/jpeg/" + tid + "/"
               + "/".join(keys[:6]))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
            with urllib.request.urlopen(req, timeout=45) as r:
                data = r.read()
            if data.startswith(b"\xff\xd8\xff"):
                tmp = out_path + ".part"
                with open(tmp, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, out_path)
                return True
            log.info("quote card fetch returned non-JPEG (%s, %d bytes)",
                     url, len(data))
        except Exception as exc:  # noqa: BLE001
            log.info("quote card fetch failed (%s): %s", url, exc)
    if not tid:
        log.info("quote card skipped: no tweet id for %s", quote.get("id"))
        return False
    # Text-only (or photo-less) quote: render our own card (X's OG card
    # garbles Persian), fall back to X's post card only if rendering fails.
    try:
        if render_quote_card(quote, out_path):
            return True
    except Exception as exc:  # noqa: BLE001
        log.info("local quote card failed: %s", exc)
    url = f"https://jf.x.com/images/post/{tid}.png"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=45) as r:
            data = r.read()
    except Exception as exc:  # noqa: BLE001
        log.info("quote post-card fetch failed (%s): %s", url, exc)
        return False
    if not (data.startswith(b"\x89PNG\r\n\x1a\n")
            or data.startswith(b"\xff\xd8\xff")):
        log.info("quote post-card returned non-image (%s, %d bytes)",
                 url, len(data))
        return False
    try:
        tmp = out_path + ".part"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, out_path)
        return True
    except Exception as exc:  # noqa: BLE001
        log.info("quote card save failed (%s): %s", out_path, exc)
        return False


async def _send_quote_after(ctx, chat_id: int, tweet_id: str) -> None:
    """Quote delivery is guest-mode only: send NOTHING extra to any chat.

    The quote lives in the guest reply itself (mosaic cell for photos, inline
    quote text in the caption for video). Nothing is pushed to the private
    chat — the «دریافت در پیوی» button stays as an explicit opt-in only.
    """
    try:
        qstate, _qquote = await asyncio.to_thread(x_quote_state, tweet_id)
    except Exception:  # noqa: BLE001
        log.exception("quote state lookup failed for %s", tweet_id)
        return
    log.info("quote (%s) for %s is guest-only; nothing sent to chat %s",
             qstate, tweet_id, chat_id)


def _media_int(value) -> int | None:
    """Telegram wants width/height/duration as INTEGERS and rejects floats
    ("field duration must be a valid number"). fxtwitter reports an X video's
    duration as a float (e.g. 7.105), which broke every X-video delivery.
    Zero/absent stays omitted, exactly as the old `or None` did.
    """
    try:
        return int(float(value)) or None
    except (TypeError, ValueError):
        return None


def _link_safe_truncate(text: str, limit: int = 1024) -> str:
    """Trim to [limit] chars WITHOUT cutting a URL mid-way.

    Telegram caps captions at 1024 chars; a blind [:1024] slice can amputate
    a link that ends the caption — the link then looks 'gone'. When the cut
    lands inside the last URL, the URL is dropped whole instead (the rest of
    the caption is kept). No URL = no change.
    """
    if not text or len(text) <= limit:
        return text
    cut = text[:limit]
    tail = cut[-300:]
    m = re.search(r"https?://\S+", tail)
    if m:
        drop_from = len(cut) - (len(tail) - m.start())
        cut = cut[:drop_from].rstrip()
    return cut


def _sig_parts(body: str, author: str, pro: bool) -> list:
    """Caption body + optional signature, with a BLANK LINE between them.

    Pro mode: the constant 📬 line always goes under the post, separated by
    one empty line (Enter). Quick mode: body only, no signature.
    """
    parts = [p for p in (body.strip(),) if p]
    if pro:
        sig = author_line(author)
        if sig:
            parts.append("")      # blank line: Enter between caption and 📬
            parts.append(sig)
    return parts


def x_tweet_author(tweet_id: str) -> str:
    """Author display name of an X post via fxtwitter (no @handle). '' on failure."""
    data = fetch_x_tweet(tweet_id)
    author = ((data or {}).get("tweet") or {}).get("author") or {}
    return (author.get("name") or "").strip()


def _x_thread_texts_threadreader(tweet_id: str) -> list[str]:
    """Unrolled thread texts via threadreaderapp only (best-effort)."""
    import html as _html
    try:
        req = urllib.request.Request(
            f"https://threadreaderapp.com/thread/{tweet_id}.html",
            headers={"User-Agent": BROWSER_UA})
        resp = urllib.request.urlopen(req, timeout=25)
        page = resp.read().decode("utf-8", "ignore")
        if "/authenticate" in resp.geturl():
            return []
        blocks = re.findall(
            r'data-screenname="([^"]+)" data-tweet="(\d+)" dir="auto">(.*?)</div>',
            page, re.S)
    except Exception as e:
        log.warning("threadreader failed for %s: %s", tweet_id, e)
        return []
    texts = []
    for _sn, _tid, body in blocks:
        b = re.sub(r"<br\s*/?>", "\n", body)
        b = re.sub(r"<sup class=\"tw-permalink\">.*?</sup>", "", b, flags=re.S)
        t = _html.unescape(re.sub(r"<[^>]+>", "", b)).strip()
        if t:
            texts.append(t)
    return texts

NITTER_INSTANCES = ["nitter.lol", "nitter.privacyredirect.com", "nitter.tiekoetter.com", "nitter.poast.org"]


def x_tweet_author_handle(tweet_id: str) -> str:
    """@-less screen_name of a post's author via fxtwitter ('' on failure)."""
    data = fetch_x_tweet(tweet_id)
    author = ((data or {}).get("tweet") or {}).get("author") or {}
    return (author.get("screen_name") or "").strip()


def _nitter_own_tweets(tweet_id: str, handle: str) -> list[tuple[str, str]]:
    """(status_id, text) of the AUTHOR's OWN tweets in the conversation (root excluded).

    The item's own author lives in its tweet-link permalink (/AUTHOR/status/…);
    the in-text @username is unreliable — replies echo the main handle first.
    """
    import html as _html
    if not handle:
        return []
    for inst in NITTER_INSTANCES:
        try:
            req = urllib.request.Request(
                f"https://{inst}/{handle}/status/{tweet_id}",
                headers={"User-Agent": BROWSER_UA})
            page = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore")
            if "not a bot" in page or "Not a robot" in page or "Just a moment" in page:
                continue
            items = re.findall(
                r'<div class="timeline-item[^"]*"[^>]*>(.*?)(?=<div class="timeline-item|<footer)',
                page, re.S)
            out = []
            for it in items:
                link = re.search(r'<a class="tweet-link" href="/([^/]+)/status/(\d+)', it)
                if not link or link.group(1).lower() != handle.lower():
                    continue
                sid = link.group(2)
                if sid == tweet_id:
                    continue
                t = re.search(r'<div class="tweet-content[^>]*>(.*?)</div>', it, re.S)
                if not t:
                    continue
                b = re.sub(r"<br\s*/?>", "\n", t.group(1))
                txt = _html.unescape(re.sub(r"<[^>]+>", "", b)).strip()
                if txt:
                    out.append((sid, txt))
            if out:
                return out
        except Exception as e:
            log.warning("nitter %s failed for %s: %s", inst, tweet_id, e)
            continue
    return []


def _nitter_thread(tweet_id: str, handle: str) -> list[str]:
    """Author's own tweets' texts in the conversation (root excluded), via nitter."""
    return [t for _, t in _nitter_own_tweets(tweet_id, handle)]


def x_self_reply_continuation(tweet_id: str) -> list[str]:
    """The author's OWN continuation of the post, in reading order.

    Walks the author's SELF-REPLY CHAIN under this root post: the author
    completes a cut-off caption in their own replies, which can themselves be
    continued by further self-replies (a chain, not just direct replies).
    Replies the author wrote to OTHER people's comments are excluded. Nitter
    provides the conversation (ids + text), fxtwitter resolves each reply's
    parent. Returns [] when none.
    """
    handle = x_tweet_author_handle(tweet_id)
    if not handle:
        return []
    pairs = _nitter_own_tweets(tweet_id, handle)
    if not pairs:
        return []
    text_of = {sid: txt for sid, txt in pairs}
    # Resolve each author tweet's parent via fxtwitter, then build children map.
    # Also prefer fxtwitter's text: it expands t.co short links into the FULL
    # target URL, while nitter's rendered text truncates links
    # ("marketplace.visualstudio.com…") — that truncation was exactly the
    # "link vanishes" complaint.
    children: dict[str, list[str]] = {}
    for sid in text_of:
        try:
            req = urllib.request.Request(
                f"https://api.fxtwitter.com/{handle}/status/{sid}",
                headers={"User-Agent": BROWSER_UA})
            body = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
            tw = (json.loads(body).get("tweet")) or {}
            parent = tw.get("replying_to_status")
        except Exception as e:
            log.warning("fxtwitter parent check failed for %s: %s", sid, e)
            continue
        if not parent:
            continue
        fx_text = (tw.get("text") or "").strip()
        if fx_text:
            text_of[sid] = fx_text
        children.setdefault(parent, []).append(sid)
    # DFS from the root, following the author's self-reply chain only.
    # Children keep nitter's timeline order (already chronological).
    out: list[str] = []
    seen = set()
    queue = [tweet_id]
    while queue:
        cur = queue.pop(0)
        for child in children.get(cur, []):
            if child in seen:
                continue
            seen.add(child)
            out.append(text_of[child])
            queue.append(child)
    return out


def _x_thread_from_fxtwitter(tweet_id: str) -> list[str]:
    """Author's continuation via fxtwitter's ``thread`` field (user-routed URL).

    fxtwitter returns ``tweet.thread`` = the rest of the author's own thread when
    the post is part of one — same no-auth API per media as for captions/photos.
    """
    handle = x_tweet_author_handle(tweet_id)
    if not handle:
        return []
    try:
        req = urllib.request.Request(
            f"https://api.fxtwitter.com/{handle}/status/{tweet_id}",
            headers={"User-Agent": BROWSER_UA})
        data = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore"))
    except Exception as e:
        log.warning("fxtwitter thread failed for %s: %s", tweet_id, e)
        return []
    th = (((data or {}).get("tweet")) or {}).get("thread")
    if not isinstance(th, list):
        return []
    return [t.get("text", "").strip() for t in th if (t.get("text") or "").strip()]


def x_thread_texts(tweet_id: str) -> list[str]:
    """Author's own unrolled thread texts for a post.

    Sources, in order: fxtwitter ``tweet.thread`` (author continuation, media-safe)
    → threadreader (unrolled thread) → author's self-replies on X/Nitter.
    The root tweet text is included as first element when present.
    """
    texts = _x_thread_from_fxtwitter(tweet_id)
    if not texts:
        texts = _x_thread_texts_threadreader(tweet_id)
    if not texts:
        root = x_tweet_caption(tweet_id)
        selfrep = x_self_reply_continuation(tweet_id)
        if root or selfrep:
            texts = ([root] if root else []) + selfrep
    return texts


def download_x_video(tweet_id: str, max_height: int | None = None) -> tuple[str | None, str | None]:
    """Download an X post video directly from twimg (no auth). Returns (path, error).
    max_height: if set, prefer variants at/below this height before the size-fit pick."""
    variants = x_video_variants(tweet_id)
    if not variants:
        return None, "ویدیویی برای این پست پیدا نکردم (خصوصی/حذف‌شده یا API در دسترس نیست)."
    if max_height:
        capped = [v for v in variants if (v.get("height") or 0) <= max_height]
        if capped:
            variants = capped
    variant = _pick_x_video_variant(variants)
    if not variant:
        return None, "ویدیویی برای این پست پیدا نکردم (خصوصی/حذف‌شده یا API در دسترس نیست)."
    dest = os.path.join(DOWNLOAD_DIR, f"x_{tweet_id}.mp4")
    try:
        req = urllib.request.Request(variant["url"], headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=300) as resp, open(dest, "wb") as fh:
            shutil.copyfileobj(resp, fh)
    except Exception as e:
        return None, f"دانلود ویدیو شکست خورد: {str(e)[:150]}"
    if not os.path.isfile(dest) or os.path.getsize(dest) == 0:
        return None, "فایل ویدیو خالی بود."
    return dest, None


def download_x_photos(urls: list[str]) -> tuple[list[str], int]:
    """Download photos into a temp dir. Returns (local_paths, failed_count)."""
    tmpdir = tempfile.mkdtemp(prefix="xd-x-", dir=DOWNLOAD_DIR)
    paths, failed = [], 0
    for i, u in enumerate(urls):
        dest = os.path.join(tmpdir, f"{i + 1:02d}.jpg")
        try:
            req = urllib.request.Request(u, headers={"User-Agent": BROWSER_UA})
            with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as fh:
                fh.write(resp.read())
            if os.path.getsize(dest) > 0:
                paths.append(dest)
            else:
                failed += 1
        except Exception as e:
            log.warning("x photo %s failed: %s", u, e)
            failed += 1
    return paths, failed


# Telegram rejects any photo above 10 MB (and needs a real bitmap — not the
# WebP that X sometimes serves). 9.5 MB leaves headroom for the multipart
# wrapper, and a smaller `name=` rendition is always available.
X_PHOTO_MAX_BYTES = 9_500_000
X_PHOTO_RENDITIONS = ("orig", "4096x4096", "large", "medium")


def _x_photo_url(url: str, name: str) -> str:
    """Same pbs.twimg.com photo at a different `name=` rendition."""
    if "name=" in url:
        return re.sub(r"name=[^&]+", f"name={name}", url)
    return url + ("&" if "?" in url else "?") + "name=" + name


def _x_to_jpeg(src: str, dest: str) -> bool:
    """Re-encode a non-JPEG slide (WebP/AVIF/GIF) to a plain JPEG still."""
    try:
        r = subprocess.run(
            [FFMPEG, "-y", "-loglevel", "error",
             "-filter_threads", "1", "-i", src, "-threads", "1",
             "-frames:v", "1", "-q:v", "3", dest],
            capture_output=True, timeout=90)
    except Exception as e:  # noqa: BLE001 - one broken slide must not kill the album
        log.info("x photo convert failed: %s", e)
        return False
    return r.returncode == 0 and os.path.isfile(dest) and os.path.getsize(dest) > 0


def _fetch_x_photo(url: str, tmpdir: str, idx: int) -> str | None:
    """Download one X photo, stepping down renditions until it fits Telegram."""
    for name in X_PHOTO_RENDITIONS:
        src = os.path.join(tmpdir, f"{idx:02d}.{name}.src")
        try:
            req = urllib.request.Request(_x_photo_url(url, name),
                                         headers={"User-Agent": BROWSER_UA})
            with urllib.request.urlopen(req, timeout=60) as resp, open(src, "wb") as fh:
                shutil.copyfileobj(resp, fh)
        except Exception as e:
            log.warning("x photo %s (%s) failed: %s", url, name, e)
            continue
        if not os.path.isfile(src) or os.path.getsize(src) == 0:
            continue
        size = os.path.getsize(src)
        if size > X_PHOTO_MAX_BYTES:
            log.info("x photo %d is %.1fMB at %s — trying a smaller rendition",
                     idx, size / 1048576, name)
            continue
        with open(src, "rb") as fh:
            magic = fh.read(12)
        if magic.startswith(b"\xff\xd8"):
            dest = os.path.join(tmpdir, f"{idx:02d}.jpg")
            os.replace(src, dest)
            return dest
        dest = os.path.join(tmpdir, f"{idx:02d}.jpg")
        if _x_to_jpeg(src, dest):
            return dest
        return src
    return None


def _fetch_x_video_item(item: dict, tmpdir: str, idx: int) -> str | None:
    """Download one video slide, using the best mp4 variant under the 50MB cap."""
    duration = item.get("duration") or 0
    width, height = item.get("width"), item.get("height")
    variants = [{"url": v["url"], "bitrate": v.get("bitrate") or 0,
                 "duration": duration, "width": width, "height": height}
                for v in (item.get("variants") or []) if v.get("url")]
    if not variants:
        variants = [{"url": item.get("url"), "bitrate": 0,
                     "duration": duration, "width": width, "height": height}]
    variants = [v for v in variants if v.get("url")]
    if not variants:
        return None

    def est(v):
        return (v["bitrate"] or 0) * (v.get("duration") or 60) / 8

    ordered = sorted(variants, key=est)
    fitted = [v for v in ordered if est(v) <= 49_000_000] or ordered[:1]
    dest = os.path.join(tmpdir, f"{idx:02d}.mp4")
    for v in reversed(fitted):
        try:
            req = urllib.request.Request(v["url"], headers={"User-Agent": BROWSER_UA})
            with urllib.request.urlopen(req, timeout=300) as resp, open(dest, "wb") as fh:
                shutil.copyfileobj(resp, fh)
        except Exception as e:
            log.warning("x video slide %d failed: %s", idx, e)
            continue
        if os.path.isfile(dest) and os.path.getsize(dest) > 0:
            return dest
    return None


def download_x_items(items: list[dict], tmpdir: str) -> tuple[list[dict], int]:
    """Download every slide of an X post (photos + videos) into ``tmpdir``."""
    out: list[dict] = []
    failed = 0
    for i, it in enumerate(items):
        try:
            if it["type"] == "photo":
                path = _fetch_x_photo(it["url"], tmpdir, i)
            else:
                path = _fetch_x_video_item(it, tmpdir, i)
        except Exception as e:  # noqa: BLE001 - one dead slide must not kill all
            log.warning("x slide %d failed: %s", i, e)
            path = None
        if path:
            out.append({"path": path, "type": it["type"]})
        else:
            failed += 1
    return out, failed


def cleanup_dir(path: str):
    shutil.rmtree(path, ignore_errors=True)


# ── Instagram profile picture support (no auth, multi-source) ───────────
IG_USER_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/([A-Za-z0-9_.]+)/?(?:[?#].*)?$",
    re.IGNORECASE,
)
IG_STORY_RE = re.compile(r"instagram\.com/stories/", re.IGNORECASE)
IG_P_RE = re.compile(r"instagram\.com/(p|reel|tv)/", re.IGNORECASE)
# /p/ can be a single photo, a video, or a carousel (slide post). Reels and
# IGTV are single videos and keep the normal quality-picker flow.
IG_POST_RE = re.compile(
    r"https?://(?:www\.)?instagram\.com/p/([A-Za-z0-9_-]+)", re.IGNORECASE)
# YouTube community "post" (multi-image / text / poll), e.g.
# https://www.youtube.com/post/Ugkx...
YT_POST_RE = re.compile(
    r"https?://(?:www\.|m\.)?youtube\.com/post/([A-Za-z0-9_-]+)", re.IGNORECASE)


def _http_get(url: str, headers: dict | None = None, timeout: int = 25) -> bytes:
    """Blocking GET returning raw bytes. Raises on HTTP errors."""
    h = {"User-Agent": BROWSER_UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _ig_profile_from_instagram_api(username: str) -> str | None:
    """Try Instagram's own web profile API (best quality: profile_pic_url_hd)."""
    app_ids = ("936619743392459", "1217981644879628")
    for app_id in app_ids:
        try:
            data = _http_get(
                "https://www.instagram.com/api/v1/users/web_profile_info/?"
                + urllib.parse.urlencode({"username": username}),
                headers={
                    "x-ig-app-id": app_id,
                    "x-requested-with": "XMLHttpRequest",
                    "accept": "*/*",
                    "referer": f"https://www.instagram.com/{username}/",
                },
            )
            user = json.loads(data)["data"]["user"]
            return user.get("profile_pic_url_hd") or user.get("profile_pic_url")
        except Exception as e:
            log.info("ig api %s failed for %s: %s", app_id, username, e)
    return None


def _ig_profile_from_instastatistics(username: str) -> str | None:
    """Fallback: instastatistics embeds the IG CDN profile avatar (needs a real browser via CDP).

    The requested user's own avatar is matched by the page's profile header (h1/h2 text) or the
    img alt text containing the username — never the generic first image on the page.
    """
    if not os.path.isfile("/root/.cache/ms-playwright/chromium-1208/chrome-linux64/chrome"):
        if not (shutil.which("chromium") or shutil.which("google-chrome")):
            return None
    safe_user = json.dumps(username)  # quoted JS string literal
    js_probe = (
        "(async () => {"
        "  const user = " + safe_user + ".toLowerCase().replace(/^@/, '');"
        "  const norm = s => (s || '').toLowerCase().replace(/^@/, '');"
        "  for (let i = 0; i < 12; i++) {"
        "    await new Promise(r => setTimeout(r, 1000));"
        "    const imgs = [...document.querySelectorAll('img')].filter("
        "      i => (i.src || '').includes('api/img'));"
        "    const h1 = document.querySelector('h1, h2, [class*=\"username\"]');"
        "    const uname = norm(h1 && h1.textContent);"
        "    const target = imgs.find(i => norm(i.alt) === user)"
        "      || imgs.find(i => norm(i.alt).includes(user) && user.length > 2)"
        "      || (uname && imgs.find(i => norm(i.alt).includes(uname) && uname.length > 2));"
        "    if (target) {"
        "      const u = new URL(target.src).searchParams.get('url');"
        "      if (u) return JSON.stringify({alt: target.alt || '', url: u});"
        "    }"
        "  }"
        "  return JSON.stringify({err: 'avatar not found for ' + user});"
        "})()"
    )
    try:
        # Use CDP on the persistent local Chrome daemon (port 9222) if present.
        req = urllib.request.Request("http://127.0.0.1:9222/json/version", method="GET")
        urllib.request.urlopen(req, timeout=5)
        return _ig_profile_via_cdp(username, js_probe)
    except Exception:
        return None


def _ig_profile_via_cdp(username: str, js_probe: str) -> str | None:
    """Open the profile stats page in local Chrome (CDP :9222) and extract the CDN avatar URL."""
    import base64

    async def _run():
        import websockets
        req = urllib.request.Request(
            "http://127.0.0.1:9222/json/new?about:blank", method="PUT"
        )
        tab = json.load(urllib.request.urlopen(req, timeout=15))
        pending: dict = {}

        async with websockets.connect(
            tab["webSocketDebuggerUrl"], max_size=80 * 1024 * 1024
        ) as ws:
            mid = 0

            async def reader():
                try:
                    while True:
                        msg = json.loads(await ws.recv())
                        if "id" in msg and msg["id"] in pending:
                            pending.pop(msg["id"]).set_result(msg)
                except Exception:
                    pass

            async def cmd(method, params=None):
                nonlocal mid
                mid += 1
                fut = asyncio.get_event_loop().create_future()
                pending[mid] = fut
                await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
                return await asyncio.wait_for(fut, timeout=30)

            rt = asyncio.create_task(reader())
            await cmd("Page.enable")
            await cmd("Runtime.enable")
            await cmd("Page.navigate", {"url": f"https://instastatistics.com/{username}"})
            await asyncio.sleep(14)
            res = await cmd("Runtime.evaluate", {
                "expression": js_probe, "returnByValue": True, "awaitPromise": True
            })
            rt.cancel()
            return (res.get("result", {}).get("result", {}).get("value") or "NOT_FOUND")

    try:
        val = asyncio.run(_run())
    except Exception as e:
        log.info("ig cdp extract failed for %s: %s", username, e)
        return None
    if not val or not val.startswith("{"):
        return None
    try:
        parsed = json.loads(val)
    except Exception:
        return None
    url = parsed.get("url") or ""
    alt = parsed.get("alt") or ""
    if not url.startswith("http"):
        log.info("ig cdp: no avatar for %s (%s)", username, parsed.get("err") or alt)
        return None
    log.info("ig cdp: matched avatar for %s via alt=%r", username, alt)
    return url


def fetch_ig_profile_pic_url(username: str) -> str | None:
    """Return the profile picture URL for an IG username (HD first)."""
    return _ig_profile_from_instagram_api(username) or _ig_profile_from_instastatistics(
        username
    )


def download_ig_profile_pic(username: str) -> tuple[str | None, str | None]:
    """Download the profile picture. Returns (local_path, error)."""
    try:
        url = fetch_ig_profile_pic_url(username)
        if not url:
            return None, "عکس پروفایل پیدا نشد (پروفایل خصوصی/حذف‌شده یا محدودیت دسترسی)."
        dest = os.path.join(DOWNLOAD_DIR, f"ig_{username}_profile.jpg")
        data = _http_get(url, headers={"User-Agent": BROWSER_UA}, timeout=60)
        if not data.startswith(b"\xff\xd8") and not data.startswith(b"\x89PNG"):
            return None, "فایل دانلودشده عکس معتبر نبود."
        with open(dest, "wb") as fh:
            fh.write(data)
        return dest, None
    except Exception as e:
        log.warning("ig profile pic %s failed: %s", username, e)
        return None, f"خطا: {redact_text(str(e)[:150])}"


# ── Instagram carousel + YouTube community post (photos / albums) ────────
def _json_find_all(node, key: str) -> list:
    """Recursively collect every value stored under [key]."""
    out = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                out.append(v)
            out.extend(_json_find_all(v, key))
    elif isinstance(node, list):
        for x in node:
            out.extend(_json_find_all(x, key))
    return out


def _json_find_one(node, key: str):
    """Recursively return the first value stored under [key] (or None)."""
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for v in node.values():
            found = _json_find_one(v, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for x in node:
            found = _json_find_one(x, key)
            if found is not None:
                return found
    return None


def _ytdlp_json(url: str) -> dict | None:
    """Run `yt-dlp -J` (metadata only) and return the parsed dict.

    --ignore-no-formats-error keeps image-only slides in the playlist instead
    of dropping them, so carousels expose every slide.
    """
    cmd = [YTDLP, "--no-warnings", "--socket-timeout", "30",
           "--ignore-no-formats-error", "-J", url]
    cookies_file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "cookies.txt")
    if os.path.isfile(cookies_file):
        cmd = cmd[:2] + ["--cookies", cookies_file] + cmd[2:]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if not r.stdout.strip():
            return None
        return json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as e:
        log.warning("yt-dlp -J failed for %s: %s", url, e)
        return None


def fetch_ig_items(url: str) -> tuple[list[dict], str, str]:
    """Return (items, caption, author) for an Instagram photo/carousel post.

    Each item is {"type": "photo"|"video", "url": ..., "headers": {...}}.
    Video slides expose a direct CDN `url`; image slides expose the full
    image as `thumbnail` (yt-dlp only knows about video formats).
    """
    info = _ytdlp_json(url)
    if not info:
        return [], "", ""
    caption = sanitize_caption(info.get("description") or info.get("title") or "")
    author = (info.get("uploader") or info.get("channel") or "").strip()
    entries = info.get("entries") if info.get("_type") == "playlist" else [info]
    items, seen = [], set()
    for e in entries or []:
        if not e:
            continue
        headers = e.get("http_headers") or {}
        link = e.get("url")
        kind = None
        audio_url = None
        if link and e.get("ext") in ("mp4", "webm", "m4v", "mov"):
            kind = "video"
            # yt-dlp lists Instagram carousel slides as DASH video-only, but
            # the numeric "progressive" formats are H.264 (and usually carry
            # AAC audio) — the only variant every Telegram client plays.
            formats = e.get("formats") or []
            progressive = [
                f for f in formats
                if f.get("url")
                and not str(f.get("format_id") or "").startswith("dash")
                and f.get("vcodec") in (None, "none")
                and f.get("acodec") in (None, "none")]
            if progressive:
                best = max(progressive, key=lambda f: (
                    f.get("filesize") or f.get("filesize_approx") or 0))
                link = best["url"]
                headers = best.get("http_headers") or headers
            else:
                videos = [f for f in formats
                          if f.get("url") and f.get("vcodec") not in (None, "none")]
                if videos:
                    avc = [f for f in videos
                           if (f.get("vcodec") or "").startswith("avc1")]
                    pool = avc or videos
                    best = max(pool, key=lambda f: (
                        f.get("height") or 0, f.get("tbr") or 0))
                    link = best["url"]
                    headers = best.get("http_headers") or headers
                # Video-only DASH: keep the separate audio track for muxing.
                audios = [f for f in formats
                          if f.get("url") and f.get("acodec") not in (None, "none")]
                if audios:
                    best_a = max(audios, key=lambda f: f.get("tbr") or 0)
                    audio_url = best_a["url"]
        if not kind:
            link = e.get("thumbnail")
            if not link:
                thumbs = e.get("thumbnails") or []
                link = thumbs[0].get("url") if thumbs else None
            if link:
                kind = "photo"
        if not kind or link in seen:
            continue
        seen.add(link)
        item = {"type": kind, "url": link, "headers": headers}
        if audio_url:
            item["audio_url"] = audio_url
        items.append(item)
    return items, caption, author


def fetch_yt_post(post_id: str) -> tuple[list[dict], str, str]:
    """Return (images, text, author) for a YouTube community post.

    Reads `ytInitialData` from the public post page; `backstageImageRenderer`
    nodes cover both single-image and `postMultiImageRenderer` (album) posts.
    """
    url = f"https://www.youtube.com/post/{post_id}?hl=en"
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": BROWSER_UA,
                          "Accept-Language": "en-US,en;q=0.9"})
        with urllib.request.urlopen(req, timeout=30) as r:
            html = r.read().decode("utf-8", "replace")
    except Exception as e:
        log.warning("youtube post fetch failed %s: %s", post_id, e)
        return [], "", ""
    m = re.search(r"var ytInitialData\s*=\s*(\{.*?\});</script>", html, re.S)
    if not m:
        return [], "", ""
    try:
        data = json.loads(m.group(1))
    except Exception:
        return [], "", ""
    post = _json_find_one(data, "backstagePostRenderer")
    if not isinstance(post, dict):
        return [], "", ""

    def _text(node) -> str:
        if not isinstance(node, dict):
            return ""
        runs = node.get("runs") or []
        if runs:
            return "".join(r.get("text", "") for r in runs)
        return node.get("simpleText", "")

    author = _text(post.get("authorText"))
    body = _text(post.get("contentText"))
    images = []
    for node in _json_find_all(post.get("backstageAttachment") or {},
                               "backstageImageRenderer"):
        thumbs = (node.get("image") or {}).get("thumbnails") or []
        if not thumbs:
            continue
        best = max(thumbs, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
        link = best.get("url") or ""
        # Full-size URLs default to WebP; =s2048 returns a JPEG Telegram
        # accepts as a photo (and keeps the album well under limits).
        if link and re.search(r"=s\d+", link):
            link = re.sub(r"=s\d+.*$", "=s2048", link)
        elif link.startswith("https://yt3."):
            link += "=s2048"
        if link:
            images.append({"type": "photo", "url": link, "headers": {}})
    return images, sanitize_caption(body), author.strip()


def _sniff_kind(path: str) -> str:
    """'photo' for JPEG/PNG/WebP magic bytes, else 'video'."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except Exception:
        return "video"
    if head.startswith(b"\xff\xd8") or head.startswith(b"\x89PNG"):
        return "photo"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "photo"
    return "video"


def _mux_audio(video_path: str, audio_path: str, dest: str) -> bool:
    """Mux a separate DASH audio track into [video_path]; True on success."""
    try:
        r = subprocess.run(
            [FFMPEG, "-y", "-loglevel", "error",
             "-i", video_path, "-i", audio_path,
             "-c", "copy", "-shortest", dest],
            capture_output=True, timeout=180)
        if r.returncode == 0 and os.path.isfile(dest) and os.path.getsize(dest) > 0:
            return True
        log.warning("ffmpeg mux failed: %s", (r.stderr or b"")[:200])
    except Exception as e:
        log.warning("ffmpeg mux failed: %s", e)
    return False


def download_media_items(items: list[dict], tmpdir: str) -> tuple[list[dict], int]:
    """Download media items into [tmpdir]; return ([{path,type}], failed)."""
    out, failed = [], 0
    for i, it in enumerate(items):
        try:
            headers = {"User-Agent": BROWSER_UA}
            headers.update(it.get("headers") or {})
            req = urllib.request.Request(it["url"], headers=headers)
            ext = ".mp4" if it["type"] == "video" else ".jpg"
            dest = os.path.join(tmpdir, f"{i:02d}{ext}")
            with urllib.request.urlopen(req, timeout=90) as r:
                size = r.headers.get("Content-Length")
                if size and size.isdigit() and int(size) > DOC_LIMIT:
                    failed += 1
                    continue
                with open(dest, "wb") as fh:
                    shutil.copyfileobj(r, fh)
            if os.path.getsize(dest) == 0:
                raise IOError("empty file")
            kind = _sniff_kind(dest)
            if kind == "photo":
                try:
                    with open(dest, "rb") as fh:
                        head = fh.read(12)
                    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                        jpg = os.path.join(tmpdir, f"{i:02d}.jpg")
                        r = subprocess.run(
                            [FFMPEG, "-y", "-loglevel", "error",
                             "-i", dest, "-q:v", "2", jpg],
                            capture_output=True, timeout=120)
                        if r.returncode == 0 and os.path.isfile(jpg):
                            dest = jpg
                except Exception as e:
                    log.warning("webp convert failed: %s", e)
            audio_url = it.get("audio_url")
            if kind == "video" and audio_url:
                audio_path = os.path.join(tmpdir, f"{i:02d}.m4a")
                muxed = os.path.join(tmpdir, f"{i:02d}_mux.mp4")
                try:
                    areq = urllib.request.Request(
                        audio_url, headers={"User-Agent": BROWSER_UA})
                    with urllib.request.urlopen(areq, timeout=90) as ar, \
                            open(audio_path, "wb") as afh:
                        shutil.copyfileobj(ar, afh)
                    if _mux_audio(dest, audio_path, muxed):
                        dest = muxed
                except Exception as e:
                    log.warning("audio track download failed: %s", e)
            out.append({"path": dest, "type": kind})
        except Exception as e:
            log.warning("media download failed (%s): %s", it.get("url", "")[:80], e)
            failed += 1
    return out, failed


# ── Access control ──────────────────────────────────────────────────────
def is_owner(update: Update) -> bool:
    """The MAIN admin: panel, /add /del, channel publishing."""
    return update.effective_user is not None and update.effective_user.id == ALLOWED_USER_ID


def is_allowed(update: Update) -> bool:
    """Any user granted access (admin included) — downloads, modes, guest."""
    user = update.effective_user
    return user is not None and user.id in allowed_ids()


def guest_allowed(user_id: int | None) -> bool:
    """Who may summon the bot via @mention in a chat it is not a member of."""
    if user_id is None:
        return False
    return user_id in (GUEST_ALLOWED_IDS or allowed_ids())


# ── Handlers ────────────────────────────────────────────────────────────
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        uid = update.effective_user.id if update.effective_user else 0
        await update.message.reply_text(
            "🔒 دسترسی نداری.\n\n"
            f"شناسه عددی تو: {uid}\n"
            "این شناسه رو به مدیر ربات بده تا از پنل اضافه‌ت کنه.")
        return
    # Remember the display name of panel-added users for the /panel list.
    user = update.effective_user
    if user is not None and user.id in EXTRA_USERS and not EXTRA_USERS[user.id]:
        EXTRA_USERS[user.id] = user.full_name or user.username or ""
        try:
            save_extra_users()
        except OSError as e:
            log.warning("users.json save failed: %s", e)
    # Deep link handed out by a guest-mode reply: carry the URL over from the
    # chat where the bot was mentioned into its private chat, then run the
    # exact same pipeline as a normally received link.
    if ctx.args and ctx.args[0].startswith(GUEST_TOKEN_PREFIX):
        rec = redeem_guest_token(ctx.args[0], update.effective_user.id)
        if rec is None:
            await update.message.reply_text(
                "⌛️ این لینک منقضی شده یا مال شما نیست.\n"
                "دوباره توی همون چت ربات رو منشن کن."
            )
            return
        await update.message.reply_text(
            f"📥 لینک از چت مهمان دریافت شد:\n{rec['url']}"
        )
        if not await rate_gate(update):
            return
        # The auto-upgrade never writes into a private chat, so the deep link
        # must always run the normal pipeline here — even while the same URL
        # is being upgraded in the chat where the bot was mentioned.
        await handle_link(update, ctx, f"{rec['url']}\n{rec['note']}")
        return
    await update.message.reply_text(
        "🎬 لینک بفرست، ویدیو تحویل بگیر\n\n"
        "• ⚡ سریع: دانلود خودکار (۱۰۸۰p یا بهترین موجود) + کپشن — بدون سوال\n"
        "• 🎬 حرفه‌ای: اول کپشن و نام author پست، بعد انتخاب کیفیت\n"
        "• با دکمه‌های پایین می‌تونی حالت رو عوض کنی\n"
        "• یوتیوب / X / اینستاگرام / تیک‌تاک / ردیت و ۱۰۰۰+ سایت دیگه\n"
        "• پست‌های چندعکسی X → همهٔ عکسها یه‌جا میاد (بدون انتخاب کیفیت)\n"
        "• /mp3 قبل از لینک = فقط صدا (بدون انتخاب کیفیت)\n"
        "• /dp username یا لینک پروفایل اینستاگرام = عکس پروفایل\n"
        "• توی هر چت (حتی پیوی با دیگران) ربات رو @منشن کن = همون‌جا پیام می‌فرسته\n"
        "• /mystats = مصرف و سقف خودت\n"
        "• سقف تلگرام: ~۵۰MB — کیفیت‌های بالاتر ممکنه جا نشه"
        + ("\n\n👑 دستورات مدیر:\n"
           "• /panel — پنل مدیریت کاربران\n"
           "• /add <شناسه> یا ریپلای /add روی پیام کاربر — افزودن کاربر\n"
           "• /del <شناسه> — حذف کاربر\n"
           "• /users — فهرست کاربران مجاز\n"
           "• /stats — آمار مصرف همه · /stats <شناسه> · /stats disk\n"
           "• /limit <شناسه> <off|light|medium|strict|custom> — ریت‌لیمیت\n"
           "• /resetusage <شناسه|all> — صفر کردن آمار\n"
           "• /whoami — نمایش شناسه عددی خودت"
           if is_owner(update) else
           "\n\n✅ تو کاربر مجازی. /whoami و /mystats همیشه در دسترسن."),
        reply_markup=mode_kb(update.effective_chat.id),
    )


def _links_in_message(msg) -> list[str]:
    """HTTP(S) URLs in this message's OWN text/caption + entities only.

    Never inspects reply_to_message: a plain-text reply to a delivered post
    must do nothing. Includes text_link entity URLs and url-entity spans.
    """
    links: list[str] = []
    text = msg.text or msg.caption or ""
    for m in URL_RE.finditer(text or ""):
        links.append(m.group(0))
    ents = msg.entities or msg.caption_entities or []
    for ent in ents:
        if ent.type == "text_link" and ent.url:
            links.append(ent.url)
        elif ent.type == "url" and text:
            links.append(text[ent.offset: ent.offset + ent.length])
    seen: set[str] = set()
    out: list[str] = []
    for l in links:
        if l and l not in seen:
            seen.add(l)
            out.append(l)
    return out


def extract_url(text: str) -> str | None:
    m = URL_RE.search(text or "")
    return m.group(0) if m else None


def sanitize_caption(text: str | None) -> str:
    """Make text safe as a Telegram caption: no HTML tags (message may be sent
    with parse_mode=HTML), trimmed to the 1024-char caption limit."""
    if not text:
        return ""
    clean = re.sub(r"<[^>]*>", "", str(text)).strip()
    return clean[:1024]


def user_note(text: str | None) -> str:
    """The user's own note in a message: text with URLs and /mp3 stripped.
    Empty string if they only sent a bare link."""
    if not text:
        return ""
    stripped = re.sub(r"^/mp3\b", "", text, flags=re.I)
    stripped = URL_RE.sub("", stripped)
    return sanitize_caption(stripped)


async def ask_quality(update: Update, url: str, user_caption: str = "",
                      kind: str = "ytdlp", tweet_id: str = ""):
    """Show inline keyboard with quality choices, store pending URL + caption."""
    msg = await update.message.reply_text("📥 لینک دریافت شد. کیفیت مورد نظر؟")
    PENDING_URL[update.effective_chat.id] = {
        "url": url, "msg_id": msg.message_id, "user_caption": user_caption,
        "kind": kind, "tweet_id": tweet_id,
    }
    kb = [
        [
            InlineKeyboardButton("480p", callback_data="q:480"),
            InlineKeyboardButton("720p", callback_data="q:720"),
            InlineKeyboardButton("1080p", callback_data="q:1080"),
            InlineKeyboardButton("🎯 Best", callback_data="q:best"),
        ]
    ]
    await msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup(kb))


async def on_share(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """'ارسال به کانال' button: forward the exact stored message(s) to the channel."""
    if not is_owner(update):
        await update.callback_query.answer("فقط مدیر می‌تونه در کانال منتشر کنه.", show_alert=True)
        return
    key = update.callback_query.data.split(":", 1)[1]
    rec = SHARES.get(key)
    if not rec:
        await update.callback_query.answer("این پست منقضی شده (ربات ری‌استارت شده؟).", show_alert=True)
        return
    if update.effective_chat.id != rec["chat_id"]:
        await update.callback_query.answer("دکمه فقط همون چت خودش کار می‌کنه.", show_alert=True)
        return
    try:
        # Native re-post from the stored snapshot (file_id reuse — instant, no
        # re-download, and no "Forwarded from"/bot-name trace in the channel).
        await repost_to_channel(ctx.bot, rec)
    except Exception as e:
        await update.callback_query.answer(f"❌ ارسال به کانال نشد: {str(e)[:80]}", show_alert=True)
        return
    SHARES.pop(key, None)
    await update.callback_query.answer("✅ به کانال ارسال شد")
    try:
        await ctx.bot.edit_message_reply_markup(
            chat_id=rec["chat_id"], message_id=rec["message_ids"][-1], reply_markup=None)
    except Exception:
        pass


async def repost_to_channel(bot_obj, rec: dict) -> None:
    """Re-post the snapshotted payload into the channel natively (file_id reuse).

    Media/album/thread-text each re-created, NOT forwarded: no "Forwarded from"
    header and no bot signature — the channel posts as itself."""
    payload = rec["payload"]
    if rec.get("album") and len(payload) > 1:
        # Albums are capped at 10 per media group; mixed photo/video carousels
        # keep each item's own media type.
        for start in range(0, len(payload), TG_ALBUM_LIMIT):
            chunk = payload[start:start + TG_ALBUM_LIMIT]
            if len(chunk) == 1:
                it = chunk[0]
                cap = it.get("caption") if start == 0 else None
                if it["kind"] == "video":
                    await bot_obj.send_video(
                        SHARE_CHANNEL, video=it["file_id"], caption=cap,
                        supports_streaming=it.get("supports_streaming", True))
                else:
                    await bot_obj.send_photo(
                        SHARE_CHANNEL, photo=it["file_id"], caption=cap)
                continue
            media = []
            for i, it in enumerate(chunk):
                cap = it.get("caption") if (start == 0 and i == 0) else None
                if it["kind"] == "video":
                    media.append(InputMediaVideo(
                        media=it["file_id"], caption=cap,
                        supports_streaming=it.get("supports_streaming", True)))
                else:
                    media.append(InputMediaPhoto(
                        media=it["file_id"], caption=cap))
            await bot_obj.send_media_group(SHARE_CHANNEL, media)
        return
    if rec.get("multi_text"):
        for it in payload:
            await bot_obj.send_message(SHARE_CHANNEL, text=it["text"])
        return
    it = payload[0]
    k = it["kind"]
    if k == "video":
        await bot_obj.send_video(SHARE_CHANNEL, video=it["file_id"], caption=it.get("caption"),
                                 supports_streaming=it.get("supports_streaming", True))
    elif k == "photo":
        await bot_obj.send_photo(SHARE_CHANNEL, photo=it["file_id"], caption=it.get("caption"))
    elif k == "audio":
        await bot_obj.send_audio(SHARE_CHANNEL, audio=it["file_id"], caption=it.get("caption"))
    elif k == "document":
        await bot_obj.send_document(SHARE_CHANNEL, document=it["file_id"], caption=it.get("caption"))
    else:
        await bot_obj.send_message(SHARE_CHANNEL, text=it.get("text") or "")


async def on_mode_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Reply-keyboard press of ⚡ سریع / 🎬 حرفه‌ای — sticky per-chat mode switch."""
    if not is_allowed(update):
        return
    chat_id = update.effective_chat.id
    MODES[chat_id] = "quick" if (update.message.text or "").strip() == MODE_QUICK else "pro"
    await update.message.reply_text(
        f"✅ حالت: {MODE_QUICK if MODES[chat_id] == 'quick' else MODE_PRO} — "
        + ("هر لینک، خودکار با کیفیت خوب (۷۲۰p) + کپشن دانلود میشه."
           if MODES[chat_id] == "quick"
           else "اول کپشن و نام author، بعد انتخاب کیفیت."),
        reply_markup=mode_kb(chat_id))


FWD_NOTE = "↩️ برای انتشار در کانال، یک «/» اول متن بفرست."


def _strip_sig(text: str) -> str:
    """Remove our bot's channel signature lines so re-posts stay clean."""
    lines = [l for l in (text or "").splitlines()
             if "@twitteology" not in l and "📬" not in l]
    return "\n".join(lines).strip()


FWD_BUF: dict[str, list] = {}      # media_group_id -> [Message, ...]
FWD_TASKS: dict[str, object] = {}  # media_group_id -> asyncio flush task


def _media_item(cm):
    """InputMedia item for a forwarded photo/video/document (file_id reuse)."""
    if cm.photo:
        return InputMediaPhoto(media=cm.photo[-1].file_id, caption=cm.caption)
    if cm.video:
        return InputMediaVideo(media=cm.video.file_id, caption=cm.caption,
                               supports_streaming=True)
    if cm.document:
        return InputMediaDocument(media=cm.document.file_id, caption=cm.caption)
    if cm.audio:
        return InputMediaAudio(media=cm.audio.file_id, caption=cm.caption)
    return None


async def _flush_fwd_group(ctx, mgid: str, chat_id: int):
    """Publish a buffered forwarded album as ONE native channel album."""
    msgs = sorted(FWD_BUF.pop(mgid, []), key=lambda m: m.message_id)
    FWD_TASKS.pop(mgid, None)
    if not msgs:
        return
    try:
        media = []
        for cm in msgs:
            it = _media_item(cm)
            if it is None:
                continue
            if media:
                it = type(it)(media=it.media)  # caption only on the first item
            media.append(it)
        # captions: cleaned of our signature line
        if media and msgs[0].caption:
            cap = _strip_sig(msgs[0].caption)
            media[0] = type(media[0])(media=media[0].media, caption=cap or None)
        if len(media) > 1:
            await ctx.bot.send_media_group(SHARE_CHANNEL, media)
        elif len(media) == 1:
            it = media[0]
            k = type(it).__name__
            if k == "InputMediaPhoto":
                await ctx.bot.send_photo(SHARE_CHANNEL, photo=it.media, caption=it.caption)
            elif k == "InputMediaVideo":
                await ctx.bot.send_video(SHARE_CHANNEL, video=it.media,
                                         caption=it.caption, supports_streaming=True)
            elif k == "InputMediaAudio":
                await ctx.bot.send_audio(SHARE_CHANNEL, audio=it.media, caption=it.caption)
            else:
                await ctx.bot.send_document(SHARE_CHANNEL, document=it.media,
                                            caption=it.caption)
        await ctx.bot.send_message(chat_id, "✅ منتشر شد")
    except Exception:
        log.exception("fwd album flush failed")
        try:
            await ctx.bot.send_message(chat_id, "❌ انتشار آلبوم شکست خورد")
        except Exception:
            pass


async def on_channel_forward(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Admin forwards a post (channel/elsewhere) into the bot DM → publish it
    into SHARE_CHANNEL natively: no 'Forwarded from' header, no bot name."""
    if not is_owner(update):
        return
    m = update.message
    if getattr(m, "forward_origin", None) is None:
        return
    chat_id = update.effective_chat.id
    # Forwarded TEXT containing a link = old workflow: download that link instead.
    if (m.text and not _media_item(m)) and extract_url(m.text):
        await on_link(update, ctx)
        return
    # Album: Telegram delivers items as separate updates — buffer, flush after 2s.
    if m.media_group_id:
        FWD_BUF.setdefault(m.media_group_id, []).append(m)
        if m.media_group_id not in FWD_TASKS:
            FWD_TASKS[m.media_group_id] = asyncio.get_running_loop().call_later(
                2.0, lambda: asyncio.ensure_future(
                    _flush_fwd_group(ctx, m.media_group_id, chat_id)))
        return
    media = _media_item(m)
    try:
        if media is not None:
            if isinstance(media, InputMediaPhoto):
                await ctx.bot.send_photo(SHARE_CHANNEL, photo=media.media,
                                         caption=_strip_sig(m.caption or "") or None)
            elif isinstance(media, InputMediaVideo):
                await ctx.bot.send_video(SHARE_CHANNEL, video=media.media,
                                         caption=_strip_sig(m.caption or "") or None,
                                         supports_streaming=True)
            elif isinstance(media, InputMediaAudio):
                await ctx.bot.send_audio(SHARE_CHANNEL, audio=media.media,
                                         caption=_strip_sig(m.caption or "") or None)
            else:
                await ctx.bot.send_document(SHARE_CHANNEL, document=media.media,
                                            caption=_strip_sig(m.caption or "") or None)
            await m.reply_text("✅ منتشر شد")
            return
        txt = _strip_sig(m.text or "")
        if not txt:
            await m.reply_text("❌ متنی برای انتشار پیدا نشد.")
        elif txt.startswith("/"):
            # escape hatch: "/..." prefix publishes the text VERBATIM
            await ctx.bot.send_message(SHARE_CHANNEL, text=txt.lstrip("/").lstrip())
            await m.reply_text("✅ منتشر شد")
        else:
            await m.reply_text(FWD_NOTE)
    except Exception as e:
        log.exception("channel forward publish failed")
        try:
            await m.reply_text(f"❌ انتشار در کانال شکست خورد: {str(e)[:120]}")
        except Exception:
            pass


# ── Admin panel — multi-user access management ─────────────────────────
# user_id -> "add" | "del": the panel is waiting for that user to type an id.
AWAIT_ADD: dict[int, str] = {}

ID_RE = re.compile(r"^\s*(-?\d+)\s*$")


def parse_user_id(text: str) -> int | None:
    m = ID_RE.match(text or "")
    return int(m.group(1)) if m else None


class RawStatsCommand(filters.UpdateFilter):
    """Catch /stats even when Telegram sent no bot_command entity.

    Pasted text, a leading space or an odd client can produce a plain message
    that CommandHandler refuses; before this fallback the bot stayed silent.
    """

    def filter(self, update: Update) -> bool:
        msg = update.effective_message
        return (
            update.guest_message is None
            and msg is not None
            and bool(msg.text)
            and re.match(r"^\s*/stats(?:@[A-Za-z0-9_]+)?(?:\s|$)",
                         msg.text, re.IGNORECASE) is not None
        )


class UnknownCommand(filters.UpdateFilter):
    """Any other slash-text that did not match a real command handler."""

    def filter(self, update: Update) -> bool:
        msg = update.effective_message
        return (
            update.guest_message is None
            and msg is not None
            and bool(msg.text)
            and msg.text.lstrip().startswith("/")
        )


async def on_unknown_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    msg = update.effective_message
    user = update.effective_user
    log.info("unhandled command text from uid=%s: %r",
             user.id if user else None, (msg.text or "")[:120])
    await msg.reply_text(
        "دستور شناخته نشد. /help برای راهنما — آمار: /stats")


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    """Log handler exceptions (with context) and tell the owner."""
    log.error("handler failed for update %s",
              getattr(update, "update_id", "?"), exc_info=ctx.error)
    try:
        u = update if isinstance(update, Update) else None
        if (u is not None and u.effective_user is not None
                and u.effective_user.id == ALLOWED_USER_ID
                and u.effective_message is not None):
            await u.effective_message.reply_text(
                "⚠️ خطا در پردازش پیام؛ جزئیات در bot.log ثبت شد.")
    except Exception:
        log.exception("error notice failed")


class AwaitPanelInput(filters.UpdateFilter):
    """A plain text message from someone the panel is waiting on.

    Lives in its own handler group, registered BEFORE the link handler, so the
    id the admin types ("123456789") is consumed as a user id instead of being
    parsed as a download link. PTB runs at most one handler per group, which is
    exactly why this needs a group of its own.
    """

    def filter(self, update: Update) -> bool:
        user = update.effective_user
        msg = update.effective_message
        return (
            update.guest_message is None
            and user is not None
            and user.id in AWAIT_ADD
            and msg is not None
            and bool(msg.text)
            and not msg.text.startswith("/")
        )


def panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ افزودن کاربر", callback_data="adm:add"),
         InlineKeyboardButton("➖ حذف کاربر", callback_data="adm:del")],
        [InlineKeyboardButton("📋 فهرست کاربران", callback_data="adm:users"),
         InlineKeyboardButton("🔄 بازخوانی users.json", callback_data="adm:refresh")],
        [InlineKeyboardButton("📊 آمار مصرف", callback_data="adm:stats"),
         InlineKeyboardButton("⏱ محدودیت‌ها", callback_data="adm:limits")],
        [InlineKeyboardButton("💾 وضعیت دیسک", callback_data="adm:disk"),
         InlineKeyboardButton("ℹ️ وضعیت", callback_data="adm:status")],
    ])


def panel_text() -> str:
    lines = ["👤 پنل مدیریت کاربران", "",
             f"👑 مدیر اصلی: {ALLOWED_USER_ID}"]
    if EXTRA_USERS:
        lines.append("")
        lines.append("✅ کاربران اضافه‌شده از پنل:")
        for i, (uid, name) in enumerate(sorted(EXTRA_USERS.items()), 1):
            lines.append(f"  {i}. {name or '—'}  ·  {uid}")
    else:
        lines.append("\n(هنوز کاربری از پنل اضافه نشده)")
    if ENV_EXTRA_IDS:
        lines.append("")
        lines.append("🔧 کاربران env (ALLOWED_USER_IDS): "
                     + ", ".join(str(i) for i in sorted(ENV_EXTRA_IDS)))
    lines += ["",
              "➕ افزودن: /add <شناسه> یا ریپلای /add روی پیام کاربر",
              "➖ حذف:   /del <شناسه>",
              "ℹ️ شناسهٔ خودت: /whoami"]
    return "\n".join(lines)


def status_text() -> str:
    tracked = len(USAGE.get("users") or {})
    limited = sum(1 for uid in allowed_ids() if get_limit(uid))
    return "\n".join([
        "⚙️ وضعیت ربات",
        f"👥 کاربران مجاز: {len(allowed_ids())}",
        f"👤 کاربران پنل (users.json): {len(EXTRA_USERS)}",
        f"🔧 کاربران env: {len(ENV_EXTRA_IDS)}",
        f"🌐 Guest Mode: {'روشن' if GUEST_MODE else 'خاموش'}",
        f"📥 تحویل خودکار مهمان: {'روشن' if GUEST_DELIVER else 'خاموش'}",
        f"📊 کاربر رصدشده: {tracked} · محدودشده: {limited}",
        f"🎬 کش فایل: {len(FILE_CACHE)} مورد",
        f"⏳ تحویل مهمان در جریان: {len(GUEST_INFLIGHT)}",
        f"⬇️ دانلود فعال: {len(ACTIVE)}",
    ])


async def _finish_add(update: Update, target: int, name: str = "") -> None:
    if target == ALLOWED_USER_ID:
        await update.effective_message.reply_text(
            "👑 این شناسه متعلق به مدیر اصلیه.")
        return
    if not add_extra_user(target, name):
        await update.effective_message.reply_text(
            f"⚠️ {target} از قبل مجازه.")
        return
    await update.effective_message.reply_text(
        f"✅ کاربر {target} اضافه شد.\n"
        "حالا می‌تونه از ربات استفاده کنه.")


async def _finish_del(update: Update, target: int) -> None:
    if target == ALLOWED_USER_ID:
        await update.effective_message.reply_text(
            "❌ شناسهٔ مدیر اصلی رو نمی‌شه حذف کرد.")
        return
    if not remove_extra_user(target):
        await update.effective_message.reply_text(
            f"⚠️ {target} در فهرست پنل نیست."
            + ("\n(کاربران env با /del حذف نمی‌شن — ALLOWED_USER_IDS رو ویرایش کن.)"
               if target in ENV_EXTRA_IDS else ""))
        return
    await update.effective_message.reply_text(f"✅ کاربر {target} حذف شد.")


async def cmd_whoami(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Open to everyone: this is how a stranger learns their id."""
    user = update.effective_user
    if user is None:
        return
    if user.id == ALLOWED_USER_ID:
        role = "👑 مدیر اصلی"
    elif user.id in allowed_ids():
        role = "✅ کاربر مجاز"
    else:
        role = "🚫 دسترسی نداری"
    text = f"شناسهٔ عددی تو: {user.id}\n{role}"
    if user.id not in allowed_ids():
        text += "\nاین شناسه رو به مدیر ربات بده تا از پنل اضافه‌ت کنه."
    await update.message.reply_text(text)


async def cmd_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await update.message.reply_text("🔒 فقط مدیر می‌تونه پنل رو باز کنه.")
        return
    await update.message.reply_text(panel_text(), reply_markup=panel_kb())


async def cmd_users(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await update.message.reply_text("🔒 فقط مدیر.")
        return
    await update.message.reply_text(panel_text())


def _stats_arg(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> str:
    """First argument of /stats, whether PTB parsed it as a command or not."""
    args = getattr(ctx, "args", None)
    if args:
        return str(args[0]).strip()
    msg = update.effective_message
    text = (msg.text or "") if msg is not None else ""
    parts = text.split()
    return parts[1].strip() if len(parts) > 1 else ""


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/stats [<uid>|disk] — usage report (admin only)."""
    user = update.effective_user
    chat = update.effective_chat
    arg = _stats_arg(update, ctx)
    log.info("/stats invoked by uid=%s chat=%s arg=%r",
             user.id if user else None, chat.id if chat else None, arg)
    if not is_owner(update):
        await update.effective_message.reply_text("🔒 فقط مدیر.")
        return
    try:
        if arg.lower() in ("disk", "فضا", "دیسک"):
            text = disk_report_text()
        else:
            target = parse_user_id(arg) if arg else None
            text = usage_detail_text(target) if target is not None else usage_summary_text()
        await update.effective_message.reply_text(text)
        log.info("/stats replied to uid=%s (%d chars)", user.id if user else None, len(text))
    except Exception:
        log.exception("/stats failed for uid=%s arg=%r",
                      user.id if user else None, arg)
        try:
            await update.effective_message.reply_text(
                "⚠️ خطا در ساخت آمار؛ جزئیات در bot.log ثبت شد.")
        except Exception:
            log.exception("/stats error notice could not be sent")


async def cmd_mystats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Everyone may see their own usage and remaining budget."""
    user = update.effective_user
    if user is None:
        return
    await update.message.reply_text(usage_detail_text(user.id))


async def cmd_limit(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/limit [<uid> [off|light|medium|strict|custom <day> <mb> <sec>|show]]"""
    if not is_owner(update):
        await update.message.reply_text("🔒 فقط مدیر.")
        return
    args = list(ctx.args or [])
    if not args:
        await update.message.reply_text(
            "⏱ محدودیت کاربران — یکی رو انتخاب کن:", reply_markup=limits_kb())
        return
    target = parse_user_id(args[0])
    if target is None:
        await update.message.reply_text("❌ شناسهٔ عددی نامعتبره. مثال: /limit 123456789 medium")
        return
    if target == ALLOWED_USER_ID and not LIMIT_ADMIN:
        await update.message.reply_text(
            "👑 مدیر اصلی از محدودیت معاف است "
            "(برای اعمال، XD_LIMIT_ADMIN=1 را ست کن).")
        return
    what = (args[1].lower() if len(args) > 1 else "show")
    if what == "show":
        await update.message.reply_text(usage_detail_text(target))
        return
    if what == "custom":
        if len(args) < 5:
            await update.message.reply_text(
                "مثال: /limit 123456789 custom 10 100 30\n"
                "(روزانه، مگابایت، ثانیه بین درخواست‌ها)")
            return
        try:
            day, mb, cd = (int(args[2]), int(args[3]), int(args[4]))
        except ValueError:
            await update.message.reply_text("❌ عدد نامعتبر.")
            return
        hour = max(1, min(day, 10))
        set_limit(target, "custom", {"hour": hour, "day": day,
                                     "mb_day": mb, "cooldown": cd})
        await update.message.reply_text(
            f"✅ محدودیت سفارشی برای {target}: روزانه {day} · "
            f"{mb}MB · cooldown {cd}s · ساعتی {hour}")
        return
    if what not in LIMIT_PRESETS:
        await update.message.reply_text(
            "پریست‌ها: " + " · ".join(LIMIT_PRESETS) + " · custom")
        return
    set_limit(target, what)
    await update.message.reply_text(
        f"✅ محدودیت {target}: {PRESET_LABELS.get(what, what)}")


async def cmd_resetusage(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/resetusage <uid|all> — zero the counters (the policy stays)."""
    if not is_owner(update):
        await update.message.reply_text("🔒 فقط مدیر.")
        return
    arg = (ctx.args[0] if ctx.args else "").strip().lower()
    if not arg:
        await update.message.reply_text("مثال: /resetusage 123456789 یا /resetusage all")
        return
    with USAGE_LOCK:
        if arg == "all":
            USAGE["users"].clear()
            _ATTEMPTS.clear()
            msg = "✅ آمار همهٔ کاربران صفر شد."
        else:
            target = parse_user_id(arg)
            if target is None:
                await update.message.reply_text("❌ شناسهٔ نامعتبر.")
                return
            USAGE["users"].pop(_ukey(target), None)
            _ATTEMPTS.pop(_ukey(target), None)
            msg = f"✅ آمار {target} صفر شد."
        try:
            _save_state(USAGE_FILE, USAGE)
        except Exception as e:
            log.warning("usage.json reset failed: %s", e)
    await update.message.reply_text(msg)


async def cmd_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await update.message.reply_text("🔒 فقط مدیر می‌تونه کاربر اضافه کنه.")
        return
    target = None
    name = ""
    if ctx.args:
        target = parse_user_id(ctx.args[0])
        if target is None:
            await update.message.reply_text(
                "❌ شناسهٔ عددی نامعتبره. مثال: /add 123456789")
            return
        name = " ".join(ctx.args[1:])
    else:
        rep = update.message.reply_to_message
        if rep is not None and rep.from_user is not None and not rep.from_user.is_bot:
            target, name = rep.from_user.id, rep.from_user.full_name
    if target is None:
        AWAIT_ADD[update.effective_user.id] = "add"
        await update.message.reply_text(
            "✏️ شناسهٔ عددی کاربر رو بفرست (خودش با /whoami می‌گیره).\n"
            "برای لغو /cancel بزن.")
        return
    await _finish_add(update, target, name)


async def cmd_del(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        await update.message.reply_text("🔒 فقط مدیر می‌تونه کاربر حذف کنه.")
        return
    target = parse_user_id(ctx.args[0]) if ctx.args else None
    if target is None:
        AWAIT_ADD[update.effective_user.id] = "del"
        await update.message.reply_text(
            "✏️ شناسهٔ عددی کاربری که می‌خوای حذف کنی رو بفرست.\n"
            "برای لغو /cancel بزن.")
        return
    await _finish_del(update, target)


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if AWAIT_ADD.pop(update.effective_user.id, None):
        await update.message.reply_text("❎ لغو شد.")
    else:
        await update.message.reply_text("چیزی در انتظار نبود.")


async def on_await_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Consume the id the panel is waiting for (its own handler group)."""
    uid = update.effective_user.id
    action = AWAIT_ADD.get(uid)
    if not action:
        return
    text = update.message.text or ""
    target = parse_user_id(text)
    if target is None:
        # A pasted link is a download request, not an id: drop the panel state
        # and let it fall through to the normal link handler.
        if extract_url(text):
            AWAIT_ADD.pop(uid, None)
            await update.message.reply_text(
                "❎ حالت افزودن لغو شد — لینک دریافت شد.")
            return
        await update.message.reply_text(
            "❌ فقط شناسهٔ عددی بفرست — مثال: 123456789\nبرای لغو /cancel بزن.")
        return
    AWAIT_ADD.pop(uid, None)
    if action == "add":
        await _finish_add(update, target)
    else:
        await _finish_del(update, target)


async def on_panel_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Inline-button callbacks of the /panel message (admin only)."""
    q = update.callback_query
    if not is_owner(update):
        await q.answer("🔒 فقط مدیر.", show_alert=True)
        return
    parts = (q.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "add":
        AWAIT_ADD[q.from_user.id] = "add"
        await q.answer()
        await q.message.reply_text(
            "✏️ شناسهٔ عددی کاربر رو بفرست (خودش با /whoami می‌گیره).\n"
            "برای لغو /cancel بزن.")
        return

    if action == "del":
        target = parse_user_id(parts[2]) if len(parts) > 2 else None
        if target is None:
            AWAIT_ADD[q.from_user.id] = "del"
            await q.answer()
            await q.message.reply_text(
                "✏️ شناسهٔ عددی کاربری که می‌خوای حذف کنی رو بفرست.\n"
                "برای لغو /cancel بزن.")
            return
        await q.answer()
        await _finish_del(update, target)
        return

    if action == "users":
        await q.answer()
        await q.message.reply_text(panel_text())
        return

    if action == "refresh":
        EXTRA_USERS.clear()
        EXTRA_USERS.update(_load_extra_users())
        await q.answer("users.json بازخوانی شد ✅", show_alert=True)
        try:
            await q.message.edit_text(panel_text(), reply_markup=panel_kb())
        except TelegramError:
            await q.message.reply_text(panel_text(), reply_markup=panel_kb())
        return

    if action == "status":
        await q.answer()
        await q.message.reply_text(status_text())
        return

    if action == "panel":
        await q.answer()
        try:
            await q.message.edit_text(panel_text(), reply_markup=panel_kb())
        except TelegramError:
            await q.message.reply_text(panel_text(), reply_markup=panel_kb())
        return

    if action == "stats":
        await q.answer()
        await q.message.reply_text(usage_summary_text())
        return

    if action == "disk":
        await q.answer()
        await q.message.reply_text(disk_report_text())
        return

    if action == "limits":
        await q.answer()
        await q.message.reply_text(
            "⏱ برای هر کاربر یک سطح انتخاب کن:", reply_markup=limits_kb())
        return

    if action == "lim":
        target = parse_user_id(parts[2]) if len(parts) > 2 else None
        if target is None:
            await q.answer("شناسهٔ نامعتبر", show_alert=True)
            return
        await q.answer()
        await q.message.reply_text(usage_detail_text(target),
                                   reply_markup=limit_user_kb(target))
        return

    if action == "ustat":
        target = parse_user_id(parts[2]) if len(parts) > 2 else None
        if target is None:
            await q.answer("شناسهٔ نامعتبر", show_alert=True)
            return
        await q.answer()
        await q.message.reply_text(usage_detail_text(target),
                                   reply_markup=limit_user_kb(target))
        return

    if action == "set":
        target = parse_user_id(parts[2]) if len(parts) > 2 else None
        preset = parts[3] if len(parts) > 3 else ""
        if target is None or preset not in LIMIT_PRESETS:
            await q.answer("درخواست نامعتبر", show_alert=True)
            return
        if target == ALLOWED_USER_ID and not LIMIT_ADMIN:
            await q.answer("👑 مدیر اصلی معاف است", show_alert=True)
            return
        set_limit(target, preset)
        await q.answer(f"ثبت شد: {PRESET_LABELS.get(preset, preset)}")
        try:
            await q.message.edit_text(usage_detail_text(target),
                                      reply_markup=limit_user_kb(target))
        except TelegramError:
            pass
        return

    await q.answer()


# ── Guest Mode (Bot API 10.0) ──────────────────────────────────────────
class GuestUpdateFilter(filters.UpdateFilter):
    """Match only guest updates — a mention in a chat the bot is not in."""

    def filter(self, update: Update) -> bool:
        return update.guest_message is not None


def _purge_guest_tokens(now: float) -> None:
    for tok, rec in list(GUEST_TOKENS.items()):
        if now - rec["ts"] > GUEST_TOKEN_TTL:
            GUEST_TOKENS.pop(tok, None)
    while len(GUEST_TOKENS) > GUEST_MAX_TOKENS:
        GUEST_TOKENS.pop(next(iter(GUEST_TOKENS)))


def new_guest_token(url: str, note: str, uid: int) -> str:
    now = time.time()
    _purge_guest_tokens(now)
    tok = GUEST_TOKEN_PREFIX + secrets.token_urlsafe(9)
    GUEST_TOKENS[tok] = {"url": url, "note": note, "uid": uid, "ts": now}
    return tok


def redeem_guest_token(token: str, uid: int) -> dict | None:
    rec = GUEST_TOKENS.get(token)
    if not rec:
        return None
    if time.time() - rec["ts"] > GUEST_TOKEN_TTL:
        GUEST_TOKENS.pop(token, None)   # expired
        return None
    if rec["uid"] != uid:
        return None                      # not yours — don't burn it
    GUEST_TOKENS.pop(token, None)        # single use
    return rec


def cache_key(url: str) -> str:
    """Normalise a URL for the file cache (X links, trailing fragments)."""
    m = X_URL_RE.search(url or "")
    if m:
        return f"x:{m.group(1)}"
    return (url or "").split("#", 1)[0]


def remember_file(url: str, sent) -> None:
    """Cache a delivered file_id so a later guest mention can re-send it."""
    if not url or sent is None:
        return
    kind = fid = None
    if getattr(sent, "video", None):
        kind, fid = "video", sent.video.file_id
    elif getattr(sent, "photo", None):
        kind, fid = "photo", sent.photo[-1].file_id
    elif getattr(sent, "audio", None):
        kind, fid = "audio", sent.audio.file_id
    elif getattr(sent, "document", None):
        kind, fid = "document", sent.document.file_id
    if not kind:
        return
    while len(FILE_CACHE) >= 200:
        FILE_CACHE.pop(next(iter(FILE_CACHE)))
    FILE_CACHE[cache_key(url)] = {
        "kind": kind, "file_id": fid,
        "caption": sanitize_caption(getattr(sent, "caption", None)),
    }


def cached_guest_result(url: str, result_id: str):
    """InlineQueryResult re-sending an already delivered file (by file_id)."""
    rec = FILE_CACHE.get(cache_key(url))
    if not rec:
        return None
    cap = rec.get("caption") or None
    title = (rec.get("caption") or "XD Downloader")[:60]
    if rec["kind"] == "video":
        return InlineQueryResultCachedVideo(
            id=result_id, video_file_id=rec["file_id"], title=title, caption=cap)
    if rec["kind"] == "photo":
        return InlineQueryResultCachedPhoto(
            id=result_id, photo_file_id=rec["file_id"], caption=cap)
    if rec["kind"] == "audio":
        return InlineQueryResultCachedAudio(
            id=result_id, audio_file_id=rec["file_id"], caption=cap)
    return InlineQueryResultCachedDocument(
        id=result_id, document_file_id=rec["file_id"], title=title, caption=cap)


def guest_source(msg) -> tuple[str | None, str]:
    """URL + raw text from the mention's own message; if it has no link of
    its own, fall back to the message being replied to (mention while
    replying to a link post = process that link)."""
    raw = msg.text or msg.caption or ""
    links = _links_in_message(msg)
    if links:
        return links[0], raw
    rep = getattr(msg, "reply_to_message", None)
    if rep is not None:
        rlinks = _links_in_message(rep)
        if rlinks:
            return rlinks[0], raw
    return None, raw


async def _guest_reply(ctx, msg, text: str):
    await ctx.bot.answer_guest_query(
        msg.guest_query_id,
        InlineQueryResultArticle(
            id="g" + secrets.token_hex(4),
            title="XD Downloader",
            description="دریافت فایل در پیوی ربات",
            input_message_content=InputTextMessageContent(text),
        ),
    )


# ── Guest media delivery (background) ──────────────────────────────────
def _spawn(coro) -> None:
    """Run a guest delivery in the background without blocking the handler."""
    task = asyncio.create_task(coro)
    _GUEST_TASKS.add(task)
    task.add_done_callback(_GUEST_TASKS.discard)


def _as_err(err: str) -> str:
    """Prefix '❌' exactly once (run_ytdlp already returns an '❌ خطا…' block)."""
    e = (err or "").strip() or "خطای نامشخص"
    return e if e.startswith("❌") else f"❌ {e}"


def _err_pre(detail: str, limit: int = 300) -> str:
    """HTML-safe <pre> block with the redacted error detail, or ''."""
    d = redact_text((detail or "").strip().replace("\n", " "))[:limit]
    return ("\n<pre>" + html.escape(d, quote=False) + "</pre>") if d else ""


async def _guest_edit(ctx, inline_message_id: str | None, text: str,
                      reply_markup=None) -> None:
    """Best-effort edit of the guest reply — an inline message we can still
    write to even though the bot is not a member of that chat."""
    if not inline_message_id:
        return
    try:
        await ctx.bot.edit_message_text(
            text[:4000], inline_message_id=inline_message_id,
            parse_mode="HTML", reply_markup=reply_markup)
    except TelegramError as exc:
        log.info("guest reply edit skipped: %s", exc)


# Format selectors tried in order by _resolve_stream_url: the plain "best"
# first, then progressively smaller renditions, so a 90MB Short simply gets
# delivered at a lower quality instead of being refused.
# Format selectors tried in order by _resolve_stream_url: plain "best" first
# (what the bot always asked for), then compound ladders whose own fallback
# chain picks the largest rendition still under Telegram's cap — one yt-dlp
# extraction per step, so this stays fast.
GUEST_STREAM_STEPS = [
    ("b[vcodec^=avc1]/b/bestvideo", "Best"),
    ("b[filesize<=47000000][vcodec^=avc1]/b[height<=720][vcodec^=avc1]"
     "/b[filesize<=47000000]/b[height<=720]/b[height<=480]/b[height<=360]"
     "/b[height<=240]/b[height<=144]", "720p"),
    ("b[filesize<=30000000][vcodec^=avc1]/b[height<=480][vcodec^=avc1]"
     "/b[filesize<=30000000]/b[height<=480]/b[height<=360]/b[height<=240]"
     "/b[height<=144]", "480p"),
    ("b[filesize<=15000000][vcodec^=avc1]/b[height<=360][vcodec^=avc1]"
     "/b[filesize<=15000000]/b[height<=360]/b[height<=240]/b[height<=144]",
     "360p"),
]

_STREAM_ERRS = {
    "timeout": "پیدا کردن لینک مستقیم بیش از حد طول کشید — دوباره تلاش کن.",
    "process": "این لینک رو نتونستم پردازش کنم — روی دکمه بزن.",
    "scheme":  "لینک مستقیم معتبر نبود — روی دکمه بزن.",
}


def _yt_stream_url(url: str, fmt: str) -> tuple[str | None, str | None, str]:
    """`yt-dlp -g -f FMT` -> (direct URL, error-kind, error detail).

    error-kind is one of _STREAM_ERRS and only set when nothing resolved;
    detail is the redacted last stderr line so the user-facing error says
    WHY it failed.
    """
    cmd = [YTDLP, "--no-playlist", "--no-warnings",
           "--socket-timeout", "30", "-g", "-f", fmt]
    cookies_file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "cookies.txt")
    if os.path.isfile(cookies_file):
        cmd += ["--cookies", cookies_file]
    cmd.append(url)
    try:
        out = _ytdlp_run(cmd, timeout=180)
    except subprocess.TimeoutExpired:
        return None, "timeout", f"yt-dlp timeout after 180s (fmt={fmt})"
    if out.returncode != 0 or not out.stdout.strip():
        tail = (out.stderr or "").strip().splitlines()[-1:] or [""]
        detail = redact_text(tail[0][:300])
        log.warning("yt-dlp stream probe failed for %s (fmt=%s): %s",
                    url, fmt, detail)
        return None, "process", detail or f"yt-dlp exit {out.returncode}"
    link = out.stdout.strip().splitlines()[-1].strip()
    if not link.startswith(("http://", "https://")):
        return None, "scheme", f"not an http URL: {redact_text(link[:120])}"
    return link, None, ""


def _resolve_stream_url(url: str) -> tuple[str | None, int, str | None, str | None]:
    """A direct stream URL, capped to Telegram's 50MB upload limit.

    -> (link, size, error, quality-label). The best rendition of a YouTube
    Short is routinely ~90MB, which Telegram refuses; instead of bouncing that
    back to the user the cap is stepped down until a rendition fits (a HEAD
    request measures each candidate). When even the smallest rendition is over
    the cap the SMALLEST one is returned anyway, so the download path's own
    quality ladder gets its chance before anything is refused. An HLS manifest
    has no measurable size and cannot be played by Telegram over a URL, so it
    is only used when no plain mp4 could be resolved.
    """
    small, small_size, small_q = None, 0, None
    manifest = None
    err = None
    err_detail = ""
    for fmt, quality in GUEST_STREAM_STEPS:
        link, kind, detail = _yt_stream_url(url, fmt)
        if not link:
            err = err or kind
            err_detail = detail or err_detail
            if manifest:
                break          # a fallback is already in hand — stop probing
            continue
        if "m3u8" in link or "manifest" in link:
            # An HLS manifest has no measurable size and cannot be played by
            # Telegram over a URL. For an IP-locked host (YouTube) the download
            # path takes over and applies the cap on the real file, so probing
            # further would only waste ~15s per attempt; otherwise give the
            # next capped selector one chance to produce a plain mp4.
            if manifest or _url_is_ip_locked(link):
                manifest = manifest or link
                break
            manifest = link
            continue
        size = _url_content_length(link)
        if size is None or size <= TG_FILE_LIMIT:
            return link, size or 0, None, quality
        if small is None or size < small_size:
            small, small_size, small_q = link, size, quality
        log.info("stream is %dMB (> %dMB cap) — retrying at a lower quality",
                 size // (1024 * 1024), TG_FILE_LIMIT // (1024 * 1024))
    if manifest and small is None:
        return manifest, 0, None, "Best"
    if small:
        # Hand it downstream: the download ladder re-fetches at lower quality
        # instead of the reply failing outright.
        log.info("no rendition under the cap — passing the smallest (%dMB) "
                 "to the download ladder", small_size // (1024 * 1024))
        return small, small_size, None, small_q
    msg = _STREAM_ERRS.get(err or "process", _STREAM_ERRS["process"])
    if err_detail:
        msg += "\n<pre>" + html.escape(err_detail, quote=False) + "</pre>"
    return None, 0, msg, None


def _url_content_length(url: str) -> int | None:
    """Best-effort Content-Length of a remote stream (HEAD). None = unknown."""
    try:
        req = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.headers.get("Content-Length")
            return int(raw) if raw and raw.isdigit() else None
    except Exception:
        return None


def _guest_fetch(url: str, note: str) -> dict:
    """Blocking resolution of a PUBLIC stream URL (runs in a worker thread).

    Nothing is downloaded to disk and nothing is uploaded to a chat: the
    result carries a direct HTTP URL that Telegram itself fetches when the
    guest reply is upgraded with editMessageMedia.

      * X photos  -> the first pbs.twimg.com photo URL
      * X video   -> a video.twimg.com variant (size-fit under 50 MB)
      * other     -> a single progressive stream from `yt-dlp -g`

    Returns {"kind": "video"|"photo"|"text", "url", "width", "height",
    "duration", "caption"} or {"error": ...}.
    """
    own = user_note(note)
    xm = X_URL_RE.search(url or "")
    if xm:
        tid = xm.group(1)
        # Merge the tweet's own media with the author's continuation chain so a
        # slide post is announced with its FULL slide count, not just slide 1.
        items = x_media_items(tid)
        seen = {i["url"] for i in items}
        for it in x_thread_media_items(tid):
            if it["url"] not in seen:
                seen.add(it["url"])
                items.append(it)
        photos = [i for i in items if i["type"] == "photo"]
        videos = [i for i in items if i["type"] == "video"]
        if photos:
            cap = own or sanitize_caption(x_tweet_caption(tid))
            selfrep = x_self_reply_continuation(tid)
            if selfrep:
                cap = "\n\n".join(([cap] + selfrep) if cap else selfrep)
            work = {"kind": "photo", "url": photos[0]["url"],
                    "source_url": url, "direct": True,
                    "caption": _link_safe_truncate(cap)}
            qstate, qquote = _quote_state(
                ((fetch_x_tweet(tid) or {}).get("tweet") or {}))
            work["qstate"] = qstate
            if qstate == "ok":
                work["quote"] = qquote
                qitems = _x_items_from_tweet(qquote) if qquote else []
                qextra: list[dict] = []
                qid_q = str((qquote or {}).get("id") or "").strip()
                if re.fullmatch(r"\d+", qid_q):
                    seen_q = {i["url"] for i in qitems}
                    for it in x_thread_media_items(qid_q):
                        if it["url"] not in seen_q:
                            seen_q.add(it["url"])
                            qextra.append(it)
                if any(i["type"] == "photo" for i in qitems + qextra):
                    # Main post has photos AND the quote has photos too: the
                    # quote always rides as our rendered screenshot card,
                    # merged with the main images (never its raw slides).
                    work["quote_card"] = True
                    if qextra:
                        work["quote_extra_items"] = qextra
            elif qstate == "unavailable":
                work["quote_unavailable"] = True
            # Always carry the slide list: a single-photo post with a quote
            # still needs the mosaic path so the quote image rides along as
            # an extra cell.
            work["items"] = items
            return work
        variant = _pick_x_video_variant(x_video_variants(tid))
        if variant:
            cap = own or sanitize_caption(x_tweet_caption(tid))
            selfrep = x_self_reply_continuation(tid)
            if selfrep:
                cap = "\n\n".join(([cap] + selfrep) if cap else selfrep)
            work = {"kind": "video", "url": variant["url"],
                    "source_url": url, "direct": True,
                    "width": variant.get("width") or 0,
                    "height": variant.get("height") or 0,
                    "duration": variant.get("duration") or 0,
                    "caption": _link_safe_truncate(cap)}
            qstate, qquote = _quote_state(
                ((fetch_x_tweet(tid) or {}).get("tweet") or {}))
            work["qstate"] = qstate
            if qstate == "ok":
                work["quote"] = qquote
            elif qstate == "unavailable":
                work["quote_unavailable"] = True
            return work
        if videos:
            return {"error": "ویدیویی برای این پست پیدا نکردم (خصوصی/حذف‌شده یا API در دسترس نیست)."}
        # Main post has no media of its own — but the QUOTE might. Send the
        # quote's media with the quote caption, then a "--" line, then the
        # main post text.
        qstate, qquote = _quote_state(
            ((fetch_x_tweet(tid) or {}).get("tweet") or {}))
        if qstate == "ok" and qquote:
            qitems = _quote_media_items(qquote)
            qphotos = [i for i in qitems if i["type"] == "photo"]
            qvariant = _pick_x_video_variant(
                _x_video_variants_from_media(qquote.get("media") or {}))
            if qphotos or qvariant:
                qcap = sanitize_caption(qquote.get("text") or "")
                main_cap = own or sanitize_caption(x_tweet_caption(tid))
                qa = qquote.get("author") or {}
                qauthor = (f"@{qa['screen_name']}" if qa.get("screen_name")
                           else str(qa.get("name") or ""))
                cap = _quote_main_caption(qcap, main_cap, qauthor)
                if qphotos:
                    return {"kind": "photo", "url": qphotos[0]["url"],
                            "source_url": url, "direct": True,
                            "caption": _link_safe_truncate(cap),
                            "items": qitems, "quote_shown": True}
                if qvariant:
                    return {"kind": "video", "url": qvariant["url"],
                            "source_url": url, "direct": True,
                            "width": qvariant.get("width") or 0,
                            "height": qvariant.get("height") or 0,
                            "duration": qvariant.get("duration") or 0,
                            "caption": _link_safe_truncate(cap),
                            "quote_shown": True}
            # Quote has no media at all → our own rendered card image (X's
            # OG card garbles Persian), with the MAIN post caption underneath.
            qid = str(qquote.get("id") or "").strip()
            if re.fullmatch(r"\d+", qid):
                main_cap = own or sanitize_caption(x_tweet_caption(tid))
                qcap = sanitize_caption(qquote.get("text") or "")
                card_url = None
                try:
                    card_path = os.path.join(
                        DOWNLOAD_DIR, "qcard_" + qid + ".png")
                    if render_quote_card(qquote, card_path):
                        pub_url, pub_name = publish_public_file(card_path)
                        if pub_url:
                            schedule_public_cleanup(pub_name)
                            card_url = pub_url
                except Exception as exc:  # noqa: BLE001
                    log.info("local quote card failed: %s", exc)
                if not card_url:
                    card_url = f"https://jf.x.com/images/post/{qid}.png"
                return {"kind": "photo",
                        "url": card_url,
                        "source_url": url, "direct": True,
                        "caption": _link_safe_truncate(main_cap or qcap),
                        "quote_shown": True}
        # text-only post: the "media" is the post text itself
        thread = x_thread_texts(tid)
        body = ("\n\n".join(thread) if thread
                else (own or sanitize_caption(x_tweet_caption(tid))))
        if not body:
            return {"error": "این پست ویدیو یا عکسی نداره (خصوصی/حذف‌شده یا API در دسترس نیست)."}
        return {"kind": "text", "caption": _link_safe_truncate(body, 4000)}

    # YouTube community post: every image travels with the result so the
    # reply can announce the slide count (the full set is fetched on the
    # deep-link path in the private chat).
    ytp = YT_POST_RE.search(url or "")
    if ytp:
        images, body, author = fetch_yt_post(ytp.group(1))
        if images:
            return {"kind": "photo", "url": images[0]["url"],
                    "source_url": url, "direct": True, "headers": {},
                    "items": images,
                    "caption": _link_safe_truncate(own or body)}
        return {"error": "عکسی در این پست پیدا نکردم — روی دکمه بزن."}

    # Instagram /p/ post: every slide travels with the result so the reply can
    # announce the slide count; the first one is what gets shown inline (an
    # answerGuestQuery reply can hold exactly one media item).
    igp = IG_POST_RE.search(url or "")
    if igp:
        items, body, author = fetch_ig_items(url)
        if items:
            first = items[0]
            work = {"kind": first["type"], "url": first["url"],
                    "source_url": url,
                    "direct": True, "headers": first.get("headers") or {},
                    "items": items,
                    "caption": _link_safe_truncate(own or body)}
            if first["type"] == "video":
                work.update({"width": 0, "height": 0, "duration": 0})
            return work
        return {"error": "رسانه‌ای در این پست پیدا نکردم — روی دکمه بزن."}

    # Resolve ONE progressive (video+audio in a single file) stream URL that
    # fits Telegram's upload cap — see _resolve_stream_url.
    link, size, err, quality = _resolve_stream_url(url)
    if err:
        return {"error": err}
    return {"kind": "video", "url": link, "source_url": url,
            "quality": quality,
            "width": 0, "height": 0,
            "duration": 0, "caption": _link_safe_truncate(own)}


def _url_is_ip_locked(url: str) -> bool:
    """True for YouTube's signed googlevideo URLs (bound to the host's IP)."""
    try:
        host = urllib.parse.urlsplit(url or "").hostname or ""
    except Exception:
        return False
    return host.endswith("googlevideo.com")


def publish_public_file(path: str) -> tuple[str | None, str | None]:
    """Copy a downloaded file under the public web root; return (url, name)."""
    try:
        os.makedirs(PUBLIC_MEDIA_DIR, exist_ok=True)
        ext = (os.path.splitext(path)[1] or ".mp4").lower()
        name = secrets.token_hex(16) + ext
        dest = os.path.join(PUBLIC_MEDIA_DIR, name)
        shutil.copyfile(path, dest)
        try:
            os.chmod(dest, 0o644)
        except Exception:
            pass
        return f"{PUBLIC_BASE}/xdmedia/{name}", name
    except Exception:
        log.exception("public publish failed")
        return None, None


def schedule_public_cleanup(name: str | None, delay: int | None = None) -> None:
    """Delete a published file after `delay` seconds (daemon thread)."""
    if not name:
        return
    dest = os.path.join(PUBLIC_MEDIA_DIR, name)
    wait = PUBLIC_URL_TTL if delay is None else delay

    def _rm():
        time.sleep(wait)
        try:
            os.remove(dest)
        except Exception:
            pass

    threading.Thread(target=_rm, daemon=True).start()


async def _guest_mosaic_deliver(ctx, inline_message_id: str | None, work: dict,
                                reply_markup=None) -> bool:
    """Replace the guest reply with ONE grid image holding every slide.

    Telegram allows exactly one message per guest query and a guest chat id is
    not addressable, so a real album is impossible here. The slides are stacked
    into a single still grid instead — no GIF, no video, nothing animated —
    and the deep-link button stays attached so the actual album can still be
    fetched in the private chat.
    """
    if not inline_message_id:
        return False
    items = (work.get("items") or [])[:MOSAIC_MAX_SLIDES]
    cap = work.get("caption") or None
    tmpdir = tempfile.mkdtemp(prefix="xd_mosaic_")
    pub_name = None
    try:
        stills = await asyncio.to_thread(_mosaic_stills, items, tmpdir)
        if work.get("qstate") == "ok" and work.get("quote"):
            qcard = os.path.join(tmpdir, "quote.jpg")
            okq = False
            if work.get("quote_card"):
                # Photos in BOTH main post and quote: the quote is always
                # our own screenshot-style rendered card, never its raw
                # slides, and it merges into the main images' mosaic.
                qcard = os.path.join(tmpdir, "quote.png")
                okq = await asyncio.to_thread(render_quote_card,
                                              work["quote"], qcard)
                if not okq:
                    qcard = os.path.join(tmpdir, "quote.jpg")
            if not okq:
                okq = await asyncio.to_thread(fetch_quote_card,
                                              work["quote"], qcard)
            if okq:
                stills.append(qcard)
                log.info("mosaic: quote card added as a cell")
            extra = work.get("quote_extra_items") or []
            if extra:
                stills.extend(await asyncio.to_thread(
                    _mosaic_stills, extra, tmpdir, "q"))
                log.info("mosaic: %d quote thread slide(s) added", len(extra))
        if len(stills) < 2:
            log.info("mosaic: only %d usable slide(s)", len(stills))
            return False
        out = os.path.join(tmpdir, "mosaic.jpg")
        if not await asyncio.to_thread(_compose_mosaic, stills, out):
            return False
        pub_url, pub_name = await asyncio.to_thread(publish_public_file, out)
        if not pub_url:
            log.info("mosaic: could not publish the grid image")
            return False
        media = InputMediaPhoto(
            media=pub_url,
            caption=_caption_html(_link_safe_truncate(cap, 1024)),
            parse_mode="HTML", show_caption_above_media=True)
        await ctx.bot.edit_message_media(
            media, inline_message_id=inline_message_id,
            reply_markup=reply_markup)
        log.info("guest reply upgraded to a %d-slide mosaic", len(stills))
        return True
    except Exception as exc:  # noqa: BLE001 - fall back to slide 1
        log.info("mosaic delivery failed: %s", exc)
        return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        if pub_name:
            schedule_public_cleanup(pub_name)


def _mosaic_stills(items: list[dict], tmpdir: str,
                   prefix: str = "") -> list[str]:
    """Download every slide and reduce it to a plain JPEG still."""
    stills = []
    for i, it in enumerate(items):
        url = it.get("url") or ""
        if not url:
            continue
        headers = {"User-Agent": BROWSER_UA}
        headers.update(it.get("headers") or {})
        video = it.get("type") == "video"
        src = os.path.join(tmpdir, f"{prefix}{i:02d}"
                           + (".mp4" if video else ".bin"))
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as r, \
                    open(src, "wb") as fh:
                shutil.copyfileobj(r, fh)
        except Exception as exc:  # noqa: BLE001 - one dead slide is fine
            log.info("mosaic slide %d download failed: %s", i, exc)
            continue
        # A still frame of a video slide — a plain JPEG, never a GIF.
        if video:
            still = os.path.join(tmpdir, f"{prefix}{i:02d}_still.jpg")
            try:
                r = subprocess.run(
                    [FFMPEG, "-y", "-loglevel", "error",
                     "-filter_threads", "1",
                     "-i", src, "-threads", "1",
                     "-frames:v", "1", "-q:v", "3", still],
                    capture_output=True, timeout=60)
            except Exception as exc:  # noqa: BLE001
                log.info("mosaic frame extract failed: %s", exc)
                continue
            if r.returncode == 0 and os.path.isfile(still):
                stills.append(still)
            continue
        if _sniff_kind(src) != "photo":
            # webp / anything else: re-encode to jpeg
            still = os.path.join(tmpdir, f"{prefix}{i:02d}_c.jpg")
            try:
                r = subprocess.run(
                    [FFMPEG, "-y", "-loglevel", "error",
                     "-filter_threads", "1",
                     "-i", src, "-threads", "1", "-q:v", "3", still],
                    capture_output=True, timeout=60)
            except Exception as exc:  # noqa: BLE001
                log.info("mosaic convert failed: %s", exc)
                continue
            if r.returncode == 0 and os.path.isfile(still):
                stills.append(still)
            continue
        stills.append(src)
    return stills


def _compose_mosaic(stills: list[str], out: str) -> bool:
    """Tile the stills into one grid JPEG (empty cells are filled black)."""
    n = len(stills)
    if n < 2:
        return False
    cols = int(n ** 0.5)
    while cols * cols < n:
        cols += 1
    rows = (n + cols - 1) // cols
    cell = 512 if n <= 9 else (384 if n <= 16 else 320)
    blank = os.path.join(os.path.dirname(out), "_cell.jpg")
    # -filter_threads/-threads 1: this host refuses to spawn ffmpeg worker
    # threads (encoder init fails with EAGAIN), which silently produced no
    # output file at all.
    try:
        subprocess.run(
            [FFMPEG, "-y", "-loglevel", "error",
             "-filter_threads", "1",
             "-f", "lavfi",
             "-i", f"color=c=0x111418:s={cell}x{cell}",
             "-threads", "1", "-frames:v", "1", "-q:v", "3", blank],
            capture_output=True, timeout=60)
    except Exception as exc:  # noqa: BLE001
        log.info("mosaic blank cell failed: %s", exc)
        return False
    if not os.path.isfile(blank):
        return False
    inputs = list(stills) + [blank] * (cols * rows - n)
    args = [FFMPEG, "-y", "-loglevel", "error", "-filter_threads", "1",
            "-filter_complex_threads", "1"]
    for p in inputs:
        args += ["-i", p]
    steps, chain = [], []
    for i in range(len(inputs)):
        steps.append(
            f"[{i}:v]scale={cell}:{cell}:force_original_aspect_ratio=decrease,"
            f"pad={cell}:{cell}:(ow-iw)/2:(oh-ih)/2:color=0x111418,setsar=1[v{i}]")
        chain.append(f"[v{i}]")
    fc = ";".join(steps)
    fc += f";{''.join(chain)}concat=n={len(inputs)}:v=1:a=0[c]"
    fc += f";[c]tile={cols}x{rows}:padding=4:color=0x111418[out]"
    try:
        r = subprocess.run(
            args + ["-filter_complex", fc, "-map", "[out]",
                    # -threads must sit here (output side): as an input option
                    # it does nothing and the mjpeg encoder then fails to
                    # spawn worker threads on this host.
                    "-threads", "1",
                    "-frames:v", "1", "-q:v", "3", out],
            capture_output=True, timeout=180)
    except Exception as exc:  # noqa: BLE001
        log.info("mosaic compose failed: %s", exc)
        return False
    if r.returncode != 0 or not os.path.isfile(out):
        log.info("mosaic compose rc=%s err=%s", r.returncode,
                 (r.stderr or b"")[:300])
        return False
    return True


async def _guest_upgrade(ctx, inline_message_id: str | None, work: dict,
                         reply_markup=None) -> None:
    """Turn the placeholder guest reply into the real media.

    Media whose public URL Telegram can fetch (e.g. X photos) is set directly
    with editMessageMedia. YouTube's signed googlevideo URLs are IP-locked to
    this host, so Telegram's servers can never fetch them — those go straight
    to the public-URL bridge (download, publish, edit by URL).
    """
    if not inline_message_id:
        return
    kind = work.get("kind")
    cap = work.get("caption") or None
    url = work.get("url", "")
    # A single guest reply can hold one media item only, so the quote travels
    # right here as a text note (author + quote text) — never as a pointer to
    # the private chat.
    qstate = work.get("qstate")
    if qstate == "ok":
        cap = _quote_append(cap, _quote_text_note(work.get("quote")))
    elif qstate == "unavailable":
        cap = _quote_append(cap, _quote_text_note(None))
    if cap:
        cap = _link_safe_truncate(cap, 1024)
    if cap != (work.get("caption") or None):
        work = {**work, "caption": cap}

    # IP-locked stream (YouTube): skip the doomed URL attempt and go straight
    # to download + public bridge.
    if _url_is_ip_locked(url):
        await _guest_disk_deliver(ctx, inline_message_id, work, reply_markup)
        return

    cap = _caption_html(cap)
    if kind == "video":
        media = InputMediaVideo(
            media=url, caption=cap, parse_mode="HTML",
            show_caption_above_media=True,
            width=_media_int(work.get("width")),
            height=_media_int(work.get("height")),
            duration=_media_int(work.get("duration")),
            supports_streaming=True)
    elif kind == "photo":
        media = InputMediaPhoto(media=url, caption=cap, parse_mode="HTML",
                                show_caption_above_media=True)
    else:
        return
    try:
        await ctx.bot.edit_message_media(
            media, inline_message_id=inline_message_id,
            reply_markup=reply_markup)
        log.info("guest reply upgraded in place (%s, by URL)", kind)
    except TelegramError as exc:
        log.info("guest inline URL upgrade failed: %s — trying public bridge", exc)
        await _guest_disk_deliver(ctx, inline_message_id, work, reply_markup)


async def _guest_disk_deliver(ctx, inline_message_id: str | None, work: dict,
                              reply_markup=None) -> None:
    """Download to disk, publish under the public web root, edit inline.

    Mirrors the PV download (yt-dlp to DOWNLOAD_DIR) but never uploads to a
    chat: the file is copied into public_html/xdmedia with a random name and
    the inline guest reply is edited to that public URL. Telegram fetches it
    from this host (not IP-locked), so the video/photo plays right in the
    guest chat. The published file is deleted after PUBLIC_URL_TTL seconds.
    """
    if not inline_message_id:
        return
    kind = work.get("kind")
    cap = work.get("caption") or None
    source = work.get("source_url") or work.get("url", "")
    # Quality the URL resolver already fitted under the 50MB cap — start the
    # real download there instead of the (possibly oversized) default.
    start_q = work.get("quality") or GUEST_QUALITY
    if start_q not in QUALITIES:
        start_q = GUEST_QUALITY
    path = None
    pub_name = None

    try:
        # Download to disk (same path as PV downloads).
        resolved_direct = bool(work.get("url")) and (
            work.get("direct") or _url_is_ip_locked(work.get("url")))
        if resolved_direct and work.get("url"):
            # Instagram slides expose a direct CDN URL; yt-dlp can't fetch
            # image-only posts, so pull the exact slide instead.
            headers = {"User-Agent": BROWSER_UA}
            headers.update(work.get("headers") or {})
            if kind == "video":
                ext = ".mp4"
            elif (work.get("url") or "").split("?", 1)[0].lower().endswith(".png"):
                ext = ".png"
            else:
                ext = ".jpg"
            dest = os.path.join(
                DOWNLOAD_DIR,
                "guest_" + secrets.token_hex(8) + ext)
            try:
                req = urllib.request.Request(work["url"], headers=headers)
                with urllib.request.urlopen(req, timeout=180) as r, open(dest, "wb") as fh:
                    shutil.copyfileobj(r, fh)
                path = dest
            except Exception:
                if X_URL_RE.search(source or ""):
                    await _guest_edit(
                        ctx, inline_message_id,
                        "❌ نتونستم ویدیوی این پست X رو همین‌جا نمایش بدم — "
                        "روی دکمهٔ «📥 دریافت در پیوی» بزن.",
                        reply_markup=_guest_err_kb(
                            reply_markup, work.get("_uid"),
                            work.get("_url") or source, work.get("_note", "")))
                    return
                path, err, _post_caption = await asyncio.to_thread(
                    run_ytdlp, source, start_q, False)
                if err:
                    await _guest_edit(
                        ctx, inline_message_id, _as_err(err),
                        reply_markup=_guest_err_kb(
                            reply_markup, work.get("_uid"),
                            work.get("_url") or source, work.get("_note", "")))
                    return
        elif X_URL_RE.search(source or ""):
            # X/Twitter never goes through yt-dlp (datacenter IP → 403 /
            # "No video could be found"): its CDN URL is fetched directly
            # above, so reaching here means that URL was missing/broken.
            await _guest_edit(
                ctx, inline_message_id,
                "❌ نتونستم ویدیوی این پست X رو همین‌جا نمایش بدم — "
                "روی دکمهٔ «📥 دریافت در پیوی» بزن.",
                reply_markup=_guest_err_kb(
                    reply_markup, work.get("_uid"),
                    work.get("_url") or source, work.get("_note", "")))
            return
        else:
            path, err, _post_caption = await asyncio.to_thread(
                run_ytdlp, source, start_q, False)
            if err:
                await _guest_edit(
                    ctx, inline_message_id, _as_err(err),
                    reply_markup=_guest_err_kb(
                        reply_markup, work.get("_uid"),
                        work.get("_url") or source, work.get("_note", "")))
                return

        size = os.path.getsize(path)
        # Telegram refuses anything over 50MB. Rather than failing, re-download
        # at successively lower qualities until it fits — the oversized file is
        # removed first so yt-dlp does not consider it already downloaded.
        # A `direct` CDN URL has no lower rendition to ask for, so it keeps the
        # plain refusal below.
        for low in ([] if work.get("direct") else quality_ladder(start_q)):
            if size <= TG_FILE_LIMIT:
                break
            log.info("guest file is %dMB (> %dMB cap) — re-downloading at %s",
                     size // (1024 * 1024), TG_FILE_LIMIT // (1024 * 1024), low)
            await _guest_edit(ctx, inline_message_id,
                f"⚠️ فایل {size // (1024 * 1024)}MB — بزرگ‌تر از سقف تلگرام؛ "
                f"در حال دریافت با کیفیت {low} ...", reply_markup=reply_markup)
            try:
                os.remove(path)
            except OSError:
                pass
            path, err, _post_caption = await asyncio.to_thread(
                run_ytdlp, source, low, False)
            if err or not path:
                await _guest_edit(
                    ctx, inline_message_id, _as_err(err),
                    reply_markup=_guest_err_kb(
                        reply_markup, work.get("_uid"),
                        work.get("_url") or source, work.get("_note", "")))
                return
            size = os.path.getsize(path)
        if size > TG_FILE_LIMIT:
            await _guest_edit(ctx, inline_message_id,
                f"❌ فایل {size // (1024*1024)}MB است — بزرگ‌تر از سقف ۵۰MB تلگرام.",
                reply_markup=_guest_err_kb(
                    reply_markup, work.get("_uid"),
                    work.get("_url") or source, work.get("_note", "")))
            return

        # Publish under the public web root so Telegram can fetch a URL that
        # is NOT IP-locked to this host.
        pub_url, pub_name = await asyncio.to_thread(publish_public_file, path)
        if not pub_url:
            await _guest_edit(ctx, inline_message_id,
                "❌ نتونستم فایل رو برای نمایش آماده کنم — روی دکمهٔ «دریافت در پیوی» بزن.",
                reply_markup=_guest_err_kb(
                    reply_markup, work.get("_uid"),
                    work.get("_url") or source, work.get("_note", "")))
            return

        cap = _caption_html(cap)
        if kind == "video":
            media = InputMediaVideo(
                media=pub_url, caption=cap, parse_mode="HTML",
                show_caption_above_media=True,
                width=_media_int(work.get("width")),
                height=_media_int(work.get("height")),
                duration=_media_int(work.get("duration")),
                supports_streaming=True)
        elif kind == "photo":
            media = InputMediaPhoto(media=pub_url, caption=cap,
                                    parse_mode="HTML",
                                    show_caption_above_media=True)
        elif kind == "audio":
            media = InputMediaAudio(media=pub_url, caption=cap,
                                    parse_mode="HTML")
        else:
            media = InputMediaDocument(media=pub_url, caption=cap,
                                       parse_mode="HTML")

        await ctx.bot.edit_message_media(
            media, inline_message_id=inline_message_id,
            reply_markup=reply_markup)
        log.info("guest reply upgraded via public URL (%s)", kind)

    except TelegramError as exc:
        log.info("guest public delivery failed: %s", exc)
        await _guest_edit(ctx, inline_message_id,
            "❌ نمایش مستقیم اینجا نشد — روی دکمهٔ «دریافت در پیوی» بزن تا دانلود بشه."
            + _err_pre(str(exc)),
            reply_markup=_guest_err_kb(
                reply_markup, work.get("_uid"),
                work.get("_url") or source, work.get("_note", "")))
    except Exception as exc:
        log.exception("guest disk delivery failed for %s", source)
        await _guest_edit(ctx, inline_message_id,
            "❌ نتونستم آماده‌اش کنم — روی دکمه بزن تا توی پیوی امتحان کنی."
            + _err_pre(str(exc)),
            reply_markup=_guest_err_kb(
                reply_markup, work.get("_uid"),
                work.get("_url") or source, work.get("_note", "")))
    finally:
        if path and os.path.isfile(path):
            try:
                os.remove(path)
            except Exception:
                pass
        if pub_name:
            schedule_public_cleanup(pub_name)




async def _guest_deliver(ctx, url: str, note: str,
                         inline_message_id: str | None,
                         reply_markup=None, uid=None) -> None:
    """Background: resolve a public stream URL and upgrade the inline reply.

    This reply is the ONLY place guest content ever appears on its own.
    Nothing is sent to any private chat — not the admin's, not the guest's.
    When no direct URL can be resolved, the deep-link button simply stays on
    the reply.
    """
    key = cache_key(url)
    GUEST_INFLIGHT.add(key)
    note_run_start(uid)
    try:
        await _guest_edit(ctx, inline_message_id,
                          "⏳ دارم آماده‌اش می‌کنم…",
                          reply_markup=reply_markup)
        work = await asyncio.to_thread(_guest_fetch, url, note)
        work.setdefault("_uid", uid)
        work.setdefault("_note", note or "")
        work.setdefault("_url", url)
        work.setdefault("_reply_markup", reply_markup)
        if work.get("error"):
            await _guest_edit(
                ctx, inline_message_id, f"❌ {work['error']}",
                reply_markup=_guest_err_kb(reply_markup, uid, url, note or ""))
            return
        if work["kind"] == "text":
            # Text-only post: show the text right in the guest reply.
            await _guest_edit(ctx, inline_message_id, work["caption"],
                              reply_markup=reply_markup)
            return
        # A carousel / multi-image post. Telegram accepts exactly ONE answer
        # per guest query (a second one is rejected: "query id is invalid")
        # and a guest chat id is not addressable with the normal Bot API, so
        # an album simply cannot be posted there. Every slide is therefore
        # stacked into ONE still grid image in this very message — no GIF, no
        # video, nothing animated — with the deep-link button kept attached so
        # the real album can still be fetched in the private chat.
        items = work.get("items") or []
        kind = work.get("kind")
        if len(items) > 1 or (work.get("qstate") == "ok" and kind == "photo"):
            # Caption is ONLY the main post text (empty when it has none):
            # the slide-count notice would ruin that on the merged
            # main-images + quote-card grid.
            if len(items) > 1 and not work.get("quote_card"):
                notice = (f"📸 {len(items)} اسلاید — تصویر موزاییکی؛ آلبوم کامل "
                          f"با دکمهٔ «📥 دریافت در پیوی» زیر همین پیام ⬇️")
                work["caption"] = _link_safe_truncate(
                    notice + ("\n\n" + work["caption"] if work.get("caption") else ""))
            if await _guest_mosaic_deliver(ctx, inline_message_id, work,
                                           reply_markup):
                return
            log.info("guest mosaic path: %d item(s), unavailable — "
                     "showing slide 1 with quote note", len(items))
        await _guest_upgrade(ctx, inline_message_id, work,
                             reply_markup=reply_markup)
    except Exception as exc:
        log.exception("guest delivery failed for %s", url)
        await _guest_edit(
            ctx, inline_message_id,
            "❌ نتونستم آماده‌اش کنم — روی دکمه بزن تا توی پیوی امتحان کنی."
            + _err_pre(str(exc)),
            reply_markup=_guest_err_kb(reply_markup, uid, url, note or ""))
    finally:
        GUEST_INFLIGHT.discard(key)
        note_run_end(uid)


GUEST_MAX_WAIT = 12.0  # cap on how long a queued mention waits for its turn


async def _guest_wait_turn(user_id: int) -> bool:
    """Take this user's guest-reply slot, waiting briefly instead of dropping.

    Two quick mentions from the same user must BOTH get an answer (previously
    the second was silently swallowed by the per-user cooldown).  Returns
    False only when the queue delay would exceed GUEST_MAX_WAIT (spam guard).
    """
    deadline = time.time() + GUEST_MAX_WAIT
    while True:
        now = time.time()
        wait = GUEST_COOLDOWN - (now - GUEST_LAST.get(user_id, 0.0))
        if wait <= 0:
            GUEST_LAST[user_id] = now
            return True
        if now + wait > deadline:
            return False
        await asyncio.sleep(wait + 0.05)


async def _handle_guest(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.guest_message
    if msg is None or not msg.guest_query_id:
        return
    user = msg.from_user
    # One compact line: the guest chat id it handed us vs. who mentioned,
    # because a guest chat id is NOT addressable with the normal Bot API.
    try:
        c = msg.chat
        log.info("guest chat: id=%s type=%s title=%r | from: id=%s",
                 c.id, c.type, getattr(c, "title", None),
                 (msg.from_user.id if msg.from_user else None))
    except Exception as exc:  # pragma: no cover - logging must never break
        log.info("guest chat info unavailable: %s", exc)
    if user is None or user.is_bot:
        return
    if msg.chat.type not in ("private", "group", "supergroup", "channel"):
        return
    if msg.chat.type != "private" and not GUEST_ALLOW_GROUPS:
        return
    if not guest_allowed(user.id):
        if GUEST_DENY_NOTICE:
            await _guest_reply(
                ctx, msg, "🔒 این ربات خصوصیه و فقط کاربران مجازش می‌تونن صداش بزنن.")
        return

    now = time.time()
    url, raw = guest_source(msg)
    if not url:
        # Bare mention with no link anywhere → short hint. Replying to a
        # message that has no link in it (e.g. the bot's own media reply)
        # stays completely silent.
        replied = getattr(msg, "reply_to_message", None)
        if replied is None and now - GUEST_LAST.get(user.id, 0.0) >= GUEST_COOLDOWN:
            await _guest_reply(
                ctx, msg,
                "🔗 لینک پست/توییت رو همراه منشن بفرست تا همین‌جا نمایشش بدم.")
        return
    if not await _guest_wait_turn(user.id):
        return
    now = time.time()

    allowed, why, _retry = rate_status(user.id)
    if not allowed:
        await _guest_reply(ctx, msg, why)
        return
    note_attempt(user.id)

    result_id = "g" + secrets.token_hex(4)

    # Fast path: this URL was already downloaded in the private chat, so the
    # file_id can be posted here directly (one reply, no extra work).
    if GUEST_DIRECT:
        cached = cached_guest_result(url, result_id)
        if cached is not None:
            try:
                await ctx.bot.answer_guest_query(msg.guest_query_id, cached)
                log.info("guest reply: cached %s -> chat %s", url, msg.chat.id)
                record_usage(user.id, "guest", 0, name=user.full_name or "")
                return
            except TelegramError as exc:
                log.info("guest cached result rejected, using link: %s", exc)

    username = ctx.bot.username or (await ctx.bot.get_me()).username
    note = user_note(re.sub(rf"@{re.escape(username)}\b", "", raw))
    token = new_guest_token(url, note, user.id)
    link = f"https://t.me/{username}?start={token}"
    reply_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("📥 دریافت در پیوی", url=link)]])
    if GUEST_DELIVER:
        text = (
            "🎬 لینک دریافت شد — ⏳ دارم آماده‌اش می‌کنم.\n"
            "همین‌جا به‌صورت خودکار نمایش داده می‌شه؛ "
            "اگه دیر شد یا کامل نبود، روی دکمه بزن."
        )
    else:
        text = (
            "🎬 لینک دریافت شد.\n"
            "برای تحویل فایل روی دکمهٔ زیر بزن — دانلود توی پیوی ربات انجام می‌شه."
        )
    sent = await ctx.bot.answer_guest_query(
        msg.guest_query_id,
        InlineQueryResultArticle(
            id=result_id,
            title="XD Downloader",
            description=("نمایش خودکار همین‌جا + دکمهٔ پیوی"
                        if GUEST_DELIVER else "دریافت فایل در پیوی ربات"),
            input_message_content=InputTextMessageContent(text),
            reply_markup=reply_markup,
        ),
    )
    log.info("guest reply: deep link %s -> chat %s", url, msg.chat.id)
    record_usage(user.id, "guest", 0, name=user.full_name or "")

    # Exactly ONE answerGuestQuery per mention — everything after this point
    # happens in the background: resolve a public stream URL and upgrade this
    # very reply into the real media. No private chat is ever written to.
    if not GUEST_DELIVER:
        return
    if cache_key(url) in GUEST_INFLIGHT:
        log.info("guest delivery already in flight for %s", url)
        return
    _spawn(_guest_deliver(ctx, url, note,
                          getattr(sent, "inline_message_id", None),
                          reply_markup, user.id))


async def on_guest(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Handler for 'guest_message' updates.

    Runs in an earlier handler group and always stops propagation: a guest
    update also exposes a Message through `effective_message`, and the normal
    handlers would try to reply into a chat the bot cannot write to.
    """
    try:
        await _handle_guest(update, ctx)
    except Exception:
        log.exception("guest handler failed")
    raise ApplicationHandlerStop


# ── Link handling (shared by direct messages and guest deep links) ──────
async def on_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    if not await rate_gate(update):
        return
    links = _links_in_message(update.message)
    if not links:
        # Item 2: reply to a delivered post with no link of its own → do
        # nothing: no reply, no error, no status message.
        return
    await handle_link(update, ctx, links[0])


async def handle_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str):
    url = extract_url(text)
    if not url:
        await update.message.reply_text("لینک معتبر پیدا نکردم. یه URL کامل بفرست.")
        return
    chat_id = update.effective_chat.id
    if chat_id in ACTIVE:
        await update.message.reply_text("یه دانلود در جریانه — صبر کن تموم شه ⏳")
        return

    # Instagram profile URL (no /p/ /reel/ /stories/ path) → send profile picture.
    ig = IG_USER_RE.match(url)
    if ig and not IG_P_RE.search(url) and not IG_STORY_RE.search(url):
        await do_ig_profile(update, ctx, ig.group(1))
        return

    # YouTube community post (multi-image album) → no quality picker.
    ytp = YT_POST_RE.search(url)
    if ytp and not text.strip().startswith("/mp3"):
        await do_yt_post(update, ctx, ytp.group(1), user_caption=text)
        return

    # Instagram /p/ post: single photo, single video, or carousel album.
    # /reel/ and /tv/ stay on the normal video/quality flow below.
    igp = IG_POST_RE.search(url)
    if igp:
        await do_ig_post(update, ctx, url, user_caption=text)
        return

    # X/Twitter: never route through yt-dlp (no auth on datacenter IP → 403 /
    # "no video could be found" yt-dlp errors). fxtwitter/twimg path handles
    # photos, videos and slide threads; /mp3 is ignored for X (audio
    # extraction not supported there).
    xm = X_URL_RE.search(url)
    if xm:
        await do_x_photos(update, ctx, xm.group(1), user_caption=text)
        return

    mode = mode_of(update.effective_chat.id)
    if mode == "quick":
        # ⚡ quick: auto-download at good quality, caption attached, no questions.
        await do_download(update, ctx, url, quality=QUICK_QUALITY, user_caption=text)
        return

    # 🎬 pro: show caption + author first, then ask quality.
    info = await update.message.reply_text("🔎 در حال گرفتن اطلاعات پست...")
    xm2 = X_URL_RE.search(url)
    if xm2:
        tid = xm2.group(1)
        info_cap = await asyncio.to_thread(x_tweet_caption, tid)
        info_author = await asyncio.to_thread(x_tweet_author, tid)
    else:
        info_cap, info_author = await asyncio.to_thread(fetch_post_meta, url)
    lines = _sig_parts(info_cap[:500], info_author, pro=True)
    await info.edit_text("\n".join(lines) if lines else "ℹ️ اطلاعات افزوده‌ای برای این پست پیدا نشد.")
    await ask_quality(update, url, user_caption=text)


async def do_ig_profile(update: Update, ctx: ContextTypes.DEFAULT_TYPE, username: str):
    """Download and send an Instagram user's profile picture."""
    chat_id = update.effective_chat.id
    uid, uname = actor_of(update)
    ACTIVE.add(chat_id)
    note_run_start(uid)
    wait_msg = None
    path = None
    try:
        wait_msg = await update.message.reply_text(
            f"👤 @ {username} — ⏳ در حال گرفتن عکس پروفایل..."
        )
        await ctx.bot.send_chat_action(chat_id, ChatAction.UPLOAD_PHOTO)
        path, err = await asyncio.to_thread(download_ig_profile_pic, username)
        if err:
            await wait_msg.edit_text(
                f"❌ {err}",
                reply_markup=_retry_kb(uid, kind="ig_profile", username=username))
            return
        with open(path, "rb") as fh:
            await update.effective_chat.send_photo(
                photo=fh, caption=f"👤 @{username} — عکس پروفایل"
            )
        record_usage(uid, "profile", os.path.getsize(path) if path else 0,
                     name=uname)
        try:
            await wait_msg.delete()
        except Exception:
            pass
    except Exception as exc:  # noqa: BLE001
        log.exception("ig profile failed")
        try:
            if wait_msg:
                await wait_msg.edit_text(
                    explain_error(exc, "ig-post"), parse_mode="HTML",
                    reply_markup=_retry_kb(uid, kind="ig_profile",
                                           username=username))
        except Exception:
            pass
    finally:
        if path and os.path.isfile(path):
            try:
                os.remove(path)
            except Exception:
                pass
        ACTIVE.discard(chat_id)
        note_run_end(uid)


async def on_dp(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/dp <username> یا /dp <لینک پروفایل> → عکس پروفایل اینستاگرام"""
    if not is_allowed(update):
        return
    if not await rate_gate(update):
        return
    text = (update.message.text or "").split(maxsplit=1)
    arg = text[1].strip() if len(text) > 1 else ""
    # accept @username, bare username, or a profile URL
    url = extract_url(arg)
    if url:
        ig = IG_USER_RE.match(url)
        if not ig or IG_P_RE.search(url) or IG_STORY_RE.search(url):
            await update.message.reply_text(
                "این لینک پست/استوریه، نه پروفایل. لینک پروفایل بده (مثل instagram.com/username)."
            )
            return
        username = ig.group(1)
    else:
        username = arg.lstrip("@").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.]{1,30}", username):
            await update.message.reply_text("مثل: /dp username یا /dp @username")
            return
    chat_id = update.effective_chat.id
    if chat_id in ACTIVE:
        await update.message.reply_text("یه دانلود در جریانه — صبر کن تموم شه ⏳")
        return
    await do_ig_profile(update, ctx, username)


async def send_x_thread_text(update: Update, chat_id: int, body: str,
                             own: str, author: str) -> list:
    """Split [body] into ≤4000-char Telegram messages (pro signature at the end),
    prepend [own] to the first chunk, and send them. Returns the sent messages.

    Shared by the text-only X path and the photo X path so an author's
    continuation captions (written as self-replies/comments) are delivered the
    same way whether the tweet has media or not.
    """
    sig = author_line(author) if mode_of(chat_id) == "pro" else ""
    parts, cur = [], ""
    for para in body.split("\n\n"):
        add = (para + "\n\n") if cur else para + "\n\n"
        if len(cur) + len(add) > 4000 - len(sig):
            parts.append(cur.strip())
            cur = para + "\n\n"
        else:
            cur += add
    # Blank line before the 📬 line (pro), then the signature on the last chunk.
    cur = (cur.strip() + ("\n\n" + sig if sig else "")).strip()
    parts.append(cur)
    if own:
        parts[0] = own + "\n\n" + parts[0]
    sent = []
    for piece in parts:
        sent.append(await update.effective_chat.send_message(piece))
    return sent


def _x_all_items(tweet_id: str) -> list[dict]:
    """Every slide of a post: the tweet's own media + the author's thread."""
    items = x_media_items(tweet_id)
    seen = {i["url"] for i in items}
    for it in x_thread_media_items(tweet_id):
        if it["url"] not in seen:
            seen.add(it["url"])
            items.append(it)
    return items


async def do_x_photos(update: Update, ctx: ContextTypes.DEFAULT_TYPE, tweet_id: str,
                      user_caption: str = ""):
    """Deliver EVERY slide of an X post — photos and videos, in post order.

    A slide post is usually one tweet with a ``media.all`` list; sometimes the
    author continues the carousel in their own self-replies. Both are merged so
    no slide is silently dropped. Caption priority: user's note > post text."""
    chat_id = update.effective_chat.id
    uid, uname = actor_of(update)
    ACTIVE.add(chat_id)
    note_run_start(uid)
    wait_msg = None
    tmpdir = None
    try:
        wait_msg = await update.message.reply_text("🐦 در حال بررسی پست X...")
        items = await asyncio.to_thread(_x_all_items, tweet_id)
        photos = [i for i in items if i["type"] == "photo"]
        videos = [i for i in items if i["type"] == "video"]
        if not items:
            # Text-only post (or private/deleted): deliver the post text + signature line.
            # If it's a continuation thread (author's self-replies), try to merge all
            # discrete tweets into one text via threadreaderapp.
            author = await asyncio.to_thread(x_tweet_author, tweet_id)
            thread = await asyncio.to_thread(x_thread_texts, tweet_id)
            post_text = sanitize_caption(await asyncio.to_thread(x_tweet_caption, tweet_id))
            own = user_note(user_caption)
            if thread:
                # Signature goes at the end of the merged thread (last chunk) — pro only.
                body = "\n\n".join(thread)
                await wait_msg.delete()
                sent_msgs = await send_x_thread_text(update, chat_id, body, own, author)
                if mode_of(chat_id) == "pro":
                    try:
                        await sent_msgs[-1].edit_reply_markup(
                            reply_markup=await add_share(update, sent_msgs, "thread"))
                    except Exception:
                        log.exception("share kb attach failed")
                return
            if post_text:
                wait_msg = await wait_msg.edit_text(
                    "\n".join(_sig_parts(own or post_text, author,
                                         mode_of(chat_id) == "pro")))
                if mode_of(chat_id) == "pro":
                    kb = await add_share(update, wait_msg, "text")
                    wait_msg = await wait_msg.edit_reply_markup(reply_markup=kb)
            else:
                await wait_msg.edit_text(
                    "❌ این پست ویدیو یا عکسی نداره (پست خصوصی/حذف‌شده یا API در دسترس نیست).")
            return
        if not photos and len(videos) == 1:
            if mode_of(chat_id) == "pro":
                # Pro mode: don't auto-pick — ask quality first (variants are height-capped).
                await wait_msg.delete()
                await ask_quality(update, f"x:{tweet_id}", user_caption=user_caption,
                                  kind="xvideo", tweet_id=tweet_id)
                return
            # Quick mode / fallback: download the best size-fitting variant from twimg.
            await wait_msg.edit_text("🎬 ویدیوی X — ⏳ در حال دانلود...")
            path, err = await asyncio.to_thread(download_x_video, tweet_id)
            if err or not path:
                await wait_msg.edit_text(
                    f"❌ {err or 'خطای نامشخص'}",
                    reply_markup=_retry_kb(uid, kind="x_photos", tweet_id=tweet_id,
                                           caption=user_caption))
                return
            size = os.path.getsize(path)
            post_text = sanitize_caption(await asyncio.to_thread(x_tweet_caption, tweet_id))
            own = user_note(user_caption)
            # The author often continues the caption (or adds the promised
            # link) in their OWN self-replies — merge those into the caption
            # so links that live in the follow-up reply don't get lost.
            selfrep = await asyncio.to_thread(x_self_reply_continuation, tweet_id)
            body = own or post_text
            if selfrep:
                merged = ([body] + selfrep) if body else selfrep
                body = "\n\n".join(merged)
            if body:
                caption = body
            else:
                caption = f"🐦 ویدیوی X ({size // (1024*1024)}MB)" if size > 1024 * 1024 else "🐦 ویدیوی X"
            sent = None
            with open(path, "rb") as fh:
                sent = await update.effective_chat.send_video(
                    video=fh, caption=caption, supports_streaming=True
                )
            if mode_of(chat_id) == "pro":
                try:
                    await sent.edit_reply_markup(reply_markup=await add_share(update, sent, "media"))
                except Exception:
                    log.exception("share kb attach failed")
            record_usage(uid, "video", size, name=uname)
            try:
                await wait_msg.delete()
            except Exception:
                pass
            os.remove(path)
            await _send_quote_after(ctx, chat_id, tweet_id)
            return
        # ── album: photos and/or several videos, in post order ──
        total = len(items)
        kind_label = "عکس" if not videos else "اسلاید"
        await wait_msg.edit_text(f"🐦 {total} {kind_label} پیدا شد — ⏳ در حال دانلود...")
        tmpdir = tempfile.mkdtemp(prefix="xd-x-", dir=DOWNLOAD_DIR)
        downloaded, failed = await asyncio.to_thread(download_x_items, items, tmpdir)
        if not downloaded:
            await wait_msg.edit_text(
                "❌ دانلود اسلایدها شکست خورد (twimg در دسترس نیست).",
                reply_markup=_retry_kb(uid, kind="x_photos", tweet_id=tweet_id,
                                       caption=user_caption))
            return
        # Album caption: user's own note > post text from fxtwitter.
        post_text = sanitize_caption(await asyncio.to_thread(x_tweet_caption, tweet_id))
        own = user_note(user_caption)
        # The author often completes the caption in their OWN self-replies (the
        # tweet text can be cut mid-sentence). Merge those into the SINGLE album
        # caption — replies the author wrote to other people's comments are
        # excluded. One message, not two.
        selfrep = await asyncio.to_thread(x_self_reply_continuation, tweet_id)
        album_caption = own or post_text
        if selfrep:
            merged = ([album_caption] + selfrep) if album_caption else selfrep
            album_caption = "\n\n".join(merged)
        author = await asyncio.to_thread(x_tweet_author, tweet_id)
        # Pro mode: the fixed signature line goes under EVERY post — one blank
        # line after the caption, then the constant 📬 line.
        album_caption = "\n".join(_sig_parts(album_caption, author,
                                              mode_of(chat_id) == "pro"))
        # Trim to the 1024-char caption cap without amputating a link mid-URL.
        album_caption = _link_safe_truncate(album_caption)
        action = (ChatAction.UPLOAD_VIDEO if videos else ChatAction.UPLOAD_PHOTO)
        await ctx.bot.send_chat_action(chat_id, action)

        group_msgs = await _send_media_album(ctx, chat_id, downloaded,
                                               album_caption, caption_above=True)
        if group_msgs and mode_of(chat_id) == "pro":
            try:
                await group_msgs[-1].edit_reply_markup(
                    reply_markup=await add_share(update, group_msgs, "album"))
            except Exception:
                log.exception("share kb attach failed")
        await _send_quote_after(ctx, chat_id, tweet_id)
        record_usage(uid, "album",
                     sum(os.path.getsize(it["path"]) for it in downloaded
                         if os.path.isfile(it["path"])), name=uname)
        try:
            await wait_msg.delete()
        except Exception:
            pass
        if failed:
            await update.message.reply_text(
                f"✅ ارسال شد — ⚠️ {failed} اسلاید دانلود نشد.")
    except Exception as exc:  # noqa: BLE001
        log.exception("x photos failed")
        try:
            if wait_msg:
                await wait_msg.edit_text(
                    explain_error(exc, "x-tweet"), parse_mode="HTML",
                    reply_markup=_retry_kb(uid, kind="x_photos", tweet_id=tweet_id,
                                           caption=user_caption))
        except Exception:
            pass
    finally:
        if tmpdir:
            cleanup_dir(tmpdir)
        ACTIVE.discard(chat_id)
        note_run_end(uid)


async def _send_media_album(ctx, chat_id, items: list[dict], caption: str | None,
                              caption_above: bool = False):
    """Send downloaded {"path","type"} items as one album (≤10/group) or one media.

    If Telegram refuses a group (one bad rendition is enough), the chunk is
    re-sent item by item so a single broken slide can't swallow the rest.
    caption_above=True draws the caption above the first photo (X posts, where
    the caption carries a quote box); Instagram/YouTube posts keep the default
    position below the media."""
    sent_all = []
    for start in range(0, len(items), TG_ALBUM_LIMIT):
        chunk = items[start:start + TG_ALBUM_LIMIT]
        if len(chunk) == 1:
            it = chunk[0]
            cap = caption if start == 0 else None
            with open(it["path"], "rb") as fh:
                if it["type"] == "photo":
                    kw = ({"show_caption_above_media": True}
                          if (caption_above and cap) else {})
                    msg = await ctx.bot.send_photo(chat_id, photo=fh,
                                                   caption=cap, **kw)
                else:
                    msg = await ctx.bot.send_video(
                        chat_id, video=fh, caption=cap, supports_streaming=True)
            sent_all.append(msg)
            continue
        handles, media = [], []
        grouped = False
        try:
            for i, it in enumerate(chunk):
                fh = open(it["path"], "rb")
                handles.append(fh)
                cap = caption if (start == 0 and i == 0) else None
                if it["type"] == "photo":
                    media.append(InputMediaPhoto(
                        media=fh, caption=cap,
                        show_caption_above_media=(caption_above or None)))
                else:
                    media.append(InputMediaVideo(
                        media=fh, caption=cap, supports_streaming=True))
            sent_all.extend(await ctx.bot.send_media_group(chat_id, media))
            grouped = True
        except TelegramError as exc:
            log.info("album group failed (%s) — falling back to single sends", exc)
        finally:
            for fh in handles:
                fh.close()
        if grouped:
            continue
        # Per-item fallback: keep good slides, skip only the broken one.
        for i, it in enumerate(chunk):
            cap = caption if (start == 0 and i == 0) else None
            try:
                with open(it["path"], "rb") as fh:
                    if it["type"] == "photo":
                        kw = ({"show_caption_above_media": True}
                              if (caption_above and cap) else {})
                        msg = await ctx.bot.send_photo(
                            chat_id, photo=fh, caption=cap, **kw)
                    else:
                        msg = await ctx.bot.send_video(
                            chat_id, video=fh, caption=cap,
                            supports_streaming=True)
                sent_all.append(msg)
            except Exception as e:  # noqa: BLE001 - next slide still goes out
                log.warning("album item %d send failed: %s", start + i, e)
    return sent_all


async def do_ig_post(update: Update, ctx: ContextTypes.DEFAULT_TYPE, url: str,
                     user_caption: str = ""):
    """Instagram /p/ post: single photo, single video, or a carousel album."""
    chat_id = update.effective_chat.id
    uid, uname = actor_of(update)
    ACTIVE.add(chat_id)
    note_run_start(uid)
    wait_msg = None
    tmpdir = None
    try:
        wait_msg = await update.message.reply_text("📸 در حال بررسی پست اینستاگرام...")
        items, post_text, author = await asyncio.to_thread(fetch_ig_items, url)
        if not items:
            await wait_msg.edit_text(
                "❌ عکس/ویدیویی برای این پست پیدا نکردم "
                "(خصوصی/حذف‌شده یا محدودیت اینستاگرام).",
                reply_markup=_retry_kb(uid, kind="ig_post", url=url,
                                       caption=user_caption))
            return
        # A plain single-video /p/ post keeps the usual quality picker in pro
        # mode; carousels and photo posts go straight to the album path.
        if len(items) == 1 and items[0]["type"] == "video" and mode_of(chat_id) == "pro":
            try:
                await wait_msg.delete()
            except Exception:
                pass
            lines = _sig_parts(post_text[:500], author, pro=True)
            await update.message.reply_text(
                "\n".join(lines) if lines
                else "ℹ️ اطلاعات افزوده‌ای برای این پست پیدا نشد.")
            await ask_quality(update, url, user_caption=user_caption)
            return
        label = (f"📸 {len(items)} اسلاید" if len(items) > 1
                 else "📸 پست اینستاگرام")
        await wait_msg.edit_text(f"{label} پیدا شد — ⏳ در حال دانلود...")
        await ctx.bot.send_chat_action(chat_id, ChatAction.UPLOAD_PHOTO)
        tmpdir = tempfile.mkdtemp(prefix="ig_", dir=DOWNLOAD_DIR)
        paths, failed = await asyncio.to_thread(download_media_items, items, tmpdir)
        if not paths:
            await wait_msg.edit_text(
                "❌ دانلود رسانه‌های پست شکست خورد.",
                reply_markup=_retry_kb(uid, kind="ig_post", url=url,
                                       caption=user_caption))
            return
        own = user_note(user_caption)
        cap = own or post_text
        if mode_of(chat_id) == "pro" and cap:
            cap = "\n".join(_sig_parts(cap, author, pro=True))
        cap = _link_safe_truncate(cap) if cap else None
        sent = await _send_media_album(ctx, chat_id, paths, cap)
        if sent and mode_of(chat_id) == "pro":
            try:
                await sent[-1].edit_reply_markup(
                    reply_markup=await add_share(update, sent, "album"))
            except Exception:
                log.exception("share kb attach failed")
        record_usage(uid, "ig",
                     sum(os.path.getsize(p["path"]) for p in paths
                         if os.path.isfile(p["path"])), name=uname)
        try:
            await wait_msg.delete()
        except Exception:
            pass
        if failed:
            await update.message.reply_text(f"⚠️ {failed} اسلاید دانلود نشد.")
    except Exception as exc:  # noqa: BLE001
        log.exception("ig post failed")
        try:
            if wait_msg:
                await wait_msg.edit_text(
                    explain_error(exc, "ig-post"), parse_mode="HTML",
                    reply_markup=_retry_kb(uid, kind="ig_post", url=url,
                                           caption=user_caption))
        except Exception:
            pass
    finally:
        if tmpdir:
            cleanup_dir(tmpdir)
        ACTIVE.discard(chat_id)
        note_run_end(uid)


async def do_yt_post(update: Update, ctx: ContextTypes.DEFAULT_TYPE, post_id: str,
                     user_caption: str = ""):
    """YouTube community post: send its images (single photo or album)."""
    chat_id = update.effective_chat.id
    uid, uname = actor_of(update)
    ACTIVE.add(chat_id)
    note_run_start(uid)
    wait_msg = None
    tmpdir = None
    try:
        wait_msg = await update.message.reply_text("🖼️ در حال بررسی پست یوتیوب...")
        images, post_text, author = await asyncio.to_thread(fetch_yt_post, post_id)
        if not images:
            await wait_msg.edit_text(
                "❌ عکسی در این پست پیدا نکردم (پست متنی/نظرسنجی یا حذف‌شده).")
            return
        await wait_msg.edit_text(
            f"🖼️ {len(images)} عکس پیدا شد — ⏳ در حال دانلود...")
        await ctx.bot.send_chat_action(chat_id, ChatAction.UPLOAD_PHOTO)
        tmpdir = tempfile.mkdtemp(prefix="ytpost_", dir=DOWNLOAD_DIR)
        paths, failed = await asyncio.to_thread(download_media_items, images, tmpdir)
        if not paths:
            await wait_msg.edit_text(
                "❌ دانلود عکس‌های پست شکست خورد.",
                reply_markup=_retry_kb(uid, kind="yt_post", post_id=post_id,
                                       caption=user_caption))
            return
        own = user_note(user_caption)
        cap = own or post_text
        if mode_of(chat_id) == "pro" and cap:
            cap = "\n".join(_sig_parts(cap, author, pro=True))
        cap = _link_safe_truncate(cap) if cap else None
        sent = await _send_media_album(ctx, chat_id, paths, cap)
        if sent and mode_of(chat_id) == "pro":
            try:
                await sent[-1].edit_reply_markup(
                    reply_markup=await add_share(update, sent, "album"))
            except Exception:
                log.exception("share kb attach failed")
        record_usage(uid, "ytpost",
                     sum(os.path.getsize(p["path"]) for p in paths
                         if os.path.isfile(p["path"])), name=uname)
        try:
            await wait_msg.delete()
        except Exception:
            pass
        if failed:
            await update.message.reply_text(f"⚠️ {failed} عکس دانلود نشد.")
    except Exception as exc:  # noqa: BLE001
        log.exception("youtube post failed")
        try:
            if wait_msg:
                await wait_msg.edit_text(
                    explain_error(exc, "yt-post"), parse_mode="HTML",
                    reply_markup=_retry_kb(uid, kind="yt_post", post_id=post_id,
                                           caption=user_caption))
        except Exception:
            pass
    finally:
        if tmpdir:
            cleanup_dir(tmpdir)
        ACTIVE.discard(chat_id)
        note_run_end(uid)


async def do_x_video_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE, tweet_id: str,
                          quality: str, edit_msg_id: int | None = None,
                          user_caption: str = ""):
    """Pro-mode X video after quality choice: capped download, caption + author."""
    chat_id = update.effective_chat.id
    uid, uname = actor_of(update)
    ACTIVE.add(chat_id)
    note_run_start(uid)
    wait_msg = None
    path = None
    try:
        cap_height = {"480p": 480, "720p": 720, "1080p": 1080}.get(quality)
        label = f"🎬 X — {quality}"
        if edit_msg_id:
            wait_msg = await ctx.bot.edit_message_text(
                f"{label} — ⏳ در حال دانلود...", chat_id, edit_msg_id)
        else:
            wait_msg = await update.message.reply_text(f"{label} — ⏳ در حال دانلود...")
        await ctx.bot.send_chat_action(chat_id, ChatAction.UPLOAD_VIDEO)
        path, err = await asyncio.to_thread(download_x_video, tweet_id, cap_height)
        if err:
            await wait_msg.edit_text(
                f"❌ {err}",
                reply_markup=_retry_kb(uid, kind="x_video", tweet_id=tweet_id,
                                       quality=quality, caption=user_caption))
            return
        size = os.path.getsize(path)
        # Too big for Telegram: take a lower rendition instead of refusing.
        for h in (720, 480, 360, 240, 144):
            if size <= DOC_LIMIT:
                break
            if cap_height and h >= cap_height:
                continue
            log.info("x video is %dMB (> %dMB cap) — retrying at <=%dp",
                     size // (1024 * 1024), DOC_LIMIT // (1024 * 1024), h)
            await wait_msg.edit_text(
                f"⚠️ فایل {size // (1024*1024)}MB — بزرگ‌تر از سقف تلگرام؛ "
                f"در حال دریافت با کیفیت {h}p ...")
            path, err = await asyncio.to_thread(download_x_video, tweet_id, h)
            if err or not path:
                await wait_msg.edit_text(
                    f"❌ {err}",
                    reply_markup=_retry_kb(uid, kind="x_video", tweet_id=tweet_id,
                                           quality=f"{h}p", caption=user_caption))
                return
            size = os.path.getsize(path)
        if size > DOC_LIMIT:
            await wait_msg.edit_text(
                f"❌ فایل {size // (1024*1024)}MB است — کیفیت پایین‌تر رو انتخاب کن.",
                reply_markup=_retry_kb(uid, kind="x_video", tweet_id=tweet_id,
                                       quality=quality, caption=user_caption))
            os.remove(path); path = None
            return
        post_text = sanitize_caption(await asyncio.to_thread(x_tweet_caption, tweet_id))
        author = sanitize_caption(await asyncio.to_thread(x_tweet_author, tweet_id))
        own = user_note(user_caption)
        # The author often continues the caption (or adds the promised link)
        # in their OWN self-replies — merge the chain into the single caption
        # so links that live in the follow-up reply don't get lost.
        selfrep = await asyncio.to_thread(x_self_reply_continuation, tweet_id)
        base = own or post_text
        if selfrep:
            merged = ([base] + selfrep) if base else selfrep
            base = "\n\n".join(merged)
        # Signature line under EVERY pro post — blank line after the caption,
        # then the constant 📬 line. Link-safe trim at the 1024-char cap.
        caption = _link_safe_truncate(
            "\n".join(_sig_parts(base, author, mode_of(chat_id) == "pro"))
        ) or "🐦 ویدیوی X"
        with open(path, "rb") as fh:
            sent = await update.effective_chat.send_video(
                video=fh, caption=caption, supports_streaming=True)
        try:
            await sent.edit_reply_markup(reply_markup=await add_share(update, sent, "media"))
        except Exception:
            log.exception("share kb attach failed")
        await _send_quote_after(ctx, chat_id, tweet_id)
        remember_file(f"https://x.com/i/status/{tweet_id}", sent)
        record_usage(uid, "video", size, name=uname)
        try:
            await wait_msg.delete()
        except Exception:
            pass
        os.remove(path); path = None
    except Exception as exc:  # noqa: BLE001
        log.exception("x video pick failed")
        try:
            if wait_msg:
                await wait_msg.edit_text(
                    explain_error(exc, "x-tweet"), parse_mode="HTML",
                    reply_markup=_retry_kb(uid, kind="x_video", tweet_id=tweet_id,
                                           quality=quality, caption=user_caption))
        except Exception:
            pass
    finally:
        if path and os.path.isfile(path):
            try: os.remove(path)
            except Exception: pass
        ACTIVE.discard(chat_id)
        note_run_end(uid)


async def on_mp3(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    if not await rate_gate(update):
        return
    url = extract_url(update.message.text or "")
    if not url:
        await update.message.reply_text("مثل: /mp3 https://...")
        return
    await do_download(update, ctx, url, quality="audio", user_caption=update.message.text or "")


def _register_retry(uid, **spec) -> str:
    """Store a retryable job, return its callback key."""
    key = secrets.token_hex(6)
    now = time.time()
    for k in [k for k, v in RETRY_JOBS.items() if now - v["ts"] > RETRY_TTL]:
        RETRY_JOBS.pop(k, None)
    while len(RETRY_JOBS) >= RETRY_MAX:
        RETRY_JOBS.pop(next(iter(RETRY_JOBS)))
    RETRY_JOBS[key] = {"uid": uid, "ts": now, "spec": spec}
    return key


def _retry_kb(uid, **spec) -> InlineKeyboardMarkup:
    """Inline "Try again" button bound to a failed download job."""
    key = _register_retry(uid, **spec)
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔄 تلاش دوباره (Try again)",
                             callback_data=f"rt:{key}")]])


def _guest_err_kb(reply_markup, uid, url, note):
    """Deep-link row with the Try again button right beside it.

    The deep-link button is reused from the original markup; any previous
    retry button is dropped so repeated failures never stack buttons.
    """
    rows = []
    link = None
    for row in (getattr(reply_markup, "inline_keyboard", None) or []):
        keep = []
        for b in row:
            if getattr(b, "url", None) and "t.me/" in (b.url or ""):
                link = b.url
                keep.append(b)
            elif (getattr(b, "callback_data", "") or "").startswith("rt:"):
                continue
            else:
                keep.append(b)
        if keep:
            rows.append(keep)
    key = _register_retry(uid, kind="guest", url=url, note=note or "",
                          link=link)
    btn = InlineKeyboardButton("🔄 تلاش دوباره (Try again)",
                               callback_data=f"rt:{key}")
    if rows:
        rows[0].append(btn)
    else:
        rows.append([btn])
    return InlineKeyboardMarkup(rows)


class _RetryShim:
    """Update-like shim so a do_* handler can be re-run from a callback query."""

    def __init__(self, cb, ctx=None):
        self.callback_query = cb
        self.effective_user = cb.from_user
        self.effective_chat = cb.message.chat
        self.effective_message = cb.message
        reply = getattr(cb.message, "reply_text", None)
        if reply is None and ctx is not None:
            async def reply(text, **kw):
                return await ctx.bot.send_message(cb.message.chat_id, text, **kw)
        self.message = SimpleNamespace(reply_text=reply, text="", caption="")


async def on_retry(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """'🔄 Try again' button: re-run the failed job from its start."""
    q = update.callback_query
    key = q.data.split(":", 1)[1] if ":" in (q.data or "") else ""
    user = q.from_user
    job = RETRY_JOBS.get(key)
    if not job or time.time() - job["ts"] > RETRY_TTL:
        RETRY_JOBS.pop(key, None)
        await q.answer("⌛️ این دکمه منقضی شده — دوباره لینک بفرست.", show_alert=True)
        return
    spec0 = job.get("spec") or {}
    guest_job = spec0.get("kind") == "guest"
    # Guest buttons live on an inline message in someone else's chat: only the
    # mentioning user (job uid) may press them; private-chat jobs need access.
    if guest_job:
        if job.get("uid") not in (None, user.id):
            await q.answer("🔒 این دکمه مال شما نیست.", show_alert=True)
            return
    elif not is_allowed(update):
        await q.answer("🔒 دسترسی نداری.", show_alert=True)
        return
    if not guest_job and job.get("uid") not in (None, user.id):
        await q.answer("🔒 این دکمه مال شما نیست.", show_alert=True)
        return
    RETRY_JOBS.pop(key, None)          # single-use: a new failure makes a new button
    spec = job["spec"]
    kind = spec.get("kind")
    if guest_job:
        imid = getattr(q, "inline_message_id", None)
        if not imid:
            await q.answer("⌛️ این دکمه منقضی شده — دوباره منشن کن.", show_alert=True)
            return
        link = spec.get("link")
        base = (InlineKeyboardMarkup(
            [[InlineKeyboardButton("📥 دریافت در پیوی", url=link)]])
            if link else None)
        await q.answer("🔄 دوباره تلاش می‌کنم...")
        _spawn(_guest_deliver(ctx, spec["url"], spec.get("note", ""),
                              imid, base, user.id))
        return
    chat_id = q.message.chat_id
    if chat_id in ACTIVE:
        await q.answer("⏳ یه دانلود در جریانه — چند لحظه صبر کن.", show_alert=True)
        return
    await q.answer("🔄 دوباره تلاش می‌کنم...")
    try:
        await q.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    shim = _RetryShim(q, ctx)
    msg_id = q.message.message_id
    try:
        if kind == "download":
            await do_download(shim, ctx, spec["url"], spec["quality"],
                              edit_msg_id=msg_id,
                              user_caption=spec.get("caption", ""))
        elif kind == "x_video":
            await do_x_video_pick(shim, ctx, spec["tweet_id"], spec["quality"],
                                  edit_msg_id=msg_id,
                                  user_caption=spec.get("caption", ""))
        elif kind == "ig_profile":
            await do_ig_profile(shim, ctx, spec["username"])
        elif kind == "x_photos":
            await do_x_photos(shim, ctx, spec["tweet_id"],
                              user_caption=spec.get("caption", ""))
        elif kind == "ig_post":
            await do_ig_post(shim, ctx, spec["url"],
                             user_caption=spec.get("caption", ""))
        elif kind == "yt_post":
            await do_yt_post(shim, ctx, spec["post_id"],
                             user_caption=spec.get("caption", ""))
    except Exception:
        log.exception("retry failed (kind=%s)", kind)


async def on_quality_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat_id = q.message.chat_id
    if not is_allowed(update):
        await q.answer("🔒 دسترسی نداری.", show_alert=True)
        return
    pending = PENDING_URL.pop(chat_id, None)
    if not pending:
        await q.answer("لینکی در انتظار نیست — دوباره لینک بفرست.", show_alert=True)
        return
    await q.answer()
    quality = {"480": "480p", "720": "720p", "1080": "1080p", "best": "Best"}.get(
        q.data.split(":")[1], "720p"
    )
    if pending.get("kind") == "xvideo":
        # X video: pick twimg variant capped at chosen height, send with caption (+author in pro).
        await do_x_video_pick(update, ctx, pending["tweet_id"], quality,
                              edit_msg_id=pending["msg_id"],
                              user_caption=pending.get("user_caption", ""))
        return
    await do_download(update, ctx, pending["url"], quality=quality, edit_msg_id=pending["msg_id"],
                      user_caption=pending.get("user_caption", ""))


async def do_download(update: Update, ctx: ContextTypes.DEFAULT_TYPE, url: str,
                      quality: str, edit_msg_id: int | None = None,
                      user_caption: str = ""):
    chat_id = update.effective_chat.id
    uid, uname = actor_of(update)
    audio_only = quality == "audio"
    ACTIVE.add(chat_id)
    note_run_start(uid)
    label = "🎵 صدا" if audio_only else f"🎬 {quality}"
    wait_msg = None
    try:
        if edit_msg_id:
            wait_msg = await ctx.bot.edit_message_text(
                f"{label} — ⏳ در حال دانلود...", chat_id, edit_msg_id
            )
        else:
            wait_msg = await update.message.reply_text(f"{label} — ⏳ در حال دانلود...")

        await ctx.bot.send_chat_action(chat_id, ChatAction.UPLOAD_VIDEO)
        path, err, post_caption = await asyncio.to_thread(run_ytdlp, url, quality, audio_only)
        if err:
            await wait_msg.edit_text(
                f"❌ {err}", parse_mode="HTML",
                reply_markup=_retry_kb(uid, kind="download", url=url,
                                       quality=quality, caption=user_caption))
            return

        size = os.path.getsize(path)
        # Telegram refuses anything over 50MB: step the quality down AUTOMATIC-
        # ALLY instead of sending the user back to the picker. The oversized
        # file is removed first so yt-dlp does not see it as already downloaded.
        if not audio_only:
            for low in quality_ladder(quality):
                if size <= DOC_LIMIT:
                    break
                log.info("file is %dMB (> %dMB cap) — re-downloading at %s",
                         size // (1024 * 1024), DOC_LIMIT // (1024 * 1024), low)
                await wait_msg.edit_text(
                    f"⚠️ فایل {size // (1024*1024)}MB — بزرگ‌تر از سقف تلگرام؛ "
                    f"در حال دریافت با کیفیت {low} ...")
                await ctx.bot.send_chat_action(chat_id, ChatAction.UPLOAD_VIDEO)
                try:
                    os.remove(path)
                except OSError:
                    pass
                path, err, post_caption = await asyncio.to_thread(
                    run_ytdlp, url, low, audio_only)
                if err or not path:
                    await wait_msg.edit_text(
                        f"❌ {err}",
                        reply_markup=_retry_kb(uid, kind="download", url=url,
                                               quality=low, caption=user_caption))
                    return
                size = os.path.getsize(path)
        is_image = not audio_only and _sniff_kind(path) == "photo"
        fallback = os.path.splitext(os.path.basename(path or ""))[0][:60]
        # user's own note (text besides the link) > post caption > filename
        caption = user_note(user_caption) or post_caption or fallback
        # Pro mode: the fixed signature line goes under EVERY post — blank line
        # after the caption, then the constant 📬 line (uploader from yt-dlp).
        # Link-safe trim at the 1024-char caption cap.
        if mode_of(chat_id) == "pro" and not audio_only:
            caption = _link_safe_truncate(
                "\n".join(_sig_parts(caption, fetch_post_meta(url)[1], pro=True)))
        if size > DOC_LIMIT:
            await wait_msg.edit_text(
                f"❌ فایل {size // (1024*1024)}MB است — حتی کم‌کیفیت‌ترین نسخه "
                "هم از سقف ۵۰MB تلگرام بیشتره.",
                reply_markup=_retry_kb(uid, kind="download", url=url,
                                       quality=quality, caption=user_caption))
            os.remove(path)
            return

        sent = None
        if is_image:
            await ctx.bot.send_chat_action(chat_id, ChatAction.UPLOAD_PHOTO)
        with open(path, "rb") as fh:
            if audio_only:
                sent = await update.effective_chat.send_audio(audio=fh, title=caption[:64])
            elif is_image:
                sent = await update.effective_chat.send_photo(photo=fh, caption=caption)
            elif size <= TG_FILE_LIMIT:
                sent = await update.effective_chat.send_video(
                    video=fh, caption=caption, supports_streaming=True
                )
            else:
                sent = await update.effective_chat.send_document(document=fh, caption=caption)
        if sent is not None and mode_of(chat_id) == "pro":
            try:
                await sent.edit_reply_markup(reply_markup=await add_share(update, sent, "media"))
            except Exception:
                log.exception("share kb attach failed")
        remember_file(url, sent)
        record_usage(uid, "audio" if audio_only else
                     ("photo" if is_image else "video"), size, name=uname)
        try:
            await wait_msg.delete()
        except Exception:
            pass
        os.remove(path)
    except XDError as exc:
        log_failure(exc.stage, exc, url)
        try:
            await wait_msg.edit_text(
                explain_error(exc, exc.stage, exc.detail),
                parse_mode="HTML",
                reply_markup=_retry_kb(uid, kind="download", url=url,
                                       quality=quality, caption=user_caption))
        except Exception:
            pass
    except Exception as exc:  # noqa: BLE001 - upload/telegram failures
        log_failure("telegram-upload", exc, url)
        try:
            await wait_msg.edit_text(
                explain_error(exc, "telegram-upload"),
                parse_mode="HTML",
                reply_markup=_retry_kb(uid, kind="download", url=url,
                                       quality=quality, caption=user_caption))
        except Exception:
            pass
    finally:
        ACTIVE.discard(chat_id)
        note_run_end(uid)


def main():
    # Warm up optional Pillow (auto-installs into the venv on first start).
    threading.Thread(target=_ensure_pillow, daemon=True).start()
    app = Application.builder().token(BOT_TOKEN).concurrent_updates(False).build()
    # Panel id-input (group -2) runs before the guest handler (-1) and before
    # every regular handler (0+): the id the admin types must never be parsed
    # as a download link. The guest_message guard keeps guest mentions out.
    app.add_handler(MessageHandler(AwaitPanelInput(), on_await_input), group=-2)
    # Guest Mode first (group -1) so a mention in a foreign chat never reaches
    # the regular message handlers, which would reply into an unwritable chat.
    if GUEST_MODE:
        app.add_handler(MessageHandler(GuestUpdateFilter(), on_guest), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("mp3", on_mp3))
    app.add_handler(CommandHandler("dp", on_dp))
    # ── Admin panel (multi-user access) ──
    app.add_handler(CommandHandler("panel", cmd_panel))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("whoami", cmd_whoami))
    # ── usage stats + per-user rate limits ──
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("mystats", cmd_mystats))
    app.add_handler(CommandHandler("limit", cmd_limit))
    app.add_handler(CommandHandler("resetusage", cmd_resetusage))
    # Fallback for /stats sent without a bot_command entity (e.g. pasted with
    # a leading space) so it is never silently dropped.
    app.add_handler(MessageHandler(RawStatsCommand(), cmd_stats))
    app.add_error_handler(on_error)
    app.add_handler(CallbackQueryHandler(on_panel_cb, pattern=r"^adm:"))
    app.add_handler(CallbackQueryHandler(on_quality_pick, pattern=r"^q:"))
    app.add_handler(CallbackQueryHandler(on_retry, pattern=r"^rt:"))
    app.add_handler(CallbackQueryHandler(on_share, pattern=r"^share:"))
    # Reply-keyboard mode buttons (plain text, no URL) — before the link handler.
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND
            & filters.Regex(rf"^\s*({re.escape(MODE_QUICK)}|{re.escape(MODE_PRO)})\s*$"),
            on_mode_button,
        )
    )
    # Forwarded posts (text or media) → republish into the channel.
    # filters.FORWARDED only: a catch-all would swallow plain link messages.
    app.add_handler(MessageHandler(filters.FORWARDED, on_channel_forward))
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND
            & (filters.Entity("url") | filters.Entity("text_link")),
            on_link,
        )
    )
    # Last resort: tell allowed users about slash text that matched nothing
    # instead of dropping it silently (and log it for diagnosis).
    app.add_handler(MessageHandler(UnknownCommand(), on_unknown_command))
    log.info(f"XD bot polling started (owner={ALLOWED_USER_ID}, guest={GUEST_MODE})")
    # Explicit allowed_updates: an earlier bare getUpdates() can otherwise leave
    # the bot's subscription stuck to a partial set, silently dropping messages.
    # NOTE: channel_post deliberately EXCLUDED — receiving it makes the bot treat
    # its own/echoed channel posts as user links ("در حال بررسی…" spam in channel).
    # guest_message is opt-in: without it the bot never sees @mentions in chats
    # it is not a member of (Bot API 10.0 Guest Mode).
    allowed = ["message", "edited_message", "callback_query"]
    if GUEST_MODE:
        allowed.append("guest_message")
    app.run_polling(drop_pending_updates=True, allowed_updates=allowed)


if __name__ == "__main__":
    main()
