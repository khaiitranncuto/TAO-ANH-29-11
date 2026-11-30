[Setup]
AppId={{04877113-3A53-4D6E-B290-40C671B9D58C}
AppName=TOOL V1 RING
AppVersion=2026.11.29
SetupIconFile=assets\app.ico
DefaultDirName={localappdata}\Programs\TOOL V1 RING
DefaultGroupName=TOOL V1 RING
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=dist
OutputBaseFilename=TOOL-V1-RING-Setup
Compression=zip/1
SolidCompression=no
WizardStyle=modern
UninstallDisplayIcon={app}\TOOL-V1-RING.exe
CloseApplications=yes
SetupMutex=ToolV1RingSetup

[Files]
Source: "assets\app.ico"; DestDir: "{app}"; Flags: ignoreversion
Source: "dist\TOOL-V1-RING\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "build\MicrosoftEdgeWebview2Setup.exe"; DestDir: "{tmp}"; Flags: deleteafterinstall

[Icons]
Name: "{autodesktop}\TOOL V1 RING"; Filename: "{app}\TOOL-V1-RING.exe"; WorkingDir: "{app}"; IconFilename: "{app}\app.ico"; AppUserModelID: "Khai.ToolV1Ring.Desktop"
Name: "{group}\TOOL V1 RING"; Filename: "{app}\TOOL-V1-RING.exe"; WorkingDir: "{app}"; IconFilename: "{app}\app.ico"; AppUserModelID: "Khai.ToolV1Ring.Desktop"

[Run]
Filename: "{tmp}\MicrosoftEdgeWebview2Setup.exe"; Parameters: "/silent /install"; StatusMsg: "Preparing Microsoft WebView2..."; Check: NeedsWebView
Filename: "{app}\TOOL-V1-RING.exe"; Description: "Mo TOOL V1 RING"; Flags: nowait postinstall skipifsilent

[Code]
function NeedsWebView: Boolean;
var
  Version: String;
begin
  Result := not (
    RegQueryStringValue(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\{F1E7EFA5-0A96-4429-B275-005BB9C1E054}', 'pv', Version) or
    RegQueryStringValue(HKLM32, 'Software\Microsoft\EdgeUpdate\Clients\{F1E7EFA5-0A96-4429-B275-005BB9C1E054}', 'pv', Version) or
    RegQueryStringValue(HKLM64, 'Software\Microsoft\EdgeUpdate\Clients\{F1E7EFA5-0A96-4429-B275-005BB9C1E054}', 'pv', Version));
end;
