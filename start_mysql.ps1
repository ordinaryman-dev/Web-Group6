# Local database start helper: adjust the paths below to your own MySQL installation; the port is checked before starting.
# Start local MySQL 8 (no-install build, port 3306)
# Usage: right-click and choose "Run with PowerShell", or run .\start_mysql.ps1 in a terminal

$mysqld  = "C:\Users\a7268\mysql\mysql-8.0.29-winx64\bin\mysqld.exe"
$basedir = "C:/Users/a7268/mysql/mysql-8.0.29-winx64"
$datadir = "C:/Users/a7268/mysql/data"

$listening = Get-NetTCPConnection -LocalPort 3306 -State Listen -ErrorAction SilentlyContinue
if ($listening) {
    Write-Host "MySQL is already listening on 3306; no need to start it again."
    exit 0
}

if (-not (Test-Path $mysqld)) {
    Write-Error "mysqld not found: $mysqld"
    exit 1
}

Write-Host "Starting MySQL..."
Start-Process -FilePath $mysqld `
    -ArgumentList "--basedir=$basedir", "--datadir=$datadir", "--port=3306" `
    -WindowStyle Hidden

Start-Sleep -Seconds 3
if (Get-NetTCPConnection -LocalPort 3306 -State Listen -ErrorAction SilentlyContinue) {
    Write-Host "MySQL started: 127.0.0.1:3306"
} else {
    Write-Warning "Nothing is listening on 3306 after 3 seconds; check the .err log under $datadir."
}
