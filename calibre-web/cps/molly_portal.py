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
