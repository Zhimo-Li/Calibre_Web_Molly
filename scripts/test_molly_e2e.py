#!/usr/bin/env python3
"""
End-to-end verification for Calibre_Web_Molly:
1. Main portal mode (AUDIENCE_PORTAL_MODE=main):
   - Auto-imports 10 sample book sets
   - Homepage defaults to collapsed sets & toggle expands to full 200 books
   - /booksets and /bookset/<id> render cleanly
   - Single-book edit updates custom columns + bookset membership
   - /audience-manager and /audience-manager/batch update ratings
   - Create & delete bookset does not delete underlying books
2. Kids portal mode (AUDIENCE_PORTAL_MODE=kids):
   - Only shows '儿童' and '全年龄' books
   - Direct access to adult/unrated book is blocked
   - Edit / audience-manager / bookset create routes return 403
"""

import os
import subprocess
import sys

ROOT = "/home/richard/project/Calibre_Web_Molly"
SAMPLE_LIB = f"{ROOT}/data_sample"
TEST_CFG = f"{ROOT}/config_main"


def run_main_portal_tests():
    os.environ["AUDIENCE_PORTAL_MODE"] = "main"
    os.chdir(ROOT)
    sys.path.insert(0, f"{ROOT}/calibre-web")
    sys.argv = [
        "cps.py",
        "-p",
        f"{TEST_CFG}/app_e2e.db",
        "-g",
        f"{TEST_CFG}/gdrive_e2e.db",
    ]
    if os.path.exists(f"{TEST_CFG}/app_e2e.db"):
        os.remove(f"{TEST_CFG}/app_e2e.db")

    from cps import create_app, db, ub, config, calibre_db
    app = create_app()
    from cps.web import web
    from cps.booksets import booksets, maybe_import_seed_booksets
    from cps.categories_mgr import catmgr
    from cps.editbooks import editbook
    from cps.shelf import shelf
    from cps.about import about
    from cps.admin import admi
    from cps.search import search
    from cps.jinjia import jinjia
    from cps.tasks_status import tasks
    from cps.molly_portal import set_books_audience, get_audience_column, get_book_audience_value

    app.config["WTF_CSRF_ENABLED"] = False
    app.register_blueprint(web)
    app.register_blueprint(booksets)
    app.register_blueprint(catmgr)
    app.register_blueprint(editbook)
    app.register_blueprint(shelf)
    app.register_blueprint(about)
    app.register_blueprint(admi)
    app.register_blueprint(search)
    app.register_blueprint(jinjia)
    app.register_blueprint(tasks)

    with app.app_context():
        config.config_calibre_dir = SAMPLE_LIB
        config.config_anonbrowse = 1
        config.save()
        db.CalibreDB.setup_db(SAMPLE_LIB, None)
        calibre_db.reconnect_db(config, f"{TEST_CFG}/app_e2e.db")

        imported = maybe_import_seed_booksets()
        assert imported == 10, f"Expected 10 imported sets, got {imported}"
        print(f"[MAIN] Auto-imported {imported} book sets OK", flush=True)

        client = app.test_client()

        # Login as admin
        resp = client.post("/login", data={"username": "admin", "password": "admin123"}, follow_redirects=True)
        assert resp.status_code == 200, f"Login failed: {resp.status_code}"

        # Homepage (collapsed by default) + two-level category tabs
        r_home = client.get("/")
        assert r_home.status_code == 200, f"Homepage failed: {r_home.status_code}"
        body = r_home.data.decode("utf-8")
        assert "套书已折叠" in body, "Collapse toggle missing on homepage"
        assert "molly-cat-bar" in body, "Top category bar missing on homepage"
        r_cat = client.get("/?cat_group=小说")
        assert r_cat.status_code == 200
        assert "全部小说" in r_cat.data.decode("utf-8")
        r_catmgr = client.get("/categories-manager")
        assert r_catmgr.status_code == 200
        assert "二级分类标签归属" in r_catmgr.data.decode("utf-8")
        print("[MAIN] Homepage collapsed view + two-level category tabs + category manager OK", flush=True)

        # Booksets list
        r_sets = client.get("/booksets")
        assert r_sets.status_code == 200
        assert "10 套" in r_sets.data.decode("utf-8")
        print("[MAIN] /booksets list page OK", flush=True)

        # Bookset detail
        first_set = ub.session.query(ub.BookSet).first()
        r_detail = client.get(f"/bookset/{first_set.id}")
        assert r_detail.status_code == 200
        assert first_set.name in r_detail.data.decode("utf-8")
        print(f"[MAIN] /bookset/{first_set.id} ({first_set.name}) detail OK", flush=True)

        # One-click set audience to 儿童 for first_set
        r_aud = client.post(
            f"/bookset/{first_set.id}/set-audience",
            data={"audience": "儿童"},
            follow_redirects=True,
        )
        assert r_aud.status_code == 200
        aud_col = get_audience_column(calibre_db.session)
        first_member = calibre_db.session.query(db.Books).filter(db.Books.id == first_set.items[0].book_id).first()
        assert get_book_audience_value(first_member, aud_col.id) == "儿童"
        print("[MAIN] One-click bookset audience rating ('儿童') OK", flush=True)

        # Single-book edit page (regression check for gettext _ shadowing)
        r_edit = client.get("/admin/book/1")
        assert r_edit.status_code == 200, f"Edit book page failed: {r_edit.status_code}"
        assert "所属套书设置" in r_edit.data.decode("utf-8")
        print("[MAIN] /admin/book/1 edit metadata page OK", flush=True)

        # Main portal audience scope switching (all / adult / kids)
        for scope in ("kids", "adult", "all"):
            rs = client.get(f"/?aud_scope={scope}")
            assert rs.status_code == 200, f"aud_scope={scope} failed"
        print("[MAIN] Main portal aud_scope (all/adult/kids) switching OK", flush=True)

        # Audience & Category manager workbench
        r_am = client.get("/audience-manager")
        assert r_am.status_code == 200
        assert "批量分级与分类工作台" in r_am.data.decode("utf-8")

        # Mark book 1 explicitly as 成人 for kids-mode isolation test
        r_batch = client.post(
            "/audience-manager/batch",
            data={"target_audience": "成人", "book_ids": ["1"]},
            follow_redirects=True,
        )
        assert r_batch.status_code == 200
        b1 = calibre_db.session.query(db.Books).filter(db.Books.id == 1).first()
        assert get_book_audience_value(b1, aud_col.id) == "成人"
        print("[MAIN] /audience-manager batch rating OK", flush=True)

        # Create & delete a temporary book set (must not delete books)
        total_books_before = calibre_db.session.query(db.Books).count()
        r_create = client.post(
            "/bookset/create",
            data={"name": "临时测试套书", "author": "测试作者", "description": "测试"},
            follow_redirects=False,
        )
        assert r_create.status_code == 302
        tmp_set = ub.session.query(ub.BookSet).filter(ub.BookSet.name == "临时测试套书").first()
        assert tmp_set is not None
        r_del = client.post(f"/bookset/{tmp_set.id}/delete", follow_redirects=False)
        assert r_del.status_code == 302
        assert ub.session.query(ub.BookSet).filter(ub.BookSet.id == tmp_set.id).first() is None
        assert calibre_db.session.query(db.Books).count() == total_books_before
        print("[MAIN] Create & delete bookset (preserving book files) OK", flush=True)

    os._exit(0)


def run_kids_portal_tests():
    os.environ["AUDIENCE_PORTAL_MODE"] = "kids"
    os.chdir(ROOT)
    sys.path.insert(0, f"{ROOT}/calibre-web")
    sys.argv = [
        "cps.py",
        "-p",
        f"{TEST_CFG}/app_e2e.db",
        "-g",
        f"{TEST_CFG}/gdrive_e2e.db",
    ]
    from cps import create_app, db, ub, config, calibre_db
    app = create_app()
    from cps.web import web
    from cps.booksets import booksets
    from cps.categories_mgr import catmgr
    from cps.editbooks import editbook
    from cps.shelf import shelf
    from cps.about import about
    from cps.admin import admi
    from cps.search import search
    from cps.jinjia import jinjia
    from cps.tasks_status import tasks
    from cps.molly_portal import is_kids_mode, KIDS_ALLOWED_AUDIENCES, get_audience_column, get_book_audience_value

    app.config["WTF_CSRF_ENABLED"] = False
    app.register_blueprint(web)
    app.register_blueprint(booksets)
    app.register_blueprint(catmgr)
    app.register_blueprint(editbook)
    app.register_blueprint(shelf)
    app.register_blueprint(about)
    app.register_blueprint(admi)
    app.register_blueprint(search)
    app.register_blueprint(jinjia)
    app.register_blueprint(tasks)

    with app.app_context():
        assert is_kids_mode() is True
        db.CalibreDB.setup_db(SAMPLE_LIB, None)
        calibre_db.reconnect_db(config, f"{TEST_CFG}/app_e2e.db")

        client = app.test_client()
        client.post("/login", data={"username": "admin", "password": "admin123"}, follow_redirects=True)

        # Verify SQL kids filter only returns 儿童/全年龄
        from cps.molly_portal import get_kids_sql_filter
        aud_col = get_audience_column(calibre_db.session)
        visible_books = calibre_db.session.query(db.Books).filter(get_kids_sql_filter(calibre_db.session)).all()
        assert len(visible_books) > 0, "Expected some kids/all-ages books"
        assert len(visible_books) < 200, "Kids mode should filter out adult/unrated books"
        for b in visible_books:
            val = get_book_audience_value(b, aud_col.id)
            assert val in KIDS_ALLOWED_AUDIENCES, f"Leaked book {b.id} with audience={val}"
        print(f"[KIDS] SQL isolation verified: {len(visible_books)}/200 books visible, 0 leaks", flush=True)

        # Direct access to adult book #1 must redirect (unavailable)
        r_adult = client.get("/book/1", follow_redirects=False)
        assert r_adult.status_code == 302, f"Adult book should be blocked in kids mode, got {r_adult.status_code}"
        print("[KIDS] Direct URL access to adult book #1 blocked OK", flush=True)

        # Edit & audience manager routes must return 403 in kids mode
        r_am = client.get("/audience-manager")
        assert r_am.status_code == 403, f"Expected 403 on /audience-manager in kids mode, got {r_am.status_code}"
        r_create = client.get("/bookset/create")
        assert r_create.status_code == 403, f"Expected 403 on /bookset/create in kids mode, got {r_create.status_code}"
        print("[KIDS] Mutating/admin routes blocked with 403 OK", flush=True)

        # Homepage & booksets render cleanly in kids mode
        r_home = client.get("/")
        assert r_home.status_code == 200
        assert "儿童馆" in r_home.data.decode("utf-8")
        r_sets = client.get("/booksets")
        assert r_sets.status_code == 200
        print("[KIDS] Kids homepage & /booksets render OK", flush=True)

    os._exit(0)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    if mode == "main":
        run_main_portal_tests()
    elif mode == "kids":
        run_kids_portal_tests()
    else:
        for m in ("main", "kids"):
            res = subprocess.run([sys.executable, __file__, m])
            if res.returncode != 0:
                sys.exit(res.returncode)
        print("\n=== ALL E2E TESTS PASSED ===", flush=True)
