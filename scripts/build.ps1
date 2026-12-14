[CmdletBinding()]
param(
    [string]$Python = (Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"),
    [string]$Dist = "dist",
    [string]$Work = "build"
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$pendingReceiptPath = $null
Push-Location $root
try {
    if (-not $PSBoundParameters.ContainsKey("Python") -and -not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        throw "Project Python not found. Run 'uv sync --locked --group dev' or specify -Python."
    }
    $pythonCommand = Get-Command $Python -ErrorAction Stop
    $pythonPath = $pythonCommand.Source
    $platform = & $pythonPath -c "import sys; print(sys.platform)"
    if ($LASTEXITCODE -ne 0 -or $platform -ne "win32") {
        throw "A native Windows Python is required (reported sys.platform='$platform'). No artifact was built."
    }
    Write-Host "Build Python: $pythonPath"
    & $pythonPath -c "import PyInstaller, textual, httpx, pydantic, platformdirs, tomli_w"
    if ($LASTEXITCODE -ne 0) {
        throw "Missing build dependencies in $pythonPath. Run 'uv sync --locked --group dev' and retry without -Python."
    }
    $distPath = Join-Path $root $Dist
    $workPath = Join-Path $root $Work
    $exePath = Join-Path $distPath "basalt-worker.exe"
    $receiptPath = Join-Path $distPath "build-receipt.json"
    $pendingReceiptPath = "$receiptPath.$([guid]::NewGuid().ToString('N')).tmp"

    # A receipt is a success marker. Invalidate it before any build output is created or changed.
    Remove-Item -Force -ErrorAction SilentlyContinue $receiptPath
    New-Item -ItemType Directory -Force -Path $distPath | Out-Null
    Remove-Item -Force -ErrorAction SilentlyContinue $exePath
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $workPath

    & $pythonPath -m PyInstaller --noconfirm --clean --distpath $distPath --workpath $workPath `
        (Join-Path $root "packaging/basalt-worker.spec")
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $exePath)) {
        throw "PyInstaller failed or did not create a fresh $exePath"
    }

    $version = & $exePath --version
    if ($LASTEXITCODE -ne 0 -or $version -ne "basalt-worker 0.7.0 (bridge agent BasaltWorker:0.7.0:jesdga95/basalt)") {
        throw "Compiled --version failed or identity did not match: $version"
    }
    $helpText = & $exePath --help 2>&1 | Out-String
    if ($LASTEXITCODE -ne 0 -or $helpText -notmatch "--screenshot" -or $helpText -notmatch "--config-dir") {
        throw "Compiled --help check failed (exit $LASTEXITCODE):`n$helpText"
    }

    $qaRoot = Join-Path ([IO.Path]::GetTempPath()) ("basalt-worker-qa-" + [guid]::NewGuid().ToString("N"))
    $configDir = Join-Path $qaRoot "config"
    $screenshots = Join-Path $qaRoot "screenshots"
    New-Item -ItemType Directory -Force -Path $configDir | Out-Null
    try {
        $env:BASALT_WORKER_CONFIG_DIR = $configDir
        Push-Location $qaRoot
        try {
            & $exePath --config-dir $configDir --screenshot $screenshots
            if ($LASTEXITCODE -ne 0) { throw "Compiled --screenshot returned $LASTEXITCODE" }
        } finally { Pop-Location }
        $svgs = @(Get-ChildItem -LiteralPath $screenshots -Filter "*.svg" -File)
        $expected = @("dashboard", "horde", "jobs", "worker", "engine", "engine_config", "model_card", "settings", "logs", "help")
        foreach ($name in $expected) {
            $svg = Join-Path $screenshots "$name.svg"
            if (-not (Test-Path -LiteralPath $svg) -or (Get-Item $svg).Length -eq 0) {
                throw "Missing or empty pane SVG: $name.svg"
            }
            if ((Get-Content -Raw -LiteralPath $svg) -notmatch "<svg") { throw "Invalid SVG: $name.svg" }
        }
        if ($svgs.Count -ne $expected.Count) { throw "Expected $($expected.Count) pane SVGs; found $($svgs.Count)." }
    } finally {
        Remove-Item Env:BASALT_WORKER_CONFIG_DIR -ErrorAction SilentlyContinue
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $qaRoot
    }
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $exePath).Hash.ToLowerInvariant()
    $receipt = [ordered]@{
        built_utc = [DateTime]::UtcNow.ToString("o")
        source_commit = (& git rev-parse HEAD 2>$null)
        python = $pythonPath
        python_platform = $platform
        executable = "basalt-worker.exe"
        sha256 = $hash
        checks = @("--version", "--help", "--screenshot: 10 pane SVGs from unrelated temporary cwd; isolated config")
    }
    $receipt | ConvertTo-Json -Depth 5 | Set-Content -Encoding utf8 $pendingReceiptPath
    Move-Item -Force -LiteralPath $pendingReceiptPath -Destination $receiptPath
    Write-Host "Built $exePath"
    Write-Host "SHA256 $hash"
} finally {
    if ($null -ne $pendingReceiptPath) {
        Remove-Item -Force -ErrorAction SilentlyContinue $pendingReceiptPath
    }
    Pop-Location
}
