# -*- coding: utf-8 -*-
"""
Two-level Category Navigation & Category Manager Blueprint for Calibre_Web_Molly.
- Groups Calibre tags into editable top-level groups + second-level sub-categories
- Supports dot-notation tags (e.g. '小说.侦探') automatically
- Works for both Books (/) and Book Sets (/booksets), respecting kids portal isolation
"""

from collections import defaultdict
from flask import Blueprint, abort, flash, redirect, request, url_for
from sqlalchemy import func

from . import calibre_db, db, logger, ub
from .cw_login import current_user
from .molly_portal import get_kids_sql_filter, is_kids_mode
from .render_template import render_title_template
from .usermanagement import login_required_if_no_ano

log = logger.create()
catmgr = Blueprint("catmgr", __name__)

DEFAULT_CATEGORY_TREE = [
    (
        "小说",
        [
            "文学小说", "小说", "小说经典", "小说刑侦推理", "小说惊悚悬疑", "小说恐怖悬疑",
            "推理", "小说武侠", "小说历史", "小说军事", "小说官场", "小说言情",
            "小说通俗", "小说网文", "小说纪实", "小说科幻", "小说魔幻", "科幻", "魔幻",
            "游戏电影小说合集",
        ],
    ),
    (
        "历史传记",
        [
            "历史", "历史读物中国", "历史读物国外", "历史传记", "传记", "企业传记",
            "军事", "地理",
        ],
    ),
    (
        "国学文学",
        [
            "古籍国学", "诗词", "散文", "文学", "文学评论", "写作", "文字", "中文",
            "神话", "获诺贝尔文学奖作家丛书", "杂著",
        ],
    ),
    (
        "艺术设计",
        [
            "艺术", "艺术绘画", "艺术影视", "艺术茶酒棋砚", "艺术史", "艺术音乐",
            "艺术建筑", "艺术摄影", "艺术书法篆刻", "艺术博物馆", "艺术戏曲",
            "艺术舞蹈", "艺术礼乐", "艺术医卜星象", "美学", "设计",
        ],
    ),
    (
        "社科哲学",
        [
            "哲学宗教", "佛道儒", "宗教", "马克思", "政治法律", "政治", "法律",
            "社会科学", "社会学", "社科", "人文", "人类学", "心理", "思维",
            "逻辑", "传播", "观察中国", "观察海外", "知日",
        ],
    ),
    (
        "经管商业",
        [
            "商业", "经济管理", "经济学", "经济读物", "管理", "金融", "职场理财",
            "统计", "成功励志", "社交沟通", "效率",
        ],
    ),
    (
        "科普科技",
        [
            "科普", "计算机技术", "数学", "医学健康", "养生",
        ],
    ),
    (
        "外语教育",
        [
            "外语", "外语学习", "外语工具", "教育", "教育学习", "古典教育学习",
            "教科书", "学习", "亲子教育",
        ],
    ),
    (
        "儿童绘本",
        [
            "儿童青少年", "童书", "DK百科", "漫画绘本", "漫画儿童青少年", "漫画",
            "800本 连环画 儿时记忆",
        ],
    ),
    (
        "生活旅行",
        [
            "生活", "旅行", "烹饪", "美食", "家庭", "运动", "游戏", "魔术", "猎奇",
        ],
    ),
    (
        "杂志工具",
        [
            "杂志", "百科", "工具", "工具书", "中文工具", "丛书", "套装", "其他", "看过",
        ],
    ),
]


def _require_edit_permission():
    if is_kids_mode() or not current_user.is_authenticated or not current_user.role_edit():
        abort(403)


def ensure_default_category_tree() -> None:
    """Seed default top-level category groups & mappings into app.db if empty."""
    try:
        if ub.session.query(ub.CategoryGroup).count() > 0:
            return
        if is_kids_mode():
            return
        for g_idx, (group_name, tag_list) in enumerate(DEFAULT_CATEGORY_TREE, 1):
            grp = ub.CategoryGroup(name=group_name, sort_order=g_idx * 10)
            ub.session.add(grp)
            ub.session.flush()
            for t_idx, tag_name in enumerate(tag_list, 1):
                ub.session.add(
                    ub.CategoryMapping(
                        group_id=grp.id,
                        tag_name=tag_name,
                        display_name=tag_name,
                        sort_order=t_idx * 10,
                    )
                )
        ub.session.commit()
    except Exception as ex:
        ub.session.rollback()
        log.error("Failed seeding default category tree: %s", ex)


def _get_group_and_mapping_lookup():
    """Return (groups_ordered, tag_to_group_name, tag_to_display_name)."""
    ensure_default_category_tree()
    groups = (
        ub.session.query(ub.CategoryGroup)
        .order_by(ub.CategoryGroup.sort_order.asc(), ub.CategoryGroup.id.asc())
        .all()
    )
    tag_to_group = {}
    tag_to_display = {}
    if groups:
        for g in groups:
            for m in g.mappings:
                tag_to_group[m.tag_name] = g.name
                tag_to_display[m.tag_name] = m.display_name or m.tag_name
        group_names = [g.name for g in groups]
    else:
        # Fallback if kids mode booted before main seeded
        group_names = [name for name, _ in DEFAULT_CATEGORY_TREE]
        for g_name, t_list in DEFAULT_CATEGORY_TREE:
            for t in t_list:
                tag_to_group[t] = g_name
                tag_to_display[t] = t
    return group_names, tag_to_group, tag_to_display


def resolve_tag_group(tag_name: str, tag_to_group: dict) -> tuple:
    """
    Resolve (group_name, sub_display_name) for a Calibre tag.
    Supports explicit DB mapping OR dot-notation (e.g. '小说.侦探').
    """
    if tag_name in tag_to_group:
        return tag_to_group[tag_name], tag_name
    if "." in tag_name:
        prefix, rest = tag_name.split(".", 1)
        if prefix.strip() and rest.strip():
            return prefix.strip(), rest.strip()
    return "未归类", tag_name


def get_group_tag_names(group_name: str, calibre_session) -> list:
    """Return all Tags.name values in metadata.db that belong to group_name."""
    if not group_name or calibre_session is None:
        return []
    _, tag_to_group, _ = _get_group_and_mapping_lookup()
    all_tags = [r[0] for r in calibre_session.query(db.Tags.name).all()]
    matched = []
    for t in all_tags:
        g_name, _ = resolve_tag_group(t, tag_to_group)
        if g_name == group_name:
            matched.append(t)
    return matched


def get_books_category_bar(
    calibre_session,
    active_group: str = "",
    active_tag: str = "",
    hidden_book_ids=None,
    extra_book_filter=None,
):
    """
    Build top-level & second-level category tab bar data for Books (/).
    Counts visible books (respecting kids mode, main audience scope & collapsed sets).
    """
    group_names, tag_to_group, tag_to_display = _get_group_and_mapping_lookup()
    if calibre_session is None:
        return {"groups": [], "sub_tags": [], "active_group": active_group, "active_tag": active_tag}

    kids_filter = get_kids_sql_filter(calibre_session)
    q = (
        calibre_session.query(db.Tags.name, func.count(func.distinct(db.Books.id)))
        .join(db.books_tags_link, db.Tags.id == db.books_tags_link.c.tag)
        .join(db.Books, db.Books.id == db.books_tags_link.c.book)
        .filter(kids_filter)
    )
    if extra_book_filter is not None and extra_book_filter is not True:
        q = q.filter(extra_book_filter)
    if hidden_book_ids:
        q = q.filter(db.Books.id.notin_(hidden_book_ids))
    tag_counts = dict(q.group_by(db.Tags.name).all())

    group_to_tags = defaultdict(list)
    group_totals = defaultdict(int)
    for tag_name, cnt in tag_counts.items():
        if cnt <= 0:
            continue
        g_name, sub_label = resolve_tag_group(tag_name, tag_to_group)
        disp = tag_to_display.get(tag_name, sub_label)
        group_to_tags[g_name].append({"tag": tag_name, "label": disp, "count": cnt})
        group_totals[g_name] += cnt

    # Build ordered top-level groups list
    ordered_groups = []
    seen = set()
    for g in group_names:
        if group_totals.get(g, 0) > 0:
            ordered_groups.append({"name": g, "count": group_totals[g]})
            seen.add(g)
    for g, cnt in sorted(group_totals.items(), key=lambda x: -x[1]):
        if g not in seen and cnt > 0:
            ordered_groups.append({"name": g, "count": cnt})

    # If active_tag is passed without active_group, infer active_group
    if active_tag and not active_group:
        active_group, _ = resolve_tag_group(active_tag, tag_to_group)

    sub_tags = []
    if active_group and active_group in group_to_tags:
        sub_tags = sorted(group_to_tags[active_group], key=lambda x: (-x["count"], x["label"]))

    return {
        "groups": ordered_groups,
        "sub_tags": sub_tags,
        "active_group": active_group,
        "active_tag": active_tag,
    }


def get_booksets_category_bar(calibre_session, visible_sets_with_mids: list, active_group: str = "", active_tag: str = ""):
    """
    Build top-level & second-level category tab bar data for Book Sets (/booksets).
    visible_sets_with_mids: list of dicts with {'set': BookSet, 'member_ids': [int, ...]}
    Also returns set_id -> set(tag_names) mapping for filtering.
    """
    group_names, tag_to_group, tag_to_display = _get_group_and_mapping_lookup()
    all_member_ids = set()
    for item in visible_sets_with_mids:
        all_member_ids.update(item["member_ids"])

    book_to_tags = defaultdict(set)
    if all_member_ids and calibre_session is not None:
        id_list = list(all_member_ids)
        for i in range(0, len(id_list), 500):
            chunk = id_list[i : i + 500]
            rows = (
                calibre_session.query(db.books_tags_link.c.book, db.Tags.name)
                .join(db.Tags, db.Tags.id == db.books_tags_link.c.tag)
                .filter(db.books_tags_link.c.book.in_(chunk))
                .all()
            )
            for bid, tname in rows:
                book_to_tags[bid].add(tname)

    set_to_tags = {}
    set_to_groups = {}
    group_set_ids = defaultdict(set)
    tag_set_ids = defaultdict(set)

    for item in visible_sets_with_mids:
        sid = item["set"].id
        stags = set()
        sgroups = set()
        for bid in item["member_ids"]:
            for tname in book_to_tags.get(bid, ()):
                stags.add(tname)
                g_name, _ = resolve_tag_group(tname, tag_to_group)
                sgroups.add(g_name)
                group_set_ids[g_name].add(sid)
                tag_set_ids[tname].add(sid)
        set_to_tags[sid] = stags
        set_to_groups[sid] = sgroups

    ordered_groups = []
    seen = set()
    for g in group_names:
        cnt = len(group_set_ids.get(g, ()))
        if cnt > 0:
            ordered_groups.append({"name": g, "count": cnt})
            seen.add(g)
    for g, sids in sorted(group_set_ids.items(), key=lambda x: -len(x[1])):
        if g not in seen and len(sids) > 0:
            ordered_groups.append({"name": g, "count": len(sids)})

    if active_tag and not active_group:
        active_group, _ = resolve_tag_group(active_tag, tag_to_group)

    sub_tags = []
    if active_group:
        for tname, sids in tag_set_ids.items():
            g_name, sub_label = resolve_tag_group(tname, tag_to_group)
            if g_name == active_group and len(sids) > 0:
                disp = tag_to_display.get(tname, sub_label)
                sub_tags.append({"tag": tname, "label": disp, "count": len(sids)})
        sub_tags.sort(key=lambda x: (-x["count"], x["label"]))

    bar = {
        "groups": ordered_groups,
        "sub_tags": sub_tags,
        "active_group": active_group,
        "active_tag": active_tag,
    }
    return bar, set_to_groups, set_to_tags


# ---------------------------------------------------------------------------
# Routes: Web Category Manager (分类管理编辑器)
# ---------------------------------------------------------------------------

@catmgr.route("/categories-manager")
@login_required_if_no_ano
def manage_categories():
    _require_edit_permission()
    ensure_default_category_tree()
    groups = (
        ub.session.query(ub.CategoryGroup)
        .order_by(ub.CategoryGroup.sort_order.asc(), ub.CategoryGroup.id.asc())
        .all()
    )
    mappings_by_tag = {m.tag_name: m for m in ub.session.query(ub.CategoryMapping).all()}

    tag_rows = (
        calibre_db.session.query(db.Tags.name, func.count(func.distinct(db.books_tags_link.c.book)))
        .outerjoin(db.books_tags_link, db.Tags.id == db.books_tags_link.c.tag)
        .group_by(db.Tags.name)
        .order_by(func.count(func.distinct(db.books_tags_link.c.book)).desc(), db.Tags.name.asc())
        .all()
    )

    tags_info = []
    for tname, cnt in tag_rows:
        m = mappings_by_tag.get(tname)
        tags_info.append(
            {
                "tag_name": tname,
                "count": cnt,
                "group_id": m.group_id if m else None,
                "display_name": m.display_name if (m and m.display_name) else tname,
            }
        )

    return render_title_template(
        "categories_manager.html",
        groups=groups,
        tags_info=tags_info,
        title="分类管理（一/二级分类）",
        page="categories_manager",
    )


@catmgr.route("/categories-manager/group/add", methods=["POST"])
@login_required_if_no_ano
def add_group():
    _require_edit_permission()
    name = (request.form.get("name") or "").strip()
    sort_order = request.form.get("sort_order", 100, type=int)
    if not name:
        flash("一级分类名称不能为空", category="error")
    elif ub.session.query(ub.CategoryGroup).filter(ub.CategoryGroup.name == name).first():
        flash(f"一级分类「{name}」已存在", category="error")
    else:
        ub.session.add(ub.CategoryGroup(name=name, sort_order=sort_order))
        ub.session.commit()
        flash(f"已新增一级分类「{name}」", category="success")
    return redirect(url_for("catmgr.manage_categories"))


@catmgr.route("/categories-manager/group/<int:group_id>/update", methods=["POST"])
@login_required_if_no_ano
def update_group(group_id):
    _require_edit_permission()
    grp = ub.session.query(ub.CategoryGroup).filter(ub.CategoryGroup.id == group_id).first()
    if not grp:
        abort(404)
    new_name = (request.form.get("name") or "").strip()
    new_order = request.form.get("sort_order", grp.sort_order, type=int)
    if new_name:
        grp.name = new_name
    grp.sort_order = new_order
    ub.session.commit()
    flash(f"已更新一级分类「{grp.name}」", category="success")
    return redirect(url_for("catmgr.manage_categories"))


@catmgr.route("/categories-manager/group/<int:group_id>/delete", methods=["POST"])
@login_required_if_no_ano
def delete_group(group_id):
    _require_edit_permission()
    grp = ub.session.query(ub.CategoryGroup).filter(ub.CategoryGroup.id == group_id).first()
    if grp:
        name = grp.name
        ub.session.delete(grp)
        ub.session.commit()
        flash(f"已删除一级分类「{name}」（其下标签自动转为未归类，不影响书本数据）", category="success")
    return redirect(url_for("catmgr.manage_categories"))


@catmgr.route("/categories-manager/mappings/save", methods=["POST"])
@login_required_if_no_ano
def save_mappings():
    _require_edit_permission()
    tag_names = request.form.getlist("tag_name")
    existing = {m.tag_name: m for m in ub.session.query(ub.CategoryMapping).all()}
    updated = 0
    for idx, tname in enumerate(tag_names):
        gid_raw = (request.form.get(f"group_for_{idx}") or "").strip()
        disp = (request.form.get(f"display_for_{idx}") or "").strip() or tname
        if gid_raw.isdigit():
            gid = int(gid_raw)
            if tname in existing:
                existing[tname].group_id = gid
                existing[tname].display_name = disp
            else:
                ub.session.add(
                    ub.CategoryMapping(group_id=gid, tag_name=tname, display_name=disp, sort_order=idx * 10)
                )
            updated += 1
        else:
            if tname in existing:
                ub.session.delete(existing[tname])
    ub.session.commit()
    flash(f"已保存 {updated} 条二级分类归属关系", category="success")
    return redirect(url_for("catmgr.manage_categories"))


def rename_or_merge_tag(calibre_session, old_name: str, new_name: str) -> bool:
    """
    Rename a tag in Calibre metadata.db (or merge into new_name if it already exists),
    and keep app.db CategoryMapping in sync.
    """
    old_name = (old_name or "").strip()
    new_name = (new_name or "").strip()
    if not old_name or not new_name or old_name == new_name:
        return False

    old_tag = calibre_session.query(db.Tags).filter(db.Tags.name == old_name).first()
    if old_tag is None:
        return False

    existing_new = calibre_session.query(db.Tags).filter(db.Tags.name == new_name).first()
    if existing_new is None:
        old_tag.name = new_name
    else:
        # Merge old_tag books into existing_new without violating unique (book, tag)
        old_book_ids = [
            r[0]
            for r in calibre_session.query(db.books_tags_link.c.book)
            .filter(db.books_tags_link.c.tag == old_tag.id)
            .all()
        ]
        new_book_ids = {
            r[0]
            for r in calibre_session.query(db.books_tags_link.c.book)
            .filter(db.books_tags_link.c.tag == existing_new.id)
            .all()
        }
        to_insert = [
            {"book": bid, "tag": existing_new.id}
            for bid in old_book_ids
            if bid not in new_book_ids
        ]
        if to_insert:
            calibre_session.execute(db.books_tags_link.insert(), to_insert)
        calibre_session.execute(
            db.books_tags_link.delete().where(db.books_tags_link.c.tag == old_tag.id)
        )
        calibre_session.delete(old_tag)

    # Sync CategoryMapping in app.db
    old_map = ub.session.query(ub.CategoryMapping).filter(ub.CategoryMapping.tag_name == old_name).first()
    new_map = ub.session.query(ub.CategoryMapping).filter(ub.CategoryMapping.tag_name == new_name).first()
    if old_map:
        if new_map:
            ub.session.delete(old_map)
        else:
            old_map.tag_name = new_name
            if not old_map.display_name or old_map.display_name == old_name:
                old_map.display_name = new_name
    return True


@catmgr.route("/categories-manager/tags/batch-rename", methods=["POST"])
@login_required_if_no_ano
def batch_rename_tags():
    _require_edit_permission()
    mode = request.form.get("mode", "replace")
    selected_tags = request.form.getlist("selected_tags")
    if not selected_tags:
        flash("请先在下方表格中勾选要改名的标签", category="error")
        return redirect(url_for("catmgr.manage_categories"))

    changed = 0
    try:
        if mode == "single_target":
            target_name = (request.form.get("target_name") or "").strip()
            if not target_name:
                flash("请输入目标标签名", category="error")
                return redirect(url_for("catmgr.manage_categories"))
            for old_name in selected_tags:
                if rename_or_merge_tag(calibre_db.session, old_name, target_name):
                    changed += 1
        else:
            find_text = request.form.get("find_text") or ""
            replace_text = request.form.get("replace_text") or ""
            if not find_text:
                flash("请输入要替换/删除的文字（例如：小说）", category="error")
                return redirect(url_for("catmgr.manage_categories"))
            for old_name in selected_tags:
                new_name = old_name.replace(find_text, replace_text).strip()
                if new_name and new_name != old_name:
                    if rename_or_merge_tag(calibre_db.session, old_name, new_name):
                        changed += 1

        calibre_db.session.commit()
        calibre_db.session.expire_all()
        ub.session.commit()
        if changed > 0:
            flash(f"已成功批量修改/合并 {changed} 个标签（已同步写入 metadata.db）", category="success")
        else:
            flash("没有标签发生变化（请检查替换关键词是否匹配所选标签）", category="warning")
    except Exception as ex:
        calibre_db.session.rollback()
        ub.session.rollback()
        log.error("Batch rename tags failed: %s", ex)
        flash(f"批量修改标签失败：{ex}", category="error")

    return redirect(url_for("catmgr.manage_categories"))


@catmgr.route("/categories-manager/mappings/batch-group", methods=["POST"])
@login_required_if_no_ano
def batch_assign_group():
    _require_edit_permission()
    selected_tags = request.form.getlist("selected_tags")
    gid_raw = (request.form.get("target_group_id") or "").strip()
    if not selected_tags:
        flash("请先在下方表格中勾选要调整归属的标签", category="error")
        return redirect(url_for("catmgr.manage_categories"))

    existing = {m.tag_name: m for m in ub.session.query(ub.CategoryMapping).all()}
    updated = 0
    for idx, tname in enumerate(selected_tags):
        if gid_raw.isdigit():
            gid = int(gid_raw)
            if tname in existing:
                existing[tname].group_id = gid
            else:
                ub.session.add(
                    ub.CategoryMapping(group_id=gid, tag_name=tname, display_name=tname, sort_order=idx * 10)
                )
            updated += 1
        elif gid_raw == "unassign":
            if tname in existing:
                ub.session.delete(existing[tname])
                updated += 1
    ub.session.commit()
    flash(f"已批量调整 {updated} 个标签的一级分类归属", category="success")
    return redirect(url_for("catmgr.manage_categories"))
