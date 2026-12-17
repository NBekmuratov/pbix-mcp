"""The Studio's AI assistant: OpenWebUI client parsing and the tool loop."""

from __future__ import annotations

import json
import time

import httpx
import pytest

from pbix_mcp import server
from pbix_mcp.assistant import Assistant, AssistantError, OpenWebUI, tool_specs
from pbix_mcp.studio import Studio


def _client(handler) -> OpenWebUI:
    dm = OpenWebUI("http://owui.test", "sk-test")
    dm.http = httpx.Client(base_url="http://owui.test", transport=httpx.MockTransport(handler),
                           headers={"Authorization": "Bearer sk-test"})
    return dm


def test_client_requires_url_and_key():
    with pytest.raises(AssistantError, match="URL and API key"):
        OpenWebUI("", "sk")
    with pytest.raises(AssistantError, match="URL and API key"):
        OpenWebUI("http://x", "")


def test_models_put_presets_first_and_count_knowledge():
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer sk-test"
        return httpx.Response(200, json={"data": [
            {"id": "deepseek", "name": "deepseek"},
            {"id": "analyst", "name": "Analyst",
             "info": {"base_model_id": "deepseek", "meta": {"knowledge": [{"id": "kb1"}, {"id": "kb2"}]}}},
        ]})

    models = _client(handler).models()
    assert [m["id"] for m in models] == ["analyst", "deepseek"]
    assert models[0] == {"id": "analyst", "name": "Analyst", "preset_of": "deepseek", "knowledge": 2}


def test_knowledge_and_search_requests():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/models/model":
            if req.url.params["id"] == "base":
                return httpx.Response(401, json={"detail": "not found"})
            return httpx.Response(200, json={"meta": {"knowledge": [
                {"id": "kb1", "name": "DWH dictionary"}, {"name": "Files", "collection_names": ["file-9"]}]}})
        seen["search"] = json.loads(req.content)
        return httpx.Response(200, json={"documents": [["Revenue is net of VAT."]],
                                         "metadatas": [[{"name": "dict.md"}]], "distances": [[0.8]]})

    dm = _client(handler)
    assert dm.knowledge_ids("base") == []
    ids = dm.knowledge_ids("analyst")
    assert [k["id"] for k in ids] == ["kb1", "file-9"]
    hits = dm.search(["kb1", "file-9"], "revenue", 3)
    assert seen["search"] == {"collection_names": ["kb1", "file-9"], "query": "revenue", "k": 3}
    assert hits == [{"text": "Revenue is net of VAT.", "source": "dict.md", "score": 0.8}]
    assert dm.search([], "revenue") == []


def test_auth_errors_carry_a_hint():
    dm = _client(lambda req: httpx.Response(403, json={"detail": "API key not allowed"}))
    with pytest.raises(AssistantError, match="403.*API keys are enabled"):
        dm.models()


def test_tool_specs_drop_alias_and_add_search(tmp_path):
    specs, fns = tool_specs(str(tmp_path))
    names = {s["function"]["name"] for s in specs}
    assert "search_knowledge" in names and "pbix_add_measure" in names
    assert "pbix_open" not in names  # the Studio owns opening and saving
    for s in specs:
        props = s["function"]["parameters"].get("properties", {})
        assert "alias" not in props
        assert "alias" not in s["function"]["parameters"].get("required", [])
    assert set(fns) == names - {"search_knowledge"}


class FakeOpenWebUI:
    """Scripted stand-in: search, then add a measure, then answer."""

    def __init__(self, plan):
        self.plan = list(plan)
        self.requests = []

    def knowledge_ids(self, model):
        return [{"id": "kb1", "name": "dict"}]

    def search(self, collections, query, k=5):
        return [{"text": f"Definition for {query}", "source": "dict.md", "score": 1.0}]

    def chat(self, model, messages, tools):
        self.requests.append(messages)
        step = self.plan.pop(0)
        if isinstance(step, str):
            return {"content": step}
        return {"content": "", "tool_calls": [{"id": f"c{len(self.requests)}", "type": "function",
                                               "function": {"name": step[0], "arguments": json.dumps(step[1])}}]}


@pytest.fixture
def studio(tmp_path):
    from pbix_mcp.builder import PBIXBuilder

    b = PBIXBuilder("Assist")
    b.add_table("Sales", [{"name": "Product", "data_type": "String"}, {"name": "Amount", "data_type": "Double"}],
                rows=[{"Product": "A", "Amount": 10.0}, {"Product": "B", "Amount": 5.0}])
    b.save(str(tmp_path / "report.pbix"))
    st = Studio(str(tmp_path))
    alias = st.open("report.pbix")["alias"]
    yield st, alias
    for a in [a for a, info in server._open_files.items() if str(tmp_path) in info["path"]]:
        server.pbix_close(a, force=True)


def _wait(asst, alias, timeout=60):
    end = time.monotonic() + timeout
    while asst.state(alias)["status"] == "running" and time.monotonic() < end:
        time.sleep(0.05)
    return asst.state(alias)


def test_loop_runs_tools_on_the_open_report(studio, monkeypatch):
    st, alias = studio
    fake = FakeOpenWebUI([
        ("search_knowledge", {"query": "sales"}),
        ("pbix_add_measure", {"table": "Sales", "name": "Total Sales", "expression": "SUM(Sales[Amount])"}),
        ("pbix_nope", {}),
        "Added Total Sales.",
    ])
    asst = Assistant(st)
    monkeypatch.setattr(asst, "client", lambda: fake)
    asst.send(alias, "analyst", "Add total sales")
    state = _wait(asst, alias)
    assert state["status"] == "idle", state
    roles = [(e["role"], e.get("name"), e.get("ok")) for e in state["log"]]
    assert roles == [("user", None, None), ("knowledge", None, None), ("tool", "search_knowledge", True),
                     ("tool", "pbix_add_measure", True), ("tool", "pbix_nope", False),
                     ("assistant", None, None)]
    system = fake.requests[0][0]
    assert system["role"] == "system" and "Definition for Add total sales" in system["content"]
    tool_msgs = [m for m in fake.requests[-1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2", "c3"]
    assert "Total Sales" in json.dumps(st.fields(alias))

    # the conversation continues, and a busy conversation refuses a second message
    asst.conversations[alias].status = "running"
    with pytest.raises(AssistantError, match="still working"):
        asst.send(alias, "analyst", "again")
    asst.conversations[alias].status = "idle"
    asst.reset(alias)
    assert asst.state(alias) == {"status": "idle", "error": "", "log": [], "paused": False}


def test_loop_reports_errors_and_validates_input(studio, monkeypatch):
    st, alias = studio
    asst = Assistant(st)
    with pytest.raises(AssistantError, match="Type a message"):
        asst.send(alias, "m", "  ")
    with pytest.raises(AssistantError, match="Choose a model"):
        asst.send(alias, "", "hi")

    class Broken(FakeOpenWebUI):
        def chat(self, model, messages, tools):
            raise AssistantError("OpenWebUI answered 500: boom")

    monkeypatch.setattr(asst, "client", lambda: Broken([]))
    asst.send(alias, "m", "hi")
    state = _wait(asst, alias)
    assert state["status"] == "error" and "boom" in state["error"]


def test_step_limit_pauses_and_continue_resumes(studio, monkeypatch):
    st, alias = studio
    st.settings.update({"assistant_max_steps": 2})
    fake = FakeOpenWebUI([
        ("pbix_list_fields", {}),
        ("pbix_get_pages", {}),
        ("pbix_list_fields", {"table": "Sales"}),
        "All done.",
    ])
    asst = Assistant(st)
    monkeypatch.setattr(asst, "client", lambda: fake)
    asst.send(alias, "m", "look around")
    state = _wait(asst, alias)
    assert state["paused"] and state["status"] == "idle"
    assert "Paused after 2 steps" in state["log"][-1]["text"]
    assert len(fake.requests) == 2

    asst.resume(alias)
    state = _wait(asst, alias)
    assert not state["paused"] and state["log"][-1] == {"role": "assistant", "text": "All done."}
    # resumed with the full history: no second user message, the same system prompt
    assert [m["role"] for m in fake.requests[-1]].count("user") == 1
    assert fake.requests[-1][0] == fake.requests[0][0]
    with pytest.raises(AssistantError, match="Nothing to continue"):
        asst.resume(alias)


def test_repeated_failing_call_stops_the_run(studio, monkeypatch):
    st, alias = studio
    bad = ("pbix_add_measure", {"table": "Nope", "name": "X", "expression": "1"})
    fake = FakeOpenWebUI([bad, bad, bad, "never reached"])
    asst = Assistant(st)
    monkeypatch.setattr(asst, "client", lambda: fake)
    asst.send(alias, "m", "add X")
    state = _wait(asst, alias)
    assert "failed 3 times in a row" in state["log"][-1]["text"]
    assert len(fake.requests) == 3 and not state["paused"]
