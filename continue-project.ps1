param(
    [ValidateSet('Readiness','Test','Demo','CLI','LocalChain','ModelDemo','ModelChain','Deploy','TestnetDemo','TestnetBenchmark')]
    [string]$Task = 'Readiness',
    [switch]$Offline,
    [switch]$Live,
    [switch]$Broadcast,
    [Alias('Output')]
    [ValidateNotNullOrEmpty()]
    [string]$OutputPath
)
$ErrorActionPreference = 'Stop'
$integrationCheckout = Join-Path $PSScriptRoot '.worktrees\interim-20261118'
$currentCheckout = if (Test-Path -LiteralPath (Join-Path $integrationCheckout 'scripts\check_testnet_readiness.py')) {
    $integrationCheckout
} else {
    $PSScriptRoot
}
$currentPython = Join-Path $currentCheckout '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $currentPython)) {
    throw 'The validated development checkout or its Python environment is missing. See docs/PROJECT_PROGRESS.md.'
}
if ($Offline -and $Task -ne 'Readiness') { throw '-Offline applies to Readiness only.' }
if ($Live -and $Task -ne 'ModelDemo') { throw '-Live applies to ModelDemo only.' }
if ($Broadcast -and $Task -notin @('Deploy','TestnetDemo','TestnetBenchmark')) {
    throw '-Broadcast applies to public testnet tasks only.'
}
if ($Task -in @('TestnetDemo','TestnetBenchmark') -and -not $Broadcast) {
    throw 'This task sends Base Sepolia testnet transactions. Add -Broadcast when ready to run it.'
}
$reportTasks = @('Readiness','Demo','CLI','LocalChain','ModelDemo','ModelChain')
if ($PSBoundParameters.ContainsKey('OutputPath') -and $Task -notin $reportTasks) {
    throw '-OutputPath applies to Readiness, Demo, CLI, LocalChain, ModelDemo, or ModelChain only.'
}
$reportPath = $null
if ($Task -in $reportTasks) {
    if ($PSBoundParameters.ContainsKey('OutputPath')) {
        $reportPath = if ([System.IO.Path]::IsPathRooted($OutputPath)) {
            [System.IO.Path]::GetFullPath($OutputPath)
        } else {
            [System.IO.Path]::GetFullPath((Join-Path $currentCheckout $OutputPath))
        }
    } else {
        $runStamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfffZ')
        $runSuffix = [Guid]::NewGuid().ToString('N').Substring(0,8)
        $reportDirectory = Join-Path $currentCheckout ('output\runs\' + $runStamp + '-' + $runSuffix)
        $reportPath = Join-Path $reportDirectory ($Task.ToLowerInvariant() + '.json')
    }
    $reportParent = [System.IO.Path]::GetDirectoryName($reportPath)
    New-Item -ItemType Directory -Path $reportParent -Force | Out-Null
}
$taskArguments = switch ($Task) {
    'Readiness' {
        @('-X','utf8','scripts/check_testnet_readiness.py','--output',$reportPath)
        if ($Offline) { '--offline' }
    }
    'Test' { @('-X','utf8','-m','pytest','-q') }
    'Demo' { @('-X','utf8','demo.py','--output',$reportPath) }
    'CLI' { @('-X','utf8','scripts/verify_cli.py','--output',$reportPath) }
    'LocalChain' { @('-X','utf8','scripts/demo_chain.py','--output',$reportPath) }
    'ModelDemo' {
        @('-X','utf8','scripts/demo_model_agent.py','--output',$reportPath)
        if ($Live) { '--live' }
    }
    'ModelChain' { @('-X','utf8','scripts/demo_model_chain.py','--output',$reportPath) }
    'Deploy' {
        @('-X','utf8','scripts/deploy_testnet.py')
        if ($Broadcast) { '--broadcast' }
    }
    'TestnetDemo' { @('-X','utf8','scripts/demo_chain.py','--testnet','--broadcast') }
    'TestnetBenchmark' {
        @('-X','utf8','scripts/benchmark_chain_revocation.py','--testnet','--broadcast','--samples','5')
    }
}
Push-Location -LiteralPath $currentCheckout
try {
    $env:PYTHONUTF8 = '1'
    Write-Output ('Current development checkout: ' + $currentCheckout)
    if ($reportPath) { Write-Output ('Report output: ' + $reportPath) }
    & $currentPython @taskArguments
    $taskExitCode = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $taskExitCode
