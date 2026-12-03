; Inno Setup 6 script for a classic Setup.exe (optional; install.ps1 does the same without Inno Setup).
; Build: run packaging\build.ps1 first, then:  ISCC.exe packaging\jarvis.iss
; Per-user install, no administrator rights. User data in %LOCALAPPDATA%\JARVIS is never removed.
#define AppVersion "1.0.0"

[Setup]
AppId={{6E3F0C52-8B7A-4C1E-9A55-4A2B7D0F1A10}
AppName=JARVIS
AppVersion={#AppVersion}
AppPublisher=PROJECT JARVIS
DefaultDirName={localappdata}\Programs\JARVIS
DefaultGroupName=JARVIS
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=JARVIS-Setup-{#AppVersion}
SetupIconFile=jarvis.ico
UninstallDisplayIcon={app}\JARVIS.exe
Compression=lzma2/ultra64
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Files]
Source: "..\dist\JARVIS\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{autoprograms}\JARVIS"; Filename: "{app}\JARVIS.exe"
Name: "{autodesktop}\JARVIS"; Filename: "{app}\JARVIS.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\JARVIS.exe"; Description: "Start JARVIS"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; "Start with Windows" shortcut created from Settings
Type: files; Name: "{userstartup}\JARVIS.lnk"
