# Builds Passport's speech engine into engine\dist. It needs Rust, the Visual Studio C++ build
# tools and the Vulkan SDK, and takes some minutes the first time.
param([switch]$Test)  # runs the engine's own tests too

$ErrorActionPreference = 'Stop'

$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
$studio = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $studio) { throw 'The Visual Studio C++ build tools are not installed' }
if (-not $env:VULKAN_SDK) { throw 'The Vulkan SDK is not installed (VULKAN_SDK is not set)' }

# The compiler's own environment, for this script only. vcvars64 itself calls vswhere by name.
$env:PATH = "$(Split-Path $vswhere);$env:PATH"
cmd /c "`"$studio\VC\Auxiliary\Build\vcvars64.bat`" >nul 2>nul && set" | ForEach-Object {
    $name, $value = $_ -split '=', 2
    if ($name -and $value) { Set-Item -LiteralPath "env:$name" -Value $value }
}
if (-not $env:VCToolsRedistDir) { throw 'The Visual Studio environment did not load' }

# MSBuild fails when a program with other rights made its folder in the shared one.
$env:TEMP = $env:TMP = (New-Item -ItemType Directory -Force (Join-Path $PSScriptRoot 'target\tmp')).FullName

# The finished files must not name this computer's user folder.
$env:RUSTFLAGS = "--remap-path-prefix=$env:USERPROFILE=~ --remap-path-prefix=$PSScriptRoot=engine"
$env:CL = "/d1trimfile:`"$env:USERPROFILE`""
Push-Location $PSScriptRoot
try {
    $ErrorActionPreference = 'Continue'
    if ($Test) { cargo test --release --locked }
    if (-not $Test -or $LASTEXITCODE -eq 0) { cargo build --release --locked }
    $ErrorActionPreference = 'Stop'
    if ($LASTEXITCODE -ne 0) { throw 'The engine did not build' }
} finally {
    Pop-Location
}

$dist = Join-Path $PSScriptRoot 'dist'
if (Test-Path -LiteralPath $dist) { Remove-Item -LiteralPath $dist -Recurse }
New-Item -ItemType Directory -Path $dist | Out-Null
# A sandbox can mark the repository as low trust. Windows then runs the programs in it with so few
# rights that they find no graphics card on the hidden desktop of the verify-passport skill.
icacls $dist /setintegritylevel '(OI)(CI)M' /q | Out-Null
$built = Join-Path $PSScriptRoot 'target\release'
Copy-Item (Join-Path $built 'passport-engine.exe'), (Join-Path $built '*.dll'), (Join-Path $PSScriptRoot 'LICENSE.txt') $dist
Copy-Item (Join-Path $env:VCToolsRedistDir 'x64\Microsoft.VC143.CRT\*.dll') $dist
Get-ChildItem $dist | Select-Object Name, Length
