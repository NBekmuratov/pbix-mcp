"""pbix Studio: a local web editor for .pbix reports.

Serves a single-page app plus a JSON API over the same open-file state the
MCP tools use, so a change made by a model through MCP shows up in the
browser (it polls a version stamp) and a change made in the browser is
visible to the model.

What it does:

* Renders each page at its real size with every visual in place. Native
  visuals (cards, bar/column/line/area/pie/donut charts, tables, matrices,
  slicers) are drawn with data computed by pbix-mcp's DAX engine, filtered by
  the page's default slicer selections and simple report/page filters.
  Custom visuals and anything it cannot compute are drawn as labelled boxes.
* Drag to move, drag the corner to resize, Delete to remove.
* Add visuals by dropping fields from the field list onto slots.
* Read, check, add and edit measures.
* Save as a new .pbix in the workspace.

Everything runs locally: no CDN, no external requests.
"""

from __future__ import annotations

import datetime as _dt
import decimal
import json
import os
import re
import threading
from typing import Any, cast

from pbix_mcp import authoring

STATIC_DIR = os.path.join(os.path.dirname(__file__), "studio_static")

# Visual families the renderer draws from engine data.
CHART_TYPES = {
    "clusteredBarChart", "barChart", "hundredPercentStackedBarChart",
    "clusteredColumnChart", "columnChart", "hundredPercentStackedColumnChart",
    "lineChart", "areaChart", "stackedAreaChart", "pieChart", "donutChart",
    "lineClusteredColumnComboChart", "lineStackedColumnComboChart", "funnel", "treemap",
}
CARD_TYPES = {"card", "multiRowCard", "kpi", "gauge", "cardVisual"}
MAX_CATEGORIES = 60
MAX_SERIES = 8
MAX_ROWS = 200
MAX_MATRIX_COLUMNS = 12

# Power BI QueryAggregateFunction codes -> DAX.
_AGG_DAX: dict[Any, str] = {0: "SUM", 1: "AVERAGE", 2: "DISTINCTCOUNT", 3: "MIN", 4: "MAX", 5: "COUNTA", 6: "MEDIAN"}
_AGG_LABEL: dict[Any, str] = {0: "Sum", 1: "Average", 2: "Count (distinct)", 3: "Min", 4: "Max", 5: "Count", 6: "Median"}


def _srv():
    from pbix_mcp import server
    return server


def _jsonable(value: Any) -> Any:
    """Make engine values JSON-serializable."""
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return value


# ---------------------------------------------------------------------------
# Reading visuals
# ---------------------------------------------------------------------------

def _source_entity(expr: dict | None, froms: dict[str, str]) -> str | None:
    """Entity of a ``{"SourceRef": ...}`` or variation-source expression."""
    if not isinstance(expr, dict):
        return None
    ref = expr.get("SourceRef")
    if ref:
        return ref.get("Entity") or froms.get(ref.get("Source"))
    var = expr.get("PropertyVariationSource")
    if var:
        return _source_entity(var.get("Expression") or {}, froms)
    return None


def parse_select(sel: dict, froms: dict[str, str]) -> dict | None:
    """Describe one prototypeQuery Select entry as a field dict."""
    if "Column" in sel:
        col = sel["Column"]
        return {"kind": "column", "table": _source_entity(col.get("Expression"), froms), "name": col.get("Property")}
    if "Measure" in sel:
        mea = sel["Measure"]
        return {"kind": "measure", "table": _source_entity(mea.get("Expression"), froms), "name": mea.get("Property")}
    if "Aggregation" in sel:
        agg = sel["Aggregation"]
        inner = (agg.get("Expression") or {}).get("Column")
        if inner:
            return {"kind": "agg", "table": _source_entity(inner.get("Expression"), froms),
                    "name": inner.get("Property"), "function": agg.get("Function", 0)}
    if "HierarchyLevel" in sel:
        lvl = sel["HierarchyLevel"]
        hier = (lvl.get("Expression") or {}).get("Hierarchy") or {}
        return {"kind": "level", "table": _source_entity(hier.get("Expression"), froms),
                "name": lvl.get("Level"), "hierarchy": hier.get("Hierarchy")}
    return None


def visual_sort(single_visual: dict) -> list[dict]:
    """The visual's own sort (prototypeQuery.OrderBy): fields with "asc" / "desc"."""
    proto = single_visual.get("prototypeQuery") or {}
    froms = {f.get("Name"): f.get("Entity") for f in proto.get("From", [])}
    out = []
    for item in proto.get("OrderBy") or []:
        fld = parse_select(item.get("Expression") or {}, froms)
        if fld:
            out.append({**fld, "dir": "asc" if item.get("Direction") == 1 else "desc"})
    return out


def field_label(fld: dict) -> str:
    """Human label for a parsed field."""
    if fld["kind"] == "measure":
        return f"[{fld['name']}]"
    if fld["kind"] == "agg":
        return f"{_AGG_LABEL.get(fld.get('function'), 'Agg')} of {fld['table']}[{fld['name']}]"
    if fld["kind"] == "level":
        return f"{fld['table']}[{fld.get('hierarchy')}].[{fld['name']}]"
    return f"{fld['table']}[{fld['name']}]"


def visual_fields(single_visual: dict) -> list[dict]:
    """Fields bound to a visual, in projection order, each with its role."""
    proto = single_visual.get("prototypeQuery") or {}
    froms = {f.get("Name"): f.get("Entity") for f in proto.get("From", [])}
    by_name = {}
    for sel in proto.get("Select", []):
        parsed = parse_select(sel, froms)
        if parsed:
            by_name[sel.get("Name")] = parsed
    out = []
    for role, projs in (single_visual.get("projections") or {}).items():
        for proj in projs:
            fld = by_name.get(proj.get("queryRef"))
            if fld:
                out.append({**fld, "role": role, "label": field_label(fld)})
    return out


def _title(single_visual: dict) -> str:
    try:
        props = single_visual["vcObjects"]["title"][0]["properties"]
        value = props["text"]["expr"]["Literal"]["Value"]
        return cast("str", value[1:-1].replace("''", "'") if value.startswith("'") else value)
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""


def describe_visual(container: dict, index: int, theme: dict | None = None) -> dict:
    """Position, type, title and fields of one visual container (and its formatting, given the theme)."""
    try:
        config = json.loads(container.get("config") or "{}")
    except json.JSONDecodeError:
        config = {}
    single = config.get("singleVisual") or {}
    vtype = single.get("visualType") or ("group" if "singleVisualGroup" in config else "unknown")
    fields = visual_fields(single)
    text = ""
    paragraphs: list[dict] = []
    if vtype == "textbox":
        try:
            raw = single["objects"]["general"][0]["properties"]["paragraphs"]
            text = "\n".join("".join(run.get("value", "") for run in p.get("textRuns", [])) for p in raw)
            paragraphs = [{"align": p.get("horizontalTextAlignment") or "left",
                           "runs": [{"text": r.get("value", ""), "style": r.get("textStyle") or {},
                                     "url": r.get("url") or ""} for r in p.get("textRuns", [])]}
                          for p in raw if isinstance(p, dict)]
        except (KeyError, IndexError, TypeError):
            text = ""
    display = single.get("display") or (config.get("singleVisualGroup") or {}).get("display") or {}
    return {
        "index": index, "name": config.get("name", ""), "type": vtype,
        "hidden": display.get("mode") == "hidden", "parent": config.get("parentGroupName") or "",
        "x": container.get("x", 0), "y": container.get("y", 0),
        "width": container.get("width", 0), "height": container.get("height", 0),
        "z": container.get("z", 0), "title": _title(single), "fields": fields, "text": text,
        "paragraphs": paragraphs, "references": _reference_labels(single) if vtype == "cardVisual" else [],
        "sort": visual_sort(single),
        "renderable": vtype in CHART_TYPES | CARD_TYPES | {"tableEx", "table", "pivotTable", "matrix", "slicer", "textbox"},
        **(_styles(theme, vtype, single) if theme is not None else {}),
    }


def _reference_labels(single: dict) -> list[dict]:
    """The new card's reference labels (objects.referenceLabel), in their order."""
    out: list[dict] = []
    for entry in (single.get("objects") or {}).get("referenceLabel") or []:
        try:
            m = entry["properties"]["value"]["expr"]["Measure"]
            table = m["Expression"]["SourceRef"].get("Entity", "")
            sel = entry.get("selector") or {}
            out.append({"kind": "measure", "table": table, "name": m["Property"], "label": f"[{m['Property']}]",
                        "for": sel.get("metadata", ""), "order": sel.get("order", len(out))})
        except (KeyError, TypeError):
            continue
    return sorted(out, key=lambda r: r["order"])


def _styles(theme: dict, vtype: str, single: dict) -> dict:
    from pbix_mcp import studio_style

    out = {"style": studio_style.visual_style(theme, vtype, single)}
    if vtype == "slicer":
        out["slicer"] = studio_style.slicer_style(theme, single)
    return out


def custom_visual_names(work_dir: str) -> dict[str, str]:
    """Display names of the custom visuals packaged in the report, by visual type (GUID)."""
    root = os.path.join(work_dir, "Report", "CustomVisuals")
    names: dict[str, str] = {}
    if not os.path.isdir(root):
        return names
    for guid in os.listdir(root):
        try:
            with open(os.path.join(root, guid, "package.json"), encoding="utf-8-sig") as fh:
                pkg = json.load(fh)
            names[guid] = (pkg.get("visual") or {}).get("displayName") or pkg.get("name") or guid
        except (OSError, ValueError, AttributeError):
            continue
    return names


def _with_groups(visuals: list[dict]) -> list[dict]:
    """Resolve groups: hidden flows down to members, and members draw just above their group.

    A grouped visual's ``z`` counts within its group (Desktop restarts at 0),
    so ordering it by its own ``z`` would put it under the rest of the page,
    beneath the group's box. ``order`` is the page-level drawing order.
    """
    by_name = {v["name"]: v for v in visuals if v["type"] == "group" and v["name"]}

    def root(v: dict, depth: int = 0) -> tuple[bool, float]:
        parent = by_name.get(v["parent"]) if v["parent"] else None
        if parent is None or depth > 20:
            return v["hidden"], float(v["z"])
        hidden, z = root(parent, depth + 1)
        return hidden or v["hidden"], z + 0.5 + v["z"] / 1e7

    for v in visuals:
        v["hidden"], v["order"] = root(v)
    return visuals


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def _literal(value: Any) -> Any:
    """Parse a Power BI query literal ('text', 12L, 1.5D, datetime'...')."""
    if value is None:
        return None
    text = str(value)
    num = re.match(r"^(-?\d+(?:\.\d+)?)[DLM]?$", text, re.IGNORECASE)
    if num:
        return float(num.group(1)) if "." in num.group(1) else int(num.group(1))
    stamp = re.match(r"^datetime'([^']+)'$", text, re.IGNORECASE)
    if stamp:
        return stamp.group(1)
    if text in ("true", "false"):
        return text == "true"
    if text.startswith("'") and text.endswith("'"):
        return text[1:-1].replace("''", "'")
    return text


def simple_filters(raw: Any) -> tuple[dict, list[str]]:
    """Translate filter-pane ``In`` filters into a filter_context dict.

    Returns ``(filter_context, skipped_labels)``; filters with other
    conditions (Not In, ranges, Top N, advanced) are reported, not applied.
    """
    try:
        filters = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except json.JSONDecodeError:
        return {}, []
    context: dict = {}
    skipped: list[str] = []
    for flt in filters or []:
        body = flt.get("filter")
        if not body:
            continue
        froms = {f.get("Name"): f.get("Entity") for f in body.get("From", [])}
        applied = False
        for where in body.get("Where", []):
            cond = (where.get("Condition") or {}).get("In")
            if not cond or len(cond.get("Expressions", [])) != 1:
                continue
            col = cond["Expressions"][0].get("Column")
            if not col:
                continue
            entity = _source_entity(col.get("Expression") or {}, froms)
            values = [_literal((row[0].get("Literal") or {}).get("Value")) for row in cond.get("Values", []) if row]
            if entity and values:
                context[f"{entity}.{col.get('Property')}"] = values
                applied = True
        if not applied:
            skipped.append(authoring._filter_label(flt.get("expression") or {}))
    return context, skipped


# ---------------------------------------------------------------------------
# The studio
# ---------------------------------------------------------------------------

class StudioError(Exception):
    """A request the studio refuses, with a message for the user."""


class Studio:
    """Editor state and operations.

    Server mode works inside one workspace folder (paths are relative to it).
    Desktop mode (``desktop=True``) opens and saves any local path the user
    picked in a native dialog, and keeps a recent-files list.
    """

    def __init__(self, workspace: str, desktop: bool = False, settings: Any = None) -> None:
        self.workspace = os.path.realpath(workspace)
        self.desktop = desktop
        if settings is None:
            from pbix_mcp.settings import Settings

            settings = Settings(os.path.join(self.workspace, ".pbix-studio-settings.json")) if not desktop \
                else Settings()
        self.settings = settings
        # shared with the MCP tools (authoring.EDIT_LOCK / ENGINE_LOCK), so MCP clients,
        # this UI and its assistant take turns on the same report; always taken in this order
        self.lock = authoring.EDIT_LOCK  # layout and model edits
        self.engine_lock = authoring.ENGINE_LOCK  # DAX engine (shared cached context)
        self._data_cache: dict[tuple, dict] = {}
        self._temp_seq = 0
        self.jobs: dict[str, dict] = {}
        self._assistant = None
        self.list_files, self.open_tool, self.save_tool = authoring.make_file_tools(self.workspace)

    # -- files ------------------------------------------------------------

    def _opened(self) -> dict[str, str]:
        out = {}
        for alias, info in _srv()._open_files.items():
            path = os.path.realpath(info["path"])
            if self.desktop:
                out[path] = alias
            elif path.startswith(self.workspace + os.sep):
                out[os.path.relpath(path, self.workspace)] = alias
        return out

    def files(self) -> dict:
        if self.desktop:
            recent = [p for p in self.settings.get("recent") or [] if os.path.isfile(p)]
            return {"files": recent, "open": self._opened(), "desktop": True}
        root = self.workspace
        names = sorted(
            os.path.relpath(os.path.join(d, f), root)
            for d, _, fs in os.walk(root) for f in fs if f.lower().endswith(".pbix"))
        return {"files": names, "open": self._opened(), "desktop": False}

    def _remember(self, path: str) -> None:
        recent = [path] + [p for p in (self.settings.get("recent") or []) if p != path]
        self.settings.update({"recent": recent[:12]})

    def open(self, file_name: str) -> dict:
        key = os.path.realpath(file_name) if self.desktop else file_name
        already = self._opened().get(key)
        if already:
            return {"alias": already}
        alias = re.sub(r"[^A-Za-z0-9_]+", "_", os.path.splitext(os.path.basename(file_name))[0])[:40] or "report"
        srv = _srv()
        base, n = alias, 1
        while alias in srv._open_files:
            n += 1
            alias = f"{base}_{n}"
        if self.desktop:
            if not key.lower().endswith(".pbix") or not os.path.isfile(key):
                raise StudioError(f"Not a .pbix file: {file_name}")
            try:
                result = json.loads(srv.pbix_open(key, alias))
            except Exception as exc:  # noqa: BLE001
                raise StudioError(str(exc)) from exc
            if result.get("success"):
                self._remember(key)
        else:
            result = json.loads(self.open_tool(file_name, alias))
        if not result.get("success"):
            raise StudioError(result.get("message", "Could not open the file."))
        return {"alias": alias}

    def save(self, alias: str, file_name: str, overwrite: bool) -> dict:
        if not self.desktop:
            return self._tool(self.save_tool(alias, file_name, overwrite))
        path = os.path.realpath(file_name)
        if not path.lower().endswith(".pbix"):
            raise StudioError("Save as a .pbix file.")
        if os.path.exists(path) and not overwrite:
            raise StudioError(f"{path} exists. Pick another name or confirm overwriting it.")
        try:
            result = self._tool(_srv().pbix_save(alias, path, overwrite=overwrite, backup=True))
        except StudioError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise StudioError(str(exc)) from exc
        self._remember(path)
        return result

    def close(self, alias: str, force: bool = False) -> dict:
        return self._tool(_srv().pbix_close(alias, force=force))

    # -- AI assistant (Open WebUI) ----------------------------------------

    @property
    def assistant(self):
        if self._assistant is None:
            from pbix_mcp.assistant import Assistant

            self._assistant = Assistant(self)
        return self._assistant

    def ai(self, action: str, q, b) -> dict:
        from pbix_mcp.assistant import AssistantError

        try:
            if action == "models":
                return {"models": self.assistant.models()}
            if action == "state":
                return cast("dict", self.assistant.state(q.get("alias", "")))
            if action == "send":
                return cast("dict", self.assistant.send(b.get("alias", ""), b.get("model", ""), b.get("message", "")))
            if action == "reset":
                return cast("dict", self.assistant.reset(b.get("alias", "")))
            if action == "stop":
                return cast("dict", self.assistant.stop(b.get("alias", "")))
            if action == "continue":
                return cast("dict", self.assistant.resume(b.get("alias", ""), b.get("model", "")))
        except AssistantError as exc:
            raise StudioError(str(exc)) from exc
        raise StudioError(f"Unknown assistant action {action!r}.")

    # -- background jobs --------------------------------------------------

    def start_job(self, label: str, fn, *args) -> dict:
        import uuid

        job_id = uuid.uuid4().hex[:12]
        self.jobs[job_id] = {"id": job_id, "label": label, "status": "running", "message": "", "result": None}

        def run():
            try:
                self.jobs[job_id]["result"] = _jsonable(fn(*args))
                self.jobs[job_id]["status"] = "done"
            except Exception as exc:  # noqa: BLE001 - reported to the UI
                self.jobs[job_id].update(status="error", message=str(exc))

        threading.Thread(target=run, daemon=True).start()
        return {"job": job_id}

    def job(self, job_id: str) -> dict:
        if job_id not in self.jobs:
            raise StudioError("Unknown job.")
        return self.jobs[job_id]

    # -- data sources -----------------------------------------------------

    def _pg(self, body: dict):
        from pbix_mcp import datasources as ds

        conn = {k: body.get(k) or self.settings.get(f"pg_{k}") for k in ("host", "port", "database", "user")}
        password = body.get("password") or self.settings.secret("pg_password")
        if not conn["host"] or not conn["database"] or not conn["user"]:
            raise StudioError("Fill in the server, database and user.")
        if body.get("remember"):
            self.settings.update({f"pg_{k}": v for k, v in conn.items()} |
                                 ({"pg_password": password} if password else {}))
        return ds.PostgresSource(str(conn["host"]), int(conn["port"] or 5432), str(conn["database"]),
                                 str(conn["user"]), password or "")

    def source(self, kind: str, body: dict) -> dict:
        """Preview a source without changing the report."""
        from pbix_mcp import datasources as ds

        try:
            if kind == "postgres-test":
                return {"version": self._pg(body).test()}
            if kind == "postgres-tables":
                return {"tables": self._pg(body).tables()}
            if kind == "postgres-preview":
                return cast("dict", self._pg(body).run(body.get("sql", ""), max_rows=ds.PREVIEW_ROWS).preview())
            if kind == "excel-sheets":
                return {"sheets": ds.excel_sheets(self._local_path(body.get("path", "")))}
            if kind == "excel-preview":
                return ds.excel_table(self._local_path(body.get("path", "")), body.get("sheet", ""),
                                      max_rows=ds.PREVIEW_ROWS).preview()
            if kind == "enter-preview":
                return ds.entered_table(body.get("columns") or [], body.get("rows") or []).preview()
        except ds.DataSourceError as exc:
            raise StudioError(str(exc)) from exc
        raise StudioError(f"Unknown source action {kind!r}.")

    def _local_path(self, path: str) -> str:
        if self.desktop:
            return os.path.realpath(path)
        try:
            return authoring._inside(self.workspace, path)
        except authoring.WorkspaceError as exc:
            raise StudioError(str(exc)) from exc

    def import_source(self, body: dict) -> dict:
        """Start loading a source into the open report as a new or replaced table."""
        from pbix_mcp import datasources as ds

        alias, kind, table = body.get("alias", ""), body.get("kind", ""), (body.get("table") or "").strip()
        self._info(alias)
        if not table:
            raise StudioError("Name the new table.")

        def load():
            if kind == "postgres":
                data = self._pg(body).run(body.get("sql", ""), max_rows=int(body.get("max_rows") or ds.DEFAULT_MAX_ROWS))
            elif kind == "excel":
                data = ds.excel_table(self._local_path(body.get("path", "")), body.get("sheet", ""))
            elif kind == "enter":
                data = ds.entered_table(body.get("columns") or [], body.get("rows") or [])
            else:
                raise StudioError(f"Unknown source {kind!r}.")
            with self.lock, self.engine_lock:
                result = ds.import_table(alias, table, data)
                _srv()._dax_cache.pop(alias, None)
                self._data_cache.clear()
            return {"message": result.get("message", "").split("\n")[0], "rows": len(data.rows),
                    "truncated": data.truncated, "notes": data.notes,
                    "warnings": result.get("warnings", [])}

        return self.start_job(f"Load {table}", load)

    # -- state ------------------------------------------------------------

    def _info(self, alias: str) -> dict:
        try:
            return cast("dict", _srv()._ensure_open(alias))
        except Exception as exc:  # noqa: BLE001
            raise StudioError(str(exc)) from exc

    def version(self, alias: str) -> str:
        """Changes whenever the layout or the model on disk changes."""
        work = self._info(alias)["work_dir"]
        parts = []
        for rel in ("Report/Layout", "DataModel", "Report/definition"):
            path = os.path.join(work, *rel.split("/"))
            if os.path.isfile(path):
                st = os.stat(path)
                parts.append(f"{st.st_mtime_ns}:{st.st_size}")
            elif os.path.isdir(path):
                parts.append(str(max((os.stat(os.path.join(d, f)).st_mtime_ns
                                      for d, _, fs in os.walk(path) for f in fs), default=0)))
        return "-".join(parts)

    def model_version(self, alias: str) -> str:
        """Changes only when the model does (measures, tables, data): what visual values depend on."""
        path = os.path.join(self._info(alias)["work_dir"], "DataModel")
        try:
            st = os.stat(path)
            return f"{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            return ""

    def state(self, alias: str) -> dict:
        info = self._info(alias)
        layout = _srv()._get_layout(info["work_dir"]) or {}
        from pbix_mcp import studio_style

        theme = studio_style.load_theme(info["work_dir"], layout)
        cv_names = custom_visual_names(info["work_dir"])
        pages = []
        for i, sec in enumerate(layout.get("sections", [])):
            visuals = _with_groups([describe_visual(vc, j, theme)
                                    for j, vc in enumerate(sec.get("visualContainers", []))])
            for v in visuals:
                if v["type"] in cv_names:
                    v["display_type"] = cv_names[v["type"]]
            try:
                sec_config = json.loads(sec.get("config") or "{}")
            except json.JSONDecodeError:
                sec_config = {}
            pages.append({
                "index": i, "name": sec.get("displayName", f"Page {i + 1}"),
                "width": sec.get("width", 1280), "height": sec.get("height", 720),
                "hidden": sec.get("visibility") == 1 or sec_config.get("visibility") == 1, "visuals": visuals,
                "style": studio_style.page_style(theme, sec),
            })
        _, skipped = simple_filters(layout.get("filters"))
        return {
            "alias": alias, "path": os.path.realpath(info["path"]),
            "file": os.path.realpath(info["path"]) if self.desktop else os.path.relpath(info["path"], self.workspace),
            "modified": bool(info.get("modified")), "version": self.version(alias),
            "model_version": self.model_version(alias), "pages": pages,
            "report_filters": authoring.active_report_filters(layout), "unapplied_filters": skipped,
            "theme": {"dataColors": theme.get("dataColors"), "textClasses": theme.get("textClasses"),
                      "name": theme.get("name", ""), "good": theme.get("good"), "bad": theme.get("bad"),
                      "neutral": theme.get("neutral")},
        }

    def fields(self, alias: str) -> dict:
        idx = authoring.model_fields(self._info(alias))
        tables = []
        for low, real in sorted(idx.tables.items(), key=lambda kv: kv[1].lower()):
            cols = [{"name": c, "type": t, "hidden": (real, c) in idx.hidden}
                    for c, t in sorted(idx.columns.get(low, {}).values(), key=lambda ct: ct[0].lower())]
            meas = sorted((m for m, home in idx.measures.values() if home == real), key=str.lower)
            if cols or meas:
                tables.append({"name": real, "columns": cols, "measures": meas})
        return {"tables": tables}

    def measure(self, alias: str, name: str) -> dict:
        info = self._info(alias)
        from pbix_mcp.formats.model_reader import ModelReader

        for row in ModelReader(info["path"], work_dir=info["work_dir"]).dax_measures:
            if row["Name"].lower() == name.lower():
                return {"name": row["Name"], "table": row["TableName"], "expression": row["Expression"] or "",
                        "format": row.get("FormatString") or "", "description": row.get("Description") or ""}
        raise StudioError(f"No measure named [{name}].")

    # -- edits ------------------------------------------------------------

    @staticmethod
    def _tool(raw: str) -> dict:
        result = json.loads(raw)
        if not result.get("success"):
            raise StudioError(result.get("message") or "The change failed.")
        return cast("dict", result)

    def save_measure(self, alias: str, body: dict) -> dict:
        with self.lock, self.engine_lock:
            if body.get("mode") == "add":
                result = self._tool(authoring.pbix_add_measure(
                    alias, body.get("table", ""), body.get("name", ""), body.get("expression", ""),
                    body.get("format", ""), body.get("description", "")))
            else:
                result = self._tool(authoring.pbix_update_measure(
                    alias, body.get("name", ""), body.get("expression", ""), body.get("format", "")))
            self._data_cache.clear()
            return result

    def validate(self, alias: str, expression: str) -> dict:
        errors, warnings = authoring.validate_dax(expression, authoring.model_fields(self._info(alias)))
        return {"errors": errors, "warnings": warnings}

    def move(self, alias: str, page: int, index: int, box: dict) -> dict:
        with self.lock:
            info = self._info(alias)
            layout = _srv()._get_layout(info["work_dir"])
            sec = layout["sections"][page]
            bottom = box["y"] + box["height"]
            if bottom > sec.get("height", 720):
                sec["height"] = int(bottom + 20)
                _srv()._set_layout(info["work_dir"], layout)
            return self._tool(_srv().pbix_move_visual(
                alias, str(page), index, x=float(box["x"]), y=float(box["y"]),
                width=float(box["width"]), height=float(box["height"])))

    def delete(self, alias: str, page: int, index: int) -> dict:
        with self.lock:
            return self._tool(_srv().pbix_remove_visual(alias, page, index))

    def add_visual(self, alias: str, page: int, body: dict) -> dict:
        with self.lock:
            return self._tool(authoring.pbix_add_chart(
                alias, page, body.get("chart", ""), values=body.get("values") or [],
                category=body.get("category", ""), legend=body.get("legend", ""), title=body.get("title", ""),
                x=int(body.get("x", -1)), y=int(body.get("y", -1)),
                width=int(body.get("width", 0)), height=int(body.get("height", 0)),
                references=body.get("references") or None))

    def add_page(self, alias: str, name: str) -> dict:
        with self.lock:
            return self._tool(_srv().pbix_add_page(alias, name or "New page"))

    # -- model ------------------------------------------------------------

    def theme(self, alias: str) -> dict:
        """The report's effective theme (base theme with the custom theme over it)."""
        from pbix_mcp import studio_style

        info = self._info(alias)
        return studio_style.load_theme(info["work_dir"], _srv()._get_layout(info["work_dir"]) or {})

    def model(self, alias: str) -> dict:
        info = self._info(alias)
        from pbix_mcp.formats.model_reader import ModelReader

        reader = ModelReader(info["path"], work_dir=info["work_dir"])
        stats = {r["TableName"]: r.get("RowCount") for r in reader.statistics}
        calc_tables = {r["TableName"] for r in reader._query_metadata(
            "SELECT t.Name AS TableName FROM [Table] t JOIN Partition p ON p.TableID = t.ID WHERE p.Type = 2")}
        cols = reader._query_metadata(
            """SELECT t.Name AS tbl, COALESCE(c.ExplicitName, c.InferredName) AS col, c.Type AS type,
                      c.IsHidden AS hidden, c.FormatString AS fmt, c.SummarizeBy AS summarize,
                      c.ExplicitDataType AS edt, c.InferredDataType AS idt, c.Expression AS expr,
                      COALESCE(s.ExplicitName, s.InferredName) AS sort_by
               FROM [Column] c JOIN [Table] t ON t.ID = c.TableID LEFT JOIN [Column] s ON s.ID = c.SortByColumnID
               WHERE t.ModelID = 1 AND c.Type <> 3 AND t.Name NOT LIKE 'H$%' AND t.Name NOT LIKE 'R$%'
                 AND t.Name NOT LIKE 'U$%' AND t.Name NOT LIKE 'LocalDateTable%'
                 AND t.Name NOT LIKE 'DateTableTemplate%'""")
        amo = {2: "Text", 6: "Whole number", 8: "Decimal", 9: "Date/time", 10: "Fixed decimal", 11: "True/false"}
        tables: dict[str, dict] = {}
        for c in cols:
            t = tables.setdefault(c["tbl"], {"name": c["tbl"], "rows": stats.get(c["tbl"]),
                                             "calculated": c["tbl"] in calc_tables, "columns": []})
            t["columns"].append({"name": c["col"], "calculated": c["type"] == 2, "hidden": bool(c["hidden"]),
                                 "format": c["fmt"] or "", "summarize_by": c["summarize"],
                                 "type": amo.get(c["edt"] if c["edt"] in amo else c["idt"], "Text"),
                                 "expression": c["expr"] or "", "sort_by": c["sort_by"] or ""})
        rels = [{"from": f"{r['FromTableName']}[{r['FromColumnName']}]", "to": f"{r['ToTableName']}[{r['ToColumnName']}]",
                 "active": bool(r.get("IsActive")), "both": r.get("CrossFilteringBehavior") == 2}
                for r in reader.relationships
                if not str(r["FromTableName"]).startswith(("LocalDateTable", "DateTableTemplate"))]
        return {"tables": sorted(tables.values(), key=lambda t: t["name"].lower()), "relationships": rels}

    def model_edit(self, alias: str, kind: str, body: dict) -> dict:
        """Start an in-place calculated table / column / relationship edit."""
        self._info(alias)
        calls = {
            "calc-table": lambda: authoring.pbix_add_calculated_table(alias, body.get("name", ""),
                                                                      body.get("expression", "")),
            "calc-column": lambda: authoring.pbix_add_calculated_column(alias, body.get("table", ""),
                                                                        body.get("name", ""),
                                                                        body.get("expression", "")),
            "relationship": lambda: authoring.pbix_add_relationship(alias, body.get("from", ""), body.get("to", ""),
                                                                    bool(body.get("both"))),
        }
        if kind not in calls:
            raise StudioError(f"Unknown model edit {kind!r}.")

        def run():
            with self.lock, self.engine_lock:
                result = json.loads(calls[kind]())
                self._data_cache.clear()
            if not result.get("success"):
                raise StudioError(result.get("message") or "The change failed.")
            return {"message": result["message"]}

        return self.start_job(kind, run)

    def column_props(self, alias: str, body: dict) -> dict:
        table, column = body.get("table", ""), body.get("column", "")
        changes = []
        with self.lock:
            for key, prop in (("format", "FormatString"), ("description", "Description")):
                if key in body:
                    changes.append(self._tool(_srv().pbix_datamodel_modify_column(alias, table, column, prop,
                                                                                    str(body[key] or "")))["message"])
            if "hidden" in body:
                changes.append(self._tool(_srv().pbix_datamodel_modify_column(
                    alias, table, column, "IsHidden", "1" if body["hidden"] else "0"))["message"])
            if "summarize_by" in body:
                changes.append(self._tool(_srv().pbix_datamodel_modify_column(
                    alias, table, column, "SummarizeBy", str(int(body["summarize_by"]))))["message"])
            if "sort_by" in body:
                changes.append(self._tool(_srv().pbix_set_sort_by_column(alias, table, column,
                                                                         body.get("sort_by") or ""))["message"])
            self._data_cache.clear()
        return {"message": f"{len(changes)} propert{'y' if len(changes) == 1 else 'ies'} updated."}

    def format_visual(self, alias: str, page: int, index: int, fmt: dict) -> dict:
        with self.lock:
            return self._tool(_srv().pbix_format_visual(alias, page, index, json.dumps(fmt)))

    def copy_format(self, alias: str, page: int, source: int, targets: list[int]) -> dict:
        """Format painter: copy a visual's formatting onto others.

        Container formatting (title, background, border, shadow, header) is
        copied between any visuals; visual-specific formatting (axes, labels,
        legend, colours) only between visuals of the same type. A slicer's
        selection ("general") is never copied.
        """
        with self.lock:
            info = self._info(alias)
            layout = _srv()._get_layout(info["work_dir"])
            containers = layout["sections"][page]["visualContainers"]
            src = json.loads(containers[source]["config"]).get("singleVisual", {})
            copied = 0
            for i in targets:
                if i == source:
                    continue
                cfg = json.loads(containers[i]["config"])
                sv = cfg.get("singleVisual")
                if sv is None:
                    continue
                if "vcObjects" in src:
                    sv["vcObjects"] = json.loads(json.dumps(src["vcObjects"]))
                if sv.get("visualType") == src.get("visualType"):
                    keep = (sv.get("objects") or {}).get("general")
                    sv["objects"] = {k: v for k, v in json.loads(json.dumps(src.get("objects") or {})).items()
                                     if k != "general"}
                    if keep is not None:
                        sv["objects"]["general"] = keep
                containers[i]["config"] = json.dumps(cfg, ensure_ascii=False)
                copied += 1
            _srv()._set_layout(info["work_dir"], layout)
            info["modified"] = True
        return {"message": f"Formatting copied to {copied} visual{'s' if copied != 1 else ''}."}

    # -- data -------------------------------------------------------------

    def _data_key(self, alias: str, info: dict, layout: dict, sec: dict, container: dict) -> tuple:
        """What a visual's numbers depend on: the model, its binding, and the filters.

        Moving or resizing a visual changes none of these, so it never
        triggers a recomputation.
        """
        import hashlib

        def binding(vc: dict) -> dict:
            try:
                single = json.loads(vc.get("config") or "{}").get("singleVisual") or {}
            except json.JSONDecodeError:
                return {}
            return {k: single.get(k) for k in ("visualType", "projections", "prototypeQuery", "objects")}

        dm = os.stat(os.path.join(info["work_dir"], "DataModel"))
        slicers = [binding(vc) for vc in sec.get("visualContainers", []) if '"slicer"' in (vc.get("config") or "")]
        blob = json.dumps([binding(container), layout.get("filters"), sec.get("filters"), slicers],
                          sort_keys=True, default=str)
        return alias, dm.st_mtime_ns, dm.st_size, hashlib.sha1(blob.encode()).hexdigest()

    def visual_data(self, alias: str, page: int, index: int) -> dict:
        """Compute what a native visual shows, cached by binding and filters."""
        info = self._info(alias)
        layout = _srv()._get_layout(info["work_dir"])
        sections = layout.get("sections", [])
        if not 0 <= page < len(sections) or not 0 <= index < len(sections[page].get("visualContainers", [])):
            raise StudioError("That visual no longer exists; reload the page.")
        sec = sections[page]
        container = sec["visualContainers"][index]
        key = self._data_key(alias, info, layout, sec, container)
        if key in self._data_cache:
            return self._data_cache[key]
        with self.engine_lock:
            if key in self._data_cache:
                return self._data_cache[key]
            vis = describe_visual(container, index)
            try:
                data = self._compute(alias, page, vis, layout, sec)
            except StudioError as exc:
                data = {"kind": "message", "text": str(exc)}
            except Exception as exc:  # noqa: BLE001 - one visual must not break the page
                data = {"kind": "message", "text": f"Could not compute: {exc}"[:300]}
            data = _jsonable(data)
            self._data_cache[key] = data
            return cast("dict", data)

    def _base_filters(self, alias: str, page: int, layout: dict, sec: dict) -> tuple[dict, list[str]]:
        srv = _srv()
        ctx = srv._get_dax_context(alias)
        report, skipped = simple_filters(layout.get("filters"))
        page_flt, page_skipped = simple_filters(sec.get("filters"))
        try:
            slicers = srv._resolve_default_filters(ctx, page) or {}
        except Exception:  # noqa: BLE001
            slicers = {}
        return {**report, **page_flt, **slicers}, skipped + page_skipped

    def _temp_measures(self, ctx: dict, fields: list[dict]) -> dict[int, str]:
        """Register engine-only measures for aggregated columns; return id -> name."""
        names = {}
        for i, fld in enumerate(fields):
            if fld["kind"] == "agg":
                fn = _AGG_DAX.get(fld.get("function"))
                if not fn:
                    raise StudioError(f"Unsupported aggregation in {fld['label']}.")
                self._temp_seq += 1
                name = f"__studio_{self._temp_seq}"
                table = fld["table"].replace("'", "''")
                ctx["measure_defs"][name] = f"{fn}('{table}'[{fld['name'].replace(']', ']]')}])"
                ctx.setdefault("measure_tables", {})[name] = fld["table"]
                names[i] = name
            elif fld["kind"] == "measure":
                names[i] = fld["name"]
        return names

    def _column_ref(self, ctx: dict, fld: dict) -> str:
        """``Table.Column`` for a grouping field, resolving date-hierarchy levels."""
        table = ctx["tables"].get(fld["table"])
        if not table:
            raise StudioError(f"Table '{fld['table']}' has no data in this file.")
        if fld["name"] not in table["columns"]:
            raise StudioError(f"{fld['label']} cannot be grouped here.")
        return f"{fld['table']}.{fld['name']}"

    def _grouped(self, alias: str, measures: list[str], group_by: str, filters: dict) -> list[dict]:
        result = json.loads(_srv().pbix_evaluate_dax_grouped(
            alias, ",".join(measures), group_by, filter_context=json.dumps(_jsonable(filters)) if filters else "",
            max_groups=3500))
        if not result.get("success"):
            raise StudioError(result.get("message", "Evaluation failed.").split("\n")[0])
        return cast("list[dict]", result["data"]["groups"])

    def _scalar(self, alias: str, measures: list[str], filters: dict) -> list[Any]:
        result = json.loads(_srv().pbix_evaluate_dax(
            alias, ",".join(measures), filter_context=json.dumps(_jsonable(filters)) if filters else "",
            apply_default_filters=False))
        if not result.get("success"):
            raise StudioError(result.get("message", "Evaluation failed.").split("\n")[0])
        by_name = {r["name"]: r.get("value") for r in result.get("results", [])}
        return [by_name.get(m) for m in measures]

    def _distinct(self, ctx: dict, ref: str, limit: int) -> list[Any]:
        table, column = ref.split(".", 1)
        tbl = ctx["tables"][table]
        idx = tbl["columns"].index(column)
        values = list(dict.fromkeys(row[idx] for row in tbl["rows"]))
        values.sort(key=lambda v: (v is None, str(type(v)), v if v is not None else 0))
        return values[:limit]

    def _compute(self, alias: str, page: int, vis: dict, layout: dict, sec: dict) -> dict:
        vtype = vis["type"]
        if vtype == "textbox":
            return {"kind": "textbox"}
        if not vis["renderable"]:
            return {"kind": "placeholder"}
        fields = vis["fields"]
        if not fields:
            return {"kind": "message", "text": "No fields bound."}
        srv = _srv()
        ctx = srv._get_dax_context(alias)
        idx = authoring.model_fields(self._info(alias))
        filters, skipped = self._base_filters(alias, page, layout, sec)
        names = self._temp_measures(ctx, fields)
        try:
            out = self._compute_kind(alias, ctx, idx, vis, fields, names, filters)
        finally:
            for name in names.values():
                if name.startswith("__studio_"):
                    ctx["measure_defs"].pop(name, None)
                    ctx.get("measure_tables", {}).pop(name, None)
        out["skipped_filters"] = skipped
        return out

    def _kpi(self, alias, ctx, vis, fields, names, filters, fmt) -> dict:
        """Built-in KPI: the indicator and goal at the latest trend point, and the trend."""
        by_role = {f["role"]: (i, f) for i, f in enumerate(fields)}
        ind = by_role.get("Indicator")
        if ind is None or ind[0] not in names:
            return {"kind": "message", "text": "The KPI has no indicator."}
        goal = by_role.get("Goal") if by_role.get("Goal") and by_role["Goal"][0] in names else None
        measures = [names[ind[0]]] + ([names[goal[0]]] if goal else [])
        trend_f = by_role.get("TrendLine")
        out: dict = {"kind": "kpi", "label": ind[1]["label"].strip("[]"), "format": fmt(ind[1]),
                     "goal_label": goal[1]["label"].strip("[]") if goal else "", "trend": []}
        if trend_f is None or trend_f[1]["kind"] not in ("column", "level"):
            vals = self._scalar(alias, measures, filters)
            out.update(value=vals[0], goal=vals[1] if goal else None)
            return out
        rows = self._grouped(alias, measures, self._column_ref(ctx, trend_f[1]), filters)
        key = trend_f[1]["name"]
        points = [(r["key"].get(key), r["values"].get(measures[0]),
                   r["values"].get(measures[1]) if goal else None) for r in rows]
        points = [p for p in points if p[1] is not None]
        points.sort(key=lambda p: (p[0] is None, str(type(p[0])), p[0] if p[0] is not None else 0))
        out["trend"] = [p[1] for p in points][-60:]
        if points:
            out.update(value=points[-1][1], goal=points[-1][2], at=points[-1][0])
        else:
            out.update(value=None, goal=None)
        return out

    def _compute_kind(self, alias, ctx, idx, vis, fields, names, filters) -> dict:
        vtype = vis["type"]
        values = [(i, f) for i, f in enumerate(fields) if i in names]
        groups = [f for f in fields if f["kind"] in ("column", "level")]

        def fmt(f):
            return idx.formats.get(f["name"].lower(), "") if f["kind"] == "measure" else ""

        if vtype == "kpi":
            return self._kpi(alias, ctx, vis, fields, names, filters, fmt)

        if vtype in CARD_TYPES or (not groups and vtype != "slicer"):
            if not values:
                return {"kind": "message", "text": "Nothing to show."}
            vals = self._scalar(alias, [names[i] for i, _ in values], filters)
            out = {"kind": "card", "items": [{"label": f["label"].strip("[]") if f["kind"] == "measure"
                                              else f["label"], "value": v, "format": fmt(f)}
                                             for (_, f), v in zip(values, vals)]}
            refs = vis.get("references") or []
            if refs:
                ref_vals = self._scalar(alias, [r["name"] for r in refs], filters)
                out["references"] = [{"label": r["name"], "value": v, "format": fmt(r)}
                                     for r, v in zip(refs, ref_vals)]
            return out

        if vtype == "slicer":
            ref = self._column_ref(ctx, groups[0])
            col_type = idx.columns.get(groups[0]["table"].lower(), {}).get(groups[0]["name"].lower(), ("", ""))[1]
            if col_type == "DateTime":
                values = [v for v in self._distinct(ctx, ref, 10 ** 7) if v is not None]
                return {"kind": "slicer", "field": groups[0]["name"], "range": True,
                        "min": values[0] if values else None, "max": values[-1] if values else None,
                        "selected": filters.get(ref)}
            return {"kind": "slicer", "field": groups[0]["name"], "values": self._distinct(ctx, ref, MAX_ROWS),
                    "selected": filters.get(ref)}

        measure_names = [names[i] for i, _ in values]
        value_fields = [f for _, f in values]

        if vtype in ("tableEx", "table"):
            tables = {g["table"] for g in groups}
            if len(tables) > 1:
                raise StudioError("Preview needs the table's columns to come from one table.")
            refs = [self._column_ref(ctx, g) for g in groups]
            if measure_names:
                rows = self._grouped(alias, measure_names, ",".join(refs), filters)
                out_rows = [[r["key"].get(g["name"]) for g in groups] + [r["values"].get(m) for m in measure_names]
                            for r in rows if any(r["values"].get(m) is not None for m in measure_names)]
            else:
                tbl = ctx["tables"][groups[0]["table"]]
                cols = [tbl["columns"].index(g["name"]) for g in groups]
                uniq = list(dict.fromkeys(tuple(row[c] for c in cols) for row in tbl["rows"]))
                out_rows = [list(r) for r in uniq]
            return {"kind": "table", "groups": len(groups), "columns": [g["name"] for g in groups] + [f["label"].strip("[]")
                                                                              for f in value_fields],
                    "formats": [""] * len(groups) + [fmt(f) for f in value_fields],
                    "rows": out_rows[:MAX_ROWS], "truncated": len(out_rows) > MAX_ROWS}

        if not measure_names:
            return {"kind": "message", "text": "Add a measure to preview this visual."}

        if vtype in ("pivotTable", "matrix"):
            rows_f = [g for g in groups if g["role"] == "Rows"]
            cols_f = [g for g in groups if g["role"] == "Columns"]
            if not rows_f:
                rows_f, cols_f = cols_f[:1], []
            row_ref = self._column_ref(ctx, rows_f[0])
            col_vals = [None]
            col_ref = None
            if cols_f:
                col_ref = self._column_ref(ctx, cols_f[0])
                col_vals = [v for v in self._distinct(ctx, col_ref, MAX_MATRIX_COLUMNS + 1) if v is not None]
                col_vals = col_vals[:MAX_MATRIX_COLUMNS]
            cells: dict = {}
            row_keys: list = []
            for cv in col_vals:
                flt = dict(filters)
                if col_ref:
                    flt[col_ref] = [cv]
                for r in self._grouped(alias, measure_names, row_ref, flt):
                    key = r["key"].get(rows_f[0]["name"])
                    if any(r["values"].get(m) is not None for m in measure_names):
                        if key not in cells:
                            row_keys.append(key)
                        cells.setdefault(key, {})[cv] = [r["values"].get(m) for m in measure_names]
            columns = []
            for cv in col_vals:
                for f in value_fields:
                    label = f["label"].strip("[]")
                    # one measure: the column value alone is the header, as in Power BI
                    columns.append(label if cv is None else str(cv) if len(value_fields) == 1 else f"{cv} · {label}")
            grid = [[k] + [v for cv in col_vals for v in (cells.get(k, {}).get(cv) or [None] * len(measure_names))]
                    for k in row_keys]
            return {"kind": "table", "groups": 1, "columns": [rows_f[0]["name"]] + columns,
                    "formats": [""] + [fmt(f) for _ in col_vals for f in value_fields],
                    "rows": grid[:MAX_ROWS], "truncated": len(grid) > MAX_ROWS,
                    "note": ("Only the first row and column fields are previewed."
                             if len([g for g in groups if g["role"] == "Rows"]) > 1 or len(cols_f) > 1 else "")}

        # Charts.
        cat_f = [g for g in groups if g["role"] in ("Category", "Axis", "Group")]
        series_f = [g for g in groups if g["role"] in ("Series", "Legend")]
        if not cat_f:
            cat_f = groups[:1]
        cat_ref = self._column_ref(ctx, cat_f[0])
        cat_name = cat_f[0]["name"]
        series: list[dict] = []
        categories: list = []
        # Combo charts: "Y" measures are columns, "Y2" measures a line on a second axis.
        combo = vtype in ("lineClusteredColumnComboChart", "lineStackedColumnComboChart")
        on_y2 = [combo and f.get("role") == "Y2" for f in value_fields]
        if series_f:
            ser_ref = self._column_ref(ctx, series_f[0])
            main = next((m for m, y2 in zip(measure_names, on_y2) if not y2), measure_names[0])
            per: dict = {}
            for sv in [v for v in self._distinct(ctx, ser_ref, MAX_SERIES + 1) if v is not None][:MAX_SERIES]:
                flt = {**filters, ser_ref: [sv]}
                by_cat = {r["key"].get(cat_name): r["values"].get(main)
                           for r in self._grouped(alias, [main], cat_ref, flt)}
                per[sv] = by_cat
                for k, v in by_cat.items():
                    if v is not None and k not in categories:
                        categories.append(k)
            series = [{"name": str(sv), "values": [vals.get(k) for k in categories]} for sv, vals in per.items()]
            lines = [(f, m) for f, m, y2 in zip(value_fields, measure_names, on_y2) if y2]
            if lines:
                by_key = {r["key"].get(cat_name): r["values"]
                          for r in self._grouped(alias, [m for _, m in lines], cat_ref, filters)}
                series += [{"name": f["label"].strip("[]"), "axis": "y2",
                            "values": [(by_key.get(k) or {}).get(m) for k in categories]} for f, m in lines]
        else:
            rows = [r for r in self._grouped(alias, measure_names, cat_ref, filters)
                    if any(r["values"].get(m) is not None for m in measure_names)]
            categories = [r["key"].get(cat_name) for r in rows]
            series = [{"name": f["label"].strip("[]"), "values": [r["values"].get(m) for r in rows],
                       **({"axis": "y2"} if y2 else {})}
                      for f, m, y2 in zip(value_fields, measure_names, on_y2)]

        order = self._chart_order(vis, vtype, idx, cat_f[0], categories, series, value_fields)
        truncated = len(order) > MAX_CATEGORIES
        order = order[:MAX_CATEGORIES]
        y2_fields = [f for f, y2 in zip(value_fields, on_y2) if y2]
        return {"kind": "chart", "type": vtype, "categories": [categories[i] for i in order],
                "series": [{**s, "values": [s["values"][i] for i in order]} for s in series],
                "format": fmt(next((f for f, y2 in zip(value_fields, on_y2) if not y2), value_fields[0])),
                "format2": fmt(y2_fields[0]) if y2_fields else "", "truncated": truncated}

    @staticmethod
    def _chart_order(vis: dict, vtype: str, idx, cat_field: dict, categories: list, series: list,
                     value_fields: list) -> list[int]:
        """Category order: the visual's own OrderBy when it has one, else Power BI's default."""
        def by_category(i: int):
            c = categories[i]
            return (c is None, 0 if isinstance(c, (int, float)) else 1,
                    c if isinstance(c, (int, float)) else str(c))

        def by_value(values: list):
            return lambda i: (values[i] is None, -(values[i] or 0) if isinstance(values[i], (int, float)) else 0)

        order = list(range(len(categories)))
        spec = (vis.get("sort") or [None])[0]
        if spec:
            same = lambda f: f.get("name") == spec.get("name") and (  # noqa: E731
                f.get("kind") == spec.get("kind") or {f.get("kind"), spec.get("kind")} <= {"column", "level"})
            if same(cat_field):
                order.sort(key=by_category, reverse=spec["dir"] == "desc")
                if spec["dir"] == "desc":  # keep blanks last either way
                    order.sort(key=lambda i: categories[i] is None)
                return order
            for k, f in enumerate(value_fields):
                if same(f) and k < len(series):
                    # with a legend, Power BI sorts by the measure's total over the series
                    vals = ([sum(v or 0 for v in col) for col in zip(*(s["values"] for s in series))]
                            if len(series) > len(value_fields) else series[k]["values"])
                    key = by_value(vals)
                    order.sort(key=key)
                    if spec["dir"] == "asc":
                        order.sort(key=lambda i: (vals[i] is None, vals[i] if isinstance(vals[i], (int, float)) else 0))
                    return order
        cat_type = idx.columns.get(cat_field["table"].lower(), {}).get(cat_field["name"].lower(), ("", ""))[1]
        if cat_type in ("DateTime", "Int64", "Double", "Decimal") or vtype in (
                "lineChart", "areaChart", "stackedAreaChart") or cat_field.get("kind") == "level":
            order.sort(key=by_category)
        elif series:
            order.sort(key=by_value(series[0]["values"]))
        return order


# ---------------------------------------------------------------------------
# HTTP app
# ---------------------------------------------------------------------------

class LocalOnlyMiddleware:
    """Refuse requests a web page on another site could make.

    The Studio API changes and saves reports. Without this, any site open in
    the user's browser could POST to it (a text/plain "simple" request needs no
    CORS preflight) and, through DNS rebinding, read report data. Three checks,
    on every HTTP request:

    * the Host header must be one this server answers as (DNS rebinding);
    * an Origin header, when present, must be one of those hosts;
    * a POST to the Studio API must be application/json, which a cross-site
      page cannot send without a preflight that this server never approves.
    """

    def __init__(self, app, allowed_hosts: list[str]) -> None:
        self.app = app
        self.hosts = {h.lower() for h in allowed_hosts}
        self.origins = {f"http://{h}" for h in self.hosts} | {f"https://{h}" for h in self.hosts}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        host = headers.get(b"host", b"").decode("latin-1").lower()
        origin = headers.get(b"origin", b"").decode("latin-1").lower()
        ctype = headers.get(b"content-type", b"").decode("latin-1").split(";")[0].strip().lower()
        reason = ""
        if self.hosts and host not in self.hosts:
            reason = "host not allowed"
        elif origin and origin != "null" and origin not in self.origins:
            reason = "cross-site request refused"
        elif origin == "null":
            reason = "cross-site request refused"
        elif scope.get("method") == "POST" and scope.get("path", "").startswith("/api/") and ctype != "application/json":
            reason = "send JSON with Content-Type: application/json"
        if not reason:
            await self.app(scope, receive, send)
            return
        status = 415 if reason.startswith("send JSON") else 403
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": reason.encode()})


def build_studio_routes(studio: Studio):
    """Starlette routes for the studio UI and API."""
    from starlette.requests import Request
    from starlette.responses import FileResponse, JSONResponse, RedirectResponse
    from starlette.routing import Mount, Route
    from starlette.staticfiles import StaticFiles

    def endpoint(fn):
        async def handler(request: Request):
            from starlette.concurrency import run_in_threadpool

            body = {}
            if request.method == "POST":
                try:
                    body = await request.json()
                except json.JSONDecodeError:
                    body = {}
            try:
                return JSONResponse(await run_in_threadpool(fn, request.query_params, body))
            except StudioError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            except Exception as exc:  # noqa: BLE001
                return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
        return handler

    def endpoint_kind(fn):
        async def handler(request: Request):
            kind = request.path_params["kind"]
            return await endpoint(lambda q, b: fn(kind, b))(request)
        return handler

    def q_int(q, name):
        try:
            return int(q[name])
        except (KeyError, ValueError) as exc:
            raise StudioError(f"Missing or invalid '{name}'.") from exc

    async def index(request: Request):
        return FileResponse(os.path.join(STATIC_DIR, "index.html"))

    async def root(request: Request):
        return RedirectResponse("/studio")

    return [
        Route("/", root),
        Route("/studio", index),
        Mount("/studio/static", StaticFiles(directory=STATIC_DIR), name="studio-static"),
        Route("/api/files", endpoint(lambda q, b: studio.files())),
        Route("/api/open", endpoint(lambda q, b: studio.open(b.get("file", ""))), methods=["POST"]),
        Route("/api/save", endpoint(lambda q, b: studio.save(b.get("alias", ""), b.get("file", ""),
                                                             bool(b.get("overwrite")))), methods=["POST"]),
        Route("/api/state", endpoint(lambda q, b: studio.state(q.get("alias", "")))),
        Route("/api/version", endpoint(lambda q, b: {"version": studio.version(q.get("alias", ""))})),
        Route("/api/fields", endpoint(lambda q, b: studio.fields(q.get("alias", "")))),
        Route("/api/measure", endpoint(lambda q, b: studio.measure(q.get("alias", ""), q.get("name", "")))),
        Route("/api/measure", endpoint(lambda q, b: studio.save_measure(b.get("alias", ""), b)),
              methods=["POST"], name="save-measure"),
        Route("/api/validate", endpoint(lambda q, b: studio.validate(b.get("alias", ""), b.get("expression", ""))),
              methods=["POST"]),
        Route("/api/data", endpoint(lambda q, b: studio.visual_data(q.get("alias", ""), q_int(q, "page"),
                                                                    q_int(q, "index")))),
        Route("/api/visual/move", endpoint(lambda q, b: studio.move(b["alias"], int(b["page"]), int(b["index"]),
                                                                    b["box"])), methods=["POST"]),
        Route("/api/visual/delete", endpoint(lambda q, b: studio.delete(b["alias"], int(b["page"]),
                                                                        int(b["index"]))), methods=["POST"]),
        Route("/api/visual/add", endpoint(lambda q, b: studio.add_visual(b["alias"], int(b["page"]), b)),
              methods=["POST"]),
        Route("/api/page/add", endpoint(lambda q, b: studio.add_page(b["alias"], b.get("name", ""))),
              methods=["POST"]),
        Route("/api/close", endpoint(lambda q, b: studio.close(b.get("alias", ""), bool(b.get("force")))),
              methods=["POST"]),
        Route("/api/source/import", endpoint(lambda q, b: studio.import_source(b)), methods=["POST"]),
        Route("/api/source/{kind}", endpoint_kind(studio.source), methods=["POST"]),
        Route("/api/job", endpoint(lambda q, b: studio.job(q.get("id", "")))),
        Route("/api/model", endpoint(lambda q, b: studio.model(q.get("alias", "")))),
        Route("/api/ai/models", endpoint(lambda q, b: studio.ai("models", q, b))),
        Route("/api/ai/state", endpoint(lambda q, b: studio.ai("state", q, b))),
        Route("/api/ai/{kind}", endpoint_kind(lambda kind, b: studio.ai(kind, {}, b)), methods=["POST"]),
        Route("/api/theme", endpoint(lambda q, b: studio.theme(q.get("alias", "")))),
        Route("/api/model/column", endpoint(lambda q, b: studio.column_props(b.get("alias", ""), b)),
              methods=["POST"]),
        Route("/api/model/{kind}", endpoint_kind(lambda kind, b: studio.model_edit(b.get("alias", ""), kind, b)),
              methods=["POST"]),
        Route("/api/visual/format", endpoint(lambda q, b: studio.format_visual(
            b["alias"], int(b["page"]), int(b["index"]), b.get("format") or {})), methods=["POST"]),
        Route("/api/visual/copy-format", endpoint(lambda q, b: studio.copy_format(
            b["alias"], int(b["page"]), int(b["source"]), [int(i) for i in b.get("targets") or []])),
              methods=["POST"]),
        Route("/api/settings", endpoint(lambda q, b: studio.settings.public())),
        Route("/api/settings", endpoint(lambda q, b: (studio.settings.update(b), studio.settings.public())[1]),
              methods=["POST"], name="save-settings"),
    ]
