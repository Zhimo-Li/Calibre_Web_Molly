# -*- coding: utf-8 -*-
"""
Molly Portal helpers:
- Dual-port audience mode (AUDIENCE_PORTAL_MODE=main|kids)
- Audience custom column lookup, filtering, and batch updates
"""

import os
from sqlalchemy.sql.expression import true, false

KIDS_ALLOWED_AUDIENCES = ("儿童", "全年龄")
ALL_AUDIENCES = ("未分级", "儿童", "全年龄", "成人")
AUDIENCE_COLUMN_LABEL = "audience"


def get_portal_mode() -> str:
    mode = os.environ.get("AUDIENCE_PORTAL_MODE", "main").strip().lower()
    return "kids" if mode == "kids" else "main"


def is_kids_mode() -> bool:
    return get_portal_mode() == "kids"


def get_main_audience_scope() -> str:
    """In main portal, allow switching between 'all', 'adult' (non-kids), and 'kids'."""
    if is_kids_mode():
        return "kids"
    from flask import request, session as flask_session
    arg = (request.args.get("aud_scope") or "").strip().lower()
    if arg in ("all", "adult", "kids"):
        flask_session["main_aud_scope"] = arg
    return flask_session.get("main_aud_scope", "all")


def get_scope_sql_filter(calibre_db_session, scope: str):
    """Return SQLAlchemy filter for Books given scope ('all' | 'adult' | 'kids')."""
    if scope == "all":
        return true()
    from . import db
    col = get_audience_column(calibre_db_session)
    if col is None:
        return true() if scope == "adult" else false()
    attr_name = f"custom_column_{col.id}"
    cc_cls = db.cc_classes.get(col.id)
    if cc_cls is None or not hasattr(db.Books, attr_name):
        return true() if scope == "adult" else false()
    attr = getattr(db.Books, attr_name)
    if scope == "kids":
        return attr.any(cc_cls.value.in_(KIDS_ALLOWED_AUDIENCES))
    # scope == "adult": anything NOT in KIDS_ALLOWED_AUDIENCES (includes 成人 & 未分级 & NULL)
    return ~attr.any(cc_cls.value.in_(KIDS_ALLOWED_AUDIENCES))


def set_books_tag(calibre_db_session, book_ids, tag_name: str, mode: str = "replace") -> int:
    """Batch replace, append, or remove a tag on a list of book IDs in Calibre metadata.db."""
    tag_name = (tag_name or "").strip()
    if not tag_name:
        return 0
    from . import db
    tag_obj = calibre_db_session.query(db.Tags).filter(db.Tags.name == tag_name).first()
    if mode == "remove":
        if tag_obj is None:
            return 0
    elif tag_obj is None:
        tag_obj = db.Tags(name=tag_name)
        calibre_db_session.add(tag_obj)
        calibre_db_session.flush()

    updated = 0
    id_list = [int(x) for x in book_ids]
    for i in range(0, len(id_list), 500):
        chunk = id_list[i : i + 500]
        books = calibre_db_session.query(db.Books).filter(db.Books.id.in_(chunk)).all()
        for book in books:
            if mode == "remove":
                if tag_obj in book.tags:
                    book.tags.remove(tag_obj)
                    updated += 1
            elif mode == "append":
                if tag_obj not in book.tags:
                    book.tags.append(tag_obj)
                updated += 1
            else:
                book.tags = [tag_obj]
                updated += 1
        calibre_db_session.flush()
    calibre_db_session.commit()
    calibre_db_session.expire_all()
    return updated


def get_audience_column(calibre_db_session):
    """Return the CustomColumns ORM object for 'audience', or None if absent."""
    from . import db
    if calibre_db_session is None:
        return None
    try:
        return (
            calibre_db_session.query(db.CustomColumns)
            .filter(db.CustomColumns.label == AUDIENCE_COLUMN_LABEL)
            .first()
        )
    except Exception:
        return None


def get_kids_sql_filter(calibre_db_session):
    """Return SQLAlchemy filter restricting Books to kids-allowed audiences."""
    if not is_kids_mode():
        return true()
    from . import db
    col = get_audience_column(calibre_db_session)
    if col is None:
        # Fail-closed in kids mode if audience column is missing
        return false()
    attr_name = f"custom_column_{col.id}"
    cc_cls = db.cc_classes.get(col.id)
    if cc_cls is None or not hasattr(db.Books, attr_name):
        return false()
    return getattr(db.Books, attr_name).any(cc_cls.value.in_(KIDS_ALLOWED_AUDIENCES))


def get_book_audience_value(book, col_id) -> str:
    if col_id is None or book is None:
        return "未分级"
    attr_name = f"custom_column_{col_id}"
    vals = getattr(book, attr_name, None)
    if vals and len(vals) > 0:
        return vals[0].value or "未分级"
    return "未分级"


def is_book_allowed_in_portal(book, col_id) -> bool:
    if not is_kids_mode():
        return True
    return get_book_audience_value(book, col_id) in KIDS_ALLOWED_AUDIENCES


def set_books_audience(calibre_db_session, book_ids, new_value: str) -> int:
    """Batch-set the 'audience' custom column for a list of book IDs."""
    if new_value not in ALL_AUDIENCES:
        raise ValueError(f"Invalid audience value: {new_value}")
    from . import db
    col = get_audience_column(calibre_db_session)
    if col is None:
        return 0
    cc_cls = db.cc_classes.get(col.id)
    attr_name = f"custom_column_{col.id}"
    if cc_cls is None or not hasattr(db.Books, attr_name):
        return 0

    val_obj = calibre_db_session.query(cc_cls).filter(cc_cls.value == new_value).first()
    if val_obj is None:
        val_obj = cc_cls(value=new_value)
        calibre_db_session.add(val_obj)
        calibre_db_session.flush()

    updated = 0
    # Chunk by 500 to stay well below SQLite's max variable limit
    id_list = [int(x) for x in book_ids]
    for i in range(0, len(id_list), 500):
        chunk = id_list[i : i + 500]
        books = calibre_db_session.query(db.Books).filter(db.Books.id.in_(chunk)).all()
        for book in books:
            setattr(book, attr_name, [val_obj])
            updated += 1
        calibre_db_session.flush()
    calibre_db_session.commit()
    calibre_db_session.expire_all()
    return updated


_TITLE_CC_CACHE = {}


def get_book_display_title(book, calibre_db_session=None) -> str:
    """Compose complete display title: title + volume + subtitle (if present in custom columns)."""
    if book is None:
        return ""
    base = (getattr(book, "title", None) or "").strip()
    if not base:
        return ""
    try:
        from . import db, calibre_db
        sess = calibre_db_session or calibre_db.session
        if sess is not None and "loaded" not in _TITLE_CC_CACHE:
            cols = sess.query(db.CustomColumns).filter(
                db.CustomColumns.label.in_(("subtitle", "volume"))
            ).all()
            for c in cols:
                _TITLE_CC_CACHE[c.label] = c.id
            _TITLE_CC_CACHE["loaded"] = True

        vol = ""
        sub = ""
        vid = _TITLE_CC_CACHE.get("volume")
        if vid and hasattr(book, f"custom_column_{vid}"):
            vals = getattr(book, f"custom_column_{vid}")
            if vals and len(vals) > 0 and vals[0].value:
                vol = str(vals[0].value).strip()
        sid = _TITLE_CC_CACHE.get("subtitle")
        if sid and hasattr(book, f"custom_column_{sid}"):
            vals = getattr(book, f"custom_column_{sid}")
            if vals and len(vals) > 0 and vals[0].value:
                sub = str(vals[0].value).strip()

        full = base
        if vol and vol not in full:
            full = f"{full} {vol}"
        if sub and sub not in full:
            full = f"{full}：{sub}"
        return full
    except Exception:
        return base


# Unified classic hardcover book palette (deep slate-blue cloth with warm ivory ink)
_COVER_BG_START = "#2c3e50"
_COVER_BG_END = "#34495e"
_COVER_ACCENT = "#e8e0d0"


def _wrap_cover_text(text: str, max_units: float = 11.0, max_lines: int = 4) -> list:
    """Wrap CJK/Latin text cleanly by visual width (CJK=1.0, ASCII=0.55)."""
    text = (text or "").strip()
    if not text:
        return ["未命名书籍"]
    lines = []
    cur = []
    units = 0.0
    for ch in text:
        w = 0.55 if ord(ch) < 128 else 1.0
        if units + w > max_units and cur:
            lines.append("".join(cur).strip())
            cur = [ch]
            units = w
            if len(lines) >= max_lines:
                break
        else:
            cur.append(ch)
            units += w
    if len(lines) < max_lines and cur:
        lines.append("".join(cur).strip())
    if len(lines) == max_lines and sum(len(x) for x in lines) < len(text):
        lines[-1] = lines[-1][:-1] + "…"
    return lines


def render_svg_cover_response(title: str, author: str = "", seed_id: int = 0, label: str = ""):
    """Generate a clean, editorial SVG book cover response when cover.jpg is absent."""
    from html import escape
    from flask import Response

    bg1, bg2, accent = _COVER_BG_START, _COVER_BG_END, _COVER_ACCENT
    lines = _wrap_cover_text(title, max_units=10.5, max_lines=4)
    font_size = 28 if len(lines) <= 2 else (24 if len(lines) == 3 else 21)
    line_height = int(font_size * 1.45)
    start_y = 195 - ((len(lines) - 1) * line_height) // 2

    title_svg = "\n".join(
        f'  <text x="165" y="{start_y + i * line_height}" text-anchor="middle" '
        f'fill="#ffffff" font-size="{font_size}" font-weight="600" '
        f'font-family="PingFang SC, Microsoft YaHei, Noto Sans CJK SC, sans-serif">{escape(line)}</text>'
        for i, line in enumerate(lines)
    )

    author_str = (author or "").strip()
    if len(author_str) > 18:
        author_str = author_str[:17] + "…"
    author_svg = (
        f'  <text x="165" y="388" text-anchor="middle" fill="{accent}" font-size="16" '
        f'font-family="PingFang SC, Microsoft YaHei, Noto Sans CJK SC, sans-serif">{escape(author_str)}</text>'
        if author_str
        else ""
    )

    label_svg = (
        f'  <text x="165" y="70" text-anchor="middle" fill="{accent}" font-size="13" opacity="0.85" '
        f'letter-spacing="2" font-family="PingFang SC, Microsoft YaHei, sans-serif">{escape(label)}</text>'
        if label
        else ""
    )

    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="300" height="450" viewBox="0 0 300 450">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="{bg1}"/>
      <stop offset="100%" stop-color="{bg2}"/>
    </linearGradient>
  </defs>
  <rect width="300" height="450" fill="url(#bg)"/>
  <rect x="0" y="0" width="22" height="450" fill="#000000" opacity="0.22"/>
  <line x1="22" y1="0" x2="22" y2="450" stroke="#ffffff" stroke-opacity="0.18" stroke-width="1"/>
  <rect x="38" y="32" width="236" height="386" rx="4" fill="none" stroke="{accent}" stroke-opacity="0.35" stroke-width="1.2"/>
{label_svg}
{title_svg}
  <line x1="115" y1="352" x2="215" y2="352" stroke="{accent}" stroke-opacity="0.45" stroke-width="1"/>
{author_svg}
</svg>'''
    resp = Response(svg, mimetype="image/svg+xml")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp
