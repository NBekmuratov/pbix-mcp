"""pbix Studio: the web editor's API and auth, on a small builder model."""

from __future__ import annotations

import json

import pytest

from pbix_mcp import server
from pbix_mcp.studio import Studio, build_studio_routes, simple_filters


@pytest.fixture
def client(tmp_path):
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("Studio")
    b.add_table("Region", [
        {"name": "RegionID", "data_type": "Int64"},
        {"name": "Name", "data_type": "String"},
    ], rows=[{"RegionID": 1, "Name": "North"}, {"RegionID": 2, "Name": "South"}])
    b.add_table("Sales", [
        {"name": "RegionID", "data_type": "Int64"},
        {"name": "Product", "data_type": "String"},
        {"name": "Amount", "data_type": "Double"},
    ], rows=[{"RegionID": 1, "Product": "A", "Amount": 10.0},
             {"RegionID": 1, "Product": "B", "Amount": 5.0},
             {"RegionID": 2, "Product": "A", "Amount": 7.0}])
    b.add_relationship("Sales", "RegionID", "Region", "RegionID")
    b.add_measure("Sales", "Total", "SUM(Sales[Amount])", format_string="#,0.00")
    b.save(str(tmp_path / "report.pbix"))

    app = Starlette(routes=build_studio_routes(Studio(str(tmp_path))))
    with TestClient(app) as c:
        yield c
    for alias in [a for a, info in server._open_files.items() if str(tmp_path) in info["path"]]:
        server.pbix_close(alias, force=True)


def _open(client) -> str:
    r = client.post("/api/open", json={"file": "report.pbix"})
    assert r.status_code == 200, r.text
    return r.json()["alias"]


def _add(client, alias, **body):
    r = client.post("/api/visual/add", json={"alias": alias, "page": 0, **body})
    assert r.status_code == 200, r.text
    state = client.get(f"/api/state?alias={alias}").json()
    return state["pages"][0]["visuals"][-1]


def _data(client, alias, visual):
    r = client.get(f"/api/data?alias={alias}&page=0&index={visual['index']}")
    assert r.status_code == 200, r.text
    return r.json()


def test_ui_is_served(client):
    assert "pbix Studio" in client.get("/studio").text
    assert client.get("/studio/static/app.js").status_code == 200


def test_files_open_and_state(client):
    assert client.get("/api/files").json()["files"] == ["report.pbix"]
    alias = _open(client)
    assert _open(client) == alias  # opening again reuses the alias
    state = client.get(f"/api/state?alias={alias}").json()
    assert state["file"] == "report.pbix" and state["pages"]
    fields = client.get(f"/api/fields?alias={alias}").json()["tables"]
    sales = next(t for t in fields if t["name"] == "Sales")
    assert sales["measures"] == ["Total"]
    assert client.post("/api/open", json={"file": "../x.pbix"}).status_code == 400


def test_card_chart_table_slicer_data(client):
    alias = _open(client)
    card = _add(client, alias, chart="card", values=["[Total]"])
    assert _data(client, alias, card)["items"][0] == {"label": "Total", "value": 22.0, "format": "#,0.00"}

    bar = _add(client, alias, chart="bar", category="Region[Name]", values=["[Total]"])
    chart = _data(client, alias, bar)
    assert chart["kind"] == "chart"
    assert dict(zip(chart["categories"], chart["series"][0]["values"])) == {"North": 15.0, "South": 7.0}

    stacked = _add(client, alias, chart="stacked_column", category="Region[Name]", values=["[Total]"],
                   legend="Sales[Product]")
    data = _data(client, alias, stacked)
    by_series = {s["name"]: dict(zip(data["categories"], s["values"])) for s in data["series"]}
    assert by_series["A"] == {"North": 10.0, "South": 7.0} and by_series["B"]["North"] == 5.0

    table = _add(client, alias, chart="table", values=["Region[Name]", "[Total]"])
    rows = _data(client, alias, table)["rows"]
    assert sorted(rows) == [["North", 15.0], ["South", 7.0]]

    matrix = _add(client, alias, chart="matrix", category="Region[Name]", legend="Sales[Product]",
                  values=["[Total]"])
    grid = _data(client, alias, matrix)
    assert grid["columns"] == ["Name", "A", "B"]
    assert ["North", 10.0, 5.0] in grid["rows"]

    slicer = _add(client, alias, chart="slicer", category="Sales[Product]")
    assert _data(client, alias, slicer)["values"] == ["A", "B"]


def test_move_keeps_cached_data_and_grows_page(client):
    alias = _open(client)
    card = _add(client, alias, chart="card", values=["[Total]"])
    first = _data(client, alias, card)
    r = client.post("/api/visual/move", json={"alias": alias, "page": 0, "index": card["index"],
                                              "box": {"x": 40, "y": 2000, "width": 300, "height": 150}})
    assert r.status_code == 200, r.text
    page = client.get(f"/api/state?alias={alias}").json()["pages"][0]
    moved = page["visuals"][card["index"]]
    assert (moved["x"], moved["y"]) == (40, 2000) and page["height"] >= 2150
    assert _data(client, alias, moved) == first


def test_measure_edit_flow(client):
    alias = _open(client)
    bad = client.post("/api/validate", json={"alias": alias, "expression": "SUM(Sales[Nope])"}).json()
    assert bad["errors"]
    r = client.post("/api/measure", json={"alias": alias, "mode": "add", "table": "Sales", "name": "Double",
                                          "expression": "SUM(Sales[Nope])"})
    assert r.status_code == 400 and "DAX check failed" in r.json()["error"]
    r = client.post("/api/measure", json={"alias": alias, "mode": "add", "table": "Sales", "name": "Double",
                                          "expression": "[Total] * 2", "format": "#,0"})
    assert r.status_code == 200, r.text
    card = _add(client, alias, chart="card", values=["[Double]"])
    assert _data(client, alias, card)["items"][0]["value"] == 44.0
    client.post("/api/measure", json={"alias": alias, "mode": "update", "name": "Double", "expression": "[Total] * 3"})
    assert _data(client, alias, card)["items"][0]["value"] == 66.0
    got = client.get(f"/api/measure?alias={alias}&name=double").json()
    assert got["expression"] == "[Total] * 3" and got["table"] == "Sales"


def test_delete_page_and_save(client, tmp_path):
    alias = _open(client)
    before = client.get(f"/api/version?alias={alias}").json()["version"]
    card = _add(client, alias, chart="card", values=["[Total]"])
    assert client.get(f"/api/version?alias={alias}").json()["version"] != before
    n = len(client.get(f"/api/state?alias={alias}").json()["pages"][0]["visuals"])
    assert client.post("/api/visual/delete", json={"alias": alias, "page": 0, "index": card["index"]}).status_code == 200
    assert len(client.get(f"/api/state?alias={alias}").json()["pages"][0]["visuals"]) == n - 1
    assert client.post("/api/page/add", json={"alias": alias, "name": "Second"}).status_code == 200
    assert client.post("/api/save", json={"alias": alias, "file": "report.pbix"}).status_code == 400
    assert client.post("/api/save", json={"alias": alias, "file": "copy.pbix"}).status_code == 200
    assert (tmp_path / "copy.pbix").exists()


def test_simple_filters():
    flt = [{"expression": {}, "filter": {
        "From": [{"Name": "r", "Entity": "Region"}],
        "Where": [{"Condition": {"In": {
            "Expressions": [{"Column": {"Expression": {"SourceRef": {"Source": "r"}}, "Property": "Name"}}],
            "Values": [[{"Literal": {"Value": "'North'"}}], [{"Literal": {"Value": "3L"}}]]}}}]}},
        {"expression": {"Column": {"Expression": {"SourceRef": {"Entity": "T"}}, "Property": "C"}},
         "filter": {"Where": [{"Condition": {"Not": {}}}]}}]
    context, skipped = simple_filters(json.dumps(flt))
    assert context == {"Region.Name": ["North", 3]} and skipped == ["T[C]"]


def test_browser_login_cookie():
    import asyncio

    from pbix_mcp.authoring_cli import BearerTokenMiddleware

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def call(path, query=b"", headers=()):
        sent = []

        async def send(msg):
            sent.append(msg)

        await BearerTokenMiddleware(app, "tok")({"type": "http", "path": path, "query_string": query,
                                                 "headers": list(headers)}, None, send)
        return sent[0]

    assert asyncio.run(call("/studio"))["status"] == 401
    assert asyncio.run(call("/api/files", b"token=tok"))["status"] == 401  # query token only logs in /studio
    login = asyncio.run(call("/studio", b"token=tok"))
    assert login["status"] == 303
    cookie = dict(login["headers"])[b"set-cookie"]
    assert b"HttpOnly" in cookie and b"SameSite=Strict" in cookie
    assert asyncio.run(call("/api/files", headers=[(b"cookie", b"pbix_studio_token=tok")]))["status"] == 200
    assert asyncio.run(call("/api/files", headers=[(b"cookie", b"pbix_studio_token=bad")]))["status"] == 401


def test_hidden_visuals_and_groups():
    from pbix_mcp.studio import _with_groups, describe_visual

    def vc(cfg, z=0):
        return {"config": json.dumps(cfg), "x": 0, "y": 0, "width": 10, "height": 10, "z": z}

    raw = [
        vc({"name": "a", "singleVisual": {"visualType": "pieChart", "display": {"mode": "hidden"}}}, 1000),
        vc({"name": "g", "singleVisualGroup": {"displayName": "G", "display": {"mode": "hidden"}}}, 5000),
        vc({"name": "t", "parentGroupName": "g", "singleVisual": {"visualType": "textbox"}}, 0),
        vc({"name": "g2", "singleVisualGroup": {"displayName": "G2"}}, 7000),
        vc({"name": "t2", "parentGroupName": "g2", "singleVisual": {"visualType": "textbox"}}, 1000),
        vc({"name": "b", "singleVisual": {"visualType": "barChart"}}, 6000),
    ]
    vs = _with_groups([describe_visual(c, i) for i, c in enumerate(raw)])
    assert [v["hidden"] for v in vs] == [True, True, True, False, False, False]
    # a member draws just above its group, not at the bottom of the page
    order = [v["name"] for v in sorted(vs, key=lambda v: v["order"])]
    assert order == ["a", "g", "t", "b", "g2", "t2"]


def test_new_card_reference_labels_are_read_back():
    from pbix_mcp.studio import describe_visual

    single = {"visualType": "cardVisual", "projections": {"Data": [{"queryRef": "M.Loans YTD"}]},
              "objects": {"referenceLabel": [
                  {"properties": {"value": {"expr": {"Measure": {"Expression": {"SourceRef": {"Entity": "M"}},
                                                                 "Property": "Loans PYTD"}}}},
                   "selector": {"metadata": "M.Loans YTD", "id": "field-x", "order": 1}},
                  {"properties": {"value": {"expr": {"Measure": {"Expression": {"SourceRef": {"Entity": "M"}},
                                                                 "Property": "Loans LY"}}}},
                   "selector": {"metadata": "M.Loans YTD", "id": "field-y", "order": 0}}]}}
    v = describe_visual({"config": json.dumps({"singleVisual": single})}, 0)
    assert [r["name"] for r in v["references"]] == ["Loans LY", "Loans PYTD"]
    assert v["references"][0]["table"] == "M" and v["references"][0]["for"] == "M.Loans YTD"


def test_save_keeps_the_loaded_model(client):
    """Saving packs the working copy unchanged; reloading a large model after every save cost minutes."""
    alias = _open(client)
    server._get_dax_context(alias)
    client.post("/api/measure", json={"alias": alias, "mode": "add", "table": "Sales", "name": "Twice",
                                      "expression": "[Total] * 2"})
    ctx = server._dax_cache.get(alias)
    assert ctx is not None
    r = client.post("/api/save", json={"alias": alias, "file": "copy.pbix", "overwrite": True})
    assert r.status_code == 200, r.text
    assert server._dax_cache.get(alias) is ctx


def test_chart_order_follows_the_visual_sort():
    from types import SimpleNamespace

    from pbix_mcp.studio import Studio, visual_sort

    idx = SimpleNamespace(columns={"d": {"month": ("Month", "String")}})
    cat = {"kind": "column", "table": "D", "name": "Month"}
    meas = {"kind": "measure", "table": "M", "name": "Total"}
    cats = ["2024-02", "2024-01", None, "2024-03"]
    series = [{"name": "Total", "values": [5, 9, None, 1]}]

    def order(sort):
        return [cats[i] for i in Studio._chart_order({"sort": sort}, "columnChart", idx, cat, cats, series, [meas])]

    # stored sort on the category, both directions; blanks stay last
    assert order([{**cat, "dir": "asc"}]) == ["2024-01", "2024-02", "2024-03", None]
    assert order([{**cat, "dir": "desc"}]) == ["2024-03", "2024-02", "2024-01", None]
    # stored sort on the measure
    assert order([{**meas, "dir": "desc"}]) == ["2024-01", "2024-02", "2024-03", None]
    assert order([{**meas, "dir": "asc"}]) == ["2024-03", "2024-02", "2024-01", None]
    # no stored sort: a column chart sorts by value, a line chart by its axis
    assert order([]) == ["2024-01", "2024-02", "2024-03", None]
    line = Studio._chart_order({"sort": []}, "lineChart", idx, cat, cats, series, [meas])
    assert [cats[i] for i in line] == ["2024-01", "2024-02", "2024-03", None]
    # OrderBy is read from the prototype query, with its source aliases resolved
    single = {"prototypeQuery": {"From": [{"Name": "d", "Entity": "D"}], "OrderBy": [
        {"Direction": 1, "Expression": {"Column": {"Expression": {"SourceRef": {"Source": "d"}}, "Property": "Month"}}}]}}
    assert visual_sort(single) == [{**cat, "dir": "asc"}]


def test_local_only_guard_blocks_cross_site_requests(tmp_path):
    """Without a token, a page on another site could POST to the API (text/plain needs no preflight)."""
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from pbix_mcp.studio import LocalOnlyMiddleware

    app = LocalOnlyMiddleware(Starlette(routes=build_studio_routes(Studio(str(tmp_path)))), ["testserver"])
    with TestClient(app) as c:
        assert c.get("/api/files").status_code == 200
        assert c.post("/api/close", content='{"alias": "x"}', headers={"Content-Type": "text/plain"}).status_code == 415
        assert c.post("/api/close", json={"alias": "x"}, headers={"Origin": "http://evil.example"}).status_code == 403
        assert c.post("/api/close", json={"alias": "x"}, headers={"Origin": "null"}).status_code == 403
        assert c.get("/api/files", headers={"Host": "evil.example"}).status_code == 403
        # same-origin JSON from the page itself goes through to the API
        assert c.post("/api/close", json={"alias": "x"}, headers={"Origin": "http://testserver"}).status_code != 403


def test_pane_widths_are_kept_in_settings(tmp_path):
    from pbix_mcp.settings import Settings

    path = str(tmp_path / "s.json")
    Settings(path).update({"pane_widths": {"viz": 560, "data": 200}})
    assert Settings(path).get("pane_widths") == {"viz": 560, "data": 200}


def test_panes_have_resize_grips():
    from importlib.resources import files

    static = files("pbix_mcp") / "studio_static"
    html = (static / "index.html").read_text(encoding="utf-8")
    js = (static / "app.js").read_text(encoding="utf-8")
    assert 'class="col-grip" data-pane="viz"' in html and 'class="col-grip" data-pane="data"' in html
    assert "--viz-w" in (static / "app.css").read_text(encoding="utf-8")
    assert "pane_widths" in js
