<#
.SYNOPSIS
    One-line Windows PowerShell entrypoint for SAI Codex migration & distributed research catalog.

.DESCRIPTION
    Wraps the standalone zero-dependency Python 3.9+ core (`codex_migrate.py`) or an installed
    `sai` CLI to export local `~/.codex` + `~/.agents/skills`, upload over parallel resumable
    SSH chunks, restore the server-side Codex sidebar project tree and SQLite offsets, generate
    the distributed data catalog (`catalog.json` + `DATA-LOCATIONS.md`), and verify the result.

    Compatible with both Windows PowerShell 5.1 and PowerShell 7+.
    Runs in preview mode by default. Pass `-Apply` to execute with write-ahead backup and
    drift-safe surgical rollback support.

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

    [switch]$UpdateExisting,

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

function Test-IsWindowsAppsStub {
    param([string]$CandidatePath)
    if ([string]::IsNullOrWhiteSpace($CandidatePath)) {
        return $false
    }
    return ($CandidatePath -like '*\Microsoft\WindowsApps\*')
}

function Test-PythonCandidate {
    param(
        [string]$Executable,
        [string[]]$PrefixArgs
    )

    if (Test-IsWindowsAppsStub -CandidatePath $Executable) {
        return $null
    }

    $probeCode = 'import sys; print("%d.%d|%s" % (sys.version_info[0], sys.version_info[1], sys.executable))'
    $probeArgs = @()
    if ($PrefixArgs -and $PrefixArgs.Count -gt 0) {
        $probeArgs += $PrefixArgs
    }
    $probeArgs += @('-c', $probeCode)

    $prevEap = $ErrorActionPreference
    try {
        # In Windows PowerShell 5.1, native stderr under EAP=Stop can throw even when redirected.
        $ErrorActionPreference = 'Continue'
        $rawLines = @(& $Executable @probeArgs 2>$null)
        $code = $LASTEXITCODE
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $prevEap
    }

    if ($code -ne 0 -or $rawLines.Count -lt 1) {
        return $null
    }
    $firstLine = [string]$rawLines[0]
    if ($firstLine -match '^(\d+)\.(\d+)\|(.+)$') {
        $major = [int]$Matches[1]
        $minor = [int]$Matches[2]
        $resolvedExe = [string]$Matches[3]
        if (Test-IsWindowsAppsStub -CandidatePath $resolvedExe) {
            return $null
        }
        if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 9)) {
            return @{ Exe = $Executable; Prefix = $PrefixArgs; Version = "$major.$minor" }
        }
    }
    return $null
}

function Resolve-PythonCommand {
    param([string]$ExplicitPython)

    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($ExplicitPython)) {
        if (-not (Test-Path -LiteralPath $ExplicitPython)) {
            $cmdMatch = @(Get-Command -Name $ExplicitPython -CommandType Application -All -ErrorAction SilentlyContinue)
            if ($cmdMatch.Count -eq 0) {
                throw "Specified Python executable was not found: $ExplicitPython"
            }
            foreach ($m in $cmdMatch) {
                $candidates += @{ Exe = $m.Source; Prefix = @() }
            }
        } else {
            $candidates += @{ Exe = (Resolve-Path -LiteralPath $ExplicitPython).Path; Prefix = @() }
        }
    } else {
        # 1. Windows Python Launcher (`py -3`) avoids Microsoft Store WindowsApps aliases
        foreach ($cmd in @(Get-Command -Name 'py' -CommandType Application -All -ErrorAction SilentlyContinue)) {
            $candidates += @{ Exe = $cmd.Source; Prefix = @('-3') }
        }
        # 2. All `python` and `python3` entries on PATH, skipping WindowsApps stubs
        foreach ($name in @('python', 'python3')) {
            foreach ($cmd in @(Get-Command -Name $name -CommandType Application -All -ErrorAction SilentlyContinue)) {
                if (-not (Test-IsWindowsAppsStub -CandidatePath $cmd.Source)) {
                    $candidates += @{ Exe = $cmd.Source; Prefix = @() }
                }
            }
        }
        # 3. Standard per-user and system Python / Conda installation paths on Windows
        $globPaths = @()
        if ($env:LOCALAPPDATA) {
            $globPaths += (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\python.exe')
        }
        if ($env:CONDA_PREFIX) {
            $globPaths += (Join-Path $env:CONDA_PREFIX 'python.exe')
        }
        $globPaths += 'C:\Python3*\python.exe'
        foreach ($pattern in $globPaths) {
            $found = @(Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue | Sort-Object FullName -Descending)
            foreach ($item in $found) {
                $candidates += @{ Exe = $item.FullName; Prefix = @() }
            }
        }
    }

    $seen = @{}
    foreach ($cand in $candidates) {
        $key = ($cand.Exe.ToLowerInvariant() + '|' + ($cand.Prefix -join ' '))
        if ($seen.ContainsKey($key)) {
            continue
        }
        $seen[$key] = $true
        $ok = Test-PythonCandidate -Executable $cand.Exe -PrefixArgs $cand.Prefix
        if ($null -ne $ok) {
            return $ok
        }
    }

    throw 'Python 3.9+ was not found (Microsoft Store WindowsApps stubs are skipped). Install Python 3.9+ or pass -Python <path-to-python.exe>.'
}

function Resolve-CoreLauncher {
    param([string]$ExplicitScriptPath)

    if (-not [string]::IsNullOrWhiteSpace($ExplicitScriptPath)) {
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

$sshCmd = @(Get-Command -Name 'ssh' -CommandType Application -All -ErrorAction SilentlyContinue)
if ($sshCmd.Count -eq 0) {
    throw 'OpenSSH client (`ssh`) was not found on PATH. Enable Windows OpenSSH Client first.'
}

$launcher = Resolve-CoreLauncher -ExplicitScriptPath $ScriptPath
$saiCliCmd = @(Get-Command -Name 'sai' -CommandType Application -All -ErrorAction SilentlyContinue)

[string[]]$runArgs = @(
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
if ($UpdateExisting) {
    $runArgs += '--update-existing'
}
if (-not [string]::IsNullOrWhiteSpace($Provider)) {
    $runArgs += @('--provider', $Provider)
}
if (-not [string]::IsNullOrWhiteSpace($ProjectRoot)) {
    $runArgs += @('--project-root', $ProjectRoot)
}
if (-not [string]::IsNullOrWhiteSpace($CloudDrive)) {
    $runArgs += @('--cloud-drive', $CloudDrive)
}
if (-not [string]::IsNullOrWhiteSpace($Output)) {
    $runArgs += @('--output', $Output)
}
if (-not [string]::IsNullOrWhiteSpace($CodexHome)) {
    $runArgs += @('--codex-home', $CodexHome)
}
foreach ($m in @($Map)) {
    if (-not [string]::IsNullOrWhiteSpace($m)) {
        $runArgs += @('--map', $m)
    }
}
foreach ($d in @($Dataset)) {
    if (-not [string]::IsNullOrWhiteSpace($d)) {
        $runArgs += @('--dataset', $d)
    }
}
foreach ($opt in @($SshOpt)) {
    if (-not [string]::IsNullOrWhiteSpace($opt)) {
        $runArgs += @('--ssh-opt', $opt)
    }
}

if ($null -ne $launcher) {
    $py = Resolve-PythonCommand -ExplicitPython $Python
    if ($Json) {
        $runArgs += '--json'
    }
    if ($launcher.Kind -eq 'script') {
        [string[]]$invokeArgs = @()
        if ($py.Prefix -and $py.Prefix.Count -gt 0) { $invokeArgs += $py.Prefix }
        $invokeArgs += $launcher.Path
        $invokeArgs += $runArgs
        & $py.Exe @invokeArgs
        exit $LASTEXITCODE
    }
    $prevPythonPath = $env:PYTHONPATH
    try {
        $env:PYTHONPATH = if ($prevPythonPath) { "$($launcher.SrcRoot);$prevPythonPath" } else { $launcher.SrcRoot }
        [string[]]$invokeArgs = @()
        if ($py.Prefix -and $py.Prefix.Count -gt 0) { $invokeArgs += $py.Prefix }
        $invokeArgs += @('-m', 'sai_cli.codex_migrate')
        $invokeArgs += $runArgs
        & $py.Exe @invokeArgs
        exit $LASTEXITCODE
    } finally {
        $env:PYTHONPATH = $prevPythonPath
    }
}

if ($saiCliCmd.Count -gt 0) {
    $fmt = if ($Json) { 'json' } else { 'table' }
    [string[]]$cliArgs = @('migrate', 'codex') + $runArgs + @('--format', $fmt)
    & $saiCliCmd[0].Source @cliArgs
    exit $LASTEXITCODE
}

throw 'Neither `codex_migrate.py` nor `sai` CLI was found. Place `codex_migrate.py` next to this script or pass -ScriptPath.'
