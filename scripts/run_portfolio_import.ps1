param(
    [switch]$DryRun,
    [switch]$FetchTradeRepublic
)

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "Environnement Python absent. Crée .venv et installe requirements/requirements.txt avant de lancer l'import."
}

# Never run code older than origin/main_v2: stale code damaged the Google Sheet
# on 2026-12-16 (see scripts/check_code_version.py).
& $python -m scripts.check_code_version
if ($LASTEXITCODE -ne 0) { exit 1 }

if ($FetchTradeRepublic) {
    & $python -m portfolio.trade_republic_fetch
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$arguments = @("-m", "portfolio.csv_import")
if ($DryRun) {
    $arguments += "--dry-run"
}

& $python @arguments
exit $LASTEXITCODE