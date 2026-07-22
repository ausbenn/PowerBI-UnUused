# Unused Column Analyzer for Power BI Semantic Models

**Find every unused column across all your semantic models — including usage in
reports built by other users — natively in Microsoft Fabric. No Tabular Editor,
no external tools, no file downloads.**

---

## The Problem

If you maintain shared semantic models in Power BI, this will sound familiar:

- Your models have **100+ columns each**, grown over years of "just add it, someone
  might need it."
- **Many different users** build their own reports on top of your models via live
  connection — you don't control them and often can't even see them all.
- Nobody knows which columns are **actually used** and which just bloat the model,
  slow refreshes, and inflate memory.
- Desktop-based cleanup tools can only scan files you feed them. They cannot see
  the thin reports other users published to the Power BI Service — which is
  exactly where the unknown usage lives.

Deleting a column blindly breaks someone's report. Keeping everything forever
makes the model unmaintainable. You need evidence.

## The Solution

A single **Fabric notebook** (built on [semantic-link-labs](https://github.com/microsoft/semantic-link-labs))
that runs entirely inside Microsoft Fabric:

1. **Scans every semantic model in a workspace** (or one specific model — it's a
   parameter).
2. For each model, captures **model-internal usage**: measures, calculated
   columns/tables, relationships, RLS filters, Sort-By columns — via the model's
   dependency graph.
3. **Finds every report bound to each model across all workspaces you can
   access** and extracts every field used in every visual and filter — with a
   built-in fallback parser for reports in the legacy (non-PBIR) format, so
   nothing gets skipped.
4. Protects columns that are only used **indirectly through measures** a report
   displays (transitive dependency closure).
5. Writes the results as **Delta tables in a Lakehouse**, which feed a
   **Direct Lake report** — so results appear in the report automatically after
   every run, with no dataset refresh step.
6. Runs on a schedule or on demand via a **Data Pipeline**, with the workspace
   and model name as pipeline parameters.

### Architecture

```
[Data Pipeline: parameters p_workspace / p_dataset]
        │
        ▼
[Fabric Notebook] ──scans──► semantic models + all bound reports
        │
        ▼
[Lakehouse Delta tables]
   ├─ column_usage_summary   (one row per column, verdict + reasons)
   ├─ report_field_usage     (one row per field × report reference)
   └─ column_usage_flat      (denormalized: column × report, ideal for reports)
        │
        ▼
[Direct Lake semantic model] ──► [Power BI report with ModelName slicer]
```

## Setup

### 1. Lakehouse
Create a Lakehouse in your Fabric workspace (e.g. `UnusedColumnAnalyzer`).

### 2. Notebook
- Import `unused_column_analyzer_notebook.py` as a Fabric notebook.
- **Attach the Lakehouse** to the notebook (Explorer pane → Data items → Add).
- In the first code cell, set defaults for `workspace_name` and `dataset_name`
  (`"ALL"` scans every model in the workspace).
- Toggle that cell as a **parameter cell** (cell `...` menu → Toggle parameter
  cell) so a pipeline can inject values.
- Add your analyzer's own semantic model name to `EXCLUDE_MODELS` so the tool
  doesn't scan itself.
- Run once manually and verify the console output: every bound report should log
  `scanned (PBIR)` or `scanned (legacy)` with a field count.

### 3. Pipeline (optional but recommended)
- New **Data pipeline** → add two String parameters `p_workspace`, `p_dataset`.
- Add a **Notebook activity** → Base parameters:
  - `workspace_name` → `@pipeline().parameters.p_workspace`
  - `dataset_name`  → `@pipeline().parameters.p_dataset`
- Run on demand (Fabric prompts for the two values — that's your input screen)
  or schedule it.

### 4. Report (Direct Lake)
- Open the Lakehouse → **New semantic model** → select the three tables.
- Simplest report design: build everything from **`column_usage_flat`** alone —
  no relationships needed. Slicers on `ModelName` and `UsageStatus`
  (Used / Unused); a table with `TableName`, `ColumnName`, `Usage`,
  `ReportName`, `UsedIn`.
- Optionally relate `column_usage_summary[FieldKey]` (1) →
  `report_field_usage[FieldKey]` (*) for a normalized two-table design.
- Because it's Direct Lake, every notebook run is reflected automatically.

## Output Columns

| Table | Column | Meaning |
|---|---|---|
| column_usage_summary | Usage | Why the column is kept: `Report visual/filter`, `Via measure used in report`, `Model DAX/RLS/relationship/sort-by` — or `UNUSED — candidate for deletion` |
| column_usage_summary | UsageStatus | `Used` / `Unused` (report-friendly flag) |
| column_usage_summary | FieldKey | `Model|Table|Column` — unique join key |
| report_field_usage | ReportName / WorkspaceName / UsedIn | Exactly which report (and where) uses each field |
| column_usage_flat | (all of the above) | Left-joined: unused columns appear with `(not used in any report)` placeholders |

## Limitations — read before deleting anything

- **Static scan.** Usage via Analyze in Excel, ad-hoc DAX queries, XMLA clients,
  or exports is invisible. Treat results as *candidates*: hide first, wait a
  review cycle, then delete. Back up the model (PBIP/TMDL) beforehand.
- Reports you don't have access to are listed as unscannable — resolve access
  and re-run before trusting the unused list.
- Downstream **composite models** built on top of your models are not report
  files; scan each of them by running the tool against that model too.
- Columns with very generic names can collide in text-based parsing of legacy
  report formats; clear naming conventions help.
- semantic-link-labs dataframe column labels can vary slightly between versions;
  the notebook resolves them defensively, but pin a version if you need strict
  reproducibility.

## Requirements

- Microsoft Fabric capacity (trial works)
- Read/Build access to the models and reports you want scanned
- `semantic-link-labs` (installed in the notebook's first cell)

## License

MIT — see [LICENSE](LICENSE).
