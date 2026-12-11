# Build standalone Windows ShadowVault.exe using PyInstaller
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -m pip show pyinstaller | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing PyInstaller..."
    python -m pip install --upgrade pyinstaller
}

Write-Host "Building standalone ShadowVault.exe (UAC elevated, custom icon, windowed GUI + CLI)..."
python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --uac-admin `
    --icon assets\shadowvault.ico `
    --add-data "assets\shadowvault.ico;assets" `
    --name ShadowVault `
    --hidden-import compression.zstd `
    entry_point.py

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed."
}

$exe = Join-Path $PSScriptRoot "dist\ShadowVault.exe"
Write-Host "Built successfully: $exe"
Get-Item $exe | Select-Object FullName, Length, LastWriteTime
