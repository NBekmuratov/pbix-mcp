# Authoring server for local LLMs (`pbix-mcp-authoring`)

`pbix-mcp-server` exposes 134 tools (~33K tokens of tool schema per request)
and binds visuals through Power BI's internal `prototypeQuery` JSON. That works
for frontier models and overwhelms most local ones. `pbix-mcp-authoring` is a
second entry point over the same engine, built for local models served by
llama.cpp, Ollama or vLLM behind Open WebUI:

| | `pbix-mcp-server` | `pbix-mcp-authoring` |
|---|---|---|
| Tools | 134 | 80 (`--tools curated`: 23; `--allow-row-data` adds 6) |
| Tool schema | ~33K tokens | ~5.4K tokens |
| Visual binding | raw `prototypeQuery` JSON | `category="Stores[Region]"`, `values=["[Total]"]` |
| DAX written to a measure | any text, unchecked | checked first: brackets, strings, functions, tables, columns, measures |
| File paths | anywhere the process can reach | one workspace folder |
| Transport | stdio | stdio or Streamable HTTP with a bearer token |
| Visual editor | none | pbix Studio at `/studio` (see below) |
| Password extraction, sensitivity-label stripping | available | not registered |

## Tools

| Tool | Purpose |
|---|---|
| `pbix_list_files`, `pbix_open`, `pbix_save`, `pbix_close`, `pbix_list_open` | Files in the workspace; save refuses to overwrite unless asked |
| `pbix_list_fields` | Tables, columns and measures, names only (`table=` / `search=` to narrow) |
| `pbix_validate_dax`, `pbix_add_measure`, `pbix_update_measure`, `pbix_datamodel_remove_measure` | Measures; DAX is checked before anything is written |
| `pbix_get_pages`, `pbix_add_page`, `pbix_get_page_visuals` | Pages |
| `pbix_add_chart` | card, new_card (the new Card visual, one measure), multi_row_card, bar, stacked_bar, column, stacked_column, line, area, stacked_area, pie, donut, table, matrix, slicer |
| `pbix_move_visual`, `pbix_remove_visual`, `pbix_format_visual` | Layout and formatting |
| `pbix_add_calculated_table`, `pbix_add_calculated_column`, `pbix_add_relationship` | Modeling, written into the existing model in place (see [desktop-app.md](desktop-app.md#modeling)) |
| `pbix_evaluate_dax` | Measure values with every option: report slicer defaults, page scope, ISINSCOPE grouping (leave out with `--no-eval`) |
| `pbix_evaluate_by` | Measures per value of one column, with simple filters, e.g. `by="dimBranches[Region]"`, `filters={"Dates[Year]": [2026]}`; unfiltered otherwise, largest groups first (leave out with `--no-eval`) |
| `pbix_model_audit`, `pbix_apply_model_fixes` | Best-practice audit in the style of Tabular Editor's BPA, and the metadata fixes it can make (see [Model audit](#model-audit)) |
| `pbix_remove_unused_columns` | Removes unused columns from each table's Power Query and from the model in one edit (see [Removing unused columns](#removing-unused-columns)) |

`pbix_add_chart` places a visual in the first free slot (rows fill left to
right), grows the page downward when needed, and reports the report-level
filters that will apply to it. Those filters are why a visual can show less
than an unfiltered `pbix_evaluate_dax` result.

### Extended set (default)

On top of the tools above, `--tools extended` (the default) serves 57 more from
the full server. Each one acts on an open report through its alias and never
takes a file-system path:

| Area | Tools |
|---|---|
| Pages | `pbix_rename_page`, `pbix_reorder_pages`, `pbix_duplicate_page`, `pbix_remove_page`, `pbix_set_page_visibility`, `pbix_format_page` |
| Visuals | `pbix_add_visual`, `pbix_duplicate_visual`, `pbix_set_visual_sort`, `pbix_set_visual_property`, `pbix_bind_field_parameter`, `pbix_reference_public_visual`, `pbix_get_visual_detail`, `pbix_get_visual_positions` |
| Report | bookmarks (get, add, remove); filters (get, set, default slicer selections); theme (get, set, recolor, extract colors); settings; `pbix_svg_measure`; raw layout (read only); resources; format |
| Model metadata | schema, measures, columns, relationships, hierarchies, sort-by columns, partitions, Power Query M, data sources, RLS roles (read only), perspectives, cultures, incremental refresh; `pbix_datamodel_modify_measure`, `pbix_datamodel_set_measure_category`, `pbix_datamodel_modify_column`, `pbix_set_sort_by_column`; `pbix_datamodel_query_metadata` (read-only SQL, enforced) |
| Numbers and checks | `pbix_evaluate_dax_grouped`, `pbix_evaluate_dax_per_dimension`, `pbix_evaluate_dax_batch`, `pbix_doctor`, `pbix_performance`, `pbix_diff`, `pbix_get_metadata` |

Left out on purpose; the reasons are kept in `EXCLUDED_TOOLS` in `pbix_mcp/authoring.py`:

- **File-system paths:** export, import, create, images, custom visuals, raw ABF files.
- **Secrets and security:** `pbix_get_password`, `pbix_set_rls_role`.
- **Raw escape hatches:** raw SQL DDL on the model, raw layout or visual JSON.
- **Full model rebuilds:** calculation groups, field parameters, relationship changes and removals, table data rewrites. These take minutes and many GB on large models.
- **Data loading and refresh:** done in Power BI Desktop.

`--allow-row-data` adds `pbix_get_table_data`, `pbix_query_table`,
`pbix_find_value`, `pbix_table_stats`, `pbix_data_diff` and
`pbix_evaluate_rls`. They return table rows, which then sit in the client's
chat history, so they are off unless asked for.

## Model audit

`pbix_model_audit` reads the model and the report and lists findings by
rule, the way Tabular Editor's Best Practice Analyzer does. Each finding
has an ID, a category, a severity and the objects that break the rule. It
returns names, sizes and counts, never data values.

| Rule | Category | Fixable |
|---|---|---|
| `PERF_UNUSED_COLUMN`, `PERF_UNUSED_HIDDEN_COLUMN`, `PERF_UNUSED_TABLE` (with each column's storage size) | Performance | no: drop the columns in Power Query or SQL |
| `PERF_HIGH_CARDINALITY_TEXT`, `PERF_DATETIME_WITH_TIME`, `PERF_AUTO_DATE_TIME` | Performance | no |
| `PERF_BIDIRECTIONAL`, `PERF_MANY_TO_MANY`, `PERF_INACTIVE_UNUSED_RELATIONSHIP` | Performance | no |
| `META_KEY_SUMMARIZED`: keys, IDs, rates, years, months and flags set to summarize | Metadata | yes: summarize by none |
| `META_FK_VISIBLE`: many-side relationship keys that are visible | Metadata | yes: hidden |
| `META_MONTH_SORT`: month names without a sort-by column | Metadata | yes: sort by the month number in the same table |
| `META_DATE_FORMAT`: date columns not in the format you pass as `date_format` | Metadata | yes |
| `META_MEASURE_NO_FORMAT`, `META_MEASURE_NO_DESCRIPTION`, `META_MEASURE_NO_FOLDER` | Metadata | no |
| `DAX_DIVISION_OPERATOR`, `DAX_FILTER_TABLE`, `DAX_IFERROR` | DAX | no |
| `NAME_NOT_FRIENDLY`: visible snake_case, camelCase or all-lowercase names | Naming | no |

**What counts as used.** "Unused" is conservative. A column is used when
any of these names it:

- a measure, calculated column or calculated table;
- a calculation item, KPI, dynamic format string or RLS filter;
- a relationship, a sort-by or a hierarchy level;
- any visual, filter or bookmark in the report.

A calculated table that names a whole table, for example `DISTINCT(T)`,
keeps all of T's columns. Report names are matched across tables, so a
name used in one table keeps that name in every table. The check cannot see
other reports bound to the same model on the server; check those before
you drop anything.

**Fixes.** `pbix_apply_model_fixes` previews by default. With `apply=true` it
makes every change in one metadata edit. It changes column properties only:
no table, column or data is removed.

### Removing unused columns

`pbix_remove_unused_columns` removes the columns the audit finds unused, at
the source. It previews by default; with `apply=true` it makes one edit with
two parts:

1. **Power Query.** Each affected table's query gets a last step:
   `#"Removed Unused Columns" = Table.RemoveColumns(<previous step>, {...})`.
   With a native SQL query and `EnableFolding=true`, this step folds into the
   SQL as an outer `SELECT` of the remaining columns, provided every earlier
   step folds. The database then stops sending the removed columns. Other
   sources drop the columns in Power Query after reading them. The preview
   says which case applies to each table.
2. **The model.** The columns' metadata and storage are deleted: dictionary,
   segments, attribute hierarchy and its `H$` table, and annotations. This is
   how Analysis Services deletes a column, with no reprocessing; every other
   column's bytes stay as they were.

The model must change together with the query. A column that the query no
longer returns fails the next refresh with "The column does not exist in the
rowset". Files from current Power BI Desktop keep each query only in its
table's partition, so both parts are in the DataModel.

**Refused:**

- columns the audit counts as used;
- columns of calculated tables (change the table's DAX instead);
- tables with incremental refresh, or whose partition is not a Power Query (M) partition;
- any removal that would leave a table with no columns.

Desktop also names some objects in text rather than by ID. When a column is
deleted, Desktop drops two kinds of these, and so does this tool:

- the `__PBI_SemanticLinks` entry by which a source column names its group
  (bins) column. Leaving it made Desktop refuse to open the file with "The
  model doesn't have a column named ...";
- the Q&A linguistic-schema entries bound to the column.

Before writing, two checks run on the remaining metadata. Every row is
checked for an ID that points at a deleted object, and every annotation and
extended property for a removed column's name. If either check finds one,
nothing changes.

**Before you upload.** Save under a new name, open the file in Power BI
Desktop, check the visuals and refresh it. The check cannot see other reports
on the server that use the same model.

## Run it

```bash
pip install "pbix-mcp @ git+https://github.com/NBekmuratov/pbix-mcp@main"
```

stdio (Claude Desktop, `mcpo`, any stdio client):

```bash
pbix-mcp-authoring --workspace D:\pbix-work
```

Streamable HTTP for Open WebUI (Windows `cmd`):

```bash
set PBIX_MCP_TOKEN=<long random string>
pbix-mcp-authoring --workspace D:\pbix-work --transport streamable-http --port 8765
```

The endpoint is `http://127.0.0.1:8765/mcp`. Requests without
`Authorization: Bearer <token>` get 401; requests with an unexpected `Host`
header get 421 (DNS-rebinding protection).

- Open WebUI in Docker on the same machine reaches the host as
  `host.docker.internal`: add `--allowed-host host.docker.internal:8765` and use
  `http://host.docker.internal:8765/mcp`.
- Open WebUI on another machine: `--host 0.0.0.0 --allowed-host <this-host>:8765`.
  The server refuses a non-local bind without `PBIX_MCP_TOKEN`. Run it under a
  service account that can read only the workspace folder.

## Studio: the web editor

Over HTTP the same process also serves **pbix Studio** at `/studio`, a local
web editor working on the same open files as the MCP tools. A change a model
makes through Open WebUI appears in the browser within 3 seconds, and the
reverse.

```bash
pbix-studio --workspace D:\pbix-work
```

`pbix-studio` is `pbix-mcp-authoring --transport streamable-http
--open-browser`. With `PBIX_MCP_TOKEN` set, open the `/studio?token=...` URL it
prints once; it sets an HttpOnly cookie. Without a token it listens on
127.0.0.1 only.

| Area | What works |
|---|---|
| Canvas | Every page at its real size; page tabs, hidden pages in italics |
| Native visuals | card, multi-row card, bar / column / line / area (clustered, stacked, 100%), pie, donut, table, matrix, slicer (list or date range), text box, drawn with values from the DAX engine |
| Custom visuals, groups, images | Labelled boxes listing their fields; they can be moved, resized and deleted |
| Layout | Drag to move, drag the corner to resize (10 px grid), Delete key or button to remove; the page grows to fit |
| Build | Pick a chart type, drag fields from the Data pane into Axis / Legend / Values. Drop a measure on the canvas for a card, a column for a table. Selecting a supported visual loads its fields; Apply replaces it in place |
| Model | Click a measure to edit its DAX and format; "+ measure" on a table to add one. DAX is checked before saving. The Model button adds calculated tables, calculated columns and relationships; clicking a column edits its format, description, visibility, summarization and sort-by column |
| Format | Title, background, border, data labels, legend, axis titles, font size; the format painter copies one visual's formatting onto others (Esc to stop) |
| Theme | Charts use the report theme's data colors |
| AI assistant | The AI tab talks to Open WebUI models and presets; see [desktop-app.md](desktop-app.md#ai-assistant) |
| Save | Save as a new .pbix in the workspace |

Values are computed with the page's default slicer selections and the
report / page filters that are simple value lists (`In`). Other filter kinds
are listed, not applied, so a number can differ from Desktop. A matrix
preview uses its first row and first column field only.

Timings on a 300 MB model with a 3.3M-row fact table: the layout shows in
about 4 s. The first data on a page waits for the one-time model load (about
2.5 minutes); later pages take about a minute. Adding a measure takes about
11 s and a chart of it about 5 s: measure edits patch the loaded model in
place instead of reloading it.

## Connect Open WebUI

`pbix-mcp-openwebui setup` does all of this in one command, plus a knowledge base and a model preset: see [openwebui.md](openwebui.md). The manual steps:

1. Add an MCP server of type **Streamable HTTP** in Open WebUI's tool-server
   settings (the menu location varies by version) with the URL above and
   bearer auth set to the token.
2. In the model's advanced parameters, set **Function Calling** to **Native**.
3. llama.cpp's server needs `--jinja` for OpenAI-style tool calls.

## Workflow the server teaches the model

1. `pbix_list_files`, `pbix_open`.
2. `pbix_list_fields` for exact names.
3. `pbix_add_measure`; on a DAX error the message names the problem.
4. `pbix_get_pages` / `pbix_add_page`, then `pbix_add_chart`.
5. `pbix_save` under a new name. A person opens it in Power BI Desktop and
   reviews it before it replaces anything.

## Security

- **Localhost by default.** Over HTTP the server listens on 127.0.0.1. It refuses another address unless `PBIX_MCP_TOKEN` is set.
- **Token.** With `PBIX_MCP_TOKEN` set, every request needs `Authorization: Bearer <token>`, or the Studio cookie, which is set once from `/studio?token=…`.
- **Cross-site protection, token or not.** A request must name an allowed host (`127.0.0.1` / `localhost` on the port, plus `--allowed-host`). One that carries another site's `Origin` is refused, and POSTs to the Studio API must be `application/json`. This stops web pages open in the same browser from changing reports, and stops DNS rebinding from reading them.
- **Workspace confinement.** File names are confined to `--workspace` (`..` and symlinks that leave it are refused). `pbix_save` with `overwrite=true` keeps the replaced file as `<name>.bak`.
- **Destructive tools are flagged.** `pbix_remove_visual`, `pbix_datamodel_remove_measure` and `pbix_save` carry `destructiveHint`, so clients can ask before running them.
- **Concurrency.** Tools run on worker threads, so a slow one (the first evaluation loads the model) does not freeze other clients or the Studio. They share one edit lock and one engine lock with the Studio and its assistant.
- **No row-level security.** Evaluations do not apply the report's RLS roles: whoever can call the tools sees all the data in the .pbix, as anyone who can open the file in Desktop does.
- **Plain HTTP.** On another interface the token travels in clear text. Keep the server on localhost, or put it behind your TLS reverse proxy.
- **The full server stays local.** The full `pbix-mcp-server` (134 tools) has no workspace confinement and includes password extraction and sensitivity-label removal. Use it over stdio on your own machine only, never as an Open WebUI tool server.

## Limits

- The DAX check is static. It proves the names and syntax are right, not that
  the number is. Function names come from Power BI Desktop's catalog; Desktop
  for Report Server can lag the newest functions.
- `pbix_evaluate_dax` loads the model into Python: about 110 s the first time
  on a 300 MB model with a 3.3M-row fact table, about 12 s after that.
- Visual role names were taken from files saved by Power BI Desktop for Report
  Server (January 2026). Upload to Report Server has not been verified yet.
- Saving drops `SecurityBindings`, as every pbix-mcp save does. After
  uploading a saved file to Report Server, check scheduled refresh and
  re-enter data-source credentials if needed.
