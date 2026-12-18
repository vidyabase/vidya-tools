#!/usr/bin/env python3
"""
Export one part of a .vidya library (a node and everything under it) into a new .vidya file.

The exported node becomes the root of the new library, and the url_path prefix above it
is cut off: exporting `/path1/path2/path3` gives a library whose root is `/path3`.
Item ids are kept (so the part can later be put back with
`vidya_import_subtree.py --replace`), or numbered from 1 with --renumber.

The source file is never modified.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from vidya_lib.item_ids import max_entity_id, set_db_meta, table_exists, utc_now_rfc3339  # noqa: E402
from vidya_lib.subtree import (  # noqa: E402
    ITEM_TABLES,
    REPO_META_KEYS,
    SubtreeError,
    backup_copy,
    check_library,
    columns,
    entity_title,
    find_url_path,
    fts_tables,
    get_meta,
    item_paths,
    last_segment,
    load_tree,
    open_ro,
    path_core,
    preorder,
    rebase,
    remap_ids,
    rewrite_wikilinks,
    similar_paths,
    table_sql,
    unknown_tables,
)


def export_subtree(
    src: Path,
    out: Path,
    *,
    path: str | None = None,
    item_id: int | None = None,
    renumber: bool = False,
    title: str | None = None,
    force: bool = False,
    log=print,
) -> dict:
    """Write the subtree at `path` (or `item_id`) of `src` to the new library `out`."""
    src, out = Path(src), Path(out)
    if not src.is_file():
        raise SubtreeError(f"file not found: {src}")
    if out.exists():
        if out.resolve() == src.resolve():
            raise SubtreeError("output file must not be the source file")
        if not force:
            raise SubtreeError(f"{out} already exists (use --force to overwrite)")
    if not out.parent.is_dir():
        raise SubtreeError(f"folder for the output file does not exist: {out.parent}")
    if not os.access(out.parent, os.W_OK):
        raise SubtreeError(f"cannot write to folder: {out.parent}")

    conn = open_ro(src)
    try:
        check_library(conn, src)
        nodes, children = load_tree(conn)
        paths = item_paths(conn)
        if item_id is not None:
            if item_id not in nodes:
                raise SubtreeError(f"item id {item_id} is not in content_tree")
            root = item_id
        else:
            found = find_url_path(conn, path or "")
            if not found:
                hint = similar_paths(conn, path or "")
                msg = f"path not found: {path}"
                if hint:
                    msg += "\n  similar paths: " + ", ".join(hint)
                raise SubtreeError(msg)
            root = found[0]
            if root not in nodes:
                raise SubtreeError(f"{path} points to item {root}, which is not in content_tree")
        root_node = nodes[root]
        old_root_path = paths.get(root)
        segment = root_node.slug or (last_segment(old_root_path) if old_root_path else None)
        new_root_path = None
        if old_root_path and segment:
            new_root_path = ("/" if old_root_path.startswith("/") else "") + segment
        lib_title = title or entity_title(conn, root_node) or segment or f"item {root}"
        src_next = get_meta(conn, "editor_next_item_id")
        src_next = max(int(src_next or 0), max_entity_id(conn) + 1)
    finally:
        conn.close()

    keep = preorder(children, [root])
    keep_set = set(keep)
    warnings: list[str] = []

    tmp = out.with_name(out.name + ".tmp-export")
    for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
        if p.exists():
            p.unlink()
    backup_copy(src, tmp)

    db = sqlite3.connect(tmp, isolation_level=None)
    try:
        db.execute("BEGIN")
        db.execute("CREATE TEMP TABLE _keep (id INTEGER PRIMARY KEY)")
        db.executemany("INSERT INTO temp._keep VALUES (?)", ((i,) for i in keep))
        in_keep = "IN (SELECT id FROM temp._keep)"

        db.execute(f"DELETE FROM content_tree WHERE item_id NOT {in_keep}")
        for table in ITEM_TABLES:
            if table_exists(db, table):
                db.execute(f"DELETE FROM {table} WHERE id NOT {in_keep}")
        db.execute("UPDATE content_tree SET parent_id = NULL, sort_order = 0 WHERE item_id = ?", (root,))
        for table in ITEM_TABLES:
            if table_exists(db, table) and "parent_id" in columns(db, table):
                db.execute(f"UPDATE {table} SET parent_id = NULL WHERE id = ?", (root,))
        if table_exists(db, "image_assets"):
            used = "SELECT asset_id FROM images WHERE asset_id IS NOT NULL" if table_exists(db, "images") else "SELECT NULL"
            db.execute(f"DELETE FROM image_assets WHERE id NOT IN ({used})")
        if table_exists(db, "author_links"):
            db.execute(f"DELETE FROM author_links WHERE item_id NOT {in_keep}")
            if table_exists(db, "authors"):
                db.execute("DELETE FROM authors WHERE id NOT IN (SELECT author_id FROM author_links)")

        # url_paths: cut the prefix above the exported node.
        new_paths: dict[int, str] = {}
        if table_exists(db, "url_paths"):
            ucols = columns(db, "url_paths")
            pi, ii = ucols.index("url_path"), ucols.index("item_id")
            rows = db.execute(f"SELECT * FROM url_paths WHERE item_id {in_keep}").fetchall()
            db.execute("DELETE FROM url_paths")
            dropped = 0
            for row in rows:
                np = rebase(row[pi], old_root_path, new_root_path) if new_root_path else None
                if np is None:
                    dropped += 1
                    continue
                row = list(row)
                row[pi] = np
                new_paths[int(row[ii])] = np
                db.execute(f"INSERT INTO url_paths ({','.join(ucols)}) VALUES ({','.join('?' * len(ucols))})", row)
            if dropped:
                warnings.append(f"{dropped} url_path(s) were not under {old_root_path} and were left out")

        # Full-text search: rebuild each FTS table with only the kept rows
        # (deleting most rows of a big FTS table one by one is slow).
        for fts in fts_tables(db):
            fcols = columns(db, fts)
            rows = db.execute(
                f"SELECT rowid, * FROM {fts} WHERE CAST(item_id AS INTEGER) {in_keep}"
            ).fetchall()
            create = table_sql(db, fts)
            db.execute(f"DROP TABLE {fts}")
            db.execute(create)
            if "url_path" in fcols:
                ui, ii = fcols.index("url_path") + 1, fcols.index("item_id") + 1
                rows = [r[:ui] + (new_paths.get(int(r[ii]), ""),) + r[ui + 1:] for r in rows]
            db.executemany(
                f"INSERT INTO {fts} (rowid, {','.join(fcols)}) VALUES ({','.join('?' * (len(fcols) + 1))})", rows
            )

        # quick_nav: keep rows of exported items; those whose parent is gone become roots.
        if table_exists(db, "quick_nav"):
            db.execute(f"DELETE FROM quick_nav WHERE id NOT {in_keep}")
            db.execute(f"UPDATE quick_nav SET parent_id = NULL WHERE parent_id IS NOT NULL AND parent_id NOT {in_keep}")
            base = db.execute("SELECT MIN(sort_order) FROM quick_nav").fetchone()[0] or 0
            order = {item: n for n, item in enumerate(keep)}
            qn_roots = sorted((r[0] for r in db.execute("SELECT id FROM quick_nav WHERE parent_id IS NULL")),
                              key=lambda i: order.get(i, 0))
            for n, qid in enumerate(qn_roots):
                db.execute("UPDATE quick_nav SET sort_order = ? WHERE id = ?", (base + n, qid))

        # Wikilinks: shorten path links into the export; count links that leave it.
        outside_paths = outside_ids = 0
        if table_exists(db, "records"):

            def fix(kind: str, target: str) -> str | None:
                nonlocal outside_paths, outside_ids
                if kind == "path":
                    np = rebase(target, old_root_path, new_root_path) if new_root_path else None
                    if np is None:
                        outside_paths += 1
                        return None
                    return ("/" if target.startswith("/") else "") + path_core(np)
                if kind == "id" and not (target.strip().isdigit() and int(target) in keep_set):
                    outside_ids += 1
                return None

            for rid, content in db.execute("SELECT id, content FROM records WHERE content LIKE '%wikilink%'").fetchall():
                new = rewrite_wikilinks(content, fix)
                if new != content:
                    db.execute("UPDATE records SET content = ? WHERE id = ?", (new, rid))
        if outside_paths or outside_ids:
            warnings.append(
                f"{outside_paths + outside_ids} wikilink(s) point outside the exported part "
                f"({outside_paths} by path, {outside_ids} by id); they are kept unchanged and will not resolve"
            )

        next_id = src_next
        if renumber:
            assets = []
            if table_exists(db, "image_assets"):
                assets = [r[0] for r in db.execute("SELECT id FROM image_assets ORDER BY id")]
            mapping = {old: n for n, old in enumerate(keep + assets, start=1)}
            remap_ids(db, mapping)
            next_id = len(mapping) + 1

        for key in REPO_META_KEYS:
            db.execute("DELETE FROM db_meta WHERE key = ?", (key,))
        set_db_meta(db, "library_title", lib_title)
        if get_meta(db, "db_name") is not None:  # legacy title key, JSON-encoded
            set_db_meta(db, "db_name", json.dumps(lib_title))
        now = utc_now_rfc3339()
        set_db_meta(db, "created_at", now)
        set_db_meta(db, "modified_at", now)
        set_db_meta(db, "editor_next_item_id", str(next_id))

        for t in unknown_tables(db):
            warnings.append(f"table {t} is not known to this tool and was copied whole")

        db.execute("COMMIT")
        db.execute("VACUUM")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except BaseException:
        db.close()
        for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm")):
            if p.exists():
                p.unlink()
        raise
    db.close()
    os.replace(tmp, out)

    stats = {
        "root_item_id": root,
        "old_root_path": old_root_path,
        "new_root_path": new_root_path,
        "items": len(keep),
        "url_paths": len(new_paths),
        "renumbered": renumber,
        "title": lib_title,
        "warnings": warnings,
    }
    for w in warnings:
        log(f"warning: {w}")
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export a node of a .vidya library, with everything under it, into a new .vidya file."
    )
    parser.add_argument("vidya", type=Path, help="source .vidya file (not modified)")
    parser.add_argument("path", nargs="?", help="url_path of the node to export, e.g. /cs/library/sb/1")
    parser.add_argument("--item-id", type=int, help="export this item id instead of a path")
    parser.add_argument("-o", "--output", type=Path, required=True, help="new .vidya file to write")
    parser.add_argument("--renumber", action="store_true", help="number item ids from 1 (default: keep the original ids)")
    parser.add_argument("--title", help="library title of the new file (default: the node's title)")
    parser.add_argument("--force", action="store_true", help="overwrite the output file if it exists")
    args = parser.parse_args()

    if (args.path is None) == (args.item_id is None):
        parser.error("give either PATH or --item-id")
    try:
        s = export_subtree(
            args.vidya, args.output, path=args.path, item_id=args.item_id,
            renumber=args.renumber, title=args.title, force=args.force,
        )
    except SubtreeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"exported {s['items']} item(s) under item {s['root_item_id']} ({s['title']})")
    if s["old_root_path"]:
        print(f"path: {s['old_root_path']} -> {s['new_root_path']} ({s['url_paths']} url_paths)")
    print(f"ids: {'renumbered from 1' if s['renumbered'] else 'kept'}")
    print(f"written: {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
