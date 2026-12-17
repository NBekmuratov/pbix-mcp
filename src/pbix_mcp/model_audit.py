"""Model audit and standard fixes, in the spirit of Tabular Editor's Best Practice Analyzer.

``audit`` reads an open report's model and layout and reports findings by
rule, the way BPA does: an ID, a category (Performance, Metadata, DAX,
Naming), a severity (1 info, 2 warning, 3 error) and the objects that break
it. Nothing is changed.

``apply_fixes`` applies the rules whose fix is a metadata property (summarize
by, hidden, format string, sort-by column) in ONE metadata edit, and only
previews unless asked to apply. Deleting objects is not one of them.

"Unused" is decided conservatively. A column counts as used when anything
names it: a measure, calculated column or table, calculation item, RLS
filter, relationship, sort-by, hierarchy level, the marked date table, or any
visual, filter or bookmark in the report (matched by name across tables, so a
name used in one table keeps the same name alive in the others). Unused means
"nothing refers to it", which is what deleting it safely needs.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from pbix_mcp.formats.vertipaq_decoder import decode_dictionary

SUMMARIZE_NONE = 2
SUMMARIZE_LABEL = {1: "default", 2: "none", 3: "sum", 5: "min", 6: "max", 7: "count", 8: "average", 9: "distinct count"}
AMO_TYPE = {1: "Automatic", 2: "String", 6: "Int64", 8: "Double", 9: "DateTime", 10: "Decimal", 11: "Boolean",
            17: "Binary", 19: "Unknown", 20: "Variant"}
NUMERIC = {"Int64", "Double", "Decimal"}

RULES: dict[str, dict] = {
    "PERF_UNUSED_COLUMN": {"category": "Performance", "severity": 2,
                           "name": "Column is not used anywhere",
                           "why": "Unused columns cost memory and refresh time; remove them in Power Query."},
    "PERF_UNUSED_HIDDEN_COLUMN": {"category": "Performance", "severity": 3,
                                  "name": "Hidden column is not used anywhere",
                                  "why": "Hidden and unreferenced: nothing can ever show or use it."},
    "PERF_UNUSED_TABLE": {"category": "Performance", "severity": 2, "name": "Table is not used anywhere",
                          "why": "No visual, measure, relationship or filter refers to this table."},
    "PERF_HIGH_CARDINALITY_TEXT": {"category": "Performance", "severity": 2,
                                   "name": "High-cardinality text column",
                                   "why": "Large dictionaries dominate model size; keep only if reported on."},
    "PERF_DATETIME_WITH_TIME": {"category": "Performance", "severity": 2, "name": "Date-time column holds times",
                                "why": "Split date and time (or drop the time): cardinality falls sharply."},
    "PERF_AUTO_DATE_TIME": {"category": "Performance", "severity": 2, "name": "Auto date/time tables present",
                            "why": "One hidden calendar per date column; turn off Auto date/time in Desktop."},
    "PERF_BIDIRECTIONAL": {"category": "Performance", "severity": 2, "name": "Bi-directional relationship",
                           "why": "Ambiguous filter paths and slower queries; prefer single direction."},
    "PERF_MANY_TO_MANY": {"category": "Performance", "severity": 1, "name": "Many-to-many relationship",
                          "why": "Usually a missing bridge table or a grain problem."},
    "PERF_INACTIVE_UNUSED_RELATIONSHIP": {"category": "Performance", "severity": 1,
                                          "name": "Inactive relationship never activated",
                                          "why": "No USERELATIONSHIP uses it: dead weight."},
    "META_KEY_SUMMARIZED": {"category": "Metadata", "severity": 3,
                            "name": "Key, ID, rate, date-part or flag column is summarized",
                            "why": "Keys, IDs, rates, years and flags are never summed: set summarize by to none.",
                            "fix": "SummarizeBy = none"},
    "META_FK_VISIBLE": {"category": "Metadata", "severity": 2, "name": "Foreign key column is visible",
                        "why": "Filter by the dimension, not the fact's key: hide many-side keys.",
                        "fix": "IsHidden = true"},
    "META_MONTH_SORT": {"category": "Metadata", "severity": 2, "name": "Month names sort alphabetically",
                        "why": "Sort the month name by the month number in the same table.",
                        "fix": "SortByColumn = month number"},
    "META_DATE_FORMAT": {"category": "Metadata", "severity": 1, "name": "Date column format differs from standard",
                         "why": "One date format across the model.", "fix": "FormatString = <date_format>"},
    "META_MEASURE_NO_FORMAT": {"category": "Metadata", "severity": 2, "name": "Measure has no format string",
                               "why": "Every numeric measure needs an explicit format."},
    "META_MEASURE_NO_DESCRIPTION": {"category": "Metadata", "severity": 1, "name": "Measure has no description",
                                    "why": "Descriptions document the KPI (Copilot truncates after 200 chars)."},
    "META_MEASURE_NO_FOLDER": {"category": "Metadata", "severity": 1, "name": "Measure has no display folder",
                               "why": "Tables with many measures need folders to stay navigable."},
    "DAX_DIVISION_OPERATOR": {"category": "DAX", "severity": 2, "name": "Division with / instead of DIVIDE",
                              "why": "DIVIDE handles a zero or blank denominator."},
    "DAX_FILTER_TABLE": {"category": "DAX", "severity": 2, "name": "FILTER over a whole table",
                         "why": "Filter columns, not tables: FILTER(ALL(T), ...) and FILTER(T, ...) scan every row."},
    "DAX_IFERROR": {"category": "DAX", "severity": 1, "name": "IFERROR / ISERROR",
                    "why": "Forces row-by-row evaluation; guard the cause instead."},
    "NAME_NOT_FRIENDLY": {"category": "Naming", "severity": 1, "name": "Visible name is not business-friendly",
                          "why": "Visible objects read as words (\"Loan Amount\"), not code (\"loan_amt\")."},
}
FIXABLE = ("META_KEY_SUMMARIZED", "META_FK_VISIBLE", "META_MONTH_SORT", "META_DATE_FORMAT")

# Keys, IDs, codes and date parts: "Branch ID", "branch_id", "BranchID", "Opened Year", "Month Number".
_KEYISH = re.compile(r"(^|[\s_\-])(id|key|code|no|nr|num|number)$"
                     r"|(^|[\s_\-])(year|month|quarter|week|day)([\s_]?(no|number|num|nr|of[\s_]?year|key))?$",
                     re.IGNORECASE)
_RATE = re.compile(r"(rate|ratio|pct|percent|percentage|share|%)$", re.IGNORECASE)
_KEY_SUFFIX = re.compile(r"[a-z0-9](ID|Id|Key|Code|No)$")  # camel case only: "Paid" or "Valid" are not keys
_MONTH_NAME = re.compile(r"^(month)(\s|_)?(name)?$|^month\s?name|name(\s|_)?of(\s|_)?month", re.IGNORECASE)
_MONTH_NUM = re.compile(r"^(month)(\s|_)?(no|number|num|nr|of\s?year|key|index)$|^month$", re.IGNORECASE)
_NOT_FRIENDLY = re.compile(r"_|^[a-z]+[A-Z]|^[a-z0-9]+$")
_FILTER_TABLE = re.compile(r"\bFILTER\s*\(\s*(?:ALL\s*\(\s*)?('(?:[^']|'')+'|[A-Za-z_][\w ]*?)\s*[,)]", re.IGNORECASE)
_IFERROR = re.compile(r"\b(IFERROR|ISERROR)\s*\(", re.IGNORECASE)
_USERELATIONSHIP = re.compile(r"\bUSERELATIONSHIP\s*\(([^)]*)\)", re.IGNORECASE)


def _strip(expr: str) -> str:
    """The expression with comments, string literals and quoted/bracketed names blanked."""
    from pbix_mcp.authoring import _strip_comments_and_strings

    masked, _strings, _errors = _strip_comments_and_strings(expr or "")
    masked = re.sub(r"\[(?:[^\]]|\]\])*\]", lambda m: " " * len(m.group(0)), masked)
    return re.sub(r"'(?:[^']|'')*'", lambda m: " " * len(m.group(0)), masked)


def _strip_strings_keep_names(expr: str) -> str:
    """Comments and string literals blanked, 'quoted' table names kept (for FILTER targets)."""
    from pbix_mcp.authoring import _strip_comments_and_strings

    masked, _s, _e = _strip_comments_and_strings(expr or "")
    return masked


def dax_refs(expr: str) -> tuple[set[tuple[str, str]], set[str], set[str]]:
    """Columns as (table, name), bare [names] and quoted 'tables' an expression refers to (lower-case)."""
    from pbix_mcp.authoring import _REF_RE, _strip_comments_and_strings, _unquote

    masked, _s, _e = _strip_comments_and_strings(expr or "")
    qualified: set[tuple[str, str]] = set()
    bare: set[str] = set()
    tables: set[str] = set()
    for m in _REF_RE.finditer(masked):
        if m.group("tbl"):
            tables.add(_unquote(m.group("tbl")).lower())
        elif m.group("qt") or m.group("ut"):
            t = _unquote(m.group("qt")) if m.group("qt") else m.group("ut")
            c = (m.group("c1") if m.group("qt") else m.group("c2")).replace("]]", "]")
            qualified.add((t.lower(), c.lower()))
            tables.add(t.lower())
        elif m.group("c3"):
            bare.add(m.group("c3").replace("]]", "]").lower())
    return qualified, bare, tables


def _layout_names(layout: Any) -> set[str]:
    """Every field name the report refers to, from all pages, visuals, filters and bookmarks."""
    names: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("Property", "Level", "Hierarchy") and isinstance(v, str):
                    names.add(v.lower())
                elif k.lower() == "expression" and isinstance(v, str) and "[" in v:
                    # report-level measures and visual calculations: DAX inside the layout
                    qualified, bare, _tables = dax_refs(v)
                    names.update(c for _t, c in qualified)
                    names.update(bare)
                elif k in ("queryRef", "Name", "nativeQueryRef", "metadata") and isinstance(v, str) and "." in v:
                    names.add(v.split(".", 1)[1].lower())
                    names.add(v.rsplit(".", 1)[1].lower())
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, str) and node[:1] in "{[" and len(node) > 2:
            try:
                walk(json.loads(node))  # config, filters, query, dataTransforms are JSON in strings
            except ValueError:
                pass

    walk(layout)
    return names


def _column_sizes(abf: bytes, column_ids: set[int]) -> dict[int, int]:
    """Bytes of storage per column: its dictionary, segments, hierarchy (H$) and index files."""
    from pbix_mcp.formats.abf_rebuild import list_abf_files

    sizes: dict[int, int] = {}
    for f in list_abf_files(abf):
        for token in re.findall(r"\((\d+)\)", f["Path"]):
            cid = int(token)
            if cid in column_ids:
                sizes[cid] = sizes.get(cid, 0) + int(f.get("Size") or 0)
                break
    return sizes


def _datetime_has_time(abf: bytes, files: list[dict], cid: int) -> bool | None:
    """Whether a hash-encoded date-time column's dictionary holds times (None: cannot tell)."""
    from pbix_mcp.formats.abf_rebuild import read_abf_file

    for f in files:
        if f"({cid})" in f["Path"] and f["Path"].endswith(".dictionary"):
            try:
                _kind, values = decode_dictionary(read_abf_file(abf, f))
            except Exception:  # noqa: BLE001 - a dictionary we cannot read says nothing
                return None
            return any(isinstance(v, (int, float)) and abs(v - round(v)) > 1e-9 for v in values)
    return None


def _model(info: dict):
    from pbix_mcp.formats.model_reader import ModelReader

    reader = ModelReader(info["path"], work_dir=info["work_dir"])
    reader._ensure_datamodel()
    return reader


def audit(alias: str, date_format: str = "") -> dict:
    """Findings for the open report ``alias``; see the module docstring."""
    from pbix_mcp import server as srv
    from pbix_mcp.formats.abf_rebuild import list_abf_files

    info = srv._ensure_open(alias)
    reader = _model(info)
    q = reader._query_metadata
    tables = {r["ID"]: r for r in q("SELECT ID, Name, IsHidden, CalculationGroupID FROM [Table]")}
    user_tables = {tid: t for tid, t in tables.items()
                   if not t["Name"].startswith(("H$", "R$", "U$", "LocalDateTable", "DateTableTemplate"))}
    cols = q("""SELECT c.ID, c.TableID, COALESCE(c.ExplicitName, c.InferredName) AS Name, c.Type, c.IsHidden,
                       COALESCE(NULLIF(c.ExplicitDataType, 1), c.InferredDataType) AS DT, c.SummarizeBy,
                       c.FormatString, c.SortByColumnID, c.Expression, s.Statistics_DistinctStates AS Distinct_
                FROM [Column] c LEFT JOIN ColumnStorage s ON s.ID = c.ColumnStorageID""")
    cols = [c for c in cols if c["TableID"] in user_tables and c["Type"] != 3 and c["Name"]]
    measures = q("SELECT ID, TableID, Name, Expression, FormatString, Description, DisplayFolder, IsHidden, DataType "
                 "FROM Measure")
    rels = q("SELECT ID, IsActive, CrossFilteringBehavior, FromColumnID, ToColumnID, FromCardinality, ToCardinality "
             "FROM Relationship")
    col_by_id = {c["ID"]: c for c in cols}
    tname = {tid: t["Name"] for tid, t in tables.items()}

    def label(c: dict) -> str:
        return f"{tname[c['TableID']]}[{c['Name']}]"

    # ---- what refers to what ----------------------------------------------
    used_cols: set[int] = set()
    used_tables: set[int] = set()
    by_name: dict[str, list[int]] = {}
    for c in cols:
        by_name.setdefault(c["Name"].lower(), []).append(c["ID"])
    by_table_name = {(tname[c["TableID"]].lower(), c["Name"].lower()): c["ID"] for c in cols}
    table_by_lower = {t["Name"].lower(): tid for tid, t in user_tables.items()}
    measure_names = {m["Name"].lower() for m in measures}
    used_measures: set[str] = set()

    def mark_expr(expr: str, home_table: int | None, whole_tables: bool = False) -> None:
        """Mark what ``expr`` refers to; ``whole_tables``: a table it names keeps all its columns
        (a calculated table such as ``DISTINCT(T)`` or ``FILTER(T, ...)`` copies every column of T)."""
        qualified, bare, tbls = dax_refs(expr)
        for t, c in qualified:
            if (t, c) in by_table_name:
                used_cols.add(by_table_name[(t, c)])
            elif c in measure_names:
                used_measures.add(c)
        for name in bare:
            if name in measure_names:
                used_measures.add(name)
            # a bare [Column] in a calculated column means its own table; elsewhere be generous
            for cid in by_name.get(name, []):
                if home_table is None or col_by_id[cid]["TableID"] == home_table:
                    used_cols.add(cid)
        stripped = _strip(expr).lower()
        for t in tbls | {t for t in table_by_lower if re.search(rf"\b{re.escape(t)}\b", stripped)}:
            if t in table_by_lower:
                used_tables.add(table_by_lower[t])
                if whole_tables:
                    used_cols.update(c["ID"] for c in cols if c["TableID"] == table_by_lower[t])

    for m in measures:
        mark_expr(m["Expression"] or "", None)
    for c in cols:
        if c["Expression"]:
            mark_expr(c["Expression"], c["TableID"])
    for r in q("SELECT p.TableID, p.QueryDefinition FROM Partition p WHERE p.Type = 2"):  # calculated tables
        mark_expr(r["QueryDefinition"] or "", None, whole_tables=True)
    for sql in ("SELECT FilterExpression AS E FROM TablePermission",
                "SELECT Expression AS E FROM CalculationItem",
                "SELECT Expression AS E FROM FormatStringDefinition",
                "SELECT Expression AS E FROM DetailRowsDefinition",
                "SELECT TargetExpression || ' ' || COALESCE(StatusExpression, '') || ' ' || "
                "COALESCE(TrendExpression, '') AS E FROM KPI"):
        try:
            rows = q(sql)
        except Exception:  # noqa: BLE001 - older models lack some of these tables
            continue
        for r in rows:
            mark_expr(r["E"] or "", None, whole_tables=True)
    for r in rels:
        used_cols.update({r["FromColumnID"], r["ToColumnID"]})
    for c in cols:
        if c["SortByColumnID"]:
            used_cols.add(c["SortByColumnID"])
    for r in q("SELECT ColumnID FROM Level"):
        used_cols.add(r["ColumnID"])
    for t, col in (reader.date_tables or {}).items():
        if (t.lower(), str(col).lower()) in by_table_name:
            used_cols.add(by_table_name[(t.lower(), str(col).lower())])
    layout = srv._get_layout(info["work_dir"]) or {}
    report_names = _layout_names(layout)
    for name in report_names:
        used_cols.update(by_name.get(name, []))
        if name in measure_names:
            used_measures.add(name)
    # measures referenced only by unused measures still count as used (conservative)
    for c in cols:
        if c["ID"] in used_cols:
            used_tables.add(c["TableID"])
    for r in rels:
        for cid in (r["FromColumnID"], r["ToColumnID"]):
            if cid in col_by_id:
                used_tables.add(col_by_id[cid]["TableID"])
    for m in measures:
        if m["Name"].lower() in used_measures:
            used_tables.add(m["TableID"])

    # ---- sizes ----------------------------------------------------------------
    abf = reader._abf_bytes
    files = list_abf_files(abf)
    sizes = _column_sizes(abf, set(col_by_id))
    total_size = sum(sizes.values()) or 1

    findings: list[dict] = []

    def add(rule: str, obj: str, detail: str = "", **extra: Any) -> None:
        findings.append({"rule": rule, **{k: RULES[rule][k] for k in ("category", "severity")},
                         "object": obj, "detail": detail, **extra})

    # ---- performance ------------------------------------------------------------
    unused_bytes = 0
    for c in cols:
        if c["ID"] in used_cols:
            continue
        size = sizes.get(c["ID"], 0)
        unused_bytes += size
        rule = "PERF_UNUSED_HIDDEN_COLUMN" if c["IsHidden"] else "PERF_UNUSED_COLUMN"
        kind = {2: "calculated column", 4: "calculated table column"}.get(c["Type"], "data column")
        add(rule, label(c), f"{size / 1048576:.1f} MB, {kind}", table=tname[c["TableID"]], column=c["Name"],
            bytes=size, kind=kind)
    for tid, t in user_tables.items():
        if tid not in used_tables and not t["CalculationGroupID"]:
            add("PERF_UNUSED_TABLE", t["Name"])
    for c in cols:
        dt = AMO_TYPE.get(c["DT"], "")
        distinct = c["Distinct_"] or 0
        if dt == "String" and distinct >= 100_000:
            add("PERF_HIGH_CARDINALITY_TEXT", label(c), f"{distinct:,} distinct values, "
                f"{sizes.get(c['ID'], 0) / 1048576:.1f} MB")
        if dt == "DateTime" and _datetime_has_time(abf, files, c["ID"]):
            add("PERF_DATETIME_WITH_TIME", label(c), f"{distinct:,} distinct values")
    if any(t["Name"].startswith("LocalDateTable") for t in tables.values()):
        n = sum(1 for t in tables.values() if t["Name"].startswith("LocalDateTable"))
        add("PERF_AUTO_DATE_TIME", "Model", f"{n} hidden calendar tables")
    activated = set()
    for m in measures:
        for args in _USERELATIONSHIP.findall(m["Expression"] or ""):
            for t, c in dax_refs(args)[0]:
                if (t, c) in by_table_name:
                    activated.add(by_table_name[(t, c)])
    for r in rels:
        a, b = col_by_id.get(r["FromColumnID"]), col_by_id.get(r["ToColumnID"])
        if not a or not b:
            continue
        name = f"{label(a)} -> {label(b)}"
        if r["CrossFilteringBehavior"] == 2:
            add("PERF_BIDIRECTIONAL", name)
        if r["FromCardinality"] == 2 and r["ToCardinality"] == 2:
            add("PERF_MANY_TO_MANY", name)
        if not r["IsActive"] and not ({a["ID"], b["ID"]} & activated):
            add("PERF_INACTIVE_UNUSED_RELATIONSHIP", name)

    # ---- metadata ---------------------------------------------------------------
    many_side = {r["FromColumnID"] for r in rels}
    rel_cols = many_side | {r["ToColumnID"] for r in rels}
    fixes: dict[str, list[dict]] = {k: [] for k in FIXABLE}
    for c in cols:
        dt = AMO_TYPE.get(c["DT"], "")
        summarized = c["SummarizeBy"] not in (SUMMARIZE_NONE, None)
        keyish = (c["ID"] in rel_cols or dt == "Boolean" or bool(_KEYISH.search(c["Name"]))
                  or bool(_KEY_SUFFIX.search(c["Name"])) or bool(_RATE.search(c["Name"])))
        if dt in NUMERIC and summarized and keyish:
            add("META_KEY_SUMMARIZED", label(c), f"summarize by {SUMMARIZE_LABEL.get(c['SummarizeBy'], 'default')}")
            fixes["META_KEY_SUMMARIZED"].append({"id": c["ID"], "object": label(c), "property": "SummarizeBy",
                                                 "old": c["SummarizeBy"], "new": SUMMARIZE_NONE})
        if c["ID"] in many_side and not c["IsHidden"]:
            add("META_FK_VISIBLE", label(c))
            fixes["META_FK_VISIBLE"].append({"id": c["ID"], "object": label(c), "property": "IsHidden",
                                             "old": 0, "new": 1})
        if dt == "DateTime" and date_format and (c["FormatString"] or "") != date_format:
            add("META_DATE_FORMAT", label(c), f"{c['FormatString'] or 'no format'} -> {date_format}")
            fixes["META_DATE_FORMAT"].append({"id": c["ID"], "object": label(c), "property": "FormatString",
                                              "old": c["FormatString"], "new": date_format})
        if dt == "String" and _MONTH_NAME.search(c["Name"]) and not c["SortByColumnID"]:
            nums = [o for o in cols if o["TableID"] == c["TableID"] and o["ID"] != c["ID"]
                    and AMO_TYPE.get(o["DT"], "") in NUMERIC and _MONTH_NUM.search(o["Name"])]
            if nums:
                add("META_MONTH_SORT", label(c), f"sort by {label(nums[0])}")
                fixes["META_MONTH_SORT"].append({"id": c["ID"], "object": label(c), "property": "SortByColumnID",
                                                 "old": None, "new": nums[0]["ID"], "new_label": label(nums[0])})
    per_table: dict[int, int] = {}
    for m in measures:
        per_table[m["TableID"]] = per_table.get(m["TableID"], 0) + 1
    for m in measures:
        name = f"[{m['Name']}]"
        if not (m["FormatString"] or "").strip() and m["DataType"] != 2:
            add("META_MEASURE_NO_FORMAT", name)
        if not (m["Description"] or "").strip():
            add("META_MEASURE_NO_DESCRIPTION", name)
        if per_table.get(m["TableID"], 0) >= 10 and not (m["DisplayFolder"] or "").strip():
            add("META_MEASURE_NO_FOLDER", name)

    # ---- DAX ------------------------------------------------------------------------
    for m in measures:
        expr = m["Expression"] or ""
        code = _strip(expr)
        name = f"[{m['Name']}]"
        if "/" in code:
            add("DAX_DIVISION_OPERATOR", name)
        for target in _FILTER_TABLE.findall(_strip_strings_keep_names(expr)):
            t = target.strip().strip("'").replace("''", "'").lower()
            if t in table_by_lower:
                add("DAX_FILTER_TABLE", name, f"FILTER over '{tables[table_by_lower[t]]['Name']}'")
                break
        if _IFERROR.search(code):
            add("DAX_IFERROR", name)

    # ---- naming -----------------------------------------------------------------------
    for c in cols:
        if not c["IsHidden"] and _NOT_FRIENDLY.search(c["Name"]):
            add("NAME_NOT_FRIENDLY", label(c))
    for m in measures:
        if not m["IsHidden"] and _NOT_FRIENDLY.search(m["Name"]):
            add("NAME_NOT_FRIENDLY", f"[{m['Name']}]")

    unused_measures = [f"[{m['Name']}]" for m in measures if m["Name"].lower() not in used_measures]
    return {
        "findings": findings,
        "fixes": {k: v for k, v in fixes.items() if v},
        "unused_measures": unused_measures,
        "summary": {
            "tables": len(user_tables), "columns": len(cols), "measures": len(measures),
            "relationships": len(rels), "model_bytes": total_size, "unused_column_bytes": unused_bytes,
        },
    }


SAFE_COLUMN_PROPERTIES = {"FormatString", "IsHidden", "Description", "DisplayFolder", "SummarizeBy",
                          "DataCategory", "IsAvailableInMDX", "Alignment", "SortByColumnID", "IsDefaultLabel",
                          "IsDefaultImage", "IsNullable", "IsKey", "IsUnique", "EncodingHint"}


def apply_fixes(alias: str, rules: list[str], date_format: str = "", dry_run: bool = True) -> dict:
    """Apply the metadata fixes for ``rules`` (see FIXABLE) in one edit; preview only unless dry_run is False."""
    from pbix_mcp import server as srv

    unknown = [r for r in rules if r not in FIXABLE]
    if unknown:
        raise ValueError(f"Not auto-fixable: {', '.join(unknown)}. Fixable rules: {', '.join(FIXABLE)}.")
    if "META_DATE_FORMAT" in rules and not date_format:
        raise ValueError("META_DATE_FORMAT needs date_format, e.g. \"dd.mm.yyyy\".")
    result = audit(alias, date_format=date_format)
    changes = [ch for r in rules for ch in result["fixes"].get(r, [])]
    if dry_run or not changes:
        return {"applied": False, "changes": changes}
    info = srv._ensure_open(alias)
    dm_path = os.path.join(info["work_dir"], "DataModel")

    def modify(conn) -> None:
        for ch in changes:
            if ch["property"] not in SAFE_COLUMN_PROPERTIES:  # the name goes into SQL
                raise ValueError(f"Refusing to set {ch['property']}")
            conn.execute(f"UPDATE [Column] SET [{ch['property']}] = ? WHERE ID = ?", (ch["new"], ch["id"]))
        conn.commit()

    old, new = srv._modify_metadata_only(dm_path, modify)
    info["modified"] = True
    return {"applied": True, "changes": changes, "datamodel_bytes": [old, new]}
