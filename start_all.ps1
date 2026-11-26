# Startup order: start the database first, then the web app; the whole flow reuses the two scripts in this directory.
# One-click startup: MySQL + Web
# Usage: powershell -ExecutionPolicy Bypass -File .\start_all.ps1
# Stop: press Ctrl+C to stop the web app, then run .\stop_all.ps1 to stop MySQL

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot

& (Join-Path $root "start_mysql.ps1")
& (Join-Path $root "run_dev.ps1")
