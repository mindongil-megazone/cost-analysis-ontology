# Load one billing CSV into cost_ontology_raw.billing_cost (re-run safe).
# Usage: .\load_billing.ps1 -Csv "<path>.csv" -Customer "<customer key>" [-Project <PROJECT_ID>]
param([Parameter(Mandatory)][string]$Csv, [Parameter(Mandatory)][string]$Customer, [string]$Project = $env:BQ_PROJECT)
$here = Split-Path $MyInvocation.MyCommand.Path
$file = Split-Path $Csv -Leaf

bq --project_id=$Project --location=asia-northeast3 load --source_format=CSV --skip_leading_rows=1 --replace `
  cost_ontology_raw._stage_billing $Csv "$here\bq\stage_schema.json"
if ($LASTEXITCODE) { throw "bq load failed" }

cmd /c "bq --project_id=$Project --location=asia-northeast3 query --use_legacy_sql=false --parameter=customer::`"$Customer`" --parameter=source_file::`"$file`" < `"$here\bq\load_billing.sql`""
if ($LASTEXITCODE) { throw "bq query failed" }

# Graph: node/edge views reflect new rows at once; re-running keeps the graph definition in sync.
cmd /c "bq --project_id=$Project --location=asia-northeast3 query --use_legacy_sql=false < `"$here\bq\graph.sql`"" | Out-Null
if ($LASTEXITCODE) { throw "graph.sql failed" }
