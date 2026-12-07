#!/usr/bin/env python3
"""
Backfill missing book descriptions (comments) in Calibre metadata.db
by reading <dc:description> from inside each EPUB file's OPF metadata.

- Strictly ONLY fills books that currently have NO non-empty comment
- NEVER overwrites existing descriptions, ratings, tags, or book sets
- Commits in small batches (200) with SQLite busy_timeout for safe live operation
"""

import argparse
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Callable, Optional


def extract_epub_description(epub_path: Path) -> str:
    """Extract <dc:description> from an EPUB archive's OPF file."""
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            opf_path = None
            try:
                container_xml = zf.read("META-INF/container.xml")
                croot = ET.fromstring(container_xml)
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

            opf_bytes = zf.read(opf_path)
            root = ET.fromstring(opf_bytes)
            for elem in root.iter():
                if elem.tag.lower().endswith("}description") or elem.tag.lower() == "description":
                    text = "".join(elem.itertext()).strip()
                    # Clean excessive blank lines
                    text = re.sub(r"\n{3,}", "\n\n", text).strip()
                    if len(text) >= 4:
                        return text
    except Exception:
        return ""
    return ""


def run_backfill(
    library_dir: str,
    progress_cb: Optional[Callable[[int, int, int], None]] = None,
) -> dict:
    lib_path = Path(library_dir)
    db_path = lib_path / "metadata.db"
    if not db_path.is_file():
        raise FileNotFoundError(f"metadata.db not found at {db_path}")

    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.execute("PRAGMA busy_timeout = 10000")
    cur = conn.cursor()

    # Select books without a non-empty description that have an EPUB format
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

    total = len(rows)
    scanned = 0
    updated = 0
    pending_batch = []

    if progress_cb:
        progress_cb(0, total, 0)

    for bid, rel_path, file_name, fmt in rows:
        scanned += 1
        epub_file = lib_path / rel_path / f"{file_name}.{fmt.lower()}"
        if not epub_file.is_file():
            # Try uppercase extension fallback
            alt = lib_path / rel_path / f"{file_name}.{fmt.upper()}"
            if alt.is_file():
                epub_file = alt
            else:
                if progress_cb and scanned % 100 == 0:
                    progress_cb(scanned, total, updated)
                continue

        desc = extract_epub_description(epub_file)
        if desc:
            pending_batch.append((bid, desc))
            updated += 1

        if len(pending_batch) >= 200:
            cur.executemany(
                "INSERT OR REPLACE INTO comments (book, text) VALUES (?, ?)",
                pending_batch,
            )
            conn.commit()
            pending_batch.clear()

        if progress_cb and scanned % 100 == 0:
            progress_cb(scanned, total, updated)

    if pending_batch:
        cur.executemany(
            "INSERT OR REPLACE INTO comments (book, text) VALUES (?, ?)",
            pending_batch,
        )
        conn.commit()
        pending_batch.clear()

    conn.close()
    if progress_cb:
        progress_cb(scanned, total, updated)

    return {"total": total, "scanned": scanned, "updated": updated}


def main():
    parser = argparse.ArgumentParser(description="Backfill missing EPUB descriptions into Calibre metadata.db")
    parser.add_argument("--library-dir", default="/books", help="Path to Calibre library containing metadata.db")
    args = parser.parse_args()

    def _log(scanned, total, updated):
        if scanned == 0 or scanned == total or scanned % 1000 == 0:
            print(f"[backfill] scanned {scanned}/{total}, updated {updated} descriptions...", flush=True)

    res = run_backfill(args.library_dir, progress_cb=_log)
    print(f"[backfill] DONE: scanned={res['scanned']}/{res['total']}, updated={res['updated']}", flush=True)


if __name__ == "__main__":
    main()
