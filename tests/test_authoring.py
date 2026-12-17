"""The authoring layer: DAX checks, simple field bindings, the curated server."""

from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest

from pbix_mcp import authoring as a
from pbix_mcp import server
from pbix_mcp.authoring_cli import BearerTokenMiddleware
from pbix_mcp.authoring_cli import main as cli_main


def _ok(raw: str) -> dict:
    data = json.loads(raw)
    assert data["success"], data
    return data


def _err(raw: str) -> dict:
    data = json.loads(raw)
    assert not data["success"], data
    return data


@pytest.fixture
def workspace(tmp_path):
    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("Authoring")
    b.add_table("Branch List", [
        {"name": "BranchID", "data_type": "Int64"},
        {"name": "Region", "data_type": "String"},
    ], rows=[{"BranchID": 1, "Region": "North"}, {"BranchID": 2, "Region": "South"}])
    b.add_table("Transfers", [
        {"name": "BranchID", "data_type": "Int64"},
        {"name": "Currency", "data_type": "String"},
        {"name": "Amount", "data_type": "Double"},
    ], rows=[{"BranchID": 1, "Currency": "USD", "Amount": 10.0},
             {"BranchID": 2, "Currency": "KGS", "Amount": 5.0}])
    b.add_relationship("Transfers", "BranchID", "Branch List", "BranchID")
    b.add_measure("Transfers", "Total Amount", "SUM(Transfers[Amount])")
    b.save(str(tmp_path / "model.pbix"))
    return str(tmp_path)


@pytest.fixture
def opened(workspace):
    _, open_tool, save_tool = a.make_file_tools(workspace)
    alias = f"auth_{uuid.uuid4().hex[:8]}"
    _ok(open_tool("model.pbix", alias))
    yield alias, save_tool
    server.pbix_close(alias, force=True)


@pytest.fixture
def fields(opened):
    return a.model_fields(server._ensure_open(opened[0]))


class TestValidateDax:
    @pytest.mark.parametrize("expr", [
        "SUM(Transfers[Amount])",
        "SUM('Transfers'[Amount]) / COUNTROWS('Branch List')",
        "[Total Amount] * 2",
        "VAR x = [Total Amount]\nRETURN DIVIDE(x, COUNTROWS(Transfers), 0)",
        "CALCULATE([Total Amount], FILTER(ALL('Branch List'), 'Branch List'[Region] = \"North (x]\"))",
        "SUMX(ADDCOLUMNS(VALUES('Branch List'[Region]), \"Amt\", [Total Amount]), [Amt])",
        "// comment with SUMZ( and [Nope]\nSUM(Transfers[Amount]) /* also [Nope] */",
        "Transfers[Total Amount] + 1",
        "IF(NOT ISBLANK([Total Amount]), 1, 0)",
        "COUNTROWS(FILTER(Transfers, Transfers[Currency] IN {\"USD\", \"EUR\"}))",
    ])
    def test_valid(self, fields, expr):
        errors, _ = a.validate_dax(expr, fields)
        assert errors == []

    @pytest.mark.parametrize("expr, fragment", [
        ("SUM(Transfers[Amount]", "Unclosed '('"),
        ("SUM(Transfers[Amount]))", "Unexpected ')'"),
        ("SUM(Transfers[Amount)", "Unclosed '['"),
        ('IF(1, "open, 0)', "Unterminated string"),
        ("SUMZ(Transfers[Amount])", "Unknown DAX function 'SUMZ'"),
        ("SUM(Transfer[Amount])", "Unknown table 'Transfer'"),
        ("SUM(Transfers[Amt])", "has no column or measure [Amt]"),
        ("[No Such Measure]", "Unknown measure or column [No Such Measure]"),
        ("COUNTROWS('Branches')", "Unknown table 'Branches'"),
        ("VAR f = 1 RETURN f(2)", "is a variable, not a function"),
        ("", "empty"),
    ])
    def test_invalid(self, fields, expr, fragment):
        errors, _ = a.validate_dax(expr, fields)
        assert any(fragment in e for e in errors), errors

    def test_bare_column_warns(self, fields):
        errors, warnings = a.validate_dax("SUMX(Transfers, [Amount])", fields)
        assert errors == [] and any("is a column" in w for w in warnings)


class TestResolveField:
    def test_kinds(self, fields):
        col = a.resolve_field("'Branch List'[region]", fields)
        assert (col.kind, col.table, col.name, col.data_type) == ("column", "Branch List", "Region", "String")
        assert a.resolve_field("[total amount]", fields).query_ref == "Transfers.Total Amount"
        assert a.resolve_field("Transfers[Total Amount]", fields).kind == "measure"

    @pytest.mark.parametrize("ref, fragment", [
        ("[Region]", "is a column, not a measure"),
        ("Nope[Region]", "Unknown table"),
        ("Transfers[Nope]", "has no column or measure"),
        ("Region", "Cannot read field reference"),
    ])
    def test_errors(self, fields, ref, fragment):
        with pytest.raises(ValueError, match=fragment.replace("[", r"\[")):
            a.resolve_field(ref, fields)


class TestMeasures:
    def test_invalid_dax_writes_nothing(self, opened, fields):
        alias, _ = opened
        dm = os.path.join(server._ensure_open(alias)["work_dir"], "DataModel")
        before = os.stat(dm).st_mtime_ns
        msg = _err(a.pbix_add_measure(alias, "Transfers", "Bad", "SUM(Transfers[Nope])"))["message"]
        assert "Measure not added" in msg
        assert os.stat(dm).st_mtime_ns == before

    def test_add_then_update(self, opened):
        alias, _ = opened
        _ok(a.pbix_add_measure(alias, "transfers", "Avg Amount", "AVERAGE(Transfers[Amount])", "#,0.00"))
        assert a.model_fields(server._ensure_open(alias)).measure("Avg Amount") == ("Transfers", "Avg Amount")
        _err(a.pbix_add_measure(alias, "Transfers", "Avg Amount", "1"))
        _err(a.pbix_update_measure(alias, "Avg Amount", "AVERAGE(Transfers[Nope])"))
        _ok(a.pbix_update_measure(alias, "Avg Amount", "AVERAGE(Transfers[Amount]) * 2"))
        values = json.loads(server.pbix_evaluate_dax(alias, "Avg Amount"))["results"]
        assert values[0]["value"] == pytest.approx(15.0)

    def test_name_clashing_with_column(self, opened):
        _err(a.pbix_add_measure(opened[0], "Transfers", "Amount", "1"))


class TestAddChart:
    def _page(self, alias):
        info = server._ensure_open(alias)
        return server._get_layout(info["work_dir"])["sections"][0]

    def test_bar_binding_matches_desktop_shape(self, opened):
        alias, _ = opened
        _ok(a.pbix_add_chart(alias, 0, "bar", values=["[Total Amount]"], category="'Branch List'[Region]",
                             title="It's by region", sort_by="[Total Amount]"))
        vc = self._page(alias)["visualContainers"][-1]
        sv = json.loads(vc["config"])["singleVisual"]
        assert sv["visualType"] == "clusteredBarChart"
        assert sv["projections"]["Category"] == [{"queryRef": "Branch List.Region", "active": True}]
        assert sv["projections"]["Y"] == [{"queryRef": "Transfers.Total Amount"}]
        assert {f["Entity"] for f in sv["prototypeQuery"]["From"]} == {"Branch List", "Transfers"}
        assert sv["prototypeQuery"]["OrderBy"]
        assert sv["vcObjects"]["title"][0]["properties"]["text"]["expr"]["Literal"]["Value"] == "'It''s by region'"
        assert "query" in vc and "dataTransforms" in vc

    def test_matrix_and_slicer_roles(self, opened):
        alias, _ = opened
        _ok(a.pbix_add_chart(alias, 0, "matrix", category="'Branch List'[Region]",
                             legend="Transfers[Currency]", values="[Total Amount]"))
        _ok(a.pbix_add_chart(alias, 0, "slicer", category="Transfers[Currency]"))
        matrix, slicer = (json.loads(vc["config"])["singleVisual"]
                          for vc in self._page(alias)["visualContainers"][-2:])
        assert matrix["projections"]["Rows"] == [{"queryRef": "Branch List.Region", "active": True}]
        assert matrix["projections"]["Columns"] == [{"queryRef": "Transfers.Currency", "active": True}]
        assert matrix["projections"]["Values"] == [{"queryRef": "Transfers.Total Amount"}]
        assert slicer["projections"] == {"Values": [{"queryRef": "Transfers.Currency", "active": True}]}

    @pytest.mark.parametrize("kwargs, fragment", [
        ({"chart": "waterfall", "values": ["[Total Amount]"]}, "Unknown chart"),
        ({"chart": "card", "values": ["Transfers[Amount]"]}, "exactly one measure"),
        ({"chart": "bar", "values": ["[Total Amount]"]}, "exactly one column in 'category'"),
        ({"chart": "bar", "category": "[Total Amount]", "values": ["[Total Amount]"]}, "need columns"),
        ({"chart": "pie", "category": "Transfers[Currency]", "values": ["[Total Amount]"],
          "legend": "Transfers[Currency]"}, "has no legend"),
        ({"chart": "slicer", "category": "[Total Amount]"}, "exactly one column"),
    ])
    def test_rejects_bad_bindings(self, opened, kwargs, fragment):
        assert fragment in _err(a.pbix_add_chart(opened[0], 0, **kwargs))["message"]

    def test_auto_layout_never_overlaps_and_grows_page(self, opened):
        alias, save = opened
        before = len(self._page(alias).get("visualContainers", []))
        for _ in range(4):
            _ok(a.pbix_add_chart(alias, 0, "column", category="Transfers[Currency]", values=["[Total Amount]"]))
        page = self._page(alias)
        boxes = [(v["x"], v["y"], v["width"], v["height"]) for v in page["visualContainers"]][before:]
        for i, (x1, y1, w1, h1) in enumerate(boxes):
            assert x1 + w1 <= page["width"]
            for x2, y2, w2, h2 in boxes[i + 1:]:
                assert x1 + w1 <= x2 or x2 + w2 <= x1 or y1 + h1 <= y2 or y2 + h2 <= y1
        assert page["height"] >= max(y + h for _, y, _, h in boxes)
        _ok(save(alias, "out.pbix"))


class TestFreePosition:
    def test_fills_rows_then_wraps(self):
        page = {"width": 1000, "visualContainers": [{"x": 20, "y": 20, "width": 400, "height": 100}]}
        assert a.free_position(page, 400, 100) == (440, 20)
        page["visualContainers"].append({"x": 440, "y": 20, "width": 400, "height": 100})
        assert a.free_position(page, 400, 100) == (20, 140)

    def test_fixed_x_is_kept(self):
        page = {"width": 1000, "visualContainers": [{"x": 20, "y": 20, "width": 400, "height": 100}]}
        assert a.free_position(page, 200, 50, x=20) == (20, 140)


def test_active_report_filters():
    col = {"Column": {"Expression": {"SourceRef": {"Entity": "T"}}, "Property": "C"}}
    lvl = {"HierarchyLevel": {"Expression": {"Hierarchy": {
        "Expression": {"SourceRef": {"Entity": "Dates"}}, "Hierarchy": "H"}}, "Level": "Year"}}
    layout = {"filters": json.dumps([{"expression": col, "filter": {"Where": []}},
                                     {"expression": col},
                                     {"expression": lvl, "filter": {"Where": []}}])}
    assert a.active_report_filters(layout) == ["T[C]", "Dates[H].[Year]"]


class TestWorkspace:
    def test_confinement(self, workspace, tmp_path):
        list_files, open_tool, save_tool = a.make_file_tools(workspace)
        assert _ok(list_files())["message"] == "model.pbix"
        assert _err(open_tool("../model.pbix", "x"))["error_code"] == "PATH_REFUSED"
        assert _err(open_tool(os.path.abspath(os.sep), "x"))["error_code"] == "PATH_REFUSED"
        assert _err(open_tool("missing.pbix", "x"))["error_code"] == "NOT_FOUND"

    def test_save_rules(self, opened):
        alias, save = opened
        assert _err(save(alias, "model.pbix"))["error_code"] == "FILE_EXISTS"
        assert _err(save(alias, "../escape.pbix"))["error_code"] == "PATH_REFUSED"
        _err(save(alias, "out.txt"))
        _ok(save(alias, "sub_out.pbix"))


class TestServer:
    def test_curated_tool_set(self, tmp_path):
        app = a.build_authoring_server(str(tmp_path), tools="curated")
        names = {t.name for t in asyncio.run(app.list_tools())}
        assert names == set(a.PASSTHROUGH_TOOLS) | set(a.EVAL_TOOLS) | {
            "pbix_list_files", "pbix_open", "pbix_save", "pbix_list_fields", "pbix_validate_dax",
            "pbix_add_measure", "pbix_update_measure", "pbix_add_chart", "pbix_add_calculated_table",
            "pbix_add_calculated_column", "pbix_add_relationship", "pbix_evaluate_by", "pbix_model_audit",
            "pbix_apply_model_fixes", "pbix_remove_unused_columns"}
        assert "pbix_get_password" not in names
        tools = {t.name: t for t in asyncio.run(app.list_tools())}
        # removals and overwriting saves are flagged, so clients can ask before running them
        assert tools["pbix_remove_visual"].annotations.destructiveHint
        assert tools["pbix_datamodel_remove_measure"].annotations.destructiveHint
        assert tools["pbix_save"].annotations.destructiveHint
        assert not tools["pbix_add_chart"].annotations.destructiveHint
        assert tools["pbix_list_fields"].annotations.readOnlyHint
        save = next(t for t in asyncio.run(app.list_tools()) if t.name == "pbix_save")
        assert "strip_sensitivity_label" not in save.inputSchema["properties"]

    def test_no_eval(self, tmp_path):
        app = a.build_authoring_server(str(tmp_path), include_eval=False)
        assert "pbix_evaluate_dax" not in {t.name for t in asyncio.run(app.list_tools())}

    def test_refuses_remote_bind_without_token(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PBIX_MCP_TOKEN", raising=False)
        with pytest.raises(SystemExit, match="without a token"):
            cli_main(["--workspace", str(tmp_path), "--transport", "streamable-http", "--host", "0.0.0.0"])

    def test_bearer_middleware(self):
        seen = []

        async def app(scope, receive, send):
            seen.append(scope["path"])

        async def run(headers):
            sent = []

            async def send(msg):
                sent.append(msg)

            await BearerTokenMiddleware(app, "tok")({"type": "http", "path": "/mcp", "headers": headers},
                                                    None, send)
            return sent

        assert asyncio.run(run([]))[0]["status"] == 401
        assert asyncio.run(run([(b"authorization", b"Bearer nope")]))[0]["status"] == 401
        assert asyncio.run(run([(b"authorization", b"Bearer tok")])) == [] and seen == ["/mcp"]


def test_new_card_matches_desktop_report_server_shape():
    """The new Card visual as Desktop for Report Server 2026.01 saves it (one measure).

    Taken from a Desktop-saved report: role "Data", the query sorted descending on
    the measure, empty objects, drillFilterOtherVisuals and hasDefaultSort.
    """
    measure = a.Field("measure", "Measures", "Total Amount")
    cfg = a.build_visual_config(a.VISUALS["new_card"], [], [measure], [])["singleVisual"]
    assert cfg == {
        "visualType": "cardVisual",
        "projections": {"Data": [{"queryRef": "Measures.Total Amount"}]},
        "prototypeQuery": {
            "Version": 2,
            "From": [{"Name": "m", "Entity": "Measures", "Type": 0}],
            "Select": [{"Measure": {"Expression": {"SourceRef": {"Source": "m"}}, "Property": "Total Amount"},
                        "Name": "Measures.Total Amount"}],
            "OrderBy": [{"Direction": 2, "Expression": {"Measure": {
                "Expression": {"SourceRef": {"Source": "m"}}, "Property": "Total Amount"}}}],
        },
        "objects": {},
        "drillFilterOtherVisuals": True,
        "hasDefaultSort": True,
    }
    with pytest.raises(ValueError, match="exactly one measure"):
        a.check_binding("new_card", a.VISUALS["new_card"], [], [measure, measure], [])


def test_new_card_reference_labels_match_desktop_shape():
    """Reference labels (e.g. PYTD under YTD) as Desktop RS 2026.01 stores them."""
    ytd = a.Field("measure", "Measures", "Loans YTD")
    pytd = a.Field("measure", "Measures", "Loans PYTD")
    cfg = a.build_visual_config(a.VISUALS["new_card"], [], [ytd], [], references=[pytd, ytd])["singleVisual"]
    labels = cfg["objects"]["referenceLabel"]
    ids = [e["selector"].pop("id") for e in labels]
    assert all(i.startswith("field-") and len(i) == 42 for i in ids) and len(set(ids)) == 2
    assert labels[0] == {
        "properties": {"value": {"expr": {"Measure": {"Expression": {"SourceRef": {"Entity": "Measures"}},
                                                       "Property": "Loans PYTD"}}}},
        "selector": {"data": [{"dataViewWildcard": {"matchingOption": 0}}], "metadata": "Measures.Loans YTD",
                     "order": 0},
    }
    assert labels[1]["selector"]["order"] == 1
    # the reference measure is not part of the card's query
    assert [s["Name"] for s in cfg["prototypeQuery"]["Select"]] == ["Measures.Loans YTD"]


def test_tools_run_off_the_event_loop_under_the_shared_locks(tmp_path, monkeypatch):
    """A slow tool froze every client: the SDK ran sync tools on its event loop."""
    import threading

    seen = {}

    def probe(alias: str) -> str:
        seen["thread"] = threading.current_thread() is not threading.main_thread()
        seen["locked"] = a.EDIT_LOCK._is_owned() and a.ENGINE_LOCK._is_owned()
        return json.dumps({"success": True, "message": "ok"})

    wrapped = a._threaded(probe)
    assert asyncio.iscoroutinefunction(wrapped)
    assert asyncio.run(wrapped(alias="x")) == json.dumps({"success": True, "message": "ok"})
    assert seen == {"thread": True, "locked": True}
    # the Studio uses the very same locks
    from pbix_mcp.studio import Studio

    st = Studio(str(tmp_path))
    assert st.lock is a.EDIT_LOCK and st.engine_lock is a.ENGINE_LOCK


def test_overwriting_any_workspace_file_keeps_a_backup(tmp_path):
    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("Keep")
    b.add_table("T", [{"name": "A", "data_type": "Int64"}], rows=[{"A": 1}])
    b.save(str(tmp_path / "src.pbix"))
    (tmp_path / "other.pbix").write_bytes(b"precious")
    tools = {f.__name__: f for f in a.make_file_tools(str(tmp_path))}
    assert json.loads(tools["pbix_open"]("src.pbix", "keep"))["success"]
    try:
        out = json.loads(tools["pbix_save"]("keep", "other.pbix", overwrite=True))
        assert out["success"], out
        assert (tmp_path / "other.pbix.bak").read_bytes() == b"precious"
    finally:
        server.pbix_close("keep", force=True)


def test_evaluate_by_groups_and_filters(tmp_path):
    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("Eval")
    b.add_table("Sales", [{"name": "Region", "data_type": "String"}, {"name": "Year", "data_type": "Int64"},
                          {"name": "Amount", "data_type": "Double"}],
                rows=[{"Region": "N", "Year": 2025, "Amount": 1.0}, {"Region": "N", "Year": 2026, "Amount": 2.0},
                      {"Region": "S", "Year": 2026, "Amount": 5.0}])
    b.add_measure("Sales", "Total", "SUM(Sales[Amount])")
    b.save(str(tmp_path / "e.pbix"))
    server.pbix_open(str(tmp_path / "e.pbix"), "ev")
    try:
        overall = json.loads(a.pbix_evaluate_by("ev", "Total"))
        assert overall["data"]["values"] == {"Total": 8.0}
        grouped = json.loads(a.pbix_evaluate_by("ev", "Total", by="Sales[Region]"))
        assert grouped["message"].splitlines() == ["Region | Total", "S | 5.0", "N | 3.0"]
        filtered = json.loads(a.pbix_evaluate_by("ev", "Total", by="Sales[Region]", filters='{"Sales[Year]": [2026]}'))
        assert filtered["message"].splitlines()[1:] == ["S | 5.0", "N | 2.0"]
        top1 = json.loads(a.pbix_evaluate_by("ev", "Total", by="Sales[Region]", top=1))
        assert "1 more groups" in top1["message"]
        bad = json.loads(a.pbix_evaluate_by("ev", "Nope"))
        assert not bad["success"]
    finally:
        server.pbix_close("ev", force=True)


def test_extended_tool_set_stays_inside_the_open_reports(tmp_path):
    """Every upstream tool is classified; none in the served sets takes a file-system path."""
    from pbix_mcp import server

    upstream = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    classified = (set(a.PASSTHROUGH_TOOLS) | set(a.EVAL_TOOLS) | set(a.EXTENDED_READ_TOOLS)
                  | set(a.EXTENDED_WRITE_TOOLS) | set(a.ROW_DATA_TOOLS)
                  | {t for group in a.EXCLUDED_TOOLS.values() for t in group}
                  | {f.__name__ for f in a.AUTHORING_TOOLS} | {"pbix_list_files", "pbix_open", "pbix_save"})
    assert set(upstream) - classified == set(), "classify new upstream tools"
    served = {t.name: t for t in asyncio.run(a.build_authoring_server(str(tmp_path), allow_row_data=True).list_tools())}
    path_words = {"path", "file", "filename", "dir", "directory", "folder", "url"}
    for name, tool in served.items():
        if name in ("pbix_open", "pbix_save"):  # the workspace-confined versions
            continue
        props = tool.inputSchema.get("properties", {})
        # whole words of the parameter name ("sort_direction" is not a path); property_path is a
        # path inside the visual's JSON and set_theme's filename is confined to the report folder
        risky = [p for p in props if set(p.lower().split("_")) & path_words and p not in ("property_path", "filename")]
        assert not risky, f"{name} takes {risky}"
    for group in ("secrets or security", "raw escape hatches", "file-system paths"):
        assert not set(a.EXCLUDED_TOOLS[group]) & set(served)
    curated = {t.name for t in asyncio.run(a.build_authoring_server(str(tmp_path), tools="curated").list_tools())}
    assert len(curated) == 26 and not set(a.ROW_DATA_TOOLS) & curated
    default = {t.name for t in asyncio.run(a.build_authoring_server(str(tmp_path)).list_tools())}
    assert not set(a.ROW_DATA_TOOLS) & default  # rows only with allow_row_data
    assert {"pbix_rename_page", "pbix_set_sort_by_column", "pbix_get_bookmarks"} <= default
    assert served["pbix_remove_page"].annotations.destructiveHint


def test_metadata_query_is_really_read_only(tmp_path):
    """ATTACH and VACUUM INTO wrote files anywhere on disk through this tool."""
    from pbix_mcp import server
    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("Q")
    b.add_table("T", [{"name": "A", "data_type": "Int64"}], rows=[{"A": 1}])
    b.save(str(tmp_path / "q.pbix"))
    server.pbix_open(str(tmp_path / "q.pbix"), "q")
    try:
        ok = json.loads(server.pbix_datamodel_query_metadata("q", "SELECT Name FROM [Table]"))
        assert ok["success"]
        for sql in (f"ATTACH DATABASE '{tmp_path / 'x.db'}' AS x", f"VACUUM INTO '{tmp_path / 'copy.db'}'",
                    "DELETE FROM [Table]", "PRAGMA writable_schema = 1"):
            out = json.loads(server.pbix_datamodel_query_metadata("q", sql))
            assert not out["success"], sql
        assert not (tmp_path / "x.db").exists() and not (tmp_path / "copy.db").exists()
    finally:
        server.pbix_close("q", force=True)
