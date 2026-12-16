"""Get Data for local .pbix editing: PostgreSQL, Excel sheets and "Enter data".

Each source gives a preview (columns with types and the first rows) and an
import: the rows are written into the model, like Power BI Desktop's Load, and
the table's Power Query (M) is the same shape Desktop writes, so Refresh in
Power BI Desktop (Report Server) re-reads the source:

* PostgreSQL native SQL, the shape the bank's reports use::

      let
          Source = Value.NativeQuery(PostgreSQL.Database("host:5432", "dwh"), "SELECT ...", null,
              [EnableFolding=true]),
          #"Changed Type" = Table.TransformColumnTypes(Source,{{"d", type date}})
      in
          #"Changed Type"

* Excel: ``Excel.Workbook(File.Contents(path))`` -> sheet -> promoted headers -> types.
* Enter data: rows embedded as Deflate-compressed JSON, like Desktop's "Enter data".

Database passwords are used for the query and never written into the file; the
M code holds only server, database and SQL, as Desktop's does.
"""

from __future__ import annotations

import base64
import datetime as dt
import decimal
import json
import os
import zlib
from dataclasses import dataclass, field
from typing import Any, cast

PREVIEW_ROWS = 200
DEFAULT_MAX_ROWS = 2_000_000

# pbix-mcp column types -> Power Query type expressions.
M_TYPES = {
    "String": "type text", "Int64": "Int64.Type", "Double": "type number", "Decimal": "Currency.Type",
    "DateTime": "type datetime", "Date": "type date", "Boolean": "type logical",
}

# PostgreSQL type OIDs (pg_type) -> pbix-mcp types.
_PG_TYPES = {
    16: "Boolean", 20: "Int64", 21: "Int64", 23: "Int64", 26: "Int64",
    700: "Double", 701: "Double", 1700: "Double", 790: "Decimal",
    1082: "Date", 1114: "DateTime", 1184: "DateTime",
}


class DataSourceError(RuntimeError):
    """A source could not be read; the message is meant for the user."""


@dataclass
class Column:
    name: str
    type: str  # String, Int64, Double, Decimal, DateTime, Date, Boolean


@dataclass
class TableData:
    columns: list[Column]
    rows: list[list[Any]]
    truncated: bool = False
    m: str = ""
    notes: list[str] = field(default_factory=list)

    def preview(self) -> dict:
        return {"columns": [c.__dict__ for c in self.columns], "rows": [[_json_value(v) for v in r]
                for r in self.rows[:PREVIEW_ROWS]], "row_count": len(self.rows), "truncated": self.truncated,
                "m": self.m, "notes": self.notes}


def _json_value(v: Any) -> Any:
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return "<binary>"
    return v


# ---------------------------------------------------------------------------
# M helpers
# ---------------------------------------------------------------------------

def m_string(text: str) -> str:
    """A Power Query text literal: quotes doubled, control characters escaped as Desktop does."""
    out = text.replace('"', '""').replace("\r\n", "#(cr,lf)").replace("\n", "#(lf)").replace("\r", "#(cr)")
    return '"' + out.replace("\t", "#(tab)") + '"'


def m_name(name: str) -> str:
    """A step or field name, quoted when it is not a plain identifier."""
    return name if name.replace("_", "a").isalnum() and not name[0].isdigit() else "#" + m_string(name)


def _type_list(columns: list[Column]) -> str:
    return "{" + ", ".join("{" + m_string(c.name) + ", " + M_TYPES[c.type] + "}" for c in columns) + "}"


def postgres_m(server: str, database: str, sql: str, columns: list[Column]) -> str:
    dates = [c for c in columns if c.type == "Date"]
    source = (f"Value.NativeQuery(PostgreSQL.Database({m_string(server)}, {m_string(database)}), {m_string(sql)}, "
              "null, [EnableFolding=true])")
    if not dates:
        return f"let\n    Source = {source}\nin\n    Source"
    return (f"let\n    Source = {source},\n"
            f"    #\"Changed Type\" = Table.TransformColumnTypes(Source,{_type_list(dates)})\nin\n    #\"Changed Type\"")


def excel_m(path: str, sheet: str, columns: list[Column]) -> str:
    step = m_name(f"{sheet}_Sheet")
    return (f"let\n    Source = Excel.Workbook(File.Contents({m_string(path)}), null, true),\n"
            f"    {step} = Source{{[Item={m_string(sheet)},Kind=\"Sheet\"]}}[Data],\n"
            f"    #\"Promoted Headers\" = Table.PromoteHeaders({step}, [PromoteAllScalars=true]),\n"
            f"    #\"Changed Type\" = Table.TransformColumnTypes(#\"Promoted Headers\",{_type_list(columns)})\n"
            f"in\n    #\"Changed Type\"")


def enter_data_m(columns: list[Column], rows: list[list[Any]]) -> str:
    """Desktop's "Enter data" query: text rows as Deflate-compressed JSON, then typed."""
    text_rows = [["" if v is None else (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else str(v))
                  for v in r] for r in rows]
    raw = json.dumps(text_rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    deflate = zlib.compressobj(9, zlib.DEFLATED, -15)
    payload = base64.b64encode(deflate.compress(raw) + deflate.flush()).decode()
    fields = ", ".join(f"{m_name(c.name)} = _t" for c in columns)
    return ("let\n    Source = Table.FromRows(Json.Document(Binary.Decompress(Binary.FromText("
            f"{m_string(payload)}, BinaryEncoding.Base64), Compression.Deflate)), "
            "let _t = ((type nullable text) meta [Serialized.Text = true]) in type table "
            f"[{fields}]),\n"
            f"    #\"Changed Type\" = Table.TransformColumnTypes(Source,{_type_list(columns)})\n"
            "in\n    #\"Changed Type\"")


# ---------------------------------------------------------------------------
# Type inference for untyped sources
# ---------------------------------------------------------------------------

def infer_type(values: list[Any]) -> str:
    seen = [v for v in values if v is not None and v != ""]
    if not seen:
        return "String"
    if all(isinstance(v, bool) for v in seen):
        return "Boolean"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in seen):
        return "Int64"
    if all(isinstance(v, (int, float, decimal.Decimal)) and not isinstance(v, bool) for v in seen):
        return "Double"
    if all(isinstance(v, dt.datetime) for v in seen):
        return "Date" if all(v.time() == dt.time(0) for v in seen) else "DateTime"
    if all(isinstance(v, dt.date) for v in seen):
        return "Date"
    return "String"


def parse_text(value: Any, col_type: str) -> Any:
    """Convert a typed-in cell to its column type (Enter data)."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None
    text = str(value).strip()
    try:
        if col_type == "Int64":
            return int(float(text.replace(",", "")))
        if col_type in ("Double", "Decimal"):
            return float(text.replace(",", ""))
        if col_type == "Boolean":
            return text.lower() in ("true", "1", "yes", "y")
        if col_type in ("Date", "DateTime"):
            return dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise DataSourceError(f"{text!r} is not a valid {col_type}.") from exc
    return text


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

@dataclass
class PostgresSource:
    host: str
    port: int
    database: str
    user: str
    password: str
    sslmode: str = "prefer"

    @property
    def server(self) -> str:
        return self.host if int(self.port) == 5432 else f"{self.host}:{self.port}"

    def _connect(self):
        try:
            import psycopg
        except ImportError as exc:
            raise DataSourceError("PostgreSQL support needs the psycopg package.") from exc
        try:
            return psycopg.connect(host=self.host, port=int(self.port), dbname=self.database, user=self.user,
                                   password=self.password, sslmode=self.sslmode, connect_timeout=15,
                                   application_name="pbix-studio")
        except Exception as exc:  # noqa: BLE001 - driver errors carry the useful text
            raise DataSourceError(f"Could not connect to PostgreSQL: {str(exc).strip()}") from exc

    def test(self) -> str:
        with self._connect() as conn:
            return cast("str", conn.execute("SELECT version()").fetchone()[0])

    def tables(self) -> list[dict]:
        sql = ("SELECT table_schema, table_name, table_type FROM information_schema.tables "
               "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') ORDER BY 1, 2")
        with self._connect() as conn:
            return [{"schema": s, "name": n, "type": "view" if "VIEW" in t else "table"}
                    for s, n, t in conn.execute(sql).fetchall()]

    def run(self, sql: str, max_rows: int = DEFAULT_MAX_ROWS) -> TableData:
        """Run a read-only query; returns typed columns, rows and the table's M."""
        if not sql.strip():
            raise DataSourceError("The query is empty.")
        with self._connect() as conn:
            conn.read_only = True
            # A server-side cursor streams: a preview of a 3M-row query reads
            # 200 rows, not the whole result into memory.
            cur = conn.cursor(name="pbix_studio")
            cur.itersize = 10_000
            try:
                cur.execute(sql)
                rows = cur.fetchmany(max_rows + 1)
            except Exception as exc:  # noqa: BLE001
                msg = str(exc).strip()
                if sql.strip().lower().split()[0] not in ("select", "with", "values", "table"):
                    raise DataSourceError("Only queries that return rows (SELECT / WITH) can be loaded.") from exc
                raise DataSourceError(f"PostgreSQL rejected the query: {msg}") from exc
            if cur.description is None:
                raise DataSourceError("The query returned no result set.")
            columns = [Column(d.name, _PG_TYPES.get(d.type_code, "String")) for d in cur.description]
        truncated = len(rows) > max_rows
        rows = [list(r) for r in rows[:max_rows]]
        _dedupe_names(columns)
        data = TableData(columns, rows, truncated, postgres_m(self.server, self.database, sql, columns))
        if truncated:
            data.notes.append(f"Only the first {max_rows:,} rows were loaded; Refresh in Power BI Desktop loads all.")
        return data


def excel_sheets(path: str) -> list[str]:
    wb = _open_workbook(path)
    try:
        return list(wb.sheetnames)
    finally:
        wb.close()


def _open_workbook(path: str):
    try:
        import openpyxl
    except ImportError as exc:
        raise DataSourceError("Excel support needs the openpyxl package.") from exc
    if not os.path.isfile(path):
        raise DataSourceError(f"File not found: {path}")
    try:
        return openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise DataSourceError(f"Could not read the workbook: {exc}") from exc


def excel_table(path: str, sheet: str, max_rows: int = DEFAULT_MAX_ROWS) -> TableData:
    """First row as headers, like Desktop's Promoted Headers; types inferred from the values."""
    wb = _open_workbook(path)
    try:
        if sheet not in wb.sheetnames:
            raise DataSourceError(f"No sheet named {sheet!r}.")
        it = wb[sheet].iter_rows(values_only=True)
        header = next(it, None)
        if not header:
            raise DataSourceError(f"Sheet {sheet!r} is empty.")
        width = max((i + 1 for i, h in enumerate(header) if h not in (None, "")), default=0)
        names = [str(h) if h not in (None, "") else f"Column{i + 1}" for i, h in enumerate(header[:width])]
        rows: list[list[Any]] = []
        truncated = False
        for raw in it:
            if len(rows) >= max_rows:
                truncated = True
                break
            row = list(raw[:width]) + [None] * (width - len(raw[:width]))
            if any(v not in (None, "") for v in row):
                rows.append(row)
    finally:
        wb.close()
    columns = [Column(n, infer_type([r[i] for r in rows])) for i, n in enumerate(names)]
    _dedupe_names(columns)
    for i, c in enumerate(columns):
        if c.type == "String":
            for r in rows:
                r[i] = None if r[i] is None else str(r[i])
    return TableData(columns, rows, truncated, excel_m(os.path.abspath(path), sheet, columns))


def entered_table(columns: list[dict], rows: list[list[Any]]) -> TableData:
    """Typed-in rows (Enter data); ``columns`` are ``{"name", "type"}``."""
    cols = [Column(str(c["name"]).strip(), c.get("type", "String")) for c in columns]
    if not cols or any(not c.name for c in cols):
        raise DataSourceError("Every column needs a name.")
    if any(c.type not in M_TYPES for c in cols):
        raise DataSourceError(f"Column types must be one of: {', '.join(M_TYPES)}.")
    _dedupe_names(cols)
    typed = [[parse_text(r[i] if i < len(r) else None, c.type) for i, c in enumerate(cols)]
             for r in rows if any(str(v).strip() for v in r if v is not None)]
    return TableData(cols, typed, False, enter_data_m(cols, typed))


def _dedupe_names(columns: list[Column]) -> None:
    seen: dict[str, int] = {}
    for c in columns:
        key = c.name.lower()
        if key in seen:
            seen[key] += 1
            c.name = f"{c.name}.{seen[key]}"
        else:
            seen[key] = 1


# ---------------------------------------------------------------------------
# Writing into the open report
# ---------------------------------------------------------------------------

def model_type(col_type: str) -> str:
    """pbix-mcp storage type for a column type (a Date is stored as DateTime)."""
    return "DateTime" if col_type == "Date" else ("Float64" if col_type == "Double" else col_type)


def import_table(alias: str, table_name: str, data: TableData) -> dict:
    """Write ``data`` as table ``table_name`` (new or replaced) and set its M query."""
    from pbix_mcp import server

    if not table_name.strip():
        raise DataSourceError("The table needs a name.")
    names = [c.name for c in data.columns]
    payload = {
        "columns": [{"name": c.name, "data_type": model_type(c.type), "nullable": True} for c in data.columns],
        "rows": [{n: _storage_value(v, c.type) for n, v, c in zip(names, row, data.columns)} for row in data.rows],
    }
    result = json.loads(server.pbix_set_table_data(alias, table_name, json.dumps(payload, default=str)))
    if not result.get("success"):
        raise DataSourceError(result.get("message") or "Writing the table failed.")
    set_table_query(alias, table_name, data.m)
    return cast("dict", result)


def _storage_value(v: Any, col_type: str) -> Any:
    if v is None:
        return None
    if col_type in ("Date", "DateTime"):
        return v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else str(v)
    if isinstance(v, decimal.Decimal):
        return float(v)
    return v


def set_table_query(alias: str, table_name: str, m: str) -> None:
    """Point the table's import partition at ``m`` (metadata-only splice)."""
    from pbix_mcp import server

    sql = ("UPDATE [Partition] SET QueryDefinition = '" + m.replace("'", "''") + "' WHERE TableID = "
           "(SELECT ID FROM [Table] WHERE Name = '" + table_name.replace("'", "''") + "')")
    result = json.loads(server.pbix_datamodel_modify_metadata(alias, sql))
    if not result.get("success"):
        raise DataSourceError(result.get("message") or "Setting the table's query failed.")
