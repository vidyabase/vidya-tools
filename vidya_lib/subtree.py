"""Shared helpers for vidya_export_subtree.py and vidya_import_subtree.py.

A "subtree" is one node of content_tree with all its descendants, plus every row that
belongs to them: entity rows, url_paths, image placements and their assets, author
links, full-text search rows and quick-nav rows.

url_paths are handled as stored strings, not rebuilt from slugs: legacy files keep
paths like `/cs/library/sb/1` whose prefix is not a node, and have no slugs at all.
Moving a subtree therefore swaps the path prefix of its root for a new one.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator

from vidya_lib.item_ids import ENTITY_TABLES, FTS_TABLES, REFERENCE_COLUMNS, table_exists

# Entity tables whose id is a content_tree item (image_assets is not a tree node).
ITEM_TABLES: tuple[str, ...] = tuple(t for t in ENTITY_TABLES if t != "image_assets")

# content_tree.type -> entity table; anything else is stored in records.
TYPE_TABLE: dict[str, str] = {
    "book": "books",
    "canto": "books",
    "chapter": "chapters",
    "verse": "verses",
    "section": "sections",
    "footnote-container": "footnote_containers",
    "transcript": "transcripts",
    "letter": "letters",
    "image": "images",
}

# Tables these tools understand. Others are reported, not touched.
CORE_TABLES = frozenset(
    {"db_meta", "content_tree", "url_paths", "authors", "author_links", "quick_nav", "sqlite_sequence"}
    | set(ENTITY_TABLES)
    | set(FTS_TABLES)
)

# db_meta keys that tie a file to its vidya repo (VIDYA-REPO-FORMAT.md).
REPO_META_KEYS: tuple[str, ...] = (
    "repo_version",
    "update_url",
    "update-url",
    "recommended_min_reader_version",
    "required_min_reader_version",
)

DEFAULT_QUICK_NAV_TYPES = frozenset({"book", "chapter", "verse"})
QUICK_NAV_URL_RE = re.compile(r"^/([^/]+)/(\d+)$")

CHUNK = 500


class SubtreeError(Exception):
    """A problem the user has to fix; nothing was written."""


# ---------------------------------------------------------------- connections


def open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def check_library(conn: sqlite3.Connection, path: Path) -> None:
    for table in ("content_tree", "db_meta"):
        if not table_exists(conn, table):
            raise SubtreeError(f"{path}: not a vidya library (missing table {table})")


def columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def table_sql(conn: sqlite3.Connection, name: str) -> str | None:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (name,)).fetchone()
    return row[0] if row else None


def chunks(items: Iterable, size: int = CHUNK) -> Iterator[list]:
    buf: list = []
    for item in items:
        buf.append(item)
        if len(buf) >= size:
            yield buf
            buf = []
    if buf:
        yield buf


def select_in(conn: sqlite3.Connection, sql: str, ids: Iterable[int]) -> Iterator[tuple]:
    """Run `sql` (containing one `{in}` placeholder) over ids in chunks."""
    for part in chunks(ids):
        yield from conn.execute(sql.format(**{"in": ",".join("?" * len(part))}), part)


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM db_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def user_tables(conn: sqlite3.Connection) -> list[str]:
    """Ordinary and virtual tables, without SQLite internals and FTS shadow tables."""
    names = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    fts = [n for n in names if (table_sql(conn, n) or "").upper().startswith("CREATE VIRTUAL TABLE")]
    return [n for n in names if not any(n.startswith(f + "_") for f in fts)]


def unknown_tables(conn: sqlite3.Connection) -> list[str]:
    return [t for t in user_tables(conn) if t not in CORE_TABLES]


# ---------------------------------------------------------------------- tree


@dataclass
class Node:
    item_id: int
    parent_id: int | None
    type: str
    slug: str | None
    is_page: int
    sort_order: int
    ct_id: int


def load_tree(conn: sqlite3.Connection) -> tuple[dict[int, Node], dict[int | None, list[int]]]:
    """All content_tree nodes, and children per parent in reader order."""
    slug = "slug" if "slug" in columns(conn, "content_tree") else "NULL"
    nodes: dict[int, Node] = {}
    children: dict[int | None, list[int]] = {}
    for ct_id, parent_id, type_, item_id, slug_v, is_page, sort_order in conn.execute(
        f"SELECT id, parent_id, type, item_id, {slug}, is_page, COALESCE(sort_order, 0) "
        "FROM content_tree ORDER BY parent_id, COALESCE(sort_order, 0), id"
    ):
        if item_id in nodes:
            raise SubtreeError(f"content_tree has item_id {item_id} more than once")
        nodes[item_id] = Node(item_id, parent_id, type_, slug_v, is_page or 0, sort_order, ct_id)
        children.setdefault(parent_id, []).append(item_id)
    return nodes, children


def preorder(children: dict[int | None, list[int]], roots: Iterable[int]) -> list[int]:
    out: list[int] = []
    stack = list(reversed(list(roots)))
    while stack:
        item = stack.pop()
        out.append(item)
        stack.extend(reversed(children.get(item, [])))
    return out


def entity_title(conn: sqlite3.Connection, node: Node) -> str | None:
    table = TYPE_TABLE.get(node.type, "records")
    if table == "records" or not table_exists(conn, table) or "title" not in columns(conn, table):
        return None
    row = conn.execute(f"SELECT title FROM {table} WHERE id = ?", (node.item_id,)).fetchone()
    return row[0] if row and row[0] else None


# --------------------------------------------------------------------- paths


def path_core(path: str) -> str:
    return path.strip().strip("/")


def last_segment(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


def find_url_path(conn: sqlite3.Connection, path: str) -> tuple[int, str] | None:
    """Look a path up with or without its leading slash: (item_id, stored url_path)."""
    core = path_core(path)
    if not core or not table_exists(conn, "url_paths"):
        return None
    for cand in (core, "/" + core):
        row = conn.execute("SELECT item_id, url_path FROM url_paths WHERE url_path = ?", (cand,)).fetchone()
        if row:
            return int(row[0]), row[1]
    return None


def item_paths(conn: sqlite3.Connection) -> dict[int, str]:
    if not table_exists(conn, "url_paths"):
        return {}
    return {int(i): p for p, i in conn.execute("SELECT url_path, item_id FROM url_paths")}


def similar_paths(conn: sqlite3.Connection, path: str, limit: int = 5) -> list[str]:
    if not table_exists(conn, "url_paths"):
        return []
    seg = last_segment(path_core(path))
    return [
        r[0]
        for r in conn.execute(
            "SELECT url_path FROM url_paths WHERE url_path = ? OR url_path LIKE ? ORDER BY length(url_path) LIMIT ?",
            (seg, "%/" + seg, limit),
        )
    ]


def rebase(path: str, old_root: str, new_root: str) -> str | None:
    """Swap the old_root prefix of path for new_root; None if path is not under old_root.

    Leading slashes are ignored when comparing; the result takes new_root's style.
    """
    p, o, n = path_core(path), path_core(old_root), path_core(new_root)
    if p == o:
        rest = ""
    elif p.startswith(o + "/"):
        rest = p[len(o):]
    else:
        return None
    lead = "/" if new_root.startswith("/") else ""
    return lead + n + rest


def join_path(parent_path: str, segment: str, lead: bool) -> str:
    if path_core(parent_path):
        return parent_path.rstrip("/") + "/" + segment
    return ("/" if lead else "") + segment


def leading_slash_style(conn: sqlite3.Connection) -> bool | None:
    """True if most url_paths start with '/', None if there are none."""
    if not table_exists(conn, "url_paths"):
        return None
    n, slashed = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(substr(url_path, 1, 1) = '/'), 0) FROM url_paths"
    ).fetchone()
    return None if not n else slashed * 2 > n


# ----------------------------------------------------------------- wikilinks

_A_TAG_RE = re.compile(r"<a\b[^>]*>", re.IGNORECASE | re.DOTALL)
# Quotes may be JSON-escaped (\") inside table / wfw-pairs records.
_TYPE_ATTR_RE = re.compile(r"""\bdata-target-type\s*=\s*(\\?["'])(.*?)\1""", re.IGNORECASE | re.DOTALL)
_TARGET_ATTR_RE = re.compile(r"""\bdata-target\s*=\s*(\\?["'])(.*?)\1""", re.IGNORECASE | re.DOTALL)


def rewrite_wikilinks(content: str, fn: Callable[[str, str], str | None]) -> str:
    """Call fn(target_type, target) for every wikilink; a returned string replaces the target."""
    if not content or "wikilink" not in content:
        return content

    def on_tag(m: re.Match) -> str:
        tag = m.group(0)
        if "wikilink" not in tag:
            return tag
        tm, gm = _TYPE_ATTR_RE.search(tag), _TARGET_ATTR_RE.search(tag)
        if not tm or not gm:
            return tag
        new = fn(tm.group(2).lower(), gm.group(2))
        if new is None or new == gm.group(2):
            return tag
        return tag[: gm.start(2)] + new + tag[gm.end(2):]

    return _A_TAG_RE.sub(on_tag, content)


# ----------------------------------------------------------- full-text search

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def plain_text(value) -> str:
    if not value:
        return ""
    text = html.unescape(_TAG_RE.sub(" ", str(value))).replace("\xa0", " ")
    return _WS_RE.sub(" ", text).strip()


def _json_strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _json_strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _json_strings(v)]
    return []


def index_entry(conn: sqlite3.Connection, node: Node) -> tuple[str, str]:
    """(title, content) for search_index, built as in VIDYA-FORMAT-AGENTS.md §12.2."""
    table = TYPE_TABLE.get(node.type)
    if node.type == "image":
        row = conn.execute("SELECT caption, alt FROM images WHERE id = ?", (node.item_id,)).fetchone()
        caption, alt = (row or (None, None))
        return plain_text(caption), " ".join(x for x in (plain_text(caption), plain_text(alt)) if x)
    if table:
        return plain_text(entity_title(conn, node)), ""
    row = conn.execute("SELECT content_type, content FROM records WHERE id = ?", (node.item_id,)).fetchone()
    if not row:
        return "", ""
    ctype, content = row
    if ctype in ("audio", "video", "file-link", "wfw-pairs", "table"):
        try:
            data = json.loads(content or "")
        except ValueError:
            return "", plain_text(content)
        if ctype in ("audio", "video", "file-link") and isinstance(data, dict):
            title = plain_text(data.get("title"))
            parts = [title, str(data.get("url") or ""), plain_text(data.get("caption"))]
            return title, " ".join(p for p in parts if p)
        if ctype == "table" and isinstance(data, dict):
            data = [c.get("content") for r in data.get("rows", []) for c in (r.get("cells") or {}).values()
                    if isinstance(c, dict)]
        return "", " ".join(t for t in (plain_text(s) for s in _json_strings(data)) if t)
    return "", plain_text(content)


def fts_tables(conn: sqlite3.Connection) -> list[str]:
    return [t for t in FTS_TABLES if table_exists(conn, t)]


# ------------------------------------------------------------------ quick nav


def quick_nav_settings(conn: sqlite3.Connection) -> tuple[dict[str, str], int]:
    """How quick_nav was built: content_tree type -> route name, and the first sort_order.

    Types are read from the nodes already in quick_nav, routes from their url_path
    (legacy files route cantos as /book/<id>). Empty quick_nav: the defaults of
    vidya_enable_quick_nav.py.
    """
    routes: dict[str, str] = {}
    for ct_type, url in conn.execute(
        "SELECT c.type, q.url_path FROM quick_nav q JOIN content_tree c ON c.item_id = q.id GROUP BY c.type"
    ):
        m = QUICK_NAV_URL_RE.match(url or "")
        routes[ct_type] = m.group(1) if m else ct_type
    if not routes:
        routes = {t: t for t in DEFAULT_QUICK_NAV_TYPES}
    base = conn.execute("SELECT MIN(sort_order) FROM quick_nav").fetchone()[0]
    return routes, int(base or 0)


# ------------------------------------------------------------------- id remap


def remap_ids(conn: sqlite3.Connection, mapping: dict[int, int]) -> None:
    """Give items and image assets new ids everywhere they are referenced.

    `mapping` must cover every id it moves to (no target may be an id left in place).
    """
    changes = {o: n for o, n in mapping.items() if o != n}
    if not changes:
        return
    conn.execute("DROP TABLE IF EXISTS temp._idmap")
    conn.execute("CREATE TEMP TABLE _idmap (old INTEGER PRIMARY KEY, new INTEGER NOT NULL)")
    conn.executemany("INSERT INTO temp._idmap VALUES (?, ?)", changes.items())

    targets: list[tuple[str, str]] = [(t, "id") for t in ENTITY_TABLES]
    targets += list(REFERENCE_COLUMNS)
    targets += [(t, "item_id") for t in FTS_TABLES]
    targets += [("quick_nav", "id"), ("quick_nav", "parent_id")]
    for table, col in targets:
        if not table_exists(conn, table) or col not in columns(conn, table):
            continue
        # Two passes through negative values so unique columns never collide halfway.
        conn.execute(
            f"UPDATE {table} SET {col} = -(SELECT new FROM temp._idmap WHERE old = {table}.{col}) "
            f"WHERE {col} IN (SELECT old FROM temp._idmap)"
        )
        conn.execute(f"UPDATE {table} SET {col} = -{col} WHERE {col} < 0")

    if table_exists(conn, "quick_nav"):
        for qid, url in conn.execute("SELECT id, url_path FROM quick_nav").fetchall():
            m = QUICK_NAV_URL_RE.match(url or "")
            if m and int(m.group(2)) in changes:
                conn.execute(
                    "UPDATE quick_nav SET url_path = ? WHERE id = ?",
                    (f"/{m.group(1)}/{changes[int(m.group(2))]}", qid),
                )

    if table_exists(conn, "records"):

        def fix(kind: str, target: str) -> str | None:
            if kind == "id" and target.strip().isdigit() and int(target) in changes:
                return str(changes[int(target)])
            return None

        rows = conn.execute("SELECT id, content FROM records WHERE content LIKE '%wikilink%'").fetchall()
        for rid, content in rows:
            new = rewrite_wikilinks(content, fix)
            if new != content:
                conn.execute("UPDATE records SET content = ? WHERE id = ?", (new, rid))
    conn.execute("DROP TABLE temp._idmap")


def backup_copy(src: Path, dst: Path) -> None:
    """Consistent copy of a (possibly WAL-mode) SQLite file."""
    s = open_ro(src)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
