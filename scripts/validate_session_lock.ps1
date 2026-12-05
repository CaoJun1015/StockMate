param([Parameter(Mandatory)][int]$WindowProcess)
$ErrorActionPreference = 'Stop'
$holder = Get-Process -Id $WindowProcess
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = 'StockMate-lock-' + [guid]::NewGuid()
$result = Join-Path $env:TEMP "$name.json"
$python = (Get-Command python.exe).Source
$argsString = "-B `"$PSScriptRoot/verify_session_lock.py`" $($holder.SessionId) $($identity.User.Value) `"$result`""
$action = New-ScheduledTaskAction -Execute $python -Argument $argsString
# Run the probe in a batch logon when the packaged GUI owns an interactive session.
$logon = if ($holder.SessionId -eq 0) { 'Interactive' } else { 'S4U' }
$principal = New-ScheduledTaskPrincipal -UserId $identity.User.Value -LogonType $logon -RunLevel Highest
Register-ScheduledTask -TaskName $name -Action $action -Principal $principal | Out-Null
try {
    Start-ScheduledTask -TaskName $name
    $deadline = (Get-Date).AddSeconds(35)
    while (-not (Test-Path -LiteralPath $result) -and (Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 250
    }
    if (-not (Test-Path -LiteralPath $result)) {
        throw "跨会话探针没有返回结果，任务状态 $((Get-ScheduledTaskInfo -TaskName $name).LastTaskResult)。"
    }
    $report = Get-Content -LiteralPath $result -Raw | ConvertFrom-Json
    if (-not $report.blocked) { throw "跨会话锁失败：$($report.error)" }
    Write-Output "同一 SID 的独立会话 $($report.session) 检测到会话 $($holder.SessionId) 的实际试用实例。"
} finally {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
}
