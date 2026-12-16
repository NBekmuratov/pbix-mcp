"""Open WebUI kit: documents, sync and setup against a fake Open WebUI.

The fake reproduces the v0.14 behaviours the kit depends on, each observed
against a real Open WebUI 0.14.0: API keys are refused by /api/v1/auths/,
a missing model answers 404, uploads report a processing status, knowledge
lists are paged, and the stored file hash is SHA-256 of the text.
"""

from __future__ import annotations

import hashlib
import json
import uuid

import httpx
import pytest

from pbix_mcp import openwebui as ow


class FakeOpenWebUI:
    def __init__(self, admin: bool = True, base_models=("deepseek-v4-flash",)) -> None:
        self.admin = admin
        self.base_models = list(base_models)
        self.connections: list[dict] = []
        self.kbs: dict[str, dict] = {}
        self.files: dict[str, dict] = {}
        self.models: dict[str, dict] = {}
        self.automations: dict[str, dict] = {}
        self.calls: list[str] = []
        self.models_listed = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append(f"{method} {path}")
        q = dict(request.url.params)
        body = json.loads(request.content) if request.content and "json" in request.headers.get("content-type", "") else {}

        def ok(data):
            return httpx.Response(200, json=data)

        if path == "/api/v1/auths/":
            return httpx.Response(403, json={"detail": "A human session is required."})
        if path == "/api/v1/configs/connectors":
            if not self.admin:
                return httpx.Response(401, json={"detail": "unauthorized"})
            if method == "POST":
                self.connections = body["TOOL_SERVER_CONNECTIONS"]
            return ok({"TOOL_SERVER_CONNECTIONS": self.connections})
        if path == "/api/models":
            self.models_listed += 1
            return ok({"data": [{"id": m} for m in self.base_models + list(self.models)]})
        if path == "/api/v1/groups/":
            return ok([{"id": "g1", "name": "Analytics Unit"}])
        if path == "/api/v1/knowledge/":
            items = list(self.kbs.values())
            page = int(q.get("page", 1))
            return ok({"items": items[(page - 1) * 2: page * 2], "total": len(items)})  # 2 per page: forces paging
        if path == "/api/v1/knowledge/create":
            kb = {"id": str(uuid.uuid4()), "name": body["name"], "description": body["description"], "files": []}
            self.kbs[kb["id"]] = kb
            return ok(kb)
        if path.startswith("/api/v1/knowledge/") and path.endswith("/files"):
            kb = self.kbs[path.split("/")[4]]
            items = [self.files[f] for f in kb["files"]]
            page = int(q.get("page", 1))
            return ok({"items": items[(page - 1) * 30: page * 30], "total": len(items)})
        if path.endswith("/file/add"):
            kb = self.kbs[path.split("/")[4]]
            if self.files[body["file_id"]]["data"]["status"] != "completed":
                return httpx.Response(400, json={"detail": "file not processed"})
            kb["files"].append(body["file_id"])
            return ok({})
        if path.endswith("/file/remove"):
            kb = self.kbs[path.split("/")[4]]
            kb["files"].remove(body["file_id"])
            if q.get("delete_file") == "true":
                self.files.pop(body["file_id"], None)
            return ok({})
        if path == "/api/v1/files/":
            name, content = _multipart(request)
            fid = str(uuid.uuid4())
            self.files[fid] = {"id": fid, "filename": name, "hash": hashlib.sha256(content).hexdigest(),
                               "data": {"status": "completed"}, "meta": {"name": name}}
            return ok(self.files[fid])
        if path.endswith("/process/status"):
            return ok({"status": self.files[path.split("/")[4]]["data"]["status"]})
        if path == "/api/v1/models/model":
            m = self.models.get(q["id"])
            return ok(m) if m else httpx.Response(404, json={"detail": "not found"})
        if path in ("/api/v1/models/create", "/api/v1/models/model/update"):
            self.models[body["id"]] = body
            return ok(body)
        if path == "/api/v1/automations/list":
            return ok({"items": list(self.automations.values()), "total": len(self.automations)})
        if path == "/api/v1/automations/create":
            aid = str(uuid.uuid4())
            self.automations[aid] = {"id": aid, **body}
            return ok(self.automations[aid])
        if path.startswith("/api/v1/automations/") and path.endswith("/update"):
            aid = path.split("/")[4]
            self.automations[aid] = {"id": aid, **body}
            return ok(self.automations[aid])
        return httpx.Response(404, json={"detail": f"unexpected {method} {path}"})


def _multipart(request: httpx.Request) -> tuple[str, bytes]:
    raw = request.read()
    boundary = request.headers["content-type"].split("boundary=")[1].encode()
    for part in raw.split(b"--" + boundary):
        if b'name="file"' in part:
            head, _, content = part.partition(b"\r\n\r\n")
            name = head.split(b'filename="')[1].split(b'"')[0].decode()
            return name, content[:-2] if content.endswith(b"\r\n") else content  # the part separator only
    raise AssertionError("no file part")


@pytest.fixture
def workspace(tmp_path):
    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("KB")
    b.add_table("Region", [{"name": "RegionID", "data_type": "Int64"}, {"name": "Name", "data_type": "String"}],
                rows=[{"RegionID": 1, "Name": "North"}])
    b.add_table("Sales", [{"name": "RegionID", "data_type": "Int64"}, {"name": "Amount", "data_type": "Double"}],
                rows=[{"RegionID": 1, "Amount": 10.0}])
    b.add_relationship("Sales", "RegionID", "Region", "RegionID")
    b.add_measure("Sales", "Total", "SUM(Sales[Amount])", format_string="#,0")
    (tmp_path / "sub").mkdir()
    b.save(str(tmp_path / "sub" / "Branch KPIs.pbix"))
    return tmp_path


def _client(fake: FakeOpenWebUI) -> ow.OpenWebUI:
    return ow.OpenWebUI("http://owui.test", "sk-test", transport=httpx.MockTransport(fake))


def _setup_args(workspace, *extra):
    return ow.parse_args(["setup", "--url", "http://owui.test", "--api-key", "sk-test", "--workspace", str(workspace),
                          "--base-model", "deepseek-v4-flash", "--mcp-url", "http://host.docker.internal:8765/mcp",
                          "--mcp-token", "tok", *extra])


def test_document_is_metadata_only(workspace):
    docs = ow.workspace_documents(str(workspace), progress=lambda _: None)
    assert list(docs) == ["pbix-sub - Branch KPIs.md"]
    text = docs["pbix-sub - Branch KPIs.md"]
    assert "# Power BI report: Branch KPIs" in text
    assert "### Measure [Total] (Report: Branch KPIs)" in text and "SUM(Sales[Amount])" in text
    assert "`Sales[RegionID]` -> `Region[RegionID]`: many-to-one" in text
    assert "`Region[Name]` (String)" in text
    assert "North" not in text  # no row values


def test_sync_uploads_skips_replaces_and_prunes(workspace):
    fake = FakeOpenWebUI()
    client = _client(fake)
    kb = client.create_knowledge("KB", "d", None)
    fake.kbs[kb["id"]]["files"].append("manual")
    fake.files["manual"] = {"id": "manual", "filename": "glossary.md", "hash": "x", "data": {"status": "completed"}}

    docs = {"pbix-a.md": "A1", "pbix-b.md": "B1"}
    first = ow.sync_knowledge(client, kb["id"], docs, progress=lambda _: None)
    assert sorted(first.uploaded) == ["pbix-a.md", "pbix-b.md"]

    second = ow.sync_knowledge(client, kb["id"], {"pbix-a.md": "A1", "pbix-b.md": "B2"}, progress=lambda _: None)
    assert second.unchanged == ["pbix-a.md"] and second.uploaded == ["pbix-b.md"]

    third = ow.sync_knowledge(client, kb["id"], {"pbix-a.md": "A1"}, progress=lambda _: None)
    assert third.removed == ["pbix-b.md"]
    names = sorted(fake.files[f]["filename"] for f in fake.kbs[kb["id"]]["files"])
    assert names == ["glossary.md", "pbix-a.md"]  # someone else's file untouched, no duplicates


def test_setup_creates_everything_then_is_idempotent(workspace):
    fake = FakeOpenWebUI()
    client = _client(fake)
    lines: list[str] = []
    assert ow.run_setup(_setup_args(workspace, "--nightly", "03:30", "--group", "Analytics Unit"), client,
                        log=lines.append) == 0

    conn = fake.connections[0]
    assert conn["type"] == "mcp" and conn["auth_type"] == "bearer" and conn["key"] == "tok"
    assert conn["info"]["id"] == "pbix-mcp" and conn["config"]["access_grants"][0]["principal_id"] == "g1"

    (kb,) = fake.kbs.values()
    assert [fake.files[f]["filename"] for f in kb["files"]] == ["pbix-sub - Branch KPIs.md"]

    model = fake.models["pbix-builder"]
    assert model["base_model_id"] == "deepseek-v4-flash"
    assert model["meta"]["toolIds"] == ["server:mcp:pbix-mcp"]
    assert model["meta"]["knowledge"][0]["id"] == kb["id"]
    assert model["meta"]["builtinTools"]["knowledge"] is True and model["meta"]["builtinTools"]["notes"] is False
    assert model["params"]["function_calling"] == "native" and "pbix_add_measure" in model["params"]["system"]
    assert fake.models_listed >= 2  # listing after the save reloads Open WebUI's model cache

    (auto,) = fake.automations.values()
    assert auto["data"]["triggers"][0]["rrule"] == "RRULE:FREQ=DAILY;BYHOUR=3;BYMINUTE=30;BYSECOND=0"
    assert auto["data"]["action"]["model_id"] == "pbix-builder"

    # An admin's own edit to the preset survives a re-run; nothing is duplicated.
    fake.models["pbix-builder"]["meta"]["tags"] = ["finance"]
    lines.clear()
    assert ow.run_setup(_setup_args(workspace, "--nightly", "03:30", "--group", "Analytics Unit"), client,
                        log=lines.append) == 0
    assert any("already points at" in line for line in lines)
    assert any("1 unchanged" in line for line in lines)
    assert len(fake.connections) == 1 and len(fake.kbs) == 1 and len(fake.automations) == 1
    assert fake.models["pbix-builder"]["meta"]["tags"] == ["finance"]

    ow.run_setup(_setup_args(workspace, "--keep-builtin-tools"), client, log=lambda _: None)
    assert "builtinTools" not in fake.models["pbix-builder"]["meta"]


def test_dry_run_changes_nothing(workspace):
    fake = FakeOpenWebUI()
    assert ow.run_setup(_setup_args(workspace, "--dry-run", "--nightly", "03:00"), _client(fake),
                        log=lambda _: None) == 0
    assert not fake.connections and not fake.kbs and not fake.models and not fake.automations
    assert not any(c.startswith("POST") for c in fake.calls)


def test_non_admin_key_skips_connection(workspace):
    fake = FakeOpenWebUI(admin=False)
    lines: list[str] = []
    assert ow.run_setup(_setup_args(workspace), _client(fake), log=lines.append) == 1
    assert any("needs an admin API key" in line for line in lines)
    assert "pbix-builder" in fake.models  # the rest still applied


def test_unknown_base_model_and_group(workspace):
    lines: list[str] = []
    args = ow.parse_args(["setup", "--url", "u", "--api-key", "k", "--workspace", str(workspace),
                          "--base-model", "gpt-nope", "--skip-connection"])
    assert ow.run_setup(args, _client(FakeOpenWebUI()), log=lines.append) == 2
    assert any("not found" in line for line in lines)
    with pytest.raises(ow.OpenWebUIError, match="Unknown group"):
        ow.run_setup(_setup_args(workspace, "--group", "Nope"), _client(FakeOpenWebUI()), log=lambda _: None)


def test_cli_docs_and_validation(workspace, tmp_path, capsys):
    out = tmp_path / "docs"
    assert ow.main(["docs", "--workspace", str(workspace), "--out", str(out)]) == 0
    assert (out / "pbix-sub - Branch KPIs.md").exists()
    with pytest.raises(SystemExit):
        ow.parse_args(["setup", "--url", "u", "--api-key", "k", "--workspace", "w", "--base-model", "m",
                       "--nightly", "25:00"])


def test_sync_tool_only_when_configured(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENWEBUI_URL", raising=False)
    assert ow.make_sync_tool(str(tmp_path)) is None
    monkeypatch.setenv("OPENWEBUI_URL", "http://owui.test")
    monkeypatch.setenv("OPENWEBUI_API_KEY", "sk-test")
    assert ow.make_sync_tool(str(tmp_path)).__name__ == "pbix_sync_knowledge"

    import asyncio

    from pbix_mcp.authoring import build_authoring_server

    names = {t.name for t in asyncio.run(build_authoring_server(str(tmp_path)).list_tools())}
    assert "pbix_sync_knowledge" in names
