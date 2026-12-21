# Start local Phase 0 backend and frontend development servers (Windows PowerShell)
$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

$BackendPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $BackendPython)) {
    Write-Error "Virtual environment not found at .venv. Create it and install dependencies first."
}

Write-Output "Starting FastAPI backend on http://127.0.0.1:8000 ..."
$backend = Start-Process -FilePath $BackendPython -ArgumentList "-m", "uvicorn", "backend.api.main:app", "--reload", "--host", "127.0.0.1", "--port", "8000" -WorkingDirectory $RepoRoot -PassThru

Write-Output "Starting Next.js frontend on http://127.0.0.1:3000 ..."
$frontend = Start-Process -FilePath "npm.cmd" -ArgumentList "run", "dev" -WorkingDirectory (Join-Path $RepoRoot "apps\web") -PassThru

Write-Output "Backend PID: $($backend.Id) | Frontend PID: $($frontend.Id)"
Write-Output "Press Enter to stop both processes..."
Read-Host | Out-Null

Stop-Process -Id $backend.Id -ErrorAction SilentlyContinue
Stop-Process -Id $frontend.Id -ErrorAction SilentlyContinue
