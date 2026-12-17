# Build a portable app under 程序版本/01-最新版本.
# Usage: powershell -ExecutionPolicy Bypass -File .\build_exe.ps1 -VersionName NAME
param([string]$VersionName = (Get-Date -Format "yyyyMMdd-HHmmss"))
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here
if ($VersionName -notmatch '^[\p{L}\p{N}_-]+$') { throw "Invalid version name" }
$root = Split-Path -Parent $here
$target = Join-Path $root "outputs\程序版本\01-最新版本\程序-$VersionName"
$build = Join-Path $root "work\build-$VersionName"
if ((Test-Path -LiteralPath $target) -or (Test-Path -LiteralPath $build)) { throw "Version or build directory exists" }
New-Item -ItemType Directory -Force -Path $build | Out-Null

python -m pip install -r requirements.txt
$ortoolsLibs = python -c "import os,ortools; print(os.path.join(os.path.dirname(ortools.__file__), '.libs', '*.dll'))"
if ($LASTEXITCODE -ne 0 -or -not $ortoolsLibs) { throw "Cannot locate OR-Tools native libraries" }
python -m PyInstaller --noconfirm --clean --windowed `
  --name "AutoLayoutTool" `
  --icon "$here\assets\icons\SmartPrintLayout.ico" `
  --distpath "$target" --workpath "$build\work" --specpath "$build" `
  --collect-submodules imagecodecs `
  --add-binary "$ortoolsLibs;ortools/.libs" `
  --add-data "$here\assets\icons\SmartPrintLayout.ico;assets/icons" `
  --add-data "$here\assets\icons\SmartPrintLayout.png;assets/icons" `
  --runtime-hook "preload_ortools_hook.py" `
  --exclude-module tkinter `
  --exclude-module matplotlib `
  --exclude-module pytest `
  main.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

# Ship only the verified, dimension-only layouts alongside the executable.
$templateDir = Join-Path $target "AutoLayoutTool\templates"
New-Item -ItemType Directory -Path $templateDir -Force | Out-Null
foreach ($layout in "26121521_62_1620", "26121521_62_1625", "26112809_28_1625", "26110932_43_1441", "26113011_64_1625") {
    Copy-Item -LiteralPath (Join-Path $root "templates\$layout.json") -Destination $templateDir
}

Write-Host "Built: $target\AutoLayoutTool\AutoLayoutTool.exe"
