#!/usr/bin/env python3
"""
Migrate cleaned ebook records and book_sets from ebookdatabase.db into a
standard Calibre library (metadata.db + book files + covers) and a book_sets
seed file for Calibre_Web_Molly.

Features:
- Initializes an authentic Calibre metadata.db + 7 Custom Columns via calibredb
- Fast direct SQLite bulk import (handles 23k+ books in seconds)
- Preserves standard Calibre fields + custom columns:
    subtitle, author_origin, edition, details, volume, orig_folder, audience
- Supports --sample (includes books from top book_sets + standalone books)
- Supports --path-remap OLD=NEW for NAS / WSL path translation
- Supports --allow-missing to generate valid placeholder EPUBs for local UI dev
"""

import argparse
import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple


CUSTOM_COLUMNS = [
    ("subtitle", "副标题", "text", False, None),
    ("author_origin", "作者国籍/朝代", "text", True, None),
    ("edition", "版本", "text", False, None),
    ("details", "明细", "comments", False, None),
    ("volume", "卷册", "text", False, None),
    ("orig_folder", "原始分类", "text", False, None),
    (
        "audience",
        "阅读分级",
        "enumeration",
        False,
        json.dumps(
            {
                "enum_values": ["未分级", "儿童", "全年龄", "成人"],
                "enum_colors": ["gray", "green", "blue", "red"],
                "use_decorations": 0,
            },
            ensure_ascii=False,
        ),
    ),
]


def sanitize_filename(name: str, max_len: int = 80) -> str:
    if not name:
        return "Unknown"
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name).strip(" .")
    if not cleaned:
        return "Unknown"
    return cleaned[:max_len].strip(" .") or "Unknown"


def split_authors(raw: Optional[str]) -> List[str]:
    if not raw or not raw.strip():
        return ["佚名"]
    parts = re.split(r"[、,，;&/]+", raw.strip())
    result = [p.strip() for p in parts if p.strip()]
    return result or ["佚名"]


def split_tags(raw: Optional[str]) -> List[str]:
    if not raw or not raw.strip():
        return []
    parts = re.split(r"[、,，;/|]+", raw.strip())
    return [p.strip() for p in parts if p.strip()]


def create_placeholder_epub(dest_path: Path, title: str, author: str, description: str) -> None:
    """Create a minimal valid EPUB 2 file so Calibre-Web's epub.js reader works."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    book_uuid = str(uuid.uuid4())
    safe_title = (title or "Untitled").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    safe_author = (author or "Unknown").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    safe_desc = (description or "测试占位电子书内容，用于验证 Calibre_Web_Molly 在线阅读器。").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    with zipfile.ZipFile(dest_path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>""",
        )
        zf.writestr(
            "OEBPS/content.opf",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="BookId" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>{safe_title}</dc:title>
    <dc:creator>{safe_author}</dc:creator>
    <dc:language>zh</dc:language>
    <dc:identifier id="BookId">urn:uuid:{book_uuid}</dc:identifier>
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="ch1" href="chapter1.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine toc="ncx">
    <itemref idref="ch1"/>
  </spine>
</package>""",
        )
        zf.writestr(
            "OEBPS/toc.ncx",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head><meta name="dtb:uid" content="urn:uuid:{book_uuid}"/></head>
  <docTitle><text>{safe_title}</text></docTitle>
  <navMap>
    <navPoint id="navPoint-1" playOrder="1">
      <navLabel><text>第一章</text></navLabel>
      <content src="chapter1.xhtml"/>
    </navPoint>
  </navMap>
</ncx>""",
        )
        zf.writestr(
            "OEBPS/chapter1.xhtml",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">
<html xmlns="http://www.w3.org/1999/xhtml">
<head><title>{safe_title}</title></head>
<body>
  <h1>{safe_title}</h1>
  <p><strong>作者：</strong>{safe_author}</p>
  <hr/>
  <p>{safe_desc}</p>
</body>
</html>""",
        )


def init_calibre_library(lib_dir: Path) -> Dict[str, int]:
    """Use calibredb to initialize a clean Calibre metadata.db and add custom columns."""
    if lib_dir.exists():
        shutil.rmtree(lib_dir)
    lib_dir.mkdir(parents=True, exist_ok=True)

    # Trigger Calibre to create a fresh metadata.db
    subprocess.run(
        ["calibredb", "list", "--with-library", str(lib_dir)],
        check=True,
        capture_output=True,
    )

    for label, name, datatype, is_multiple, display in CUSTOM_COLUMNS:
        cmd = [
            "calibredb",
            "add_custom_column",
            "--with-library",
            str(lib_dir),
        ]
        if is_multiple:
            cmd.append("--is-multiple")
        if display:
            cmd.extend(["--display", display])
        cmd.extend([label, name, datatype])
        subprocess.run(cmd, check=True, capture_output=True)

    conn = sqlite3.connect(str(lib_dir / "metadata.db"))
    col_map = dict(conn.execute("SELECT label, id FROM custom_columns").fetchall())
    conn.close()
    return col_map


def extract_cover_from_epub(epub_path: Path, cover_dest: Path) -> bool:
    """Best-effort cover image extraction from an EPUB archive."""
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            names = zf.namelist()
            candidates = [
                n
                for n in names
                if re.search(r"cover.*\.(jpe?g|png)$", n, re.IGNORECASE)
            ]
            if not candidates:
                candidates = [
                    n
                    for n in names
                    if re.search(r"\.(jpe?g|png)$", n, re.IGNORECASE)
                ]
            if candidates:
                data = zf.read(candidates[0])
                if len(data) > 512:
                    cover_dest.write_bytes(data)
                    return True
    except Exception:
        pass
    return False


def select_source_data(
    src_conn: sqlite3.Connection,
    sample_books: Optional[int],
    sample_sets: Optional[int],
) -> Tuple[List[sqlite3.Row], List[sqlite3.Row], Dict[int, List[int]]]:
    src_conn.row_factory = sqlite3.Row
    cur = src_conn.cursor()

    if sample_books is not None:
        n_sets = sample_sets if sample_sets is not None else 10
        # Pick representative sets (with 3..15 shelf members so sample is diverse)
        sets = cur.execute(
            """
            SELECT s.id, s.set_name, s.author, s.note, COUNT(m.book_id) AS cnt
            FROM book_sets s
            JOIN book_set_members m ON s.id = m.set_id
            JOIN book_shelf_links l ON m.book_id = l.book_id AND l.shelf_status = '上架'
            GROUP BY s.id
            HAVING cnt BETWEEN 3 AND 15
            ORDER BY cnt DESC, s.id ASC
            LIMIT ?
            """,
            (n_sets,),
        ).fetchall()
        set_ids = [r["id"] for r in sets]
        set_members: Dict[int, List[int]] = {}
        picked_book_ids: List[int] = []
        picked_set = set()

        for sid in set_ids:
            mids = [
                r[0]
                for r in cur.execute(
                    """
                    SELECT m.book_id
                    FROM book_set_members m
                    JOIN book_shelf_links l ON m.book_id = l.book_id AND l.shelf_status = '上架'
                    JOIN db d ON d."书籍ID" = m.book_id
                    WHERE m.set_id = ?
                    ORDER BY d."卷册" ASC, d."书名_无副标题" ASC, d."书籍ID" ASC
                    """,
                    (sid,),
                ).fetchall()
            ]
            set_members[sid] = mids
            for bid in mids:
                if bid not in picked_set:
                    picked_set.add(bid)
                    picked_book_ids.append(bid)

        remaining = max(0, sample_books - len(picked_book_ids))
        if remaining > 0:
            # Prefer standalone books with rich metadata
            extras = [
                r[0]
                for r in cur.execute(
                    """
                    SELECT d."书籍ID"
                    FROM db d
                    JOIN book_shelf_links l ON d."书籍ID" = l.book_id
                    WHERE l.shelf_status = '上架'
                      AND d."书籍ID" NOT IN (SELECT book_id FROM book_set_members)
                    ORDER BY
                      (CASE WHEN d."副标题" IS NOT NULL AND d."副标题" != '' THEN 1 ELSE 0 END)
                      + (CASE WHEN d."作者国籍或朝代" IS NOT NULL AND d."作者国籍或朝代" != '' THEN 1 ELSE 0 END)
                      + (CASE WHEN d."版本" IS NOT NULL AND d."版本" != '' THEN 1 ELSE 0 END) DESC,
                      d."书籍ID" ASC
                    LIMIT ?
                    """,
                    (remaining,),
                ).fetchall()
            ]
            for bid in extras:
                if bid not in picked_set:
                    picked_set.add(bid)
                    picked_book_ids.append(bid)

        placeholders = ",".join("?" for _ in picked_book_ids)
        books = cur.execute(
            f'SELECT * FROM db WHERE "书籍ID" IN ({placeholders}) ORDER BY "书籍ID" ASC',
            picked_book_ids,
        ).fetchall()
        return books, sets, set_members

    # Full mode: all 上架 books & all book_sets that have at least 1 上架 member
    books = cur.execute(
        """
        SELECT d.*
        FROM db d
        JOIN book_shelf_links l ON d."书籍ID" = l.book_id
        WHERE l.shelf_status = '上架'
        ORDER BY d."书籍ID" ASC
        """
    ).fetchall()
    shelf_ids = {r["书籍ID"] for r in books}
    sets = cur.execute(
        "SELECT id, set_name, author, note FROM book_sets ORDER BY id ASC"
    ).fetchall()
    set_members = {}
    valid_sets = []
    for s in sets:
        mids = [
            r[0]
            for r in cur.execute(
                """
                SELECT m.book_id
                FROM book_set_members m
                JOIN db d ON d."书籍ID" = m.book_id
                WHERE m.set_id = ?
                ORDER BY d."卷册" ASC, d."书名_无副标题" ASC, d."书籍ID" ASC
                """,
                (s["id"],),
            ).fetchall()
            if r[0] in shelf_ids
        ]
        if mids:
            valid_sets.append(s)
            set_members[s["id"]] = mids
    return books, valid_sets, set_members


def remap_path(orig_path: Optional[str], remaps: List[Tuple[str, str]]) -> Optional[Path]:
    if not orig_path:
        return None
    p = orig_path
    for old, new in remaps:
        if p.startswith(old):
            p = new + p[len(old) :]
            break
    return Path(p)


def migrate(args: argparse.Namespace) -> None:
    src_db = Path(args.source_db).resolve()
    out_dir = Path(args.output_dir).resolve()
    remaps: List[Tuple[str, str]] = []
    for item in args.path_remap or []:
        if "=" not in item:
            raise ValueError(f"Invalid --path-remap value: {item}")
        old, new = item.split("=", 1)
        remaps.append((old, new))

    print(f"[1/4] Initializing Calibre library at {out_dir} ...")
    col_map = init_calibre_library(out_dir)
    print(f"      Custom columns created: {col_map}")

    src_conn = sqlite3.connect(str(src_db))
    books, sets, set_members = select_source_data(
        src_conn,
        sample_books=args.limit if args.sample or args.limit else None,
        sample_sets=args.sample_sets,
    )
    print(f"[2/4] Selected {len(books)} books and {len(sets)} book_sets from {src_db.name}")

    dst_conn = sqlite3.connect(str(out_dir / "metadata.db"))
    dst_conn.create_function("title_sort", 1, lambda x: x or "")
    dst_conn.create_function("uuid4", 0, lambda: str(uuid.uuid4()))
    dst_conn.execute("PRAGMA synchronous = OFF")
    dst_conn.execute("PRAGMA journal_mode = MEMORY")
    cur = dst_conn.cursor()

    # Caches to avoid repeated SELECTs
    author_cache: Dict[str, int] = {}
    tag_cache: Dict[str, int] = {}
    pub_cache: Dict[str, int] = {}
    series_cache: Dict[str, int] = {}
    cc_value_cache: Dict[Tuple[int, str], int] = {}
    lang_id_zh: Optional[int] = None

    def get_or_create(table: str, cache: Dict[str, int], name: str, has_sort: bool = False) -> int:
        if name in cache:
            return cache[name]
        row = cur.execute(f"SELECT id FROM {table} WHERE name = ?", (name,)).fetchone()
        if row:
            cache[name] = row[0]
            return row[0]
        if has_sort:
            cur.execute(f"INSERT INTO {table} (name, sort) VALUES (?, ?)", (name, name))
        else:
            cur.execute(f"INSERT INTO {table} (name) VALUES (?)", (name,))
        cache[name] = cur.lastrowid
        return cache[name]

    def set_custom_value(book_id: int, label: str, value: Optional[str], normalized: bool = True) -> None:
        if value is None or not str(value).strip():
            return
        cid = col_map[label]
        val = str(value).strip()
        if not normalized:
            # comments-like custom column stores (book, value) directly
            cur.execute(
                f"INSERT OR REPLACE INTO custom_column_{cid} (book, value) VALUES (?, ?)",
                (book_id, val),
            )
            return
        key = (cid, val)
        if key not in cc_value_cache:
            row = cur.execute(
                f"SELECT id FROM custom_column_{cid} WHERE value = ?", (val,)
            ).fetchone()
            if row:
                cc_value_cache[key] = row[0]
            else:
                cur.execute(f"INSERT INTO custom_column_{cid} (value) VALUES (?)", (val,))
                cc_value_cache[key] = cur.lastrowid
        cur.execute(
            f"INSERT OR IGNORE INTO books_custom_column_{cid}_link (book, value) VALUES (?, ?)",
            (book_id, cc_value_cache[key]),
        )

    # Ensure 'zho' language exists
    row = cur.execute("SELECT id FROM languages WHERE lang_code = 'zho'").fetchone()
    if row:
        lang_id_zh = row[0]
    else:
        cur.execute("INSERT INTO languages (lang_code) VALUES ('zho')")
        lang_id_zh = cur.lastrowid

    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
    old_to_new_id: Dict[int, int] = {}
    stats = {"copied": 0, "placeholder": 0, "missing_skipped": 0, "covers": 0}
    audience_counts: Dict[str, int] = {}

    print(f"[3/4] Writing books & metadata into {out_dir / 'metadata.db'} ...")
    for idx, b in enumerate(books, 1):
        old_id = b["书籍ID"]
        title = (b["书名_无副标题"] or b["清洗书名"] or b["原始书名"] or f"Book_{old_id}").strip()
        authors = split_authors(b["作者"])
        primary_author = authors[0]
        author_sort = " & ".join(authors)
        fmt = (b["格式"] or "epub").strip().lower()
        src_path = remap_path(b["路径"], remaps)

        file_exists = bool(src_path and src_path.is_file())
        if not file_exists and not args.allow_missing:
            stats["missing_skipped"] += 1
            continue

        book_uuid = str(uuid.uuid4())
        # Insert book row first to get calibre book_id
        cur.execute(
            """
            INSERT INTO books (
                title, sort, timestamp, pubdate, series_index, author_sort,
                isbn, lccn, path, flags, uuid, has_cover, last_modified
            ) VALUES (?, ?, ?, ?, 1.0, ?, '', '', '', 1, ?, 0, ?)
            """,
            (title, title, now_iso, now_iso, author_sort, book_uuid, now_iso),
        )
        new_id = cur.lastrowid
        old_to_new_id[old_id] = new_id

        safe_author_dir = sanitize_filename(primary_author, 60)
        safe_title_dir = f"{sanitize_filename(title, 60)} ({new_id})"
        rel_path = f"{safe_author_dir}/{safe_title_dir}"
        book_dir = out_dir / rel_path
        book_dir.mkdir(parents=True, exist_ok=True)

        base_name = f"{sanitize_filename(title, 60)} - {sanitize_filename(primary_author, 40)}"
        has_cover = 0

        if file_exists:
            dest_file = book_dir / f"{base_name}.{fmt}"
            if args.link_mode == "hardlink":
                try:
                    os.link(src_path, dest_file)
                except OSError:
                    shutil.copy2(src_path, dest_file)
            else:
                shutil.copy2(src_path, dest_file)
            file_size = dest_file.stat().st_size
            actual_fmt = fmt.upper()
            stats["copied"] += 1
            if fmt == "epub" and extract_cover_from_epub(dest_file, book_dir / "cover.jpg"):
                has_cover = 1
                stats["covers"] += 1
        else:
            dest_file = book_dir / f"{base_name}.epub"
            create_placeholder_epub(dest_file, title, author_sort, b["描述"] or "")
            file_size = dest_file.stat().st_size
            actual_fmt = "EPUB"
            stats["placeholder"] += 1

        cur.execute(
            "UPDATE books SET path = ?, has_cover = ? WHERE id = ?",
            (rel_path, has_cover, new_id),
        )
        cur.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, ?, ?, ?)",
            (new_id, actual_fmt, file_size, base_name),
        )
        cur.execute(
            "INSERT INTO books_languages_link (book, lang_code, item_order) VALUES (?, ?, 0)",
            (new_id, lang_id_zh),
        )

        # Authors
        for a in authors:
            aid = get_or_create("authors", author_cache, a, has_sort=True)
            cur.execute(
                "INSERT OR IGNORE INTO books_authors_link (book, author) VALUES (?, ?)",
                (new_id, aid),
            )

        # Publisher
        if b["出版社"] and b["出版社"].strip():
            pid = get_or_create("publishers", pub_cache, b["出版社"].strip())
            cur.execute(
                "INSERT OR IGNORE INTO books_publishers_link (book, publisher) VALUES (?, ?)",
                (new_id, pid),
            )

        # Series (大丛书/文库)
        if b["系列"] and b["系列"].strip():
            sid = get_or_create("series", series_cache, b["系列"].strip(), has_sort=True)
            cur.execute(
                "INSERT OR IGNORE INTO books_series_link (book, series) VALUES (?, ?)",
                (new_id, sid),
            )

        # Tags (分类)
        for t in split_tags(b["分类"]):
            tid = get_or_create("tags", tag_cache, t)
            cur.execute(
                "INSERT OR IGNORE INTO books_tags_link (book, tag) VALUES (?, ?)",
                (new_id, tid),
            )

        # Comments (描述)
        if b["描述"] and b["描述"].strip():
            cur.execute(
                "INSERT OR REPLACE INTO comments (book, text) VALUES (?, ?)",
                (new_id, b["描述"].strip()),
            )

        # Custom Columns
        set_custom_value(new_id, "subtitle", b["副标题"], normalized=True)
        for origin in split_tags(b["作者国籍或朝代"]):
            set_custom_value(new_id, "author_origin", origin, normalized=True)
        set_custom_value(new_id, "edition", b["版本"], normalized=True)
        set_custom_value(new_id, "details", b["明细"], normalized=False)
        set_custom_value(new_id, "volume", b["卷册"], normalized=True)
        set_custom_value(new_id, "orig_folder", b["文件夹分类"], normalized=True)
        # Audience rating: prefer "阅读分级" from ebookdatabase.db (aligned with enum values)
        valid_audiences = {"未分级", "儿童", "全年龄", "成人"}
        raw_audience = (b["阅读分级"] or "").strip() if "阅读分级" in b.keys() else ""
        audience = raw_audience if raw_audience in valid_audiences else "未分级"
        if args.sample_demo_ratings and audience == "未分级":
            cat = (b["分类"] or "") + (b["书名_无副标题"] or "")
            if any(k in cat for k in ["少儿", "童书", "皮皮鲁", "绘本", "儿童", "童话"]):
                audience = "儿童"
            elif idx % 5 == 0:
                audience = "全年龄"
            elif idx % 3 == 0:
                audience = "成人"
        set_custom_value(new_id, "audience", audience, normalized=True)
        audience_counts[audience] = audience_counts.get(audience, 0) + 1

        if idx % 2000 == 0:
            dst_conn.commit()
            print(f"      Processed {idx}/{len(books)} books...")

    dst_conn.commit()
    dst_conn.close()
    src_conn.close()

    # Export book_sets seed JSON (with mapped Calibre book IDs)
    seed_sets = []
    for s in sets:
        mapped_members = []
        for order_idx, old_bid in enumerate(set_members.get(s["id"], []), 1):
            if old_bid in old_to_new_id:
                mapped_members.append(
                    {
                        "book_id": old_to_new_id[old_bid],
                        "old_book_id": old_bid,
                        "sort_order": order_idx,
                    }
                )
        if mapped_members:
            seed_sets.append(
                {
                    "old_set_id": s["id"],
                    "name": s["set_name"],
                    "author": s["author"] or "",
                    "description": s["note"] or "",
                    "members": mapped_members,
                }
            )

    seed_path = out_dir / "book_sets_seed.json"
    seed_path.write_text(json.dumps(seed_sets, ensure_ascii=False, indent=2), encoding="utf-8")

    print("[4/4] Migration complete!")
    print(f"      Books written : {len(old_to_new_id)} (copied={stats['copied']}, placeholder={stats['placeholder']}, skipped={stats['missing_skipped']}, covers={stats['covers']})")
    print(f"      Audience dist : {audience_counts}")
    print(f"      Book sets seed: {len(seed_sets)} sets -> {seed_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate ebookdatabase.db to Calibre library")
    parser.add_argument(
        "--source-db",
        default="/home/richard/project/ebookdb/ebookdatabase.db",
        help="Path to ebookdatabase.db",
    )
    parser.add_argument(
        "--output-dir",
        default="/home/richard/project/Calibre_Web_Molly/data_sample",
        help="Target Calibre library directory",
    )
    parser.add_argument("--sample", action="store_true", help="Build a small sample library")
    parser.add_argument("--limit", type=int, default=None, help="Max number of books to migrate")
    parser.add_argument("--sample-sets", type=int, default=10, help="Number of book sets in sample mode")
    parser.add_argument(
        "--path-remap",
        action="append",
        help="Remap source path prefix, e.g. /mnt/f=/vol1/1000/ebooks",
    )
    parser.add_argument(
        "--link-mode",
        choices=["copy", "hardlink"],
        default="copy",
        help="How to place real book files into Calibre library",
    )
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="Generate minimal placeholder EPUBs when source files are not accessible",
    )
    parser.add_argument(
        "--sample-demo-ratings",
        action="store_true",
        help="Assign demo audience ratings (儿童/全年龄/成人/未分级) for local testing",
    )
    args = parser.parse_args()
    if args.sample and args.limit is None:
        args.limit = 200
    migrate(args)


if __name__ == "__main__":
    main()
