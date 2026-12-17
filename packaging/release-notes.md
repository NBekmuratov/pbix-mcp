**PBIX Studio** for Windows: edit a local Power BI `.pbix` file (Report Server
edition included) without Power BI Desktop, then open it in Desktop and
upload it to the portal yourself.

## Install

1. Download `PBIX-Studio-…-win64.zip` below and unzip it anywhere (no installer, no admin rights).
2. Run `PBIX Studio.exe`. The app isn't code-signed, so SmartScreen may warn: **More info → Run anyway**.
3. Windows 10/11 with Microsoft Edge WebView2 (built in) is all it needs.

## What it does

- Opens a `.pbix`, renders its pages with values computed by the DAX engine, and saves a copy (`… - edited.pbix`).
- **Visuals:** add, move, resize, delete, format, format painter; charts use the report's theme colors.
- **DAX measures:** add and edit, with a check before anything is written.
- **Model:** calculated tables, calculated columns and relationships, written into the existing model in place, plus column properties (format, description, hidden, summarize-by, sort-by).
- **Model audit:** ask the assistant to audit the model. It checks best-practice rules in the style of Tabular Editor's BPA: unused columns with their size, summarized keys and rates, visible foreign keys, month sort, date formats and DAX anti-patterns. It previews the metadata fixes, then applies them in one edit.
- **Remove unused columns:** the assistant adds a `Table.RemoveColumns` step to each table's query, which folds into native SQL, and removes the columns from the model in the same edit. It previews first. Open the saved file in Desktop and refresh before uploading.
- **AI assistant:** connects to an Open WebUI server with your API key. It uses your model presets and searches their knowledge bases, then builds measures, model objects and visuals on the open report. The key is stored in Windows Credential Manager.

What changed in each version: [CHANGELOG.md](https://github.com/nbekmuratov/pbix-mcp/blob/main/CHANGELOG.md).
Details, timings and limits: [docs/desktop-app.md](https://github.com/nbekmuratov/pbix-mcp/blob/main/docs/desktop-app.md).

## Known limits

- Calculated columns on tables over 1,048,576 rows, or with several partitions, are refused. Add those in Power BI Desktop.
- Relationships from value-encoded key columns are refused.
- Data loading and refresh stay in Power BI Desktop.
- Files with formatting and layout edits have been uploaded to Report Server without problems. Scheduled refresh of a Studio-saved file is not verified yet. Open files with new model objects in Desktop before uploading.

Logs: `%LOCALAPPDATA%\pbix-studio\pbix-studio.log`.
