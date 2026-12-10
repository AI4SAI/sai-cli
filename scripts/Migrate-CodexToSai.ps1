<#
.SYNOPSIS
    One-line Windows PowerShell entrypoint for SAI Codex migration & distributed research catalog.

.DESCRIPTION
    Wraps the standalone zero-dependency Python 3.9+ core (`codex_migrate.py`) or an installed
    `sai` CLI to export local `~/.codex` + `~/.agents/skills`, upload over parallel resumable
    SSH chunks, restore the server-side Codex sidebar project tree and SQLite offsets, generate
    the distributed data catalog (`catalog.json` + `DATA-LOCATIONS.md`), and verify the result.

    Runs in preview mode by default. Pass `-Apply` to execute with automatic pre-import backup
    and one-command rollback support.

.EXAMPLE
    .\Migrate-CodexToSai.ps1 -Target sai

.EXAMPLE
    .\Migrate-CodexToSai.ps1 -Target sai -Apply -CloudDrive Z: `
        -Dataset 'POI_ISO=D:\RawData\Slides:authoritative_raw_data'
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Target,

    [switch]$Apply,

    [string]$Provider = 'sai',

    [string]$ProjectRoot = '',

    [string[]]$Map = @(),

    [string[]]$Dataset = @(),

    [string]$CloudDrive = '',

    [string]$DeviceLabel = 'windows-pc',

    [ValidateRange(1, 32)]
    [int]$Jobs = 8,

    [ValidateRange(1, 256)]
    [int]$ChunkMB = 48,

    [string]$Output = '',

    [string]$CodexHome = '',

    [string]$RemoteDir = '~/agent-move/incoming',

    [string[]]$SshOpt = @(),

    [switch]$Json,

    [string]$Python = '',

    [string]$ScriptPath = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Resolve-PythonCommand {
    param([string]$ExplicitPython)

    $candidates = @()
    if ($ExplicitPython) {
        $candidates += ,@($ExplicitPython)
    } else {
        $candidates += ,@('py', '-3')
        $candidates += ,@('python')
        $candidates += ,@('python3')
        if ($env:LOCALAPPDATA) {
            $localPythons = Get-ChildItem -Path (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\python.exe') -ErrorAction SilentlyContinue |
                Sort-Object FullName -Descending
            foreach ($item in $localPythons) {
                $candidates += ,@($item.FullName)
            }
        }
    }

    foreach ($cand in $candidates) {
        $exe = $cand[0]
        $prefix = @()
        if ($cand.Count -gt 1) {
            $prefix = $cand[1..($cand.Count - 1)]
        }
        $cmdInfo = Get-Command -Name $exe -ErrorAction SilentlyContinue
        if (-not $cmdInfo -and -not (Test-Path -LiteralPath $exe)) {
            continue
        }
        try {
            $verArgs = @($prefix + @('-c', 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")'))
            $verText = (& $exe @verArgs 2>$null | Select-Object -First 1)
            if ($LASTEXITCODE -eq 0 -and $verText -match '^(\d+)\.(\d+)$') {
                $major = [int]$Matches[1]
                $minor = [int]$Matches[2]
                if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 9)) {
                    return @{ Exe = $exe; Prefix = $prefix; Version = "$major.$minor" }
                }
            }
        } catch {
            continue
        }
    }

    throw 'Python 3.9+ was not found. Install Python 3.9+ or pass -Python <path-to-python.exe>.'
}

function Resolve-CoreLauncher {
    param([string]$ExplicitScriptPath)

    if ($ExplicitScriptPath) {
        if (-not (Test-Path -LiteralPath $ExplicitScriptPath)) {
            throw "Core migration script not found at: $ExplicitScriptPath"
        }
        return @{ Kind = 'script'; Path = (Resolve-Path -LiteralPath $ExplicitScriptPath).Path }
    }

    $here = Split-Path -Parent $PSCommandPath
    $siblingScript = Join-Path $here 'codex_migrate.py'
    if (Test-Path -LiteralPath $siblingScript) {
        return @{ Kind = 'script'; Path = (Resolve-Path -LiteralPath $siblingScript).Path }
    }

    $repoSrc = Join-Path $here '..\src'
    $repoPkg = Join-Path $repoSrc 'sai_cli\codex_migrate\__main__.py'
    if (Test-Path -LiteralPath $repoPkg) {
        return @{ Kind = 'module'; SrcRoot = (Resolve-Path -LiteralPath $repoSrc).Path }
    }
    return $null
}

if (-not (Get-Command -Name 'ssh' -ErrorAction SilentlyContinue)) {
    throw 'OpenSSH client (`ssh`) was not found on PATH. Enable Windows OpenSSH Client first.'
}

$launcher = Resolve-CoreLauncher -ExplicitScriptPath $ScriptPath
$saiCli = Get-Command -Name 'sai' -ErrorAction SilentlyContinue

$runArgs = @(
    'run',
    '--target', $Target,
    '--remote-dir', $RemoteDir,
    '--jobs', "$Jobs",
    '--chunk-mb', "$ChunkMB",
    '--device-label', $DeviceLabel
)
if ($Apply) {
    $runArgs += '--apply'
} else {
    $runArgs += '--preview'
}
if ($Provider) {
    $runArgs += @('--provider', $Provider)
}
if ($ProjectRoot) {
    $runArgs += @('--project-root', $ProjectRoot)
}
if ($CloudDrive) {
    $runArgs += @('--cloud-drive', $CloudDrive)
}
if ($Output) {
    $runArgs += @('--output', $Output)
}
if ($CodexHome) {
    $runArgs += @('--codex-home', $CodexHome)
}
foreach ($m in $Map) {
    $runArgs += @('--map', $m)
}
foreach ($d in $Dataset) {
    $runArgs += @('--dataset', $d)
}
foreach ($opt in $SshOpt) {
    $runArgs += @('--ssh-opt', $opt)
}

if ($launcher) {
    $py = Resolve-PythonCommand -ExplicitPython $Python
    if ($Json) {
        $runArgs += '--json'
    }
    if ($launcher.Kind -eq 'script') {
        $invokeArgs = @($py.Prefix + @($launcher.Path) + $runArgs)
        & $py.Exe @invokeArgs
        exit $LASTEXITCODE
    }
    $prevPythonPath = $env:PYTHONPATH
    try {
        $env:PYTHONPATH = if ($prevPythonPath) { "$($launcher.SrcRoot);$prevPythonPath" } else { $launcher.SrcRoot }
        $invokeArgs = @($py.Prefix + @('-m', 'sai_cli.codex_migrate') + $runArgs)
        & $py.Exe @invokeArgs
        exit $LASTEXITCODE
    } finally {
        $env:PYTHONPATH = $prevPythonPath
    }
}

if ($saiCli) {
    $fmt = if ($Json) { 'json' } else { 'table' }
    & $saiCli.Source @('migrate', 'codex') @runArgs @('--format', $fmt)
    exit $LASTEXITCODE
}

throw 'Neither `codex_migrate.py` nor `sai` CLI was found. Place `codex_migrate.py` next to this script or pass -ScriptPath.'
