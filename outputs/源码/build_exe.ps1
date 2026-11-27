# Build a portable Windows app folder: ..\程序\AutoLayoutTool.exe (+ _internal)
# Usage: powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here

python -m pip install -r requirements.txt
$ortoolsLibs = python -c "import os,ortools; print(os.path.join(os.path.dirname(ortools.__file__), '.libs', '*.dll'))"
if ($LASTEXITCODE -ne 0 -or -not $ortoolsLibs) { throw "Cannot locate OR-Tools native libraries" }
python -m PyInstaller --noconfirm --clean --windowed `
  --name "AutoLayoutTool" `
  --collect-submodules imagecodecs `
  --add-binary "$ortoolsLibs;ortools/.libs" `
  --runtime-hook "preload_ortools_hook.py" `
  --exclude-module tkinter `
  --exclude-module matplotlib `
  --exclude-module pytest `
  main.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

$target = Join-Path (Split-Path -Parent $here) "程序"
New-Item -ItemType Directory -Force -Path $target | Out-Null
Copy-Item "dist\AutoLayoutTool\*" $target -Recurse -Force
Write-Host "Built: $target\AutoLayoutTool.exe"
