"""Authoring layer for local-LLM MCP clients (Open WebUI, llama.cpp, ...).

The full server exposes 134 tools (~33K tokens of schema) and binds visuals
through Power BI's internal ``prototypeQuery`` JSON. Both are fine for a
frontier model and a poor fit for a local one. This module adds:

* ``validate_dax``: a fast static check (brackets, strings, function names,
  table / column / measure names) run BEFORE a measure is written. The base
  ``pbix_datamodel_add_measure`` accepts any text, so a typo would surface
  only when Power BI Desktop opens the file.
* Simple field references (``Stores[Region]``, ``[Measure]``) resolved
  against the model and turned into the binding JSON Desktop writes.
* ``build_authoring_server``: a separate FastMCP instance exposing ~20
  curated tools, with every file path confined to one workspace folder.
  It never registers the password-extraction or sensitivity-label tools.

Role names (``Category``, ``Y``, ``Series``, ``Rows``...) were taken from
visuals authored by Power BI Desktop for Report Server (January 2026).
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

from pbix_mcp.dax.function_catalog import FUNCTION_CATALOG
from pbix_mcp.models.responses import ToolResponse

# ---------------------------------------------------------------------------
# Model field index
# ---------------------------------------------------------------------------

_NUMERIC_TYPES = {"Int64", "Double", "Decimal"}


@dataclass
class ModelFields:
    """Case-insensitive index of the model's tables, columns and measures."""

    tables: dict[str, str] = field(default_factory=dict)  # lower -> real name
    columns: dict[str, dict[str, tuple[str, str]]] = field(default_factory=dict)
    # columns[table_lower][column_lower] = (real column name, data type)
    measures: dict[str, tuple[str, str]] = field(default_factory=dict)
    # measures[measure_lower] = (real measure name, home table real name)
    formats: dict[str, str] = field(default_factory=dict)  # measure_lower -> format string
    hidden: set[tuple[str, str]] = field(default_factory=set)

    def column(self, table: str, name: str) -> tuple[str, str, str] | None:
        """Return ``(table, column, data_type)`` or None."""
        real_table = self.tables.get(table.lower())
        if real_table is None:
            return None
        hit = self.columns.get(table.lower(), {}).get(name.lower())
        return (real_table, hit[0], hit[1]) if hit else None

    def measure(self, name: str) -> tuple[str, str] | None:
        """Return ``(home_table, measure)`` or None."""
        hit = self.measures.get(name.lower())
        return (hit[1], hit[0]) if hit else None

    def any_column_named(self, name: str) -> bool:
        """True if any table has a column with this name."""
        low = name.lower()
        return any(low in cols for cols in self.columns.values())


_SYSTEM_TABLE = re.compile(r"^[HRU]\$")
_FIELDS_CACHE: dict[str, tuple[tuple[float, int], ModelFields]] = {}


def model_fields(info: dict) -> ModelFields:
    """Index the open file's model, cached until its DataModel changes."""
    dm_path = os.path.join(info["work_dir"], "DataModel")
    stat = os.stat(dm_path)
    stamp = (stat.st_mtime, stat.st_size)
    cached = _FIELDS_CACHE.get(dm_path)
    if cached and cached[0] == stamp:
        return cached[1]

    from pbix_mcp.formats.model_reader import ModelReader

    reader = ModelReader(info["path"], work_dir=info["work_dir"])
    index = ModelFields()
    for row in reader.schema:
        table, column = row["TableName"], row["ColumnName"]
        if _SYSTEM_TABLE.match(table):
            continue  # VertiPaq's own H$ / R$ / U$ structures, not model tables
        index.tables.setdefault(table.lower(), table)
        if column.startswith("RowNumber-"):
            continue
        index.columns.setdefault(table.lower(), {})[column.lower()] = (column, row["DataType"])
        if row.get("IsHidden"):
            index.hidden.add((table, column))
    for row in reader.dax_measures:
        index.tables.setdefault(row["TableName"].lower(), row["TableName"])
        index.measures[row["Name"].lower()] = (row["Name"], row["TableName"])
        if row.get("FormatString"):
            index.formats[row["Name"].lower()] = row["FormatString"]
    _FIELDS_CACHE[dm_path] = (stamp, index)
    return index


# ---------------------------------------------------------------------------
# Static DAX validation
# ---------------------------------------------------------------------------

_FUNCTIONS = {name.upper() for name, _ in FUNCTION_CATALOG}
_NAME = r"(?:[^\]]|\]\])*"
_REF_RE = re.compile(
    rf"(?P<qt>'(?:[^']|'')+')\s*\[(?P<c1>{_NAME})\]"
    rf"|(?P<ut>\b[A-Za-z_][\w]*)\s*\[(?P<c2>{_NAME})\]"
    rf"|(?P<dot>\.)?\[(?P<c3>{_NAME})\]"
    r"|(?P<tbl>'(?:[^']|'')+')"
)
_CALL_RE = re.compile(r"(?<![\w.'\]])([A-Za-z_][\w.]*)\s*\(")
_VAR_RE = re.compile(r"\bVAR\s+([A-Za-z_][\w]*)", re.IGNORECASE)


def _strip_comments_and_strings(expr: str) -> tuple[str, list[str], list[str]]:
    """Blank out comments and string literals, keeping offsets.

    Returns the masked text, the string literal contents, and structural
    errors (unterminated strings, quoted names or block comments).
    """
    out: list[str] = []
    strings: list[str] = []
    errors: list[str] = []
    i, n = 0, len(expr)
    while i < n:
        ch = expr[i]
        two = expr[i:i + 2]
        if two in ("//", "--"):
            end = expr.find("\n", i)
            end = n if end == -1 else end
            out.append(" " * (end - i))
            i = end
        elif two == "/*":
            end = expr.find("*/", i + 2)
            if end == -1:
                errors.append("Unterminated /* block comment.")
                end = n - 2
            out.append(" " * (end + 2 - i))
            i = end + 2
        elif ch == '"':
            j = i + 1
            buf: list[str] = []
            while j < n:
                if expr[j] == '"':
                    if j + 1 < n and expr[j + 1] == '"':
                        buf.append('"')
                        j += 2
                        continue
                    break
                buf.append(expr[j])
                j += 1
            if j >= n:
                errors.append('Unterminated string literal (missing closing ").')
            strings.append("".join(buf))
            out.append('"' + " " * max(j - i - 1, 0) + ('"' if j < n else ""))
            i = j + 1
        elif ch == "'":
            j = i + 1
            while j < n:
                if expr[j] == "'":
                    if j + 1 < n and expr[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            if j >= n:
                errors.append("Unterminated quoted table name (missing closing ').")
            out.append(expr[i:j + 1])
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out), strings, errors


def _check_brackets(masked: str) -> list[str]:
    """Report unbalanced (), {} and [] outside strings and quoted names.

    ``masked`` must already have complete ``[name]`` references blanked, so
    any '[' or ']' left over is a broken reference.
    """
    pairs = {")": "(", "}": "{"}
    stack: list[tuple[str, int]] = []
    in_quote = False
    for pos, ch in enumerate(masked):
        if ch == "'":
            in_quote = not in_quote
            continue
        if in_quote:
            continue
        if ch == "[":
            return [f"Unclosed '[' at position {pos}."]
        if ch == "]":
            return [f"Unexpected ']' at position {pos}."]
        if ch in "({":
            stack.append((ch, pos))
        elif ch in ")}":
            if not stack or stack[-1][0] != pairs[ch]:
                return [f"Unexpected '{ch}' at position {pos}."]
            stack.pop()
    return [f"Unclosed '{ch}' opened at position {pos}." for ch, pos in stack[:3]]


def _unquote(name: str) -> str:
    return name[1:-1].replace("''", "'")


def validate_dax(expression: str, fields: ModelFields) -> tuple[list[str], list[str]]:
    """Statically check a DAX measure expression against the model.

    Returns ``(errors, warnings)``. Errors are mistakes Power BI would reject;
    warnings are things worth a second look. The check is static: it cannot
    prove the measure returns the intended number.
    """
    if not expression or not expression.strip():
        return ["Expression is empty."], []

    masked, strings, errors = _strip_comments_and_strings(expression)
    if errors:
        return errors, []

    # Bracket balance, with column names blanked so ')' inside [..] is ignored.
    no_names = re.sub(rf"\[{_NAME}\]", lambda m: " " * len(m.group(0)), masked)
    errors.extend(_check_brackets(no_names))
    if errors:
        return errors, []

    warnings: list[str] = []
    variables = {v.lower() for v in _VAR_RE.findall(masked)}
    virtual = {s.lower() for s in strings}  # ADDCOLUMNS / SELECTCOLUMNS names

    no_quotes = re.sub(r"'(?:[^']|'')*'", lambda m: " " * len(m.group(0)), no_names)
    for name in _CALL_RE.findall(no_quotes):
        upper = name.upper()
        if upper in _FUNCTIONS or upper in {"VAR", "RETURN", "IN", "NOT"}:
            continue
        if name.lower() in variables:
            errors.append(f"'{name}' is a variable, not a function.")
        else:
            errors.append(f"Unknown DAX function '{name}'.")

    for m in _REF_RE.finditer(masked):
        if m.group("tbl"):
            table = _unquote(m.group("tbl"))
            if table.lower() not in fields.tables:
                errors.append(f"Unknown table '{table}'.")
            continue
        if m.group("qt") or m.group("ut"):
            table = _unquote(m.group("qt")) if m.group("qt") else m.group("ut")
            name = (m.group("c1") if m.group("qt") else m.group("c2")).replace("]]", "]")
            if table.lower() not in fields.tables:
                if table.lower() in variables:
                    warnings.append(f"{table}[{name}] reads a column of a table variable.")
                else:
                    errors.append(f"Unknown table '{table}' in {table}[{name}].")
                continue
            if fields.column(table, name) or fields.measure(name):
                continue
            if name.lower() in virtual:
                continue
            errors.append(f"Table '{fields.tables[table.lower()]}' has no column or measure [{name}].")
            continue
        if m.group("dot"):
            continue  # Dates[Date].[Year] style variation reference
        name = m.group("c3").replace("]]", "]")
        if fields.measure(name) or name.lower() in virtual:
            continue
        if fields.any_column_named(name):
            warnings.append(
                f"[{name}] is a column, not a measure: it only works inside a row context. "
                "Prefer Table[Column] for columns.")
            continue
        errors.append(f"Unknown measure or column [{name}].")

    return _dedupe(errors), _dedupe(warnings)


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


# ---------------------------------------------------------------------------
# Field references and visual bindings
# ---------------------------------------------------------------------------

@dataclass
class Field:
    """A resolved model field ready to bind into a visual."""

    kind: str  # "column" | "measure"
    table: str
    name: str
    data_type: str = ""

    @property
    def query_ref(self) -> str:
        return f"{self.table}.{self.name}"

    @property
    def label(self) -> str:
        return f"'{self.table}'[{self.name}]" if self.kind == "column" else f"[{self.name}]"


_FIELD_RE = re.compile(r"^\s*(?:'(?P<qt>(?:[^']|'')+)'|(?P<ut>[^\[\]']+?))?\s*\[(?P<name>(?:[^\]]|\]\])+)\]\s*$")


def resolve_field(ref: str, fields: ModelFields) -> Field:
    """Resolve ``Table[Column]``, ``'My Table'[Column]`` or ``[Measure]``."""
    m = _FIELD_RE.match(ref or "")
    if not m:
        raise ValueError(
            f"Cannot read field reference {ref!r}. Use Table[Column], 'Table name'[Column] or [Measure].")
    table = m.group("qt").replace("''", "'") if m.group("qt") else (m.group("ut") or "").strip()
    name = m.group("name").replace("]]", "]")
    if table:
        hit = fields.column(table, name)
        if hit:
            return Field("column", hit[0], hit[1], hit[2])
        measure = fields.measure(name)
        if measure and table.lower() in fields.tables:
            return Field("measure", measure[0], measure[1])
        if table.lower() not in fields.tables:
            raise ValueError(f"Unknown table '{table}'. Call pbix_list_fields to see the tables.")
        raise ValueError(f"Table '{fields.tables[table.lower()]}' has no column or measure [{name}].")
    measure = fields.measure(name)
    if measure:
        return Field("measure", measure[0], measure[1])
    owners = [fields.tables[t] for t, cols in fields.columns.items() if name.lower() in cols]
    if owners:
        hint = ", ".join(f"'{t}'[{name}]" for t in owners[:3])
        raise ValueError(f"[{name}] is a column, not a measure. Qualify it with its table: {hint}.")
    raise ValueError(f"Unknown measure [{name}]. Call pbix_list_fields to see the measures.")


@dataclass(frozen=True)
class VisualSpec:
    """How a friendly chart type maps onto Power BI's visual and roles."""

    visual_type: str
    category_role: str | None
    value_role: str | None
    legend_role: str | None = None
    size: tuple[int, int] = (600, 400)


VISUALS: dict[str, VisualSpec] = {
    "card": VisualSpec("card", None, "Values", size=(300, 150)),
    # The new card ("Card (new)", GA Nov 2025). Shape copied from cards saved by
    # Desktop for Report Server 2026.01: one measure in "Data", sorted on it.
    "new_card": VisualSpec("cardVisual", None, "Data", size=(300, 150)),
    "multi_row_card": VisualSpec("multiRowCard", None, "Values", size=(400, 250)),
    "bar": VisualSpec("clusteredBarChart", "Category", "Y", "Series"),
    "stacked_bar": VisualSpec("barChart", "Category", "Y", "Series"),
    "column": VisualSpec("clusteredColumnChart", "Category", "Y", "Series"),
    "stacked_column": VisualSpec("columnChart", "Category", "Y", "Series"),
    "line": VisualSpec("lineChart", "Category", "Y", "Series"),
    "area": VisualSpec("areaChart", "Category", "Y", "Series"),
    "stacked_area": VisualSpec("stackedAreaChart", "Category", "Y", "Series"),
    "pie": VisualSpec("pieChart", "Category", "Y", size=(450, 350)),
    "donut": VisualSpec("donutChart", "Category", "Y", size=(450, 350)),
    "table": VisualSpec("tableEx", None, "Values"),
    "matrix": VisualSpec("pivotTable", "Rows", "Values", "Columns"),
    "slicer": VisualSpec("slicer", "Values", None, size=(250, 200)),
}


def _as_list(value: str | list[str] | None) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return [str(v) for v in parsed]
            except json.JSONDecodeError:
                pass  # "[Measure]" is a field reference, not JSON
        return [text]
    return [str(v) for v in value]


def build_visual_config(spec: VisualSpec, category: list[Field], values: list[Field],
                        legend: list[Field], title: str = "", references: list[Field] | None = None) -> dict:
    """Build the ``singleVisual`` config Desktop writes for this binding."""
    sources: dict[str, str] = {}
    select: list[dict] = []
    projections: dict[str, list[dict]] = {}

    def source_for(table: str) -> str:
        if table not in sources:
            base = re.sub(r"[^a-z]", "", table.lower())[:1] or "t"
            alias, n = base, 1
            while alias in sources.values():
                n += 1
                alias = f"{base}{n}"
            sources[table] = alias
        return sources[table]

    def add(role: Any, fld: Field, active: bool = False) -> None:
        kind = "Column" if fld.kind == "column" else "Measure"
        if not any(s["Name"] == fld.query_ref for s in select):
            select.append({
                kind: {"Expression": {"SourceRef": {"Source": source_for(fld.table)}}, "Property": fld.name},
                "Name": fld.query_ref,
            })
        proj: dict[str, Any] = {"queryRef": fld.query_ref}
        if active:
            proj["active"] = True
        projections.setdefault(role, []).append(proj)

    # Desktop (Report Server, Jan 2026) marks grouping fields active: chart
    # axes, slicer fields and matrix rows/columns; never values or a series.
    for fld in category:
        add(spec.category_role, fld, active=True)
    for fld in values:
        add(spec.value_role, fld)
    for fld in legend:
        add(spec.legend_role, fld, active=spec.legend_role == "Columns")

    single: dict[str, Any] = {
        "visualType": spec.visual_type,
        "projections": projections,
        "prototypeQuery": {
            "Version": 2,
            "From": [{"Name": a, "Entity": t, "Type": 0} for t, a in sources.items()],
            "Select": select,
        },
    }
    if spec.visual_type == "cardVisual":
        # Desktop RS 2026.01 writes the new card sorted descending on its measure,
        # with empty objects and these two flags.
        measure = values[0]
        single["prototypeQuery"]["OrderBy"] = [{"Direction": 2, "Expression": {"Measure": {
            "Expression": {"SourceRef": {"Source": source_for(measure.table)}}, "Property": measure.name}}}]
        single.update({"objects": {}, "drillFilterOtherVisuals": True, "hasDefaultSort": True})
        if references:
            # Reference labels (e.g. PYTD under a YTD callout), as Desktop RS 2026.01
            # stores them: a measure expression in objects.referenceLabel, tied to the
            # callout by its queryRef ("metadata") and a field-<guid> id; the
            # reference measure itself is not in the query.
            single["objects"]["referenceLabel"] = [{
                "properties": {"value": {"expr": {"Measure": {
                    "Expression": {"SourceRef": {"Entity": ref.table}}, "Property": ref.name}}}},
                "selector": {"data": [{"dataViewWildcard": {"matchingOption": 0}}],
                             "metadata": measure.query_ref, "id": f"field-{uuid.uuid4()}", "order": i},
            } for i, ref in enumerate(references)]
    if title:
        literal = "'" + title.replace("'", "''") + "'"
        single["vcObjects"] = {"title": [{"properties": {
            "show": {"expr": {"Literal": {"Value": "true"}}},
            "text": {"expr": {"Literal": {"Value": literal}}},
        }}]}
    return {"singleVisual": single}


def check_binding(chart: str, spec: VisualSpec, category: list[Field], values: list[Field],
                  legend: list[Field]) -> None:
    """Raise ValueError when the fields don't fit the chart type."""
    if chart in ("card", "new_card", "multi_row_card", "table"):
        if not values:
            raise ValueError(f"A {chart} needs at least one field in 'values'.")
        if chart in ("card", "new_card") and (len(values) != 1 or values[0].kind != "measure"):
            raise ValueError(f"A {chart} shows exactly one measure in 'values', e.g. values=['[Total Sales]'].")
        if category or legend:
            raise ValueError(f"A {chart} takes only 'values'.")
        return
    if chart == "slicer":
        if len(category) != 1 or category[0].kind != "column" or values or legend:
            raise ValueError("A slicer takes exactly one column in 'category', e.g. category='Stores[Region]'.")
        return
    if chart == "matrix":
        if not category and not legend:
            raise ValueError("A matrix needs 'category' (rows) and/or 'legend' (columns).")
        if not values:
            raise ValueError("A matrix needs at least one field in 'values'.")
    else:
        if len(category) != 1:
            raise ValueError(f"A {chart} chart needs exactly one column in 'category'.")
        if not values:
            raise ValueError(f"A {chart} chart needs at least one measure in 'values'.")
        if len(legend) > 1 or (legend and spec.legend_role is None):
            raise ValueError(f"A {chart} chart takes at most one 'legend' column." if spec.legend_role
                             else f"A {chart} chart has no legend.")
        if legend and len(values) > 1:
            raise ValueError("Use either several 'values' or one 'legend', not both.")
    for fld in category + legend:
        if fld.kind == "measure":
            raise ValueError(f"{fld.label} is a measure; 'category' and 'legend' need columns.")


_GAP = 20


def free_position(page: dict, width: int, height: int, x: int = -1, y: int = -1) -> tuple[int, int]:
    """Top-most, then left-most free slot for a ``width`` x ``height`` visual.

    Candidates are the page corner and the right of / below each existing
    visual, so new visuals fill rows left to right. A fixed ``x`` or ``y``
    (>= 0) is kept. The page may grow downwards; it never grows sideways.
    """
    page_w = page.get("width", 1280)
    boxes = [(vc.get("x", 0), vc.get("y", 0), vc.get("width", 0), vc.get("height", 0))
             for vc in page.get("visualContainers", [])]
    candidates = {(_GAP, _GAP)}
    for bx, by, bw, bh in boxes:
        candidates.add((bx + bw + _GAP, by))
        candidates.add((bx, by + bh + _GAP))
        candidates.add((_GAP, by + bh + _GAP))
    if x >= 0:
        candidates = {(x, cy) for _, cy in candidates}
    if y >= 0:
        candidates = {(cx, y) for cx, _ in candidates}

    def fits(cx: float, cy: float) -> bool:
        if cx + width > page_w:
            return False
        return all(cx + width + _GAP <= bx or bx + bw + _GAP <= cx or
                   cy + height + _GAP <= by or by + bh + _GAP <= cy for bx, by, bw, bh in boxes)

    for cy, cx in sorted((cy, cx) for cx, cy in candidates):
        if fits(cx, cy):
            return int(cx), int(cy)
    bottom = max((by + bh for _, by, _, bh in boxes), default=0)
    return (x if x >= 0 else _GAP), int(bottom + _GAP)


def _filter_label(expr: dict) -> str:
    """``Table[Field]`` for a filter's column, measure or hierarchy level."""
    target = expr.get("Column") or expr.get("Measure")
    if target:
        entity = ((target.get("Expression") or {}).get("SourceRef") or {}).get("Entity")
        return f"{entity}[{target.get('Property')}]"
    level = expr.get("HierarchyLevel")
    if level:
        hier = (level.get("Expression") or {}).get("Hierarchy") or {}
        entity = ((hier.get("Expression") or {}).get("SourceRef") or {}).get("Entity")
        return f"{entity}[{hier.get('Hierarchy')}].[{level.get('Level')}]"
    return "(another field)"


def active_report_filters(layout: dict) -> list[str]:
    """Return ``Table[Column]`` labels of report-level filters with a condition."""
    try:
        raw = layout.get("filters") or "[]"
        filters = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, json.JSONDecodeError):
        return []
    labels = []
    for flt in filters or []:
        if not flt.get("filter"):
            continue
        labels.append(_filter_label(flt.get("expression") or {}))
    return labels


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def _ok(message: str, **kwargs) -> str:
    return ToolResponse.ok(message, **kwargs).to_text()


def _error(message: str, code: str = "AUTHORING_INVALID") -> str:
    return ToolResponse.error(message, code).to_text()


def _server():
    from pbix_mcp import server
    return server


def _splice_keeping_engine(alias: str, call: Callable[[], str], name: str, table: str,
                           expression: str) -> dict:
    """Run a measure splice without throwing away the loaded DAX engine model.

    ``_modify_metadata_only`` clears the DAX cache of EVERY open file, though
    a measure changes no data. Reloading a 300 MB model costs minutes, so the
    contexts that were loaded are put back and the one measure patched in.
    """
    srv = _server()
    before = dict(srv._dax_cache)
    result = json.loads(call())
    if not result.get("success"):
        return cast("dict", result)
    for other, ctx in before.items():
        srv._dax_cache.setdefault(other, ctx)
    ctx = srv._dax_cache.get(alias)
    if ctx is not None and expression:
        ctx["measure_defs"][name] = expression
        ctx.setdefault("measure_tables", {})[name] = table
        ctx.setdefault("measure_types", {}).pop(name, None)
    return cast("dict", result)


def pbix_list_fields(alias: str, table: str = "", search: str = "") -> str:
    """List tables with their columns and measures, names only, compactly.

    Use this before writing a measure or building a chart: refer to columns
    as Table[Column] ('Quoted name'[Column] when the table name has spaces)
    and to measures as [Measure].

    Args:
        alias: The alias of the open file
        table: Optional table name to list only that table
        search: Optional text; only fields whose name contains it are listed
    """
    try:
        fields = model_fields(_server()._ensure_open(alias))
    except Exception as exc:  # noqa: BLE001 - reported to the client
        return _error(str(exc), "FILE_NOT_OPEN")
    needle = search.lower()
    lines = []
    for low, real in sorted(fields.tables.items()):
        if table and low != table.lower():
            continue
        cols = [f"{c} ({t})" for c, t in sorted(fields.columns.get(low, {}).values())
                if needle in c.lower() and (real, c) not in fields.hidden]
        meas = sorted(m for m, home in fields.measures.values() if home == real and needle in m.lower())
        if needle and not cols and not meas:
            continue
        lines.append(f"## {real}")
        if cols:
            lines.append("columns: " + ", ".join(cols))
        if meas:
            lines.append("measures: " + ", ".join(f"[{m}]" for m in meas))
    if not lines:
        return _error(f"No table matches {table!r}." if table else "No fields matched.", "NOT_FOUND")
    return _ok("\n".join(lines))


def pbix_validate_dax(alias: str, expression: str) -> str:
    """Check a DAX measure expression without changing the file.

    Catches unbalanced brackets, unterminated strings, unknown functions and
    unknown tables, columns or measures. It does not prove the number is
    right. Function names are checked against Power BI Desktop's catalog;
    Report Server's Desktop can lag a few of the newest functions.

    Args:
        alias: The alias of the open file
        expression: The DAX expression (without "Name =")
    """
    try:
        fields = model_fields(_server()._ensure_open(alias))
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "FILE_NOT_OPEN")
    errors, warnings = validate_dax(expression, fields)
    if errors:
        return ToolResponse.error("DAX check failed:\n- " + "\n- ".join(errors), "DAX_INVALID",
                                  warnings=warnings).to_text()
    return _ok("DAX check passed.", warnings=warnings)


def pbix_add_measure(alias: str, table: str, name: str, expression: str,
                     format_string: str = "", description: str = "") -> str:
    """Add a DAX measure after checking it against the model.

    Nothing is written if the check fails; fix the reported problems and
    call again. Put measures in the model's measure table if it has one.

    Args:
        alias: The alias of the open file
        table: Table to hold the measure, e.g. "_measures"
        name: Measure name, unique in the model
        expression: DAX expression (without "Name ="), e.g. "SUM(fact[amount])"
        format_string: Optional, e.g. "#,0", "#,0.00", "0.0%"
        description: Optional description shown in Power BI
    """
    srv = _server()
    try:
        fields = model_fields(srv._ensure_open(alias))
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "FILE_NOT_OPEN")
    if table.lower() not in fields.tables:
        return _error(f"Unknown table '{table}'. Call pbix_list_fields to see the tables.", "NOT_FOUND")
    if fields.measure(name):
        return _error(f"A measure named [{name}] already exists. Use pbix_update_measure to change it.",
                      "MEASURE_EXISTS")
    if fields.column(table, name):
        return _error(f"Table '{table}' already has a column named [{name}]. Pick another name.",
                      "NAME_TAKEN")
    errors, warnings = validate_dax(expression, fields)
    if errors:
        return ToolResponse.error("Measure not added. DAX check failed:\n- " + "\n- ".join(errors),
                                  "DAX_INVALID", warnings=warnings).to_text()
    home = fields.tables[table.lower()]
    result = _splice_keeping_engine(alias, lambda: srv.pbix_datamodel_add_measure(
        alias, home, name, expression, format_string=format_string, description=description),
        name, home, expression)
    result.setdefault("warnings", [])
    result["warnings"] = warnings + list(result["warnings"] or [])
    return json.dumps(result, ensure_ascii=False)


def pbix_update_measure(alias: str, name: str, expression: str = "", format_string: str = "") -> str:
    """Change an existing measure's DAX and/or format string, after checking the DAX.

    Args:
        alias: The alias of the open file
        name: Existing measure name
        expression: New DAX expression; empty keeps the current one
        format_string: New format string; empty keeps the current one
    """
    srv = _server()
    try:
        fields = model_fields(srv._ensure_open(alias))
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "FILE_NOT_OPEN")
    hit = fields.measure(name)
    if not hit:
        return _error(f"No measure named [{name}]. Use pbix_add_measure to create it.", "NOT_FOUND")
    warnings: list[str] = []
    if expression:
        errors, warnings = validate_dax(expression, fields)
        if errors:
            return ToolResponse.error("Measure not changed. DAX check failed:\n- " + "\n- ".join(errors),
                                      "DAX_INVALID", warnings=warnings).to_text()
    if not expression and not format_string:
        return _error("Nothing to change: give an expression and/or a format_string.")
    result = _splice_keeping_engine(alias, lambda: srv.pbix_datamodel_modify_measure(
        alias, hit[1], new_expression=expression, new_format_string=format_string),
        hit[1], hit[0], expression)
    result["warnings"] = warnings + list(result.get("warnings") or [])
    return json.dumps(result, ensure_ascii=False)


def pbix_add_chart(alias: str, page_index: int, chart: str,
                   values: list[str] | str | None = None,
                   category: str = "", legend: str = "", title: str = "",
                   x: int = -1, y: int = -1, width: int = 0, height: int = 0,
                   sort_by: str = "", sort_direction: str = "desc",
                   references: list[str] | str | None = None) -> str:
    """Add a chart, card, table, matrix or slicer bound to model fields.

    Charts: card, new_card, multi_row_card, bar, stacked_bar, column,
    stacked_column, line, area, stacked_area, pie, donut, table, matrix, slicer.
    new_card is Power BI's new Card visual (one measure); card is the classic one.

    Fields: columns as Table[Column] ('Table name'[Column] if it has spaces),
    measures as [Measure]. Examples:
      card:   values=["[Total Amount]"]
      new_card with reference labels (KPI, e.g. this year vs last year):
              values=["[Loans YTD]"], references=["[Loans PYTD]", "[Loans YTD vs PYTD %]"]
      bar:    category="Stores[Region]", values=["[Total Amount]"]
      line:   category="Dates[Date]", values=["[Total Amount]"], legend="dimSegments[Segment name]"
      matrix: category="Stores[Store name]" (rows), legend="Dates[Year]" (columns), values=[...]
      table:  values=["Stores[Store name]", "[Total Amount]"]
      slicer: category="Stores[Region]"

    Leave x/y at -1 to place it below the page's existing visuals; the page
    grows if needed. Report-level filters apply to every visual, so the
    numbers shown can differ from an unfiltered pbix_evaluate_dax result.

    Args:
        alias: The alias of the open file
        page_index: Zero-based page index (see pbix_get_pages)
        chart: One of the chart names above
        values: Measures (or columns, for table/multi_row_card) to show
        category: Axis / rows / slicer column
        legend: Series column (charts) or columns of a matrix
        title: Optional visual title
        x: Left position in pixels, -1 = automatic
        y: Top position in pixels, -1 = automatic
        width: Width in pixels, 0 = default for the chart
        height: Height in pixels, 0 = default for the chart
        sort_by: Optional field of the visual to sort by, e.g. "[Total Amount]"
        sort_direction: "desc" (default) or "asc"
        references: new_card only: measures shown as reference labels under the value
    """
    srv = _server()
    spec = VISUALS.get((chart or "").strip().lower())
    if spec is None:
        return _error(f"Unknown chart {chart!r}. Use one of: {', '.join(VISUALS)}.")
    try:
        info = srv._ensure_open(alias)
        fields = model_fields(info)
        cat = [resolve_field(r, fields) for r in _as_list(category)]
        vals = [resolve_field(r, fields) for r in _as_list(values)]
        leg = [resolve_field(r, fields) for r in _as_list(legend)]
        check_binding(chart.strip().lower(), spec, cat, vals, leg)
        refs = [resolve_field(r, fields) for r in _as_list(references)]
        if refs and spec.visual_type != "cardVisual":
            raise ValueError("Reference labels belong to new_card only.")
        if any(r.kind != "measure" for r in refs):
            raise ValueError("A reference label shows a measure, e.g. references=['[Sales PYTD]'].")
    except ValueError as exc:
        return _error(str(exc))
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "FILE_NOT_OPEN")

    layout = srv._get_layout(info["work_dir"])
    sections = (layout or {}).get("sections", [])
    if not 0 <= page_index < len(sections):
        return _error(f"Page index {page_index} out of range (0..{len(sections) - 1}).", "NOT_FOUND")
    page = sections[page_index]
    w, h = width or spec.size[0], height or spec.size[1]
    if refs and not height:
        h = 200  # room for the reference label row under the value
    if x < 0 or y < 0:
        x, y = free_position(page, w, h, x, y)

    # Grow the page BEFORE adding: pbix_add_visual clamps a visual that
    # overflows the page back inside it, on top of whatever is there.
    notes = []
    if y + h + 20 > page.get("height", 720):
        page["height"] = int(y + h + 20)
        srv._set_layout(info["work_dir"], layout)
        notes.append(f"Page height extended to {page['height']}px to fit the visual.")

    config = build_visual_config(spec, cat, vals, leg, title, refs)
    if sort_by:
        try:
            sort_by = resolve_field(sort_by, fields).query_ref
        except ValueError as exc:
            return _error(f"sort_by: {exc}")
    result = json.loads(srv.pbix_add_visual(alias, page_index, spec.visual_type, x, y, w, h,
                                            json.dumps(config, ensure_ascii=False),
                                            sort_by=sort_by, sort_direction=sort_direction))
    if not result.get("success"):
        return json.dumps(result, ensure_ascii=False)

    layout = srv._get_layout(info["work_dir"])
    filters = active_report_filters(layout)
    if filters:
        notes.append("Report-level filters apply to this visual: " + ", ".join(filters) + ".")
    result["message"] = result["message"] + ("\n" + "\n".join(notes) if notes else "")
    return json.dumps(result, ensure_ascii=False)


def _model_edit(fn, *args) -> str:
    from pbix_mcp import incremental as inc

    try:
        result = fn(*args)
        return ToolResponse.ok(result.pop("message"), data=result).to_text()
    except inc.IncrementalError as exc:
        return _error(str(exc), "MODEL_EDIT_REFUSED")
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "MODEL_EDIT_FAILED")


def pbix_add_calculated_table(alias: str, name: str, expression: str) -> str:
    """Add a calculated table from a DAX table expression, computed in place.

    Works on large models: only the tables the expression references are read.
    Example: name="Sales by Region", expression=
    'SUMMARIZECOLUMNS(Stores[Region], "Amount", SUM(fact[amount]))'.

    Args:
        alias: The alias of the open file
        name: New table name
        expression: DAX table expression
    """
    from pbix_mcp import incremental as inc

    try:
        fields = model_fields(_server()._ensure_open(alias))
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "FILE_NOT_OPEN")
    errors, _ = validate_dax(expression, fields)
    if errors:
        return _error("Table not added. DAX check failed:\n- " + "\n- ".join(errors), "DAX_INVALID")
    return _model_edit(inc.add_calculated_table, alias, name, expression)


def pbix_add_calculated_column(alias: str, table: str, name: str, expression: str) -> str:
    """Add a calculated column to a table, computed in place, row by row.

    Refer to the table's own columns as Table[Column]; use RELATED(Other[Col])
    over a relationship. Tables over 1,048,576 rows are refused (add those in
    Power BI Desktop).

    Args:
        alias: The alias of the open file
        table: Table to add the column to
        name: New column name
        expression: DAX expression evaluated for each row, e.g. "Sales[Qty] * Sales[Price]"
    """
    from pbix_mcp import incremental as inc

    try:
        fields = model_fields(_server()._ensure_open(alias))
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "FILE_NOT_OPEN")
    if table.lower() not in fields.tables:
        return _error(f"Unknown table '{table}'. Call pbix_list_fields to see the tables.", "NOT_FOUND")
    errors, _ = validate_dax(expression, fields)
    if errors:
        return _error("Column not added. DAX check failed:\n- " + "\n- ".join(errors), "DAX_INVALID")
    return _model_edit(inc.add_calculated_column, alias, fields.tables[table.lower()], name, expression)


def pbix_add_relationship(alias: str, from_column: str, to_column: str, both_directions: bool = False) -> str:
    """Relate a many-side column to a one-side (unique) column, computed in place.

    Example: from_column="Sales[store_code]",
    to_column="Stores[Store code]". The relationship is created inactive
    when an active path already connects the two tables (use USERELATIONSHIP).

    Args:
        alias: The alias of the open file
        from_column: Many side, as Table[Column]
        to_column: One side, as Table[Column]; its values must be unique
        both_directions: Cross-filter in both directions (default single)
    """
    from pbix_mcp import incremental as inc

    try:
        fields = model_fields(_server()._ensure_open(alias))
        f, t = resolve_field(from_column, fields), resolve_field(to_column, fields)
    except ValueError as exc:
        return _error(str(exc))
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "FILE_NOT_OPEN")
    if f.kind != "column" or t.kind != "column":
        return _error("Both ends of a relationship must be columns.")
    return _model_edit(inc.add_relationship, alias, f.table, f.name, t.table, t.name, both_directions)


# ---------------------------------------------------------------------------
# Curated server
# ---------------------------------------------------------------------------

class WorkspaceError(ValueError):
    """A path outside the configured workspace was requested."""


def _inside(workspace: str, name: str) -> str:
    """Resolve ``name`` inside ``workspace`` or raise WorkspaceError."""
    root = os.path.realpath(workspace)
    target = os.path.realpath(os.path.join(root, name))
    try:
        inside = os.path.commonpath([root, target]) == root
    except ValueError:  # Windows: different drives
        inside = False
    if not inside or target == root:
        raise WorkspaceError(f"{name!r} is outside the workspace folder.")
    return target


def make_file_tools(workspace: str) -> list[Callable[..., str]]:
    """File tools whose paths are confined to ``workspace``."""

    def pbix_list_files() -> str:
        """List the .pbix files in the workspace folder."""
        root = os.path.realpath(workspace)
        names = sorted(
            os.path.relpath(os.path.join(d, f), root)
            for d, _, files in os.walk(root) for f in files if f.lower().endswith(".pbix"))
        return _ok("\n".join(names) if names else "No .pbix files in the workspace.")

    def pbix_open(file_name: str, alias: str = "") -> str:
        """Open a .pbix from the workspace folder for editing.

        Args:
            file_name: File name relative to the workspace (see pbix_list_files)
            alias: Short name to refer to the file in later calls
        """
        try:
            path = _inside(workspace, file_name)
            if not os.path.isfile(path):
                return _error(f"{file_name} not found. Call pbix_list_files.", "NOT_FOUND")
            return cast("str", _server().pbix_open(path, alias))
        except WorkspaceError as exc:
            return _error(str(exc), "PATH_REFUSED")
        except Exception as exc:  # noqa: BLE001 - base tool raises on bad files
            return _error(str(exc), "OPEN_FAILED")

    def pbix_save(alias: str, file_name: str, overwrite: bool = False) -> str:
        """Save the open file as a new .pbix in the workspace folder.

        Saving under a new name is the safe default: open the result in Power
        BI Desktop for Report Server to review it before replacing anything.

        Args:
            alias: The alias of the open file
            file_name: Output file name relative to the workspace, ending in .pbix
            overwrite: Replace an existing file of that name (a backup is kept)
        """
        try:
            path = _inside(workspace, file_name)
        except WorkspaceError as exc:
            return _error(str(exc), "PATH_REFUSED")
        if not path.lower().endswith(".pbix"):
            return _error("file_name must end in .pbix.")
        if os.path.exists(path) and not overwrite:
            return _error(f"{file_name} exists. Pick a new name or pass overwrite=true.", "FILE_EXISTS")
        try:
            if os.path.exists(path):
                # keep the replaced file, whichever it is (the base tool only backs up the opened one)
                shutil.copy2(path, path + ".bak")
            return cast("str", _server().pbix_save(alias, path, overwrite=overwrite, backup=True))
        except Exception as exc:  # noqa: BLE001
            return _error(str(exc), "SAVE_FAILED")

    return [pbix_list_files, pbix_open, pbix_save]


def pbix_evaluate_by(alias: str, measures: str, by: str = "", filters: str = "", top: int = 50) -> str:
    """Compute measures per value of one column (or overall), with simple filters: "loans by branch".

    The quick way to check a measure's numbers; pbix_evaluate_dax has the full options
    (report slicer defaults, page scope, ISINSCOPE grouping).

    Values are unfiltered unless you pass filters (the report's slicers are not applied).

    Args:
        alias: The alias of the open file
        measures: Comma-separated measure names, e.g. "Total Loans, NPL Ratio"
        by: Optional column to group by, e.g. "dimBranches[Region]"
        filters: Optional JSON object of column -> allowed values, e.g. {"Dates[Year]": [2026]}
        top: Most groups to return, largest first by the first measure (default 50, max 500)
    """
    srv = _server()
    try:
        info = srv._ensure_open(alias)
        fields = model_fields(info)
        names = [m.strip().strip("[]") for m in measures.split(",") if m.strip()]
        if not names:
            raise ValueError("Name at least one measure, e.g. measures=\"Total Loans\".")
        for n in names:
            resolve_field(f"[{n}]", fields)  # unknown or column names fail with a clear hint
        flt: dict = {}
        if filters.strip():
            try:
                raw = json.loads(filters)
            except json.JSONDecodeError as exc:
                raise ValueError(f'filters must be a JSON object like {{"Dates[Year]": [2026]}} ({exc.msg}).') from exc
            if not isinstance(raw, dict):
                raise ValueError('filters must be a JSON object like {"Dates[Year]": [2026]}.')
            for key, vals in raw.items():
                col = resolve_field(key, fields)
                if col.kind != "column":
                    raise ValueError(f"{key} is a measure; filters take columns.")
                flt[f"{col.table}.{col.name}"] = vals if isinstance(vals, list) else [vals]
        top = max(1, min(500, int(top or 50)))
    except ValueError as exc:
        return _error(str(exc))
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "FILE_NOT_OPEN")
    flt_json = json.dumps(flt) if flt else ""
    if not by.strip():
        out = json.loads(srv.pbix_evaluate_dax(alias, ",".join(names), filter_context=flt_json,
                                              apply_default_filters=False))
        if not out.get("success"):
            return json.dumps(out)
        vals = {r.get("name"): r.get("value") for r in out.get("results") or []}
        return ToolResponse.ok("\n".join(f"{n}: {vals.get(n)}" for n in names),
                               data={"values": vals, "filters": flt}).to_text()
    try:
        col = resolve_field(by, fields)
        if col.kind != "column":
            raise ValueError(f"by takes a column, e.g. by=\"dimBranches[Region]\"; {by} is a measure.")
    except ValueError as exc:
        return _error(str(exc))
    out = json.loads(srv.pbix_evaluate_dax_grouped(alias, ",".join(names), f"{col.table}.{col.name}",
                                                  filter_context=flt_json, max_groups=3500))
    if not out.get("success"):
        return json.dumps(out)
    groups = (out.get("data") or {}).get("groups") or []
    first = names[0]

    def size(g):
        v = (g.get("values") or {}).get(first)
        return -v if isinstance(v, (int, float)) else float("inf")

    groups = sorted(groups, key=size)
    shown = groups[:top]
    lines = [" | ".join([col.name] + names)]
    for g in shown:
        key = next(iter((g.get("key") or {}).values()), None)
        lines.append(" | ".join([str(key)] + [str((g.get("values") or {}).get(n)) for n in names]))
    note = f"\n({len(groups) - len(shown)} more groups; raise top to see them)" if len(groups) > len(shown) else ""
    return ToolResponse.ok("\n".join(lines) + note,
                           data={"rows": len(shown), "total_groups": len(groups), "filters": flt}).to_text()


def pbix_model_audit(alias: str, date_format: str = "", rules: str = "", limit: int = 100) -> str:
    """Best-practice audit of the model, like Tabular Editor's BPA: unused columns and tables (with
    their storage size), keys that are summarized, visible foreign keys, month sort, date formats,
    measures without format/description/folder, DAX anti-patterns (/ instead of DIVIDE, FILTER over a
    table, IFERROR), bi-directional and many-to-many relationships, and non-friendly visible names.

    Reads only; returns names, sizes and counts, never data values. "Unused" is conservative: anything a
    measure, calculated column or table, RLS filter, relationship, sort-by, hierarchy or any visual,
    filter or bookmark names counts as used. Columns are dropped in Power Query / SQL, not here.
    Fix what pbix_apply_model_fixes lists as fixable with that tool.

    Args:
        alias: The alias of the open file
        date_format: The standard date format, e.g. "dd.mm.yyyy"; date columns that differ are listed
        rules: Optional comma-separated rule IDs or categories (Performance, Metadata, DAX, Naming) to show
        limit: Most objects listed per rule (default 100)
    """
    from pbix_mcp import model_audit

    try:
        result = model_audit.audit(alias, date_format=date_format)
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "AUDIT_FAILED")
    wanted = {w.strip().lower() for w in rules.split(",") if w.strip()}
    findings = [f for f in result["findings"]
                if not wanted or f["rule"].lower() in wanted or f["category"].lower() in wanted]
    by_rule: dict[str, list[dict]] = {}
    for f in findings:
        by_rule.setdefault(f["rule"], []).append(f)
    s = result["summary"]
    mb = 1048576
    lines = [f"Model: {s['tables']} tables, {s['columns']} columns, {s['measures']} measures, "
             f"{s['relationships']} relationships, {s['model_bytes'] / mb:.1f} MB of column storage; "
             f"unused columns hold {s['unused_column_bytes'] / mb:.1f} MB."]
    severity = {3: "error", 2: "warning", 1: "info"}
    for rule, items in sorted(by_rule.items(), key=lambda kv: (-kv[1][0]["severity"], kv[0])):
        meta = model_audit.RULES[rule]
        fix = " [fixable: pbix_apply_model_fixes]" if rule in model_audit.FIXABLE else ""
        if rule.startswith("PERF_UNUSED") and "bytes" in items[0]:
            items = sorted(items, key=lambda f: -f.get("bytes", 0))
        lines.append(f"\n{rule} ({meta['category']}, {severity[meta['severity']]}): {meta['name']}: "
                     f"{len(items)}{fix}\n  {meta['why']}")
        for f in items[:max(1, int(limit or 100))]:
            lines.append(f"  - {f['object']}" + (f" ({f['detail']})" if f["detail"] else ""))
        if len(items) > limit:
            lines.append(f"  ... {len(items) - limit} more")
    if result["unused_measures"] and (not wanted or "performance" in wanted):
        lines.append(f"\nMeasures no visual or other measure uses: {len(result['unused_measures'])}\n  "
                     + ", ".join(result["unused_measures"][:limit]))
    counts = {r: len(v) for r, v in by_rule.items()}
    return ToolResponse.ok("\n".join(lines), data={"summary": s, "counts": counts,
                                                   "fixable": {k: len(v) for k, v in result["fixes"].items()}}
                           ).to_text()


def pbix_apply_model_fixes(alias: str, rules: str, date_format: str = "", apply: bool = False) -> str:
    """Apply the metadata fixes the audit lists as fixable, in one edit. Previews unless apply=true.

    Rules: META_KEY_SUMMARIZED (summarize by none on keys, IDs, years, flags), META_FK_VISIBLE (hide
    many-side relationship keys), META_MONTH_SORT (sort month names by month number),
    META_DATE_FORMAT (one date format; needs date_format). Changes column properties only: no column,
    table or data is removed. Run pbix_model_audit first and show the user the preview.

    Args:
        alias: The alias of the open file
        rules: Comma-separated rule IDs, e.g. "META_KEY_SUMMARIZED, META_FK_VISIBLE"
        date_format: For META_DATE_FORMAT, e.g. "dd.mm.yyyy"
        apply: false (default) lists the changes; true makes them
    """
    from pbix_mcp import model_audit

    ids = [r.strip().upper() for r in rules.split(",") if r.strip()]
    if not ids:
        return _error(f"Name the rules to fix: {', '.join(model_audit.FIXABLE)}.")
    try:
        out = model_audit.apply_fixes(alias, ids, date_format=date_format, dry_run=not apply)
    except ValueError as exc:
        return _error(str(exc))
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "FIX_FAILED")
    changes = out["changes"]
    if not changes:
        return ToolResponse.ok("Nothing to fix for those rules.", data={"changes": 0}).to_text()

    def show(v: Any, ch: dict) -> str:
        if ch["property"] == "SummarizeBy":
            return model_audit.SUMMARIZE_LABEL.get(v, "default")
        if ch["property"] == "IsHidden":
            return "hidden" if v else "visible"
        if ch["property"] == "SortByColumnID":
            return ch.get("new_label", "") if v else "none"
        return repr(v or "")
    lines = [f"  {ch['object']}: {ch['property']} {show(ch['old'], ch)} -> {show(ch['new'], ch)}" for ch in changes]
    head = (f"Applied {len(changes)} changes (save to keep them)." if out["applied"]
            else f"Preview: {len(changes)} changes. Call again with apply=true to make them.")
    return ToolResponse.ok(head + "\n" + "\n".join(lines),
                           data={"changes": len(changes), "applied": out["applied"]}).to_text()


def pbix_remove_unused_columns(alias: str, columns: str = "", apply: bool = False) -> str:
    """Remove unused columns at the source: a final Table.RemoveColumns step in each table's Power Query
    (a native SQL query with EnableFolding=true folds it into the SQL, so the database stops sending
    them) and the columns' metadata and storage in the model, in one edit. Previews unless apply=true.

    Only columns pbix_model_audit finds unused are removed (nothing in the model or the report refers to
    them); others are refused with the reason. Calculated-table columns and tables with incremental refresh
    are refused. Show the user the preview first: other reports on the server that use this model are not
    checked. Save under a new name, open the file in Power BI Desktop and refresh before uploading.

    Args:
        alias: The alias of the open file
        columns: Optional comma-separated "Table[Column]" list; default: every unused column
        apply: false (default) lists the columns, sizes and the new query step; true makes the change
    """
    from pbix_mcp import column_removal

    wanted = [c.strip() for c in re.split(r",(?![^\[]*\])", columns) if c.strip()] if columns.strip() else None
    try:
        out = column_removal.apply(alias, wanted, dry_run=not apply)
    except column_removal.RemovalError as exc:
        return _error(str(exc), "REMOVAL_REFUSED")
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), "REMOVAL_FAILED")
    mb = 1048576
    cols = out["columns"]
    lines = []
    if out["applied"]:
        before, after = out["datamodel_bytes"]
        lines.append(f"Removed {len(cols)} columns ({out['bytes'] / mb:.1f} MB of storage). DataModel "
                     f"{before / mb:.1f} -> {after / mb:.1f} MB compressed. Save under a new name, then open it in "
                     "Power BI Desktop and refresh before uploading.")
    elif cols:
        lines.append(f"Preview: {len(cols)} unused columns, {out['bytes'] / mb:.1f} MB of storage. "
                     "Call again with apply=true to remove them.")
    else:
        lines.append("No column can be removed.")
    for table, t in out["tables"].items():
        sizes = {c["name"]: c["bytes"] for c in cols if c["table"] == table}
        lines.append(f"\n{table}: " + ", ".join(f"{c} ({sizes.get(c, 0) / mb:.1f} MB)" for c in t["columns"]))
        if t["note"]:
            lines.append(f"  query: {t['note']}")
        if t["query"] and not out["applied"]:
            q = t["query"]
            at = q.rfind('#"', 0, q.rfind("= Table.RemoveColumns("))
            step = q[at:q.rfind("\nin")]
            lines.append("  new last step: " + " ".join(step.split())[:600])
    if out["refused"]:
        lines.append("\nNot removed:")
        lines.extend(f"  - {r}" for r in out["refused"][:200])
    return ToolResponse.ok("\n".join(lines), data={"columns": len(cols), "bytes": out["bytes"],
                                                   "applied": out["applied"], "refused": len(out["refused"])}
                           ).to_text()


# Tools re-exported unchanged from the full server.
PASSTHROUGH_TOOLS = (
    "pbix_close", "pbix_list_open", "pbix_list_tables", "pbix_get_pages",
    "pbix_get_page_visuals", "pbix_add_page", "pbix_move_visual", "pbix_remove_visual",
    "pbix_format_visual", "pbix_datamodel_remove_measure",
)
EVAL_TOOLS = ("pbix_evaluate_dax",)  # passed through unchanged from the full server

# The extended set (the default, --tools extended): more of the full server's
# tools, chosen so a client can still only touch the open reports. Every tool
# below takes an alias, never a file-system path; none reads secrets, changes
# security, writes raw SQL / layout JSON, or rebuilds the whole model.
EXTENDED_READ_TOOLS = (
    # report
    "pbix_get_visual_detail", "pbix_get_visual_positions", "pbix_get_bookmarks", "pbix_get_filters",
    "pbix_get_default_filters", "pbix_get_theme", "pbix_extract_colors", "pbix_get_settings",
    "pbix_get_layout_raw", "pbix_list_resources", "pbix_report_format",
    # model (definitions, not data)
    "pbix_get_model_schema", "pbix_get_model_measures", "pbix_get_model_columns", "pbix_get_model_relationships",
    "pbix_get_hierarchies", "pbix_get_sort_by_columns", "pbix_get_partitions", "pbix_get_model_power_query",
    "pbix_get_m_code", "pbix_list_data_sources", "pbix_get_rls_roles", "pbix_get_perspectives", "pbix_get_cultures",
    "pbix_get_incremental_refresh", "pbix_datamodel_query_metadata", "pbix_datamodel_list_abf_files",
    # aggregates and diagnostics
    "pbix_evaluate_dax_grouped", "pbix_evaluate_dax_per_dimension", "pbix_evaluate_dax_batch",
    "pbix_doctor", "pbix_performance", "pbix_get_metadata", "pbix_diff",
)
EXTENDED_WRITE_TOOLS = (
    # pages
    "pbix_rename_page", "pbix_reorder_pages", "pbix_duplicate_page", "pbix_remove_page",
    "pbix_set_page_visibility", "pbix_format_page",
    # visuals
    "pbix_add_visual", "pbix_duplicate_visual", "pbix_set_visual_sort", "pbix_set_visual_property",
    "pbix_bind_field_parameter", "pbix_reference_public_visual",
    # report
    "pbix_add_bookmark", "pbix_remove_bookmark", "pbix_set_filters", "pbix_set_theme", "pbix_recolor",
    "pbix_set_settings", "pbix_svg_measure",
    # model metadata, edited in place
    "pbix_datamodel_modify_measure", "pbix_datamodel_set_measure_category", "pbix_datamodel_modify_column",
    "pbix_set_sort_by_column",
)
# Row-level data: only with --allow-row-data. Rows would land in the client's chat history.
ROW_DATA_TOOLS = ("pbix_get_table_data", "pbix_query_table", "pbix_find_value", "pbix_table_stats",
                  "pbix_data_diff", "pbix_evaluate_rls")
# Left out of every set, and why (kept here so the choice is reviewed, not forgotten):
EXCLUDED_TOOLS = {
    "file-system paths": ("pbix_create", "pbix_open_pbip", "pbix_export_pbip", "pbix_export_tmdl", "pbix_import_tmdl",
                          "pbix_export_table_csv", "pbix_export_all_tables_csv", "pbix_document", "pbix_add_image",
                          "pbix_set_image", "pbix_register_resource", "pbix_add_custom_visual", "pbix_add_html_visual",
                          "pbix_append_table_rows", "pbix_datamodel_extract_file", "pbix_datamodel_replace_file",
                          "pbix_datamodel_recompress", "pbix_datamodel_decompress"),
    "secrets or security": ("pbix_get_password", "pbix_set_rls_role"),
    "raw escape hatches": ("pbix_datamodel_modify_metadata", "pbix_set_layout_raw", "pbix_update_visual_json"),
    "full model rebuild (minutes and many GB on large models)": (
        "pbix_datamodel_add_calculation_group", "pbix_datamodel_add_field_parameter",
        "pbix_datamodel_modify_relationship", "pbix_datamodel_remove_relationship",
        "pbix_datamodel_remove_calculated_column", "pbix_datamodel_remove_table", "pbix_set_table_data",
        "pbix_update_table_rows", "pbix_replace_value", "pbix_evaluate_calculated_columns",
        "pbix_datamodel_add_relationship", "pbix_datamodel_add_calculated_column",
        "pbix_datamodel_add_calculated_table"),
    "data loading and refresh (done in Power BI Desktop)": (
        "pbix_set_m_code", "pbix_set_partition_m", "pbix_update_data_source", "pbix_add_partition",
        "pbix_remove_partition", "pbix_set_incremental_refresh"),
    "covered by a curated tool": ("pbix_datamodel_add_measure", "pbix_open", "pbix_save"),
    "not used on Report Server, or Desktop-computed storage": (
        "pbix_get_linguistic_schema", "pbix_set_linguistic_schema", "pbix_add_culture", "pbix_remove_culture",
        "pbix_add_translations", "pbix_set_model_culture", "pbix_add_perspective", "pbix_remove_perspective",
        "pbix_add_hierarchy", "pbix_remove_hierarchy", "pbix_get_html_visual", "pbix_set_html_visual",
        "pbix_html_template", "pbix_remove_custom_visual", "pbix_clear_dax_cache"),
}
AUTHORING_TOOLS = (pbix_list_fields, pbix_validate_dax, pbix_add_measure, pbix_update_measure, pbix_add_chart,
                   pbix_add_calculated_table, pbix_add_calculated_column, pbix_add_relationship,
                   pbix_model_audit, pbix_apply_model_fixes, pbix_remove_unused_columns)

INSTRUCTIONS = """\
Edits Power BI .pbix files in one workspace folder. Workflow:
1. pbix_list_files, then pbix_open.
2. pbix_list_fields to learn table, column and measure names.
3. pbix_add_measure (DAX is checked before anything is written); pbix_add_calculated_column,
   pbix_add_calculated_table and pbix_add_relationship for modeling (data is loaded in Power BI Desktop).
4. pbix_get_pages, then pbix_add_chart (or pbix_add_page first).
5. pbix_save under a NEW file name; a person reviews it in Power BI Desktop.
To review a model against best practices: pbix_model_audit, then pbix_apply_model_fixes and
pbix_remove_unused_columns (each previews first; show the user the preview).
Columns are Table[Column] ('Table name'[Column] with spaces); measures are [Measure].
"""


# One lock for report edits and one for the DAX engine, shared with pbix Studio
# (studio.Studio uses these) so MCP calls, the Studio UI and its assistant take
# turns on the same open report. Always taken in this order.
EDIT_LOCK = threading.RLock()
ENGINE_LOCK = threading.RLock()

DESTRUCTIVE = {"pbix_remove_visual", "pbix_datamodel_remove_measure", "pbix_remove_page", "pbix_remove_bookmark",
               "pbix_remove_unused_columns"}


def _threaded(fn: Callable[..., str]) -> Callable[..., Any]:
    """Run a tool on a worker thread under the shared locks.

    The MCP SDK calls synchronous tools on its event loop: a slow tool (the
    first DAX evaluation loads the model) froze every client and the Studio UI,
    and MCP edits could interleave with Studio's on the same report.
    """
    @functools.wraps(fn)
    async def run(**kwargs: Any) -> str:
        import anyio

        def call() -> str:
            with EDIT_LOCK, ENGINE_LOCK:
                return fn(**kwargs)
        return await anyio.to_thread.run_sync(call)
    return run


def build_authoring_server(workspace: str, include_eval: bool = True, tools: str = "extended",
                           allow_row_data: bool = False, **settings: Any):
    """Create a FastMCP server with the curated tools, plus the extended set unless tools="curated"."""
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    srv = _server()
    registered = {t.name: t for t in srv.mcp._tool_manager.list_tools()}
    app = FastMCP("pbix-mcp-authoring", instructions=INSTRUCTIONS, **settings)

    def hints(name: str, read_only: bool) -> ToolAnnotations:
        return ToolAnnotations(readOnlyHint=read_only, destructiveHint=name in DESTRUCTIVE or name == "pbix_save",
                               idempotentHint=read_only, openWorldHint=False)

    names = PASSTHROUGH_TOOLS + (EVAL_TOOLS if include_eval else ())
    if tools == "extended":
        names += EXTENDED_READ_TOOLS + EXTENDED_WRITE_TOOLS
    if allow_row_data:
        names += ROW_DATA_TOOLS
    for name in names:
        tool = registered[name]
        ann = tool.annotations
        if name in DESTRUCTIVE:
            ann = hints(name, False)
        app.add_tool(_threaded(tool.fn), name=name, description=tool.description,
                     annotations=ann)
    read_names = ("pbix_list_files", "pbix_list_fields", "pbix_validate_dax", "pbix_open", "pbix_evaluate_by",
                  "pbix_model_audit")
    for fn in make_file_tools(workspace) + list(AUTHORING_TOOLS) + ([pbix_evaluate_by] if include_eval else []):
        app.add_tool(_threaded(fn), name=fn.__name__, annotations=hints(fn.__name__, fn.__name__ in read_names))

    # Present only when OPENWEBUI_URL and OPENWEBUI_API_KEY are set (see pbix_mcp.openwebui).
    from pbix_mcp.openwebui import make_sync_tool

    sync_tool = make_sync_tool(workspace)
    if sync_tool:
        app.add_tool(_threaded(sync_tool), name="pbix_sync_knowledge", annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
    return app
