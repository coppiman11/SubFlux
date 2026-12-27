# SubFlux Review helper for Windows (SPEC section 12).
#
# Makes the dashboard's Review button open a movie's .el.srt with the default
# app for .srt files (Subtitle Edit), straight from the network share.
# Installs for the current Windows user only; no admin rights needed.
#
# Downloaded from the SubFlux dashboard, which filled in the share below.
# Run it again to update or remove the helper.

$ErrorActionPreference = 'Stop'
$ShareRoot  = '__SMB_ROOT__'
$Folder     = Join-Path $env:LOCALAPPDATA 'SubFlux'
$Handler    = Join-Path $Folder 'review-helper.ps1'
$ClassKey   = 'HKCU:\Software\Classes\subflux'

function Finish([string]$Message) {
    Write-Host ''
    Write-Host $Message
    Write-Host ''
    Read-Host 'Press Enter to close'
    exit
}

function Remove-Helper {
    if (Test-Path $ClassKey) { Remove-Item $ClassKey -Recurse -Force }
    if (Test-Path $Folder) { Remove-Item $Folder -Recurse -Force }
}

Write-Host 'SubFlux Review helper'
Write-Host '====================='
Write-Host "Opens subtitles from $ShareRoot when you click Review in the dashboard."
Write-Host ''

if (Test-Path $ClassKey) {
    Write-Host 'The Review helper is already installed.'
    Write-Host '  [U] Update it (use this after changing SMB_ROOT)'
    Write-Host '  [R] Remove it'
    Write-Host '  [C] Cancel'
    $choice = (Read-Host 'Your choice').Trim().ToUpper()
    if ($choice -eq 'R') {
        Remove-Helper
        Finish 'Removed. The Review button no longer opens anything on this PC.'
    }
    if ($choice -ne 'U') { Finish 'Nothing changed.' }
}

# The handler: runs on every Review click, with no window (conhost --headless).
# It only opens .srt files on the share; any other link is ignored.
$HandlerCode = @'
param([string]$Link)

$ShareRoot = '__SMB_ROOT__'

function Show-Problem([string]$Text) {
    Add-Type -AssemblyName System.Windows.Forms
    [void][System.Windows.Forms.MessageBox]::Show($Text, 'SubFlux Review helper', 'OK', 'Warning')
}

# subflux://open?path=<encoded UNC path>  (some browsers add a slash: open/?path=)
if ($Link -notmatch '^subflux://open/?\?path=([^&]+)$') { exit }
try {
    $Path = [Uri]::UnescapeDataString($Matches[1])
    $Full = [IO.Path]::GetFullPath($Path)          # resolves any .. so the check below holds
} catch { exit }

$Root = $ShareRoot.TrimEnd('\') + '\'
if (-not $Full.StartsWith($Root, [StringComparison]::OrdinalIgnoreCase)) { exit }
if (-not $Full.EndsWith('.srt', [StringComparison]::OrdinalIgnoreCase)) { exit }
if ($Full.IndexOfAny([char[]]'*?<>|"') -ge 0) { exit }

if (-not (Test-Path -LiteralPath $Full -PathType Leaf)) {
    Show-Problem "This subtitle isn't there anymore:`n`n$Full`n`nReload the SubFlux dashboard. If the folder was moved, the dashboard has the new place."
    exit
}
try {
    Invoke-Item -LiteralPath $Full                  # the default app for .srt
} catch {
    Show-Problem "Windows couldn't open the subtitle:`n`n$Full`n`n$($_.Exception.Message)"
}
'@

try {
    New-Item -ItemType Directory -Path $Folder -Force | Out-Null
    # UTF-8 with BOM, so Windows PowerShell reads any non-English share name correctly.
    [IO.File]::WriteAllText($Handler, $HandlerCode, (New-Object Text.UTF8Encoding $true))

    $PowerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $Conhost    = Join-Path $env:SystemRoot 'System32\conhost.exe'
    $Command    = "`"$Conhost`" --headless `"$PowerShell`" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$Handler`" `"%1`""

    New-Item -Path "$ClassKey\shell\open\command" -Force | Out-Null
    Set-ItemProperty -Path $ClassKey -Name '(default)' -Value 'URL:SubFlux Review'
    Set-ItemProperty -Path $ClassKey -Name 'URL Protocol' -Value ''
    Set-ItemProperty -Path "$ClassKey\shell\open\command" -Name '(default)' -Value $Command
} catch {
    Remove-Helper
    Finish "Installing failed, nothing was left behind: $($_.Exception.Message)"
}

Finish @"
Installed.

Click Review on a movie in the SubFlux dashboard. The first time, your browser
asks whether to open the SubFlux link: tick 'Always allow' and choose Open.

To update or remove the helper, run this file again.
"@
