# Open WebUI: model preset, knowledge base and automations

`pbix-mcp-openwebui` connects pbix-mcp to Open WebUI in one idempotent command.
It was written against Open WebUI **v0.14.0** and tested end to end against a
real v0.14.0 instance: the MCP connection, knowledge upload and sync, the model
preset in the chat UI, and a scheduled automation calling a pbix tool.

pbix-mcp itself never calls a language model. **Which model runs, with which
tools and which knowledge, is configured in Open WebUI**, and this kit writes
that configuration for you.

## What `setup` creates

| Step | In Open WebUI | Notes |
|---|---|---|
| MCP connection | Admin Panel > Settings > External Tools: `pbix-mcp`, type MCP, bearer token | Needs an admin API key |
| Knowledge base | Workspace > Knowledge: "Power BI semantic layer" | One Markdown document per report: tables, columns, measures with DAX, relationships, pages, visuals. No table rows |
| Model preset | Workspace > Models: "Power BI Builder" (`pbix-builder`) | Base model, system prompt, native function calling, temperature 0.2, the MCP tools and the knowledge base |
| Automation (optional) | Automations: "pbix: nightly knowledge sync" | Runs the preset daily; it calls `pbix_sync_knowledge` |

Users pick **Power BI Builder** in the model selector. To move everyone to a
different LLM, re-run `setup` with another `--base-model` (or change it in the
preset): nothing else changes.

The preset switches off Open WebUI's built-in tools (notes, calendar, memory,
chats...) except the knowledge-search ones. On a stock install that cuts the
tools a model is offered from 48 to 26 (20 pbix + 6 knowledge), which matters for
a local model. `--keep-builtin-tools` restores Open WebUI's defaults.

Re-running `setup` is safe: existing objects are updated in place, unchanged
knowledge documents are skipped, and edits an admin made to the preset in the
UI (tags, description, extra knowledge) are kept.

## Before you start

1. **API keys must be enabled** (off by default): Admin Panel > Settings >
   General > Enable API Keys, or `ENABLE_API_KEYS=true`. Then Settings >
   Account > API Keys > create one. Use an **admin** key for the MCP-connection
   step. If an admin turned on API-key endpoint restrictions, allow
   `/api/v1/configs`, `/api/v1/knowledge`, `/api/v1/files`, `/api/v1/models`,
   `/api/v1/automations`, `/api/v1/groups` and `/api/models`.
2. **Embeddings work offline.** Knowledge files are embedded on upload. An
   air-gapped Open WebUI needs an embedding model it can reach: a local one
   pre-downloaded into its data folder, or an OpenAI-compatible embedding
   endpoint (for example llama.cpp `--embedding`). Without one, uploads fail
   with a processing error. (`BYPASS_EMBEDDING_AND_RETRIEVAL=true` also works:
   whole documents are then given to the model instead of matching chunks.)
3. **The MCP server is running** with a token, reachable from **Open WebUI's
   server** (not from your browser):

```bash
set PBIX_MCP_TOKEN=<long random string>
set OPENWEBUI_URL=http://localhost:3000
set OPENWEBUI_API_KEY=sk-...
pbix-mcp-authoring --workspace D:\pbix-work --transport streamable-http --port 8765
```

`OPENWEBUI_URL` and `OPENWEBUI_API_KEY` on the MCP server enable the
`pbix_sync_knowledge` tool that the automation calls. The key stays on the
server; the model never sees it.

## Run it

Review the knowledge documents first. They are written locally and nothing is
uploaded:

```bash
pbix-mcp-openwebui docs --workspace D:\pbix-work --out D:\pbix-kb-review
```

Preview, then apply:

```bash
pbix-mcp-openwebui setup --url http://localhost:3000 --api-key sk-... --workspace D:\pbix-work --base-model deepseek-v4-flash --mcp-url http://host.docker.internal:8765/mcp --mcp-token <token> --group "Analytics Unit" --nightly 03:00 --dry-run
```

Drop `--dry-run` to apply. Options:

| Option | Meaning |
|---|---|
| `--base-model` | The model id exactly as Open WebUI lists it (the setup prints the list if it is wrong) |
| `--mcp-url` | As seen from Open WebUI's server. Open WebUI in Docker on the same Windows machine: `http://host.docker.internal:8765/mcp`, and start the MCP server with `--allowed-host host.docker.internal:8765` |
| `--group NAME` | Share the preset, knowledge base and connection with a group (repeatable). `--public` shares with everyone. Without either, only admins and the key's owner see them |
| `--nightly HH:MM` | Add the daily sync automation (the user's time zone in Open WebUI) |
| `--include-rls` | Also put security-role filter DAX in the knowledge base (role names are always included) |
| `--kb-name`, `--model-id`, `--model-name`, `--connection-id` | Rename what is created |
| `--skip-connection` | Leave MCP connections alone (non-admin key) |

Keys can come from the environment instead: `OPENWEBUI_URL`,
`OPENWEBUI_API_KEY`, `PBIX_MCP_TOKEN`, `PBIX_KB_NAME`.

## Keeping the knowledge base current

Three ways, pick one:

- **Automation** (`--nightly`): Open WebUI runs the preset on schedule and it
  calls `pbix_sync_knowledge`. Results appear in one ongoing chat.
- **Windows Task Scheduler**, with no model involved. Put the key in a script
  only the service account can read (not in the task's command line, which any
  user who can list tasks can see), e.g. `D:\pbix-jobs\kb-sync.cmd`:

```bash
set OPENWEBUI_URL=http://localhost:3000
set OPENWEBUI_API_KEY=sk-...
pbix-mcp-openwebui sync --workspace D:\pbix-work >> D:\pbix-jobs\kb-sync.log 2>&1
```

```bash
schtasks /create /sc daily /st 03:00 /tn "pbix knowledge sync" /tr "D:\pbix-jobs\kb-sync.cmd"
```

- **On demand**: ask Power BI Builder to "sync the Power BI knowledge base", or
  run `pbix-mcp-openwebui sync --workspace D:\pbix-work`.

The sync touches only files named `pbix-*.md` in that knowledge base. Your own
documents there (a KPI glossary, naming rules) are never modified, and attaching
them to the same knowledge base is a good way to ground the model.

## Troubleshooting

- **The pbix tools are missing in a chat.** Pick Power BI Builder from the
  model selector. Opening a chat through a `/?model=pbix-builder` link can
  skip the preset's tools (an Open WebUI front-end race seen in v0.14.0); the
  tools can also be switched on from the chat's **+** menu.
- **`A human session is required`** from an API call: Open WebUI refuses API
  keys on `/api/v1/auths/`; the kit never calls it. Upgrade the kit.
- **Upload fails with a processing error**: the embedding model is not
  reachable; see "Before you start", point 2.
- **The automation answers but nothing syncs**: the MCP server was started
  without `OPENWEBUI_URL` / `OPENWEBUI_API_KEY`, so `pbix_sync_knowledge` does
  not exist.
