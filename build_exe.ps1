# Build the Windows executables with PyInstaller.
#   pip install pyinstaller
#   .\build_exe.ps1
# Results: dist\AirportApronExtractor.exe (desktop app)
#          dist\airport-apron-extractor-cli.exe (command line)
# build\ and dist\ are git-ignored.

# PyInstaller logs to stderr, so failures are detected with $LASTEXITCODE
# (not $ErrorActionPreference = "Stop", which would treat any log line as an error).
Set-Location $PSScriptRoot

$common = @("--noconfirm", "--clean", "--onefile",
            "--distpath", "dist", "--workpath", "build", "--specpath", "build")

python -m PyInstaller @common --windowed --name AirportApronExtractor airport_apron_extractor_gui.py
if ($LASTEXITCODE -ne 0) { throw "GUI build failed" }

python -m PyInstaller @common --console --name airport-apron-extractor-cli airport_apron_extractor.py
if ($LASTEXITCODE -ne 0) { throw "CLI build failed" }

Get-ChildItem dist\*.exe | Select-Object Name, @{n = "MB"; e = { [math]::Round($_.Length / 1MB, 1) } }
