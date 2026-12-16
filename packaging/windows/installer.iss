#ifndef ProductVersion
#error Build this installer with windows/build.ps1
#endif
#ifndef PayloadDir
#error Missing verified payload
#endif

[Setup]
AppId={{DDAB645C-F9BB-4F3C-9AB0-0E45865AD8F4}
AppName=络枢 LuoShift
AppVersion={#ProductVersion}
AppPublisher=LuoShift
DefaultDirName={autopf}\Luoshu
DefaultGroupName=络枢
OutputDir=..\..\output\windows
OutputBaseFilename=LuoShift-{#ProductVersion}-win-x64-Setup
SetupIconFile=..\..\apps\windows\Assets\AppIcon.ico
UninstallDisplayIcon={app}\Main\Luoshu.exe
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.22000
PrivilegesRequired=admin
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
VersionInfoVersion=0.5.0.2
#ifdef SignedBuild
SignTool=luoshu
SignedUninstaller=yes
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "{#PayloadDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\..\apps\windows\README.md"; DestDir: "{app}"; DestName: "使用说明.md"; Flags: ignoreversion
Source: "licenses\YamlDotNet.txt"; DestDir: "{app}\licenses"; Flags: ignoreversion

[Icons]
Name: "{group}\络枢"; Filename: "{app}\Main\Luoshu.exe"
Name: "{group}\络枢恢复工具"; Filename: "{app}\Recovery\LuoshuRecovery.exe"; Parameters: "--recover"
Name: "{autodesktop}\络枢"; Filename: "{app}\Main\Luoshu.exe"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts"

[Run]
Filename: "{app}\Main\Luoshu.exe"; Description: "Open LuoShift"; Flags: postinstall nowait skipifsilent

[Code]
function RunRecovery(Mode: String): Boolean;
var
  Helper, ReportPath: String;
  ResultCode: Integer;
begin
  Helper := ExpandConstant('{app}\Recovery\LuoshuRecovery.exe');
  if not FileExists(Helper) then begin
    Result := False;
    exit;
  end;
  ReportPath := ExpandConstant('{tmp}\Luoshu-recovery.json');
  Result := Exec(Helper, Mode + ' --output "' + ReportPath + '"', '', SW_HIDE,
    ewWaitUntilTerminated, ResultCode);
  Result := Result and (ResultCode = 0);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\Recovery\LuoshuRecovery.exe')) then
    if not RunRecovery('--prepare-update') then
      Result := 'LuoShift could not verify network recovery. Finish the operation in LuoShift and retry. Recovery records have been preserved.';
end;

function InitializeUninstall: Boolean;
begin
  Result := RunRecovery('--prepare-uninstall');
  if not Result then
    MsgBox('Network recovery needs attention. Use LuoShift Recovery to finish it, then retry uninstall. The application and recovery records have been preserved.',
      mbError, MB_OK);
end;
