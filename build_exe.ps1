# Build standalone Windows executables using PyInstaller:
#   1. dist\ShadowVault.exe       - Windowed UAC-elevated desktop GUI (Windows 10/11)
#   2. dist\ShadowVaultRescue.exe - Tkinter-free console Rescue Shell (WinPE / WinRE / Ventoy)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -m pip show pyinstaller | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing PyInstaller..."
    python -m pip install --upgrade pyinstaller
}

Write-Host "1/2 Building Tkinter-free console ShadowVaultRescue.exe (for WinPE / WinRE / Ventoy)..."
python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --console `
    --exclude-module tkinter `
    --exclude-module _tkinter `
    --exclude-module tcl `
    --exclude-module tk `
    --name ShadowVaultRescue `
    --hidden-import compression.zstd `
    rescue_entry.py

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed for ShadowVaultRescue.exe."
}

Write-Host "2/2 Building standalone ShadowVault.exe (UAC elevated, custom icon, windowed GUI + CLI)..."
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
    throw "PyInstaller build failed for ShadowVault.exe."
}

Write-Host "Built successfully:"
Get-Item (Join-Path $PSScriptRoot "dist\ShadowVault.exe"), (Join-Path $PSScriptRoot "dist\ShadowVaultRescue.exe") |
    Select-Object FullName, Length, LastWriteTime
