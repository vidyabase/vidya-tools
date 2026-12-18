"""Tests for vidya_export_subtree.py / vidya_import_subtree.py.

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
from vidya_export_subtree import export_subtree  # noqa: E402
from vidya_import_subtree import import_subtree  # noqa: E402
from vidya_lib.subtree import SubtreeError, index_entry, load_tree  # noqa: E402

SCHEMA = """
CREATE TABLE db_meta (id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, value TEXT);
CREATE TABLE content_tree (id INTEGER PRIMARY KEY, parent_id INTEGER, type TEXT NOT NULL,
    item_id INTEGER NOT NULL UNIQUE, slug TEXT, is_page INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX idx_content_tree_slug_per_parent ON content_tree(parent_id, slug) WHERE slug IS NOT NULL;
CREATE TABLE url_paths (url_path TEXT PRIMARY KEY, type TEXT NOT NULL, item_id INTEGER NOT NULL UNIQUE);
CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, short_title TEXT, medium_title TEXT, type TEXT,
    has_advanced_view INTEGER NOT NULL DEFAULT 0, cover BLOB, parent_id INTEGER);
CREATE TABLE chapters (id INTEGER PRIMARY KEY, title TEXT, chapter_title TEXT, short_title TEXT,
    medium_title TEXT, has_advanced_view INTEGER NOT NULL DEFAULT 0, parent_id INTEGER);
CREATE TABLE verses (id INTEGER PRIMARY KEY, title TEXT, short_title TEXT, medium_title TEXT,
    excerpt TEXT, parent_id INTEGER);
CREATE TABLE records (id INTEGER PRIMARY KEY, content_type TEXT NOT NULL, content TEXT NOT NULL);
CREATE TABLE image_assets (id INTEGER PRIMARY KEY, data BLOB NOT NULL, mime TEXT NOT NULL DEFAULT 'image/webp',
    width INTEGER, height INTEGER, label TEXT, default_alt TEXT);
CREATE TABLE images (id INTEGER PRIMARY KEY, asset_id INTEGER, caption TEXT, alt TEXT,
    size TEXT NOT NULL DEFAULT 'full', max_height INTEGER, align TEXT NOT NULL DEFAULT 'center');
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL, bio TEXT, photo BLOB);
CREATE TABLE author_links (id INTEGER PRIMARY KEY, type TEXT NOT NULL, item_id INTEGER NOT NULL,
    author_id INTEGER NOT NULL, role TEXT NOT NULL DEFAULT 'author');
CREATE VIRTUAL TABLE search_index USING fts5(item_id UNINDEXED, type UNINDEXED, title, url_path, content,
    tokenize = 'unicode61 remove_diacritics 2');
CREATE TABLE quick_nav (id INTEGER PRIMARY KEY, parent_id INTEGER, sort_order INTEGER DEFAULT 0,
    code TEXT NOT NULL, url_path TEXT NOT NULL);
"""


def link(kind: str, target: str) -> str:
    return f'<a class="wikilink" data-target-type="{kind}" data-target="{target}" data-label="x">x</a>'


# (item_id, parent, type, slug, table, values)
TREE = [
    (1, None, "book", "bg", "books", {"title": "Gita", "type": "book"}),
    (2, 1, "chapter", "1", "chapters", {"title": "Chapter 1"}),
    (3, 2, "verse", "1", "verses", {"title": "1.1"}),
    (4, 3, "record", None, "records", {"content_type": "paragraph",
                                       "content": "See " + link("path", "bg/2/1") + link("id", "7")}),
    (5, 3, "image", None, "images", {"asset_id": 100, "caption": "Pic"}),
    (6, 1, "chapter", "2", "chapters", {"title": "Chapter 2"}),
    (7, 6, "verse", "1", "verses", {"title": "2.1"}),
    (8, 7, "record", None, "records", {"content_type": "paragraph",
                                       "content": "Back " + link("path", "bg/1/1") + link("id", "3")
                                       + " self " + link("path", "bg/2/1") + link("id", "7")}),
    (11, 7, "image", None, "images", {"asset_id": 100, "caption": "Pic again"}),
    (9, None, "book", "other", "books", {"title": "Other", "type": "book"}),
    (10, 9, "record", None, "records", {"content_type": "paragraph", "content": "To " + link("path", "bg/2/1")}),
]


def make_library(path: Path, *, prefix: str = "", slugs: bool = True) -> Path:
    """Sample library. prefix='/en/library' and slugs=False give a legacy-style file."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    meta = {"vidya_format_version": "2", "library_title": "Sample", "language_code": "en",
            "editor_next_item_id": "101", "update_url": "https://example.org/repo.json", "repo_version": "3"}
    conn.executemany("INSERT INTO db_meta (key, value) VALUES (?, ?)", meta.items())
    conn.execute("INSERT INTO image_assets (id, data, mime) VALUES (100, X'0102030405', 'image/webp')")
    conn.execute("INSERT INTO authors (id, name) VALUES (1, 'Author')")
    conn.execute("INSERT INTO author_links (id, type, item_id, author_id) VALUES (1, 'book', 1, 1)")
    paths: dict[int, str] = {}
    order: dict[int | None, int] = {}
    for item, parent, type_, slug, table, values in TREE:
        sort = order.get(parent, 0)
        order[parent] = sort + 1
        vals = dict(values, id=item)
        if table not in ("records", "images"):
            vals["parent_id"] = parent
        conn.execute(f"INSERT INTO {table} ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})",
                     list(vals.values()))
        conn.execute(
            "INSERT INTO content_tree (parent_id, type, item_id, slug, is_page, sort_order) VALUES (?,?,?,?,?,?)",
            (parent, type_, item, slug if slugs else None, int(table not in ("records", "images")), sort),
        )
        if slug:
            p = (paths[parent] + "/" + slug) if parent else (prefix + "/" + slug if prefix else slug)
            paths[item] = p
            conn.execute("INSERT INTO url_paths VALUES (?, ?, ?)", (p, type_, item))
    if prefix:  # path links in legacy style
        for rid, content in conn.execute("SELECT id, content FROM records").fetchall():
            conn.execute("UPDATE records SET content = ? WHERE id = ?",
                         (content.replace('data-target="bg', f'data-target="{prefix}/bg'), rid))
    nodes, _ = load_tree(conn)
    for item, node in nodes.items():
        title, content = index_entry(conn, node)
        conn.execute("INSERT INTO search_index VALUES (?, ?, ?, ?, ?)",
                     (item, node.type, title, paths.get(item, ""), content))
    rows, _ = build_rows(conn, {"book", "chapter", "verse"})
    conn.executemany("INSERT INTO quick_nav VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return path


def q(path: Path, sql: str, *args):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def dump(path: Path, skip_meta=("modified_at",)) -> dict:
    """All table contents (FTS by rowid), for comparing files."""
    conn = sqlite3.connect(path)
    try:
        out = {}
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'search_index_%' "
            "AND name NOT LIKE 'sqlite_%'")]
        for t in tables:
            rowid = "rowid, " if t == "search_index" else ""
            rows = conn.execute(f"SELECT {rowid}* FROM {t}").fetchall()
            if t == "db_meta":
                rows = [r for r in rows if r[1] not in skip_meta]
            out[t] = sorted(rows, key=repr)
        return out
    finally:
        conn.close()


class SubtreeTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.big = make_library(self.tmp / "big.vidya")
        self.logs: list[str] = []

    def tearDown(self):
        self._tmp.cleanup()

    def log(self, msg):
        self.logs.append(msg)

    def export(self, path, name="small.vidya", **kw):
        out = self.tmp / name
        export_subtree(self.big, out, path=path, force=True, log=self.log, **kw)
        return out

    def imp(self, small, big=None, **kw):
        kw.setdefault("backup", False)
        return import_subtree(big or self.big, small, log=self.log, **kw)


class TestExport(SubtreeTestCase):
    def test_export_cuts_prefix_and_keeps_ids(self):
        before = self.big.read_bytes()
        small = self.export("/bg/2")
        self.assertEqual(self.big.read_bytes(), before, "source must not change")
        self.assertEqual(q(small, "SELECT url_path, item_id FROM url_paths ORDER BY url_path"), [("2", 6), ("2/1", 7)])
        self.assertEqual(q(small, "SELECT item_id, parent_id, sort_order FROM content_tree WHERE parent_id IS NULL"),
                         [(6, None, 0)])
        self.assertEqual(q(small, "SELECT parent_id FROM chapters WHERE id = 6"), [(None,)])
        self.assertEqual(sorted(r[0] for r in q(small, "SELECT item_id FROM content_tree")), [6, 7, 8, 11])
        self.assertEqual(q(small, "SELECT id FROM image_assets"), [(100,)])
        self.assertEqual(q(small, "SELECT count(*) FROM authors"), [(0,)])
        meta = dict(q(small, "SELECT key, value FROM db_meta"))
        self.assertEqual(meta["library_title"], "Chapter 2")
        self.assertEqual(meta["editor_next_item_id"], "101")
        self.assertNotIn("update_url", meta)
        self.assertNotIn("repo_version", meta)
        content = q(small, "SELECT content FROM records WHERE id = 8")[0][0]
        self.assertIn('data-target="2/1"', content)       # inside: shortened
        self.assertIn('data-target="bg/1/1"', content)    # outside: unchanged
        self.assertEqual(sorted(q(small, "SELECT item_id, url_path FROM search_index")),
                         [(6, "2"), (7, "2/1"), (8, ""), (11, "")])
        self.assertEqual(q(small, "SELECT id, parent_id FROM quick_nav ORDER BY id"), [(6, None), (7, 6)])
        self.assertTrue(any("point outside" in m for m in self.logs))

    def test_export_renumber(self):
        small = self.export("bg/2", renumber=True)
        self.assertEqual(q(small, "SELECT item_id, url_path FROM url_paths ORDER BY item_id"), [(1, "2"), (2, "2/1")])
        self.assertEqual(sorted(r[0] for r in q(small, "SELECT item_id FROM content_tree")), [1, 2, 3, 4])
        self.assertEqual(q(small, "SELECT id FROM image_assets"), [(5,)])
        self.assertEqual(sorted(q(small, "SELECT id, asset_id FROM images")), [(4, 5)])
        content = q(small, "SELECT content FROM records")[0][0]
        self.assertIn('data-target-type="id" data-target="2"', content)   # 7 -> 2
        self.assertIn('data-target-type="id" data-target="3"', content)   # outside: unchanged
        self.assertEqual(q(small, "SELECT id, parent_id, url_path FROM quick_nav ORDER BY id"),
                         [(1, None, "/chapter/1"), (2, 1, "/verse/2")])
        self.assertEqual(dict(q(small, "SELECT key, value FROM db_meta"))["editor_next_item_id"], "6")

    def test_export_errors(self):
        with self.assertRaises(SubtreeError):
            self.export("bg/9")
        out = self.export("bg/2")
        with self.assertRaises(SubtreeError):
            export_subtree(self.big, out, path="bg/1", log=self.log)  # exists, no force


class TestImport(SubtreeTestCase):
    def test_round_trip_replace_is_identical(self):
        before = dump(self.big)
        small = self.export("bg/2")
        s = self.imp(small, under="bg", replace=True)
        self.assertTrue(s["ids_kept"])
        self.assertEqual(dump(self.big), before)

    def test_round_trip_with_edits(self):
        small = self.export("bg")
        conn = sqlite3.connect(small)
        conn.execute("UPDATE records SET content = 'changed' WHERE id = 4")
        conn.execute("INSERT INTO records VALUES (101, 'paragraph', 'new text')")
        conn.execute("INSERT INTO content_tree (parent_id, type, item_id, is_page, sort_order) VALUES (3, 'record', 101, 0, 5)")
        conn.commit()
        conn.close()
        self.imp(small, under="/", replace=True)
        self.assertEqual(q(self.big, "SELECT content FROM records WHERE id = 4"), [("changed",)])
        self.assertEqual(q(self.big, "SELECT parent_id FROM content_tree WHERE item_id = 101"), [(3,)])
        self.assertEqual(q(self.big, "SELECT item_id FROM search_index WHERE search_index MATCH 'new'"), [(101,)])
        self.assertEqual(q(self.big, "SELECT value FROM db_meta WHERE key = 'editor_next_item_id'"), [("102",)])
        self.assertEqual(q(self.big, "SELECT item_id, sort_order FROM content_tree WHERE parent_id IS NULL ORDER BY 2"),
                         [(1, 0), (9, 1)])

    def test_import_copy_under_other_path_renumbers(self):
        small = self.export("bg/2")
        s = self.imp(small, under="other", position=0)
        self.assertFalse(s["ids_kept"])
        self.assertEqual(s["id_range"], (101, 104))
        paths = dict(q(self.big, "SELECT url_path, item_id FROM url_paths WHERE url_path LIKE 'other/%'"))
        self.assertEqual(paths, {"other/2": 101, "other/2/1": 102})
        self.assertEqual(q(self.big, "SELECT item_id, sort_order FROM content_tree WHERE parent_id = 9 ORDER BY 2"),
                         [(101, 0), (10, 1)])
        self.assertEqual(q(self.big, "SELECT parent_id FROM chapters WHERE id = 101"), [(9,)])
        new_rec = [r for r in q(self.big, "SELECT id, content FROM records WHERE id > 100") if "Back" in r[1]][0]
        self.assertIn('data-target="other/2/1"', new_rec[1])   # link inside the copy follows it
        self.assertIn('data-target="bg/1/1"', new_rec[1])      # link to the rest of the library kept
        self.assertIn('data-target-type="id" data-target="102"', new_rec[1])
        self.assertIn('data-target-type="id" data-target="3"', new_rec[1])
        self.assertEqual(q(self.big, "SELECT count(*) FROM image_assets"), [(1,)])  # identical asset reused
        self.assertEqual(q(self.big, "SELECT url_path FROM search_index WHERE item_id = 102"), [("other/2/1",)])
        self.assertEqual(q(self.big, "SELECT parent_id, url_path FROM quick_nav WHERE id = 101"), [(9, "/chapter/101")])
        self.assertEqual(q(self.big, "SELECT value FROM db_meta WHERE key = 'editor_next_item_id'"), [("105",)])
        self.assertFalse(self.logs and any("point to nothing" in m for m in self.logs))

    def test_existing_path_needs_replace(self):
        small = self.export("bg/2")
        before = dump(self.big, skip_meta=())
        with self.assertRaises(SubtreeError):
            self.imp(small, under="bg")
        self.assertEqual(dump(self.big, skip_meta=()), before)

    def test_ids_auto_falls_back_and_keep_fails(self):
        small = self.export("bg/2")
        with self.assertRaises(SubtreeError):
            self.imp(small, under="other", replace=True, ids="keep")
        s = self.imp(small, under="other", replace=True)   # nothing to replace there; 6..11 clash with bg
        self.assertFalse(s["ids_kept"])
        self.assertIsNone(s["roots"][0]["replaced"])

    def test_dry_run_and_backup(self):
        small = self.export("bg/2")
        before = dump(self.big, skip_meta=())
        s = self.imp(small, under="other", dry_run=True, backup=True)
        self.assertTrue(s["dry_run"])
        self.assertEqual(dump(self.big, skip_meta=()), before)
        self.assertEqual(list(self.tmp.glob("big.vidya.bak-*")), [])
        s = self.imp(small, under="other", backup=True)
        self.assertTrue(Path(s["backup"]).is_file())

    def test_failed_import_leaves_no_backup(self):
        small = self.export("bg/2")
        with self.assertRaises(SubtreeError):
            self.imp(small, under="bg", backup=True)
        self.assertEqual(list(self.tmp.glob("big.vidya.bak-*")), [])

    def test_into_another_library_adds_asset_and_author(self):
        small = self.export("bg")
        other = self.tmp / "other.vidya"
        conn = sqlite3.connect(other)
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO db_meta (key, value) VALUES ('editor_next_item_id', '1')")
        conn.commit()
        conn.close()
        s = self.imp(small, big=other, under="/")
        self.assertTrue(s["ids_kept"] is False)
        self.assertEqual(s["assets_added"], 1)
        self.assertEqual(q(other, "SELECT url_path FROM url_paths ORDER BY 1")[0], ("bg",))
        self.assertEqual(q(other, "SELECT name FROM authors"), [("Author",)])
        self.assertEqual(q(other, "SELECT item_id FROM author_links"), [(1,)])
        self.assertEqual(q(other, "SELECT asset_id FROM images ORDER BY id"), [(s["id_range"][1] + 1,)] * 2)


class TestLegacyPaths(SubtreeTestCase):
    def setUp(self):
        super().setUp()
        self.big = make_library(self.tmp / "legacy.vidya", prefix="/en/library", slugs=False)

    def test_export_and_import_under_root_prefix(self):
        small = self.export("/en/library/bg/2")
        self.assertEqual(q(small, "SELECT url_path FROM url_paths ORDER BY 1"), [("/2",), ("/2/1",)])
        self.assertIn('data-target="/2/1"', q(small, "SELECT content FROM records WHERE id = 8")[0][0])
        # '/en/library' is not a node: the imported node becomes a root book with that prefix
        s = self.imp(small, under="/en/library")
        self.assertIsNone(s["parent"])
        self.assertEqual(s["roots"][0]["path"], "/en/library/2")
        new_rec = q(self.big, "SELECT content FROM records WHERE id > 100 AND content LIKE 'Back%'")[0][0]
        self.assertIn('data-target="/en/library/2/1"', new_rec)

    def test_round_trip_replace_without_slugs(self):
        before = dump(self.big)
        small = self.export("en/library/bg/1")
        self.imp(small, under="/en/library/bg", replace=True)
        self.assertEqual(dump(self.big), before)


if __name__ == "__main__":
    unittest.main()
