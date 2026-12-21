# assets/quote_render.py
"""Render one quoted tweet to a single PNG image.

Header: avatar (circle), name, handle, date.
Body: quoted text — RTL/Arabic-aware, emoji-safe, wraps long text instead of
cutting it off.
Footer (optional): media thumbnail (first photo/video thumbnail).
Fonts are bundled under assets/fonts so the renderer works on any host.

Notes:
- Persian/Arabic text is shaped with Pillow's raqm engine via
  Noto Naskh Arabic; words/lines are laid out RTL per line.
- Emoji use Noto Color Emoji, which is a bitmap font with a single fixed
  strike size (109). It is drawn at native size with embedded_color and then
  scaled to the requested text size.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONT_DIR = os.path.join(ROOT, "assets", "fonts")

NA_REG = os.path.join(FONT_DIR, "NotoNaskhArabic-Regular.ttf")
NA_BOLD = os.path.join(FONT_DIR, "NotoNaskhArabic-Bold.ttf")
DJVU = os.path.join(FONT_DIR, "DejaVuSans.ttf")
DJVU_BOLD = os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf")
EMOJI = os.path.join(FONT_DIR, "NotoColorEmoji.ttf")
_EMOJI_NATIVE = 109


# ---------------- font caches ----------------
_TXT: dict[tuple[int, bool], list[ImageFont.FreeTypeFont]] = {}


def _text_fonts(size: int, bold: bool) -> list[ImageFont.FreeTypeFont]:
    key = (size, bold)
    if key not in _TXT:
        _TXT[key] = [
            ImageFont.truetype(NA_BOLD if bold else NA_REG, size),
            ImageFont.truetype(DJVU_BOLD if bold else DJVU, size),
        ]
    return _TXT[key]


_EMOJI_FONT: ImageFont.FreeTypeFont | None = None


def _emoji_font() -> ImageFont.FreeTypeFont:
    global _EMOJI_FONT
    if _EMOJI_FONT is None:
        _EMOJI_FONT = ImageFont.truetype(EMOJI, _EMOJI_NATIVE)
    return _EMOJI_FONT


def _has_glyph(font: ImageFont.FreeTypeFont, ch: str) -> bool:
    try:
        return font.getmask(ch).getbbox() is not None
    except Exception:
        return False


# ---------------- script helpers ----------------
_RTL_RANGES = (
    (0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF),
    (0xFB50, 0xFDFF), (0xFE70, 0xFEFF),
)
_MODIFIERS = {
    0xFE0F, 0xFE0E, 0x20E3, 0x200D,
}
_SKIN = ((0x1F3FB, 0x1F3FF),)
_FLAGS = (0x1F1E6, 0x1F1FF)


def _is_rtl(ch: str) -> bool:
    o = ord(ch)
    return any(lo <= o <= hi for lo, hi in _RTL_RANGES)


def _direction(text: str) -> str:
    return "rtl" if any(_is_rtl(c) for c in text) else "ltr"


def _is_modifier(o: int) -> bool:
    if o in _MODIFIERS:
        return True
    if 0x1F3FB <= o <= 0x1F3FF:
        return True
    return False


def _is_emoji_base(ch: str, size: int, bold: bool) -> bool:
    if ch.isspace():
        return False
    tfonts = _text_fonts(size, bold)
    if any(_has_glyph(f, ch) for f in tfonts):
        return False
    ef = _emoji_font()
    try:
        return _has_glyph(ef, ch)
    except Exception:
        return False


def _pieces(text: str, size: int, bold: bool):
    """Split text into drawable pieces: ('text', font, s) or ('emoji', s)."""
    tfonts = _text_fonts(size, bold)
    out: list[tuple] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if _is_emoji_base(ch, size, bold):
            # group emoji cluster: base + modifiers/ZWJ-joined + regional pairs
            cluster = ch
            i += 1
            while i < n:
                nxt = text[i]
                o = ord(nxt)
                if _is_modifier(o):
                    cluster += nxt
                    i += 1
                    # ZWJ joins the following base char into this cluster
                    if o == 0x200D and i < n:
                        cluster += text[i]
                        i += 1
                    continue
                if 0x1F1E6 <= o <= 0x1F1FF and len(cluster) == 1:
                    cluster += nxt
                    i += 1
                    continue
                break
            out.append(("emoji", cluster))
            continue
        # text: pick first font with glyph (whitespace → first font)
        f = None
        if not ch.isspace():
            for cand in tfonts:
                if _has_glyph(cand, ch):
                    f = cand
                    break
        if f is None:
            f = tfonts[0]
        if out and out[-1][0] == "text" and out[-1][1] is f:
            out[-1] = ("text", f, out[-1][2] + ch)
        else:
            out.append(("text", f, ch))
        i += 1
    return out


def _emoji_px(size: int) -> int:
    return max(8, int(size * 1.16))


def _piece_width(piece, size: int) -> float:
    if piece[0] == "emoji":
        return _emoji_px(size)
    return piece[1].getlength(piece[2])


def _measure(text: str, size: int, bold: bool) -> float:
    return sum(_piece_width(p, size) for p in _pieces(text, size, bold))


def _wrap(text: str, max_width: float, size: int, bold: bool) -> list[str]:
    """Wrap by spaces; never cuts inside a word. Keeps explicit newlines."""
    out: list[str] = []
    for para in text.split("\n"):
        words = para.split(" ")
        cur = ""
        for w in words:
            trial = (cur + " " + w) if cur else w
            if not cur or _measure(trial, size, bold) <= max_width:
                cur = trial
            else:
                out.append(cur)
                cur = w
        out.append(cur)
    return out or [""]


def _draw_emoji(img: Image.Image, x: int, y: int, cluster: str,
                size: int) -> int:
    """Paste one emoji cluster scaled to text size; return width used."""
    ef = _emoji_font()
    pad = 8
    tmp = Image.new("RGBA", (_EMOJI_NATIVE + pad * 2, _EMOJI_NATIVE + pad * 2),
                    (0, 0, 0, 0))
    ImageDraw.Draw(tmp).text((pad, pad), cluster, font=ef,
                             embedded_color=True)
    bbox = tmp.getbbox()
    if not bbox:
        return _emoji_px(size)
    glyph = tmp.crop(bbox)
    target_h = _emoji_px(size)
    scale = target_h / glyph.height
    new_w = max(1, int(round(glyph.width * scale)))
    glyph = glyph.resize((new_w, target_h), Image.Resampling.LANCZOS)
    # vertically center against the text line
    ty = y + max(0, (size - target_h) // 2) + 2
    img.paste(glyph, (int(x), int(ty)), glyph)
    return new_w


def _draw_line(img: Image.Image, y: int, line: str, x_left: int, x_right: int,
               size: int, bold: bool, fill) -> None:
    draw = ImageDraw.Draw(img)
    pieces = _pieces(line, size, bold)
    if not pieces:
        return
    total = sum(_piece_width(p, size) for p in pieces)
    rtl = _direction(line) == "rtl"
    if rtl:
        cursor = x_right
        for p in pieces:
            w = _piece_width(p, size)
            cursor -= w
            _draw_piece(img, draw, p, cursor, y, size, fill, rtl=True)
    else:
        cursor = x_left
        for p in pieces:
            w = _piece_width(p, size)
            _draw_piece(img, draw, p, cursor, y, size, fill, rtl=False)
            cursor += w


def _draw_piece(img, draw, piece, x, y, size, fill, rtl):
    if piece[0] == "emoji":
        _draw_emoji(img, x, y, piece[1], size)
    else:
        d = "rtl" if any(_is_rtl(c) for c in piece[2]) else "ltr"
        draw.text((x, y), piece[2], font=piece[1], fill=fill, direction=d)


# ---------------- misc ----------------
def _parse_date(created_at: str | None) -> str:
    if not created_at:
        return ""
    for fmt in ("%a %b %d %H:%M:%S +0000 %Y", "%Y-%m-%dT%H:%M:%S.%fZ",
                "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(created_at, fmt).replace(tzinfo=timezone.utc)
            return dt.strftime("%b %d, %Y")
        except ValueError:
            continue
    return str(created_at)[:10]


def _circle_mask(size: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    return mask


def render_quote(quote: dict, avatar_img: Image.Image | None = None,
                 thumb_img: Image.Image | None = None,
                 width: int = 900) -> Image.Image:
    """Render a quoted tweet.

    quote fields (fxtwitter shape): author{name,screen_name,avatar_url}, text,
    created_at, media{all:[{url,type,...}]}.
    avatar_img / thumb_img: pre-downloaded PIL images (caller fetches), or None.
    Returns an RGB PIL image.
    """
    PAD = 24
    AV = 80
    GAP = 16
    name_size = 24
    handle_size = 17
    date_size = 15
    text_size = 26

    author = quote.get("author") or {}
    name = author.get("name") or "ناشناس"
    screen = author.get("screen_name") or ""
    handle = f"@{screen}" if screen else ""
    text = quote.get("text") or ""
    date = _parse_date(quote.get("created_at"))

    text_w = width - 2 * PAD
    lines = _wrap(text, text_w, text_size, False)
    line_h = int(text_size * 1.42) + 6

    thumb_w = 0
    thumb_h = 0
    if thumb_img is not None:
        tw, th = thumb_img.size
        if tw and th:
            scale = min(text_w / tw, 260 / th)
            thumb_w = max(1, int(tw * scale))
            thumb_h = max(1, int(th * scale))

    header_h = AV
    total_h = (PAD + header_h + GAP + len(lines) * line_h
               + (GAP + thumb_h if thumb_h else 0) + PAD)

    img = Image.new("RGB", (width, total_h), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    y = PAD

    # --- avatar ---
    if avatar_img is not None:
        av = avatar_img.convert("RGBA").resize((AV, AV),
                                               Image.Resampling.LANCZOS)
        img.paste(av, (PAD, y), _circle_mask(AV))

    # --- header text: name (bold) + handle + date ---
    hx = PAD + AV + GAP
    nf = _text_fonts(name_size, True)[0]
    draw.text((hx, y + 2), name, font=nf, fill=(15, 20, 25), direction="ltr")
    name_w = nf.getlength(name)

    hf = _text_fonts(handle_size, False)[1]
    if handle:
        draw.text((hx + name_w + 10, y + 10), handle, font=hf,
                  fill=(83, 100, 113), direction="ltr")

    df = _text_fonts(date_size, False)[1]
    draw.text((hx, y + name_size + 12), date, font=df,
              fill=(120, 130, 140), direction="ltr")

    y += header_h + GAP

    # --- quoted text ---
    for ln in lines:
        if ln.strip():
            _draw_line(img, y, ln, PAD, PAD + text_w, text_size, False,
                       (20, 20, 20))
        y += line_h

    # --- thumbnail ---
    if thumb_img is not None and thumb_w and thumb_h:
        y += GAP
        th = thumb_img.convert("RGB")
        th.thumbnail((thumb_w, thumb_h), Image.Resampling.LANCZOS)
        img.paste(th, (PAD + (text_w - th.size[0]) // 2, y))

    return img
