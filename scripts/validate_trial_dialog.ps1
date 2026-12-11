param([Parameter(Mandatory)][int]$ChildProcess,[Parameter(Mandatory)][string]$Source,[switch]$VerifySessionLock)
$ErrorActionPreference = 'Stop'
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    $expectedSchema = python -B -c 'from src.models.schema import SCHEMA_VERSION; print(SCHEMA_VERSION)'
    if ($LASTEXITCODE -or $expectedSchema -notmatch '^\d+$') { throw 'Could not read the expected database schema.' }
} finally {
    Pop-Location
}
Add-Type -AssemblyName UIAutomationClient
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class AppDialog {
    [DllImport("user32.dll", SetLastError=true)]
    public static extern bool PostMessage(IntPtr h, uint msg, IntPtr wp, IntPtr lp);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    public static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string cls, string title);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    public static extern IntPtr SendMessage(IntPtr hwnd, uint message, IntPtr wparam, string value);
}
'@
trap { Write-Output $_.ScriptStackTrace; break }
$root = [System.Windows.Automation.AutomationElement]::RootElement
$pidCondition = [System.Windows.Automation.PropertyCondition]::new(
    [System.Windows.Automation.AutomationElement]::ProcessIdProperty, $ChildProcess)
function Get-AppWindow([string]$Pattern) {
    $deadline = (Get-Date).AddSeconds(28)
    do {
        $windows = $root.FindAll([System.Windows.Automation.TreeScope]::Children, $pidCondition)
        foreach ($window in $windows) {
            if ($window.Current.Name -eq '启动失败') {
                $parts = @(Get-Controls $window) | ForEach-Object { $_.Current.Name }
                throw "Packaged startup failed: $($parts -join ' ')"
            }
            if ($window.Current.Name -like $Pattern) { return $window }
        }
        Start-Sleep -Milliseconds 200
    } while ((Get-Date) -lt $deadline)
    throw "Waiting for $Pattern timed out. Candidate window titles: $($windows.Current.Name -join ', ')"
}
function Get-Controls($Window) {
    $Window.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
}
function Click-Control($Element) {
    $Element.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
}
$picker = Get-AppWindow '*schema 4 SQLite*'
Write-Output "Packaged file picker: $($picker.Current.Name)"
$controls = @(Get-Controls $picker)
$edit = $controls | Where-Object { $_.Current.ControlType.ProgrammaticName -eq 'ControlType.Edit' -and
    ($_.Current.AutomationId -eq '1148' -or $_.Current.Name -match '文件名|File name') } | Select-Object -First 1
if (-not $edit) {
    $combo = $controls | Where-Object { $_.Current.AutomationId -eq '1148' } | Select-Object -First 1
    if ($combo) { $edit = @(Get-Controls $combo) | Where-Object { $_.Current.ControlType.ProgrammaticName -eq 'ControlType.Edit' } | Select-Object -First 1 }
}
if ($edit) { $edit.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue($Source) }
else {
    $item = $controls | Where-Object { $_.Current.Name -in @('diaohuo.db','diaohuo') -and $_.Current.ControlType.ProgrammaticName -eq 'ControlType.ListItem' } | Select-Object -First 1
    if ($item) {
        $item.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select()
    } else {
        $comboEx = [AppDialog]::FindWindowEx($picker.Current.NativeWindowHandle, 0, 'ComboBoxEx32', $null)
        $comboWindow = if ($comboEx -ne 0) { [AppDialog]::FindWindowEx($comboEx, 0, 'ComboBox', $null) }
        $filename = if ($comboWindow) { [AppDialog]::FindWindowEx($comboWindow, 0, 'Edit', $null) }
        if (-not $filename) { throw "Filename control missing in packaged picker" }
        [void][AppDialog]::SendMessage($filename, 0x000C, 0, $Source)
    }
}
$open = $controls | Where-Object { $_.Current.ControlType.ProgrammaticName -eq 'ControlType.Button' -and
    ($_.Current.AutomationId -eq '1' -or $_.Current.Name -match '^打开|^Open') } | Select-Object -First 1
if ($open) { Click-Control $open }
else { [void][AppDialog]::PostMessage($picker.Current.NativeWindowHandle, 0x111, 1, 0) }
$confirm = Get-AppWindow '创建独立试用库'
Write-Output "Packaged confirmation: $($confirm.Current.Name)"
$controls = @(Get-Controls $confirm)
$labels = ($controls | ForEach-Object { $_.Current.Name }) -join ' '
if (-not $labels.Contains($Source) -or -not $labels.Contains("schema $expectedSchema")) { throw "Unexpected confirmation: $labels" }
$yes = $controls | Where-Object { $_.Current.ControlType.ProgrammaticName -eq 'ControlType.Button' -and
    $_.Current.Name -match 'Yes|是' } | Select-Object -First 1
if (-not $yes) { throw "Missing confirmation control: $labels" }
Click-Control $yes
$trial = Get-AppWindow '*旧库副本试用*'
Write-Output "Packaged trial window: $($trial.Current.Name)"
if ($VerifySessionLock) {
    & "$PSScriptRoot/validate_session_lock.ps1" -WindowProcess $ChildProcess
}
$trial.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern).Close()
