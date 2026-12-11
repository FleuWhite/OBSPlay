#include "version.iss"

#ifdef OBSPlayTestBuild
#define AutostartValueName "OBSPlay Installer Test"
#else
#define AutostartValueName "OBSPlay"
#endif

[Setup]
#ifdef OBSPlayTestBuild
AppId={{868BEA3F-45A2-4F9C-A1C0-CEAE15437C8B}
OutputBaseFilename=OBSPlay-Setup-{#AppVersion}-Test
AppMutex=Local\OBSPlay_Installer_Test_Mutex,Global\OBSPlay_Installer_Test_Mutex
#else
AppId={{504A32A6-CB40-42CC-AC1B-D41670BE3DD7}
OutputBaseFilename=OBSPlay-Setup-{#AppVersion}
AppMutex=Local\OBSPlay_SingleInstance_Mutex,Global\OBSPlay_SingleInstance_Mutex
#endif
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL=https://github.com/FleuWhite/OBSPlay
AppSupportURL=https://github.com/FleuWhite/OBSPlay/issues
AppUpdatesURL=https://github.com/FleuWhite/OBSPlay/releases
DefaultDirName={localappdata}\Programs\OBSPlay
DefaultGroupName=OBSPlay
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
OutputDir=output
SetupIconFile=..\assets\obsplay.ico
LicenseFile=..\LICENSE
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=yes
UninstallDisplayIcon={app}\{#AppExeName}
VersionInfoVersion={#AppVersionQuad}
VersionInfoCompany={#AppPublisher}
VersionInfoDescription=OBSPlay installer
VersionInfoProductName={#AppName}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"; Flags: unchecked

[Files]
Source: "..\dist\OBSPlay\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; Runtime files are immutable; clearing these two targets prevents obsolete
; PyInstaller DLLs from surviving an upgrade and shadowing the new runtime.
Type: filesandordirs; Name: "{app}\_internal"
Type: files; Name: "{app}\OBSPlay.exe"

[Registry]
; Autostart is user-controlled inside OBSPlay. If the app is uninstalled,
; remove its Run value while preserving settings and OBS data.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "{#AutostartValueName}"; Flags: uninsdeletevalue

[Icons]
Name: "{group}\OBSPlay"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\OBSPlay"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Launch OBSPlay"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; Only remove OBSPlay's own runtime subdirectory and the install directory if
; empty — never recursively delete unrelated user files inside a custom {app}.
Type: filesandordirs; Name: "{app}\_internal"
Type: dirifempty; Name: "{app}"
