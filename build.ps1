param(
    [string]$Python = "",
    [string]$Iscc = "",
    [switch]$InstallBuildDependencies
)

$ErrorActionPreference = "Stop"
$projectRoot = [System.IO.Path]::GetFullPath($PSScriptRoot)

if (-not $Python) {
    $Python = Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe"
}
if (-not $Iscc) {
    $userIscc = Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"
    $machineIscc = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
    $Iscc = if (Test-Path -LiteralPath $userIscc) { $userIscc } else { $machineIscc }
}

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Python 3.11 was not found at: $Python"
}

if ($InstallBuildDependencies) {
    & $Python -m pip install -r (Join-Path $projectRoot "requirements-build.txt")
    if ($LASTEXITCODE -ne 0) { throw "Failed to install Python build dependencies" }
}

& $Python (Join-Path $projectRoot "tools\sync_release_metadata.py")
if ($LASTEXITCODE -ne 0) { throw "Failed to synchronize release metadata" }

& $Python -m PyInstaller `
    --noconfirm `
    --clean `
    --distpath (Join-Path $projectRoot "build\updater-dist") `
    --workpath (Join-Path $projectRoot "build\updater-work") `
    (Join-Path $projectRoot "updater.spec")
if ($LASTEXITCODE -ne 0) { throw "Updater helper build failed" }

& $Python -m PyInstaller --noconfirm --clean (Join-Path $projectRoot "obsplay.spec")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

if (-not (Test-Path -LiteralPath $Iscc -PathType Leaf)) {
    throw "Inno Setup compiler was not found at: $Iscc"
}

$compiler = Start-Process `
    -FilePath $Iscc `
    -ArgumentList (Join-Path $projectRoot "installer\obsplay.iss") `
    -Wait `
    -PassThru `
    -WindowStyle Hidden
if ($compiler.ExitCode -ne 0) { throw "Installer build failed" }

$version = (& $Python -c "from core.version import APP_VERSION; print(APP_VERSION)").Trim()
Write-Host "Installer: $projectRoot\installer\output\OBSPlay-Setup-$version.exe"
