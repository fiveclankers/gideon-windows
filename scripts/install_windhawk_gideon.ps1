<#
.SYNOPSIS
    Validate, install, and compile the GIDEON Voice Island Windhawk mod.

.DESCRIPTION
    Validates windhawk/gideon-dynamic-island.wh.cpp using windhawk-cli.exe.
    Installing and compiling Windhawk mods under C:\ProgramData\Windhawk requires
    Administrator privileges (UAC). Without -Elevated / elevation, this script
    validates the mod metadata safely and prints the exact commands/UI steps.

.PARAMETER Install
    Install/compile the mod via windhawk-cli.exe (requires Administrator).

.PARAMETER Elevated
    Relaunch this script in an elevated PowerShell prompt (UAC) with -Install.

.PARAMETER Disable
    Disable the installed mod instead of enabling it (with -Install).

.PARAMETER Status
    Query Windhawk CLI for the current installation status of gideon-dynamic-island.

.PARAMETER DryRun
    Validate metadata and print the exact install commands without modifying Windhawk.
#>
[CmdletBinding()]
param(
    [switch]$Install,
    [switch]$Elevated,
    [switch]$Disable,
    [switch]$Status,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$ModSource = Join-Path $RepoRoot 'windhawk\gideon-dynamic-island.wh.cpp'
$ModId = 'gideon-dynamic-island'
$WindhawkCli = 'C:\Program Files\Windhawk\windhawk-cli.exe'

function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

if (-not (Test-Path $ModSource)) {
    throw "Mod source not found: $ModSource"
}

if (-not (Test-Path $WindhawkCli)) {
    Write-Warning "Windhawk CLI not found at '$WindhawkCli'."
    Write-Host "Install Windhawk from https://windhawk.net, then either:"
    Write-Host "  1. Open Windhawk UI -> 'Explore' -> 'Create a new mod', paste '$ModSource', and click 'Compile mod'."
    Write-Host "  2. Or re-run this script once Windhawk is installed."
    exit 1
}

Write-Host "[1/3] Validating Windhawk mod metadata & settings..." -ForegroundColor Cyan
& $WindhawkCli source meta --strict $ModSource
if ($LASTEXITCODE -ne 0) {
    throw "windhawk-cli source meta --strict failed with exit code $LASTEXITCODE"
}

if ($Status) {
    Write-Host "`n[Status] Querying installed Windhawk mods..." -ForegroundColor Cyan
    & $WindhawkCli mod show $ModId
    exit $LASTEXITCODE
}

$InstallCmd = "`"$WindhawkCli`" mod install --file `"$ModSource`" --strict"
if ($Disable) {
    $InstallCmd += " --disabled"
}

if ($DryRun) {
    Write-Host "`n[DryRun] Would execute (as Administrator):" -ForegroundColor Yellow
    Write-Host "  $InstallCmd"
    exit 0
}

if ($Elevated -and -not (Test-IsAdmin)) {
    Write-Host "[2/3] Requesting elevation (UAC) to install & compile $ModId..." -ForegroundColor Yellow
    $argList = @(
        '-NoProfile',
        '-ExecutionPolicy', 'Bypass',
        '-File', "`"$($MyInvocation.MyCommand.Path)`"",
        '-Install'
    )
    if ($Disable) { $argList += '-Disable' }
    $proc = Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $argList -Wait -PassThru
    exit $proc.ExitCode
}

if ($Install -or (Test-IsAdmin)) {
    if (-not (Test-IsAdmin)) {
        Write-Warning "Administrator privileges are required to install/compile mods into C:\ProgramData\Windhawk."
        Write-Host "Re-run with -Elevated, or run this command in an elevated terminal:" -ForegroundColor Yellow
        Write-Host "  $InstallCmd"
        exit 2
    }

    Write-Host "`n[2/3] Compiling & installing $ModId via Windhawk CLI..." -ForegroundColor Cyan
    $cliArgs = @('mod', 'install', '--file', $ModSource, '--strict')
    if ($Disable) {
        $cliArgs += '--disabled'
    }
    & $WindhawkCli @cliArgs
    if ($LASTEXITCODE -ne 0) {
        throw "windhawk-cli mod install failed with exit code $LASTEXITCODE"
    }

    if (-not $Disable) {
        Write-Host "[3/3] Ensuring $ModId is enabled..." -ForegroundColor Cyan
        & $WindhawkCli mod enable $ModId
    }
    Write-Host "`nDone! GIDEON Voice Island is installed in Windhawk." -ForegroundColor Green
    exit 0
}

Write-Host "`n[2/3] Metadata validated. Admin privileges are required to compile into Windhawk." -ForegroundColor Green
Write-Host "Choose one of the following options:"
Write-Host "  Option A (Elevated CLI):"
Write-Host "    powershell -ExecutionPolicy Bypass -File `"$($MyInvocation.MyCommand.Path)`" -Elevated"
Write-Host "  Option B (Manual Elevated Command):"
Write-Host "    $InstallCmd"
Write-Host "  Option C (Windhawk UI):"
Write-Host "    Open Windhawk -> Create a new mod -> paste `"$ModSource`" -> Compile mod."
exit 0
