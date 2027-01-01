"""Offline checks for Guest Mode + multi-user panel in bot.py (no network)."""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace

os.environ.setdefault("XD_DOWNLOAD_DIR", tempfile.gettempdir())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
from telegram import Bot, Update  # noqa: E402
from telegram.error import BadRequest, Forbidden  # noqa: E402

# Existing tests exercise the deep-link flow only; the background delivery
# path gets its own test below (it needs fake fetches, not real downloads).
bot.GUEST_DELIVER = False

BOT = Bot("123456:ABCDEF")
OWNER = bot.ALLOWED_USER_ID
FAILS = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


def mk_update(text, *, uid=OWNER, chat_type="private", reply_text=None, qid="gq1"):
    msg = {
        "message_id": 10,
        "date": 1700000000,
        "chat": {"id": uid, "type": chat_type, "first_name": "X"},
        "from": {"id": uid, "is_bot": False, "first_name": "Owner"},
        "text": text,
        "guest_query_id": qid,
    }
    if reply_text is not None:
        msg["reply_to_message"] = {
            "message_id": 9,
            "date": 1700000000,
            "chat": {"id": uid, "type": chat_type, "first_name": "X"},
            "from": {"id": 999, "is_bot": False, "first_name": "Other"},
            "text": reply_text,
        }
    return Update.de_json({"update_id": 1, "guest_message": msg}, BOT)


def mk_plain(uid, text, *, guest=False, chat_type="private"):
    """A regular (non-guest, or guest) message update."""
    msg = {
        "message_id": 2,
        "date": 1700000000,
        "chat": {"id": uid, "type": chat_type},
        "from": {"id": uid, "is_bot": False, "first_name": "U"},
        "text": text,
    }
    if guest:
        msg["guest_query_id"] = "gq9"
        return Update.de_json({"update_id": 5, "guest_message": msg}, BOT)
    return Update.de_json({"update_id": 5, "message": msg}, BOT)


class FakeBot:
    username = "xdbot"

    def __init__(self, reject_cached=False):
        self.calls = []
        self.reject_cached = reject_cached

    async def answer_guest_query(self, guest_query_id, result, **kw):
        if self.reject_cached and type(result).__name__.startswith("InlineQueryResultCached"):
            raise BadRequest("cached results not allowed here")
        self.calls.append((guest_query_id, result))
        return SimpleNamespace(inline_message_id="im1")

    async def get_me(self):
        return SimpleNamespace(username="xdbot")


def mk_await(uid, text):
    """A lightweight update for the panel's awaiting-input handler."""
    msg = SimpleNamespace(text=text, replies=[])

    async def reply_text(t, **kw):
        msg.replies.append(t)

    msg.reply_text = reply_text
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid),
        effective_message=msg,
        message=msg,
        guest_message=None,
    )


def run(coro):
    return asyncio.run(coro)


async def _noop_rate_gate(update):
    return True


def test_parse_and_filter():
    upd = mk_update("@xdbot https://example.com/a")
    check("update parses guest_message", upd.guest_message is not None)
    check("guest_query_id parsed", upd.guest_message.guest_query_id == "gq1")
    check("effective_message is the guest message", upd.effective_message is not None)
    check("GuestUpdateFilter matches", bot.GuestUpdateFilter().check_update(upd) is True)

    plain = mk_plain(1, "hi")
    check("GuestUpdateFilter ignores plain messages",
          not bot.GuestUpdateFilter().check_update(plain))


def test_deep_link_flow():
    bot.GUEST_TOKENS.clear()
    bot.GUEST_LAST.clear()
    fake = FakeBot()
    ctx = SimpleNamespace(bot=fake)
    upd = mk_update("@xdbot look at this https://example.com/video?x=1")
    run(bot._handle_guest(upd, ctx))
    check("one guest reply", len(fake.calls) == 1)
    qid, res = fake.calls[0]
    check("reply uses guest_query_id", qid == "gq1")
    check("result is article", type(res).__name__ == "InlineQueryResultArticle")
    check("article has text", bool(res.input_message_content.message_text))
    kb = res.reply_markup
    url = kb.inline_keyboard[0][0].url if kb else ""
    check("deep link button", "https://t.me/xdbot?start=g_" in (url or ""))
    check("token stored", len(bot.GUEST_TOKENS) == 1)
    rec = next(iter(bot.GUEST_TOKENS.values()))
    check("stored url", rec["url"].startswith("https://example.com/video"))
    check("note cleaned of mention+url",
          "@" not in rec["note"] and "http" not in rec["note"])

    token = next(iter(bot.GUEST_TOKENS))
    check("redeem wrong user rejected", bot.redeem_guest_token(token, 42) is None)
    check("redeem owner ok", bot.redeem_guest_token(token, OWNER) is not None)
    check("token single use", bot.redeem_guest_token(token, OWNER) is None)


def test_rapid_mentions_not_dropped():
    """Two quick mentions from one user must BOTH get answered (queued, not swallowed)."""
    bot.GUEST_TOKENS.clear()
    bot.GUEST_LAST.clear()
    old_cd = bot.GUEST_COOLDOWN
    bot.GUEST_COOLDOWN = 0.05
    fake = FakeBot()
    ctx = SimpleNamespace(bot=fake)
    u1 = mk_update("@xdbot https://example.com/a", qid="gq1")
    u2 = mk_update("@xdbot https://example.com/b", qid="gq2")

    async def both():
        await bot._handle_guest(u1, ctx)
        await bot._handle_guest(u2, ctx)

    try:
        run(both())
    finally:
        bot.GUEST_COOLDOWN = old_cd
    check("rapid mentions: first answered", len(fake.calls) >= 1 and fake.calls[0][0] == "gq1")
    check("rapid mentions: second also answered",
          len(fake.calls) == 2 and fake.calls[1][0] == "gq2")
    check("rapid mentions: second waited for its slot",
          bot.GUEST_LAST.get(OWNER, 0) - 1700000000.0 >= 0)


def test_ytdlp_android_vr_retry():
    """YouTube bot-block on default client: retry once with android_vr; non-YT not retried."""
    calls = []

    def fake_run(cmd, capture_output=True, text=True, timeout=None):
        calls.append(list(cmd))
        fail = len(calls) == 1
        return SimpleNamespace(returncode=1 if fail else 0,
                               stdout="" if fail else "https://x/v.mp4",
                               stderr="ERROR: Sign in to confirm you're not a bot" if fail else "")

    orig = bot.subprocess.run
    bot.subprocess.run = fake_run
    try:
        r = bot._ytdlp_run(["yt-dlp", "-g", "https://youtube.com/shorts/abc"])
        check("youtube fail retried", len(calls) == 2 and r.returncode == 0)
        check("retry uses android_vr client",
              "--extractor-args" in calls[1] and "youtube:player_client=android_vr" in calls[1])
        check("url stays last arg", calls[1][-1] == "https://youtube.com/shorts/abc")
        calls.clear()
        bot._ytdlp_run(["yt-dlp", "-g", "https://example.com/v"])
        check("non-youtube not retried", len(calls) == 1)
    finally:
        bot.subprocess.run = orig


def test_no_url_and_reply():
    bot.GUEST_DELIVER = False
    bot.GUEST_LAST.clear()
    bot.GUEST_TOKENS.clear()
    fake = FakeBot()
    ctx = SimpleNamespace(bot=fake)
    run(bot._handle_guest(mk_update("@xdbot hello there"), ctx))
    # Bare mention, no link anywhere → short hint (not silence).
    check("bare mention hint", len(fake.calls) == 1)
    hint = fake.calls[0][1].input_message_content.message_text
    check("hint asks for a link", "لینک" in hint)
    # Fixing the mention with a link right after works (hint does NOT
    # consume the cooldown).
    run(bot._handle_guest(mk_update("@xdbot https://example.com/ok"), ctx))
    check("corrected mention delivers", len(fake.calls) == 2)
    check("corrected mention stores token", len(bot.GUEST_TOKENS) == 1)

    # Mention while REPLYING to a message that holds a link → that replied
    # link is processed.
    bot.GUEST_LAST.clear()
    bot.GUEST_TOKENS.clear()
    fake = FakeBot()
    run(bot._handle_guest(
        mk_update("@xdbot", reply_text="watch https://example.com/replied"),
        SimpleNamespace(bot=fake)))
    check("replied link is used", len(bot.GUEST_TOKENS) == 1)
    check("replied link delivered", len(fake.calls) == 1)

    # Replying to a message with NO link in it (e.g. the bot's own media
    # reply) → completely silent.
    bot.GUEST_LAST.clear()
    bot.GUEST_TOKENS.clear()
    fake = FakeBot()
    run(bot._handle_guest(
        mk_update("@xdbot", reply_text="hello, no link here"),
        SimpleNamespace(bot=fake)))
    check("reply-to-non-link stays silent", len(fake.calls) == 0)
    check("no token for non-link reply", bot.GUEST_TOKENS == {})


def test_access_rules():
    bot.GUEST_LAST.clear()
    fake = FakeBot()
    ctx = SimpleNamespace(bot=fake)
    run(bot._handle_guest(mk_update("@xdbot https://e.com/x", uid=777), ctx))
    check("stranger ignored (deny notice off)", not fake.calls)

    bot.GUEST_DENY_NOTICE = True
    run(bot._handle_guest(mk_update("@xdbot https://e.com/x", uid=777), ctx))
    bot.GUEST_DENY_NOTICE = False
    check("stranger gets notice when enabled", len(fake.calls) == 1)

    bot.GUEST_LAST.clear()
    group = mk_update("@xdbot https://e.com/x", chat_type="supergroup")
    fake2 = FakeBot()
    ctx2 = SimpleNamespace(bot=fake2)
    run(bot._handle_guest(group, ctx2))
    check("group allowed by default", len(fake2.calls) == 1)
    bot.GUEST_LAST.clear()
    bot.GUEST_ALLOW_GROUPS = False
    fake3 = FakeBot()
    ctx3 = SimpleNamespace(bot=fake3)
    run(bot._handle_guest(group, ctx3))
    check("group ignored when disabled", not fake3.calls)
    bot.GUEST_ALLOW_GROUPS = True


def test_cached_direct():
    bot.GUEST_LAST.clear()
    fake = FakeBot()
    ctx = SimpleNamespace(bot=fake)
    url = "https://example.com/cached"
    bot.FILE_CACHE.clear()
    bot.FILE_CACHE[url] = {"kind": "video", "file_id": "FID123", "caption": "cap"}
    run(bot._handle_guest(mk_update(f"@xdbot {url}"), ctx))
    check("cached video result sent", len(fake.calls) == 1 and
          type(fake.calls[0][1]).__name__ == "InlineQueryResultCachedVideo")
    check("cached result uses file_id", fake.calls[0][1].video_file_id == "FID123")

    bot.GUEST_LAST.clear()
    rejecting = FakeBot(reject_cached=True)
    run(bot._handle_guest(mk_update(f"@xdbot {url}"), SimpleNamespace(bot=rejecting)))
    check("fallback to article when cached rejected", len(rejecting.calls) == 1 and
          type(rejecting.calls[0][1]).__name__ == "InlineQueryResultArticle")
    bot.FILE_CACHE.clear()


def test_cache_helper():
    bot.FILE_CACHE.clear()
    sent = SimpleNamespace(video=SimpleNamespace(file_id="V1"),
                           audio=None, document=None, caption="hello")
    bot.remember_file("https://e.com/1", sent)
    check("remember_file stores video", bot.FILE_CACHE["https://e.com/1"]["file_id"] == "V1")
    check("cached_guest_result builds result",
          type(bot.cached_guest_result("https://e.com/1", "r1")).__name__ ==
          "InlineQueryResultCachedVideo")
    check("cached_guest_result miss is None",
          bot.cached_guest_result("https://e.com/none", "r1") is None)
    bot.remember_file("https://x.com/someone/status/999?s=20", sent)
    check("x links share one cache key", "x:999" in bot.FILE_CACHE)
    check("x link variants hit the cache",
          bot.cached_guest_result("https://twitter.com/other/status/999", "r2") is not None)
    bot.FILE_CACHE.clear()


class DeliverBot(FakeBot):
    """Fake bot covering every API the background guest delivery path uses."""

    def __init__(self, pv_fails=()):
        super().__init__()
        self.pv_fails = set(pv_fails)     # chats whose upload would raise Forbidden
        self.sent = []                    # (chat_id, kind) — must stay EMPTY
        self.media_groups = []            # (chat_id, media) — albums, if any
        self.text_edits = []              # (text, inline_message_id)
        self.media_edits = []             # (media, inline_message_id)
        self.markup_edits = []            # inline_message_id

    async def edit_message_text(self, text, **kw):
        self.text_edits.append((text, kw.get("inline_message_id")))
        return True

    async def edit_message_media(self, media, **kw):
        self.media_edits.append((media, kw.get("inline_message_id"),
                                 kw.get("reply_markup")))
        return True

    async def edit_message_reply_markup(self, **kw):
        self.markup_edits.append(kw.get("inline_message_id"))
        return True

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, "text"))
        return SimpleNamespace(text=text)

    async def _blocked(self, chat_id):
        if chat_id in self.pv_fails:
            raise Forbidden("bot can't initiate conversation with a user")

    async def send_video(self, chat_id, video=None, caption=None, **kw):
        await self._blocked(chat_id)
        self.sent.append((chat_id, "video"))
        return SimpleNamespace(video=SimpleNamespace(file_id=f"VID{chat_id}"),
                               photo=None, audio=None, document=None,
                               caption=caption)

    async def send_document(self, chat_id, document=None, caption=None, **kw):
        await self._blocked(chat_id)
        self.sent.append((chat_id, "document"))
        return SimpleNamespace(document=SimpleNamespace(file_id=f"DOC{chat_id}"),
                               video=None, photo=None, audio=None,
                               caption=caption)

    async def send_media_group(self, chat_id, media, **kw):
        await self._blocked(chat_id)
        self.sent.append((chat_id, "album"))
        self.media_groups.append((chat_id, list(media)))
        return [SimpleNamespace(photo=[SimpleNamespace(file_id=f"PH{i}")],
                                video=None, audio=None, document=None,
                                caption=None)
                for i in range(len(media))]


def test_no_pv_delivery_helpers():
    """Regression guards for the bug: guest content must never hit a PV."""
    src = open(bot.__file__, encoding="utf-8").read()
    check("_guest_send_pv removed", not hasattr(bot, "_guest_send_pv"))
    check("_msg_file_id removed", not hasattr(bot, "_msg_file_id"))
    check("no PV-upload helper in source", "_guest_send_pv" not in src)
    check("no owner-PV fallback in source", "owner pv (fallback)" not in src)
    check("resolution stays side-effect free (_guest_fetch never sends)",
          "send_media_group(chat_id" not in src.split("def _guest_fetch")[1].split("async def _handle_guest")[0])


def test_guest_delivery():
    bot.GUEST_LAST.clear()
    bot.FILE_CACHE.clear()
    bot.GUEST_INFLIGHT.clear()
    bot.GUEST_DELIVER = True
    orig_fetch = bot._guest_fetch
    orig_ids = bot.GUEST_ALLOWED_IDS
    base = "https://example.com/"

    async def scenario():
        # --- A) video resolved as a PUBLIC URL: upgrade only, zero sends ----
        url = base + "a"
        bot._guest_fetch = lambda u, n: {"kind": "video",
                                         "url": "https://cdn.example/a.mp4",
                                         "width": 1280, "height": 720,
                                         "duration": 12, "caption": "cap"}
        fake = DeliverBot()
        await bot._handle_guest(mk_update(f"@xdbot {url}"), SimpleNamespace(bot=fake))
        check("A: exactly one guest reply", len(fake.calls) == 1)
        kb = fake.calls[0][1].reply_markup
        check("A: deep-link button still posted", "start=g_" in kb.inline_keyboard[0][0].url)
        tasks = list(bot._GUEST_TASKS)
        check("A: delivery task spawned", len(tasks) == 1)
        if tasks:
            await tasks[0]
        check("A: progress edit on the inline reply",
              fake.text_edits and "آماده" in fake.text_edits[0][0])
        check("A: NOTHING sent to any chat", not fake.sent)
        check("A: inline reply upgraded to video",
              len(fake.media_edits) == 1 and fake.media_edits[0][1] == "im1")
        media = fake.media_edits[0][0]
        check("A: upgrade carries the public URL",
              type(media).__name__ == "InputMediaVideo"
              and media.media == "https://cdn.example/a.mp4"
              and media.supports_streaming is True)
        check("A: deep-link button kept as fallback", not fake.markup_edits)
        check("A: file_id NOT cached (nothing was uploaded)",
              url not in bot.FILE_CACHE)
        check("A: inflight marker released", not bot.GUEST_INFLIGHT)
        check("A: no task left behind", not bot._GUEST_TASKS)

        # --- B) a stranger guest: the bug — must NEVER reach a private chat -
        url = base + "b"
        bot.GUEST_ALLOWED_IDS = {777}
        bot.GUEST_LAST.clear()
        bot._guest_fetch = lambda u, n: {"kind": "video",
                                         "url": "https://cdn.example/b.mp4",
                                         "width": 0, "height": 0,
                                         "duration": 0, "caption": "cap"}
        fake = DeliverBot(pv_fails={777, bot.ALLOWED_USER_ID})
        await bot._handle_guest(mk_update(f"@xdbot {url}", uid=777),
                                SimpleNamespace(bot=fake))
        tasks = list(bot._GUEST_TASKS)
        if tasks:
            await tasks[0]
        check("B: no send to the guest's chat", not any(c == 777 for c, _ in fake.sent))
        check("B: no send to the admin's chat (the bug)",
              not any(c == bot.ALLOWED_USER_ID for c, _ in fake.sent))
        check("B: nothing sent at all", not fake.sent)
        check("B: guest reply still upgraded", len(fake.media_edits) == 1)
        bot.GUEST_ALLOWED_IDS = orig_ids

        # --- C) X photo post: first photo by URL, album kept behind the link -
        url = base + "c"
        bot.GUEST_LAST.clear()
        bot.FILE_CACHE.clear()
        bot._guest_fetch = lambda u, n: {"kind": "photo",
                                         "url": "https://pbs.example/1.jpg",
                                         "caption": "pics"}
        fake = DeliverBot()
        await bot._handle_guest(mk_update(f"@xdbot {url}"), SimpleNamespace(bot=fake))
        tasks = list(bot._GUEST_TASKS)
        if tasks:
            await tasks[0]
        check("C: album NOT sent to any chat", not fake.sent)
        check("C: inline reply upgraded to a photo",
              len(fake.media_edits) == 1 and
              type(fake.media_edits[0][0]).__name__ == "InputMediaPhoto")
        check("C: photo uses the public URL",
              fake.media_edits[0][0].media == "https://pbs.example/1.jpg")
        check("C: deep-link button kept (full album)", not fake.markup_edits)

        # --- D) resolution failure is reported in the guest chat ------------
        url = base + "d"
        bot.GUEST_LAST.clear()
        bot._guest_fetch = lambda u, n: {"error": "boom"}
        fake = DeliverBot()
        await bot._handle_guest(mk_update(f"@xdbot {url}"), SimpleNamespace(bot=fake))
        tasks = list(bot._GUEST_TASKS)
        if tasks:
            await tasks[0]
        check("D: error surfaced in the inline reply",
              any("boom" in t for t, _ in fake.text_edits))
        check("D: no bogus upload", not fake.sent)
        check("D: reply not replaced by media", not fake.media_edits)
        check("D: deep-link button kept", not fake.markup_edits)

        # --- E) a second mention of the same URL does not double-resolve ----
        url = base + "e"
        bot.GUEST_LAST.clear()
        bot.GUEST_INFLIGHT.add(bot.cache_key(url))
        fake = DeliverBot()
        await bot._handle_guest(mk_update(f"@xdbot {url}"), SimpleNamespace(bot=fake))
        check("E: reply still posted", len(fake.calls) == 1)
        check("E: no second delivery while in flight", not bot._GUEST_TASKS)
        bot.GUEST_INFLIGHT.discard(bot.cache_key(url))

        # --- F) text-only X post: text shown inline, nothing sent ------------
        url = base + "f"
        bot.GUEST_LAST.clear()
        bot.FILE_CACHE.clear()
        bot._guest_fetch = lambda u, n: {"kind": "text", "caption": "just text"}
        fake = DeliverBot()
        await bot._handle_guest(mk_update(f"@xdbot {url}"), SimpleNamespace(bot=fake))
        tasks = list(bot._GUEST_TASKS)
        if tasks:
            await tasks[0]
        check("F: text posted inline",
              any("just text" in t for t, _ in fake.text_edits))
        check("F: nothing sent to a chat", not fake.sent)
        check("F: no media edit for text", not fake.media_edits)

    run(scenario())

    bot._guest_fetch = orig_fetch
    bot.GUEST_ALLOWED_IDS = orig_ids
    bot.GUEST_DELIVER = False
    bot.GUEST_INFLIGHT.clear()
    bot.FILE_CACHE.clear()


def test_guest_carousel_album():
    """Every slide must reach the chat that asked — inside ONE message.

    Telegram accepts exactly one answer per guest query (a second attempt is
    rejected as an invalid/expired query) and a guest chat id is NOT
    addressable with the normal Bot API, so an album can never be posted
    there. The reply therefore becomes a single still grid image holding all
    the slides (no GIF, no video) and the deep-link button must stay attached
    to every media edit — dropping it is what made the private-chat route
    undiscoverable. If the grid cannot be built, slide 1 is shown with the
    slide count instead. Single-item posts stay exactly as they were.
    """
    bot.GUEST_LAST.clear()
    bot.FILE_CACHE.clear()
    bot.GUEST_INFLIGHT.clear()
    bot.GUEST_DELIVER = True
    orig_fetch = bot._guest_fetch
    orig_ids = bot.GUEST_ALLOWED_IDS
    orig_stills = bot._mosaic_stills
    orig_compose = bot._compose_mosaic
    orig_publish = bot.publish_public_file
    base = "https://example.com/"

    def work(n, caption="post text"):
        return {"kind": "photo",
                "url": "https://cdn.example/0.jpg",
                "items": [{"type": "photo",
                           "url": f"https://cdn.example/{i}.jpg"}
                          for i in range(n)],
                "caption": caption}

    calls = {"stills": 0}

    def fake_stills(items, tmpdir):
        calls["stills"] += 1
        return [os.path.join(tmpdir, f"{i}.jpg") for i in range(len(items))]

    def fake_compose(stills, out):
        open(out, "wb").write(b"JPEGGRID")
        return True

    def fake_publish(path):
        return "https://pub.example/mosaic.jpg", "mosaic.jpg"

    async def drain():
        for t in list(bot._GUEST_TASKS):
            await t

    async def scenario():
        # --- G) 3 slides: one grid image in the reply, button attached
        url = base + "g"
        bot.GUEST_LAST.clear()
        bot.GUEST_ALLOWED_IDS = {777, bot.ALLOWED_USER_ID}
        bot._guest_fetch = lambda u, n: work(3)
        bot._mosaic_stills = fake_stills
        bot._compose_mosaic = fake_compose
        bot.publish_public_file = fake_publish
        fake = DeliverBot()
        await bot._handle_guest(mk_update(f"@xdbot {url}", uid=777),
                                SimpleNamespace(bot=fake))
        await drain()
        check("G: one guest reply", len(fake.calls) == 1)
        check("G: no album pushed anywhere", not fake.media_groups)
        check("G: nothing sent to any chat (mention or not)", not fake.sent)
        check("G: admin chat never targeted",
              not any(c == bot.ALLOWED_USER_ID for c, _ in fake.sent))
        check("G: reply upgraded to the grid image",
              len(fake.media_edits) == 1
              and fake.media_edits[0][0].media
              == "https://pub.example/mosaic.jpg")
        check("G: grid edit keeps the deep-link button",
              fake.media_edits[0][2] is not None)
        cap = fake.media_edits[0][0].caption or ""
        check("G: caption counts the slides", "3 اسلاید" in cap)
        check("G: caption points at the deep-link button", "پیوی" in cap)
        check("G: caption keeps the post text", "post text" in cap)
        check("G: no markup edit needed (button travels with the media)",
              not fake.markup_edits)
        bot.GUEST_ALLOWED_IDS = orig_ids

        # --- H) the grid cannot be built: slide 1 + count + button
        url = base + "h"
        bot.GUEST_LAST.clear()
        bot._guest_fetch = lambda u, n: work(4, caption="cap")
        bot._compose_mosaic = lambda s, o: False
        fake = DeliverBot()
        await bot._handle_guest(mk_update(f"@xdbot {url}"),
                                SimpleNamespace(bot=fake))
        await drain()
        check("H: no album when the grid fails", not fake.media_groups)
        check("H: slide 1 upgraded inline",
              len(fake.media_edits) == 1
              and fake.media_edits[0][0].media == "https://cdn.example/0.jpg")
        check("H: slide-1 edit keeps the deep-link button",
              fake.media_edits[0][2] is not None)
        cap = fake.media_edits[0][0].caption or ""
        check("H: caption says how many slides", "4 اسلاید" in cap)
        check("H: caption keeps the post text", "cap" in cap)
        check("H: deep-link button kept", not fake.markup_edits)

        # --- I) a single-item post never builds a grid
        url = base + "i"
        bot.GUEST_LAST.clear()
        bot._guest_fetch = lambda u, n: work(1)
        bot._compose_mosaic = fake_compose
        before = calls["stills"]
        fake = DeliverBot()
        await bot._handle_guest(mk_update(f"@xdbot {url}"),
                                SimpleNamespace(bot=fake))
        await drain()
        check("I: single slide does not build a grid",
              calls["stills"] == before)
        check("I: single slide sends nothing", not fake.sent)
        check("I: single slide upgraded inline", len(fake.media_edits) == 1)
        check("I: single slide edit keeps the button",
              fake.media_edits[0][2] is not None)
        check("I: no slide-count notice on a single item",
              "اسلاید" not in (fake.media_edits[0][0].caption or ""))

        # --- J) source guards: no chat-addressed send, button never dropped
        src = open(bot.__file__, encoding="utf-8").read()
        deliver_src = src.split("async def _guest_deliver")[1].split(
            "async def _handle_guest")[0]
        check("J: _guest_deliver never calls send_media_group",
              "send_media_group" not in deliver_src)
        check("J: _guest_deliver never calls send_photo/video",
              "send_photo(" not in deliver_src
              and "send_video(" not in deliver_src)
        check("J: _guest_deliver never targets a chat id",
              "send_message(" not in deliver_src)
        edits = src.split("async def _guest_upgrade")[1].split(
            "async def _guest_deliver")[0]
        check("J: every inline media edit carries the button",
              edits.count("reply_markup=reply_markup") >= 2)

    run(scenario())

    bot._guest_fetch = orig_fetch
    bot.GUEST_ALLOWED_IDS = orig_ids
    bot._mosaic_stills = orig_stills
    bot._compose_mosaic = orig_compose
    bot.publish_public_file = orig_publish
    bot.GUEST_DELIVER = False
    bot.GUEST_INFLIGHT.clear()
    bot.FILE_CACHE.clear()


def test_multi_user():
    orig_file, orig_extra, orig_env = bot.USERS_FILE, dict(bot.EXTRA_USERS), set(bot.ENV_EXTRA_IDS)
    bot.USERS_FILE = os.path.join(tempfile.mkdtemp(prefix="xd-users-"), "users.json")
    bot.EXTRA_USERS.clear()
    bot.ENV_EXTRA_IDS = set()
    try:
        check("admin alone at first", bot.allowed_ids() == {OWNER})
        check("add user", bot.add_extra_user(111, "Ali"))
        check("panel user is allowed", 111 in bot.allowed_ids())
        check("duplicate add rejected", not bot.add_extra_user(111))
        check("users.json created", os.path.isfile(bot.USERS_FILE))
        with open(bot.USERS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        check("users.json shape", data["users"]["111"]["name"] == "Ali")

        bot.EXTRA_USERS.clear()
        bot.EXTRA_USERS.update(bot._load_extra_users())
        check("users.json reloads", bot.EXTRA_USERS.get(111) == "Ali")

        upd_owner = SimpleNamespace(effective_user=SimpleNamespace(id=OWNER))
        upd_user = SimpleNamespace(effective_user=SimpleNamespace(id=111))
        upd_stranger = SimpleNamespace(effective_user=SimpleNamespace(id=999))
        check("is_owner is admin-only",
              bot.is_owner(upd_owner) and not bot.is_owner(upd_user))
        check("is_allowed covers panel users",
              bot.is_allowed(upd_user) and not bot.is_allowed(upd_stranger))
        check("guest_allowed follows allowed_ids",
              bot.guest_allowed(111) and not bot.guest_allowed(999))
        check("guest_allowed(None) is False", bot.guest_allowed(None) is False)

        bot.ENV_EXTRA_IDS = {222}
        check("env ids allowed", 222 in bot.allowed_ids())
        check("env id is not owner", not bot.is_owner(
            SimpleNamespace(effective_user=SimpleNamespace(id=222))))
        bot.ENV_EXTRA_IDS = set()

        check("remove user", bot.remove_extra_user(111))
        check("removed from allowed", 111 not in bot.allowed_ids())
        check("admin never removable", not bot.remove_extra_user(OWNER))
        check("unknown never removable", not bot.remove_extra_user(12345))

        bot.EXTRA_USERS.clear()
        bot.EXTRA_USERS[333] = ""
        check("empty name tolerated", 333 in bot.allowed_ids())
        with open(bot.USERS_FILE, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        check("corrupt users.json yields empty dict", bot._load_extra_users() == {})
    finally:
        bot.USERS_FILE = orig_file
        bot.EXTRA_USERS.clear()
        bot.EXTRA_USERS.update(orig_extra)
        bot.ENV_EXTRA_IDS = orig_env


def mk_cmd(uid, text="/panel", args=None, reply_to=None):
    """Build (update, ctx, message) for a command handler test."""
    msg = SimpleNamespace(text=text, reply_to_message=reply_to, replies=[])

    async def reply_text(t, **kw):
        msg.replies.append(t)
        return SimpleNamespace(text=t)

    msg.reply_text = reply_text
    upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=uid, full_name="N", username="u"),
        effective_message=msg,
        message=msg,
    )
    return upd, SimpleNamespace(args=args or []), msg


def mk_cb(uid, data):
    """Build (update, answered, message) for a callback handler test."""
    state = {"text": None}
    msg = SimpleNamespace(replies=[])

    async def answer(text=None, show_alert=False, **kw):
        state["text"] = text

    async def reply_text(t, **kw):
        msg.replies.append(t)

    async def edit_text(t, **kw):
        msg.replies.append(t)

    msg.reply_text = reply_text
    msg.edit_text = edit_text
    q = SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid),
                       message=msg, answer=answer)
    upd = SimpleNamespace(callback_query=q,
                          effective_user=SimpleNamespace(id=uid),
                          effective_message=msg,
                          message=msg)
    return upd, state, msg


def test_panel():
    orig_file, orig_extra, orig_env = bot.USERS_FILE, dict(bot.EXTRA_USERS), set(bot.ENV_EXTRA_IDS)
    orig_await = dict(bot.AWAIT_ADD)
    bot.USERS_FILE = os.path.join(tempfile.mkdtemp(prefix="xd-panel-"), "users.json")
    bot.EXTRA_USERS.clear()
    bot.ENV_EXTRA_IDS = set()
    bot.AWAIT_ADD.clear()
    try:
        # --- /whoami is open to everyone -----------------------------------
        upd, ctx, msg = mk_cmd(999, "/whoami")
        run(bot.cmd_whoami(upd, ctx))
        check("whoami shows the id", "999" in msg.replies[-1])
        check("whoami flags missing access", "دسترسی نداری" in msg.replies[-1])

        upd, ctx, msg = mk_cmd(OWNER, "/whoami")
        run(bot.cmd_whoami(upd, ctx))
        check("whoami admin role", "مدیر اصلی" in msg.replies[-1])

        # --- /panel is admin-only ------------------------------------------
        upd, ctx, msg = mk_cmd(999, "/panel")
        run(bot.cmd_panel(upd, ctx))
        check("panel denied for stranger", "🔒" in msg.replies[-1])

        upd, ctx, msg = mk_cmd(OWNER, "/panel")
        run(bot.cmd_panel(upd, ctx))
        check("panel opens for admin", "پنل مدیریت" in msg.replies[-1])

        # --- /add with an id argument --------------------------------------
        upd, ctx, msg = mk_cmd(OWNER, "/add", args=["123456", "Sam"])
        run(bot.cmd_add(upd, ctx))
        check("add grants access", 123456 in bot.allowed_ids())
        check("add stores the name", bot.EXTRA_USERS.get(123456) == "Sam")
        check("add confirmed", any("✅" in r for r in msg.replies))
        check("users.json written by /add", os.path.isfile(bot.USERS_FILE))

        upd, ctx, msg = mk_cmd(OWNER, "/add", args=["123456"])
        run(bot.cmd_add(upd, ctx))
        check("duplicate add rejected", any("از قبل" in r for r in msg.replies))

        upd, ctx, msg = mk_cmd(OWNER, "/add", args=["not-a-number"])
        run(bot.cmd_add(upd, ctx))
        check("bad id reported", any("نامعتبر" in r for r in msg.replies))

        # --- /add without args waits for a typed id ------------------------
        upd, ctx, msg = mk_cmd(OWNER, "/add")
        run(bot.cmd_add(upd, ctx))
        check("add awaits an id", bot.AWAIT_ADD.get(OWNER) == "add")
        check("await prompt shown", any("شناسه" in r for r in msg.replies))

        waiting = mk_plain(OWNER, "654321")
        check("await filter matches while waiting",
              bot.AwaitPanelInput().check_update(waiting) is True)
        check("await filter ignores other users",
              bot.AwaitPanelInput().check_update(mk_plain(888, "654321")) is not True)
        check("await filter ignores commands",
              bot.AwaitPanelInput().check_update(mk_plain(OWNER, "/cancel")) is not True)
        check("await filter ignores guest mentions",
              bot.AwaitPanelInput().check_update(
                  mk_plain(OWNER, "654321", guest=True)) is not True)

        bad = mk_await(OWNER, "hello")
        run(bot.on_await_input(bad, SimpleNamespace(bot=None)))
        check("non-id input keeps waiting", bot.AWAIT_ADD.get(OWNER) == "add")
        check("non-id input prompts again",
              any("❌" in r for r in bad.message.replies))

        run(bot.on_await_input(mk_await(OWNER, "654321"), SimpleNamespace(bot=None)))
        check("await input adds the user", 654321 in bot.allowed_ids())
        check("await state cleared", OWNER not in bot.AWAIT_ADD)

        # --- a pasted link cancels the await and falls through -------------
        upd, ctx, msg = mk_cmd(OWNER, "/add")
        run(bot.cmd_add(upd, ctx))
        check("await re-armed", bot.AWAIT_ADD.get(OWNER) == "add")
        link_upd = mk_await(OWNER, "https://example.com/v")
        run(bot.on_await_input(link_upd, SimpleNamespace(bot=None)))
        check("link cancels await", OWNER not in bot.AWAIT_ADD)
        check("link cancel announced",
              any("لغو" in r for r in link_upd.message.replies))

        # --- /del -----------------------------------------------------------
        upd, ctx, msg = mk_cmd(OWNER, "/del", args=["123456"])
        run(bot.cmd_del(upd, ctx))
        check("del revokes access", 123456 not in bot.allowed_ids())
        check("del confirmed", any("✅" in r for r in msg.replies))

        upd, ctx, msg = mk_cmd(OWNER, "/del", args=[str(OWNER)])
        run(bot.cmd_del(upd, ctx))
        check("admin never removable via /del",
              any("مدیر اصلی" in r for r in msg.replies))

        # --- strangers cannot manage users ---------------------------------
        upd, ctx, msg = mk_cmd(999, "/add", args=["1"])
        run(bot.cmd_add(upd, ctx))
        check("stranger cannot /add",
              any("🔒" in r for r in msg.replies) and 1 not in bot.allowed_ids())
        upd, ctx, msg = mk_cmd(999, "/del", args=["1"])
        run(bot.cmd_del(upd, ctx))
        check("stranger cannot /del", any("🔒" in r for r in msg.replies))
        upd, ctx, msg = mk_cmd(999, "/users")
        run(bot.cmd_users(upd, ctx))
        check("stranger cannot /users", any("🔒" in r for r in msg.replies))

        # --- /cancel --------------------------------------------------------
        upd, ctx, msg = mk_cmd(OWNER, "/add")
        run(bot.cmd_add(upd, ctx))
        upd, ctx, msg = mk_cmd(OWNER, "/cancel")
        run(bot.cmd_cancel(upd, ctx))
        check("cancel clears await", OWNER not in bot.AWAIT_ADD)
        check("cancel confirms", any("لغو" in r for r in msg.replies))

        # --- /add by replying to the user's message ------------------------
        rep = SimpleNamespace(from_user=SimpleNamespace(
            id=777001, is_bot=False, full_name="Rey"))
        upd, ctx, msg = mk_cmd(OWNER, "/add", reply_to=rep)
        run(bot.cmd_add(upd, ctx))
        check("reply-to adds the sender", 777001 in bot.allowed_ids())
        check("reply-to stores the name", bot.EXTRA_USERS.get(777001) == "Rey")

        # --- panel callbacks ------------------------------------------------
        upd, state, msg = mk_cb(OWNER, "adm:add")
        run(bot.on_panel_cb(upd, SimpleNamespace(bot=None)))
        check("callback arms add", bot.AWAIT_ADD.get(OWNER) == "add")
        bot.AWAIT_ADD.clear()

        upd, state, msg = mk_cb(999, "adm:add")
        run(bot.on_panel_cb(upd, SimpleNamespace(bot=None)))
        check("callback is admin-only",
              state["text"] is not None and "🔒" in state["text"])

        upd, state, msg = mk_cb(OWNER, "adm:users")
        run(bot.on_panel_cb(upd, SimpleNamespace(bot=None)))
        check("callback lists users", any("پنل" in r for r in msg.replies))

        upd, state, msg = mk_cb(OWNER, "adm:status")
        run(bot.on_panel_cb(upd, SimpleNamespace(bot=None)))
        check("callback shows status", any("وضعیت" in r for r in msg.replies))

        upd, state, msg = mk_cb(OWNER, "adm:refresh")
        run(bot.on_panel_cb(upd, SimpleNamespace(bot=None)))
        check("callback refreshes users.json", "✅" in (state["text"] or ""))

        upd, state, msg = mk_cb(OWNER, "adm:del:111")
        run(bot.on_panel_cb(upd, SimpleNamespace(bot=None)))
        check("callback deletes by id", any("✅" in r for r in msg.replies)
              or any("نیست" in r for r in msg.replies))

        upd, state, msg = mk_cb(OWNER, "adm:del")
        run(bot.on_panel_cb(upd, SimpleNamespace(bot=None)))
        check("callback del without id awaits", bot.AWAIT_ADD.get(OWNER) == "del")
        bot.AWAIT_ADD.clear()

        # --- status / panel text --------------------------------------------
        bot.EXTRA_USERS[111] = "Ali"
        bot.ENV_EXTRA_IDS = {555}
        text = bot.panel_text()
        check("panel_text lists users", "111" in text and "Ali" in text)
        check("panel_text lists env ids", "555" in text)
        st = bot.status_text()
        check("status_text counts users", "کاربران مجاز" in st)
        check("status_text counts env ids", "کاربران env: 1" in st)
        bot.ENV_EXTRA_IDS = set()
    finally:
        bot.USERS_FILE = orig_file
        bot.EXTRA_USERS.clear()
        bot.EXTRA_USERS.update(orig_extra)
        bot.ENV_EXTRA_IDS = orig_env
        bot.AWAIT_ADD.clear()
        bot.AWAIT_ADD.update(orig_await)


def test_media_posts():
    """Instagram carousel + YouTube community post parsing and album sending."""
    # --- URL routing patterns -------------------------------------------
    m = bot.YT_POST_RE.search("https://www.youtube.com/post/Ugkx5QH9-Xr0EWb")
    check("YT post regex matches /post/", bool(m) and m.group(1).startswith("Ugkx"))
    m = bot.IG_POST_RE.search("https://www.instagram.com/p/DZu7Q-gm3Ms/")
    check("IG post regex matches /p/", bool(m) and m.group(1) == "DZu7Q-gm3Ms")
    check("IG reel stays on the video flow",
          not bot.IG_POST_RE.search("https://www.instagram.com/reel/ABC123/"))

    # --- magic-byte sniffing --------------------------------------------
    tmp = tempfile.mkdtemp()
    jpg = os.path.join(tmp, "a.jpg")
    with open(jpg, "wb") as fh:
        fh.write(b"\xff\xd8\xff\xe0" + b"0" * 12)
    png = os.path.join(tmp, "b.png")
    with open(png, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n" + b"0" * 8)
    webp = os.path.join(tmp, "c.webp")
    with open(webp, "wb") as fh:
        fh.write(b"RIFF\x00\x00\x00\x00WEBP" + b"0" * 4)
    mp4 = os.path.join(tmp, "d.mp4")
    with open(mp4, "wb") as fh:
        fh.write(b"\x00\x00\x00\x20ftypisom" + b"0" * 4)
    check("sniff jpeg as photo", bot._sniff_kind(jpg) == "photo")
    check("sniff png as photo", bot._sniff_kind(png) == "photo")
    check("sniff webp as photo", bot._sniff_kind(webp) == "photo")
    check("sniff mp4 as video", bot._sniff_kind(mp4) == "video")

    # --- Instagram carousel metadata (fake yt-dlp JSON) ------------------
    fake_info = {
        "_type": "playlist", "description": "carousel cap", "uploader": "Creator",
        "entries": [
            {"id": "img", "ext": None, "thumbnail": "https://cdn.example/i.jpg"},
            {"id": "vid", "ext": "mp4", "url": "https://cdn.example/fallback.mp4",
             "formats": [
                 {"url": "https://cdn.example/v1080.mp4", "vcodec": "vp09",
                  "height": 1350, "tbr": 1000},
                 {"url": "https://cdn.example/v720.mp4", "vcodec": "avc1.4d",
                  "height": 720, "tbr": 800},
                 {"url": "https://cdn.example/a.m4a", "vcodec": "none",
                  "acodec": "mp4a.40.5", "tbr": 7},
             ]},
        ],
    }
    orig_json = bot._ytdlp_json
    bot._ytdlp_json = lambda u: fake_info
    try:
        items, cap, author = bot.fetch_ig_items("https://instagram.com/p/X/")
    finally:
        bot._ytdlp_json = orig_json
    check("IG carousel yields image + video", [i["type"] for i in items] == ["photo", "video"])
    check("IG image uses the full thumbnail",
          items[0]["url"] == "https://cdn.example/i.jpg")
    check("IG video prefers H.264", items[1]["url"] == "https://cdn.example/v720.mp4")
    check("IG video keeps the DASH audio track",
          items[1].get("audio_url") == "https://cdn.example/a.m4a")
    check("IG caption from the post", cap == "carousel cap" and author == "Creator")

    fake_prog = {
        "_type": "playlist", "description": "p", "uploader": "C",
        "entries": [{
            "id": "v", "ext": "mp4", "url": "https://cdn.example/fallback.mp4",
            "formats": [
                {"format_id": "0", "url": "https://cdn.example/prog.mp4",
                 "vcodec": None, "acodec": None},
                {"format_id": "dash-1", "url": "https://cdn.example/dash.mp4",
                 "vcodec": "vp09", "height": 1350, "tbr": 1000},
                {"format_id": "dash-a", "url": "https://cdn.example/a.m4a",
                 "vcodec": "none", "acodec": "mp4a.40.5", "tbr": 7},
            ]}]}
    bot._ytdlp_json = lambda u: fake_prog
    try:
        prog_items, _, _ = bot.fetch_ig_items("https://instagram.com/p/X/")
    finally:
        bot._ytdlp_json = orig_json
    check("IG prefers progressive H.264+AAC",
          prog_items[0]["url"] == "https://cdn.example/prog.mp4")
    check("IG progressive needs no extra audio mux",
          "audio_url" not in prog_items[0])

    # --- YouTube community post (fake post page) ------------------------
    post = {
        "backstagePostRenderer": {
            "authorText": {"runs": [{"text": "MrBeast"}]},
            "contentText": {"runs": [{"text": "World Cup was fun"}]},
            "backstageAttachment": {"postMultiImageRenderer": {"images": [
                {"backstageImageRenderer": {"image": {"thumbnails": [
                    {"url": "https://yt3.ggpht.com/a=s4000-c-fcrop64=1,00-rw-nd-v1",
                     "width": 4000, "height": 4000}]}}},
                {"backstageImageRenderer": {"image": {"thumbnails": [
                    {"url": "https://yt3.ggpht.com/b=s3024-c-fcr",
                     "width": 3024, "height": 3024}]}}},
            ]}},
        }
    }
    html = ("<html><script>var ytInitialData = "
            + json.dumps({"contents": post}) + ";</script></html>").encode()

    class FakeResp:
        def __init__(self, data):
            self.data = data
        def read(self):
            return self.data
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    orig_open = bot.urllib.request.urlopen
    bot.urllib.request.urlopen = lambda req, timeout=0: FakeResp(html)
    try:
        images, text, author = bot.fetch_yt_post("Ugkx5QH9")
    finally:
        bot.urllib.request.urlopen = orig_open
    check("YT post finds all images", len(images) == 2)
    check("YT post text", text == "World Cup was fun")
    check("YT post author", author == "MrBeast")
    check("YT image requested as JPEG (s2048)",
          all(i["url"].endswith("=s2048") for i in images))

    # --- album chunking: 10 per media group, leftover as single ----------
    paths = []
    for i in range(11):
        p = os.path.join(tmp, f"m{i:02d}.jpg")
        with open(p, "wb") as fh:
            fh.write(b"\xff\xd8\xff\xe0" + b"0" * 12)
        paths.append(p)

    class AlbumBot:
        def __init__(self):
            self.groups = []
            self.singles = []
        async def send_media_group(self, chat_id, media):
            self.groups.append(len(media))
            return [SimpleNamespace(photo=[SimpleNamespace(file_id="p")],
                                    video=None, caption=None) for _ in media]
        async def send_photo(self, chat_id, photo=None, caption=None):
            self.singles.append(("photo", caption))
            return SimpleNamespace(photo=[SimpleNamespace(file_id="p")],
                                   video=None, caption=caption)
        async def send_video(self, chat_id, video=None, caption=None, **kw):
            self.singles.append(("video", caption))
            return SimpleNamespace(photo=None, video=SimpleNamespace(file_id="v"),
                                   caption=caption)

    ab = AlbumBot()
    items = [{"path": p, "type": "photo"} for p in paths]
    sent = run(bot._send_media_album(SimpleNamespace(bot=ab), 1, items, "cap"))
    check("album chunks at 10", ab.groups == [10])
    check("album leftover sent as one photo",
          ab.singles == [("photo", None)])
    check("album returns every sent message", len(sent) == 11)

    # --- handle_link routes both new post types -------------------------
    calls = []
    orig_yt, orig_ig, orig_dl = bot.do_yt_post, bot.do_ig_post, bot.do_download

    async def fake_yt(update, ctx, pid, user_caption=""):
        calls.append(("yt", pid))

    async def fake_ig(update, ctx, url, user_caption=""):
        calls.append(("ig", url))

    async def fake_dl(update, ctx, url, quality, **kw):
        calls.append(("dl", url))

    bot.do_yt_post, bot.do_ig_post, bot.do_download = fake_yt, fake_ig, fake_dl
    orig_mode = bot.MODES.get(OWNER)
    bot.MODES[OWNER] = "quick"
    try:
        upd = mk_plain(OWNER, "https://www.youtube.com/post/UgkxABC")
        run(bot.handle_link(upd, SimpleNamespace(), upd.message.text))
        upd = mk_plain(OWNER, "https://www.instagram.com/p/ABC123/")
        run(bot.handle_link(upd, SimpleNamespace(), upd.message.text))
        upd = mk_plain(OWNER, "https://www.instagram.com/reel/ABC123/")
        run(bot.handle_link(upd, SimpleNamespace(), upd.message.text))
    finally:
        bot.do_yt_post, bot.do_ig_post, bot.do_download = orig_yt, orig_ig, orig_dl
        if orig_mode is None:
            bot.MODES.pop(OWNER, None)
        else:
            bot.MODES[OWNER] = orig_mode
    check("handle_link routes YouTube post", ("yt", "UgkxABC") in calls)
    check("handle_link routes Instagram /p/",
          ("ig", "https://www.instagram.com/p/ABC123/") in calls)
    check("handle_link keeps reels on the video flow",
          any(c[0] == "dl" for c in calls))


def test_guest_x_work_direct():
    """X guest work must carry direct=True so the disk fallback fetches the
    twimg CDN URL itself and never feeds an x.com URL to yt-dlp (403 /
    'No video could be found in this tweet' on a datacenter IP)."""
    orig = (bot.x_media_items, bot.x_thread_media_items, bot.x_tweet_caption,
            bot.x_self_reply_continuation, bot.fetch_x_tweet)
    try:
        bot.x_thread_media_items = lambda tid: []
        bot.x_tweet_caption = lambda tid: "cap"
        bot.x_self_reply_continuation = lambda tid: []
        bot.x_media_items = lambda tid: [
            {"type": "photo", "url": "https://pbs/p1.jpg"}]
        bot.fetch_x_tweet = lambda tid: {"tweet": {"text": "cap", "media": {}}}
        wp = bot._guest_fetch("https://x.com/u/status/123", "")
        check("X photo guest work is direct", wp.get("direct") is True)

        bot.x_media_items = lambda tid: []
        bot.fetch_x_tweet = lambda tid: {"tweet": {"text": "main", "media": {
            "all": [{"type": "video",
                     "formats": [{"url": "https://video/v-480.mp4",
                                  "container": "mp4", "bitrate": 500000,
                                  "height": 480}]}]}}}
        wv = bot._guest_fetch("https://x.com/u/status/123", "")
        check("X video guest work is direct",
              wv.get("kind") == "video" and wv.get("direct") is True)

        bot.x_media_items = lambda tid: []
        bot.fetch_x_tweet = lambda tid: {"tweet": {
            "text": "main", "media": {},
            "quote": {"type": "status", "id": "999", "text": "q",
                      "author": {"screen_name": "qq"},
                      "media": {"all": [{"type": "photo",
                                         "url": "https://pbs/q.jpg"}]}}}}
        wq = bot._guest_fetch("https://x.com/u/status/123", "")
        check("X quote photo guest work is direct",
              wq.get("kind") == "photo" and wq.get("direct") is True)
    finally:
        (bot.x_media_items, bot.x_thread_media_items, bot.x_tweet_caption,
         bot.x_self_reply_continuation, bot.fetch_x_tweet) = orig
    src = open(bot.__file__, encoding="utf-8").read()
    disk = src.split("async def _guest_disk_deliver", 1)[1].split(
        "async def _guest_deliver", 1)[0]
    check("guest disk deliver guards X URLs from yt-dlp",
          disk.count("X_URL_RE.search(source") == 2)


def test_x_links_never_hit_ytdlp():
    """X URLs (even with /mp3) must go through do_x_photos, never yt-dlp,
    which fails on X with 403 / 'no video' on datacenter IPs."""
    calls = {"dx": [], "yt": []}

    async def fake_dx(update, ctx, tid, user_caption=""):
        calls["dx"].append((tid, user_caption))

    async def fake_yt(update, ctx, url, quality, user_caption=""):
        calls["yt"].append(url)

    orig = (bot.rate_gate, bot.is_allowed, bot.do_x_photos, bot.run_ytdlp)
    try:
        bot.rate_gate = _noop_rate_gate
        bot.is_allowed = lambda update: True
        bot.do_x_photos = fake_dx
        bot.run_ytdlp = fake_yt
        for text in ("/mp3 https://x.com/u/status/2135295932367597951",
                     "https://x.com/u/status/2135295932367597951"):
            run(bot.handle_link(mk_plain(bot.ALLOWED_USER_ID, text),
                                FakeBot(), text))
    finally:
        bot.rate_gate, bot.is_allowed, bot.do_x_photos, bot.run_ytdlp = orig
    check("do_x_photos called for both", calls["dx"] == [
        ("2135295932367597951", "/mp3 https://x.com/u/status/2135295932367597951"),
        ("2135295932367597951", "https://x.com/u/status/2135295932367597951")])
    check("run_ytdlp never called for X links", calls["yt"] == [])


def test_x_slides_and_usage_limits():
    """X slide posts must keep EVERY media item, and limits must do their math."""
    # --- ordered media: photos and videos in the post's own order --------
    tweet = {"media": {"all": [
        {"type": "photo", "url": "https://pbs/p1.jpg"},
        {"type": "video", "url": "https://video/v1.mp4",
         "duration": 5.0, "width": 1280, "height": 720,
         "variants": [
             {"url": "https://video/v1-320.mp4", "content_type": "video/mp4",
              "bitrate": 100000},
             {"url": "https://video/v1-720.mp4", "content_type": "video/mp4",
              "bitrate": 200000},
         ]},
        {"type": "photo", "url": "https://pbs/p2.jpg"},
    ]}}
    items = bot._x_items_from_tweet(tweet)
    check("X slides keep post order",
          [i["type"] for i in items] == ["photo", "video", "photo"])
    check("X slide urls preserved",
          [i["url"] for i in items] == [
              "https://pbs/p1.jpg", "https://video/v1.mp4", "https://pbs/p2.jpg"])
    check("X video variants parsed", len(items[1]["variants"]) == 2)
    check("X video duration kept", items[1]["duration"] == 5.0)

    # `media.all` uses `formats` (not `variants`); keep the mp4 renditions only
    vfmt = bot._x_items_from_tweet({"media": {"all": [
        {"type": "video", "url": "https://video/v.mp4", "duration": 3,
         "formats": [
             {"url": "https://video/v.m3u8", "container": "m3u8"},
             {"url": "https://video/v-480.mp4", "container": "mp4",
              "bitrate": 500000},
         ]}]}})
    check("X `formats` mapped to mp4 variants",
          [v["url"] for v in vfmt[0]["variants"]]
          == ["https://video/v-480.mp4"])

    # older payloads have no `all`; photos/videos are separate arrays
    fallback = bot._x_items_from_tweet({"media": {
        "photos": [{"url": "https://pbs/a.jpg"}],
        "videos": [{"url": "https://video/b.mp4"}],
    }})
    check("X photos+videos fallback works",
          [i["type"] for i in fallback] == ["photo", "video"])

    # --- guest fetch announces all slides (mosaic path) ------------------
    orig_media = bot.x_media_items
    orig_thread = bot.x_thread_media_items
    orig_cap = bot.x_tweet_caption
    orig_self = bot.x_self_reply_continuation
    try:
        bot.x_media_items = lambda tid: items
        bot.x_thread_media_items = lambda tid: []
        bot.x_tweet_caption = lambda tid: "cap"
        bot.x_self_reply_continuation = lambda tid: []
        work = bot._guest_fetch("https://x.com/u/status/123", "")
        check("guest X multi carries every slide",
              len(work.get("items") or []) == 3)
        check("guest X reply shows the first slide",
              work.get("url") == "https://pbs/p1.jpg")
        bot.x_media_items = lambda tid: [items[0]]
        single = bot._guest_fetch("https://x.com/u/status/123", "")
        # A single photo still carries its slide list so a quote can ride
        # along as an extra mosaic cell.
        check("guest X single carries one item for the quote path",
              len(single.get("items") or []) == 1)
        check("guest X single reply shows the slide",
              single.get("url") == "https://pbs/p1.jpg")

        # Main post photos AND quote photos → quote rides as our screenshot
        # card (quote_card flag); caption stays the main post text only.
        orig_fx2 = bot.fetch_x_tweet
        try:
            bot.x_media_items = lambda tid: items
            bot.x_tweet_caption = lambda tid: "main text"
            bot.fetch_x_tweet = lambda tid: {"tweet": {
                "text": "main text", "media": {},
                "quote": {"type": "status", "id": "777",
                          "text": "quote text",
                          "author": {"screen_name": "qq"},
                          "media": {"photos": [
                              {"url": "https://pbs/q.jpg"}]}}}}
            both = bot._guest_fetch("https://x.com/u/status/123", "")
            check("both-photo post flags quote_card",
                  both.get("quote_card") is True)
            check("both-photo post caption is main text only",
                  both.get("caption") == "main text")
        finally:
            bot.fetch_x_tweet = orig_fx2

        # Quote whose post is a thread (رشتو): the quoted author's
        # continuation slides join the quote's items for the mosaic.
        bot.x_media_items = lambda tid: []
        bot.x_tweet_caption = lambda tid: "main text"
        bot.fetch_x_tweet = lambda tid: {"tweet": {
            "text": "main text", "media": {},
            "quote": {"type": "status", "id": "888",
                      "text": "quote text",
                      "author": {"screen_name": "pegs_POV"},
                      "media": {"all": [{"type": "photo",
                                         "url": "https://pbs/q1.jpg"}]}}}}
        bot.x_thread_media_items = lambda tid: (
            [{"type": "photo", "url": "https://pbs/q2.jpg"},
             {"type": "photo", "url": "https://pbs/q3.jpg"}]
            if tid == "888" else [])
        qt = bot._guest_fetch("https://x.com/u/status/123", "")
        check("quote thread photos all collected",
              [i["url"] for i in (qt.get("items") or [])]
              == ["https://pbs/q1.jpg", "https://pbs/q2.jpg",
                  "https://pbs/q3.jpg"])
        check("quote thread post is a photo mosaic",
              qt.get("kind") == "photo" and qt.get("quote_shown") is True)
        bot.x_thread_media_items = lambda tid: []

        # Main post has NO media but its QUOTE carries a video → send the
        # quote's video, caption = quote text + "\n--\n" + main text.
        orig_fx = bot.fetch_x_tweet
        try:
            bot.x_media_items = lambda tid: []
            bot.x_thread_media_items = lambda tid: []
            bot.x_tweet_caption = lambda tid: "This song screams Reiner."
            bot.fetch_x_tweet = lambda tid: {"tweet": {
                "text": "This song screams Reiner.", "media": {},
                "quote": {"type": "status", "id": "999",
                          "text": "a character so well written",
                          "author": {"screen_name": "rue_story"},
                          "media": {"all": [{
                              "type": "video", "url": "https://video/q.mp4",
                              "width": 1280, "height": 720, "duration": 47.9,
                              "formats": [{"url": "https://video/q-720.mp4",
                                           "container": "mp4",
                                           "bitrate": 2176000}]}]}}}}
            qw = bot._guest_fetch("https://x.com/u/status/123", "")
            check("quote-only media post is a video",
                  qw.get("kind") == "video")
            check("quote video url used",
                  qw.get("url") == "https://video/q-720.mp4")
            check("main caption then -- then fenced quote with author",
                  qw.get("caption")
                  == "This song screams Reiner.\n--\n```\n@rue_story\n"
                     "a character so well written\n```")
            # Quote with NO media at all → our rendered card image + main
            # caption; if rendering/publishing fails, X's OG card URL.
            bot.fetch_x_tweet = lambda tid: {"tweet": {
                "text": "آره ولی این دیسه پر بود", "media": {},
                "quote": {"type": "status", "id": "555",
                          "text": "انارهاتون رو Dune کردید؟",
                          "author": {"screen_name": "kihulk"},
                          "media": {}}}}
            bot.x_tweet_caption = lambda tid: "آره ولی این دیسه پر بود"
            orig_render = bot.render_quote_card
            orig_pub = bot.publish_public_file
            orig_cleanup = bot.schedule_public_cleanup
            try:
                bot.render_quote_card = lambda q, p: False
                cw = bot._guest_fetch("https://x.com/u/status/123", "")
                check("text-only quote falls back to X post card image",
                      cw.get("kind") == "photo"
                      and cw.get("url")
                      == "https://jf.x.com/images/post/555.png")
                check("post card carries the main caption",
                      cw.get("caption") == "آره ولی این دیسه پر بود")
                bot.render_quote_card = lambda q, p: True
                bot.publish_public_file = lambda p: (
                    "https://pub.example/xdmedia/card.png", "card.png")
                bot.schedule_public_cleanup = lambda *a, **k: None
                cw = bot._guest_fetch("https://x.com/u/status/123", "")
                check("text-only quote uses rendered card image",
                      cw.get("url")
                      == "https://pub.example/xdmedia/card.png")
            finally:
                bot.render_quote_card = orig_render
                bot.publish_public_file = orig_pub
                bot.schedule_public_cleanup = orig_cleanup
        finally:
            bot.fetch_x_tweet = orig_fx
    finally:
        bot.x_media_items = orig_media
        bot.x_thread_media_items = orig_thread
        bot.x_tweet_caption = orig_cap
        bot.x_self_reply_continuation = orig_self

    # --- downloader keeps good slides when one rendition is broken -------
    tmp = tempfile.mkdtemp(prefix="xd-slides-")
    orig_photo, orig_video = bot._fetch_x_photo, bot._fetch_x_video_item

    def fake_photo(url, d, i):
        p = os.path.join(d, f"{i:02d}.jpg")
        with open(p, "wb") as fh:
            fh.write(b"\xff\xd8\xff\xe0" + b"0" * 8)
        return p

    def fake_video(it, d, i):
        p = os.path.join(d, f"{i:02d}.mp4")
        with open(p, "wb") as fh:
            fh.write(b"\x00\x00\x00\x20ftypisom" + b"0" * 4)
        return p

    try:
        bot._fetch_x_photo = fake_photo
        bot._fetch_x_video_item = fake_video
        got, failed = bot.download_x_items(items, tmp)
    finally:
        bot._fetch_x_photo, bot._fetch_x_video_item = orig_photo, orig_video
    check("X downloader returns every slide", len(got) == 3 and failed == 0)
    check("X downloader keeps slide kinds",
          [g["type"] for g in got] == ["photo", "video", "photo"])

    # --- album group refusal falls back to per-item sends ----------------
    class FallbackBot:
        def __init__(self):
            self.groups = []
            self.singles = []

        async def send_media_group(self, chat_id, media):
            self.groups.append(len(media))
            raise BadRequest("can't parse inputmedia")

        async def send_photo(self, chat_id, photo=None, caption=None):
            self.singles.append(("photo", caption))
            return SimpleNamespace(photo=[SimpleNamespace(file_id="p")],
                                   video=None, caption=caption)

        async def send_video(self, chat_id, video=None, caption=None, **kw):
            self.singles.append(("video", caption))
            return SimpleNamespace(photo=None, video=SimpleNamespace(file_id="v"),
                                   caption=caption)

    fb = FallbackBot()
    sent = run(bot._send_media_album(
        SimpleNamespace(bot=fb), 1, got[:3], "cap"))
    check("album falls back to single sends", len(sent) == 3)
    check("album fallback captions only the first item",
          fb.singles[0][1] == "cap"
          and all(c is None for _, c in fb.singles[1:]))

    # --- usage engine + per-user limits ----------------------------------
    state_dir = tempfile.mkdtemp(prefix="xd-limits-")
    orig_usage, orig_limits = bot.USAGE, bot.LIMITS
    orig_ufile, orig_lfile = bot.USAGE_FILE, bot.LIMITS_FILE
    orig_attempts = dict(bot._ATTEMPTS)
    orig_running = dict(bot._RUNNING)
    bot.USAGE_FILE = os.path.join(state_dir, "usage.json")
    bot.LIMITS_FILE = os.path.join(state_dir, "limits.json")
    bot.USAGE = {"users": {}}
    bot.LIMITS = {"users": {}}
    bot._ATTEMPTS.clear()
    bot._RUNNING.clear()
    uid = 424242
    now = time.time()
    try:
        check("new users default to off", bot.preset_of(uid) == "off")
        check("no limit lets the request through", bot.rate_status(uid)[0])
        check("byte formatter", bot.fmt_bytes(5 * 1024 * 1024) == "5.0 MB")
        check("wait formatter", bot.fmt_wait(90) == "1د 30ث")

        bot.set_limit(uid, "medium")
        lim = bot.get_limit(uid)
        check("preset is stored", bot.preset_of(uid) == "medium")
        check("medium caps",
              lim == {"hour": 5, "day": 15, "mb_day": 150, "cooldown": 30})

        bot.note_attempt(uid)
        ok, why, retry = bot.rate_status(uid)
        check("cooldown blocks an instant retry", not ok and retry > 0)
        check("cooldown message is Persian", "صبر" in why)

        bot._ATTEMPTS[bot._ukey(uid)] = [now - 10] * 5
        ok, why, retry = bot.rate_status(uid)
        check("hourly cap blocks the 6th request", not ok and retry > 0)

        bot._ATTEMPTS.clear()
        bot.record_usage(uid, "video", 5 * 1024 * 1024)
        n, b = bot.usage_window(uid, 3600)
        check("record_usage logs a delivery", n == 1 and b == 5 * 1024 * 1024)
        check("one delivery is still under the caps", bot.rate_status(uid)[0])

        for _ in range(14):
            bot.record_usage(uid, "video", 1)
        ok, why, _ = bot.rate_status(uid)
        check("daily count cap blocks at 15", not ok and "سقف روزانه" in why)

        bot.USAGE = {"users": {}}
        bot.record_usage(uid, "video", 150 * 1024 * 1024)
        ok, why, _ = bot.rate_status(uid)
        check("daily MB budget blocks at 150MB", not ok and "MB" in why)

        bot.USAGE = {"users": {}}
        bot._ATTEMPTS.clear()
        bot._RUNNING[bot._ukey(uid)] = 1
        ok, why, _ = bot.rate_status(uid)
        check("one download at a time per user", not ok and "در جریان" in why)
        bot._RUNNING.clear()

        bot.set_limit(uid, "custom",
                      {"hour": 3, "day": 4, "mb_day": 5, "cooldown": 6})
        check("custom caps are stored",
              bot.get_limit(uid) == {"hour": 3, "day": 4,
                                     "mb_day": 5, "cooldown": 6}
              and bot.preset_of(uid) == "custom")

        bot.set_limit(uid, "off")
        check("off removes the limit", bot.get_limit(uid) is None)

        bot.set_limit(bot.ALLOWED_USER_ID, "strict")
        check("main admin is exempt by default",
              bot.get_limit(bot.ALLOWED_USER_ID) is None)

        check("usage detail renders", "مصرف" in bot.usage_detail_text(uid))
        summary = bot.usage_summary_text()
        check("usage summary renders",
              "آمار مصرف" in summary)
        check("usage summary includes disk status",
              "💾 دیسک:" in summary and "آزاد از" in summary)
        disk = bot.disk_report_text()
        check("disk report renders", "وضعیت دیسک" in disk)
        check("disk report shows free space, not used as free",
              "آزاد از" in disk and "استفاده‌شده" in disk)
        check("disk brief line has downloads size",
              "downloads:" in bot._disk_brief_line())
    finally:
        bot.USAGE, bot.LIMITS = orig_usage, orig_limits
        bot.USAGE_FILE, bot.LIMITS_FILE = orig_ufile, orig_lfile
        bot._ATTEMPTS.clear()
        bot._ATTEMPTS.update(orig_attempts)
        bot._RUNNING.clear()
        bot._RUNNING.update(orig_running)
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(state_dir, ignore_errors=True)


def test_stats_command_handling():
    # /stats must survive a missing bot_command entity (leading space/paste)
    # and always produce a reply.
    raw = mk_plain(OWNER, " /stats")
    check("raw /stats has no command entity", not raw.message.entities)
    check("RawStatsCommand catches /stats without entity",
          bot.RawStatsCommand().filter(raw))
    check("RawStatsCommand ignores other commands",
          not bot.RawStatsCommand().filter(mk_plain(OWNER, "/start")))

    msg = {
        "message_id": 11,
        "date": 1700000000,
        "chat": {"id": OWNER, "type": "private"},
        "from": {"id": OWNER, "is_bot": False, "first_name": "Owner"},
        "text": "/stats",
        "entities": [{"type": "bot_command", "offset": 0, "length": 6}],
    }
    cmd = Update.de_json({"update_id": 78, "message": msg}, BOT)
    handler = bot.CommandHandler("stats", bot.cmd_stats)
    orig_bot_user = getattr(BOT, "_bot_user", None)
    BOT._bot_user = SimpleNamespace(username="xdbot")
    try:
        check("CommandHandler still matches normal /stats",
              bool(handler.check_update(cmd)))
    finally:
        BOT._bot_user = orig_bot_user

    captured = []

    class FakeMsg:
        text = " /stats"

        async def reply_text(self, text, **kw):
            captured.append(text)

    fake_msg = FakeMsg()
    upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=OWNER),
        effective_chat=SimpleNamespace(id=OWNER),
        effective_message=fake_msg,
        message=fake_msg,
    )

    async def scenario():
        await bot.cmd_stats(upd, SimpleNamespace(args=None))
        check("/stats replies with the usage summary",
              len(captured) == 1 and "آمار مصرف" in captured[0])
        captured.clear()
        orig_dir = bot.DOWNLOAD_DIR
        empty = tempfile.mkdtemp(prefix="xd_disk_")
        try:
            bot.DOWNLOAD_DIR = empty
            await bot.cmd_stats(upd, SimpleNamespace(args=["disk"]))
        finally:
            bot.DOWNLOAD_DIR = orig_dir
            shutil.rmtree(empty, ignore_errors=True)
        check("/stats disk replies with the disk report",
              len(captured) == 1 and "وضعیت دیسک" in captured[0])

    run(scenario())


def test_quote_state():
    check("no quote", bot._quote_state({}) == ("none", None))
    check("plain tweet", bot._quote_state({"text": "hi"}) == ("none", None))
    tomb = {"type": "tombstone", "reason": "deleted", "id": "1",
            "url": "https://x.com/i/status/1"}
    st, qq = bot._quote_state({"quote": tomb})
    check("tombstone is unavailable", st == "unavailable" and qq is tomb)
    okq = {"author": {"screen_name": "ali", "name": "Ali"},
           "text": "بگفت paixو", "media": {"photos": []}}
    st, qq = bot._quote_state({"quote": okq})
    check("usable quote is ok", st == "ok" and qq is okq)
    check("empty stub is unavailable",
          bot._quote_state({"quote": {"author": {}, "text": ""}})[0]
          == "unavailable")
    check("unknown type is unavailable",
          bot._quote_state({"quote": {"type": "unknown"}})[0]
          == "unavailable")


def test_quote_helpers():
    # quote text + "--" + main text; the MAIN caption always survives the
    # Telegram 1024-char caption cap, even for long note-tweet quotes.
    long_q = "x" * 2000
    joined = bot._quote_main_caption(long_q, "MAIN TEXT")
    check("long quote keeps the main caption",
          joined.startswith("MAIN TEXT\n--\n"))
    check("long quote caption fits telegram cap", len(joined) <= 1024)
    check("long quote text trimmed with ellipsis",
          joined.endswith("…\n```") and "```\nx" in joined)
    check("quote join short",
          bot._quote_main_caption("Q", "M") == "M\n--\n```\nQ\n```")
    check("quote join puts author inside the box",
          bot._quote_main_caption("Q", "M", "@ali")
          == "M\n--\n```\n@ali\nQ\n```")
    check("quote join without quote",
          bot._quote_main_caption("", "M") == "M")
    check("quote join without main",
          bot._quote_main_caption("Q", "") == "```\nQ\n```")
    check("quote caption @handle",
          bot._quote_caption({"author": {"screen_name": "ali",
                                           "name": "Ali"}}) == "نقل قول از @ali")
    check("quote caption name only",
          bot._quote_caption({"author": {"name": "آقا urgent"}}) ==
          "نقل قول از آقا urgent")
    check("quote caption none", bot._quote_caption(None) == "نقل قول")
    note = bot._quote_text_note(
        {"author": {"screen_name": "ali", "name": "Ali"},
         "text": "متن نقل قول"})
    check("guest note names the author", "@ali" in note)
    check("guest note carries the quote text", "متن نقل قول" in note)
    check("guest note fences the quote text", "```\nمتن نقل قول\n```" in note)
    check("pillow helper reports ready", bot._ensure_pillow() is True)
    check("caption html wraps fences in <pre>",
          bot._caption_html("```\nQ\n```\n--\nM") == "<pre>\nQ\n</pre>\n--\nM")
    check("caption html escapes markup outside fence",
          bot._caption_html("a < b") == "a &lt; b")
    check("caption html closes a truncated fence",
          bot._caption_html("```\nQ") == "<pre>\nQ</pre>")
    check("caption html keeps None", bot._caption_html(None) is None)
    check("guest note never points at PV", "پیوی" not in note)
    check("guest note with empty quote text",
          bot._quote_text_note({"author": {"screen_name": "ali"},
                                "text": ""}) ==
          "↪️ این پست نقل قول از @ali دارد")
    check("unavailable note",
          "موجود نیست" in bot._quote_text_note(None))
    check("append note", bot._quote_append("base", "add") == "base\n\nadd")
    check("append to empty", bot._quote_append(None, "add") == "add")


def test_guest_mosaic_includes_quote():
    """Photos + quote in guest mode => quote card becomes a mosaic cell.
    Works for a SINGLE photo too (quote rides as the 2nd cell)."""
    orig_fetch, orig_stills, orig_compose, orig_publish, orig_qcard = (
        bot._guest_fetch, bot._mosaic_stills, bot._compose_mosaic,
        bot.publish_public_file, bot.fetch_quote_card)
    orig_render = bot.render_quote_card
    try:
        bot.GUEST_DELIVER = True
        bot.GUEST_ALLOWED_IDS = {777, bot.ALLOWED_USER_ID}

        def fake_fetch_card(quote, out_path):
            open(out_path, "wb").write(b"QJPEG")
            return True

        def fake_compose(stills, out):
            open(out, "wb").write(b"JPEGGRID")
            return True

        def fake_publish(path):
            return "https://pub.example/mosaic.jpg", "mosaic.jpg"

        bot._compose_mosaic = fake_compose
        bot.publish_public_file = fake_publish
        bot.fetch_quote_card = fake_fetch_card

        quote = {"id": "1946729843485508000",
                 "author": {"screen_name": "ali", "name": "Ali"},
                 "text": "سلام% unおめでとう",
                 "media": {"all": [{
                     "type": "photo", "id": "1946729826708242432",
                     "url": "https://pbs.twimg.com/media/GwQsdpKaQAA5CBK.jpg?name=orig"}]}}

        def fake_render(quote, out_path):
            seen_render.append(out_path)
            open(out_path, "wb").write(b"PNGRENDER")
            return True

        seen_render = []

        def scenario(n_photos, label, caption="متن پست اصلی"):
            seen = {}
            bot._guest_fetch = lambda u, n: {
                "kind": "photo", "url": "https://cdn.example/0.jpg",
                "items": [{"type": "photo",
                           "url": f"https://cdn.example/{i}.jpg"}
                          for i in range(n_photos)],
                "caption": caption,
                "qstate": "ok", "quote": quote, "quote_card": True,
            }

            def fake_stills(items, tmpdir):
                seen["n"] = len(items)
                return [os.path.join(tmpdir, f"{i}.jpg")
                        for i in range(len(items))]

            def fake_compose2(stills, out):
                seen["compose_stills"] = list(stills)
                open(out, "wb").write(b"JPEGGRID")
                return True

            bot._mosaic_stills = fake_stills
            bot._compose_mosaic = fake_compose2
            bot.render_quote_card = fake_render
            seen_card = []
            bot.fetch_quote_card = lambda q, p: seen_card.append(p) or False
            fake = DeliverBot()
            bot.GUEST_LAST.clear()
            bot.GUEST_INFLIGHT.clear(); bot.FILE_CACHE.clear()

            async def run_scenario():
                await bot._handle_guest(
                    mk_update("@xdbot https://example.com/m", uid=777),
                    SimpleNamespace(bot=fake))
                for t in list(bot._GUEST_TASKS):
                    await t

            run(run_scenario())
            check(f"{label}: rendered quote card became a cell",
                  any(str(p).endswith("quote.png")
                      for p in seen.get("compose_stills", [])))
            check(f"{label}: quote raw photos not used as a cell",
                  not seen_card)
            check(f"{label}: main slides kept", seen.get("n") == n_photos)
            check(f"{label}: media edit has inline id",
                  any(m[2] is not None for m in fake.media_edits))
            got = fake.media_edits[0][0].caption if fake.media_edits else None
            if caption:
                check(f"{label}: caption is the main post text only",
                      got == caption)
            else:
                check(f"{label}: empty caption stays empty", got is None)

        scenario(2, "multi-photo quote")
        scenario(1, "single-photo quote")
        scenario(2, "no-caption quote", caption="")
    finally:
        bot._guest_fetch = orig_fetch
        bot._mosaic_stills = orig_stills
        bot._compose_mosaic = orig_compose
        bot.publish_public_file = orig_publish
        bot.fetch_quote_card = orig_qcard
        bot.render_quote_card = orig_render
        bot.GUEST_DELIVER = False
        bot.GUEST_INFLIGHT.clear(); bot.FILE_CACHE.clear()


def test_guest_video_quote_note():
    """Guest video + quote => caption carries the quote note; no quote =>
    'unavailable' note."""
    orig_fetch = bot._guest_fetch
    try:
        bot.GUEST_DELIVER = True
        bot.GUEST_ALLOWED_IDS = {777, bot.ALLOWED_USER_ID}

        async def scenario(qstate, qquote, needle):
            bot.GUEST_LAST.clear()
            bot._guest_fetch = lambda u, n: {
                "kind": "video", "url": "https://cdn.example/v.mp4",
                "width": 1280, "height": 720, "duration": 10,
                "caption": "متن پست اصلی", "qstate": qstate,
                **({"quote": qquote} if qquote is not None else {})}
            fake = DeliverBot()
            await bot._handle_guest(mk_update("@xdbot https://example.com/v",
                                              uid=777),
                                    SimpleNamespace(bot=fake))
            for t in list(bot._GUEST_TASKS):
                await t
            joined = " ".join((m.caption or "") for m, _, _ in fake.media_edits)
            check(f"guest video caption quote note ({needle})",
                  needle in joined)
            check(f"guest video single inline edit ({needle})",
                  len(fake.media_edits) == 1)
            if fake.media_edits:
                m0 = fake.media_edits[0][0]
                check(f"guest video caption parsed as HTML ({needle})",
                      getattr(m0, "parse_mode", None) == "HTML")
                check(f"guest video caption above media ({needle})",
                      getattr(m0, "show_caption_above_media", None) is True)
            if needle == "نقل قول از @ali":
                check("guest video caption carries the quote text",
                      "نقل قول ex" in joined)
                check("guest video caption has no PV pointer",
                      "پیوی" not in joined)

        okq = {"author": {"screen_name": "ali", "name": "Ali"},
               "text": "نقل قول ex", "media": {"all": []}}
        run(scenario("ok", okq, "نقل قول از @ali"))
        run(scenario("unavailable", None, "موجود نیست"))
    finally:
        bot._guest_fetch = orig_fetch
        bot.GUEST_DELIVER = False
        bot.GUEST_INFLIGHT.clear(); bot.FILE_CACHE.clear()


def test_app_wiring():
    app = bot.Application.builder().token("123456:ABCDEF").build()
    if bot.GUEST_MODE:
        app.add_handler(bot.MessageHandler(bot.GuestUpdateFilter(), bot.on_guest), group=-1)
    groups = sorted(app.handlers)
    check("guest handler in group -1", groups and groups[0] == -1)
    check("guest handler registered", any(
        isinstance(h, bot.MessageHandler) for h in app.handlers[-1]))


def test_start_redeem():
    bot.GUEST_TOKENS.clear()
    captured = {}

    async def fake_handle(update, ctx, text):
        captured["text"] = text

    class FakeMsg:
        async def reply_text(self, text, **kw):
            captured.setdefault("msgs", []).append(text)

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=OWNER),
        message=FakeMsg(),
        effective_chat=SimpleNamespace(id=OWNER),
    )
    token = bot.new_guest_token("https://e.com/z", "my note", OWNER)
    orig = bot.handle_link
    bot.handle_link = fake_handle
    try:
        run(bot.start(update, SimpleNamespace(args=[token])))
    finally:
        bot.handle_link = orig
    check("start passes url to handle_link", captured.get("text", "").startswith("https://e.com/z"))
    check("start keeps the note", "my note" in captured.get("text", ""))

    captured.clear()
    run(bot.start(update, SimpleNamespace(args=["g_expired"])))
    check("expired token is reported", "منقضی" in " ".join(captured.get("msgs", [])))


def test_start_gate_for_strangers():
    """A user without access gets their numeric id so they can ask for it."""
    captured = []

    class FakeMsg:
        async def reply_text(self, text, **kw):
            captured.append(text)

    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=424242),
        message=FakeMsg(),
        effective_chat=SimpleNamespace(id=424242),
    )
    run(bot.start(update, SimpleNamespace(args=[])))
    check("stranger start blocked", bool(captured) and "🔒" in captured[0])
    check("stranger start reveals the id", "424242" in captured[0])
    check("stranger start points at the admin", "مدیر" in captured[0])


def test_x_video_duration_integer():
    """fxtwitter hands over a FLOAT duration -> Telegram replied 400.

    "Can't parse inputmedia: field "duration" must be a valid number" killed
    every X-video delivery (inline upgrade and public bridge alike). The
    duration/width/height sent to Telegram must be plain integers.
    """
    check("_media_int coerces a float", bot._media_int(7.105) == 7)
    check("_media_int passes an int", bot._media_int(12) == 12)
    check("_media_int coerces a numeric string", bot._media_int("7.105") == 7)
    check("_media_int omits zero", bot._media_int(0) is None)
    check("_media_int omits None", bot._media_int(None) is None)
    check("_media_int omits junk", bot._media_int("n/a") is None)

    async def scenario():
        fake = DeliverBot()
        work = {"kind": "video",
                "url": "https://video.twimg.com/amplify_video/1/vid/avc1/x.mp4",
                "source_url": "https://x.com/u/status/2128579278413451328",
                "width": 1280, "height": 592, "duration": 7.105,
                "caption": "cap"}
        await bot._guest_upgrade(SimpleNamespace(bot=fake), "im1", work,
                                 reply_markup="MARKUP")
        check("X video reply upgraded", len(fake.media_edits) == 1)
        m, imid, markup = fake.media_edits[0]
        check("payload duration is an int",
              type(m.to_dict().get("duration")) is int)
        check("payload width is an int", type(m.to_dict().get("width")) is int)
        check("payload height is an int",
              type(m.to_dict().get("height")) is int)
        check("duration keeps its value", m.to_dict()["duration"] == 7)
        check("zero dimensions are omitted, not sent as 0",
              bot._media_int(0) is None)
        check("the deep-link button survives", markup == "MARKUP")
        # unknown/absent duration must not appear in the payload at all
        work2 = dict(work, duration=None, width=None, height=None)
        fake2 = DeliverBot()
        await bot._guest_upgrade(SimpleNamespace(bot=fake2), "im2", work2)
        d = fake2.media_edits[0][0].to_dict()
        check("absent duration stays absent",
              "duration" not in d and "width" not in d and "height" not in d)

    run(scenario())


def test_auto_quality_fallback():
    """A 90MB stream must be re-fetched at a lower quality, not refused.

    Telegram caps uploads at 50MB. The bot has to walk the quality down by
    itself (guest reply, private-chat download, X video) instead of telling
    the user to go pick a lower quality again.
    """
    check("ladder under Best starts at 1080p",
          bot.quality_ladder("Best")[:2] == ["1080p", "720p"])
    check("ladder under 720p",
          bot.quality_ladder("720p") == ["480p", "360p", "240p", "144p"])
    check("ladder under 480p", bot.quality_ladder("480p") == ["360p", "240p", "144p"])
    check("lowest quality has no ladder", bot.quality_ladder("144p") == [])
    check("unknown quality falls back safely",
          bot.quality_ladder("??") == ["480p", "360p", "240p", "144p"])

    orig_resolve, orig_yt, orig_head = (bot._resolve_stream_url,
                                         bot._yt_stream_url,
                                         bot._url_content_length)
    orig_fetch = bot._guest_fetch
    tried, links = [], {}

    def fake_yt(url, fmt):
        tried.append(fmt)
        link = "https://cdn.example/s%d.mp4" % len(tried)
        links[link] = fmt
        return link, None, ""

    sizes = {}

    def fake_head(url):
        return sizes.get(links.get(url))

    steps = [fmt for fmt, _q in bot.GUEST_STREAM_STEPS]
    try:
        # --- A) best rendition is 90MB -> a capped step (30MB) is chosen
        bot._yt_stream_url, bot._url_content_length = fake_yt, fake_head
        sizes.update({steps[0]: 90 << 20,     # best/bestvideo
                      steps[1]: 60 << 20,     # compound <=720
                      steps[2]: 30 << 20})    # compound <=480  (fits)
        link, size, err, qual = bot._resolve_stream_url(
            "https://example.com/watch?v=1")
        check("auto-downgrade: no error raised", err is None)
        check("auto-downgrade: stepped past the oversized renditions",
              steps[1] in tried and steps[2] in tried)
        check("auto-downgrade: returned the rendition that fits",
              links.get(link) == steps[2])
        check("auto-downgrade: reports the fitted size", size == 30 << 20)
        check("auto-downgrade: under the 50MB cap", size < 50 << 20)
        check("auto-downgrade: reports the matching quality preset",
              qual == "480p")
        check("auto-downgrade: never walks past the fitting step",
              steps[3] not in tried)

        # --- B) every rendition is over the cap: the smallest goes downstream
        #         so the DOWNLOAD ladder can re-fetch it at a lower quality
        tried.clear()
        sizes.update({fmt: 200 << 20 for fmt in steps})
        link, size, err, qual = bot._resolve_stream_url(
            "https://example.com/watch?v=1")
        check("all-too-big: no refusal, the smallest is offered",
              link is not None and err is None and size > 50 << 20)
        check("all-too-big: every step was attempted",
              len(tried) == len(steps))

        # --- C) size unknown -> keep the old behaviour (first link wins)
        tried.clear()
        bot._url_content_length = lambda u: None
        link, size, err, qual = bot._resolve_stream_url(
            "https://example.com/watch?v=1")
        check("unknown size: first stream accepted",
              err is None and link is not None and size == 0)
        check("unknown size: only one resolution run", len(tried) == 1)

        # --- D) yt-dlp failing outright still reports the right message
        bot._yt_stream_url = lambda u, f: (None, "timeout", "")
        link, size, err, qual = bot._resolve_stream_url("https://example.com/x")
        check("timeout keeps the timeout message",
              link is None and err == bot._STREAM_ERRS["timeout"])
        bot._yt_stream_url = lambda u, f: (None, "process",
                                           "ERROR: Sign in <you're not a bot>")
        link, size, err, qual = bot._resolve_stream_url("https://example.com/x")
        check("unresolvable link reports the parse error",
              link is None and err.startswith(bot._STREAM_ERRS["process"]))
        check("parse error includes escaped yt-dlp detail",
              "<pre>" in err and "Sign in" in err and "<you" not in err)

        # --- D2) an HLS manifest (no measurable size) is only a last resort:
        #         a real mp4 with a known size wins over it
        tried.clear()
        sizes.clear()
        links.clear()

        def half_manifest(url, fmt):
            tried.append(fmt)
            if fmt == steps[0]:
                return "https://cdn.example/master.m3u8", None, ""
            link = "https://cdn.example/%d.mp4" % len(tried)
            links[link] = fmt
            return link, None, ""

        bot._yt_stream_url = half_manifest
        bot._url_content_length = lambda u: sizes.get(links.get(u))
        sizes.update({steps[1]: 20 << 20})
        link, size, err, qual = bot._resolve_stream_url(
            "https://example.com/watch?v=1")
        check("manifest deferred: real mp4 preferred",
              (link or "").endswith(".mp4") and size == 20 << 20)

        # --- D3) manifest-only source: fall back after two probes, no stall
        tried.clear()

        def only_manifest(url, fmt):
            tried.append(fmt)
            return "https://cdn.example/master.m3u8", None, ""

        bot._yt_stream_url = only_manifest
        link, size, err, qual = bot._resolve_stream_url(
            "https://example.com/watch?v=1")
        check("manifest-only: manifest used as last resort",
              (link or "").endswith(".m3u8") and err is None and qual == "Best")
        check("manifest-only: gives up after two probes",
              len(tried) == 2)

        # --- D4) an IP-locked manifest (YouTube) stops after ONE probe — the
        #         download path applies the 50MB cap on the real file anyway
        tried.clear()

        def locked_manifest(url, fmt):
            tried.append(fmt)
            return ("https://manifest.googlevideo.com/api/manifest/"
                    "hls_playlist/x.m3u8", None, "")

        bot._yt_stream_url = locked_manifest
        link, size, err, qual = bot._resolve_stream_url(
            "https://youtube.com/shorts/x")
        check("ip-locked manifest: used immediately, no extra probes",
              (link or "").endswith(".m3u8") and len(tried) == 1
              and err is None and qual == "Best")

        # --- E) _guest_fetch hands the fitted stream to the reply
        bot._yt_stream_url, bot._url_content_length = fake_yt, fake_head
        sizes.clear()
        bot._resolve_stream_url = lambda u: (
            "https://cdn.example/fit.mp4", 42 << 20, None, "720p")
        work = bot._guest_fetch("https://example.com/watch?v=2", "")
        check("guest fetch uses the size-fitted stream",
              work.get("kind") == "video"
              and (work.get("url") or "").endswith("fit.mp4"))
        check("guest fetch passes the fitted quality on",
              work.get("quality") == "720p")
        bot._resolve_stream_url = lambda u: (None, 0, "پست پیدا نشد.", None)
        work = bot._guest_fetch("https://example.com/watch?v=3", "")
        check("guest fetch propagates the size refusal",
              bool(work.get("error")))
    finally:
        bot._resolve_stream_url, bot._yt_stream_url = orig_resolve, orig_yt
        bot._url_content_length, bot._guest_fetch = orig_head, orig_fetch


def test_oversize_download_ladder():
    """A 90MB guest file is re-fetched lower — never refused with a complaint.

    The old code stopped at the size check ("فایل 90MB است ... روی دکمه بزن
    تا با کیفیت پایین‌تر بیاد") and made the user ask again. Now the download
    walks down quality_ladder(start) until the file fits, and only then
    publishes it.
    """
    orig_ytdlp = bot.run_ytdlp
    orig_pub = bot.publish_public_file
    orig_sched = bot.schedule_public_cleanup
    tmp = tempfile.mkdtemp(prefix="xd_ladder_")
    calls, notes = [], []

    def fake_ytdlp(url, quality, audio_only):
        calls.append(quality)
        p = os.path.join(tmp, "f_%s.mp4" % quality)
        # 51MB / 51MB / 10MB: first two are over the 50MB cap
        mb = {"1080p": 51, "720p": 51, "480p": 10}.get(quality, 4)
        with open(p, "wb") as fh:
            fh.seek((mb << 20) - 1)
            fh.write(b"\0")
        return p, None, ""

    async def scenario():
        bot.run_ytdlp = fake_ytdlp
        bot.publish_public_file = lambda p: ("https://pub.example/v.mp4", "v.mp4")
        bot.schedule_public_cleanup = lambda *a, **k: None
        fake = DeliverBot()
        work = {"kind": "video",
                "url": "https://video.twimg.com/x.mp4",
                "source_url": "https://youtube.com/shorts/over50",
                "quality": "1080p", "caption": "cap"}
        await bot._guest_disk_deliver(SimpleNamespace(bot=fake), "im1", work,
                                      reply_markup="MARKUP")
        check("ladder: started at the requested quality",
              calls == ["1080p", "720p", "480p"])
        check("ladder: no refusal text was sent to the user",
              not any("❌" in (t or "") for t, _ in fake.text_edits))
        check("ladder: the user is told while it re-fetches",
              any("۵۰MB" in (t or "") or "کیفیت" in (t or "")
                  for t, _ in fake.text_edits))
        check("ladder: reply upgraded once a fitting file exists",
              len(fake.media_edits) == 1)
        if fake.media_edits:
            m, imid, markup = fake.media_edits[0]
            check("ladder: delivered the size-fitted rendition",
                  m.media == "https://pub.example/v.mp4")
            check("ladder: deep-link button kept", markup == "MARKUP")

        # --- a `direct` CDN URL has no lower rendition: it refuses plainly
        calls.clear()
        fake2 = DeliverBot()
        direct = {"kind": "video",
                  "direct": True,
                  "url": "https://127.0.0.1:1/huge.mp4",
                  "source_url": "https://127.0.0.1:1/huge.mp4",
                  "quality": "1080p", "caption": "cap"}
        await bot._guest_disk_deliver(SimpleNamespace(bot=fake2), "im2", direct)
        check("direct URL: no pointless quality retry", calls == ["1080p"])
        check("direct URL: the plain size refusal is kept",
              any("❌" in (t or "") for t, _ in fake2.text_edits))

    run(scenario())
    bot.run_ytdlp = orig_ytdlp
    bot.publish_public_file = orig_pub
    bot.schedule_public_cleanup = orig_sched
    shutil.rmtree(tmp, ignore_errors=True)


def test_album_caption_position():
    """X albums draw the caption above the photo (quote box); Instagram /
    YouTube albums keep Telegram's default below-media position."""
    class PosBot:
        def __init__(self):
            self.media = []
        async def send_media_group(self, chat_id, media):
            self.media = list(media)
            return [SimpleNamespace(message_id=i) for i in range(len(media))]
    tmp = tempfile.mkdtemp(prefix="xd_albpos_")
    try:
        paths = []
        for i in range(2):
            p = os.path.join(tmp, "%d.jpg" % i)
            with open(p, "wb") as fh:
                fh.write(b"\xff\xd8\xff\xd9")
            paths.append(p)
        items = [{"path": p, "type": "photo"} for p in paths]
        b1 = PosBot()
        run(bot._send_media_album(SimpleNamespace(bot=b1), 1, items, "cap",
                                  caption_above=True))
        check("X album: caption above the photo",
              getattr(b1.media[0], "show_caption_above_media", None) is True)
        b2 = PosBot()
        run(bot._send_media_album(SimpleNamespace(bot=b2), 1, items, "cap"))
        check("IG/YT album: caption stays below the photo",
              not getattr(b2.media[0], "show_caption_above_media", None))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_qualities_are_telegram_playable():
    """Telegram can't decode AV1/VP9-Opus from yt-dlp's default "bestvideo".
    Every quality selector must prefer H.264 + AAC (avc1/mp4a)."""
    for label, fmt in bot.QUALITIES.items():
        first = fmt.split("/")[0]
        check(f"{label}: prefers H.264 video (avc1)", "[vcodec^=avc1]" in first)
        check(f"{label}: prefers AAC audio (mp4a)", "[acodec^=mp4a]" in first)
    check("Best: first choice has no height cap",
          "height" not in bot.QUALITIES["Best"].split("/")[0])
    check("720p: first choice capped at 720",
          "height<=720" in bot.QUALITIES["720p"].split("/")[0])
    for fmt, q in bot.GUEST_STREAM_STEPS:
        check(f"guest step {q}: first choice prefers avc1",
              "[vcodec^=avc1]" in fmt.split("/")[0])


def test_render_quote_card_real():
    """Real Pillow render: RTL Persian quote card becomes a PNG."""
    out = os.path.join(tempfile.gettempdir(), "xd_qcard_real.png")
    try:
        os.remove(out)
    except OSError:
        pass
    ok = bot.render_quote_card(
        {"text": "انارهاتون رو Dune کردید؟ 😂\nخط دوم متن",
         "author": {"name": "kihulk", "screen_name": "kihulk"}}, out)
    check("quote card renders png", ok and os.path.getsize(out) > 2000)
    with open(out, "rb") as fh:
        check("quote card is png", fh.read(4) == b"\x89PNG")



def test_retry_button():
    """Failed downloads get a single-use Try again button that re-runs the job."""
    bot.RETRY_JOBS.clear()
    kb = bot._retry_kb(OWNER, kind="download", url="https://e.com/v",
                       quality="720p", caption="note")
    btn = kb.inline_keyboard[0][0]
    check("retry label", "Try again" in btn.text)
    check("retry data prefix", btn.callback_data.startswith("rt:"))
    key = btn.callback_data.split(":", 1)[1]
    job = bot.RETRY_JOBS.get(key)
    check("job stored", job and job["uid"] == OWNER
          and job["spec"]["url"] == "https://e.com/v")

    captured = {}

    async def fake_do_download(update, ctx, url, quality, edit_msg_id=None,
                               user_caption=""):
        captured.update(url=url, quality=quality, edit_msg_id=edit_msg_id,
                        caption=user_caption)

    class FakeMsg:
        chat_id = OWNER
        message_id = 77
        chat = SimpleNamespace(id=OWNER)

        async def edit_reply_markup(self, **kw):
            captured["cleared"] = kw

    class FakeCB:
        data = btn.callback_data
        from_user = SimpleNamespace(id=OWNER)
        message = FakeMsg()

        async def answer(self, text="", **kw):
            captured.setdefault("answers", []).append(text)

    update = SimpleNamespace(callback_query=FakeCB(),
                             effective_user=SimpleNamespace(id=OWNER),
                             effective_chat=SimpleNamespace(id=OWNER))
    orig_allowed, orig_dl = bot.is_allowed, bot.do_download
    bot.is_allowed = lambda u: True
    bot.do_download = fake_do_download
    try:
        run(bot.on_retry(update, None))
        check("download re-run with same args",
              captured.get("url") == "https://e.com/v"
              and captured.get("quality") == "720p"
              and captured.get("edit_msg_id") == 77
              and captured.get("caption") == "note")
        check("job consumed", key not in bot.RETRY_JOBS)
        captured.pop("answers", None)
        run(bot.on_retry(update, None))
        check("stale button rejected",
              any("منقضی" in a for a in captured.get("answers", [])))
        # wrong user gets a refusal, job stays for its owner
        kb2 = bot._retry_kb(OWNER, kind="download", url="https://e.com/w",
                            quality="480p", caption="")
        k2 = kb2.inline_keyboard[0][0].callback_data
        FakeCB.data = k2
        FakeCB.from_user = SimpleNamespace(id=OWNER + 999)
        captured.pop("answers", None)
        run(bot.on_retry(update, None))
        check("other user refused",
              any("مال شما نیست" in a for a in captured.get("answers", [])))
        check("job kept for owner",
              k2.split(":", 1)[1] in bot.RETRY_JOBS)
        # Guest error markup: Try again sits beside the deep-link button.
        base_kb = bot.InlineKeyboardMarkup([[
            bot.InlineKeyboardButton("📥 دریافت در پیوی",
                                     url="https://t.me/xdbot?start=g_1")]])
        gkb = bot._guest_err_kb(base_kb, OWNER, "https://e.com/g", "gnote")
        row = gkb.inline_keyboard[0]
        check("guest row has deeplink + retry", len(row) == 2
              and getattr(row[0], "url", None) == "https://t.me/xdbot?start=g_1"
              and row[1].callback_data.startswith("rt:"))
        check("guest retry label", "Try again" in row[1].text)
        gkb2 = bot._guest_err_kb(gkb, OWNER, "https://e.com/g", "gnote")
        check("guest retry not stacked", len(gkb2.inline_keyboard[0]) == 2)
        gkey = gkb2.inline_keyboard[0][1].callback_data.split(":", 1)[1]
        gspec = bot.RETRY_JOBS[gkey]["spec"]
        check("guest job stores url/note/link",
              gspec["kind"] == "guest" and gspec["url"] == "https://e.com/g"
              and gspec["note"] == "gnote"
              and gspec["link"] == "https://t.me/xdbot?start=g_1")

        rerun = {}

        async def fake_guest_deliver(ctx, url, note, imid, markup, uid):
            rerun.update(url=url, note=note, imid=imid, uid=uid,
                         markup=markup)

        spawned = []
        orig_gd, orig_spawn = bot._guest_deliver, bot._spawn
        bot._guest_deliver = fake_guest_deliver
        bot._spawn = lambda coro: spawned.append(coro)
        try:
            class GuestCB:
                data = "rt:" + gkey
                from_user = SimpleNamespace(id=OWNER)
                inline_message_id = "IMG123"
                message = None

                async def answer(self, text="", **kw):
                    captured.setdefault("ganswers", []).append(text)

            gupdate = SimpleNamespace(callback_query=GuestCB(),
                                      effective_user=SimpleNamespace(id=OWNER),
                                      effective_chat=None)
            run(bot.on_retry(gupdate, None))
            for c in spawned:
                run(c)
            check("guest retry re-runs deliver",
                  rerun.get("url") == "https://e.com/g"
                  and rerun.get("imid") == "IMG123"
                  and rerun.get("uid") == OWNER
                  and rerun.get("note") == "gnote")
            check("guest retry restores deeplink only",
                  rerun.get("markup") is not None
                  and len(rerun["markup"].inline_keyboard[0]) == 1
                  and rerun["markup"].inline_keyboard[0][0].url
                  == "https://t.me/xdbot?start=g_1")
        finally:
            bot._guest_deliver, bot._spawn = orig_gd, orig_spawn
    finally:
        bot.is_allowed, bot.do_download = orig_allowed, orig_dl
        bot.RETRY_JOBS.clear()


def test_guest_uses_resolved_stream_url():
    """Guest disk delivery must fetch the ALREADY-resolved googlevideo URL
    directly instead of running yt-dlp extraction a second time (which can
    hit YouTube's bot-check even though PV download worked)."""
    check("double prefix collapsed",
          bot._as_err("❌ خطا (دانلود): x") == "❌ خطا (دانلود): x"
          and bot._as_err("boom") == "❌ boom")

    edits = []

    class FakeBot:
        async def edit_message_text(self, text, **kw):
            edits.append(text)

    fake_ctx = SimpleNamespace(bot=FakeBot())
    work = {"kind": "video",
            "url": "https://rr1---sn-x.googlevideo.com/videoplayback?id=1",
            "source_url": "https://youtube.com/shorts/bS2klYKIATQ",
            "quality": "Best", "caption": "",
            "_uid": OWNER, "_note": "", "_url": "https://youtube.com/shorts/bS2klYKIATQ",
            "_reply_markup": bot.InlineKeyboardMarkup([[bot.InlineKeyboardButton(
                "📥 دریافت در پیوی", url="https://t.me/xdbot?start=g_x")]])}

    class FakeResp:
        def __init__(self): self.n = 0
        def read(self, size=-1):
            self.n += 1
            return b"x" * 16 if self.n == 1 else b""
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        fake_urlopen.called = req.full_url
        return FakeResp()

    fake_urlopen.called = None
    orig_open = bot.urllib.request.urlopen
    orig_pub = bot.publish_public_file
    orig_yt = bot.run_ytdlp

    def boom(*a, **k):
        raise AssertionError("run_ytdlp must not be called for resolved stream")

    bot.urllib.request.urlopen = fake_urlopen
    bot.publish_public_file = lambda p: ("", "")
    bot.run_ytdlp = boom
    try:
        run(bot._guest_disk_deliver(fake_ctx, "IMG1", work))
    finally:
        bot.urllib.request.urlopen = orig_open
        bot.publish_public_file = orig_pub
        bot.run_ytdlp = orig_yt
    check("direct stream URL fetched",
          fake_urlopen.called and fake_urlopen.called.startswith(
              "https://rr1---sn-x.googlevideo.com/videoplayback"))
    check("no yt-dlp extraction rerun", edits)
    check("failure keeps deeplink + retry beside it",
          bot.RETRY_JOBS and True)
    bot.RETRY_JOBS.clear()


def test_quote_photo_keys():
    """Quote photo keys: photos extracted, videos ignored, empty tolerated."""
    check("photo keys extracted", bot._quote_photo_keys({
        "id": "123456789",
        "media": {"all": [
            {"type": "photo",
             "url": "https://pbs.twimg.com/media/Abc123_def.jpg?name=orig"},
            {"type": "video", "url": "https://video.twimg.com/x.mp4"},
            {"type": "photo", "url": "https://pbs.twimg.com/media/ZZ-9.jpg"},
        ]}}) == ("123456789", ["Abc123_def", "ZZ-9"]))
    check("no media", bot._quote_photo_keys({"id": "1"}) == ("1", []))
    check("empty quote", bot._quote_photo_keys({}) == ("", []))
    check("photos-only list works", bot._quote_photo_keys({
        "id": "42", "media": {"photos": [
            {"type": "photo", "url": "https://pbs.twimg.com/media/PQ1.jpg"}]}}
    ) == ("42", ["PQ1"]))


for fn in [test_parse_and_filter, test_deep_link_flow, test_rapid_mentions_not_dropped,
           test_ytdlp_android_vr_retry, test_no_url_and_reply,
           test_access_rules, test_cached_direct, test_cache_helper,
           test_no_pv_delivery_helpers, test_guest_delivery,
           test_guest_carousel_album, test_x_video_duration_integer,
           test_x_slides_and_usage_limits, test_x_links_never_hit_ytdlp, test_guest_x_work_direct,
           test_auto_quality_fallback, test_oversize_download_ladder,
           test_multi_user, test_panel, test_media_posts,
           test_stats_command_handling, test_app_wiring,
           test_start_redeem, test_start_gate_for_strangers,
           test_quote_state, test_quote_helpers,
           test_guest_mosaic_includes_quote, test_guest_video_quote_note,
           test_quote_photo_keys, test_album_caption_position,
           test_retry_button,
           test_guest_uses_resolved_stream_url,
           test_qualities_are_telegram_playable,
           test_render_quote_card_real]:
    print("\n--", fn.__name__)
    fn()

print("\nFAILURES:", FAILS if FAILS else "none")
sys.exit(1 if FAILS else 0)
