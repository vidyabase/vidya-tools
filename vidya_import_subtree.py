#!/usr/bin/env python3
"""
Import a small .vidya library into a big one, under a chosen path.

Every root node of SMALL (with everything under it) becomes a child of the node at
--under. The url_paths of SMALL get that node's path as prefix: importing `/path3`
under `/path1/path2` gives `/path1/path2/path3`. --under may also be a path prefix
shared by root books (legacy files keep `/cs/library/bg` with `bg` as a root), or `/`.

With --replace, a node that already has the new path (or the same slug under --under)
is deleted with everything under it, and the imported node takes its place.

Item ids: by default SMALL gets new ids from BIG's editor_next_item_id. With --replace,
SMALL's own ids are kept if none of them is used elsewhere in BIG (--ids auto).

Creates a timestamped backup of BIG first. --dry-run does the whole import inside a
transaction, reports, and rolls it back.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from vidya_lib.item_ids import (  # noqa: E402
    collect_all_item_ids,
    connect_vidya,
    max_entity_id,
    set_db_meta,
    table_exists,
    utc_now_rfc3339,
)
from vidya_lib.subtree import (  # noqa: E402
    ITEM_TABLES,
    QUICK_NAV_URL_RE,
    Node,
    SubtreeError,
    backup_copy,
    check_library,
    columns,
    find_url_path,
    fts_tables,
    get_meta,
    index_entry,
    item_paths,
    join_path,
    last_segment,
    leading_slash_style,
    load_tree,
    open_ro,
    path_core,
    plain_text,
    preorder,
    quick_nav_settings,
    rebase,
    rewrite_wikilinks,
    select_in,
    similar_paths,
    table_sql,
)

ID_MODES = ("auto", "keep", "renumber")


def _backup_path(vidya_path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return vidya_path.with_name(f"{vidya_path.name}.bak-{stamp}")


def _insert(conn: sqlite3.Connection, table: str, cols: list[str], rows: list[list]) -> None:
    if rows:
        conn.executemany(
            f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", rows
        )


def _ensure_table(big: sqlite3.Connection, small: sqlite3.Connection, table: str, log) -> None:
    if not table_exists(big, table):
        big.execute(table_sql(small, table))
        log(f"note: created table {table} (it was missing in the big file)")


class _Importer:
    def __init__(self, big: sqlite3.Connection, small: sqlite3.Connection, log):
        self.b, self.s, self.log = big, small, log
        self.warnings: list[str] = []

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    # ---------------------------------------------------------------- target

    def resolve_target(self, under: str | None, under_id: int | None) -> tuple[int | None, str | None]:
        """(parent item_id or None for root level, path prefix for the new nodes or None)."""
        b = self.b
        if under_id is not None:
            if under_id not in self.b_nodes:
                raise SubtreeError(f"--under-id {under_id} is not in content_tree of the big file")
            return under_id, self.b_paths.get(under_id)
        core = path_core(under or "")
        if not core:
            return None, ""
        found = find_url_path(b, core)
        if found:
            return found
        # A prefix of root-level nodes that is not a node itself (legacy `/cs/library/bg`).
        for cand in (core, "/" + core):
            row = b.execute(
                "SELECT u.url_path FROM url_paths u JOIN content_tree c ON c.item_id = u.item_id "
                "WHERE c.parent_id IS NULL AND substr(u.url_path, 1, length(?) + 1) = ? || '/' LIMIT 1",
                (cand, cand),
            ).fetchone()
            if row:
                return None, cand
        hint = similar_paths(b, core)
        raise SubtreeError(
            f"--under {under}: no node has this path and no root node's path starts with it"
            + (f"\n  similar paths: {', '.join(hint)}" if hint else "")
        )

    # ------------------------------------------------------------------- run

    def run(self, *, under, under_id, position, replace, ids) -> dict:
        b, s = self.b, self.s
        self.s_nodes, s_children = load_tree(s)
        s_roots = s_children.get(None, [])
        if not s_roots:
            raise SubtreeError("the small file has no root node")
        orphans = [i for i, n in self.s_nodes.items() if n.parent_id is not None and n.parent_id not in self.s_nodes]
        if orphans:
            raise SubtreeError(f"the small file has nodes whose parent is missing, e.g. item {orphans[0]}")
        s_items = preorder(s_children, s_roots)
        s_set = set(s_items)
        s_paths = {i: p for i, p in item_paths(s).items() if i in s_set}

        self.b_nodes, b_children = load_tree(b)
        self.b_paths = item_paths(b)
        parent, parent_path = self.resolve_target(under, under_id)
        lead = leading_slash_style(b)
        if lead is None:
            lead = any(p.startswith("/") for p in s_paths.values())
        if parent is not None and parent_path is None:
            self.warn("the --under node has no url_path, so the imported nodes get none either")

        # New url_paths: each small root's path prefix is swapped for parent_path/segment.
        new_paths: dict[int, str] = {}
        root_paths: dict[int, str | None] = {}
        dropped = 0
        for r in s_roots:
            rp = s_paths.get(r)
            seg = self.s_nodes[r].slug or (last_segment(rp) if rp else None)
            nrp = join_path(parent_path, seg, lead) if (seg and parent_path is not None and rp) else None
            root_paths[r] = nrp
            for i in preorder(s_children, [r]):
                p = s_paths.get(i)
                np = rebase(p, rp, nrp) if (p and nrp) else None
                if np is None:
                    dropped += p is not None
                else:
                    new_paths[i] = np
        if dropped:
            self.warn(f"{dropped} url_path(s) of the small file could not be placed under the new path and were left out")

        # --replace: find the node each small root replaces.
        replaced: dict[int, int] = {}
        if replace:
            siblings = b_children.get(parent, [])
            for r in s_roots:
                old = None
                if root_paths[r]:
                    hit = find_url_path(b, root_paths[r])
                    if hit and hit[1] == root_paths[r]:
                        old = hit[0]
                        if self.b_nodes.get(old) is None or self.b_nodes[old].parent_id != parent:
                            raise SubtreeError(
                                f"{root_paths[r]} exists in the big file, but not as a child of --under"
                            )
                if old is None and self.s_nodes[r].slug:
                    old = next((c for c in siblings if self.b_nodes[c].slug == self.s_nodes[r].slug), None)
                if old is None:
                    self.log(f"note: nothing to replace for {root_paths[r] or f'item {r}'}; it is added")
                    continue
                if old in replaced.values():
                    raise SubtreeError(f"two roots of the small file would replace the same item {old}")
                replaced[r] = old

        deleted: list[int] = []
        old_qn_sort: dict[int, int] = {}
        if replaced:
            deleted = preorder(b_children, replaced.values())
            if table_exists(b, "quick_nav"):
                for r, old in replaced.items():
                    row = b.execute("SELECT sort_order FROM quick_nav WHERE id = ?", (old,)).fetchone()
                    if row:
                        old_qn_sort[r] = row[0]
            self.delete_items(deleted)
        deleted_set = set(deleted)

        # Path collisions with what is left in the big file.
        remaining_paths = {p: i for i, p in self.b_paths.items() if i not in deleted_set}
        remaining_cores = {path_core(p) for p in remaining_paths}
        clash = [p for p in new_paths.values() if path_core(p) in remaining_cores]
        if clash:
            raise SubtreeError(
                f"{len(clash)} path(s) already exist in the big file, e.g. {clash[0]}"
                + ("" if replace else " (use --replace to replace them)")
            )
        sib_slugs = {self.b_nodes[c].slug for c in b_children.get(parent, []) if c not in deleted_set}
        for r in s_roots:
            if self.s_nodes[r].slug and self.s_nodes[r].slug in sib_slugs:
                raise SubtreeError(
                    f"slug {self.s_nodes[r].slug!r} already exists under --under"
                    + ("" if replace else " (use --replace to replace it)")
                )

        # Ids.
        mode = ids or ("auto" if replace else "renumber")
        b_ids = collect_all_item_ids(b) | {i for i in self.b_nodes if i not in deleted_set}
        clashing = [i for i in s_items if i in b_ids]
        if mode == "keep" and clashing:
            raise SubtreeError(
                f"{len(clashing)} item id(s) of the small file are already used in the big file, "
                f"e.g. {clashing[0]} (use --ids renumber)"
            )
        keep_ids = mode == "keep" or (mode == "auto" and not clashing)
        if mode == "auto" and clashing:
            self.log(f"note: {len(clashing)} item id(s) clash with the big file (e.g. {clashing[0]}); giving new ids")
        next_id = max(int(get_meta(b, "editor_next_item_id") or 0), max_entity_id(b) + 1)
        if keep_ids:
            self.id_map = {i: i for i in s_items}
            next_id = max(next_id, max(s_items) + 1)
        else:
            self.id_map = {}
            for i in s_items:
                self.id_map[i] = next_id
                next_id += 1
        next_id = self.plan_assets(s_items, b_ids, keep_ids, next_id)

        # Placement among the siblings under --under.
        root_sort: dict[int, int] = {r: self.b_nodes[old].sort_order for r, old in replaced.items()}
        added = [r for r in s_roots if r not in replaced]
        sibs = [c for c in b_children.get(parent, []) if c not in deleted_set]
        resequence: list[tuple[int, int]] = []
        if added:
            if position is None or position >= len(sibs):
                start = max((self.b_nodes[c].sort_order for c in sibs), default=-1) + 1
                for n, r in enumerate(added):
                    root_sort[r] = start + n
            else:
                base = min((self.b_nodes[c].sort_order for c in sibs), default=0)
                order = sibs[:max(position, 0)] + [("new", r) for r in added] + sibs[max(position, 0):]
                for n, x in enumerate(order):
                    if isinstance(x, tuple):
                        root_sort[x[1]] = base + n
                    elif self.b_nodes[x].sort_order != base + n:
                        resequence.append((base + n, x))
        b.executemany("UPDATE content_tree SET sort_order = ? WHERE item_id = ?", resequence)

        # Insert.
        self.parent = parent
        self.s_roots = set(s_roots)
        self.new_paths = new_paths
        self.s_path_lookup = {path_core(p): i for i, p in s_paths.items()}
        self.b_ids_after = b_ids | set(self.id_map.values())
        self.dangling = 0
        self.insert_entities(s_items)
        self.insert_tree(s_items, root_sort)
        self.insert_url_paths(s_items)
        self.insert_authors(s_items, keep_ids)
        self.insert_fts(s_items)
        self.insert_quick_nav(s_children, s_roots, old_qn_sort)
        if self.dangling:
            self.warn(f"{self.dangling} wikilink(s) in the imported part point to nothing in the big file")

        if deleted:
            self.check_links_into_deleted(deleted_set)

        new_max = max(list(self.id_map.values()) + list(self.asset_map.values()) + [next_id - 1])
        set_db_meta(b, "editor_next_item_id", str(max(next_id, new_max + 1)))
        set_db_meta(b, "modified_at", utc_now_rfc3339())

        return {
            "items": len(s_items),
            "roots": [
                {"item_id": self.id_map[r], "path": root_paths[r], "replaced": replaced.get(r)} for r in s_roots
            ],
            "deleted": len(deleted),
            "ids_kept": keep_ids,
            "id_range": (min(self.id_map.values()), max(self.id_map.values())),
            "assets_added": len(self.new_assets),
            "assets_reused": len(self.asset_map) - len(self.new_assets),
            "parent": parent,
            "warnings": self.warnings,
        }

    # ---------------------------------------------------------------- delete

    def delete_items(self, ids: list[int]) -> None:
        b = self.b
        b.execute("DROP TABLE IF EXISTS temp._del")
        b.execute("CREATE TEMP TABLE _del (id INTEGER PRIMARY KEY)")
        b.executemany("INSERT INTO temp._del VALUES (?)", ((i,) for i in ids))
        in_del = "IN (SELECT id FROM temp._del)"
        assets: set[int] = set()
        if table_exists(b, "images"):
            assets = {r[0] for r in b.execute(f"SELECT asset_id FROM images WHERE id {in_del} AND asset_id IS NOT NULL")}
        b.execute(f"DELETE FROM content_tree WHERE item_id {in_del}")
        for t in ITEM_TABLES:
            if table_exists(b, t):
                b.execute(f"DELETE FROM {t} WHERE id {in_del}")
        for t, col in (("url_paths", "item_id"), ("author_links", "item_id"), ("quick_nav", "id")):
            if table_exists(b, t):
                b.execute(f"DELETE FROM {t} WHERE {col} {in_del}")
        for t in fts_tables(b):
            b.execute(f"DELETE FROM {t} WHERE CAST(item_id AS INTEGER) {in_del}")
        if assets and table_exists(b, "image_assets"):
            b.executemany(
                "DELETE FROM image_assets WHERE id = ? AND id NOT IN "
                "(SELECT asset_id FROM images WHERE asset_id IS NOT NULL)",
                ((a,) for a in assets),
            )
        b.execute("DROP TABLE temp._del")

    # ---------------------------------------------------------------- assets

    def plan_assets(self, s_items: list[int], b_ids: set[int], keep_ids: bool, next_id: int) -> int:
        """asset_map: small asset id -> big asset id; new_assets: those to insert."""
        s, b = self.s, self.b
        self.asset_map: dict[int, int] = {}
        self.new_assets: list[int] = []
        if not (table_exists(s, "images") and table_exists(s, "image_assets")):
            return next_id
        used = sorted({
            r[0] for r in select_in(s, "SELECT asset_id FROM images WHERE id IN ({in}) AND asset_id IS NOT NULL", s_items)
        })
        has_b = table_exists(b, "image_assets")
        taken = set(self.id_map.values())
        for a in used:
            row = s.execute("SELECT data FROM image_assets WHERE id = ?", (a,)).fetchone()
            if row is None:
                continue
            data = row[0]
            # Preference: the same asset already in BIG; its own id (if kept and free);
            # an identical asset elsewhere in BIG; a new id.
            if has_b and b.execute("SELECT 1 FROM image_assets WHERE id = ? AND data = ?", (a, data)).fetchone():
                self.asset_map[a] = a
                continue
            if keep_ids and a not in b_ids and a not in taken:
                self.asset_map[a] = a
            elif has_b and (hit := b.execute(
                "SELECT id FROM image_assets WHERE length(data) = ? AND data = ? ORDER BY id LIMIT 1", (len(data), data)
            ).fetchone()):
                self.asset_map[a] = hit[0]
                continue
            else:
                self.asset_map[a] = next_id
                next_id += 1
            taken.add(self.asset_map[a])
            self.new_assets.append(a)
        return next_id

    # --------------------------------------------------------------- inserts

    def new_parent(self, item: int) -> int | None:
        return self.parent if item in self.s_roots else self.id_map[self.s_nodes[item].parent_id]

    def fix_links(self, content: str) -> str:
        b_cores = None

        def fix(kind: str, target: str) -> str | None:
            nonlocal b_cores
            if kind == "path":
                i = self.s_path_lookup.get(path_core(target))
                if i is not None and i in self.new_paths:
                    return self.new_paths[i]
                if b_cores is None:
                    b_cores = self.b_path_cores()
                if path_core(target) not in b_cores:
                    self.dangling += 1
                return None
            if kind == "id" and target.strip().isdigit():
                t = int(target)
                if t in self.id_map:
                    return str(self.id_map[t])
                if t not in self.b_ids_after:
                    self.dangling += 1
            return None

        return rewrite_wikilinks(content, fix)

    def b_path_cores(self) -> set[str]:
        if not hasattr(self, "_b_cores"):
            self._b_cores = {path_core(r[0]) for r in self.b.execute("SELECT url_path FROM url_paths")}
            self._b_cores |= {path_core(p) for p in self.new_paths.values()}
        return self._b_cores

    def insert_entities(self, s_items: list[int]) -> None:
        s, b = self.s, self.b
        for table in ITEM_TABLES + ("image_assets",):
            if not table_exists(s, table):
                continue
            ids = self.new_assets if table == "image_assets" else s_items
            rows = list(select_in(s, f"SELECT * FROM {table} WHERE id IN ({{in}})", ids))
            if not rows:
                continue
            _ensure_table(b, s, table, self.log)
            s_cols = columns(s, table)
            b_cols = set(columns(b, table))
            keep = [n for n, c in enumerate(s_cols) if c in b_cols]
            lost = [c for n, c in enumerate(s_cols) if c not in b_cols and any(r[n] is not None for r in rows)]
            if lost:
                self.warn(f"{table}: column(s) {', '.join(lost)} are not in the big file; their values were left out")
            out = []
            for row in rows:
                rec = dict(zip(s_cols, row))
                old = rec["id"]
                if table == "image_assets":
                    rec["id"] = self.asset_map[old]
                else:
                    rec["id"] = self.id_map[old]
                    if "parent_id" in rec:
                        rec["parent_id"] = self.new_parent(old)
                if table == "images" and rec.get("asset_id") is not None:
                    rec["asset_id"] = self.asset_map.get(rec["asset_id"])
                if table == "records" and isinstance(rec.get("content"), str):
                    rec["content"] = self.fix_links(rec["content"])
                out.append([rec[s_cols[n]] for n in keep])
            _insert(b, table, [s_cols[n] for n in keep], out)

    def insert_tree(self, s_items: list[int], root_sort: dict[int, int]) -> None:
        s, b = self.s, self.b
        s_cols = columns(s, "content_tree")
        b_cols = set(columns(b, "content_tree"))
        cols = [c for c in s_cols if c in b_cols]
        lost_slugs = "slug" in s_cols and "slug" not in b_cols and any(n.slug for n in self.s_nodes.values())
        if lost_slugs:
            self.warn("the big file's content_tree has no slug column; slugs were left out")
        # Keep content_tree.id when ids are kept and none of them is taken (cleaner diffs).
        s_ct = [self.s_nodes[i].ct_id for i in s_items]
        taken = {r[0] for r in select_in(b, "SELECT id FROM content_tree WHERE id IN ({in})", s_ct)}
        keep_ct = all(self.id_map[i] == i for i in s_items) and not taken
        if not keep_ct:
            cols.remove("id")
        rows = list(select_in(s, "SELECT * FROM content_tree WHERE item_id IN ({in})", s_items))
        order = {i: n for n, i in enumerate(s_items)}
        rows.sort(key=lambda r: order[r[s_cols.index("item_id")]])
        out = []
        for row in rows:
            rec = dict(zip(s_cols, row))
            old = rec["item_id"]
            rec["item_id"] = self.id_map[old]
            rec["parent_id"] = self.new_parent(old)
            if old in root_sort:
                rec["sort_order"] = root_sort[old]
            out.append([rec[c] for c in cols])
        _insert(b, "content_tree", cols, out)

    def insert_url_paths(self, s_items: list[int]) -> None:
        if not self.new_paths:
            return
        s, b = self.s, self.b
        _ensure_table(b, s, "url_paths", self.log)
        s_cols = columns(s, "url_paths")
        cols = [c for c in s_cols if c in set(columns(b, "url_paths"))]
        out = []
        for row in select_in(s, "SELECT * FROM url_paths WHERE item_id IN ({in})", list(self.new_paths)):
            rec = dict(zip(s_cols, row))
            old = rec["item_id"]
            rec["url_path"] = self.new_paths[old]
            rec["item_id"] = self.id_map[old]
            out.append([rec[c] for c in cols])
        _insert(b, "url_paths", cols, out)

    def insert_authors(self, s_items: list[int], keep_ids: bool) -> None:
        s, b = self.s, self.b
        if not (table_exists(s, "author_links") and table_exists(s, "authors")):
            return
        link_cols = columns(s, "author_links")
        links = [dict(zip(link_cols, r)) for r in
                 select_in(s, "SELECT * FROM author_links WHERE item_id IN ({in})", s_items)]
        if not links:
            return
        _ensure_table(b, s, "authors", self.log)
        _ensure_table(b, s, "author_links", self.log)
        a_cols = columns(s, "authors")
        b_a_cols = set(columns(b, "authors"))
        author_map: dict[int, int] = {}
        for aid in sorted({l["author_id"] for l in links}):
            row = s.execute("SELECT * FROM authors WHERE id = ?", (aid,)).fetchone()
            if row is None:
                continue
            rec = dict(zip(a_cols, row))
            hit = b.execute("SELECT id FROM authors WHERE id = ? AND name = ?", (aid, rec["name"])).fetchone() \
                or b.execute("SELECT id FROM authors WHERE name = ? ORDER BY id LIMIT 1", (rec["name"],)).fetchone()
            if hit:
                author_map[aid] = hit[0]
                continue
            cols = [c for c in a_cols if c in b_a_cols]
            if b.execute("SELECT 1 FROM authors WHERE id = ?", (aid,)).fetchone():
                cols.remove("id")
            cur = b.execute(f"INSERT INTO authors ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                            [rec[c] for c in cols])
            author_map[aid] = cur.lastrowid
        b_l_cols = set(columns(b, "author_links"))
        for l in links:
            if l["author_id"] not in author_map:
                continue
            l["item_id"] = self.id_map[l["item_id"]]
            l["author_id"] = author_map[l["author_id"]]
            cols = [c for c in link_cols if c in b_l_cols]
            if not keep_ids or b.execute("SELECT 1 FROM author_links WHERE id = ?", (l["id"],)).fetchone():
                cols.remove("id")
            b.execute(f"INSERT INTO author_links ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                      [l[c] for c in cols])

    def insert_fts(self, s_items: list[int]) -> None:
        s, b = self.s, self.b
        targets = fts_tables(b)
        if not targets:
            return
        # item -> (rowid, ...row values) from the small file's own FTS tables
        s_search: dict[int, tuple] = {}
        s_legacy: dict[int, tuple] = {}
        if table_exists(s, "search_index"):
            for r in select_in(s, "SELECT rowid, item_id, type, title, content FROM search_index "
                                  "WHERE CAST(item_id AS INTEGER) IN ({in})", s_items):
                s_search[int(r[1])] = (r[0],) + r[2:]
        if table_exists(s, "content_fts"):
            for r in select_in(s, "SELECT rowid, item_id, item_type, plain_text FROM content_fts "
                                  "WHERE CAST(item_id AS INTEGER) IN ({in})", s_items):
                s_legacy[int(r[1])] = (r[0],) + r[2:]
        computed = 0
        rows_new: list[list] = []
        rows_legacy: list[list] = []
        for i in s_items:
            node: Node = self.s_nodes[i]
            nid = self.id_map[i]
            path = self.new_paths.get(i, "")
            rowid_new = rowid_legacy = None
            if i in s_search:
                rowid_new, type_, title, content = s_search[i]
            elif i in s_legacy:
                _, type_, text = s_legacy[i]
                title, content = (text, "") if node.is_page else ("", text)
            else:
                type_ = node.type
                title, content = index_entry(s, node)
                computed += 1
            rows_new.append([rowid_new, nid, type_, title or "", path, content or ""])
            if i in s_legacy:
                rowid_legacy, item_type, text = s_legacy[i]
                rows_legacy.append([rowid_legacy, item_type, nid, text])
            else:
                rows_legacy.append([None, type_, nid, plain_text(content) or plain_text(title)])
        if "search_index" in targets:
            self._insert_fts_rows("search_index", ["item_id", "type", "title", "url_path", "content"], rows_new)
        if "content_fts" in targets:
            self._insert_fts_rows("content_fts", ["item_type", "item_id", "plain_text"], rows_legacy)
        if computed:
            self.log(f"note: built search rows for {computed} item(s) the small file had not indexed")

    def _insert_fts_rows(self, table: str, cols: list[str], rows: list[list]) -> None:
        """Keep the small file's FTS rowids when ids are kept and none is taken (cleaner diffs)."""
        rowids = [r[0] for r in rows]
        keep = (
            all(self.id_map[i] == i for i in self.id_map)
            and None not in rowids
            and not any(True for _ in select_in(self.b, f"SELECT 1 FROM {table} WHERE rowid IN ({{in}})", rowids))
        )
        if keep:
            _insert(self.b, table, ["rowid"] + cols, rows)
        else:
            _insert(self.b, table, cols, [r[1:] for r in rows])

    def insert_quick_nav(self, s_children, s_roots: list[int], old_qn_sort: dict[int, int]) -> None:
        b = self.b
        if not table_exists(b, "quick_nav"):
            return
        routes, base = quick_nav_settings(b)

        def qn_ancestor(item: int | None) -> int | None:
            while item is not None:
                if b.execute("SELECT 1 FROM quick_nav WHERE id = ?", (item,)).fetchone():
                    return item
                row = b.execute("SELECT parent_id FROM content_tree WHERE item_id = ?", (item,)).fetchone()
                item = row[0] if row else None
            return None

        counters: dict[int | None, int] = {}

        def next_sort(qn_parent: int | None) -> int:
            if qn_parent not in counters:
                if qn_parent is not None and qn_parent in self.id_map.values():
                    counters[qn_parent] = base
                else:
                    cur = b.execute(
                        "SELECT MAX(sort_order) FROM quick_nav WHERE parent_id IS ?", (qn_parent,)
                    ).fetchone()[0]
                    counters[qn_parent] = base if cur is None else cur + 1
            n = counters[qn_parent]
            counters[qn_parent] = n + 1
            return n

        top = qn_ancestor(self.parent)
        rows = []
        for r in s_roots:
            stack = [(r, top)]
            while stack:
                item, qn_parent = stack.pop()
                node = self.s_nodes[item]
                nid = self.id_map[item]
                child_parent = qn_parent
                path = self.new_paths.get(item)
                code = (node.slug or (last_segment(path) if path else "") or "").strip()
                if node.type in routes and code:
                    sort = old_qn_sort[item] if item in old_qn_sort else next_sort(qn_parent)
                    rows.append((nid, qn_parent, sort, code, f"/{routes[node.type]}/{nid}"))
                    child_parent = nid
                stack.extend((c, child_parent) for c in reversed(s_children.get(item, [])))
        _insert(b, "quick_nav", ["id", "parent_id", "sort_order", "code", "url_path"], rows)

    # ---------------------------------------------------------------- checks

    def check_links_into_deleted(self, deleted: set[int]) -> None:
        """Count wikilinks elsewhere in the big file that pointed into the replaced part and now lead nowhere."""
        b = self.b
        if not table_exists(b, "records"):
            return
        new_ids = set(self.id_map.values())
        gone_ids = deleted - new_ids
        gone_paths = {path_core(p) for i, p in self.b_paths.items() if i in deleted} - self.b_path_cores()
        if not gone_ids and not gone_paths:
            return
        broken = 0

        def check(kind: str, target: str) -> None:
            nonlocal broken
            if kind == "id" and target.strip().isdigit() and int(target) in gone_ids:
                broken += 1
            elif kind == "path" and path_core(target) in gone_paths:
                broken += 1

        for rid, content in b.execute("SELECT id, content FROM records WHERE content LIKE '%wikilink%'"):
            if rid not in new_ids:
                rewrite_wikilinks(content, check)
        if broken:
            self.warn(f"{broken} wikilink(s) elsewhere in the big file pointed into the replaced part "
                      "and now point to nothing")


def import_subtree(
    big: Path,
    small: Path,
    *,
    under: str | None = None,
    under_id: int | None = None,
    position: int | None = None,
    replace: bool = False,
    ids: str | None = None,
    dry_run: bool = False,
    backup: bool = True,
    log=print,
) -> dict:
    big, small = Path(big), Path(small)
    for p in (big, small):
        if not p.is_file():
            raise SubtreeError(f"file not found: {p}")
    if big.resolve() == small.resolve():
        raise SubtreeError("the small and the big file are the same file")
    if ids is not None and ids not in ID_MODES:
        raise SubtreeError(f"--ids must be one of {', '.join(ID_MODES)}")
    if under is None and under_id is None:
        raise SubtreeError("give --under PATH or --under-id ID")

    s = open_ro(small)
    try:
        check_library(s, small)
        b_check = open_ro(big)
        try:
            check_library(b_check, big)
        finally:
            b_check.close()

        backup_file = None
        if not dry_run and backup:
            backup_file = _backup_path(big)
            backup_copy(big, backup_file)

        b = connect_vidya(big)
        b.isolation_level = None
        try:
            b.execute("BEGIN IMMEDIATE")
            try:
                imp = _Importer(b, s, log)
                stats = imp.run(under=under, under_id=under_id, position=position, replace=replace, ids=ids)
                problems = b.execute("PRAGMA foreign_key_check").fetchall()
                if problems:
                    raise SubtreeError(f"foreign key check failed: {problems[:3]}")
            except BaseException:
                b.execute("ROLLBACK")
                if backup_file is not None:
                    backup_file.unlink()  # nothing was changed: the backup is not needed
                raise
            if dry_run:
                b.execute("ROLLBACK")
            else:
                b.execute("COMMIT")
                b.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            b.close()
    finally:
        s.close()
    stats["backup"] = str(backup_file) if backup_file else None
    if backup_file:
        log(f"backup: {backup_file}")
    stats["dry_run"] = dry_run
    for w in stats["warnings"]:
        log(f"warning: {w}")
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Import a small .vidya library into a big one under a chosen path.")
    parser.add_argument("big", type=Path, help="the .vidya file to import into (modified, after a backup)")
    parser.add_argument("small", type=Path, help="the .vidya file to import (not modified)")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--under", metavar="PATH", help="url_path to put the small library under; '/' = top level")
    target.add_argument("--under-id", type=int, metavar="ID", help="item id of the node to put it under")
    parser.add_argument("--position", type=int, metavar="N",
                        help="put new nodes at index N among the siblings (default: after the last)")
    parser.add_argument("--replace", action="store_true",
                        help="replace the existing node with the same path / slug, with everything under it")
    parser.add_argument("--ids", choices=ID_MODES,
                        help="auto = keep the small file's ids if none clash, else new ids; keep = keep or fail; "
                             "renumber = always new ids (default: auto with --replace, renumber without)")
    parser.add_argument("--dry-run", action="store_true", help="do the import in a transaction, report, roll back")
    args = parser.parse_args()

    try:
        s = import_subtree(
            args.big, args.small, under=args.under, under_id=args.under_id, position=args.position,
            replace=args.replace, ids=args.ids, dry_run=args.dry_run,
        )
    except SubtreeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    for r in s["roots"]:
        what = f"replaced item {r['replaced']}" if r["replaced"] is not None else "added"
        print(f"{r['path'] or '(no path)'}: item {r['item_id']}, {what}")
    lo, hi = s["id_range"]
    print(f"imported {s['items']} item(s), ids {'kept' if s['ids_kept'] else 'new'} ({lo}–{hi})"
          + (f", deleted {s['deleted']} old item(s)" if s["deleted"] else ""))
    if s["assets_added"] or s["assets_reused"]:
        print(f"image assets: {s['assets_added']} added, {s['assets_reused']} reused")
    print("dry run: no changes made" if s["dry_run"] else f"done: {args.big}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
