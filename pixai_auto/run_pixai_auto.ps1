$ErrorActionPreference = 'Stop'

$runtimePython = 'C:\Users\staka\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
$scriptPath = Join-Path $PSScriptRoot 'pixai_daily.py'

if (-not (Test-Path -LiteralPath $runtimePython)) {
    throw "Bundled Python was not found: $runtimePython"
}

& $runtimePython $scriptPath @args
exit $LASTEXITCODE
