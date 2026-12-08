param([int]$Port = 8017, [switch]$Demo, [switch]$Test, [switch]$Dashboard, [switch]$Init)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$projectPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $projectPython)) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or later is required.' }
    & $projectPython -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
}
$env:PYTHONUTF8 = '1'
if ($Init) {
    & $projectPython scripts/init_identities.py
} elseif ($Test) {
    & $projectPython -m pytest -q
} elseif ($Demo) {
    & $projectPython demo.py --output output/demo_results.json
} elseif ($Dashboard) {
    & $projectPython run.py --demo --port $Port
} else {
    & $projectPython run.py --port $Port
}
exit $LASTEXITCODE

