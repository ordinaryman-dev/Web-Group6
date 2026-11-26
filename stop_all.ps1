# Local stop helper: the script finds processes by fixed port; confirm these ports really belong to this project before running it.
# One-click shutdown: Web + MySQL
# Usage: powershell -ExecutionPolicy Bypass -File .\stop_all.ps1

$mysqladmin = "C:\Users\a7268\mysql\mysql-8.0.29-winx64\bin\mysqladmin.exe"

# 1) Stop the web app (the process listening on 5000)
$web = Get-NetTCPConnection -LocalPort 5000 -State Listen -ErrorAction SilentlyContinue
if ($web) {
    $webPid = ($web | Select-Object -First 1).OwningProcess
    Stop-Process -Id $webPid -Force
    Write-Host "Web server stopped (PID $webPid)."
} else {
    Write-Host "Web server is not running."
}

# 2) Shut down MySQL gracefully
$mysql = Get-NetTCPConnection -LocalPort 3306 -State Listen -ErrorAction SilentlyContinue
if ($mysql) {
    if (Test-Path $mysqladmin) {
        & $mysqladmin -u root -p"RootLocal2026" -h 127.0.0.1 shutdown 2>$null
        Write-Host "MySQL stopped."
    } else {
        Write-Warning "mysqladmin not found; trying to terminate the process by port."
        $mysqlPid = ($mysql | Select-Object -First 1).OwningProcess
        Stop-Process -Id $mysqlPid -Force
        Write-Host "MySQL force-stopped (PID $mysqlPid)."
    }
} else {
    Write-Host "MySQL is not running."
}
