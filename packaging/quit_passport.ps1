param(
    [string]$Exe = ""
)

$ErrorActionPreference = "Stop"

if (-not $Exe) {
    $installed = Join-Path $env:LOCALAPPDATA "Programs\Passport\Passport.exe"
    if (Test-Path -LiteralPath $installed) {
        $Exe = $installed
    } else {
        $repo = Split-Path -Parent $PSScriptRoot
        $Exe = Join-Path $repo "dist\Passport.exe"
    }
}

$running = @(Get-Process -Name "Passport" -ErrorAction SilentlyContinue)
if ($running.Count -eq 0) {
    Write-Output "not running"
    exit 0
}

# Passport.exe is a windowless app, so start it and wait for the asking copy to end.
if (Test-Path -LiteralPath $Exe) {
    try {
        $asker = Start-Process -FilePath $Exe -ArgumentList "--quit" -PassThru
        $asker | Wait-Process -Timeout 15 -ErrorAction Stop
    } catch {
    }
}

try {
    $running | Wait-Process -Timeout 15 -ErrorAction Stop
} catch {
}

$still = @(Get-Process -Name "Passport" -ErrorAction SilentlyContinue)
if ($still.Count -eq 0) {
    Write-Output "quit cleanly"
    exit 0
}

$still | Stop-Process -Force -ErrorAction SilentlyContinue
Write-Output "forced"
exit 0
