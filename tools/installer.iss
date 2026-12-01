#ifndef BundleDir
  #error Define BundleDir with build_desktop_release.ps1
#endif
#ifndef AppVersion
  #error Define AppVersion with build_desktop_release.ps1
#endif
[Setup]
AppName=Literature-Screen
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
AppId=Literature-Screen
DefaultDirName={localappdata}\Programs\Literature-Screen
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
OutputBaseFilename=Literature-Screen-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
CloseApplications=yes
RestartApplications=yes
SetupIconFile={#BundleDir}\_internal\literature_screen\resources\app-icon.ico
UninstallDisplayIcon={app}\Literature-Screen.exe

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\Literature-Screen"; Filename: "{app}\Literature-Screen.exe"
Name: "{autodesktop}\Literature-Screen"; Filename: "{app}\Literature-Screen.exe"

[Run]
Filename: "{app}\Literature-Screen.exe"; Description: "启动 Literature-Screen"; Flags: nowait postinstall skipifsilent; Check: not IsInAppUpdate
Filename: "{app}\Literature-Screen.exe"; WorkingDir: "{app}"; Flags: nowait runasoriginaluser; Check: IsInAppUpdate

[Code]
function OpenProcess(DesiredAccess: Cardinal; InheritHandle: Boolean; ProcessId: Cardinal): THandle;
  external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(Handle: THandle; Milliseconds: Cardinal): Cardinal;
  external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(Handle: THandle): Boolean;
  external 'CloseHandle@kernel32.dll stdcall';

function IsInAppUpdate: Boolean;
begin
  Result := StrToIntDef(ExpandConstant('{param:LSUPDATEPID|0}'), 0) > 0;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  OldProcess: THandle;
begin
  Result := '';
  if not IsInAppUpdate then
    Exit;
  OldProcess := OpenProcess($00100000, False, StrToIntDef(ExpandConstant('{param:LSUPDATEPID|0}'), 0));
  if OldProcess = 0 then
    Exit;
  try
    if WaitForSingleObject(OldProcess, 30000) <> 0 then
      Result := 'Please close Literature-Screen and run the installer again.';
  finally
    CloseHandle(OldProcess);
  end;
end;
