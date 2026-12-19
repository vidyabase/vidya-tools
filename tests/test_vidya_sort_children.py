"""Tests for vidya_sort_children.py.

    python3 -m unittest discover tests -v
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vidya_enable_quick_nav import build_rows  # noqa: E402
from vidya_sort_children import apply_sort, plan_sort, resolve_parent, sort_key  # noqa: E402
from vidya_lib.subtree import SubtreeError, load_tree  # noqa: E402

SCHEMA = """
CREATE TABLE db_meta (id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, value TEXT);
CREATE TABLE content_tree (id INTEGER PRIMARY KEY, parent_id INTEGER, type TEXT NOT NULL,
    item_id INTEGER NOT NULL UNIQUE, slug TEXT, is_page INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0);
CREATE TABLE url_paths (url_path TEXT PRIMARY KEY, type TEXT NOT NULL, item_id INTEGER NOT NULL UNIQUE);
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, type TEXT, parent_id INTEGER);
CREATE TABLE chapters (id INTEGER PRIMARY KEY, title TEXT, parent_id INTEGER);
CREATE TABLE records (id INTEGER PRIMARY KEY, content_type TEXT NOT NULL, content TEXT NOT NULL);
CREATE TABLE quick_nav (id INTEGER PRIMARY KEY, parent_id INTEGER, sort_order INTEGER DEFAULT 0,
    code TEXT NOT NULL, url_path TEXT NOT NULL);
"""

# (item_id, parent, type, slug, title) in current order
TREE = [
    (1, None, "book", "zeta", "Zeta"),
    (2, 1, "chapter", "c10", "Chapter 10"),
    (3, 1, "chapter", "c2", "Chapter 2"),
    (4, 1, "chapter", "c1", "chapter 1"),
    (5, None, "book", "ananda", "Ānanda"),
    (6, None, "book", "beta", "Beta"),
    (7, 6, "chapter", "y", "Y"),
    (8, 6, "chapter", "x", "X"),
    (9, None, "book", "untitled", None),
    (10, None, "book", "alpha", "alpha"),
]


def make_library(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO db_meta (key, value) VALUES ('library_title', 'T')")
    order: dict[int | None, int] = {}
    paths: dict[int, str] = {}
    for item, parent, type_, slug, title in TREE:
        sort = order.get(parent, 0)
        order[parent] = sort + 1
        table = "books" if type_ == "book" else "chapters"
        conn.execute(f"INSERT INTO {table} (id, title, parent_id) VALUES (?, ?, ?)", (item, title, parent))
        conn.execute(
            "INSERT INTO content_tree (parent_id, type, item_id, slug, is_page, sort_order) VALUES (?,?,?,?,1,?)",
            (parent, type_, item, None if title is None else slug, sort),
        )
        paths[item] = (paths[parent] + "/" if parent else "/") + slug
        conn.execute("INSERT INTO url_paths VALUES (?, ?, ?)", (paths[item], type_, item))
    conn.executemany("INSERT INTO quick_nav VALUES (?, ?, ?, ?, ?)", build_rows(conn, {"book", "chapter"})[0])
    conn.commit()
    conn.close()
    return path


def children(conn: sqlite3.Connection, parent: int | None) -> list[int]:
    return load_tree(conn)[1].get(parent, [])


class SortChildrenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = sqlite3.connect(make_library(Path(self.tmp.name) / "lib.vidya"))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def sort(self, parent, **kw):
        plan = plan_sort(self.conn, parent, **kw)
        with self.conn:
            return apply_sort(self.conn, plan)

    def test_root_sorted_children_untouched(self):
        before = {p: children(self.conn, p) for p in (1, 6)}
        self.sort(None)
        # alpha, Ānanda (diacritics ignored), Beta, Zeta; untitled (slug NULL) last
        self.assertEqual(children(self.conn, None), [10, 5, 6, 1, 9])
        self.assertEqual({p: children(self.conn, p) for p in (1, 6)}, before)
        orders = [r[0] for r in self.conn.execute(
            "SELECT sort_order FROM content_tree WHERE parent_id IS NULL ORDER BY sort_order")]
        self.assertEqual(orders, [0, 1, 2, 3, 4])

    def test_subpath_natural_order(self):
        parent = resolve_parent(self.conn, load_tree(self.conn)[0], "/zeta", None)
        self.assertEqual(parent, 1)
        self.sort(parent)
        self.assertEqual(children(self.conn, 1), [4, 3, 2])
        self.assertEqual(children(self.conn, None), [1, 5, 6, 9, 10])  # root unchanged

    def test_reverse_and_plain(self):
        self.sort(1, natural=False)
        self.assertEqual(children(self.conn, 1), [4, 2, 3])  # "chapter 10" < "chapter 2"
        self.sort(None, reverse=True)
        self.assertEqual(children(self.conn, None), [1, 6, 5, 10, 9])

    def test_quick_nav_follows_tree(self):
        self.sort(None)
        self.sort(6)
        want = sorted(r[:3] for r in build_rows(self.conn, {"book", "chapter"})[0])
        have = sorted(self.conn.execute("SELECT id, parent_id, sort_order FROM quick_nav").fetchall())
        self.assertEqual(have, want)

    def test_already_sorted_is_noop(self):
        self.sort(None)
        self.assertEqual(self.sort(None), (0, 0))

    def test_unknown_path(self):
        nodes = load_tree(self.conn)[0]
        with self.assertRaises(SubtreeError):
            resolve_parent(self.conn, nodes, "/nope", None)
        with self.assertRaises(SubtreeError):
            resolve_parent(self.conn, nodes, None, 999)
        self.assertIsNone(resolve_parent(self.conn, nodes, "/", None))

    def test_sort_key(self):
        self.assertLess(sort_key("Śrī 2"), sort_key("sri 10"))
        self.assertLess(sort_key("zzz"), sort_key(""))


if __name__ == "__main__":
    unittest.main()
