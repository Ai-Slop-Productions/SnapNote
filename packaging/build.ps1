# Makes dist\SnapNote-Setup.exe. Needs: pip install pillow pyinstaller, and Inno Setup 6 (jrsoftware.org).
param([string]$Python = "python", [string]$Iscc = "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe")
$ErrorActionPreference = "Continue"  # (PyInstaller reports its progress as "errors"; the exit codes below decide)
$root = Split-Path $PSScriptRoot
& $Python -m PyInstaller --noconfirm --clean --log-level WARN --windowed --name SnapNote --icon "$root\icons\snapnote.ico" `
    --version-file "$PSScriptRoot\version.txt" --add-data "$root\icons;icons" --add-data "$root\config.json;." `
    --distpath "$root\dist" --workpath "$root\build" --specpath "$root\build" "$root\snapnote.py"
if ($LASTEXITCODE) { throw "PyInstaller failed" }
Copy-Item "$root\LICENSE" "$root\dist\SnapNote\LICENSE.txt"
& $Iscc /Qp "$PSScriptRoot\SnapNote.iss"
if ($LASTEXITCODE) { throw "Inno Setup failed" }
