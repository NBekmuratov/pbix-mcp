"""Get Data sources and the rebuild keeping each table's Power Query."""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import uuid
import zlib

import pytest

from pbix_mcp import datasources as ds
from pbix_mcp import server


@pytest.fixture
def alias(tmp_path):
    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("DS")
    b.add_table("Region", [{"name": "RegionID", "data_type": "Int64"}, {"name": "Name", "data_type": "String"}],
                rows=[{"RegionID": 1, "Name": "North"}, {"RegionID": 2, "Name": "South"}])
    b.add_measure("Region", "Regions", "COUNTROWS(Region)")
    path = str(tmp_path / "ds.pbix")
    b.save(path)
    name = f"ds_{uuid.uuid4().hex[:8]}"
    assert json.loads(server.pbix_open(path, name))["success"]
    yield name
    server.pbix_close(name, force=True)


def _query(alias: str, table: str) -> str:
    msg = json.loads(server.pbix_datamodel_query_metadata(
        alias, f"SELECT p.QueryDefinition FROM [Partition] p JOIN [Table] t ON t.ID = p.TableID WHERE t.Name = '{table}'"))
    return msg["message"]


def test_m_string_escapes_like_desktop():
    assert ds.m_string('a "b"\nc\td') == '"a ""b""#(lf)c#(tab)d"'
    assert ds.m_name("Sheet1_Sheet") == "Sheet1_Sheet" and ds.m_name("My sheet") == '#"My sheet"'


def test_postgres_m_matches_report_shape():
    cols = [ds.Column("id", "Int64"), ds.Column("d", "Date")]
    m = ds.postgres_m("dwh-host", "dwh", "SELECT id,\n d FROM t", cols)
    assert 'Value.NativeQuery(PostgreSQL.Database("dwh-host", "dwh"), "SELECT id,#(lf) d FROM t", null, ' \
           "[EnableFolding=true])" in m
    assert '#"Changed Type" = Table.TransformColumnTypes(Source,{{"d", type date}})' in m
    assert "Changed Type" not in ds.postgres_m("h", "db", "SELECT 1", [ds.Column("x", "Int64")])


def test_enter_data_payload_round_trips():
    t = ds.entered_table([{"name": "Segment", "type": "String"}, {"name": "Weight", "type": "Double"}],
                         [["Retail", "0.5"], ["SME", "1,000.25"], ["", None]])
    assert t.rows == [["Retail", 0.5], ["SME", 1000.25]]
    payload = t.m.split('Binary.FromText("')[1].split('"')[0]
    rows = json.loads(zlib.decompress(base64.b64decode(payload), -15))
    assert rows == [["Retail", "0.5"], ["SME", "1000.25"]]
    assert "Compression.Deflate" in t.m and '{"Weight", type number}' in t.m
    with pytest.raises(ds.DataSourceError, match="not a valid Int64"):
        ds.entered_table([{"name": "n", "type": "Int64"}], [["abc"]])


def test_excel_sheet_types_and_m(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Targets"
    ws.append(["Branch", "Target", "Month", "Count", None])
    for i in range(1, 4):
        ws.append([f"B{i}", i * 10.5, dt.datetime(2026, i, 1), i, None])
    ws.append([None, None, None, None, None])
    path = str(tmp_path / "t.xlsx")
    wb.save(path)
    assert ds.excel_sheets(path) == ["Targets"]
    t = ds.excel_table(path, "Targets")
    assert [(c.name, c.type) for c in t.columns] == [("Branch", "String"), ("Target", "Double"), ("Month", "Date"),
                                                      ("Count", "Int64")]
    assert len(t.rows) == 3
    assert 'Source{[Item="Targets",Kind="Sheet"]}[Data]' in t.m and "Table.PromoteHeaders" in t.m


def test_import_writes_rows_and_query(alias):
    t = ds.entered_table([{"name": "Code", "type": "Int64"}, {"name": "Label", "type": "String"}],
                         [["1", "One"], ["2", "Two"]])
    ds.import_table(alias, "Codes", t)
    assert "Compression.Deflate" in _query(alias, "Codes")
    server.pbix_datamodel_add_measure(alias, "Codes", "Code sum", "SUM(Codes[Code])")
    assert json.loads(server.pbix_evaluate_dax(alias, "Code sum"))["results"][0]["value"] == 3


def test_rebuild_keeps_existing_power_query(alias):
    m = 'let\n    Source = Value.NativeQuery(PostgreSQL.Database("srv", "dwh"), "SELECT 1", null, [EnableFolding=true])\nin\n    Source'
    ds.set_table_query(alias, "Region", m)
    ds.import_table(alias, "Extra", ds.entered_table([{"name": "RegionID", "type": "Int64"}], [["1"]]))
    assert "PostgreSQL.Database" in _query(alias, "Region")
    assert json.loads(server.pbix_datamodel_add_relationship(alias, "Extra", "RegionID", "Region", "RegionID"))["success"]
    assert "PostgreSQL.Database" in _query(alias, "Region")
    assert json.loads(server.pbix_evaluate_dax(alias, "Regions"))["results"][0]["value"] == 2


PG_DSN = os.environ.get("PBIX_TEST_PG")  # host:port:db:user:password with a readable table mart.branch_kpi


@pytest.mark.skipif(not PG_DSN, reason="set PBIX_TEST_PG=host:port:db:user:password to test PostgreSQL")
def test_postgres_query_types_and_read_only(alias):
    host, port, db, user, password = PG_DSN.split(":", 4)
    pg = ds.PostgresSource(host, int(port), db, user, password)
    assert "PostgreSQL" in pg.test()
    data = pg.run("SELECT 1::int AS i, 'x'::text AS s, date '2026-01-02' AS d, 1.5::numeric AS n, true AS b")
    assert [(c.name, c.type) for c in data.columns] == [("i", "Int64"), ("s", "String"), ("d", "Date"),
                                                         ("n", "Double"), ("b", "Boolean")]
    with pytest.raises(ds.DataSourceError, match="Only queries that return rows"):
        pg.run("CREATE TABLE pbix_should_fail (x int)")
    with pytest.raises(ds.DataSourceError, match="read-only|data-modifying"):
        pg.run("WITH d AS (DELETE FROM mart.branch_kpi RETURNING 1) SELECT * FROM d")
    capped = pg.run("SELECT g FROM generate_series(1, 50) g", max_rows=10)
    assert len(capped.rows) == 10 and capped.truncated
    ds.import_table(alias, "PG", data)
    assert "PostgreSQL.Database" in _query(alias, "PG")


def test_calc_column_one_row_table_is_its_value():
    """STARTOFMONTH in a calculated column: a one-row table, stored as its date.

    It used to be stored as the row-dict list, typed String, and crashed the
    rebuild's key checks with "unhashable type: 'list'" on a real report.
    """
    from pbix_mcp.dax.calc_tables import evaluate_row_context_column

    rows = [[dt.datetime(2026, 1, d)] for d in (5, 20)] + [[dt.datetime(2026, 2, 3)]]
    tables = {"Dates": {"columns": ["Date"], "rows": rows}}
    vals, err = evaluate_row_context_column(["Date"], [list(r) for r in rows], "STARTOFMONTH(Dates[Date])",
                                            "Dates", tables, [])
    assert err is None
    # No filter context in a calculated column: the first date present in the column's first month,
    # the same on every row, as Desktop computes it.
    assert [str(v)[:10] for v in vals] == ["2026-01-05"] * 3
