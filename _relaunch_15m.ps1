$ts = Get-Date -Format 'yyyyMMdd_HHmmss'
$log = "C:\Dev\MERID\logs\server_console_$ts.log"
& C:\Dev\MERID\start_15m.ps1 *> $log
