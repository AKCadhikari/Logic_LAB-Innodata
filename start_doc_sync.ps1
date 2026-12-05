[CmdletBinding()]
param(
    [ValidateSet('Start', 'Stop', 'Restart')]
    [string]$Action = 'Start',
    [int]$Port = 8765,
    [string]$Config,
    [string]$Storage,
    [string]$Logs,
    [string]$Python,
    [string]$InputDir,
    [string]$OutputDir,
    [string]$RunDir,
    [string]$Phase2Root,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$workspaceRoot = $PSScriptRoot
$pythonValue = if ($Python) { $Python } elseif ($env:DOCUSYNC_PYTHON) { $env:DOCUSYNC_PYTHON } else { $null }
if ($pythonValue) {
    $python = if ([IO.Path]::IsPathRooted($pythonValue)) { $pythonValue } else { Join-Path $workspaceRoot $pythonValue }
} else {
    $python = Join-Path $workspaceRoot '.venv\Scripts\python.exe'
}
$startupScript = Join-Path $workspaceRoot 'project\startup.py'
$storageRoot = if ($Storage) {
    if ([IO.Path]::IsPathRooted($Storage)) { $Storage } else { Join-Path $workspaceRoot $Storage }
} else {
    Join-Path $workspaceRoot 'storage'
}
if (-not $Storage) { $Storage = $storageRoot }
$env:YOLO_CONFIG_DIR = Join-Path $storageRoot 'runtime\ultralytics'
if ($Action -ne 'Stop') {
    New-Item -ItemType Directory -Path $env:YOLO_CONFIG_DIR -Force | Out-Null
}
if (-not $InputDir)  { $InputDir = Join-Path $workspaceRoot 'phase-1\input' }
if (-not $OutputDir) { $OutputDir = Join-Path $workspaceRoot 'phase-1\output' }
if (-not $Logs)      { $Logs = Join-Path $workspaceRoot 'logs' }
if (-not $RunDir)    { $RunDir = Join-Path $storageRoot 'phase-1\docsync_run' }
if (-not $Phase2Root) { $Phase2Root = $workspaceRoot }
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    Write-Error "The DocuSync Python interpreter was not found at '$python'. Set up the root .venv, or pass -Python / set DOCUSYNC_PYTHON."
    exit 1
}

$launchArgs = @('-B', $startupScript, $Action.ToLowerInvariant(), '--port', $Port)
$launchArgs += @('--input', $InputDir, '--output', $OutputDir, '--run-dir', $RunDir)
$launchArgs += @('--phase2-root', $Phase2Root)
if ($Config)  { $launchArgs += @('--config', $Config) }
if ($Storage) { $launchArgs += @('--storage', $Storage) }
if ($Logs)    { $launchArgs += @('--logs', $Logs) }
if ($NoBrowser) { $launchArgs += '--no-browser' }

Push-Location $workspaceRoot
try {
    & $python @launchArgs
    $exitCode = $LASTEXITCODE
}
finally {
    Pop-Location
}
exit $exitCode
