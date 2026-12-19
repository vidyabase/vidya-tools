#!/usr/bin/env python3
"""
Sort the direct children of one node of a .vidya library alphabetically.

Only `content_tree.sort_order` of the node's direct children changes (and
`quick_nav.sort_order`, if the library has quick navigation); deeper levels keep
their order. With no path the root level is sorted (e.g. the books of a library).

Sort key: the node's title (entity title, image caption, media title), else the
plain text of a record, else its slug. Comparison ignores case and diacritics
(Ānanda sorts with Ananda) and compares numbers by value (Chapter 2 before
Chapter 10). Children without any key go last; ties keep their current order.

Creates a timestamped backup before modifying the database.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from vidya_lib.item_ids import connect_vidya, set_db_meta, table_exists, utc_now_rfc3339
from vidya_lib.subtree import (
    Node,
    SubtreeError,
    backup_copy,
    check_library,
    find_url_path,
    index_entry,
    item_paths,
    load_tree,
    open_ro,
    preorder,
    similar_paths,
)

_NUM_RE = re.compile(r"(\d+)")


def _backup_path(vidya_path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return vidya_path.with_name(f"{vidya_path.name}.bak-{stamp}")


def fold(text: str) -> str:
    """Lower-case, without diacritics, BOM or surrounding whitespace."""
    decomposed = unicodedata.normalize("NFKD", text.replace("\ufeff", ""))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold().strip()


def sort_key(label: str, natural: bool = True) -> tuple:
    folded = fold(label)
    if not natural:
        return (folded == "", folded)
    parts = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in _NUM_RE.split(folded) if p)
    return (folded == "", parts)


def node_label(conn: sqlite3.Connection, node: Node) -> str:
    title, content = index_entry(conn, node)
    return title or content or (node.slug or "")


def resolve_parent(
    conn: sqlite3.Connection, nodes: dict[int, Node], path: str | None, item_id: int | None
) -> int | None:
    """item_id of the node whose children get sorted; None = root."""
    if item_id is not None:
        if item_id not in nodes:
            raise SubtreeError(f"no node with item id {item_id}")
        return item_id
    if path is None or not path.strip().strip("/"):
        return None
    found = find_url_path(conn, path)
    if not found:
        hint = similar_paths(conn, path)
        msg = f"path not found: {path}"
        if hint:
            msg += "\n  similar: " + ", ".join(hint)
        raise SubtreeError(msg)
    if found[0] not in nodes:
        raise SubtreeError(f"path {path} points to item {found[0]}, which is not in content_tree")
    return found[0]


def plan_sort(
    conn: sqlite3.Connection, parent: int | None, *, reverse: bool = False, natural: bool = True
) -> list[tuple[Node, str, int]]:
    """Children of `parent` in their new order: (node, label, new sort_order)."""
    nodes, children = load_tree(conn)
    kids = [nodes[i] for i in children.get(parent, [])]
    labelled = [(n, node_label(conn, n)) for n in kids]
    keyed = [(sort_key(label, natural), n, label) for n, label in labelled]
    # sorted() is stable, also with reverse=True: ties keep their current order.
    titled = sorted((k for k in keyed if not k[0][0]), key=lambda k: k[0], reverse=reverse)
    untitled = [k for k in keyed if k[0][0]]  # always last, in current order
    return [(n, label, i) for i, (_, n, label) in enumerate(titled + untitled)]


def renumber_quick_nav(conn: sqlite3.Connection) -> int:
    """Set quick_nav.sort_order to follow content_tree order. Returns rows changed."""
    if not table_exists(conn, "quick_nav"):
        return 0
    rows = conn.execute("SELECT id, parent_id, sort_order FROM quick_nav").fetchall()
    if not rows:
        return 0
    _, children = load_tree(conn)
    position = {item: i for i, item in enumerate(preorder(children, children.get(None, [])))}
    groups: dict[int | None, list[tuple[int, int]]] = {}
    for qid, qparent, order in rows:
        groups.setdefault(qparent, []).append((qid, order or 0))
    changed = 0
    for members in groups.values():
        start = min(o for _, o in members)
        members.sort(key=lambda m: (position.get(m[0], len(position)), m[1]))
        for i, (qid, old) in enumerate(members):
            if old != start + i:
                conn.execute("UPDATE quick_nav SET sort_order = ? WHERE id = ?", (start + i, qid))
                changed += 1
    return changed


def apply_sort(conn: sqlite3.Connection, plan: list[tuple[Node, str, int]]) -> tuple[int, int]:
    """Write the new sort_order; returns (content_tree rows changed, quick_nav rows changed)."""
    changed = 0
    for node, _, order in plan:
        if node.sort_order != order:
            conn.execute("UPDATE content_tree SET sort_order = ? WHERE id = ?", (order, node.ct_id))
            changed += 1
    qn = renumber_quick_nav(conn) if changed else 0
    return changed, qn


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sort the direct children of a node alphabetically (default: the root level)."
    )
    parser.add_argument("vidya", type=Path, help="path to the .vidya file")
    parser.add_argument("path", nargs="?", help="url_path of the parent node, e.g. /sb/1 (default: root)")
    parser.add_argument("--item-id", type=int, help="sort the children of this item id instead of a path")
    parser.add_argument("--reverse", action="store_true", help="sort Z to A")
    parser.add_argument(
        "--no-natural", action="store_true", help="compare digits as text (10 before 2)"
    )
    parser.add_argument("--dry-run", action="store_true", help="show the new order only; no backup, no writes")
    args = parser.parse_args()

    path: Path = args.vidya
    if not path.is_file():
        print(f"error: file not found: {path}", file=sys.stderr)
        return 1
    if args.path and args.item_id is not None:
        print("error: give a path or --item-id, not both", file=sys.stderr)
        return 1

    conn = open_ro(path)
    try:
        check_library(conn, path)
        nodes, _ = load_tree(conn)
        parent = resolve_parent(conn, nodes, args.path, args.item_id)
        plan = plan_sort(conn, parent, reverse=args.reverse, natural=not args.no_natural)
        where = "root" if parent is None else item_paths(conn).get(parent) or f"item {parent}"
    except SubtreeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    if not plan:
        print(f"{where}: no children, nothing to sort")
        return 0
    moved = sum(1 for n, _, o in plan if n.sort_order != o)
    print(f"{where}: {len(plan)} children")
    for node, label, order in plan:
        mark = "*" if node.sort_order != order else " "
        text = label if len(label) <= 70 else label[:67] + "..."
        print(f" {mark} {order:>4}  {node.type:<10} {node.item_id:>8}  {text or '(no title)'}")
    if not moved:
        print("already sorted: no changes made")
        return 0
    print(f"{moved} children move (*)")
    if args.dry_run:
        print("dry run: no changes made")
        return 0

    backup = _backup_path(path)
    backup_copy(path, backup)
    print(f"backup: {backup}")

    conn = connect_vidya(path)
    try:
        with conn:
            changed, qn = apply_sort(conn, plan)
            set_db_meta(conn, "modified_at", utc_now_rfc3339())
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    print(f"sorted: {changed} content_tree rows" + (f", {qn} quick_nav rows" if qn else "") + f" updated in {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
