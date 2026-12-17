"""Model audit (BPA-style findings) and the metadata fixes it can apply."""

from __future__ import annotations

import json

import pytest

from pbix_mcp import authoring as a
from pbix_mcp import model_audit as ma
from pbix_mcp import server


@pytest.fixture
def model(tmp_path):
    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("Audit")
    b.add_table("Branches", [
        {"name": "BranchID", "data_type": "Int64"},
        {"name": "Region", "data_type": "String"},
        {"name": "Opened Year", "data_type": "Int64"},
    ], rows=[{"BranchID": 1, "Region": "North", "Opened Year": 2001},
             {"BranchID": 2, "Region": "South", "Opened Year": 2010}])
    b.add_table("Dates", [
        {"name": "Date", "data_type": "DateTime"},
        {"name": "Month Name", "data_type": "String"},
        {"name": "Month Number", "data_type": "Int64"},
    ], rows=[{"Date": "2026-01-01", "Month Name": "January", "Month Number": 1},
             {"Date": "2026-02-01", "Month Name": "February", "Month Number": 2}])
    b.add_table("Loans", [
        {"name": "BranchID", "data_type": "Int64"},
        {"name": "Date", "data_type": "DateTime"},
        {"name": "Amount", "data_type": "Double"},
        {"name": "Overdue", "data_type": "Double"},
        {"name": "loan_comment", "data_type": "String"},
    ], rows=[{"BranchID": 1, "Date": "2026-01-01", "Amount": 10.0, "Overdue": 1.0, "loan_comment": "x"},
             {"BranchID": 2, "Date": "2026-02-01", "Amount": 30.0, "Overdue": 0.0, "loan_comment": "y"}])
    b.add_relationship("Loans", "BranchID", "Branches", "BranchID")
    b.add_relationship("Loans", "Date", "Dates", "Date")
    b.add_measure("Loans", "Total Loans", "SUM(Loans[Amount])")
    b.add_measure("Loans", "NPL Ratio", "SUM(Loans[Overdue]) / SUM(Loans[Amount])")
    b.add_measure("Loans", "Big Loans", "CALCULATE([Total Loans], FILTER(Loans, Loans[Amount] > 5))")
    b.add_page("Page 1")
    path = tmp_path / "audit.pbix"
    b.save(str(path))
    server.pbix_open(str(path), "aud")
    yield tmp_path
    server.pbix_close("aud", force=True)


def _rules(result: dict) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for f in result["findings"]:
        out.setdefault(f["rule"], set()).add(f["object"])
    return out


def test_dax_refs():
    q, bare, tables = ma.dax_refs("SUM('Loan Book'[Amount]) + Sales[Qty] + [Total] // Fake[Nope]\n+ \"T[x]\"")
    assert q == {("loan book", "amount"), ("sales", "qty")}
    assert bare == {"total"}
    assert tables == {"loan book", "sales"}


def test_layout_names_read_nested_json_strings():
    layout = {"sections": [{"visualContainers": [{"config": json.dumps(
        {"singleVisual": {"prototypeQuery": {"Select": [{"Column": {"Property": "Region"}}]}}}),
        "filters": json.dumps([{"expression": {"Column": {"Property": "Opened Year"}}}])}]}]}
    assert ma._layout_names(layout) >= {"region", "opened year"}


def test_audit_findings(model):
    r = _rules(ma.audit("aud", date_format="dd.mm.yyyy"))
    # nothing names them: not a measure, relationship or visual
    assert {"Branches[Region]", "Branches[Opened Year]", "Loans[loan_comment]", "Dates[Month Name]"} <= \
        r["PERF_UNUSED_COLUMN"]
    # relationship and measure columns are used
    assert not r["PERF_UNUSED_COLUMN"] & {"Loans[BranchID]", "Loans[Amount]", "Loans[Overdue]", "Dates[Date]"}
    assert {"Branches[BranchID]", "Loans[BranchID]", "Branches[Opened Year]", "Dates[Month Number]"} <= \
        r["META_KEY_SUMMARIZED"]
    assert "Loans[Amount]" not in r["META_KEY_SUMMARIZED"]
    assert r["META_FK_VISIBLE"] == {"Loans[BranchID]", "Loans[Date]"}
    assert r["META_MONTH_SORT"] == {"Dates[Month Name]"}
    assert {"Dates[Date]", "Loans[Date]"} <= r["META_DATE_FORMAT"]
    assert r["DAX_DIVISION_OPERATOR"] == {"[NPL Ratio]"}
    assert r["DAX_FILTER_TABLE"] == {"[Big Loans]"}
    assert "Loans[loan_comment]" in r["NAME_NOT_FRIENDLY"]


def test_visuals_and_calculated_tables_count_as_use(model):
    assert json.loads(a.pbix_add_chart("aud", 0, "bar", values="[Total Loans]", category="Branches[Region]"))[
        "success"]
    assert json.loads(a.pbix_add_calculated_table("aud", "Dates Copy", "Dates"))["success"]
    unused = _rules(ma.audit("aud"))["PERF_UNUSED_COLUMN"]
    assert "Branches[Region]" not in unused
    assert "Dates[Month Name]" not in unused  # copied whole by the calculated table
    assert "Loans[loan_comment]" in unused


def test_apply_fixes_previews_then_applies_and_survives_save(model):
    preview = json.loads(a.pbix_apply_model_fixes("aud", "META_KEY_SUMMARIZED, META_FK_VISIBLE, META_MONTH_SORT"))
    assert preview["success"] and preview["data"]["applied"] is False
    assert "Dates[Month Name]: SortByColumnID none -> Dates[Month Number]" in preview["message"]
    assert _rules(ma.audit("aud"))["META_FK_VISIBLE"]  # unchanged by the preview
    done = json.loads(a.pbix_apply_model_fixes("aud", "META_KEY_SUMMARIZED, META_FK_VISIBLE, META_MONTH_SORT",
                                               apply=True))
    assert done["data"]["applied"] is True and done["data"]["changes"] == preview["data"]["changes"]
    out = model / "fixed.pbix"
    assert json.loads(server.pbix_save("aud", str(out), overwrite=True, backup=False))["success"]
    server.pbix_open(str(out), "aud2")
    try:
        r = _rules(ma.audit("aud2"))
        assert not {"META_KEY_SUMMARIZED", "META_FK_VISIBLE", "META_MONTH_SORT"} & set(r)
        assert json.loads(server.pbix_evaluate_dax("aud2", "Total Loans"))["results"][0]["value"] == 40.0
    finally:
        server.pbix_close("aud2", force=True)


def test_apply_fixes_refuses_what_it_cannot_fix(model):
    assert "Not auto-fixable" in json.loads(a.pbix_apply_model_fixes("aud", "PERF_UNUSED_COLUMN"))["message"]
    assert "date_format" in json.loads(a.pbix_apply_model_fixes("aud", "META_DATE_FORMAT"))["message"]


def test_audit_tool_text(model):
    out = json.loads(a.pbix_model_audit("aud", rules="Metadata"))
    assert out["success"]
    assert "META_KEY_SUMMARIZED (Metadata, error)" in out["message"]
    assert "[fixable: pbix_apply_model_fixes]" in out["message"]
    assert "PERF_UNUSED_COLUMN" not in out["message"]


def test_modify_column_whitelist(model):
    bad = json.loads(server.pbix_datamodel_modify_column("aud", "Loans", "Amount", "ID] = 1; --", "1"))
    assert not bad["success"] and "cannot be set here" in bad["message"]
    ok = json.loads(server.pbix_datamodel_modify_column("aud", "Loans", "Amount", "formatstring", "0"))
    assert ok["success"]
    reader = ma._model(server._ensure_open("aud"))
    row = reader._query_metadata("SELECT FormatString FROM [Column] WHERE ExplicitName = 'Amount'")[0]
    assert row["FormatString"] == "0"  # text, not the integer 0
    assert not json.loads(server.pbix_datamodel_modify_column("aud", "Loans", "Amount", "IsHidden", "maybe"))[
        "success"]
