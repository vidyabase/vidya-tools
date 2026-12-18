#!/usr/bin/env python3
"""
List all books in a .vidya library, with their cantos indented under them.

Walks `content_tree` in reader order and prints every `book` and `canto` node:
title, path (from `url_paths`, else the slug chain), item id and chapter count.
Read-only: the file is never modified.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from vidya_lib.item_ids import table_exists

LISTED_TYPES = ("book", "canto")
# Containers that may hold books (e.g. a section grouping several books).
CONTAINER_TYPES = ("section",)


def list_books(conn: sqlite3.Connection) -> list[dict]:
    """Return book/canto nodes in tree order; each has a `level` (0 = book, 1 = canto, ...)."""
    children: dict[int | None, list[tuple]] = {}
    # content_tree.parent_id references the parent's item_id (not content_tree.id).
    for parent_id, type_, item_id, slug in conn.execute(
        "SELECT parent_id, type, item_id, slug FROM content_tree ORDER BY parent_id, sort_order, id"
    ):
        children.setdefault(parent_id, []).append((type_, item_id, slug))

    titles: dict[int, str] = {}
    if table_exists(conn, "books"):
        for id_, title in conn.execute("SELECT id, title FROM books"):
            titles[id_] = title

    url_paths: dict[int, str] = {}
    if table_exists(conn, "url_paths"):
        for url_path, item_id in conn.execute("SELECT url_path, item_id FROM url_paths"):
            url_paths.setdefault(item_id, url_path)

    def chapter_count(item_id: int) -> int:
        return sum(1 for t, _, _ in children.get(item_id, []) if t == "chapter")

    result: list[dict] = []
    # Iterative pre-order DFS: (type, item_id, slug chain to it or None, level among listed nodes)
    stack: list[tuple[str, int, str | None, int]] = [
        (t, i, f"/{s}" if s else None, 0) for t, i, s in reversed(children.get(None, []))
    ]
    while stack:
        type_, item_id, path, level = stack.pop()
        child_level = level
        if type_ in LISTED_TYPES:
            result.append(
                {
                    "type": type_,
                    "id": item_id,
                    "title": (titles.get(item_id) or "").replace("\ufeff", "").strip(),
                    "path": url_paths.get(item_id) or path or "",
                    "chapters": chapter_count(item_id),
                    "level": level,
                }
            )
            child_level = level + 1
        elif type_ not in CONTAINER_TYPES:
            continue  # records etc. never contain books
        for t, i, s in reversed(children.get(item_id, [])):
            stack.append((t, i, f"{path}/{s}" if path and s else None, child_level))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="List all books in a .vidya library, with their cantos.")
    parser.add_argument("vidya", type=Path, help="path to the .vidya file")
    parser.add_argument("--top-level", action="store_true", help="list books only, without their cantos")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print JSON (books with nested cantos)")
    output.add_argument(
        "--titles-only", action="store_true", help="print only titles, one per line (cantos indented)"
    )
    args = parser.parse_args()

    path: Path = args.vidya
    if not path.is_file():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if not table_exists(conn, "content_tree"):
            print("error: not a vidya library (missing content_tree)", file=sys.stderr)
            return 1
        nodes = list_books(conn)
    finally:
        conn.close()
    if args.top_level:
        nodes = [n for n in nodes if n["level"] == 0]

    if args.json:
        roots: list[dict] = []
        stack: list[dict] = []
        for n in nodes:
            item = {k: n[k] for k in ("type", "id", "title", "path", "chapters")}
            item["cantos"] = []
            del stack[n["level"]:]
            (stack[-1]["cantos"] if stack else roots).append(item)
            stack.append(item)
        print(json.dumps(roots, ensure_ascii=False, indent=2))
        return 0

    if not nodes:
        print("(no books)")
        return 0

    labels = ["  " * n["level"] + (n["title"] or "(untitled)") for n in nodes]
    if args.titles_only:
        print("\n".join(labels))
        return 0
    width = min(max(len(s) for s in labels), 60)
    path_width = max(len(n["path"]) for n in nodes)
    for label, n in zip(labels, nodes):
        c = n["chapters"]
        chapters = f"{c} chapter{'s' if c != 1 else ''}" if c else ""
        print(f"{label:<{width}}  {n['path']:<{path_width}}  {n['id']:>8}  {chapters}".rstrip())
    books = sum(1 for n in nodes if n["type"] == "book")
    cantos = len(nodes) - books
    print(f"\n{books} books" + (f", {cantos} cantos" if cantos else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
