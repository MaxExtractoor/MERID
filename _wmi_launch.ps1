$ts = Get-Date -Format 'yyyyMMdd_HHmmss'
$log = "C:\Dev\MERID\logs\server_console_$ts.log"
$inner = "cd /d C:\Dev\MERID && powershell -NoProfile -ExecutionPolicy Bypass -File start_15m.ps1 > `"$log`" 2>&1"
$cmd = "cmd /c `"$inner`""
$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine = $cmd}
Write-Output "ReturnValue=$($r.ReturnValue) ProcessId=$($r.ProcessId)"
Write-Output "Log=$log"
