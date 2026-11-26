# Local development entry point: sets the environment variables, locates the virtual environment, then starts Flask; the sample configuration here is not meant for production.
# Start the development server (MySQL version)
# Usage: run .\start_mysql.ps1 first, then .\run_dev.ps1
# Open http://127.0.0.1:5000

$env:SECRET_KEY  = "dev-secret-key-change-me"
$env:DATABASE_URL = "mysql+pymysql://hero_app:HeroApp2026@127.0.0.1:3306/hero?charset=utf8mb4"

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Error "Virtual environment not found: $python. Run python -m venv .venv and install the dependencies first."
    exit 1
}

Write-Host "Hotel Hero -> http://127.0.0.1:5000"
Set-Location $PSScriptRoot
& $python -m flask --app app run --host 127.0.0.1 --port 5000
