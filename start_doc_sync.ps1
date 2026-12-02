[CmdletBinding()]
param(
    [ValidateSet('Start', 'Stop', 'Restart')]
    [string]$Action = 'Start',
    [int]$Port = 8765,
    [string]$Config,
    [string]$Storage,
    [string]$Logs,
    [string]$Python,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$legacyRoot = Join-Path $PSScriptRoot 'hackathon-project'
$pythonValue = if ($Python) { $Python } elseif ($env:DOCUSYNC_PYTHON) { $env:DOCUSYNC_PYTHON } else { $null }
if ($pythonValue) {
    $python = if ([IO.Path]::IsPathRooted($pythonValue)) { $pythonValue } else { Join-Path $PSScriptRoot $pythonValue }
} else {
    # Prefer the app environment already used by the legacy workspace; fresh clones use root .venv.
    $pythonCandidates = @(
        (Join-Path $legacyRoot '.venv\Scripts\python.exe'),
        (Join-Path $PSScriptRoot '.venv\Scripts\python.exe')
    )
    $python = $pythonCandidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    if (-not $python) { $python = $pythonCandidates[1] }
}
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    Write-Error "The DocuSync Python interpreter was not found at '$python'. Set up .venv using the project README, or pass -Python / set DOCUSYNC_PYTHON."
    exit 1
}

# Reuse existing local DocLayout assets in place when this is a legacy checkout.
$layoutPython = Join-Path $PSScriptRoot '.venv-doclayout\Scripts\python.exe'
$legacyLayoutPython = Join-Path $legacyRoot '.venv-doclayout\Scripts\python.exe'
if (-not $env:DOCUSYNC_DOCLAYOUT_PYTHON -and -not (Test-Path -LiteralPath $layoutPython -PathType Leaf) -and
    (Test-Path -LiteralPath $legacyLayoutPython -PathType Leaf)) {
    $env:DOCUSYNC_DOCLAYOUT_PYTHON = $legacyLayoutPython
}
$layoutRepo = Join-Path $PSScriptRoot 'third_party\DocLayout-YOLO-release-v2'
$legacyLayoutRepo = Join-Path $legacyRoot 'third_party\DocLayout-YOLO-release-v2'
if (-not $env:DOCUSYNC_DOCLAYOUT_REPO -and
    -not (Test-Path -LiteralPath (Join-Path $layoutRepo 'ultralytics\__init__.py') -PathType Leaf) -and
    (Test-Path -LiteralPath (Join-Path $legacyLayoutRepo 'ultralytics\__init__.py') -PathType Leaf)) {
    $env:DOCUSYNC_DOCLAYOUT_REPO = $legacyLayoutRepo
}
$layoutCheckpoint = Join-Path $PSScriptRoot 'models\layout\universal\DocLayout-YOLO-universal.pt'
$legacyCheckpoint = Join-Path $legacyRoot 'models\layout\universal\DocLayout-YOLO-universal.pt'
$rootCheckpointReady = $false
$legacyCheckpointReady = $false
if (Test-Path -LiteralPath $layoutCheckpoint -PathType Leaf) {
    $rootCheckpointReady = (Get-Item -LiteralPath $layoutCheckpoint).Length -gt 1024
}
if (Test-Path -LiteralPath $legacyCheckpoint -PathType Leaf) {
    $legacyCheckpointReady = (Get-Item -LiteralPath $legacyCheckpoint).Length -gt 1024
}
if (-not $env:DOCUSYNC_DOCLAYOUT_CHECKPOINT -and -not $rootCheckpointReady -and $legacyCheckpointReady) {
    $env:DOCUSYNC_DOCLAYOUT_CHECKPOINT = $legacyCheckpoint
}

function Resolve-RepoPath([string]$value) {
    if ([IO.Path]::IsPathRooted($value)) { return $value }
    return [IO.Path]::GetFullPath((Join-Path $PSScriptRoot $value))
}

$configPath = if ($Config) { Resolve-RepoPath $Config } else { $null }
$storagePath = $Storage
$logsPath = if ($Logs) { Resolve-RepoPath $Logs } else { $null }

$launchArgs = @('-B', (Join-Path $PSScriptRoot 'project\startup.py'), $Action.ToLowerInvariant(), '--port', $Port)
if ($configPath) { $launchArgs += @('--config', $configPath) }
if ($storagePath) { $launchArgs += @('--storage', (Resolve-RepoPath $storagePath)) }
if ($logsPath) { $launchArgs += @('--logs', $logsPath) }
if ($NoBrowser) { $launchArgs += '--no-browser' }

& $python @launchArgs
exit $LASTEXITCODE