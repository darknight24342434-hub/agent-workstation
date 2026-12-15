# Reproducible offline regression entrypoint. One pytest run covers both suites:
# tests\ runs under the strict offline audit (no network, no processes); web\tests runs under its own
# loopback-only guard because it starts dev_server on 127.0.0.1 (see tests\conftest.py).
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Resolve-ToolPath {
    # Same lookup order as toolpath.py: toolpaths.json (or $env:TOOLPATHS_JSON) -> BOTFORGE_<NAME>_BIN -> PATH.
    param([Parameter(Mandatory = $true)][string]$Name)
    $json = if ($env:TOOLPATHS_JSON) { $env:TOOLPATHS_JSON } else { Join-Path $PSScriptRoot "toolpaths.json" }
    if (Test-Path -LiteralPath $json) {
        $spec = (Get-Content -LiteralPath $json -Raw -Encoding UTF8 | ConvertFrom-Json).tools.$Name
        if ($spec -and $spec.preferred) {
            $p = [Environment]::ExpandEnvironmentVariables($spec.preferred)
            if (Test-Path -LiteralPath $p -PathType Leaf) { return $p }
        }
    }
    $envName = "BOTFORGE_" + $Name.ToUpper().Replace("-", "_") + "_BIN"
    $fromEnv = [Environment]::GetEnvironmentVariable($envName)
    if ($fromEnv) { return $fromEnv }
    $cmd = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { return $cmd.Source }
    throw "tool '$Name' is not configured and was not found on PATH"
}

$testPython = Resolve-ToolPath -Name python
Push-Location $PSScriptRoot
try {
    & $testPython -X utf8 -m pytest tests web/tests -q --tb=short --basetemp artifacts\_pytest_tmp
    $testExit = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $testExit
