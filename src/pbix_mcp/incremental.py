"""Add model objects to a large .pbix without rebuilding the whole DataModel.

The full rebuild (``_rebuild_datamodel``) decodes every table and re-encodes
it: fine for small models, but a 300 MB Report Server model with a 3.3M-row
fact table needs more than 13 GB of memory. This module adds one object at a
time instead:

1. Evaluate what the object needs, reading only the tables it references
   (plus those that connect them through relationships).
2. Build just that object in a scratch model whose IDs start above the target
   model's MAXID, so every ID and storage-file name is free in the target.
3. Transplant: copy the scratch model's rows for those IDs into the target's
   metadata, and append its storage files after the target's data files
   (``abf_append``). Existing tables, their files and their bytes are untouched.
4. Re-compress (XPress9).

Measured on that 300 MB model: ~2.5 s to unpack, ~1 s to append, ~6 s to
re-pack, ~1.5 GB peak memory, plus the time to read the referenced tables.
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from contextlib import contextmanager
from typing import Any, Iterator

# Model-level singletons the scratch build also writes: never copied.
_SKIP_TABLES = {"DBPROPERTIES", "Model", "Culture", "LinguisticMetadata", "DataSource", "Expression",
                "QueryGroup", "sqlite_sequence"}
_ID_GAP = 1000


class IncrementalError(RuntimeError):
    """The object cannot be added in place; the message says why."""


# ---------------------------------------------------------------------------
# Model I/O
# ---------------------------------------------------------------------------

def _server():
    from pbix_mcp import server
    return server


@contextmanager
def _metadata(meta_bytes: bytes) -> Iterator[sqlite3.Connection]:
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    try:
        tmp.write(meta_bytes)
        tmp.close()
        conn = sqlite3.connect(tmp.name)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
    finally:
        os.unlink(tmp.name)


def _read_db(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


class Model:
    """The open file's DataModel, decompressed once for an edit."""

    def __init__(self, alias: str) -> None:
        from pbix_mcp.formats.abf_rebuild import read_metadata_sqlite
        from pbix_mcp.formats.datamodel_roundtrip import decompress_datamodel

        self.alias = alias
        self.info = _server()._ensure_open(alias)
        self.dm_path = os.path.join(self.info["work_dir"], "DataModel")
        with open(self.dm_path, "rb") as fh:
            self.dm_bytes = fh.read()
        self.abf = decompress_datamodel(self.dm_bytes)
        self.meta = read_metadata_sqlite(self.abf)

    def max_id(self) -> int:
        with _metadata(self.meta) as conn:
            row = conn.execute("SELECT Value FROM DBPROPERTIES WHERE Name = 'MAXID'").fetchone()
            ids = [int(row[0])] if row else []
            for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                if "ID" in [c[1] for c in conn.execute(f"PRAGMA table_info([{t}])")]:
                    ids.append(conn.execute(f"SELECT COALESCE(MAX(ID), 0) FROM [{t}]").fetchone()[0])
        return max(ids)

    def table_names(self) -> list[str]:
        with _metadata(self.meta) as conn:
            return [r[0] for r in conn.execute(
                "SELECT Name FROM [Table] WHERE ModelID = 1 AND Name NOT LIKE 'H$%' AND Name NOT LIKE 'R$%' "
                "AND Name NOT LIKE 'U$%'")]

    def columns_by_table(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        with _metadata(self.meta) as conn:
            for t, c in conn.execute(
                    "SELECT t.Name, COALESCE(c.ExplicitName, c.InferredName) FROM [Column] c JOIN [Table] t "
                    "ON t.ID = c.TableID WHERE t.ModelID = 1 AND c.Type <> 3"):
                out.setdefault(t, []).append(c)
        return out

    def relationships(self) -> list[dict]:
        sql = """SELECT ft.Name FromTable, COALESCE(fc.ExplicitName, fc.InferredName) FromColumn,
                        tt.Name ToTable, COALESCE(tc.ExplicitName, tc.InferredName) ToColumn,
                        r.IsActive, r.CrossFilteringBehavior, r.FromCardinality, r.ToCardinality,
                        r.JoinOnDateBehavior
                 FROM Relationship r JOIN [Table] ft ON ft.ID = r.FromTableID JOIN [Table] tt ON tt.ID = r.ToTableID
                 JOIN [Column] fc ON fc.ID = r.FromColumnID JOIN [Column] tc ON tc.ID = r.ToColumnID"""
        with _metadata(self.meta) as conn:
            return [dict(r) for r in conn.execute(sql)]

    def measures(self) -> dict[str, str]:
        with _metadata(self.meta) as conn:
            return {r[0]: r[1] or "" for r in conn.execute("SELECT Name, Expression FROM Measure")}

    def read_table(self, name: str) -> dict:
        from pbix_mcp.formats.vertipaq_decoder import read_table_from_abf

        td = read_table_from_abf(self.abf, name, self.meta, include_calculated=True)
        return {"columns": list(td.get("columns") or []), "rows": [list(r) for r in td.get("rows") or []]}

    def write(self, new_abf: bytes, patch=None) -> int:
        """Store the edited model. ``patch(ctx)`` updates a loaded DAX context in place.

        Reloading the context of a large model costs minutes, so an edit that
        knows what it added (a table, a column, a relationship) patches it
        instead; any failure falls back to a reload on the next evaluation.
        """
        from pbix_mcp.formats.datamodel_roundtrip import compress_datamodel

        new_dm = compress_datamodel(new_abf, original_dm=self.dm_bytes)
        with open(self.dm_path, "wb") as fh:
            fh.write(new_dm)
        self.info["modified"] = True
        cache = _server()._dax_cache
        ctx = cache.pop(self.alias, None)
        if ctx is not None and patch is not None:
            try:
                patch(ctx)
                cache[self.alias] = ctx
            except Exception:  # noqa: BLE001 - a reload is always correct
                cache.pop(self.alias, None)
        return len(new_dm)


# ---------------------------------------------------------------------------
# What an expression needs
# ---------------------------------------------------------------------------

def referenced_tables(expression: str, table_names: list[str], relationships: list[dict]) -> set[str]:
    """Tables named in ``expression`` plus the tables on relationship paths between them."""
    from pbix_mcp.authoring import _strip_comments_and_strings

    masked, _, _ = _strip_comments_and_strings(expression)
    found = set()
    for name in table_names:
        quoted = "'" + name.replace("'", "''") + "'"
        if quoted.lower() in masked.lower():
            found.add(name)
        elif re.fullmatch(r"[A-Za-z_][\w]*", name) and re.search(rf"(?<![\w'\[]){re.escape(name)}(?![\w])",
                                                                  masked, re.IGNORECASE):
            found.add(name)
    if len(found) < 2:
        return found
    graph: dict[str, set[str]] = {}
    for r in relationships:
        graph.setdefault(r["FromTable"], set()).add(r["ToTable"])
        graph.setdefault(r["ToTable"], set()).add(r["FromTable"])
    start, *rest = sorted(found)
    needed = set(found)
    for goal in rest:  # shortest path from the first table to each other one
        prev: dict[str, str | None] = {start: None}
        queue = [start]
        while queue and goal not in prev:
            cur = queue.pop(0)
            for nxt in graph.get(cur, ()):
                if nxt not in prev:
                    prev[nxt] = cur
                    queue.append(nxt)
        node: str | None = goal if goal in prev else None
        while node:
            needed.add(node)
            node = prev[node]
    return needed


# ---------------------------------------------------------------------------
# Scratch build and transplant
# ---------------------------------------------------------------------------

def _infer_type(values: list[Any]) -> str:
    import datetime as dt

    seen = [v for v in values if v is not None]
    if not seen:
        return "String"
    if all(isinstance(v, bool) for v in seen):
        return "Boolean"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in seen):
        return "Int64"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in seen):
        return "Double"
    if all(isinstance(v, (dt.date, dt.datetime)) for v in seen):
        return "DateTime"
    return "String"


def build_scratch(table: str, columns: list[dict], rows: list[dict], id_floor: int) -> tuple[bytes, bytes]:
    """(abf, metadata) of a model holding only ``table``, IDs from ``id_floor``."""
    from pbix_mcp.builder import PBIXBuilder
    from pbix_mcp.formats.abf_rebuild import read_metadata_sqlite
    from pbix_mcp.formats.datamodel_roundtrip import decompress_datamodel

    builder = PBIXBuilder("scratch")
    builder._id_floor = id_floor
    builder.add_table(table, columns, rows=rows)
    pbix = builder.build()
    abf = decompress_datamodel(zipfile.ZipFile(io.BytesIO(pbix)).read("DataModel"))
    return abf, read_metadata_sqlite(abf)


def _defaults(conn: sqlite3.Connection, table: str) -> dict[str, Any]:
    """Per-column values for target-only columns: the most common existing value."""
    out = {}
    for _, name, _type, notnull, default, _pk in conn.execute(f"PRAGMA table_info([{table}])"):
        row = conn.execute(f"SELECT [{name}], COUNT(*) n FROM [{table}] GROUP BY 1 ORDER BY n DESC LIMIT 1").fetchone()
        out[name] = row[0] if row else (0 if notnull else default)
    return out


def _copy_rows(src: sqlite3.Connection, dst: sqlite3.Connection, select, edit=None) -> int:
    """Insert ``select(table, row)`` rows of ``src`` into ``dst``; returns the largest ID copied."""
    top = 0
    for (table,) in src.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        if table in _SKIP_TABLES:
            continue
        src_cols = [c[1] for c in src.execute(f"PRAGMA table_info([{table}])")]
        if "ID" not in src_cols:
            continue
        rows = [dict(r) for r in src.execute(f"SELECT * FROM [{table}]").fetchall() if select(table, dict(r))]
        if not rows:
            continue
        dst_cols = [c[1] for c in dst.execute(f"PRAGMA table_info([{table}])")]
        if not dst_cols:
            raise IncrementalError(f"The target model has no [{table}] table; cannot add this object.")
        defaults = _defaults(dst, table)
        for r in rows:
            if edit:
                r = edit(table, r)
            values = [r[c] if c in r else defaults.get(c) for c in dst_cols]
            dst.execute(f"INSERT INTO [{table}] ({', '.join(f'[{c}]' for c in dst_cols)}) "
                        f"VALUES ({', '.join('?' * len(dst_cols))})", values)
            top = max(top, r["ID"])
    return top


def _finish(dst: sqlite3.Connection, target_abf: bytes, max_new: int, files: list[tuple[str, bytes]]) -> bytes:
    from pbix_mcp.formats.abf_append import append_files_to_abf
    from pbix_mcp.formats.abf_splice import splice_metadata_in_abf

    current = int(dst.execute("SELECT Value FROM DBPROPERTIES WHERE Name = 'MAXID'").fetchone()[0])
    dst.execute("UPDATE DBPROPERTIES SET Value = ? WHERE Name = 'MAXID'", (str(max(current, max_new)),))
    dst.commit()
    new_meta = _read_db(dst.execute("PRAGMA database_list").fetchone()[2])
    return append_files_to_abf(splice_metadata_in_abf(target_abf, new_meta), files)


def transplant(target_meta: bytes, target_abf: bytes, scratch_meta: bytes, scratch_abf: bytes, id_floor: int,
               edit_scratch=None) -> bytes:
    """Return the target ABF with every scratch object ID >= ``id_floor`` added.

    ``edit_scratch(conn)`` may adjust the scratch metadata first (e.g. flip
    the table to a calculated table).
    """
    from pbix_mcp.formats.abf_rebuild import list_abf_files, read_abf_file


    with _metadata(scratch_meta) as src, _metadata(target_meta) as dst:
        if edit_scratch:
            edit_scratch(src)
            src.commit()

        def select(table, row):
            if row["ID"] < id_floor:
                return False
            return table != "Annotation" or row["ObjectID"] >= id_floor  # not the scratch Model's own

        max_new = _copy_rows(src, dst, select)
        skip = ("metadata.sqlitedb", "CryptKey.bin", ".db.xml")
        files = [(f["Path"], read_abf_file(scratch_abf, f)) for f in list_abf_files(scratch_abf)
                 if not f["Path"].endswith(skip) and _path_id(f["Path"]) >= id_floor]
        return _finish(dst, target_abf, max_new, files)


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def add_calculated_table(alias: str, name: str, expression: str) -> dict:
    """Add calculated table ``name`` = ``expression`` in place."""
    from pbix_mcp.dax.calc_tables import calc_table_unsupported_reason, evaluate_calc_table_expression

    name, expression = name.strip(), expression.strip()
    if not name or not expression:
        raise IncrementalError("A calculated table needs a name and a DAX expression.")
    why = calc_table_unsupported_reason(expression)
    if why:
        raise IncrementalError(f"This expression can't be computed here: {why}")
    model = Model(alias)
    names = model.table_names()
    if name.lower() in (t.lower() for t in names):
        raise IncrementalError(f"A table named '{name}' already exists.")
    rels = model.relationships()
    needed = referenced_tables(expression, names, rels)
    tables = {t: model.read_table(t) for t in sorted(needed)}
    rel_subset = [r for r in rels if r["FromTable"] in needed and r["ToTable"] in needed]
    result, err = evaluate_calc_table_expression(expression, tables, model.measures(), rel_subset)
    if err:
        raise IncrementalError(f"The expression could not be evaluated: {err}")
    cols = [str(c) for c in result["columns"]]
    rows = [dict(zip(cols, r)) if not isinstance(r, dict) else r for r in result["rows"]]
    col_specs = [{"name": c, "data_type": _infer_type([r.get(c) for r in rows])} for c in cols]
    rows = [{c: _storage(r.get(c)) for c in cols} for r in rows]

    floor = model.max_id() + _ID_GAP
    scratch_abf, scratch_meta = build_scratch(name, col_specs, rows, floor)

    def flip(conn):
        from pbix_mcp.server import flip_to_calculated_table

        flip_to_calculated_table(conn, {"table": name, "expression": expression})

    new_abf = transplant(model.meta, model.abf, scratch_meta, scratch_abf, floor, edit_scratch=flip)
    raw_rows = [[r.get(c) if isinstance(r, dict) else r[i] for i, c in enumerate(cols)]
                for r in (dict(zip(cols, x)) if not isinstance(x, dict) else x for x in result["rows"])]

    def patch(ctx):
        from pbix_mcp.dax.engine import mark_declared_types

        ctx["tables"][name] = {"columns": list(cols), "rows": raw_rows}
        mark_declared_types(ctx["tables"], {name: {c["name"]: c["data_type"] for c in col_specs}})
        if isinstance(ctx.get("model_columns"), dict):
            ctx["model_columns"][name] = set(cols)

    size = model.write(new_abf, patch)
    return {"message": f"Calculated table '{name}' added: {len(rows):,} rows, columns "
                       f"{', '.join(c['name'] + ' (' + c['data_type'] + ')' for c in col_specs)}.",
            "rows": len(rows), "columns": col_specs, "read_tables": sorted(needed), "datamodel_bytes": size}


def _canon_key(v: Any) -> Any:
    """Join key as Power BI compares it: across types, an integral number equals its digits.

    Verified against every relationship index Desktop stored in a 20-relationship
    Report Server model, including Float64 -> String and String -> Int64 keys.
    """
    if v is None:
        return None
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, (int, float)):
        return str(int(v)) if float(v).is_integer() else repr(float(v))
    if isinstance(v, str):
        t = v.strip()
        try:
            f = float(t)
        except ValueError:
            return t
        return str(int(f)) if f.is_integer() else repr(f)
    return v.replace(tzinfo=None) if getattr(v, "tzinfo", None) else v


def relationship_index(model: Model, from_table: str, from_column: str, to_table: str, to_column: str) -> dict:
    """The R$ INDEX Desktop stores for many-side ``from`` -> one-side ``to``.

    One entry per data ID of the from-column's dictionary (3 reserved IDs
    first): the 1-based storage row of the matching to-row, 0 when none.
    """
    from pbix_mcp.formats.vertipaq_decoder import _reconstruct_value, read_table_from_abf

    fk = read_table_from_abf(model.abf, from_table, model.meta, include_calculated=True, with_storage=True)
    pk = read_table_from_abf(model.abf, to_table, model.meta, include_calculated=True, with_storage=False)
    if from_column not in fk["columns"] or to_column not in pk["columns"]:
        raise IncrementalError("Column not found in stored data (a calculated column not yet computed?).")
    fcol = (fk.get("storage") or {}).get("columns", {}).get(from_column)
    if not fcol:
        raise IncrementalError(f"{from_table}[{from_column}] has no readable storage layout.")
    if fcol.get("enc") != "hash":
        raise IncrementalError(f"{from_table}[{from_column}] is value-encoded; relationships from value-encoded "
                               "columns can't be added in place yet. Add this one in Power BI Desktop.")
    ti = pk["columns"].index(to_column)
    pos: dict = {}
    for i, row in enumerate(pk["rows"]):
        k = _canon_key(row[ti])
        if k is None:
            continue
        if k in pos:
            raise IncrementalError(f"{to_table}[{to_column}] has duplicate values (e.g. {row[ti]!r}); the "
                                   "'one' side of a relationship must be unique.")
        pos[k] = i
    dtype = fcol.get("dtype")
    keys = [_reconstruct_value(v, dtype, False) if dtype else v for v in fcol["dict"]]
    index = [0, 0, 0] + [pos[_canon_key(k)] + 1 if _canon_key(k) in pos else 0 for k in keys]
    fi = fk["columns"].index(from_column)
    has_blank = any(r[fi] is None for r in fk["rows"])
    unmatched = sum(1 for v in index[3:] if v == 0)
    return {"index": index, "unmatched": unmatched, "has_blank": has_blank, "keys": keys,
            "to_values": [r[ti] for r in pk["rows"]]}


def _model_type(conn: sqlite3.Connection, table: str, column: str) -> str:
    amo = {2: "String", 6: "Int64", 8: "Double", 9: "DateTime", 10: "Decimal", 11: "Boolean"}
    r = conn.execute("SELECT c.ExplicitDataType, c.InferredDataType FROM [Column] c JOIN [Table] t ON t.ID = c.TableID "
                     "WHERE t.Name = ? AND COALESCE(c.ExplicitName, c.InferredName) = ?", (table, column)).fetchone()
    code = r[0] if r and r[0] in amo else (r[1] if r else 2)
    return amo.get(code, "String")


def _ids(conn: sqlite3.Connection, table: str, column: str) -> tuple[int, int]:
    r = conn.execute("SELECT t.ID, c.ID FROM [Column] c JOIN [Table] t ON t.ID = c.TableID WHERE t.ModelID = 1 AND "
                     "t.Name = ? AND COALESCE(c.ExplicitName, c.InferredName) = ?", (table, column)).fetchone()
    if not r:
        raise IncrementalError(f"Column {table}[{column}] not found.")
    return r[0], r[1]


def _active_path(rels: list[dict], a: str, b: str) -> bool:
    graph: dict[str, set[str]] = {}
    for r in rels:
        if r.get("IsActive"):
            graph.setdefault(r["FromTable"], set()).add(r["ToTable"])
            graph.setdefault(r["ToTable"], set()).add(r["FromTable"])
    seen, queue = {a}, [a]
    while queue:
        node = queue.pop()
        for nxt in graph.get(node, ()):
            if nxt == b:
                return True
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return False


def add_relationship(alias: str, from_table: str, from_column: str, to_table: str, to_column: str,
                     both_directions: bool = False, active: bool | None = None) -> dict:
    """Add many-to-one ``from_table[from_column]`` -> ``to_table[to_column]`` in place."""
    from pbix_mcp.builder import PBIXBuilder
    from pbix_mcp.formats.abf_rebuild import list_abf_files, read_abf_file, read_metadata_sqlite
    from pbix_mcp.formats.datamodel_roundtrip import decompress_datamodel
    from pbix_mcp.formats.vertipaq_encoder import _align_bit_width, encode_nosplit_idf, encode_nosplit_idfmeta

    model = Model(alias)
    rels = model.relationships()
    for r in rels:
        if {(r["FromTable"], r["FromColumn"]), (r["ToTable"], r["ToColumn"])} == \
                {(from_table, from_column), (to_table, to_column)}:
            raise IncrementalError("These two columns are already related.")
    notes = []
    if active is None:
        active = not _active_path(rels, from_table, to_table)
        if not active:
            notes.append("Created INACTIVE: an active path already connects these tables (use USERELATIONSHIP).")
    ri = relationship_index(model, from_table, from_column, to_table, to_column)
    with _metadata(model.meta) as tconn:
        from_tid, from_cid = _ids(tconn, from_table, from_column)
        to_tid, to_cid = _ids(tconn, to_table, to_column)
        from_type, to_type = _model_type(tconn, from_table, from_column), _model_type(tconn, to_table, to_column)

    floor = model.max_id() + _ID_GAP
    b = PBIXBuilder("scratch")
    b._id_floor = floor
    b.add_table(from_table, [{"name": from_column, "data_type": from_type}],
                rows=[{from_column: _storage(k)} for k in ri["keys"][:1000]])
    b.add_table(to_table, [{"name": to_column, "data_type": to_type}],
                rows=[{to_column: _storage(v)} for v in ri["to_values"][:1000]])
    b.add_relationship(from_table, from_column, to_table, to_column, is_active=bool(active),
                       cross_filter_behavior=2 if both_directions else 1)
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        scratch_abf = decompress_datamodel(zipfile.ZipFile(io.BytesIO(b.build())).read("DataModel"))
    scratch_meta = read_metadata_sqlite(scratch_abf)

    index = ri["index"]
    flags = 1 if (ri["unmatched"] or ri["has_blank"]) else 0
    bw = _align_bit_width(max(1, (max(index) if index else 0).bit_length()))
    idf = encode_nosplit_idf(index, bw, [len(index)])
    idfmeta = encode_nosplit_idfmeta([len(index)], bw, is_relationship=True)

    with _metadata(scratch_meta) as src, _metadata(model.meta) as dst:
        rel = dict(src.execute("SELECT * FROM Relationship").fetchone())
        rs = dict(src.execute("SELECT * FROM RelationshipStorage WHERE ID = ?", (rel["RelationshipStorageID"],)).fetchone())
        ris = dict(src.execute("SELECT * FROM RelationshipIndexStorage WHERE ID = ?",
                               (rs["RelationshipIndexStorageID"],)).fetchone())
        r_table = ris["SystemTableID"]
        stub_from = src.execute("SELECT ID FROM [Table] WHERE Name = ?", (from_table,)).fetchone()[0]
        stub_to = src.execute("SELECT ID FROM [Table] WHERE Name = ?", (to_table,)).fetchone()[0]
        own = {rel["ID"], rs["ID"], ris["ID"]}
        # The R$ table and everything under it are allocated last, contiguously.
        for name in [r[0] for r in src.execute("SELECT Name FROM [Table] WHERE ID >= ?", (r_table,))]:
            if not name.startswith("R$"):
                raise IncrementalError(f"Unexpected object after the R$ table in the scratch model: {name}")
        src.execute("UPDATE RelationshipIndexStorage SET RecordCount = ?, Flags = ? WHERE ID = ?",
                    (len(index), flags, ris["ID"]))
        src.execute("UPDATE SegmentMapStorage SET RecordCount = ?, RecordsPerSegment = ? WHERE PartitionStorageID IN "
                    "(SELECT ps.ID FROM PartitionStorage ps JOIN Partition p ON p.ID = ps.PartitionID "
                    "WHERE p.TableID = ?)", (len(index), len(index), r_table))
        src.commit()
        swaps = [(f"({stub_from})", f"({from_tid})"), (f"$({stub_to})", f"$({to_tid})")]

        def text(v):
            if isinstance(v, str):
                for a, z in swaps:
                    v = v.replace(a, z)
            return v

        def select(table, row):
            if table == "Annotation":
                return False
            return row["ID"] in own or row["ID"] >= r_table

        def edit(table, row):
            row = {k: text(v) for k, v in row.items()}
            if table == "Relationship":
                row.update(FromTableID=from_tid, FromColumnID=from_cid, ToTableID=to_tid, ToColumnID=to_cid)
            return row

        max_new = _copy_rows(src, dst, select, edit)
        files = []
        for f in list_abf_files(scratch_abf):
            if not f["Path"].startswith("R$"):
                continue
            data = idf if f["Path"].endswith(".idf") else idfmeta if f["Path"].endswith(".idfmeta") \
                else read_abf_file(scratch_abf, f)
            files.append((text(f["Path"]), data))
        new_abf = _finish(dst, model.abf, max_new, files)

    def patch(ctx):
        ctx.setdefault("relationships", []).append({
            "FromTable": from_table, "FromColumn": from_column, "ToTable": to_table, "ToColumn": to_column,
            "IsActive": 1 if active else 0, "CrossFilteringBehavior": 2 if both_directions else 1,
            "FromCardinality": 2, "ToCardinality": 1, "JoinOnDateBehavior": 1})

    size = model.write(new_abf, patch)
    direction = "both directions" if both_directions else "single direction"
    msg = (f"Relationship {from_table}[{from_column}] -> {to_table}[{to_column}] added (many-to-one, {direction}, "
           f"{'active' if active else 'inactive'}). {len(index) - 3:,} distinct keys, {ri['unmatched']:,} without a "
           f"match in {to_table}.")
    return {"message": msg + (" " + " ".join(notes) if notes else ""), "active": bool(active),
            "unmatched": ri["unmatched"], "datamodel_bytes": size}


def _table_storage(conn: sqlite3.Connection, table: str) -> dict:
    """IDs and paths of a table's single partition storage (what a new column must join)."""
    rows = conn.execute(
        """SELECT t.ID tid, ts.ID tsid, ts.Name tsname, tf.ID tfid, tf.Path tfpath, p.ID pid, ps.ID psid,
                  sms.ID smsid, sms.RecordCount n, sms.SegmentCount segs, pf.ID pfid, pf.Path pfpath
           FROM [Table] t JOIN TableStorage ts ON ts.ID = t.TableStorageID
           JOIN StorageFolder tf ON tf.ID = ts.StorageFolderID
           JOIN Partition p ON p.TableID = t.ID JOIN PartitionStorage ps ON ps.ID = p.PartitionStorageID
           JOIN SegmentMapStorage sms ON sms.ID = ps.SegmentMapStorageID
           JOIN StorageFolder pf ON pf.ID = ps.StorageFolderID
           WHERE t.Name = ? AND t.ModelID = 1""", (table,)).fetchall()
    if not rows:
        raise IncrementalError(f"Table '{table}' has no stored data (DirectQuery or not loaded).")
    if len(rows) > 1:
        raise IncrementalError(f"Table '{table}' has {len(rows)} partitions; add this column in Power BI Desktop.")
    return dict(rows[0])


def add_calculated_column(alias: str, table: str, name: str, expression: str) -> dict:
    """Add calculated column ``table[name]`` = ``expression`` in place."""
    from pbix_mcp.dax.calc_tables import calc_column_unsupported_reason, evaluate_row_context_column
    from pbix_mcp.formats.abf_rebuild import list_abf_files, read_abf_file

    name, expression = name.strip(), expression.strip()
    if not name or not expression:
        raise IncrementalError("A calculated column needs a name and a DAX expression.")
    model = Model(alias)
    with _metadata(model.meta) as conn:
        tgt = _table_storage(conn, table)
        existing = [r[0] for r in conn.execute(
            "SELECT COALESCE(ExplicitName, InferredName) FROM [Column] WHERE TableID = ?", (tgt["tid"],))]
    if name.lower() in (c.lower() for c in existing if c):
        raise IncrementalError(f"'{table}' already has a column named [{name}].")
    if tgt["segs"] != 1:
        raise IncrementalError(f"'{table}' has {tgt['n']:,} rows in {tgt['segs']} segments; calculated columns on "
                               "tables over 1,048,576 rows can't be added in place yet. Add it in Power BI Desktop.")
    rels = model.relationships()
    data = model.read_table(table)
    if len(data["rows"]) != tgt["n"]:
        raise IncrementalError("The table's stored row count does not match its data; refusing to add a column.")
    known = model.table_names()
    why = calc_column_unsupported_reason(expression, table, data["columns"], model.columns_by_table(), rels)
    if why:
        raise IncrementalError(f"This expression can't be computed here: {why}")
    others = referenced_tables(expression, known, rels) - {table}
    all_tables = {table: data, **{t: model.read_table(t) for t in sorted(others)}}
    values, err = evaluate_row_context_column(data["columns"], [list(r) for r in data["rows"]], expression, table,
                                              all_tables, rels)
    if err:
        raise IncrementalError(f"The expression could not be evaluated: {err}")
    col_type = _infer_type(values)
    amo = {"String": 2, "Int64": 6, "Double": 8, "DateTime": 9, "Boolean": 11}[col_type]

    floor = model.max_id() + _ID_GAP
    scratch_abf, scratch_meta = build_scratch(table, [{"name": name, "data_type": col_type}],
                                              [{name: _storage(v)} for v in values], floor)

    with _metadata(scratch_meta) as src, _metadata(model.meta) as dst:
        stub = _table_storage(src, table)
        col = dict(src.execute("SELECT * FROM [Column] WHERE TableID = ? AND ExplicitName = ?",
                               (stub["tid"], name)).fetchone())
        rn = dict(src.execute("SELECT * FROM [Column] WHERE TableID = ? AND Type = 3", (stub["tid"],)).fetchone())
        src.execute("UPDATE [Column] SET Type = 2, Expression = ?, SourceColumn = NULL, ExplicitDataType = 1, "
                    "InferredDataType = ? WHERE ID = ?", (expression, amo, col["ID"]))
        src.commit()
        # Objects of the stand-in table itself and of its RowNumber column stay behind.
        rn_cs = src.execute("SELECT ID, DictionaryStorageID FROM ColumnStorage WHERE ColumnID = ?",
                            (rn["ID"],)).fetchone()
        rn_cps = [r[0] for r in src.execute("SELECT ID FROM ColumnPartitionStorage WHERE ColumnStorageID = ?",
                                            (rn_cs[0],))]
        rn_ss = [r[0] for r in src.execute(
            f"SELECT ID FROM SegmentStorage WHERE ColumnPartitionStorageID IN ({','.join(map(str, rn_cps))})")]
        rn_ah = src.execute("SELECT ID, AttributeHierarchyStorageID FROM AttributeHierarchy WHERE ColumnID = ?",
                            (rn["ID"],)).fetchone()
        rn_files = [r[0] for r in src.execute("SELECT ID FROM StorageFile WHERE FileName LIKE ?",
                                              (f"%({rn['ID']})%",))]
        leave = {stub[k] for k in ("tid", "tsid", "tfid", "pid", "psid", "smsid", "pfid")}
        leave |= {rn["ID"], rn_cs[0], rn_cs[1], *rn_cps, *rn_ss, *rn_files}
        if rn_ah:
            leave |= {rn_ah[0], rn_ah[1]}
        remap = {stub[k]: tgt[k] for k in ("tid", "tsid", "tfid", "pid", "psid", "smsid", "pfid")}
        texts = [(stub["pfpath"], tgt["pfpath"]), (stub["tfpath"], tgt["tfpath"]), (stub["tsname"], tgt["tsname"])]

        def text(v):
            if isinstance(v, str):
                for a, z in texts:
                    v = v.replace(a, z)
            return v

        def select(t, row):
            if row["ID"] < floor or row["ID"] in leave:
                return False
            return t != "Annotation" or row["ObjectID"] == col["ID"]

        # the new column goes after the table's last one: the scratch model's position would repeat one
        next_pos = dst.execute(
            "SELECT COALESCE(MAX(cs.StoragePosition), -1) + 1 FROM [Column] c "
            "JOIN ColumnStorage cs ON cs.ID = c.ColumnStorageID WHERE c.TableID = ?", (tgt["tid"],)).fetchone()[0]

        def edit(t, row):
            out = {}
            for k, v in row.items():
                if k != "ID" and isinstance(v, int) and v in remap:
                    v = remap[v]
                out[k] = text(v)
            if t == "ColumnStorage" and row.get("ColumnID") == col["ID"]:
                out["StoragePosition"] = next_pos
            return out

        max_new = _copy_rows(src, dst, select, edit)
        files = [(text(f["Path"]), read_abf_file(scratch_abf, f)) for f in list_abf_files(scratch_abf)
                 if f"({col['ID']})" in f["Path"]]
        new_abf = _finish(dst, model.abf, max_new, files)

    def patch(ctx):
        t = ctx["tables"][table]
        if len(t["rows"]) != len(values):
            raise ValueError("row count changed")
        t["columns"] = list(t["columns"]) + [name]
        t["rows"] = [list(r) + [v] for r, v in zip(t["rows"], values)]
        if isinstance(t.get("declared_types"), dict):
            t["declared_types"][name] = col_type
        if isinstance(ctx.get("model_columns"), dict):
            ctx["model_columns"].setdefault(table, set()).add(name)

    size = model.write(new_abf, patch)
    return {"message": f"Calculated column {table}[{name}] added ({col_type}, {len(values):,} rows).",
            "type": col_type, "rows": len(values), "read_tables": sorted({table, *others}), "datamodel_bytes": size}


def _path_id(path: str) -> int:
    """The first ``(id)`` in a storage file path, or -1."""
    m = re.search(r"\((\d+)\)", path)
    return int(m.group(1)) if m else -1


def _storage(v: Any) -> Any:
    import datetime as dt

    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    return v


def add_calculated_table_tool(alias: str, name: str, expression: str) -> str:
    """JSON-returning wrapper for tools and the Studio."""
    from pbix_mcp.models.responses import ToolResponse

    try:
        result = add_calculated_table(alias, name, expression)
        return ToolResponse.ok(result.pop("message"), data=result).to_text()
    except IncrementalError as exc:
        return ToolResponse.error(str(exc), "INCREMENTAL_REFUSED").to_text()


__all__ = ["add_calculated_table", "add_calculated_table_tool", "IncrementalError", "referenced_tables",
           "transplant", "build_scratch", "Model"]
_ = json  # kept for callers formatting results
