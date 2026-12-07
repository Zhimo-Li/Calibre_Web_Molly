# -*- coding: utf-8 -*-
"""
Book Sets (套书) & Audience Rating Workbench (人工分级工作台) Blueprint
for Calibre_Web_Molly.
"""

import json
import os
import threading
import uuid
from flask import (
    Blueprint,
    abort,
    flash,
    jsonify,
    redirect,
    request,
    send_from_directory,
    session as flask_session,
    url_for,
)
from sqlalchemy import func
from werkzeug.utils import secure_filename

from . import calibre_db, config, db, logger, ub
from .cw_login import current_user
from .helper import get_book_cover
from .molly_portal import (
    ALL_AUDIENCES,
    KIDS_ALLOWED_AUDIENCES,
    get_audience_column,
    get_book_audience_value,
    get_kids_sql_filter,
    get_main_audience_scope,
    get_scope_sql_filter,
    is_book_allowed_in_portal,
    is_kids_mode,
    set_books_audience,
    set_books_tag,
)
from .pagination import Pagination
from .render_template import render_title_template
from .usermanagement import login_required_if_no_ano

log = logger.create()
booksets = Blueprint("booksets", __name__)


def _covers_dir() -> str:
    base = os.path.dirname(ub.app_DB_path or ".")
    path = os.path.join(base, "bookset_covers")
    os.makedirs(path, exist_ok=True)
    return path


def _require_edit_permission():
    if is_kids_mode() or not current_user.is_authenticated or not current_user.role_edit():
        abort(403)


def maybe_import_seed_booksets() -> int:
    """Auto-import book_sets_seed.json from Calibre library dir if book_sets is empty."""
    if is_kids_mode():
        return 0
    try:
        existing = ub.session.query(ub.BookSet).count()
        if existing > 0:
            return 0
        lib_dir = config.config_calibre_dir
        if not lib_dir:
            return 0
        seed_path = os.path.join(lib_dir, "book_sets_seed.json")
        if not os.path.isfile(seed_path):
            return 0
        with open(seed_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        imported = 0
        for entry in data:
            bs = ub.BookSet(
                name=entry.get("name", "未命名套书"),
                author=entry.get("author", ""),
                description=entry.get("description", ""),
                cover_path="",
            )
            ub.session.add(bs)
            ub.session.flush()
            for idx, m in enumerate(entry.get("members", []), 1):
                ub.session.add(
                    ub.BookSetItem(
                        set_id=bs.id,
                        book_id=int(m["book_id"]),
                        sort_order=int(m.get("sort_order", idx)),
                        vol_label=m.get("vol_label", ""),
                    )
                )
            imported += 1
        ub.session.commit()
        log.info("Auto-imported %d book sets from %s", imported, seed_path)
        return imported
    except Exception as ex:
        ub.session.rollback()
        log.error("Failed auto-importing book_sets_seed.json: %s", ex)
        return 0


def is_collapse_sets_enabled() -> bool:
    """Default True per user preference; can be toggled via ?collapse_sets=0/1."""
    arg = request.args.get("collapse_sets")
    if arg in ("0", "false", "False"):
        flask_session["collapse_sets"] = False
    elif arg in ("1", "true", "True"):
        flask_session["collapse_sets"] = True
    return bool(flask_session.get("collapse_sets", True))


def get_bookset_collapse_context(calibre_session, scope_filter=None):
    """
    Compute:
      - hidden_book_ids: set of book IDs to exclude from flat book listing (non-representative set members)
      - rep_book_to_set: dict[rep_book_id -> {id, name, author, count, cover_url}]
    Respects kids portal filtering and main portal audience scope automatically.
    """
    maybe_import_seed_booksets()
    all_sets = ub.session.query(ub.BookSet).all()
    if not all_sets:
        return set(), {}

    allowed_ids = None
    if calibre_session is not None:
        if is_kids_mode():
            kids_filter = get_kids_sql_filter(calibre_session)
            allowed_ids = {
                r[0]
                for r in calibre_session.query(db.Books.id).filter(kids_filter).all()
            }
        elif scope_filter is not None and scope_filter is not True:
            allowed_ids = {
                r[0]
                for r in calibre_session.query(db.Books.id).filter(scope_filter).all()
            }

    hidden_ids = set()
    rep_map = {}
    for bs in all_sets:
        members = [
            item.book_id
            for item in bs.items
            if allowed_ids is None or item.book_id in allowed_ids
        ]
        if not members:
            continue
        rep_id = members[0]
        for bid in members[1:]:
            hidden_ids.add(bid)
        rep_map[rep_id] = {
            "id": bs.id,
            "name": bs.name,
            "author": bs.author or "",
            "count": len(members),
            "rep_book_id": rep_id,
        }
    return hidden_ids, rep_map


def get_book_set_info_for_book(book_id: int):
    """Return (BookSet, BookSetItem, total_visible_count) for a single book, or (None, None, 0)."""
    maybe_import_seed_booksets()
    item = (
        ub.session.query(ub.BookSetItem)
        .filter(ub.BookSetItem.book_id == book_id)
        .first()
    )
    if not item or not item.book_set:
        return None, None, 0
    bs = item.book_set
    if is_kids_mode():
        kids_filter = get_kids_sql_filter(calibre_db.session)
        member_ids = [i.book_id for i in bs.items]
        cnt = (
            calibre_db.session.query(db.Books.id)
            .filter(db.Books.id.in_(member_ids), kids_filter)
            .count()
        )
    else:
        cnt = len(bs.items)
    return bs, item, cnt


def update_book_set_membership(
    book_id: int,
    set_id_raw: str,
    new_set_name: str = "",
    vol_label: str = "",
    sort_order_raw: str = "",
) -> None:
    """Update a single book's book_set membership from the book edit form."""
    if is_kids_mode():
        return
    new_set_name = (new_set_name or "").strip()
    vol_label = (vol_label or "").strip()
    try:
        sort_order = int(sort_order_raw) if str(sort_order_raw).strip() else None
    except ValueError:
        sort_order = None

    # Remove existing membership(s) for this book
    ub.session.query(ub.BookSetItem).filter(ub.BookSetItem.book_id == book_id).delete()

    target_set_id = None
    if new_set_name:
        book = calibre_db.session.query(db.Books).filter(db.Books.id == book_id).first()
        author_str = ", ".join(a.name for a in book.authors) if book and book.authors else ""
        bs = ub.BookSet(name=new_set_name, author=author_str, description="", cover_path="")
        ub.session.add(bs)
        ub.session.flush()
        target_set_id = bs.id
    elif set_id_raw and str(set_id_raw).isdigit():
        target_set_id = int(set_id_raw)

    if target_set_id:
        if sort_order is None:
            max_order = (
                ub.session.query(func.max(ub.BookSetItem.sort_order))
                .filter(ub.BookSetItem.set_id == target_set_id)
                .scalar()
            )
            sort_order = (max_order or 0) + 1
        ub.session.add(
            ub.BookSetItem(
                set_id=target_set_id,
                book_id=book_id,
                sort_order=sort_order,
                vol_label=vol_label,
            )
        )
    ub.session.commit()


# ---------------------------------------------------------------------------
# Routes: Book Sets
# ---------------------------------------------------------------------------

@booksets.route("/booksets/toggle-collapse")
@login_required_if_no_ano
def toggle_collapse():
    current = bool(flask_session.get("collapse_sets", True))
    flask_session["collapse_sets"] = not current
    next_url = request.args.get("next") or request.referrer or url_for("web.index")
    return redirect(next_url)


@booksets.route("/booksets")
@login_required_if_no_ano
def list_booksets():
    maybe_import_seed_booksets()
    from .categories_mgr import get_booksets_category_bar
    q = (request.args.get("q") or "").strip()
    cat_group = (request.args.get("cat_group") or "").strip()
    cat_tag = (request.args.get("cat_tag") or "").strip()
    aud_scope = get_main_audience_scope()
    page = max(1, request.args.get("page", 1, type=int))
    per_page = config.config_books_per_page or 30

    query = ub.session.query(ub.BookSet)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (ub.BookSet.name.ilike(like)) | (ub.BookSet.author.ilike(like))
        )
    all_sets = query.order_by(ub.BookSet.name.asc()).all()

    allowed_ids = None
    if is_kids_mode():
        kids_filter = get_kids_sql_filter(calibre_db.session)
        allowed_ids = {
            r[0]
            for r in calibre_db.session.query(db.Books.id).filter(kids_filter).all()
        }
    elif aud_scope != "all":
        scope_filter = get_scope_sql_filter(calibre_db.session, aud_scope)
        allowed_ids = {
            r[0]
            for r in calibre_db.session.query(db.Books.id).filter(scope_filter).all()
        }

    visible_sets = []
    for bs in all_sets:
        mids = [
            i.book_id
            for i in bs.items
            if allowed_ids is None or i.book_id in allowed_ids
        ]
        if (is_kids_mode() or aud_scope != "all") and not mids:
            continue
        visible_sets.append(
            {
                "set": bs,
                "count": len(mids),
                "rep_book_id": mids[0] if mids else None,
                "member_ids": mids,
            }
        )

    cat_bar, set_to_groups, set_to_tags = get_booksets_category_bar(
        calibre_db.session,
        visible_sets,
        active_group=cat_group,
        active_tag=cat_tag,
    )

    if cat_tag:
        visible_sets = [
            item for item in visible_sets if cat_tag in set_to_tags.get(item["set"].id, ())
        ]
    elif cat_group:
        visible_sets = [
            item for item in visible_sets if cat_group in set_to_groups.get(item["set"].id, ())
        ]

    total = len(visible_sets)
    start = (page - 1) * per_page
    page_items = visible_sets[start : start + per_page]
    pagination = Pagination(page, per_page, total)

    return render_title_template(
        "booksets_list.html",
        sets=page_items,
        pagination=pagination,
        query=q,
        cat_bar=cat_bar,
        cat_bar_endpoint="booksets.list_booksets",
        aud_scope=aud_scope,
        title="套书合集",
        page="booksets",
    )


@booksets.route("/bookset/<int:set_id>")
@login_required_if_no_ano
def show_bookset(set_id):
    bs = ub.session.query(ub.BookSet).filter(ub.BookSet.id == set_id).first()
    if not bs:
        abort(404)

    items = list(bs.items)
    member_ids = [i.book_id for i in items]
    books_by_id = {}
    if member_ids:
        q = calibre_db.session.query(db.Books).filter(
            db.Books.id.in_(member_ids),
            calibre_db.common_filters(),
        )
        for b in q.all():
            books_by_id[b.id] = b

    aud_col = get_audience_column(calibre_db.session)
    aud_col_id = aud_col.id if aud_col else None

    ordered_books = []
    for it in items:
        b = books_by_id.get(it.book_id)
        if b is not None:
            ordered_books.append(
                {
                    "item": it,
                    "book": b,
                    "audience": get_book_audience_value(b, aud_col_id),
                }
            )

    if is_kids_mode() and not ordered_books:
        abort(404)

    # Determine current dominant audience for the set so the dropdown reflects saved state
    current_set_audience = "未分级"
    if ordered_books:
        counts = {}
        for v in ordered_books:
            a = v["audience"] or "未分级"
            counts[a] = counts.get(a, 0) + 1
        current_set_audience = max(counts.items(), key=lambda kv: kv[1])[0]

    all_tags = [
        r[0]
        for r in calibre_db.session.query(db.Tags.name).order_by(db.Tags.name.asc()).all()
    ]

    return render_title_template(
        "bookset_detail.html",
        bookset=bs,
        volumes=ordered_books,
        audiences=ALL_AUDIENCES,
        all_tags=all_tags,
        current_set_audience=current_set_audience,
        title=f"套书：{bs.name}",
        page="booksets",
    )


@booksets.route("/bookset/<int:set_id>/cover")
@login_required_if_no_ano
def get_bookset_cover(set_id):
    bs = ub.session.query(ub.BookSet).filter(ub.BookSet.id == set_id).first()
    if not bs:
        abort(404)

    # 1. Custom uploaded cover file
    if bs.cover_path and not bs.cover_path.startswith("book:"):
        full = os.path.join(_covers_dir(), bs.cover_path)
        if os.path.isfile(full):
            return send_from_directory(_covers_dir(), bs.cover_path)

    # 2. Cover linked to specific member book
    if bs.cover_path and bs.cover_path.startswith("book:"):
        try:
            bid = int(bs.cover_path.split(":", 1)[1])
            return get_book_cover(bid)
        except Exception:
            pass

    # 3. Fallback to first member book that actually has a real cover.jpg
    if bs.items:
        member_ids = [i.book_id for i in bs.items]
        book_with_cover = (
            calibre_db.session.query(db.Books)
            .filter(db.Books.id.in_(member_ids), db.Books.has_cover == 1)
            .first()
        )
        if book_with_cover is not None:
            return get_book_cover(book_with_cover.id)

    # 4. Generate a clean SVG cover with the book set's own title and author
    from .molly_portal import render_svg_cover_response
    return render_svg_cover_response(
        title=bs.name,
        author=bs.author or "",
        seed_id=bs.id + 10000,
        label=f"套书 · 共 {len(bs.items)} 册",
    )


@booksets.route("/bookset/create", methods=["GET", "POST"])
@login_required_if_no_ano
def create_bookset():
    _require_edit_permission()
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("套书名称不能为空", category="error")
            return redirect(url_for("booksets.create_bookset"))
        bs = ub.BookSet(
            name=name,
            author=(request.form.get("author") or "").strip(),
            description=(request.form.get("description") or "").strip(),
            cover_path="",
        )
        cover_file = request.files.get("cover_file")
        if cover_file and cover_file.filename:
            ext = os.path.splitext(secure_filename(cover_file.filename))[1].lower() or ".jpg"
            fname = f"set_{uuid.uuid4().hex}{ext}"
            cover_file.save(os.path.join(_covers_dir(), fname))
            bs.cover_path = fname
        ub.session.add(bs)
        ub.session.commit()
        flash(f"已创建套书《{bs.name}》", category="success")
        return redirect(url_for("booksets.edit_bookset", set_id=bs.id))

    return render_title_template(
        "bookset_edit.html",
        bookset=None,
        volumes=[],
        title="新建套书",
        page="booksets",
    )


@booksets.route("/bookset/<int:set_id>/edit", methods=["GET", "POST"])
@login_required_if_no_ano
def edit_bookset(set_id):
    _require_edit_permission()
    bs = ub.session.query(ub.BookSet).filter(ub.BookSet.id == set_id).first()
    if not bs:
        abort(404)

    if request.method == "POST":
        action = request.form.get("action", "save_meta")
        if action == "save_meta":
            name = (request.form.get("name") or "").strip()
            if name:
                bs.name = name
            bs.author = (request.form.get("author") or "").strip()
            bs.description = (request.form.get("description") or "").strip()

            cover_book_id = (request.form.get("cover_book_id") or "").strip()
            cover_file = request.files.get("cover_file")
            if cover_file and cover_file.filename:
                ext = os.path.splitext(secure_filename(cover_file.filename))[1].lower() or ".jpg"
                fname = f"set_{bs.id}_{uuid.uuid4().hex[:8]}{ext}"
                cover_file.save(os.path.join(_covers_dir(), fname))
                bs.cover_path = fname
            elif cover_book_id.isdigit():
                bs.cover_path = f"book:{cover_book_id}"

            # Update sort orders and labels
            for item in bs.items:
                so = request.form.get(f"sort_order_{item.id}")
                vl = request.form.get(f"vol_label_{item.id}")
                if so is not None and so.strip().isdigit():
                    item.sort_order = int(so.strip())
                if vl is not None:
                    item.vol_label = vl.strip()

            ub.session.commit()
            set_aud = (request.form.get("set_audience") or "").strip()
            if set_aud in ALL_AUDIENCES and bs.items:
                try:
                    member_ids = [i.book_id for i in bs.items]
                    set_books_audience(calibre_db.session, member_ids, set_aud)
                except Exception as ex:
                    log.error("Failed updating set audience in edit_bookset: %s", ex)
                    flash(f"套书分级保存失败：{ex}", category="error")
            flash("套书信息已保存", category="success")
        elif action == "add_books":
            raw_ids = request.form.getlist("add_book_ids")
            max_order = (
                ub.session.query(func.max(ub.BookSetItem.sort_order))
                .filter(ub.BookSetItem.set_id == bs.id)
                .scalar()
                or 0
            )
            existing_ids = {i.book_id for i in bs.items}
            added = 0
            for rid in raw_ids:
                if rid.isdigit():
                    bid = int(rid)
                    if bid not in existing_ids:
                        max_order += 1
                        ub.session.add(
                            ub.BookSetItem(set_id=bs.id, book_id=bid, sort_order=max_order)
                        )
                        existing_ids.add(bid)
                        added += 1
            ub.session.commit()
            flash(f"已添加 {added} 本分册到套书", category="success")
        elif action == "remove_item":
            item_id = request.form.get("item_id", type=int)
            if item_id:
                ub.session.query(ub.BookSetItem).filter(
                    ub.BookSetItem.id == item_id, ub.BookSetItem.set_id == bs.id
                ).delete()
                ub.session.commit()
                flash("已移出分册（电子书文件已保留）", category="success")

        return redirect(url_for("booksets.edit_bookset", set_id=bs.id))

    member_ids = [i.book_id for i in bs.items]
    books_by_id = {}
    if member_ids:
        for b in calibre_db.session.query(db.Books).filter(db.Books.id.in_(member_ids)).all():
            books_by_id[b.id] = b
    volumes = [
        {"item": it, "book": books_by_id[it.book_id]}
        for it in bs.items
        if it.book_id in books_by_id
    ]
    return render_title_template(
        "bookset_edit.html",
        bookset=bs,
        volumes=volumes,
        audiences=ALL_AUDIENCES,
        title=f"编辑套书：{bs.name}",
        page="booksets",
    )


@booksets.route("/bookset/<int:set_id>/delete", methods=["POST"])
@login_required_if_no_ano
def delete_bookset(set_id):
    _require_edit_permission()
    bs = ub.session.query(ub.BookSet).filter(ub.BookSet.id == set_id).first()
    if not bs:
        abort(404)
    name = bs.name
    ub.session.delete(bs)
    ub.session.commit()
    flash(f"已解散套书《{name}》（所有单书文件均已保留）", category="success")
    return redirect(url_for("booksets.list_booksets"))


@booksets.route("/bookset/<int:set_id>/set-audience", methods=["POST"])
@login_required_if_no_ano
def set_bookset_audience(set_id):
    _require_edit_permission()
    bs = ub.session.query(ub.BookSet).filter(ub.BookSet.id == set_id).first()
    if not bs:
        abort(404)
    rating = (request.form.get("audience") or "").strip()
    if rating not in ALL_AUDIENCES:
        flash("无效的分级选项", category="error")
        return redirect(url_for("booksets.show_bookset", set_id=set_id))
    member_ids = [i.book_id for i in bs.items]
    try:
        updated = set_books_audience(calibre_db.session, member_ids, rating)
        if updated > 0:
            flash(f"已将《{bs.name}》下 {updated} 本分册的分级统一设为「{rating}」", category="success")
        else:
            flash("未找到可更新的分册或阅读分级列（audience）不存在", category="error")
    except Exception as ex:
        calibre_db.session.rollback()
        log.error("Failed to set bookset audience for set %s: %s", set_id, ex)
        flash(f"保存分级失败：{ex}", category="error")
    return redirect(url_for("booksets.show_bookset", set_id=set_id))


@booksets.route("/bookset/<int:set_id>/set-tag", methods=["POST"])
@login_required_if_no_ano
def set_bookset_tag(set_id):
    _require_edit_permission()
    bs = ub.session.query(ub.BookSet).filter(ub.BookSet.id == set_id).first()
    if not bs:
        abort(404)
    tag_name = (request.form.get("new_tag_name") or "").strip() or (request.form.get("target_tag") or "").strip()
    tag_mode = (request.form.get("tag_mode") or "replace").strip()
    if not tag_name:
        flash("请选择或输入目标分类标签", category="error")
        return redirect(url_for("booksets.show_bookset", set_id=set_id))
    member_ids = [i.book_id for i in bs.items]
    try:
        updated = set_books_tag(calibre_db.session, member_ids, tag_name, mode=tag_mode)
        action_label = {"append": "追加", "remove": "移除"}.get(tag_mode, "更新")
        flash(f"已将《{bs.name}》下 {updated} 本分册的分类{action_label}为「{tag_name}」", category="success")
    except Exception as ex:
        calibre_db.session.rollback()
        log.error("Failed to set bookset tag for set %s: %s", set_id, ex)
        flash(f"保存套书分类失败：{ex}", category="error")
    return redirect(url_for("booksets.show_bookset", set_id=set_id))


@booksets.route("/booksets/api/search-books")
@login_required_if_no_ano
def api_search_books():
    _require_edit_permission()
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify([])
    like = f"%{q}%"
    books = (
        calibre_db.session.query(db.Books)
        .filter(
            (db.Books.title.ilike(like)) | (db.Books.author_sort.ilike(like))
        )
        .limit(30)
        .all()
    )
    from .molly_portal import get_book_display_title
    return jsonify(
        [
            {
                "id": b.id,
                "title": get_book_display_title(b, calibre_db.session),
                "author": ", ".join(a.name for a in b.authors),
            }
            for b in books
        ]
    )


# ---------------------------------------------------------------------------
# Routes: Audience Rating Workbench (人工分级工作台)
# ---------------------------------------------------------------------------

@booksets.route("/audience-manager")
@login_required_if_no_ano
def audience_manager():
    _require_edit_permission()
    aud_col = get_audience_column(calibre_db.session)
    aud_col_id = aud_col.id if aud_col else None

    filter_aud = (request.args.get("audience") or "").strip()
    filter_tag = (request.args.get("tag") or "").strip()
    filter_set_id = request.args.get("set_id", type=int)
    q = (request.args.get("q") or "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 50

    query = calibre_db.session.query(db.Books)
    if filter_aud and aud_col_id:
        cc_cls = db.cc_classes.get(aud_col_id)
        attr = getattr(db.Books, f"custom_column_{aud_col_id}", None)
        if cc_cls is not None and attr is not None:
            if filter_aud == "未分级":
                query = query.filter(
                    (~attr.any()) | (attr.any(cc_cls.value == "未分级"))
                )
            else:
                query = query.filter(attr.any(cc_cls.value == filter_aud))

    if filter_tag:
        query = query.filter(db.Books.tags.any(db.Tags.name == filter_tag))

    if filter_set_id:
        set_book_ids = [
            r[0]
            for r in ub.session.query(ub.BookSetItem.book_id)
            .filter(ub.BookSetItem.set_id == filter_set_id)
            .all()
        ]
        if set_book_ids:
            query = query.filter(db.Books.id.in_(set_book_ids))
        else:
            query = query.filter(db.Books.id == -1)

    if q:
        like = f"%{q}%"
        query = query.filter(
            (db.Books.title.ilike(like)) | (db.Books.author_sort.ilike(like))
        )

    total = query.count()
    books = (
        query.order_by(db.Books.id.asc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )
    pagination = Pagination(page, per_page, total)

    # Map book_id -> set name
    book_ids_on_page = [b.id for b in books]
    set_map = {}
    if book_ids_on_page:
        for item in (
            ub.session.query(ub.BookSetItem)
            .filter(ub.BookSetItem.book_id.in_(book_ids_on_page))
            .all()
        ):
            if item.book_set:
                set_map[item.book_id] = item.book_set

    rows = [
        {
            "book": b,
            "audience": get_book_audience_value(b, aud_col_id),
            "bookset": set_map.get(b.id),
        }
        for b in books
    ]

    all_tags = [
        r[0]
        for r in calibre_db.session.query(db.Tags.name).order_by(db.Tags.name.asc()).all()
    ]
    all_sets = ub.session.query(ub.BookSet).order_by(ub.BookSet.name.asc()).all()

    return render_title_template(
        "audience_manager.html",
        rows=rows,
        pagination=pagination,
        total=total,
        audiences=ALL_AUDIENCES,
        all_tags=all_tags,
        all_sets=all_sets,
        filter_aud=filter_aud,
        filter_tag=filter_tag,
        filter_set_id=filter_set_id,
        query=q,
        title="批量分级与分类工作台",
        page="audience_manager",
    )


@booksets.route("/audience-manager/batch", methods=["POST"])
@login_required_if_no_ano
def audience_manager_batch():
    _require_edit_permission()
    target_audience = (request.form.get("target_audience") or "").strip()
    raw_ids = request.form.getlist("book_ids")
    book_ids = [int(x) for x in raw_ids if str(x).isdigit()]

    if target_audience not in ALL_AUDIENCES:
        flash("请选择有效的目标分级", category="error")
    elif not book_ids:
        flash("请至少勾选一本书", category="error")
    else:
        updated = set_books_audience(calibre_db.session, book_ids, target_audience)
        flash(f"已批量将 {updated} 本书的分级设为「{target_audience}」", category="success")

    return redirect(request.referrer or url_for("booksets.audience_manager"))


@booksets.route("/audience-manager/batch-tag", methods=["POST"])
@login_required_if_no_ano
def audience_manager_batch_tag():
    _require_edit_permission()
    raw_ids = request.form.getlist("book_ids")
    book_ids = [int(x) for x in raw_ids if str(x).isdigit()]
    new_tag = (request.form.get("new_tag_name") or "").strip()
    selected_tag = (request.form.get("target_tag") or "").strip()
    tag_name = new_tag or selected_tag
    tag_mode = (request.form.get("tag_mode") or "replace").strip()

    if not book_ids:
        flash("请至少勾选一本书", category="error")
    elif not tag_name:
        flash("请选择或输入目标分类标签", category="error")
    else:
        try:
            updated = set_books_tag(calibre_db.session, book_ids, tag_name, mode=tag_mode)
            action_label = {"append": "追加", "remove": "移除"}.get(tag_mode, "修改")
            flash(f"已批量为 {updated} 本书{action_label}分类「{tag_name}」", category="success")
        except Exception as ex:
            calibre_db.session.rollback()
            log.error("Batch tag update failed: %s", ex)
            flash(f"批量分类失败：{ex}", category="error")
    return redirect(request.referrer or url_for("booksets.audience_manager"))


@booksets.route("/audience-manager/batch-bookset", methods=["POST"])
@login_required_if_no_ano
def audience_manager_batch_bookset():
    _require_edit_permission()
    raw_ids = request.form.getlist("book_ids")
    book_ids = [int(x) for x in raw_ids if str(x).isdigit()]
    new_set_name = (request.form.get("new_set_name") or "").strip()
    target_set_id_raw = (request.form.get("target_set_id") or "").strip()

    if not book_ids:
        flash("请至少勾选一本书", category="error")
        return redirect(request.referrer or url_for("booksets.audience_manager"))

    if not new_set_name and not target_set_id_raw.isdigit():
        flash("请选择已有套书，或输入新套书名称", category="error")
        return redirect(request.referrer or url_for("booksets.audience_manager"))

    try:
        if new_set_name:
            first_book = calibre_db.session.query(db.Books).filter(db.Books.id == book_ids[0]).first()
            author_str = ", ".join(a.name for a in first_book.authors) if first_book and first_book.authors else ""
            bs = ub.BookSet(name=new_set_name, author=author_str, description="", cover_path="")
            ub.session.add(bs)
            ub.session.flush()
        else:
            bs = ub.session.query(ub.BookSet).filter(ub.BookSet.id == int(target_set_id_raw)).first()
            if not bs:
                flash("所选套书不存在", category="error")
                return redirect(request.referrer or url_for("booksets.audience_manager"))

        max_order = (
            ub.session.query(func.max(ub.BookSetItem.sort_order))
            .filter(ub.BookSetItem.set_id == bs.id)
            .scalar()
            or 0
        )
        existing_in_target = {
            r[0]
            for r in ub.session.query(ub.BookSetItem.book_id)
            .filter(ub.BookSetItem.set_id == bs.id)
            .all()
        }
        added = 0
        for bid in book_ids:
            if bid in existing_in_target:
                continue
            # Remove from any previous set so a book stays cleanly in one set
            ub.session.query(ub.BookSetItem).filter(ub.BookSetItem.book_id == bid).delete()
            max_order += 1
            ub.session.add(ub.BookSetItem(set_id=bs.id, book_id=bid, sort_order=max_order))
            existing_in_target.add(bid)
            added += 1

        ub.session.commit()
        flash(f"已将 {added} 本书加入套书《{bs.name}》", category="success")
    except Exception as ex:
        ub.session.rollback()
        log.error("Batch bookset creation/assignment failed: %s", ex)
        flash(f"组成套书失败：{ex}", category="error")

    return redirect(request.referrer or url_for("booksets.audience_manager"))


@booksets.route("/audience-manager/api/update-title", methods=["POST"])
@login_required_if_no_ano
def audience_manager_update_title():
    _require_edit_permission()
    data = request.get_json(silent=True) or request.form
    book_id_raw = str(data.get("book_id") or "").strip()
    new_title = (data.get("title") or "").strip()
    if not book_id_raw.isdigit() or not new_title:
        return jsonify({"ok": False, "error": "书名不能为空"}), 400

    book_id = int(book_id_raw)
    try:
        calibre_db.create_functions(config)
        book = calibre_db.session.query(db.Books).filter(db.Books.id == book_id).first()
        if not book:
            return jsonify({"ok": False, "error": "书籍不存在"}), 404
        book.title = new_title
        book.sort = new_title
        calibre_db.session.commit()
        calibre_db.session.expire_all()
        from .molly_portal import get_book_display_title
        book = calibre_db.session.query(db.Books).filter(db.Books.id == book_id).first()
        return jsonify({
            "ok": True,
            "title": book.title,
            "full_title": get_book_display_title(book, calibre_db.session),
        })
    except Exception as ex:
        calibre_db.session.rollback()
        log.error("Inline title update failed for book %s: %s", book_id, ex)
        return jsonify({"ok": False, "error": str(ex)}), 500


# ---------------------------------------------------------------------------
# Background Job: Backfill missing EPUB descriptions into metadata.db
# ---------------------------------------------------------------------------

_BACKFILL_LOCK = threading.Lock()
_BACKFILL_STATE = {
    "running": False,
    "scanned": 0,
    "total": 0,
    "updated": 0,
    "done": False,
    "error": "",
}


def _extract_epub_desc(epub_path: str) -> str:
    import re
    import zipfile
    import xml.etree.ElementTree as ET
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            opf_path = None
            try:
                croot = ET.fromstring(zf.read("META-INF/container.xml"))
                for elem in croot.iter():
                    if elem.tag.endswith("rootfile") and elem.attrib.get("full-path"):
                        opf_path = elem.attrib["full-path"]
                        break
            except Exception:
                pass
            if not opf_path or opf_path not in zf.namelist():
                for name in zf.namelist():
                    if name.lower().endswith(".opf"):
                        opf_path = name
                        break
            if not opf_path:
                return ""
            root = ET.fromstring(zf.read(opf_path))
            for elem in root.iter():
                if elem.tag.lower().endswith("}description") or elem.tag.lower() == "description":
                    text = "".join(elem.itertext()).strip()
                    text = re.sub(r"\n{3,}", "\n\n", text).strip()
                    if len(text) >= 4:
                        return text
    except Exception:
        return ""
    return ""


def _run_backfill_thread(lib_dir: str):
    import sqlite3
    try:
        db_path = os.path.join(lib_dir, "metadata.db")
        conn = sqlite3.connect(db_path, timeout=15.0)
        conn.execute("PRAGMA busy_timeout = 10000")
        cur = conn.cursor()
        rows = cur.execute(
            """
            SELECT b.id, b.path, d.name, d.format
            FROM books b
            JOIN data d ON b.id = d.book
            LEFT JOIN comments c ON b.id = c.book
            WHERE UPPER(d.format) = 'EPUB'
              AND (c.text IS NULL OR TRIM(c.text) = '')
            ORDER BY b.id ASC
            """
        ).fetchall()

        with _BACKFILL_LOCK:
            _BACKFILL_STATE["total"] = len(rows)
            _BACKFILL_STATE["scanned"] = 0
            _BACKFILL_STATE["updated"] = 0

        batch = []
        scanned = 0
        updated = 0
        for bid, rel_path, file_name, fmt in rows:
            scanned += 1
            p = os.path.join(lib_dir, rel_path, f"{file_name}.{fmt.lower()}")
            if not os.path.isfile(p):
                alt = os.path.join(lib_dir, rel_path, f"{file_name}.{fmt.upper()}")
                p = alt if os.path.isfile(alt) else ""
            if p:
                desc = _extract_epub_desc(p)
                if desc:
                    batch.append((bid, desc))
                    updated += 1
            if len(batch) >= 200:
                cur.executemany("INSERT OR REPLACE INTO comments (book, text) VALUES (?, ?)", batch)
                conn.commit()
                batch.clear()
            if scanned % 100 == 0:
                with _BACKFILL_LOCK:
                    _BACKFILL_STATE["scanned"] = scanned
                    _BACKFILL_STATE["updated"] = updated

        if batch:
            cur.executemany("INSERT OR REPLACE INTO comments (book, text) VALUES (?, ?)", batch)
            conn.commit()
        conn.close()
        with _BACKFILL_LOCK:
            _BACKFILL_STATE["scanned"] = scanned
            _BACKFILL_STATE["updated"] = updated
            _BACKFILL_STATE["done"] = True
            _BACKFILL_STATE["running"] = False
    except Exception as ex:
        log.error("Description backfill failed: %s", ex)
        with _BACKFILL_LOCK:
            _BACKFILL_STATE["error"] = str(ex)
            _BACKFILL_STATE["running"] = False


@booksets.route("/audience-manager/backfill-descriptions", methods=["POST"])
@login_required_if_no_ano
def start_backfill_descriptions():
    _require_edit_permission()
    lib_dir = config.config_calibre_dir
    if not lib_dir or not os.path.isfile(os.path.join(lib_dir, "metadata.db")):
        return jsonify({"ok": False, "error": "书库路径未配置"}), 400
    with _BACKFILL_LOCK:
        if _BACKFILL_STATE["running"]:
            return jsonify({"ok": True, "state": dict(_BACKFILL_STATE)})
        _BACKFILL_STATE.update({
            "running": True,
            "scanned": 0,
            "total": 0,
            "updated": 0,
            "done": False,
            "error": "",
        })
    t = threading.Thread(target=_run_backfill_thread, args=(lib_dir,), daemon=True)
    t.start()
    return jsonify({"ok": True, "state": dict(_BACKFILL_STATE)})


@booksets.route("/audience-manager/backfill-status")
@login_required_if_no_ano
def backfill_descriptions_status():
    _require_edit_permission()
    with _BACKFILL_LOCK:
        return jsonify(dict(_BACKFILL_STATE))
