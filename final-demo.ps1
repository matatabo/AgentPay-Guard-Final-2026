param([ValidateRange(1,65535)][int]$Port = 8025)
$ErrorActionPreference = 'Stop'
$integrationCheckout = Join-Path $PSScriptRoot '.worktrees\interim-20261118'
$finalCheckout = if (Test-Path -LiteralPath (Join-Path $integrationCheckout 'run_feedback_lab.py')) {
    $integrationCheckout
} else {
    $PSScriptRoot
}
$finalPython = Join-Path $finalCheckout '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $finalPython)) {
    throw 'Create .venv and install requirements.txt in the project directory first.'
}
Push-Location -LiteralPath $finalCheckout
try {
    $env:PYTHONUTF8 = '1'
    & $finalPython -X utf8 run_feedback_lab.py --port $Port
    $finalExitCode = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $finalExitCode
