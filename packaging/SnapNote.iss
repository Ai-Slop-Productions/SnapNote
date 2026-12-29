; Makes SnapNote-Setup.exe (Inno Setup 6). First run build.ps1, which makes dist\SnapNote.
#define Version "1.0.0"

[Setup]
AppId={{8E0B7C61-52D4-4C0E-9B6E-3D0F5A6C71A2}
AppName=SnapNote
AppVersion={#Version}
AppPublisher=Simplify Software Productions
AppPublisherURL=https://github.com/Simplify-Software-Productions/SnapNote
DefaultDirName={localappdata}\Programs\SnapNote
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.22000
LicenseFile=..\LICENSE
SetupIconFile=..\icons\snapnote.ico
UninstallDisplayIcon={app}\SnapNote.exe
UninstallDisplayName=SnapNote
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
OutputDir=..\dist
OutputBaseFilename=SnapNote-Setup
VersionInfoVersion={#Version}
CloseApplications=no

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\SnapNote\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{userprograms}\SnapNote"; Filename: "{app}\SnapNote.exe"

[Run]
Filename: "{app}\SnapNote.exe"; Description: "Start SnapNote"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\SnapNote.exe"; Parameters: "--quit"; RunOnceId: "Quit"; Flags: runhidden

[UninstallDelete]
Type: files; Name: "{userstartup}\SnapNote.lnk"

[Code]
{ An update: close the SnapNote that is on, so its files can be replaced. }
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\SnapNote.exe')) then
    Exec(ExpandConstant('{app}\SnapNote.exe'), '--quit', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;
