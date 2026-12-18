"""Remove unused columns at the source: from the Power Query step and from the model, in one edit.

A column the report never uses still costs refresh time, network transfer
and memory. Dropping it in Power Query (``Table.RemoveColumns`` as the last
step, which a native SQL query with ``EnableFolding=true`` folds into the SQL)
stops it being loaded. The model must drop it at the same time: a model column
that the query no longer returns fails the next refresh with "The column does
not exist in the rowset". Files saved by current Power BI Desktop (enhanced
metadata) keep each query only in its table's partition, so both live in the
DataModel.

Removing a column from the model is done the way Analysis Services does it,
without reprocessing: delete the column's metadata (storage, dictionary,
segments, attribute hierarchy and its ``H$`` system table, annotations) and its
storage files; every other column's bytes are untouched. Before anything is
written, every remaining metadata row is checked for a reference to a deleted
object, and the edit is refused if one is found.

Only columns the audit (``model_audit``) finds unused are removed.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any

STEP_NAME = "Removed Unused Columns"

# (child table, column naming its owner): a row is deleted with the object it names.
_OWNED_BY = (
    ("Column", "TableID"), ("ColumnStorage", "ColumnID"), ("DictionaryStorage", "ColumnStorageID"),
    ("ColumnPartitionStorage", "ColumnStorageID"), ("SegmentStorage", "ColumnPartitionStorageID"),
    ("DeltaTableColumnStorage", "ColumnStorageID"), ("AttributeHierarchy", "ColumnID"),
    ("AttributeHierarchyStorage", "AttributeHierarchyID"), ("TableStorage", "TableID"), ("Partition", "TableID"),
    ("PartitionStorage", "PartitionID"), ("SegmentMapStorage", "PartitionStorageID"),
    ("StorageFolder", "OwnerID"), ("StorageFile", "OwnerID"), ("PerspectiveColumn", "ColumnID"),
    ("Annotation", "ObjectID"), ("ExtendedProperty", "ObjectID"), ("ObjectTranslation", "ObjectID"),
    ("ChangedProperty", "ObjectID"), ("ExcludedArtifact", "ObjectID"), ("DetailRowsDefinition", "ObjectID"),
    ("FormatStringDefinition", "ObjectID"),
)
# (table, column pointing at an object the row owns): an attribute hierarchy's H$ table.
_OWNS = (("AttributeHierarchyStorage", "SystemTableID"),)
# Integer columns that hold an object's own value, not a reference.
# Checked against every *ID column of a Desktop 2026.01 model: these five are values, the rest references.
_NOT_REFS = {"ID", "Statistics_MinDataID", "Statistics_MaxDataID", "Statistics_OriginalMinSegmentDataID",
             "MemberID", "DatamartObjectID", "TableObjectID"}


class RemovalError(ValueError):
    """The columns cannot be removed in place; the message says why."""


# ---------------------------------------------------------------------------
# Power Query: a final Table.RemoveColumns step
# ---------------------------------------------------------------------------

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")


def _scan(m: str) -> tuple[int, int, int] | None:
    """(end of 'let', start of its matching top-level 'in', end of the last code before it), or None.

    None when the expression is not a single top-level ``let ... in ...``.
    Strings, quoted identifiers (#"..."), and comments are skipped.
    """
    i, n = 0, len(m)
    depth = 0          # brackets
    lets = 0           # open let blocks
    let_end = -1
    last_code = 0
    while i < n:
        ch = m[i]
        if m.startswith("//", i):
            j = m.find("\n", i)
            i = n if j < 0 else j
            continue
        if m.startswith("/*", i):
            j = m.find("*/", i + 2)
            if j < 0:
                return None
            i = j + 2
            continue
        if ch == '"' or m.startswith('#"', i):
            j = i + (2 if ch == "#" else 1)
            while True:
                k = m.find('"', j)
                if k < 0:
                    return None
                if m.startswith('""', k):
                    j = k + 2
                    continue
                break
            i = k + 1
            last_code = i
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch.isalpha() or ch == "_":
            w = _WORD.match(m, i)
            assert w is not None
            word = w.group(0)
            if word == "let" and depth == 0:
                if let_end < 0:
                    if m[:i].strip():
                        return None           # something before the outer let
                    let_end = w.end()
                lets += 1
            elif word == "in" and depth == 0 and lets:
                lets -= 1
                if lets == 0:
                    return let_end, i, last_code
            i = w.end()
            last_code = i
            continue
        if not ch.isspace():
            last_code = i + 1
        i += 1
    return None


def _m_string(s: str) -> str:
    return '"' + s.replace('"', '""') + '"'


def add_remove_step(m: str, columns: list[str]) -> str:
    """``m`` with a last step that removes ``columns`` (source column names)."""
    step = STEP_NAME
    k = 2
    while f'#"{step}"' in m:
        step, k = f"{STEP_NAME} {k}", k + 1
    ref = f'#"{step}"'
    cols = "{" + ", ".join(_m_string(c) for c in columns) + "}"
    found = _scan(m)
    if found is None:
        body = m.strip()
        out = f"let\n    {ref} = Table.RemoveColumns(\n{body}\n    , {cols})\nin\n    {ref}"
    else:
        _let_end, in_at, code_end = found
        result = m[in_at + 2:].strip()
        arg = result if not re.search(r"//|/\*", result) else f"\n{result}\n   "
        out = (m[:code_end] + f",\n    {ref} = Table.RemoveColumns({arg}, {cols})" + m[code_end:in_at]
               + f"in\n    {ref}")
    if _scan(out) is None:
        raise RemovalError("The query could not be extended safely; remove these columns in Power Query.")
    return out


def folding_note(m: str) -> str:
    flat = re.sub(r"\s+", "", m)
    if "Value.NativeQuery(" in flat and "EnableFolding=true" in flat:
        return "native SQL with folding on: the removal folds into the SQL if the steps before it fold"
    if "Value.NativeQuery(" in flat:
        return "native SQL without EnableFolding: Power Query drops the columns after the database sends them"
    if re.search(r"(PostgreSQL|Sql|Oracle|Odbc)\.Database\(", flat):
        return "database navigation: the removal usually folds into the generated SQL"
    return "Power Query drops the columns after reading the source"


# ---------------------------------------------------------------------------
# The model: what a column owns
# ---------------------------------------------------------------------------

@dataclass
class Plan:
    columns: list[dict]                       # {id, table, name, source, kind, bytes}
    tables: dict[str, dict] = field(default_factory=dict)   # table -> {columns, partitions: {id: new M}, note}
    delete: dict[str, set[int]] = field(default_factory=dict)  # metadata table -> IDs
    files: set[str] = field(default_factory=set)
    bytes: int = 0
    refused: list[str] = field(default_factory=list)
    updates: list[tuple[str, tuple]] = field(default_factory=list)   # by-name references to drop


def _tables(conn: sqlite3.Connection) -> dict[str, list[str]]:
    return {t: [c[1] for c in conn.execute(f"PRAGMA table_info([{t}])")]
            for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _closure(conn: sqlite3.Connection, schema: dict[str, list[str]], start: dict[str, set[int]]) -> dict[str, set[int]]:
    """Every row owned, directly or not, by the ``start`` rows."""
    delete = {t: set(ids) for t, ids in start.items()}
    frontier = set().union(*start.values()) if start else set()
    while frontier:
        found: set[int] = set()
        ids = ",".join(map(str, frontier))
        for table, col in _OWNED_BY:
            if col in schema.get(table, []):
                for (rid,) in conn.execute(f"SELECT ID FROM [{table}] WHERE [{col}] IN ({ids})"):
                    if rid not in delete.setdefault(table, set()):
                        delete[table].add(rid)
                        found.add(rid)
        for table, col in _OWNS:
            if col in schema.get(table, []):
                for (oid,) in conn.execute(f"SELECT [{col}] FROM [{table}] WHERE ID IN ({ids}) AND [{col}] > 0"):
                    if oid not in delete.setdefault("Table", set()):
                        delete["Table"].add(oid)
                        found.add(oid)
        frontier = found
    return {t: ids for t, ids in delete.items() if ids}


def _dangling(conn: sqlite3.Connection, schema: dict[str, list[str]], delete: dict[str, set[int]],
              column_ids: set[int]) -> list[str]:
    """References that remaining rows would still hold to deleted objects."""
    gone = set().union(*delete.values())
    gone_sql = ",".join(map(str, gone))
    problems = []
    for table, cols in schema.items():
        if "ID" not in cols:
            continue
        keep = delete.get(table, set())
        not_deleted = f"ID NOT IN ({','.join(map(str, keep))})" if keep else "1"
        for col in cols:
            if col in _NOT_REFS or not col.endswith("ID"):
                continue
            n = conn.execute(f"SELECT COUNT(*) FROM [{table}] WHERE {not_deleted} AND [{col}] IN ({gone_sql})"
                             ).fetchone()[0]
            if n:
                problems.append(f"{table}.{col}")
    if "OrderByColumn" in schema.get("ColumnStorage", []):
        keep = delete.get("ColumnStorage", set())
        for (v,) in conn.execute("SELECT OrderByColumn FROM ColumnStorage WHERE OrderByColumn IS NOT NULL AND ID NOT IN "
                                 f"({','.join(map(str, keep)) or '0'})"):
            if any(f"({cid})" in v for cid in column_ids):
                problems.append("ColumnStorage.OrderByColumn")
    return problems


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _name_links(conn: sqlite3.Connection, delete: dict[str, set[int]],
                removed: set[tuple[str, str]]) -> tuple[list[tuple[str, tuple]], list[str]]:
    """Edits that drop by-name references to the removed columns, and references that would remain.

    Desktop names some objects in text, not by ID: ``__PBI_SemanticLinks`` on a column lists the
    group (bins) columns made from it, and the Q&A linguistic schema binds entities to columns. A
    dangling name there stops Desktop opening the file ("The model doesn't have a column named ...").
    Desktop drops both when it deletes a column; so does this. Any other annotation or extended
    property that still names a removed column is returned as a problem.
    """
    low = {(t.lower(), c.lower()) for t, c in removed}
    updates: list[tuple[str, tuple]] = []
    after: dict[tuple[str, int], str] = {}
    gone_ann = delete.get("Annotation", set())

    for aid, value in conn.execute("SELECT ID, Value FROM Annotation WHERE Name = '__PBI_SemanticLinks'"):
        if aid in gone_ann or not value:
            continue
        try:
            links = json.loads(value)
        except ValueError:
            continue                      # left to the check below
        if not isinstance(links, list):
            continue

        def target(link: Any) -> tuple[str, str]:
            t = link.get("LinkTarget") if isinstance(link, dict) else None
            t = t if isinstance(t, dict) else {}
            return str(t.get("TableName", "")).lower(), str(t.get("TableItemName", "")).lower()

        keep = [link for link in links if target(link) not in low]
        if len(keep) != len(links):
            if keep:
                updates.append(("UPDATE Annotation SET Value = ? WHERE ID = ?", (_compact(keep), aid)))
                after[("Annotation", aid)] = _compact(keep)
            else:
                updates.append(("DELETE FROM Annotation WHERE ID = ?", (aid,)))
                after[("Annotation", aid)] = ""

    problems: list[str] = []
    try:
        rows = conn.execute("SELECT ID, Content FROM LinguisticMetadata").fetchall()
    except sqlite3.Error:
        rows = []
    for lid, content in rows:
        if not content:
            continue
        try:
            doc = json.loads(content)
        except ValueError:
            if any(f'"{c}"' in content.lower() or f"'{c}'" in content.lower() for _t, c in low):
                problems.append("the Q&A linguistic schema (XML) names a removed column")
            continue
        ents = doc.get("Entities") if isinstance(doc, dict) else None
        if not isinstance(ents, dict):
            continue
        kept = {}
        for key, ent in ents.items():
            b = ((ent or {}).get("Definition") or {}).get("Binding") or {} if isinstance(ent, dict) else {}
            bound = (str(b.get("ConceptualEntity", "")).lower(), str(b.get("ConceptualProperty", "")).lower())
            if not (b.get("ConceptualProperty") and bound in low):
                kept[key] = ent
        if len(kept) != len(ents):
            doc["Entities"] = kept
            text = _compact(doc) if "\n" not in content else json.dumps(doc, ensure_ascii=False, indent=2)
            updates.append(("UPDATE LinguisticMetadata SET Content = ? WHERE ID = ?", (text, lid)))

    # The safety net: any annotation or extended property that would still name a removed column.
    for table in ("Annotation", "ExtendedProperty"):
        gone = delete.get(table, set())
        try:
            items = conn.execute(f"SELECT ID, Name, Value FROM [{table}]").fetchall()
        except sqlite3.Error:
            continue
        for rid, name, value in items:
            if rid in gone:
                continue
            value = after.get((table, rid), value) or ""
            if not isinstance(value, str):
                continue
            low_value = value.lower()
            for t, c in low:
                if f'"{c}"' in low_value and f'"{t}"' in low_value:
                    problems.append(f"{table} '{name}' still names a removed column")
                    break
    return updates, problems


def _files(conn: sqlite3.Connection, delete: dict[str, set[int]]) -> set[str]:
    ids = delete.get("StorageFile", set())
    if not ids:
        return set()
    return {f"{r[0]}\\{r[1]}" for r in conn.execute(
        "SELECT f.Path, s.FileName FROM StorageFile s JOIN StorageFolder f ON f.ID = s.StorageFolderID "
        f"WHERE s.ID IN ({','.join(map(str, ids))})")}


def plan(alias: str, columns: list[str] | None = None) -> tuple[Plan, Any]:
    """What removing ``columns`` ("Table[Column]"; default: every unused column) would change."""
    from pbix_mcp import model_audit
    from pbix_mcp.formats.abf_rebuild import list_abf_files
    from pbix_mcp.incremental import Model, _metadata

    audit = model_audit.audit(alias)
    unused = {(f["table"], f["column"]): f for f in audit["findings"]
              if f["rule"] in ("PERF_UNUSED_COLUMN", "PERF_UNUSED_HIDDEN_COLUMN")}
    refused: list[str] = []
    if columns:
        want = []
        lookup = {f"{t}[{c}]".lower(): (t, c) for t, c in unused}
        for spec in columns:
            key = spec.strip().replace("'", "").lower()
            if key in lookup:
                want.append(lookup[key])
            else:
                refused.append(f"{spec.strip()}: not an unused column (only columns nothing refers to are removed)")
    else:
        want = list(unused)
    model = Model(alias)
    sizes = {f["Path"]: int(f["Size"] or 0) for f in list_abf_files(model.abf)}
    result = Plan(columns=[], refused=refused)
    with _metadata(model.meta) as conn:
        schema = _tables(conn)
        rows = {}
        for t, c in want:
            r = conn.execute(
                "SELECT c.ID, c.Type, c.SourceColumn, t.ID tid, t.RefreshPolicyID rp FROM [Column] c "
                "JOIN [Table] t ON t.ID = c.TableID WHERE t.Name = ? AND COALESCE(c.ExplicitName, c.InferredName) = ?",
                (t, c)).fetchone()
            if r is None:
                refused.append(f"{t}[{c}]: not found")
            elif r["Type"] == 4:
                refused.append(f"{t}[{c}]: a calculated table's column; change the table's DAX instead")
            elif r["Type"] == 1 and not r["SourceColumn"]:
                refused.append(f"{t}[{c}]: has no source column")
            elif r["rp"]:
                refused.append(f"{t}[{c}]: the table has incremental refresh; remove the column in Desktop")
            else:
                rows[(t, c)] = dict(r)
        by_table: dict[str, list[tuple[str, dict]]] = {}
        for (t, c), r in rows.items():
            by_table.setdefault(t, []).append((c, r))
        for t, cols in sorted(by_table.items()):
            data_cols = [(c, r) for c, r in cols if r["Type"] == 1]
            parts = conn.execute("SELECT ID, Type, QueryDefinition FROM Partition WHERE TableID = ?",
                                 (cols[0][1]["tid"],)).fetchall()
            new_m: dict[int, str] = {}
            note = ""
            if data_cols:
                if not parts or any(p["Type"] != 4 or not (p["QueryDefinition"] or "").strip() for p in parts):
                    refused.extend(f"{t}[{c}]: the table's query is not a Power Query (M) partition"
                                   for c, _r in cols)
                    continue
                try:
                    for p in parts:
                        new_m[p["ID"]] = add_remove_step(p["QueryDefinition"],
                                                         [r["SourceColumn"] for _c, r in data_cols])
                except RemovalError as exc:
                    refused.extend(f"{t}[{c}]: {exc}" for c, _r in cols)
                    continue
                note = folding_note(parts[0]["QueryDefinition"])
            remaining = conn.execute("SELECT COUNT(*) FROM [Column] WHERE TableID = ? AND Type <> 3",
                                     (cols[0][1]["tid"],)).fetchone()[0]
            if remaining <= len(cols):
                refused.extend(f"{t}[{c}]: it would leave the table with no columns; remove the table instead"
                               for c, _r in cols)
                continue
            result.tables[t] = {"columns": [c for c, _r in cols], "partitions": new_m, "note": note,
                                "table_id": cols[0][1]["tid"]}
            for c, r in cols:
                result.columns.append({"id": r["ID"], "table": t, "name": c, "source": r["SourceColumn"],
                                       "kind": "data" if r["Type"] == 1 else "calculated",
                                       "bytes": unused[(t, c)].get("bytes", 0)})
        if result.columns:
            ids = {c["id"] for c in result.columns}
            result.delete = _closure(conn, schema, {"Column": ids})
            problems = _dangling(conn, schema, result.delete, ids)
            result.updates, by_name = _name_links(conn, result.delete,
                                                  {(c["table"], c["name"]) for c in result.columns})
            problems += by_name
            if problems:
                raise RemovalError("Other model objects still refer to these columns ("
                                   + ", ".join(sorted(set(problems))) + "); nothing was changed.")
            result.files = _files(conn, result.delete)
            unknown = [p for p in result.files if p not in sizes]
            if unknown:
                raise RemovalError(f"{len(unknown)} storage files are missing from the model; nothing was changed.")
            result.bytes = sum(sizes[p] for p in result.files)
            for c in result.columns:
                c["bytes"] = sum(sizes[p] for p in result.files if f"({c['id']})" in p)
    return result, model


def apply(alias: str, columns: list[str] | None = None, dry_run: bool = True) -> dict:
    """Remove the planned columns from the queries and the model; preview only unless ``dry_run`` is False."""
    from pbix_mcp.formats.abf_append import remove_files_from_abf
    from pbix_mcp.formats.abf_splice import splice_metadata_in_abf
    from pbix_mcp.incremental import _metadata, _read_db

    p, model = plan(alias, columns)
    out = {"applied": False, "columns": p.columns, "refused": p.refused, "bytes": p.bytes,
           "tables": {t: {"columns": v["columns"], "note": v["note"],
                          "query": next(iter(v["partitions"].values()), "")} for t, v in p.tables.items()}}
    if dry_run or not p.columns:
        return out
    with _metadata(model.meta) as conn:
        for table, ids in p.delete.items():
            conn.execute(f"DELETE FROM [{table}] WHERE ID IN ({','.join(map(str, ids))})")
        for sql, params in p.updates:
            conn.execute(sql, params)
        for t in p.tables.values():
            for pid, m in t["partitions"].items():
                conn.execute("UPDATE Partition SET QueryDefinition = ? WHERE ID = ?", (m, pid))
            # keep storage positions contiguous, in their order, as Analysis Services writes them
            rows = conn.execute("SELECT cs.ID FROM [Column] c JOIN ColumnStorage cs ON cs.ID = c.ColumnStorageID "
                                "WHERE c.TableID = ? ORDER BY cs.StoragePosition", (t["table_id"],)).fetchall()
            for pos, (csid,) in enumerate(rows):
                conn.execute("UPDATE ColumnStorage SET StoragePosition = ? WHERE ID = ?", (pos, csid))
        conn.commit()
        new_meta = _read_db(conn.execute("PRAGMA database_list").fetchone()[2])
    before = len(model.dm_bytes)
    new_abf = remove_files_from_abf(splice_metadata_in_abf(model.abf, new_meta), p.files)
    after = model.write(new_abf)
    out.update(applied=True, datamodel_bytes=[before, after])
    return out


_ = os  # kept for callers that build paths next to the model
