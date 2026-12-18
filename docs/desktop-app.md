# PBIX Studio desktop app

PBIX Studio edits a local `.pbix` file in a native Windows window: open it,
add measures, calculated tables and columns, relationships and visuals, save
it, then open the saved file in Power BI Desktop (Report Server) and upload it
to the portal yourself. Studio never connects to Report Server.

Data loading stays in Power BI Desktop. Load and refresh the tables there;
Studio works on the model as saved.

## Get the app

**Prebuilt.** Download the zip from the
[latest release](https://github.com/nbekmuratov/pbix-mcp/releases/latest),
unzip it anywhere and start `PBIX Studio.exe`. The app isn't code-signed, so
SmartScreen may warn: **More info → Run anyway**.

Releases are built by the **Desktop app (.exe)** workflow. To publish one, run
it from the Actions tab with **release** set to the next tag (e.g.
`studio-v0.2.0`), or push such a tag. Left empty, a run builds a test zip,
kept as a run artifact for 30 days.

The build tests the frozen app before uploading it: `PBIX Studio.exe
--selftest` builds a small report, opens it, adds a measure and saves it.

**From source** (Python 3.10-3.13):

```bash
pip install "pbix-mcp[desktop] @ git+https://github.com/nbekmuratov/pbix-mcp@main"
```

```bash
pbix-studio-desktop
```

`pbix-studio-desktop report.pbix` opens a file at start, `--browser` uses the
default browser instead of a window, and `--mcp` also serves the MCP endpoint
on the same local port (it prints the URL and token).

The window uses Microsoft Edge WebView2, which ships with Windows 10 and 11.
The app listens on 127.0.0.1 only, on a random port, behind a random token.

Settings live in `%LOCALAPPDATA%\pbix-studio\`. Secrets (the Open WebUI API
key, a PostgreSQL password) go to Windows Credential Manager, never into a
settings file.

### If the window does not open

Studio then opens in your default browser and keeps working. The reason is in
`%LOCALAPPDATA%\pbix-studio\pbix-studio.log`. Before 0.1.8, a zip extracted
with Explorer could fail with "Failed to resolve Python.Runtime.Loader.Initialize",
because Windows marks downloaded files and .NET refuses them. The app now
clears that mark itself. With an older version, right-click the zip →
Properties → Unblock before extracting.

## Working on a report

1. **Recent reports… → Open a .pbix file…** and pick the file.
2. Edit: pages, visuals, measures, the model (below).
3. **Save as…** writes a new file. By default it is the original name with
   ` - edited` appended. Overwriting keeps a backup.
4. Open the saved file in Power BI Desktop (Report Server), check it, upload.

The canvas, visual builder, formatting and measure editor are described in
[authoring.md](authoring.md#studio-the-web-editor).

## Modeling

The **Model** button and the AI assistant add these objects:

| Object | How it is written |
|---|---|
| Measure | Metadata only |
| Calculated table | Computed from the tables the expression references, then stored like a Desktop-computed table |
| Calculated column | Computed row by row on the target table and stored with the table's data |
| Relationship | Many-to-one, single or both directions. Studio builds the join index Power BI uses (its format was checked against all 26 relationships in a real report). If a path between the two tables already exists, the new relationship is created inactive |
| Column properties | Format string, description, hidden, summarize-by, sort-by column |

These edits are **in place**. Studio adds the new object to the existing
model and leaves every other table's data as it is. It does not rebuild or
re-encode the model, so other tables' data and Power Query stay as they are.
Every DAX expression is checked before anything is written.

Measured on a 300 MB report (485 MB uncompressed, 3.3M-row fact table):

| Edit | Time | Peak memory |
|---|---|---|
| Calculated table over a dimension | 10 s | 2.2 GB |
| Calculated table over the 3.3M-row fact table | 69 s | 5.3 GB |
| Relationship | 11 s | 2.2 GB |
| Calculated column on a dimension | 11-19 s | — |

Refused, with a message that says why (do these in Power BI Desktop):

- A calculated column on a table with more than 1,048,576 rows (Desktop
  splits it into several segments) or with several partitions.
- A relationship from a value-encoded column (usually a high-cardinality
  integer). Hash-encoded keys, the common case, work.
- A relationship whose "one" side has duplicate values.
- DAX the engine cannot evaluate. The static check names the problem.

Open the saved file in Power BI Desktop at least once before uploading.
Desktop recomputes calculated objects on refresh, so a value it disagrees
with is replaced on the first refresh rather than kept.

## AI assistant

The **AI assistant** tab, next to **Build**, sends requests to your
Open WebUI server through its API.

To widen the pane, drag its left edge (the Data pane's left edge works the
same way). With an edge focused, the arrow keys resize the pane, 10 px a
press or 40 px with Shift. Double-click an edge to restore the default
width. The app remembers widths between sessions.

### Connect

1. In Open WebUI, an admin enables API keys: **Admin Panel → Settings →
   General → Enable API Keys** (`ENABLE_API_KEYS=true`). Non-admin users also
   need the **API Keys** feature permission (user groups, or
   `USER_PERMISSIONS_FEATURES_API_KEYS=true`). If
   `ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS` is on, allow these endpoints:
   - `/api/models`
   - `/api/v1/models/model`
   - `/api/v1/retrieval/query/collection`
   - `/api/chat/completions`
2. Each user creates a key: **Settings → Account → API Keys**.
3. In Studio, click **⚙** on the AI tab and fill in:
   - a display name, if the server has an in-house name;
   - the URL;
   - the key;
   - if the server uses a certificate from an internal CA, the path to that
     CA's `.pem`.
4. Click **Save and test**. It lists the models the key can use.

The model picker shows presets first (★), with the number of knowledge bases
each carries, then base models.

### What happens on each message

1. Studio searches the chosen preset's knowledge bases with the message and
   puts the top 4 passages into the system prompt. These are your data
   dictionary, KPI definitions and so on. Studio calls Open WebUI's retrieval
   endpoint itself, so there is no extra model call to rewrite the query.
2. The model gets 15 tools:
   - `search_knowledge`, to search again with its own query;
   - `pbix_list_fields`, `pbix_validate_dax`;
   - `pbix_add_measure`, `pbix_update_measure`;
   - `pbix_add_calculated_table`, `pbix_add_calculated_column`,
     `pbix_add_relationship`;
   - `pbix_get_pages`, `pbix_add_page`, `pbix_get_page_visuals`;
   - `pbix_add_chart`, `pbix_move_visual`, `pbix_remove_visual`,
     `pbix_format_visual`.
3. The tools run locally, on the open report, and each step appears in the
   panel. The canvas and the Data pane refresh as they run. A request stops
   after 30 model rounds (set in ⚙) and shows **Continue**, which carries on with the same history; **Stop** ends it sooner. Three identical failing calls in a row end the run.

Nothing is saved until you click **Save as…**.

The model needs native tool calling. With llama.cpp, start the server with
`--jinja`.

### What leaves the machine

Studio sends Open WebUI:

- your messages;
- table, column and measure names;
- DAX expressions;
- page and visual names;
- the tools' results: confirmations, row counts and error messages.

Measure values and table rows are not sent: `pbix_evaluate_dax` is not among
the assistant's tools.

Two exceptions:
- A refused relationship quotes one duplicate key value.
- An engine error can quote a value from the expression.

## Limits

- Upload to Report Server and scheduled refresh of a Studio-saved file have
  not been verified yet. Check data-source credentials after the first
  upload.
- Saving drops `SecurityBindings`, as every pbix-mcp save does.
- The Windows build is produced only by GitHub Actions. The spec was tested
  with a Linux build of the same spec, which passes the self-test.
