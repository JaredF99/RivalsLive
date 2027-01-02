; Inno Setup 6 installer script for Rivals Live (Windows x64)
;
; Build automatically via:
;   python scripts/build_exe.py --installer
;   python scripts/build_exe.py --installer-only
;
; Or open directly in Inno Setup Compiler after building `dist/Rivals Live/`.

#ifndef AppVersion
  #define AppVersion "1.1.2"
#endif

#ifndef AppVersionQuad
  #define AppVersionQuad "1.1.2.0"
#endif

#ifndef RepoRoot
  #define RepoRoot ".."
#endif

#ifndef SourceDir
  #define SourceDir "..\dist\Rivals Live"
#endif

#ifndef OutputDir
  #define OutputDir "..\dist"
#endif

#ifndef OutputBaseFilename
  #define OutputBaseFilename "Rivals Live-Setup-win64"
#endif

#define AppName "Rivals Live"
#define AppPublisher "Jared Fleischer (JaredF99)"
#define AppURL "https://github.com/JaredF99/RivalsLive"
#define AppSupportURL "https://github.com/JaredF99/RivalsLive/issues"
#define AppUpdatesURL "https://github.com/JaredF99/RivalsLive/releases/latest"
#define AppExeName "Rivals Live.exe"

[Setup]
; Stable GUID so future installer versions upgrade cleanly in-place
AppId={{7D5B9E41-3C8A-4B26-9E12-6A8F4D2C1B90}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppSupportURL}
AppUpdatesURL={#AppUpdatesURL}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
LicenseFile={#RepoRoot}\LICENSE
SetupIconFile={#RepoRoot}\assets\app_icon.ico
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Per-user install by default (no UAC prompt), with option to install for all users
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
CloseApplicationsFilter=*.exe
RestartApplications=no
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBaseFilename}
VersionInfoVersion={#AppVersionQuad}
VersionInfoCompany={#AppPublisher}
VersionInfoDescription={#AppName} Windows Installer
VersionInfoProductName={#AppName}
VersionInfoProductVersion={#AppVersion}

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "startup"; Description: "Launch {#AppName} automatically when Windows starts"; GroupDescription: "Additional options:"; Flags: unchecked

[Files]
; Bundle the full PyInstaller --onedir build while excluding any local dev cache/config
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "cache,cache\*,config.json,*.new,*.tmp,*.log"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "{#AppName}"; ValueData: """{app}\{#AppExeName}"""; Flags: uninsdeletevalue; Tasks: startup

[Run]
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: files; Name: "{app}\.installed"
Type: filesandordirs; Name: "{app}\_internal\__pycache__"

[Code]
procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    // Marker tells Rivals Live to store config.json and cache/ in %LOCALAPPDATA%\Rivals Live
    SaveStringToFile(ExpandConstant('{app}\.installed'), 'installed=1' + #13#10, False);
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  UserDataDir: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    UserDataDir := ExpandConstant('{localappdata}\{#AppName}');
    if DirExists(UserDataDir) and (not UninstallSilent()) then
    begin
      if MsgBox(
        'Do you also want to remove your saved Rivals Live settings and cache?' + #13#10 + #13#10 +
        UserDataDir,
        mbConfirmation,
        MB_YESNO or MB_DEFBUTTON2
      ) = IDYES then
      begin
        DelTree(UserDataDir, True, True, True);
      end;
    end;
  end;
end;
