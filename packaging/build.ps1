param(
    # The speech engine that ships inside Passport.exe. Without one it is built from engine\.
    [string]$Engine = (Join-Path (Split-Path -Parent $PSScriptRoot) 'engine\dist')
)

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $root '.venv'
$python = Join-Path $venv 'Scripts\python.exe'
$requirements = Join-Path $root 'bridge\requirements.txt'
$spec = Join-Path $PSScriptRoot 'passport.spec'
$dist = Join-Path $root 'dist'
$work = Join-Path $root 'build'

if (-not (Test-Path -LiteralPath (Join-Path $Engine 'passport-engine.exe'))) {
    & (Join-Path $root 'engine\build.ps1')
}

if (-not (Test-Path -LiteralPath $python)) {
    python -m venv $venv
    if ($LASTEXITCODE -ne 0) {
        throw 'Failed to create the repository .venv'
    }
}
# In a repository that a sandbox marked as low trust, Python may not write temporary files, and pip
# tries that forever.
icacls $venv /setintegritylevel '(OI)(CI)M' /q | Out-Null

& $python -m pip install --disable-pip-version-check --quiet -r $requirements
if ($LASTEXITCODE -ne 0) {
    throw 'Failed to install bridge requirements into .venv'
}

& $python -m pip install --disable-pip-version-check --quiet 'pyinstaller>=6,<7'
if ($LASTEXITCODE -ne 0) {
    throw 'Failed to install PyInstaller into .venv'
}

& $python (Join-Path $PSScriptRoot 'engine_archive.py') $Engine (Join-Path $work 'engine.zip')
if ($LASTEXITCODE -ne 0) {
    throw 'Failed to pack the speech engine'
}

# PyInstaller logs to stderr; Stop would turn that log into an error once output is redirected.
$ErrorActionPreference = 'Continue'
& $python -m PyInstaller --noconfirm --clean --distpath $dist --workpath $work $spec
$ErrorActionPreference = 'Stop'
if ($LASTEXITCODE -ne 0) {
    throw 'PyInstaller build failed'
}

$exe = Join-Path $dist 'Passport.exe'
if (-not (Test-Path -LiteralPath $exe)) {
    throw 'Passport.exe was not built'
}
icacls $dist /setintegritylevel '(OI)(CI)M' /q | Out-Null  # or it can't unpack itself from here

$size = (Get-Item -LiteralPath $exe).Length
Write-Output "Passport.exe $size bytes"
