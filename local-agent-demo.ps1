param(
    [ValidateSet('Start','Budget','Revoke','Status','Chain')]
    [string]$Action = 'Start',
    [ValidateRange(1,65535)]
    [int]$Port = 8018
)
$ErrorActionPreference = 'Stop'
$integrationCheckout = Join-Path $PSScriptRoot '.worktrees\interim-20261118'
$demoCheckout = if (Test-Path -LiteralPath (Join-Path $integrationCheckout 'scripts\classroom_demo.py')) {
    $integrationCheckout
} else {
    $PSScriptRoot
}
$demoPython = Join-Path $demoCheckout '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $demoPython)) {
    throw 'Validated Python environment missing. See README installation instructions.'
}
Push-Location -LiteralPath $demoCheckout
try {
    $env:PYTHONUTF8 = '1'
    & $demoPython -X utf8 scripts/classroom_demo.py $Action --port $Port
    $demoExitCode = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $demoExitCode
