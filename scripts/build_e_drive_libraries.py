#!/usr/bin/env python3
r"""
Windows-native high-speed builder for E: drive:
1. Initializes an authentic empty Calibre metadata.db (with 7 custom columns) via WSL calibredb.
2. Builds E:\Calibre_Library_Molly for all existing '上架' books on E: (using NTFS hardlinks,
   Calibre's unique Author/Title (book_id)/ folder structure to prevent any name collisions,
   automatic EPUB cover extraction, and book_sets_seed.json).
3. Builds E:\Calibre_Backup_备选\<分类>\ for all existing '备选' books on E: (using NTFS hardlinks,
   organized into category subfolders with automatic duplicate-filename disambiguation).
"""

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
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Tuple


SOURCE_DB_URI = (
    "file:////wsl.localhost/Ubuntu/home/richard/project/ebookdb/ebookdatabase.db"
    "?mode=ro&immutable=1"
)
SHELF_OUT_DIR = Path(r"E:\Calibre_Library_Molly")
BACKUP_OUT_DIR = Path(r"E:\Calibre_Backup_备选")
WSL_TEMPLATE_DIR = "/tmp/calibre_molly_template_db"
WIN_TEMPLATE_DB = Path(r"\\wsl.localhost\Ubuntu\tmp\calibre_molly_template_db\metadata.db")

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
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name)).strip(" .")
    # Windows reserved device names
    if cleaned.upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        cleaned = f"_{cleaned}"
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


def to_win_e_path(orig_path: Optional[str]) -> Optional[Path]:
    if not orig_path:
        return None
    if orig_path.startswith("/mnt/f/"):
        return Path("E:\\" + orig_path[7:].replace("/", "\\"))
    if orig_path.startswith("/mnt/e/"):
        return Path("E:\\" + orig_path[7:].replace("/", "\\"))
    return Path(orig_path.replace("/", "\\"))


def extract_cover_from_epub(epub_path: Path, cover_dest: Path) -> bool:
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            names = zf.namelist()
            candidates = [
                n for n in names if re.search(r"cover.*\.(jpe?g|png)$", n, re.IGNORECASE)
            ]
            if not candidates:
                candidates = [
                    n for n in names if re.search(r"\.(jpe?g|png)$", n, re.IGNORECASE)
                ]
            if candidates:
                data = zf.read(candidates[0])
                if len(data) > 512:
                    cover_dest.write_bytes(data)
                    return True
    except Exception:
        pass
    return False


def link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def init_empty_calibre_template() -> Dict[str, int]:
    """Create a fresh Calibre metadata.db with 7 custom columns inside WSL /tmp."""
    cmds = [
        f"rm -rf {WSL_TEMPLATE_DIR} && mkdir -p {WSL_TEMPLATE_DIR}",
        f"calibredb list --with-library {WSL_TEMPLATE_DIR} >/dev/null",
    ]
    for label, name, datatype, is_multiple, display in CUSTOM_COLUMNS:
        mult = "--is-multiple " if is_multiple else ""
        disp = ""
        if display:
            escaped = display.replace("'", "'\"'\"'")
            disp = f"--display '{escaped}' "
        cmds.append(
            f"calibredb add_custom_column --with-library {WSL_TEMPLATE_DIR} {mult}{disp}{label} '{name}' {datatype}"
        )
    full_cmd = " && ".join(cmds)
    subprocess.run(["wsl", "-d", "Ubuntu", "--", "bash", "-c", full_cmd], check=True)

    template_uri = (
        "file:////wsl.localhost/Ubuntu/tmp/calibre_molly_template_db/metadata.db"
        "?mode=ro&immutable=1"
    )
    conn = sqlite3.connect(template_uri, uri=True)
    col_map = dict(conn.execute("SELECT label, id FROM custom_columns").fetchall())
    conn.close()
    return col_map


def build_shelf_library(src_conn: sqlite3.Connection, col_map: Dict[str, int]) -> None:
    print(f"\n=== [1/2] Building Shelf Library: {SHELF_OUT_DIR} ===", flush=True)
    if SHELF_OUT_DIR.exists():
        shutil.rmtree(SHELF_OUT_DIR)
    SHELF_OUT_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(WIN_TEMPLATE_DB, SHELF_OUT_DIR / "metadata.db")

    src_conn.row_factory = sqlite3.Row
    books = src_conn.execute(
        """
        SELECT d.*
        FROM db d
        JOIN book_shelf_links l ON d."书籍ID" = l.book_id
        WHERE l.shelf_status = '上架'
        ORDER BY d."书籍ID" ASC
        """
    ).fetchall()
    print(f"Loaded {len(books)} '上架' records from ebookdatabase.db", flush=True)

    dst_conn = sqlite3.connect(str(SHELF_OUT_DIR / "metadata.db"))
    dst_conn.create_function("title_sort", 1, lambda x: x or "")
    dst_conn.create_function("uuid4", 0, lambda: str(uuid.uuid4()))
    dst_conn.execute("PRAGMA synchronous = OFF")
    dst_conn.execute("PRAGMA journal_mode = MEMORY")
    cur = dst_conn.cursor()

    author_cache: Dict[str, int] = {}
    tag_cache: Dict[str, int] = {}
    pub_cache: Dict[str, int] = {}
    series_cache: Dict[str, int] = {}
    cc_value_cache: Dict[Tuple[int, str], int] = {}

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
            cur.execute(
                f"INSERT OR REPLACE INTO custom_column_{cid} (book, value) VALUES (?, ?)",
                (book_id, val),
            )
            return
        key = (cid, val)
        if key not in cc_value_cache:
            row = cur.execute(f"SELECT id FROM custom_column_{cid} WHERE value = ?", (val,)).fetchone()
            if row:
                cc_value_cache[key] = row[0]
            else:
                cur.execute(f"INSERT INTO custom_column_{cid} (value) VALUES (?)", (val,))
                cc_value_cache[key] = cur.lastrowid
        cur.execute(
            f"INSERT OR IGNORE INTO books_custom_column_{cid}_link (book, value) VALUES (?, ?)",
            (book_id, cc_value_cache[key]),
        )

    row = cur.execute("SELECT id FROM languages WHERE lang_code = 'zho'").fetchone()
    if row:
        lang_id_zh = row[0]
    else:
        cur.execute("INSERT INTO languages (lang_code) VALUES ('zho')")
        lang_id_zh = cur.lastrowid

    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
    old_to_new_id: Dict[int, int] = {}
    stats = Counter()
    total_bytes = 0

    for idx, b in enumerate(books, 1):
        old_id = b["书籍ID"]
        src_path = to_win_e_path(b["路径"])
        if not src_path or not src_path.is_file():
            stats["missing"] += 1
            continue

        title = (b["书名_无副标题"] or b["清洗书名"] or b["原始书名"] or f"Book_{old_id}").strip()
        authors = split_authors(b["作者"])
        primary_author = authors[0]
        author_sort = " & ".join(authors)
        fmt = (b["格式"] or src_path.suffix.lstrip(".") or "epub").strip().lower()

        book_uuid = str(uuid.uuid4())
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

        # Calibre standard unique directory: Author/Title (book_id)/ -> guarantees zero title collisions!
        safe_author_dir = sanitize_filename(primary_author, 55)
        safe_title_dir = f"{sanitize_filename(title, 55)} ({new_id})"
        rel_path = f"{safe_author_dir}/{safe_title_dir}"
        book_dir = SHELF_OUT_DIR / safe_author_dir / safe_title_dir
        book_dir.mkdir(parents=True, exist_ok=True)

        base_name = f"{sanitize_filename(title, 55)} - {sanitize_filename(primary_author, 35)}"
        dest_file = book_dir / f"{base_name}.{fmt}"
        link_or_copy(src_path, dest_file)
        file_size = dest_file.stat().st_size
        total_bytes += file_size

        has_cover = 0
        if fmt == "epub" and extract_cover_from_epub(dest_file, book_dir / "cover.jpg"):
            has_cover = 1
            stats["covers"] += 1

        cur.execute("UPDATE books SET path = ?, has_cover = ? WHERE id = ?", (rel_path, has_cover, new_id))
        cur.execute(
            "INSERT INTO data (book, format, uncompressed_size, name) VALUES (?, ?, ?, ?)",
            (new_id, fmt.upper(), file_size, base_name),
        )
        cur.execute(
            "INSERT INTO books_languages_link (book, lang_code, item_order) VALUES (?, ?, 0)",
            (new_id, lang_id_zh),
        )

        for a in authors:
            aid = get_or_create("authors", author_cache, a, has_sort=True)
            cur.execute("INSERT OR IGNORE INTO books_authors_link (book, author) VALUES (?, ?)", (new_id, aid))

        if b["出版社"] and b["出版社"].strip():
            pid = get_or_create("publishers", pub_cache, b["出版社"].strip())
            cur.execute("INSERT OR IGNORE INTO books_publishers_link (book, publisher) VALUES (?, ?)", (new_id, pid))

        if b["系列"] and b["系列"].strip():
            sid = get_or_create("series", series_cache, b["系列"].strip(), has_sort=True)
            cur.execute("INSERT OR IGNORE INTO books_series_link (book, series) VALUES (?, ?)", (new_id, sid))

        for t in split_tags(b["分类"]):
            tid = get_or_create("tags", tag_cache, t)
            cur.execute("INSERT OR IGNORE INTO books_tags_link (book, tag) VALUES (?, ?)", (new_id, tid))

        if b["描述"] and b["描述"].strip():
            cur.execute("INSERT OR REPLACE INTO comments (book, text) VALUES (?, ?)", (new_id, b["描述"].strip()))

        set_custom_value(new_id, "subtitle", b["副标题"], normalized=True)
        for origin in split_tags(b["作者国籍或朝代"]):
            set_custom_value(new_id, "author_origin", origin, normalized=True)
        set_custom_value(new_id, "edition", b["版本"], normalized=True)
        set_custom_value(new_id, "details", b["明细"], normalized=False)
        set_custom_value(new_id, "volume", b["卷册"], normalized=True)
        set_custom_value(new_id, "orig_folder", b["文件夹分类"], normalized=True)
        set_custom_value(new_id, "audience", "未分级", normalized=True)

        stats["migrated"] += 1
        if stats["migrated"] % 2500 == 0:
            dst_conn.commit()
            print(f"  Shelf progress: {stats['migrated']} migrated, {stats['covers']} covers extracted...", flush=True)

    dst_conn.commit()
    dst_conn.close()

    # Export book_sets_seed.json (only sets with at least 1 migrated member)
    sets = src_conn.execute("SELECT id, set_name, author, note FROM book_sets ORDER BY id ASC").fetchall()
    seed_sets = []
    total_set_members = 0
    for s in sets:
        mids = [
            r[0]
            for r in src_conn.execute(
                """
                SELECT m.book_id
                FROM book_set_members m
                JOIN db d ON d."书籍ID" = m.book_id
                WHERE m.set_id = ?
                ORDER BY d."卷册" ASC, d."书名_无副标题" ASC, d."书籍ID" ASC
                """,
                (s["id"],),
            ).fetchall()
            if r[0] in old_to_new_id
        ]
        if mids:
            members = [
                {"book_id": old_to_new_id[old_bid], "old_book_id": old_bid, "sort_order": i}
                for i, old_bid in enumerate(mids, 1)
            ]
            total_set_members += len(members)
            seed_sets.append(
                {
                    "old_set_id": s["id"],
                    "name": s["set_name"],
                    "author": s["author"] or "",
                    "description": s["note"] or "",
                    "members": members,
                }
            )

    seed_path = SHELF_OUT_DIR / "book_sets_seed.json"
    seed_path.write_text(json.dumps(seed_sets, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"Shelf Library DONE: {stats['migrated']} books ({total_bytes / (1024**3):.2f} GB), "
        f"{stats['covers']} covers, {len(seed_sets)} book_sets ({total_set_members} volumes), "
        f"{stats['missing']} missing skipped.",
        flush=True,
    )


def build_backup_folder(src_conn: sqlite3.Connection) -> None:
    print(f"\n=== [2/2] Building Backup ('备选') Folder: {BACKUP_OUT_DIR} ===", flush=True)
    if BACKUP_OUT_DIR.exists():
        shutil.rmtree(BACKUP_OUT_DIR)
    BACKUP_OUT_DIR.mkdir(parents=True, exist_ok=True)

    src_conn.row_factory = sqlite3.Row
    rows = src_conn.execute(
        """
        SELECT d."书籍ID", d."路径", d."格式", d."书名_无副标题", d."清洗书名", d."原始书名",
               d."作者", d."版本", d."分类", d."文件夹分类"
        FROM db d
        JOIN book_shelf_links l ON d."书籍ID" = l.book_id
        WHERE l.shelf_status = '备选'
        ORDER BY d."分类" ASC, d."书籍ID" ASC
        """
    ).fetchall()
    print(f"Loaded {len(rows)} '备选' records from ebookdatabase.db", flush=True)

    used_names_per_dir: Dict[str, set] = {}
    stats = Counter()
    cat_counts = Counter()
    total_bytes = 0

    for idx, b in enumerate(rows, 1):
        old_id = b["书籍ID"]
        src_path = to_win_e_path(b["路径"])
        if not src_path or not src_path.is_file():
            stats["missing"] += 1
            continue

        # Pick clean category subfolder name
        raw_cat = (b["分类"] or b["文件夹分类"] or "未分类").strip()
        # If multiple categories separated by comma/顿号, take the first one as primary folder
        primary_cat = re.split(r"[、,，;/|]+", raw_cat)[0].strip() or "未分类"
        cat_dir_name = sanitize_filename(primary_cat, 40)
        cat_dir = BACKUP_OUT_DIR / cat_dir_name
        cat_dir.mkdir(parents=True, exist_ok=True)

        title = sanitize_filename(b["书名_无副标题"] or b["清洗书名"] or b["原始书名"] or f"Book_{old_id}", 70)
        author = sanitize_filename((b["作者"] or "").strip(), 30)
        edition = sanitize_filename((b["版本"] or "").strip(), 20)
        ext = (b["格式"] or src_path.suffix.lstrip(".") or "epub").strip().lower()

        # Construct readable filename with author (+ edition if present)
        stem = title
        if author and author != "Unknown":
            stem = f"{stem} - {author}"
        if edition and edition != "Unknown":
            stem = f"{stem} [{edition}]"

        used = used_names_per_dir.setdefault(cat_dir_name.lower(), set())
        candidate = f"{stem}.{ext}"
        if candidate.lower() in used:
            # Disambiguate duplicate title/author/format in same category with unique book ID
            candidate = f"{stem}_ID{old_id}.{ext}"
            stats["renamed_duplicates"] += 1
        used.add(candidate.lower())

        dest_file = cat_dir / candidate
        link_or_copy(src_path, dest_file)
        total_bytes += dest_file.stat().st_size
        stats["linked"] += 1
        cat_counts[cat_dir_name] += 1

        if stats["linked"] % 2500 == 0:
            print(f"  Backup progress: {stats['linked']} linked ({stats['renamed_duplicates']} duplicates disambiguated)...", flush=True)

    print(
        f"Backup ('备选') DONE: {stats['linked']} files ({total_bytes / (1024**3):.2f} GB) "
        f"across {len(cat_counts)} category subfolders, "
        f"{stats['renamed_duplicates']} duplicate filenames auto-disambiguated, "
        f"{stats['missing']} missing skipped.",
        flush=True,
    )
    print("Top 10 backup category subfolders:", cat_counts.most_common(10), flush=True)


def main() -> None:
    print("Initializing authentic Calibre metadata.db template via WSL calibredb...", flush=True)
    col_map = init_empty_calibre_template()
    print(f"Custom columns initialized: {col_map}", flush=True)

    src_conn = sqlite3.connect(SOURCE_DB_URI, uri=True)
    try:
        build_shelf_library(src_conn, col_map)
        build_backup_folder(src_conn)
    finally:
        src_conn.close()

    print("\n=== ALL DONE ===", flush=True)


if __name__ == "__main__":
    main()
