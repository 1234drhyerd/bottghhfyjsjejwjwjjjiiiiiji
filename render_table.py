# render_table.py
"""
Рендер таблиц в стиле Secret Manager (как на скриншоте):
тёмный фон, шапка KEY / VALUE, серые поля, иконки копирования и скрытия,
кнопки Export / Edit и блок Secret Files внизу.
"""

import io
import textwrap
from typing import Iterable, Sequence

from PIL import Image, ImageDraw, ImageFont

# ---------- ПАЛИТРА ----------
BG = (13, 13, 13)
PANEL_BORDER = (48, 52, 58)
BOX_BG = (45, 47, 52)
BOX_BORDER = (62, 65, 71)
TEXT_WHITE = (235, 235, 235)
TEXT_GRAY = (170, 172, 178)
TEXT_DESC = (210, 210, 215)
ICON_COLOR = (207, 207, 207)

DEFAULT_SUBTITLE = (
    "Set environment-specific config and secrets (such as API keys), "
    "then read those values from your code. Learn more."
)
DEFAULT_SECRET_FILES_TEXT = "Store plaintext files containing secret data"


# ---------- ШРИФТЫ ----------
def _load_font(size: int, bold: bool = False):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
        if bold
        else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
        if bold
        else "/System/Library/Fonts/Supplemental/Arial.ttf",
        "arialbd.ttf" if bold else "arial.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


# ---------- УТИЛИТЫ ----------
def _truncate(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
    if draw.textlength(text, font=font) <= max_w:
        return text
    out = text
    while len(out) > 1 and draw.textlength(out + "...", font=font) > max_w:
        out = out[:-1]
    return out + "..."


def _short_key(key: str, limit: int = 4) -> str:
    key = (key or "").strip().upper()
    if len(key) <= limit + 2:
        return key
    return key[:limit] + "..."


def _short_value(value: str, limit: int = 5) -> tuple[str, str]:
    """Две строки как на скрине: первые 5 символов и продолжение с ..."""
    value = (value or "").replace("\r", "").strip()
    if not value:
        return "—", ""
    value = value.splitlines()[0]
    if len(value) <= limit:
        return value, ""
    first = value[:limit]
    rest = value[limit:]
    if len(rest) <= limit:
        second = rest
    else:
        second = rest[:limit] + "..."
    return first, second


# ---------- ИКОНКИ ----------
def _draw_copy_icon(draw: ImageDraw.ImageDraw, x: int, y: int, color=ICON_COLOR):
    draw.rounded_rectangle([x + 6, y + 2, x + 20, y + 16], radius=2, outline=color, width=2)
    draw.rounded_rectangle([x + 2, y + 6, x + 16, y + 20], radius=2, outline=color, width=2)


def _draw_eye_off_icon(draw: ImageDraw.ImageDraw, x: int, y: int, color=ICON_COLOR):
    draw.arc([x + 2, y + 6, x + 20, y + 16], 0, 180, fill=color, width=2)
    draw.arc([x + 2, y + 5, x + 20, y + 15], 180, 360, fill=color, width=2)
    draw.ellipse([x + 9, y + 9, x + 13, y + 13], outline=color, width=2)
    draw.line([x + 3, y + 4, x + 19, y + 18], fill=color, width=2)


def _draw_chat_icon(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int = 24):
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(75, 76, 80))
    draw.rounded_rectangle([cx - 11, cy - 9, cx + 11, cy + 8], radius=3, fill=(240, 240, 240))
    draw.polygon([(cx - 4, cy + 8), (cx + 2, cy + 8), (cx - 2, cy + 14)], fill=(240, 240, 240))


# ---------- ОСНОВНОЙ РЕНДЕР ----------
def render_secret_table_image(
    rows: Sequence[tuple[str, str]],
    subtitle: str = DEFAULT_SUBTITLE,
    show_secret_files: bool = True,
    secret_files_text: str = DEFAULT_SECRET_FILES_TEXT,
    width: int = 760,
    row_height: int = 86,
    show_buttons: bool = True,
) -> bytes:
    if not rows:
        rows = [("EMPTY", "—")]

    padding = 28
    header_h = 50
    top_desc_h = 86 if subtitle else 0
    buttons_h = 64 if show_buttons else 0
    table_top = padding + top_desc_h + buttons_h + 14
    table_w = width - padding * 2
    table_h = header_h + len(rows) * row_height + 24
    bottom_h = 110 if show_secret_files else 24
    height = table_top + table_h + bottom_h + 20

    img = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(img)

    f_desc = _load_font(19)
    f_btn = _load_font(19)
    f_head = _load_font(16)
    f_key = _load_font(19)
    f_val = _load_font(18)
    f_title = _load_font(24, bold=True)
    f_sub = _load_font(18)

    # Верхнее описание
    if subtitle:
        y = padding
        wrap_chars = max(30, int((width - padding * 2) / 10.5))
        for line in textwrap.wrap(subtitle, width=wrap_chars)[:3]:
            draw.text((padding, y), line, font=f_desc, fill=TEXT_DESC)
            y += 26

    # Кнопки Export / Edit
    if show_buttons:
        btn_y = padding + top_desc_h
        export_box = [padding, btn_y, padding + 150, btn_y + 42]
        draw.rectangle(export_box, outline=PANEL_BORDER, fill=(18, 18, 20), width=2)
        draw.text((padding + 14, btn_y + 9), "Export  ⌄", font=f_btn, fill=TEXT_WHITE)

        edit_x = padding + 160
        edit_box = [edit_x, btn_y, edit_x + 110, btn_y + 42]
        draw.rectangle(edit_box, fill=(248, 248, 250))
        draw.text((edit_x + 12, btn_y + 9), "✎ Edit", font=f_btn, fill=(15, 15, 18))

    # Контейнер таблицы
    tx1, ty1 = padding, table_top
    tx2, ty2 = padding + table_w, table_top + table_h
    draw.rectangle([tx1, ty1, tx2, ty2], outline=PANEL_BORDER, fill=BG, width=2)

    # Заголовок таблицы
    draw.text((tx1 + 68, ty1 + 16), "KEY", font=f_head, fill=TEXT_WHITE)
    draw.text((tx1 + 295, ty1 + 16), "VALUE", font=f_head, fill=TEXT_WHITE)
    draw.line([tx1, ty1 + header_h, tx2, ty1 + header_h], fill=PANEL_BORDER, width=2)

    # Строки
    for idx, (k, v) in enumerate(rows):
        ry = ty1 + header_h + idx * row_height + 14

        kx1, ky1 = tx1 + 28, ry
        kx2, ky2 = kx1 + 140, ry + 54
        draw.rectangle([kx1, ky1, kx2, ky2], fill=BOX_BG, outline=BOX_BORDER, width=1)
        k_text = _truncate(draw, _short_key(k), f_key, kx2 - kx1 - 16)
        draw.text((kx1 + 10, ky1 + 15), k_text, font=f_key, fill=TEXT_WHITE)

        vx1, vy1 = tx1 + 210, ry
        vx2, vy2 = vx1 + 190, ry + 58
        draw.rectangle([vx1, vy1, vx2, vy2], fill=BOX_BG, outline=BOX_BORDER, width=1)

        first, second = _short_value(str(v))
        draw.text((vx1 + 12, vy1 + 8),
                  _truncate(draw, first, f_val, vx2 - vx1 - 24),
                  font=f_val, fill=TEXT_WHITE)
        if second:
            draw.text((vx1 + 12, vy1 + 30),
                      _truncate(draw, second, f_val, vx2 - vx1 - 24),
                      font=f_val, fill=TEXT_WHITE)

        draw.line([vx2 - 12, vy2 - 8, vx2 - 4, vy2 - 16], fill=(140, 140, 145), width=2)
        draw.line([vx2 - 8, vy2 - 6, vx2 - 3, vy2 - 11], fill=(140, 140, 145), width=2)

        icon_x = tx1 + 485
        _draw_copy_icon(draw, icon_x, ry + 14)
        _draw_eye_off_icon(draw, icon_x + 95, ry + 14)

    # Нижний блок Secret Files
    if show_secret_files:
        by1 = ty2 + 28
        by2 = by1 + 96
        draw.rectangle([tx1, by1, tx2, by2], outline=PANEL_BORDER, fill=BG, width=2)
        draw.text((tx1 + 28, by1 + 18), "Secret Files", font=f_title, fill=TEXT_WHITE)
        draw.text((tx1 + 28, by1 + 56), secret_files_text, font=f_sub, fill=TEXT_GRAY)
        _draw_chat_icon(draw, tx2 - 45, by1 + 48, 24)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------- ХЕЛПЕРЫ ----------
def render_ai_table(rows: Sequence[tuple[str, str]], topic: str) -> bytes:
    return render_secret_table_image(
        rows,
        subtitle=f"AI generated table: {topic[:70]} — rendered in Secret Manager style.",
        show_secret_files=True,
    )


def render_users_table(users: Iterable[tuple]) -> bytes:
    rows = []
    for uid, uname, fname, reqs in users:
        key = f"USR{str(uid)[-4:]}"
        value = f"@{uname or '—'} ({reqs})"
        rows.append((key, value))
    if not rows:
        rows = [("USERS", "empty")]
    return render_secret_table_image(rows, subtitle="Registered users of the bot.")


def render_accounts_table(accounts: Iterable[dict]) -> bytes:
    rows = []
    for a in accounts:
        key = f"ACC{a.get('id', 0)}"
        value = f"{a.get('name', '—')} {a.get('phone', '')}".strip()
        rows.append((key, value))
    if not rows:
        rows = [("ACCS", "empty")]
    return render_secret_table_image(rows, subtitle="Telegram accounts manager.")


if __name__ == "__main__":
    demo = [
        ("ADMIN_IDS", "11171..."),
        ("ADMIN_PASSWORD", "VANYSE3TOPORa@!"),
        ("BOT_TOKEN", "87696..."),
        ("GIGACHAT_CREDENTIALS", "MDFhM..."),
        ("TELEGRAM_API_HASH", "984af..."),
        ("TELEGRAM_API_ID", "16308..."),
    ]
    with open("secrets_table.png", "wb") as f:
        f.write(render_secret_table_image(demo))
    print("OK: secrets_table.png")