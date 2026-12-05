param(
    [Parameter(Mandatory)][string]$SetupPath,
    [Parameter(Mandatory)][string]$CandidateExe,
    [string]$PreviousSetup,
    [string]$TrialBackup
)
# Run inside a fresh, elevated Windows Sandbox with the artifact folder mapped read-only.
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
$hosted = $env:GITHUB_ACTIONS -eq 'true' -and $env:RUNNER_ENVIRONMENT -eq 'github-hosted' -and
    $identity.Name.Split('\')[-1] -eq 'runneradmin'
if ((-not $hosted -and $identity.Name.Split('\')[-1] -ne 'WDAGUtilityAccount') -or
    -not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw '需要全新的管理员 Windows Sandbox 或一次性 GitHub 托管的 Windows 测试机。'
}
$installed = Join-Path $env:ProgramW6432 'StockMate'
$data = Join-Path $env:LOCALAPPDATA 'StockMate'
$registry = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{7CE78B6B-1067-47CA-A6DE-3CFBD59F4B49}_is1'
if ((Test-Path -LiteralPath $installed) -or (Test-Path -LiteralPath $data) -or (Test-Path -LiteralPath $registry)) {
    throw '检测到已有安装或数据，请重新打开干净的 Windows Sandbox。'
}
function Invoke-Setup([string]$Path, [string[]]$Extra = @()) {
    $params = @('/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/SP-') + $Extra
    (Start-Process -FilePath $Path -ArgumentList $params -PassThru -Wait -WindowStyle Hidden).ExitCode
}
$rejected = Join-Path $env:TEMP 'StockMate-disallowed'
if ((Invoke-Setup $SetupPath @("/DIR=""$rejected""")) -eq 0 -or (Test-Path -LiteralPath $rejected)) {
    throw '安装器接受了非标准目录。'
}
$first = if ($PreviousSetup) { $PreviousSetup } else { $SetupPath }
if ((Invoke-Setup $first) -ne 0) { throw '首次安装失败。' }
$backup = Join-Path $data 'backup'
$database = Join-Path $data 'diaohuo.db'
$trialShortcut = Join-Path ([Environment]::GetFolderPath('CommonPrograms')) 'StockMate - 从旧库备份创建试用库.lnk'
if ($TrialBackup) {
    $source = (Resolve-Path -LiteralPath $TrialBackup).Path
    $sourceHash = (Get-FileHash -LiteralPath $source).Hash
    $process = Start-Process -FilePath $trialShortcut -WorkingDirectory (Split-Path $source) -PassThru
    try {
        $deadline = (Get-Date).AddSeconds(60)
        do {
            $child = Get-CimInstance Win32_Process -Filter "ParentProcessId=$($process.Id) AND Name='StockMate.exe'"
            if ($child) { break }
            Start-Sleep -Milliseconds 200
        } while ((Get-Date) -lt $deadline -and -not $process.HasExited)
        if (-not $child) { throw '试用快捷方式未启动 StockMate 子进程。' }
        & "$PSScriptRoot/validate_trial_dialog.ps1" -ChildProcess $child.ProcessId -Source $source -VerifySessionLock
        if (-not $process.WaitForExit(15000) -or $process.ExitCode -ne 0) { throw '试用窗口退出异常。' }
    } finally {
        if (-not $process.HasExited) { $process.Kill($true) }
    }
    if ((Get-FileHash -LiteralPath $source).Hash -ne $sourceHash) { throw '原始模拟备份已改变。' }
    python -B "$PSScriptRoot/verify_trial_copy.py" $source $database
    if ($LASTEXITCODE -ne 0) { throw '试用数据核对失败。' }
    $backups = @(Get-ChildItem -LiteralPath $backup -Filter '*.db' -File)
    if (-not $backups.Count) { throw '未发现启动安全备份。' }
    $files = @($database) + $backups.FullName
} else {
    New-Item -ItemType Directory -Path $backup | Out-Null
    $files = @($database, (Join-Path $backup 'install-test.db'))
    foreach ($file in $files) { [IO.File]::WriteAllBytes($file, [Guid]::NewGuid().ToByteArray()) }
}
$before = @($files | Get-FileHash | Select-Object -ExpandProperty Hash)
function Assert-Data {
    $after = @($files | Get-FileHash | Select-Object -ExpandProperty Hash)
    if (($before -join ',') -ne ($after -join ',')) { throw '用户数据或备份发生变化。' }
}
if ((Invoke-Setup $SetupPath) -ne 0) { throw '覆盖安装失败。' }
Assert-Data
$exe = Join-Path $installed 'StockMate.exe'
if ((Get-FileHash -LiteralPath $exe).Hash -ne (Get-FileHash -LiteralPath $CandidateExe).Hash) { throw '程序哈希不同。' }
$shortcut = Join-Path ([Environment]::GetFolderPath('CommonPrograms')) 'StockMate.lnk'
function Assert-Shortcut([string]$Path, [string]$ExpectedArguments) {
    $file = Get-Item -LiteralPath $Path -ErrorAction Stop
    $shell = New-Object -ComObject Shell.Application
    $item = $shell.Namespace($file.DirectoryName).ParseName($file.Name)
    $link = $item.GetLink
    Write-Output "Shortcut $($file.Name) -> '$($link.Path)' '$($link.Arguments)'"
    if ($link.Path -ne $exe -or $link.Arguments -ne $ExpectedArguments) { throw '安装后的快捷方式目标或参数错误。' }
}
Assert-Shortcut $shortcut ''
Assert-Shortcut $trialShortcut '--create-trial'
$uninstall = (Get-ItemProperty -LiteralPath $registry).UninstallString.Trim('"')
if ((Invoke-Setup $uninstall) -ne 0 -or (Test-Path -LiteralPath $exe)) { throw '卸载失败。' }
Assert-Data
'卸载后数据和备份 SHA-256 核对通过。'
if ((Invoke-Setup $SetupPath) -ne 0) { throw '重装失败。' }
Assert-Data
'通过：固定目录、安装、覆盖、快捷方式、卸载及重装保留模拟数据。'
