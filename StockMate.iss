#ifndef AppVersion
#error Pass /DAppVersion from scripts/build_installer.py
#endif
[Setup]
AppId={{7CE78B6B-1067-47CA-A6DE-3CFBD59F4B49}
AppName=StockMate
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
DefaultDirName={commonpf64}\StockMate
DisableDirPage=yes
UsePreviousAppDir=no
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableProgramGroupPage=yes
CloseApplications=no
RestartApplications=no
OutputDir=dist
OutputBaseFilename=StockMate-Setup-{#AppVersion}
UninstallDisplayIcon={app}\StockMate.exe

[Files]
Source: "{#AppBinary}"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{commonprograms}\StockMate"; Filename: "{app}\StockMate.exe"
Name: "{commonprograms}\StockMate - 从旧库备份创建试用库"; Filename: "{app}\StockMate.exe"; Parameters: "--create-trial"

[Code]
function CreateFile(lpFileName: String; dwDesiredAccess, dwShareMode, lpSecurityAttributes,
  dwCreationDisposition, dwFlagsAndAttributes, hTemplateFile: LongWord): LongInt;
  external 'CreateFileW@kernel32.dll stdcall';
function CloseHandle(hObject: LongInt): Boolean;
  external 'CloseHandle@kernel32.dll stdcall';

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  FixedDir, PreviousDir, Key, ExePath: String;
  Handle: LongInt;
begin
  FixedDir := ExpandConstant('{commonpf64}\StockMate');
  Key := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{7CE78B6B-1067-47CA-A6DE-3CFBD59F4B49}_is1';
  if CompareText(RemoveBackslashUnlessRoot(ExpandFileName(WizardDirValue)), FixedDir) <> 0 then
    Result := 'StockMate requires its fixed Program Files directory.'
  else if RegKeyExists(HKCU, Key) or RegKeyExists(HKLM32, Key) then
    Result := 'Resolve the previous installation scope before upgrading.'
  else if RegQueryStringValue(HKLM64, Key, 'InstallLocation', PreviousDir) and
    (CompareText(RemoveBackslashUnlessRoot(PreviousDir), FixedDir) <> 0) then
    Result := 'Resolve the previous installation directory before upgrading.';
  ExePath := AddBackslash(FixedDir) + 'StockMate.exe';
  if (Result = '') and FileExists(ExePath) then begin
    Handle := CreateFile(ExePath, $40000000, 0, 0, 3, 0, 0);
    if Handle = -1 then
      Result := 'Close all StockMate windows and retry the installation.'
    else
      CloseHandle(Handle);
  end;
end;
