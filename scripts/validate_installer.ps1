param(
    [Parameter(Mandatory)][string]$SetupPath,
    [Parameter(Mandatory)][string]$CandidateExe,
    [string]$PreviousSetup
)
# Run inside a fresh, elevated Windows Sandbox with the artifact folder mapped read-only.
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if ($identity.Name.Split('\')[-1] -ne 'WDAGUtilityAccount' -or
    -not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw '此脚本仅允许在已提升权限的新 Windows Sandbox 内运行。'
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
New-Item -ItemType Directory -Path $backup | Out-Null
# Opaque canaries exercise installer byte preservation only. Never start the application on them.
$files = @((Join-Path $data 'diaohuo.db'), (Join-Path $backup 'install-test.db'))
foreach ($file in $files) { [IO.File]::WriteAllBytes($file, [Guid]::NewGuid().ToByteArray()) }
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
if ((New-Object -ComObject WScript.Shell).CreateShortcut($shortcut).TargetPath -ne $exe) { throw '快捷方式目标错误。' }
$trialShortcut = Join-Path ([Environment]::GetFolderPath('CommonPrograms')) 'StockMate - 从旧库备份创建试用库.lnk'
$trial = (New-Object -ComObject WScript.Shell).CreateShortcut($trialShortcut)
if ($trial.TargetPath -ne $exe -or $trial.Arguments -ne '--create-trial') { throw '试用快捷方式目标或参数错误。' }
$uninstall = (Get-ItemProperty -LiteralPath $registry).UninstallString.Trim('"')
if ((Invoke-Setup $uninstall) -ne 0 -or (Test-Path -LiteralPath $exe)) { throw '卸载失败。' }
Assert-Data
if ((Invoke-Setup $SetupPath) -ne 0) { throw '重装失败。' }
Assert-Data
'通过：固定目录、安装、覆盖、快捷方式、卸载及重装保留模拟数据。'
