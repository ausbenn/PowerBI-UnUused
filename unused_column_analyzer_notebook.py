# ============================================================================
# UNUSED COLUMN ANALYZER — Microsoft Fabric Notebook
# https://github.com/<your-account>/<your-repo>
# ----------------------------------------------------------------------------
# Finds unused columns across all semantic models in a workspace, including
# usage inside every Power BI report bound to those models across the tenant
# (PBIR and legacy report formats). Built on semantic-link-labs. Writes
# results as Delta tables for a Direct Lake report.
#
# Outputs (Delta tables in the attached Lakehouse):
#   column_usage_summary : one row per column, verdict + reasons
#   report_field_usage   : one row per field x report reference
#   column_usage_flat    : denormalized column x report (ideal for reporting)
#
# Parameters (toggle the parameter cell below as "parameter cell" so a
# Data Pipeline can inject values):
#   workspace_name : workspace whose semantic models to scan
#   dataset_name   : "ALL" = every model in the workspace, or one model name
#
# Requirements: Fabric capacity, a Lakehouse ATTACHED to this notebook,
# read/build access to the models and reports being scanned. Read-only:
# nothing in any model or report is modified.
# ============================================================================

# %pip install semantic-link-labs

# ----------------------------- PARAMETER CELL -------------------------------
dataset_name   = "ALL"
workspace_name = "My Workspace"
# ----------------------------------------------------------------------------

# Models to skip. IMPORTANT: add the name of the semantic model that powers
# your Unused Column report itself, so the tool doesn't scan itself.
EXCLUDE_MODELS = ["Unused Column Analyzer Model"]

import json
import pandas as pd
import sempy.fabric as fabric
import sempy_labs as labs
from sempy_labs.report import ReportWrapper
from sempy_labs.report import get_report_json

def col(df: pd.DataFrame, *candidates: str) -> str:
    """Resolve a dataframe column name across library versions."""
    lower = {c.lower(): c for c in df.columns}
    for cand in candidates:
        if cand.lower() in lower:
            return lower[cand.lower()]
    raise KeyError(f"None of {candidates} in {list(df.columns)}")

# ---------------------------------------------------------------------------
# Report JSON parsing (legacy-format fallback)
# ---------------------------------------------------------------------------
def extract_refs_from_json(node, aliases, refs):
    """Recursively collect (Entity, Property) field refs from report JSON,
    including JSON embedded as strings and legacy table-alias definitions."""
    if isinstance(node, dict):
        if isinstance(node.get("Name"), str) and isinstance(node.get("Entity"), str):
            aliases[node["Name"]] = node["Entity"]
        expr = node.get("Expression")
        if "Property" in node and isinstance(expr, dict):
            sr = expr.get("SourceRef")
            if isinstance(sr, dict):
                if "Entity" in sr:
                    refs.append((str(sr["Entity"]), str(node["Property"])))
                elif "Source" in sr:
                    refs.append(("__alias__" + str(sr["Source"]), str(node["Property"])))
        for v in node.values():
            extract_refs_from_json(v, aliases, refs)
    elif isinstance(node, list):
        for v in node:
            extract_refs_from_json(v, aliases, refs)
    elif isinstance(node, str):
        s = node.strip()
        if s.startswith("{") or s.startswith("["):
            try:
                extract_refs_from_json(json.loads(s), aliases, refs)
            except Exception:
                pass

def scan_report_legacy(report, workspace):
    rj = get_report_json(report=report, workspace=workspace)
    aliases, refs = {}, []
    extract_refs_from_json(rj, aliases, refs)
    out = []
    for ent, prop in refs:
        if ent.startswith("__alias__"):
            ent = aliases.get(ent.replace("__alias__", ""), None)
        if ent:
            out.append({"TableName": ent, "FieldName": prop,
                        "UsedIn": "visual/filter (legacy parse)"})
    return pd.DataFrame(out).drop_duplicates()

# ---------------------------------------------------------------------------
# Build the report inventory ONCE (workspace -> reports), reused per model
# ---------------------------------------------------------------------------
print("Building report inventory across workspaces...")
report_inventory = []
workspaces = fabric.list_workspaces()
ws_name_col = col(workspaces, "Name", "Workspace Name")
for ws in workspaces[ws_name_col]:
    try:
        reports = fabric.list_reports(workspace=ws)
    except Exception:
        continue
    if reports.empty:
        continue
    rep_name = col(reports, "Name", "Report Name")
    rep_ds   = col(reports, "Dataset Id", "DatasetId")
    for _, r in reports.iterrows():
        report_inventory.append({"ws": ws, "report": r[rep_name],
                                 "dataset_id": str(r[rep_ds]).lower()})
inventory = pd.DataFrame(report_inventory)
print(f"Inventory: {len(inventory)} reports accessible across the tenant")

# ---------------------------------------------------------------------------
# scan_model: full analysis for one semantic model
# ---------------------------------------------------------------------------
def scan_model(model: str, scan_time: str):
    all_cols = fabric.list_columns(dataset=model, workspace=workspace_name)
    tcol, ccol = col(all_cols, "Table Name"), col(all_cols, "Column Name")
    all_cols = all_cols[~all_cols[ccol].astype(str).str.startswith("RowNumber")]
    print(f"\n=== {model}: {len(all_cols)} columns ===")

    # -- model-internal usage: DAX/RLS dependencies, relationships, sort-by --
    model_used = set()
    deps = pd.DataFrame()
    r_type = r_table = r_obj = None
    try:
        deps = labs.get_model_calc_dependencies(dataset=model, workspace=workspace_name)
        if len(deps) > 0:
            r_type  = col(deps, "Referenced Object Type")
            r_table = col(deps, "Referenced Table")
            r_obj   = col(deps, "Referenced Object", "Referenced Object Name")
            hit = deps[deps[r_type].astype(str).str.upper().str.contains("COLUMN", na=False)]
            model_used |= set(zip(hit[r_table], hit[r_obj]))
    except Exception as e:
        print(f"  dependency scan warning: {e}")
    try:
        rels = fabric.list_relationships(dataset=model, workspace=workspace_name)
        if len(rels) > 0:
            model_used |= set(zip(rels[col(rels,"From Table")], rels[col(rels,"From Column")]))
            model_used |= set(zip(rels[col(rels,"To Table")],   rels[col(rels,"To Column")]))
    except Exception as e:
        print(f"  relationship scan warning: {e}")
    try:
        sb = col(all_cols, "Sort By Column")
        sorted_by = all_cols[all_cols[sb].notna() & (all_cols[sb].astype(str) != "")]
        model_used |= set(zip(sorted_by[tcol], sorted_by[sb]))
    except Exception:
        pass
    print(f"  {len(model_used)} columns referenced inside the model")

    # -- every report bound to this model (PBIR first, legacy fallback) --
    ds_id = str(fabric.resolve_dataset_id(model, workspace_name)).lower()
    bound = inventory[inventory["dataset_id"] == ds_id] if not inventory.empty else inventory
    usage_rows, skipped = [], []
    for _, b in bound.iterrows():
        ws, rname, scanned = b["ws"], b["report"], False
        try:
            rw = ReportWrapper(report=rname, workspace=ws)
            objs = rw.list_semantic_model_objects(extended=True)
            o_t = col(objs, "Table Name"); o_n = col(objs, "Object Name")
            o_ty = col(objs, "Object Type")
            o_w = col(objs, "Report Source", "Used In", "Report Source Object")
            for _, r in objs.iterrows():
                usage_rows.append({"WorkspaceName": ws, "ReportName": rname,
                                   "TableName": r[o_t], "FieldName": r[o_n],
                                   "ObjectType": r[o_ty], "UsedIn": r[o_w]})
            scanned = True
            print(f"  scanned (PBIR):   [{ws}] {rname} — {len(objs)} refs")
        except Exception:
            pass
        if not scanned:
            try:
                legacy = scan_report_legacy(rname, ws)
                for _, r in legacy.iterrows():
                    usage_rows.append({"WorkspaceName": ws, "ReportName": rname,
                                       "TableName": r["TableName"],
                                       "FieldName": r["FieldName"],
                                       "ObjectType": "Field", "UsedIn": r["UsedIn"]})
                print(f"  scanned (legacy): [{ws}] {rname} — {len(legacy)} refs")
            except Exception as e:
                skipped.append({"WorkspaceName": ws, "ReportName": rname,
                                "Reason": str(e)[:200]})
    if skipped:
        print(f"  UNSCANNABLE for {model} (fix access, then re-run):")
        display(pd.DataFrame(skipped))

    report_usage = pd.DataFrame(usage_rows)
    report_used = set(zip(report_usage["TableName"], report_usage["FieldName"])) \
        if not report_usage.empty else set()

    # -- columns protected because a report uses a measure depending on them --
    protected = set()
    if not report_usage.empty and len(deps) > 0:
        try:
            measure_names = set(fabric.list_measures(
                dataset=model, workspace=workspace_name)["Measure Name"]) \
                & set(report_usage["FieldName"])
            o_obj = col(deps, "Object", "Object Name")
            frontier, seen = set(measure_names), set(measure_names)
            while frontier:
                hits = deps[deps[o_obj].isin(frontier)]
                cols_hit = hits[hits[r_type].astype(str).str.upper()
                                .str.contains("COLUMN", na=False)]
                protected |= set(zip(cols_hit[r_table], cols_hit[r_obj]))
                nxt = set(hits.loc[hits[r_type].astype(str).str.upper() == "MEASURE",
                                   r_obj]) - seen
                seen |= nxt; frontier = nxt
        except Exception as e:
            print(f"  measure-protection warning: {e}")

    # -- verdict --
    def verdict(row):
        key = (row[tcol], row[ccol]); flags = []
        if key in report_used: flags.append("Report visual/filter")
        if key in protected:   flags.append("Via measure used in report")
        if key in model_used:  flags.append("Model DAX/RLS/relationship/sort-by")
        return "; ".join(flags) if flags else "UNUSED — candidate for deletion"

    result = all_cols[[tcol, ccol]].copy()
    result.columns = ["TableName", "ColumnName"]
    result["Usage"] = all_cols.apply(verdict, axis=1).values
    result["IsUnused"] = result["Usage"].str.startswith("UNUSED")
    # FieldKey includes the model name -> unique across models (join key)
    result["FieldKey"] = model + "|" + result["TableName"] + "|" + result["ColumnName"]
    result["ModelName"] = model
    result["WorkspaceScanned"] = workspace_name
    result["ScanTime"] = scan_time

    if not report_usage.empty:
        report_usage["FieldKey"] = model + "|" + report_usage["TableName"] + "|" + report_usage["FieldName"]
        report_usage["ModelName"] = model

    print(f"  -> {int(result['IsUnused'].sum())} of {len(result)} columns appear unused")
    return result, report_usage

# ---------------------------------------------------------------------------
# Decide which models to scan
# ---------------------------------------------------------------------------
if dataset_name.strip().upper() == "ALL":
    ds = fabric.list_datasets(workspace=workspace_name)
    ds_name_col = col(ds, "Dataset Name", "Name")
    targets = [m for m in ds[ds_name_col] if m not in EXCLUDE_MODELS]
    filtered = []
    for m in targets:
        try:
            if labs.is_default_semantic_model(dataset=m, workspace=workspace_name):
                print(f"skipping default semantic model: {m}")
                continue
        except Exception:
            pass
        filtered.append(m)
    targets = filtered
else:
    targets = [dataset_name]

print(f"Models to scan: {targets}")

# ---------------------------------------------------------------------------
# Scan all targets and combine
# ---------------------------------------------------------------------------
scan_time = pd.Timestamp.utcnow().isoformat()
summaries, usages, failed_models = [], [], []
for m in targets:
    try:
        s, u = scan_model(m, scan_time)
        summaries.append(s)
        if not u.empty:
            usages.append(u)
    except Exception as e:
        failed_models.append({"Model": m, "Reason": str(e)[:200]})

if failed_models:
    print("\nModels that could not be scanned:")
    display(pd.DataFrame(failed_models))

result_all = pd.concat(summaries, ignore_index=True)
usage_all = pd.concat(usages, ignore_index=True) if usages else pd.DataFrame()

# Report-friendly Used/Unused flag
result_all["UsageStatus"] = result_all["IsUnused"].map({True: "Unused", False: "Used"})

print(f"\nTOTAL: {int(result_all['IsUnused'].sum())} unused columns "
      f"across {result_all['ModelName'].nunique()} models")
display(result_all[result_all["IsUnused"]]
        .sort_values(["ModelName", "TableName", "ColumnName"]))

# ---------------------------------------------------------------------------
# Write Delta tables (requires an attached Lakehouse)
# ---------------------------------------------------------------------------
spark.createDataFrame(result_all).write.mode("overwrite") \
    .option("overwriteSchema", "true").saveAsTable("column_usage_summary")
if not usage_all.empty:
    spark.createDataFrame(usage_all).write.mode("overwrite") \
        .option("overwriteSchema", "true").saveAsTable("report_field_usage")
print("Delta tables written: column_usage_summary, report_field_usage")

# ---------------------------------------------------------------------------
# Flat table: one row per column x report-usage. Unused columns still appear,
# with "(not used in any report)" placeholders. Best table to report on.
# ---------------------------------------------------------------------------
if not usage_all.empty:
    usage_slim = usage_all[["FieldKey", "WorkspaceName", "ReportName", "UsedIn"]] \
        .drop_duplicates()
    flat = result_all.merge(usage_slim, on="FieldKey", how="left")
else:
    flat = result_all.copy()
    flat["WorkspaceName"] = None; flat["ReportName"] = None; flat["UsedIn"] = None

for c in ["WorkspaceName", "ReportName", "UsedIn"]:
    flat[c] = flat[c].fillna("(not used in any report)")

flat["UsageStatus"] = flat["IsUnused"].map({True: "Unused", False: "Used"})

spark.createDataFrame(flat).write.mode("overwrite") \
    .option("overwriteSchema", "true").saveAsTable("column_usage_flat")
print(f"column_usage_flat written: {len(flat)} rows")

# Optional CSV export (harmless if it fails)
try:
    result_all.to_csv("/lakehouse/default/Files/column_usage_summary.csv", index=False)
except Exception:
    pass
