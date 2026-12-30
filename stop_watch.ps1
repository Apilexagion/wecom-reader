$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PidFiles = @(
    (Join-Path $ProjectRoot 'watch.pid'),
    (Join-Path $ProjectRoot 'watch-supervisor.pid'),
    (Join-Path $ProjectRoot 'watch-daemon.pid'),
    (Join-Path $ProjectRoot 'viewer-server.pid')
)
$StopFile = Join-Path $ProjectRoot 'watch.stop'

# stop flag: supervisor + daemons exit on their own within a few seconds
Set-Content -LiteralPath $StopFile -Value (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')

$currentProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $PID" -ErrorAction SilentlyContinue
$protectedProcessIds = @($PID, $currentProcess.ParentProcessId)
function Test-Target($p) {
    if ($p.ProcessId -in $protectedProcessIds -or -not $p.CommandLine) { return $false }
    $c = $p.CommandLine
    if ($c -match 'wecom_reader\.cli.+watch') { return $true }
    if ($c -match 'watch_wecom\.ps1') { return $true }
    if ($c -match 'wecom-reader.*supervisor\.py') { return $true }
    if ($c -match 'watch_daemon\.py') { return $true }
    if ($c -match 'wecom_reader\.archiver\.(live_daemon|viewer_server)') { return $true }
    return $false
}

# give the graceful shutdown a moment first
Start-Sleep -Seconds 3
$processes = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { Test-Target $_ }
foreach ($process in $processes) {
    Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
}

foreach ($f in $PidFiles) { Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue }
Write-Output ("watch stopped ({0} process(es) forced)" -f @($processes).Count)
