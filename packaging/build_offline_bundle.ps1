<#
.SYNOPSIS
    Build a self-contained Windows offline deployment bundle for ReleasePilot (P1-13).
.DESCRIPTION
    Packages Python wheels, Playwright Chromium browser binaries, WinSW service template,
    and sample external YAML configs into a single offline directory / ZIP archive for
    air-gapped intranet deployment (zero internet access required on target host).
#>
[CmdletBinding()]
param(
    [string]$OutputDir = "dist\release-pilot-offline",
    [string]$PythonExe = "python",
    [switch]$CreateZip
)

$ErrorActionPreference = "Stop"
throw "Retired: this bundle has no web pages. Use: python packaging\build_bundle.py"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$TargetDir = Join-Path $RepoRoot $OutputDir
$WheelDir = Join-Path $TargetDir "wheels"
$BrowserDir = Join-Path $TargetDir "playwright-browsers"
$ConfigDir = Join-Path $TargetDir "config-samples"

Write-Host "[1/5] Preparing output directory: $TargetDir"
if (Test-Path $TargetDir) {
    Remove-Item -Recurse -Force $TargetDir
}
New-Item -ItemType Directory -Path $WheelDir, $BrowserDir, $ConfigDir | Out-Null

Write-Host "[2/5] Downloading Python dependency wheels..."
& $PythonExe -m pip download --dest $WheelDir $RepoRoot

Write-Host "[3/5] Downloading Playwright Chromium offline browser cache..."
$env:PLAYWRIGHT_BROWSERS_PATH = $BrowserDir
& $PythonExe -m playwright install chromium

Write-Host "[4/5] Copying WinSW template, offline installer helper, and sanitized config templates..."
Copy-Item (Join-Path $RepoRoot "packaging\release-pilot-winsw.xml") (Join-Path $TargetDir "release-pilot-winsw.xml")
Copy-Item (Join-Path $RepoRoot "packaging\README.md") (Join-Path $TargetDir "README.md")
Copy-Item (Join-Path $RepoRoot "config\*.yaml") $ConfigDir

$InstallHelper = @'
param(
    [string]$InstallDir = "C:\ReleasePilot",
    [string]$PythonExe = "python"
)
$ErrorActionPreference = "Stop"
$BundleDir = $PSScriptRoot
New-Item -ItemType Directory -Force -Path $InstallDir, (Join-Path $InstallDir "data"), (Join-Path $InstallDir "site-config") | Out-Null

& $PythonExe -m venv (Join-Path $InstallDir "venv")
$VenvPy = Join-Path $InstallDir "venv\Scripts\python.exe"
& $VenvPy -m pip install --no-index --find-links (Join-Path $BundleDir "wheels") release-pilot

Copy-Item -Recurse -Force (Join-Path $BundleDir "playwright-browsers") (Join-Path $InstallDir "playwright-browsers")
Copy-Item -Force (Join-Path $BundleDir "release-pilot-winsw.xml") (Join-Path $InstallDir "release-pilot-winsw.xml")
Write-Host "Offline install complete. Configure external site YAML under $InstallDir\site-config and start service."
'@
Set-Content -Path (Join-Path $TargetDir "install-offline.ps1") -Value $InstallHelper -Encoding UTF8

Write-Host "[5/5] Writing bundle manifest..."
$Files = Get-ChildItem -Path $TargetDir -Recurse -File | ForEach-Object {
    $Hash = (Get-FileHash -Path $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    $Rel = $_.FullName.Substring($TargetDir.Length + 1).Replace("\", "/")
    "$Hash  $Rel"
}
Set-Content -Path (Join-Path $TargetDir "SHA256SUMS.txt") -Value $Files -Encoding UTF8

if ($CreateZip) {
    $ZipPath = "$TargetDir.zip"
    if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
    Compress-Archive -Path "$TargetDir\*" -DestinationPath $ZipPath
    Write-Host "Created offline bundle archive: $ZipPath"
} else {
    Write-Host "Offline bundle ready at: $TargetDir"
}
