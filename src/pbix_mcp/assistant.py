"""AI assistant for the open report, through an Open WebUI server.

The model runs in Open WebUI; the tools run here, on the open .pbix:

* ``GET /api/models`` lists base models and presets (workspace models).
* Before each user message the app searches the chosen preset's knowledge
  bases itself (``POST /api/v1/retrieval/query/collection``, Open WebUI's own
  embeddings and hybrid search) and puts the best passages in the prompt. The
  model can search again with the ``search_knowledge`` tool.
* ``POST /api/chat/completions`` with the app's own ``tools``: Open WebUI passes
  caller tools through unchanged and returns the model's tool calls, which the
  app executes locally and answers.

Retrieval is done by the app rather than by passing ``files`` because, with
``files``, Open WebUI first asks the model what to search (an extra model call
per message) and rewrites the user's message around the retrieved context,
which confuses local models doing tool calls (observed on Open WebUI 0.14).
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, cast

MAX_STEPS = 30  # default model rounds per message; the assistant_max_steps setting overrides it
MAX_REPEATS = 3  # the same failing call this many times in a row ends the run
MAX_TOOL_RESULT = 6000
CONTEXT_PASSAGES = 4

ASSISTANT_TOOLS = (
    "pbix_list_fields", "pbix_validate_dax", "pbix_add_measure", "pbix_update_measure",
    "pbix_add_calculated_column", "pbix_add_calculated_table", "pbix_add_relationship",
    "pbix_get_pages", "pbix_get_page_visuals", "pbix_add_page", "pbix_add_chart", "pbix_move_visual",
    "pbix_remove_visual", "pbix_format_visual",
    # layout and model metadata from the extended set; nothing that returns data values
    "pbix_rename_page", "pbix_reorder_pages", "pbix_duplicate_page", "pbix_remove_page", "pbix_set_page_visibility",
    "pbix_format_page", "pbix_duplicate_visual", "pbix_set_visual_sort", "pbix_get_visual_detail",
    "pbix_add_bookmark", "pbix_get_bookmarks", "pbix_get_theme", "pbix_set_theme", "pbix_recolor",
    "pbix_get_model_measures", "pbix_get_model_relationships", "pbix_datamodel_modify_measure",
    "pbix_datamodel_set_measure_category", "pbix_datamodel_modify_column", "pbix_set_sort_by_column", "pbix_doctor",
    "pbix_model_audit", "pbix_apply_model_fixes", "pbix_remove_unused_columns",
)

SYSTEM = """\
You are the assistant inside pbix Studio, editing the Power BI report "{file}" that the user has open.
Data is loaded in Power BI Desktop; you work on the model and the report: measures, calculated columns
and tables, relationships, pages and visuals. Your tool calls change the open report immediately and the
user sees each change on the canvas; nothing is saved until the user clicks Save.

Rules:
1. Use exact names from pbix_list_fields. Columns are Table[Column] ('Table name'[Column] with spaces);
   measures are [Measure].
2. Follow the organization's definitions in the knowledge passages below and from search_knowledge; reuse an
   existing measure with the same meaning instead of adding a duplicate.
3. If a DAX check fails, fix exactly what it reports and try again.
4. For a KPI card use chart "new_card" (Power BI's new Card visual); use "card" only when the user asks
   for the classic card.
5. Never put table rows in your answer. Report what you changed, briefly.
6. pbix_apply_model_fixes and pbix_remove_unused_columns: run the preview first, show it, and call again
   with apply=true only after the user says yes in a later message.

Report pages: {pages}

{knowledge}"""


class AssistantError(RuntimeError):
    """Configuration or server problem; the message is for the user."""


class OpenWebUI:
    """Minimal Open WebUI client for the assistant."""

    def __init__(self, url: str, api_key: str, ca_bundle: str = "", timeout: float = 600.0,
                 name: str = "Open WebUI") -> None:
        import httpx

        self.name = name or "Open WebUI"
        if not url or not api_key:
            raise AssistantError(f"Set the {self.name} URL and API key in Settings.")
        self.http = httpx.Client(base_url=url.rstrip("/"), timeout=timeout, verify=ca_bundle or True,
                                 headers={"Authorization": f"Bearer {api_key}"})

    def _call(self, method: str, path: str, **kw) -> Any:
        try:
            r = self.http.request(method, path, **kw)
        except Exception as exc:  # noqa: BLE001 - network errors carry the useful text
            raise AssistantError(f"Cannot reach {self.name}: {exc}") from exc
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            hint = " (check the API key, and that API keys are enabled)" if r.status_code in (401, 403) else ""
            raise AssistantError(f"{self.name} answered {r.status_code}: {str(detail)[:300]}{hint}")
        return r.json()

    def models(self) -> list[dict]:
        data = self._call("GET", "/api/models")
        items = data.get("data", data) if isinstance(data, dict) else data
        out = []
        for m in items or []:
            info = m.get("info") or {}
            meta = info.get("meta") or {}
            out.append({"id": m["id"], "name": m.get("name") or m["id"],
                        "preset_of": info.get("base_model_id"),
                        "knowledge": len(meta.get("knowledge") or [])})
        return sorted(out, key=lambda m: (m["preset_of"] is None, m["name"].lower()))

    def knowledge_ids(self, model_id: str) -> list[dict]:
        try:
            model = self._call("GET", "/api/v1/models/model", params={"id": model_id})
        except AssistantError:
            return []  # a base model has no workspace entry
        refs = ((model or {}).get("meta") or {}).get("knowledge") or []
        out = []
        for k in refs:
            if isinstance(k, dict) and k.get("id"):
                out.append({"id": k["id"], "name": k.get("name") or k["id"]})
            for cn in (k.get("collection_names") or []) if isinstance(k, dict) else []:
                out.append({"id": cn, "name": k.get("name") or cn})
        return out

    def search(self, collections: list[str], query: str, k: int = 5) -> list[dict]:
        if not collections or not query.strip():
            return []
        res = self._call("POST", "/api/v1/retrieval/query/collection",
                         json={"collection_names": collections, "query": query, "k": k})
        docs, metas = (res.get("documents") or [[]])[0], (res.get("metadatas") or [[]])[0]
        scores = (res.get("distances") or [[None] * len(docs)])[0]
        return [{"text": d, "source": (m or {}).get("name") or (m or {}).get("source") or "knowledge",
                 "score": s} for d, m, s in zip(docs, metas, scores)]

    def chat(self, model: str, messages: list[dict], tools: list[dict]) -> dict:
        data = self._call("POST", "/api/chat/completions",
                          json={"model": model, "messages": messages, "tools": tools, "stream": False})
        try:
            return cast("dict", data["choices"][0]["message"])
        except (KeyError, IndexError, TypeError) as exc:
            raise AssistantError(f"Unexpected answer from {self.name}: {str(data)[:300]}") from exc


def tool_specs(workspace: str) -> tuple[list[dict], dict[str, Any]]:
    """OpenAI tool definitions (alias removed) and the functions behind them."""
    from pbix_mcp.authoring import build_authoring_server

    app = build_authoring_server(workspace, include_eval=False)
    registered = {t.name: t for t in app._tool_manager.list_tools()}
    specs, fns = [], {}
    for name in ASSISTANT_TOOLS:
        tool = registered.get(name)
        if tool is None:
            continue
        schema = json.loads(json.dumps(tool.parameters))
        schema.get("properties", {}).pop("alias", None)
        schema["required"] = [r for r in schema.get("required", []) if r != "alias"]
        schema.pop("title", None)
        specs.append({"type": "function", "function": {"name": name, "description": (tool.description or "")[:900],
                                                       "parameters": schema}})
        fns[name] = getattr(tool.fn, "__wrapped__", tool.fn)  # the plain function; callers hold the locks
    specs.append({"type": "function", "function": {
        "name": "search_knowledge",
        "description": "Search the knowledge bases (data definitions, KPI methodology) for this preset.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}})
    return specs, fns


class Conversation:
    """One assistant conversation about one open report."""

    def __init__(self, alias: str) -> None:
        self.alias = alias
        self.messages: list[dict] = []
        self.log: list[dict] = []
        self.status = "idle"
        self.error = ""
        self.stop = False
        self.paused = False  # hit the step limit; "continue" resumes with the same history
        self.system: dict = {}
        self.model = ""
        self.lock = threading.Lock()

    def snapshot(self) -> dict:
        return {"status": self.status, "error": self.error, "log": list(self.log), "paused": self.paused}


class Assistant:
    def __init__(self, studio) -> None:
        self.studio = studio
        self.conversations: dict[str, Conversation] = {}
        self._tools: tuple[list[dict], dict] | None = None

    def client(self) -> OpenWebUI:
        st = self.studio.settings
        return OpenWebUI(st.get("owui_url"), st.secret("owui_api_key"), st.get("owui_ca_bundle") or "",
                         name=st.get("owui_name") or "Open WebUI")

    def models(self) -> list[dict]:
        return self.client().models()

    def state(self, alias: str) -> dict:
        conv = self.conversations.get(alias)
        return conv.snapshot() if conv else {"status": "idle", "error": "", "log": [], "paused": False}

    def reset(self, alias: str) -> dict:
        self.conversations.pop(alias, None)
        return {"status": "idle"}

    def stop(self, alias: str) -> dict:
        if alias in self.conversations:
            self.conversations[alias].stop = True
        return {"status": "stopping"}

    def send(self, alias: str, model: str, text: str) -> dict:
        if not text.strip():
            raise AssistantError("Type a message.")
        if not model:
            raise AssistantError("Choose a model or preset.")
        self.studio._info(alias)
        conv = self.conversations.setdefault(alias, Conversation(alias))
        if conv.status == "running":
            raise AssistantError("The assistant is still working on the previous message.")
        conv.status, conv.error, conv.stop, conv.paused = "running", "", False, False
        conv.log.append({"role": "user", "text": text})
        threading.Thread(target=self._run, args=(conv, model, text), daemon=True).start()
        return {"status": "running"}

    def resume(self, alias: str, model: str = "") -> dict:
        """Carry on after the step limit, with the same history and knowledge passages."""
        conv = self.conversations.get(alias)
        if conv is None or not conv.paused:
            raise AssistantError("Nothing to continue.")
        if conv.status == "running":
            raise AssistantError("The assistant is still working.")
        conv.status, conv.error, conv.stop, conv.paused = "running", "", False, False
        conv.log.append({"role": "note", "text": "Continuing…"})
        threading.Thread(target=self._run, args=(conv, model or conv.model, None), daemon=True).start()
        return {"status": "running"}

    def max_steps(self) -> int:
        try:
            return max(1, min(200, int(self.studio.settings.get("assistant_max_steps") or MAX_STEPS)))
        except (TypeError, ValueError):
            return MAX_STEPS

    # -- the loop ---------------------------------------------------------

    def _system(self, alias: str, passages: list[dict]) -> str:
        state = self.studio.state(alias)
        pages = ", ".join(f"{p['index']}: {p['name']}" for p in state["pages"])
        knowledge = ""
        if passages:
            knowledge = "Knowledge passages retrieved for the latest message:\n" + "\n".join(
                f"[{i + 1}] ({p['source']}) {p['text'][:1200]}" for i, p in enumerate(passages))
        return SYSTEM.format(file=state["file"], pages=pages or "(none)", knowledge=knowledge)

    def _run(self, conv: Conversation, model: str, text: str | None) -> None:
        """One run of the tool loop; ``text`` None resumes a paused run."""
        try:
            client = self.client()
            if self._tools is None:
                self._tools = tool_specs(self.studio.workspace)
            specs, fns = self._tools
            collections = [k["id"] for k in client.knowledge_ids(model)]
            if text is not None:
                passages = client.search(collections, text, CONTEXT_PASSAGES)
                if passages:
                    conv.log.append({"role": "knowledge", "text": f"{len(passages)} passage(s) from "
                                     + ", ".join(sorted({p['source'] for p in passages}))})
                conv.system = {"role": "system", "content": self._system(conv.alias, passages)}
                conv.messages.append({"role": "user", "content": text})
            conv.model = model
            system = conv.system or {"role": "system", "content": self._system(conv.alias, [])}
            limit = self.max_steps()
            last_failure, repeats = "", 0
            for _ in range(limit):
                if conv.stop:
                    conv.log.append({"role": "note", "text": "Stopped."})
                    break
                reply = client.chat(model, [system] + conv.messages, specs)
                calls = reply.get("tool_calls") or []
                conv.messages.append({"role": "assistant", "content": reply.get("content") or "",
                                      **({"tool_calls": calls} if calls else {})})
                if reply.get("content"):
                    conv.log.append({"role": "assistant", "text": reply["content"]})
                if not calls:
                    break
                for call in calls:
                    result = self._execute(conv.alias, call, fns, client, collections)
                    conv.messages.append({"role": "tool", "tool_call_id": call.get("id"),
                                          "content": result[:MAX_TOOL_RESULT]})
                    failed = not conv.log[-1].get("ok", True)
                    key = json.dumps(call.get("function") or {}, sort_keys=True) if failed else ""
                    repeats = repeats + 1 if failed and key == last_failure else (1 if failed else 0)
                    last_failure = key
                if repeats >= MAX_REPEATS:
                    conv.log.append({"role": "note", "text": f"Stopped: the same call failed {repeats} times in a "
                                     "row. Rephrase the request or fix what the error says."})
                    break
            else:
                conv.paused = True
                conv.log.append({"role": "note", "text": f"Paused after {limit} steps. Continue to let it go on, "
                                 "or raise the limit in ⚙."})
            conv.status = "idle"
        except Exception as exc:  # noqa: BLE001 - shown in the panel
            conv.status, conv.error = "error", str(exc)

    def _execute(self, alias: str, call: dict, fns: dict, client: OpenWebUI, collections: list[str]) -> str:
        fn = (call.get("function") or {})
        name = fn.get("name", "")
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {}
        entry = {"role": "tool", "name": name, "args": _summarize(args)}
        started = time.monotonic()
        try:
            if name == "search_knowledge":
                hits = client.search(collections, str(args.get("query", "")), 5)
                result = json.dumps({"success": True, "passages": [
                    {"source": h["source"], "text": h["text"][:1500]} for h in hits]}, ensure_ascii=False)
            elif name in fns:
                with self.studio.lock, self.studio.engine_lock:
                    result = fns[name](alias=alias, **args)
                    self.studio._data_cache.clear()
            else:
                result = json.dumps({"success": False, "message": f"Unknown tool {name}."})
            ok = json.loads(result).get("success", False)
            entry.update(ok=ok, text=(json.loads(result).get("message") or "")[:300])
        except TypeError as exc:
            result = json.dumps({"success": False, "message": f"Bad arguments for {name}: {exc}"})
            entry.update(ok=False, text=str(exc)[:300])
        except Exception as exc:  # noqa: BLE001
            result = json.dumps({"success": False, "message": str(exc)})
            entry.update(ok=False, text=str(exc)[:300])
        entry["seconds"] = round(time.monotonic() - started, 1)
        self.conversations[alias].log.append(entry)
        return result


def _summarize(args: dict) -> str:
    parts = []
    for k, v in args.items():
        s = json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v
        parts.append(f"{k}={s[:80]}")
    return ", ".join(parts)[:240]
