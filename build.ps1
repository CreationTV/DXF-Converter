# Run from PowerShell on Windows x64 with Python 3.10.
$ErrorActionPreference = "Stop"
Push-Location -LiteralPath $PSScriptRoot
try {
    $python = ".\.venv\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $python)) {
        py -3.10 -m venv .venv
        if ($LASTEXITCODE) { throw "Could not create the virtual environment" }
    }
    & $python -m pip install --disable-pip-version-check --only-binary=:all: -r requirements-dev.txt
    if ($LASTEXITCODE) { throw "Dependency installation failed" }
    & $python -m pytest -q
    if ($LASTEXITCODE) { throw "Tests failed" }
    & $python -m PyInstaller --noconfirm --clean DXF-Converter.spec
    if ($LASTEXITCODE) { throw "Build failed" }
    Get-Item -LiteralPath ".\dist\DXF-Converter.exe" | Select-Object FullName, Length
} finally {
    Pop-Location
}
