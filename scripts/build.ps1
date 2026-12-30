$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$python = Get-Command python -ErrorAction Stop
$pyInstaller = Get-Command pyinstaller -ErrorAction Stop

Push-Location $repoRoot
try {
    $previousPythonPath = $env:PYTHONPATH
    $env:PYTHONPATH = Join-Path $repoRoot 'src'
    & $python.Source -m unittest discover -s tests -v
    if ($LASTEXITCODE -ne 0) {
        throw "Tests failed with exit code $LASTEXITCODE"
    }

    & $pyInstaller.Source `
        --noconfirm `
        --clean `
        --onefile `
        --windowed `
        --name CodexThreadRepair `
        --paths (Join-Path $repoRoot 'src') `
        (Join-Path $repoRoot 'run_gui.py')
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }

    $exePath = Join-Path $repoRoot 'dist\CodexThreadRepair.exe'
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $exePath).Hash.ToLowerInvariant()
    "$hash *CodexThreadRepair.exe" | Set-Content -LiteralPath (Join-Path $repoRoot 'dist\SHA256SUMS.txt') -Encoding ASCII
    Write-Host "Built: $exePath"
    Write-Host "SHA256: $hash"
}
finally {
    $env:PYTHONPATH = $previousPythonPath
    Pop-Location
}
