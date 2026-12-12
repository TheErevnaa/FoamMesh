#define AppName "FoamMesh"
#define AppVersion "1.1.13"
#define AppPublisher "Erevnaa"
#define AppExeName "FoamMesh.exe"

; Plan 35 CR10. The Microsoft Visual C++ 2015-2022 x64 redistributable is
; bundled, never downloaded: the installer must work offline and install the
; exact file that was tested. Put Microsoft's vc_redist.x64.exe (from
; https://aka.ms/vs/17/release/vc_redist.x64.exe, on the build machine) at
; packaging\windows\redist\vc_redist.x64.exe before compiling. It is not
; committed (see redist\.gitignore); the compile stops here if it is missing.
#define VCRedistSource AddBackslash(SourcePath) + "redist\vc_redist.x64.exe"
#if !FileExists(VCRedistSource)
  #error packaging\windows\redist\vc_redist.x64.exe is missing. Place the Microsoft Visual C++ 2015-2022 x64 redistributable there before compiling (Plan 35 CR10); the installer bundles it, it never downloads it.
#endif

; WER LocalDumps (Plan 35 CR0 step 5). Machine-wide by design, which is why
; this installer runs elevated. The key names FoamMesh.exe only, so a source
; build (python.exe) is never affected.
#define LocalDumpsKey "SOFTWARE\Microsoft\Windows\Windows Error Reporting\LocalDumps\" + AppExeName

; FoamCAD hand-off. FoamCAD's "Publish to FoamMesh" finds FoamMesh.exe from
; Software\FoamMesh (value InstallDir), then from App Paths, and starts it as
;   FoamMesh.exe --import "<file>.foamcad"
; FoamMesh is also offered under "Open with" for a .foamcad. It does not take
; the file type: the default value of .foamcad is left alone, so a double
; click stays with FoamCAD, which owns the format.
; DP-6990: that also needs FoamMesh to keep out of .foamcad\OpenWithProgids. With
; a second ProgID there and no choice made by the user yet, Windows drops
; FoamCAD's default: no icon, no type name, a double click asks for a program,
; and FoamMesh becomes the default once it was used. FoamMesh is offered by its
; program name instead (.foamcad\OpenWithList and Classes\Applications).
; FoamCadProgId is the 1.1.13 ProgID; it is only named to be taken away.
#define InstallKey "SOFTWARE\FoamMesh"
#define AppPathsKey "SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\" + AppExeName
#define FoamCadExtension ".foamcad"
#define FoamCadProgId "FoamMesh.foamcad"
#define ApplicationKey "SOFTWARE\Classes\Applications\" + AppExeName

; DP-6970 (user, 2026-12-09). FoamMesh owns the double-click on a .foammesh:
; the default of .foammesh is FoamMesh's ProgID, whose open verb is
;   FoamMesh.exe "<file>.foammesh"
; A project file opens; a hand-off's mesh is loaded into the open case (or the
; start says how to). A window already running takes the file and the new
; process exits. FoamFlow is offered under "Open with" by its own installer,
; which adds its own ProgID under .foammesh\OpenWithProgids; nothing here
; writes a FoamFlow key.
#define FoamMeshExtension ".foammesh"
#define FoamMeshProgId "FoamMesh.foammesh"

[Setup]
AppId={{95AE446A-08C9-48DB-B4F1-9FF5B170920F}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\FoamMesh
DefaultGroupName=FoamMesh
OutputBaseFilename=FoamMesh-{#AppVersion}-Setup
SetupIconFile=..\..\src\resources\branding\foammesh.ico
UninstallDisplayIcon={app}\{#AppExeName}
LicenseFile=..\..\LICENSE
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; HKLM LocalDumps and the VC++ runtime both need an elevated install.
PrivilegesRequired=admin
; The "Open with" entry for .foamcad and the .foammesh file type: tell the
; shell the associations changed.
ChangesAssociations=yes
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

; Plan 41 GN25e. Automatic sizing needs no component here: the size-field tool
; is a 1 MB file inside the program folder (resources\sizefield) that the app
; copies into the user's own WSL distribution when asked ("Set up automatic
; sizing"). The installer imports no WSL distribution and downloads nothing.

[Files]
Source: "..\..\dist\FoamMesh\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#VCRedistSource}"; DestDir: "{tmp}"; Flags: deleteafterinstall; Check: VCRuntimeNeedsInstall

[Dirs]
; The folder the "FoamMesh logs" shortcut opens, for the installing user; the
; app creates it for any other user on first start. Kept on uninstall: it
; holds the user's logs, not the program.
Name: "{%USERPROFILE}\.FoamMesh\logs"; Flags: uninsneveruninstall

[Registry]
Root: HKLM64; Subkey: "{#LocalDumpsKey}"; Flags: uninsdeletekey
Root: HKLM64; Subkey: "{#LocalDumpsKey}"; ValueType: expandsz; ValueName: "DumpFolder"; ValueData: "%LOCALAPPDATA%\FoamMesh\CrashDumps"; Flags: uninsdeletekey
Root: HKLM64; Subkey: "{#LocalDumpsKey}"; ValueType: dword; ValueName: "DumpType"; ValueData: "1"; Flags: uninsdeletekey
Root: HKLM64; Subkey: "{#LocalDumpsKey}"; ValueType: dword; ValueName: "DumpCount"; ValueData: "5"; Flags: uninsdeletekey
; Where FoamMesh is installed, for FoamCAD.
Root: HKLM64; Subkey: "{#InstallKey}"; ValueType: string; ValueName: "InstallDir"; ValueData: "{app}"; Flags: uninsdeletevalue uninsdeletekeyifempty
Root: HKLM64; Subkey: "{#AppPathsKey}"; ValueType: string; ValueName: ""; ValueData: "{app}\{#AppExeName}"; Flags: uninsdeletekey
Root: HKLM64; Subkey: "{#AppPathsKey}"; ValueType: string; ValueName: "Path"; ValueData: "{app}"; Flags: uninsdeletekey
; "Open with" for a FoamCAD model (DP-6990, see the note above). Only FoamMesh's
; own key is written under .foamcad and only it is removed on uninstall; the
; keys above it go only when nothing else (FoamCAD's own registration) is left
; in them. The first two lines take away what 1.1.13 wrote.
Root: HKLM64; Subkey: "SOFTWARE\Classes\{#FoamCadExtension}\OpenWithProgids"; ValueType: none; ValueName: "{#FoamCadProgId}"; Flags: deletevalue dontcreatekey uninsdeletekeyifempty
Root: HKLM64; Subkey: "SOFTWARE\Classes\{#FoamCadProgId}"; ValueType: none; Flags: deletekey dontcreatekey
Root: HKLM64; Subkey: "SOFTWARE\Classes\{#FoamCadExtension}"; Flags: uninsdeletekeyifempty
Root: HKLM64; Subkey: "SOFTWARE\Classes\{#FoamCadExtension}\OpenWithList"; Flags: uninsdeletekeyifempty
Root: HKLM64; Subkey: "SOFTWARE\Classes\{#FoamCadExtension}\OpenWithList\{#AppExeName}"; Flags: uninsdeletekey
; The name "Open with" shows, the one type the program is offered for this way,
; and the command it runs.
Root: HKLM64; Subkey: "{#ApplicationKey}"; ValueType: string; ValueName: "FriendlyAppName"; ValueData: "{#AppName}"; Flags: uninsdeletekey
Root: HKLM64; Subkey: "{#ApplicationKey}\SupportedTypes"; ValueType: string; ValueName: "{#FoamCadExtension}"; ValueData: ""; Flags: uninsdeletekey
Root: HKLM64; Subkey: "{#ApplicationKey}\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExeName}"" --import ""%1"""; Flags: uninsdeletekey
; The .foammesh file type (DP-6970). FoamMesh's ProgID is the default, so a
; double click opens FoamMesh, and is in "Open with" too. Only FoamMesh's
; values are removed on uninstall; the .foammesh keys go only when nothing
; else (FoamFlow's "Open with" entry) is left in them.
Root: HKLM64; Subkey: "SOFTWARE\Classes\{#FoamMeshExtension}"; ValueType: string; ValueName: ""; ValueData: "{#FoamMeshProgId}"; Flags: uninsdeletevalue uninsdeletekeyifempty
Root: HKLM64; Subkey: "SOFTWARE\Classes\{#FoamMeshExtension}\OpenWithProgids"; ValueType: string; ValueName: "{#FoamMeshProgId}"; ValueData: ""; Flags: uninsdeletevalue uninsdeletekeyifempty
Root: HKLM64; Subkey: "SOFTWARE\Classes\{#FoamMeshProgId}"; ValueType: string; ValueName: ""; ValueData: "FoamMesh file"; Flags: uninsdeletekey
Root: HKLM64; Subkey: "SOFTWARE\Classes\{#FoamMeshProgId}\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\{#AppExeName},0"; Flags: uninsdeletekey
Root: HKLM64; Subkey: "SOFTWARE\Classes\{#FoamMeshProgId}\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExeName}"" ""%1"""; Flags: uninsdeletekey

[Icons]
Name: "{autoprograms}\FoamMesh"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"
; Plan 35 CR8/CR10: the fast render preset, software GL for Qt's widgets.
Name: "{autoprograms}\FoamMesh (safe mode)"; Filename: "{app}\{#AppExeName}"; Parameters: "--safe-mode"; WorkingDir: "{app}"; Comment: "Start FoamMesh with the safest graphics settings"
; shell:Profile resolves per user when the shortcut is opened, so the one
; all-users entry opens each user's own log folder.
Name: "{autoprograms}\FoamMesh logs"; Filename: "{win}\explorer.exe"; Parameters: """shell:Profile\.FoamMesh\logs"""; Comment: "Open the FoamMesh log folder (%USERPROFILE%\.FoamMesh\logs)"
Name: "{autodesktop}\FoamMesh"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon; WorkingDir: "{app}"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"

[Run]
; Runs before the optional launch below, so a first start has the runtime.
; /install /quiet /norestart: 0 = done, 1638 = a newer one is present,
; 3010 = done but a reboot is due; none of them should fail FoamMesh's setup.
Filename: "{tmp}\vc_redist.x64.exe"; Parameters: "/install /quiet /norestart"; StatusMsg: "Installing the Microsoft Visual C++ 2015-2022 runtime (x64)..."; Flags: waituntilterminated; Check: VCRuntimeNeedsInstall
Filename: "{app}\{#AppExeName}"; Description: "Launch FoamMesh"; Flags: nowait postinstall skipifsilent

[Code]
const
  VCRuntimeKey = 'SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64';
  { 14.40 (VS 2022 17.10) changed std::mutex; code built with it can crash on
    an older runtime, and PySide6 6.9 ships DLLs built with 14.44. }
  VCRuntimeMinMajor = 14;
  VCRuntimeMinMinor = 40;

function VCRuntimeNeedsInstall: Boolean;
var
  Installed, Major, Minor: Cardinal;
begin
  Result := True;
  if not RegQueryDWordValue(HKLM64, VCRuntimeKey, 'Installed', Installed) then
    Exit;
  if Installed <> 1 then
    Exit;
  if not RegQueryDWordValue(HKLM64, VCRuntimeKey, 'Major', Major) then
    Exit;
  if not RegQueryDWordValue(HKLM64, VCRuntimeKey, 'Minor', Minor) then
    Exit;
  if Major > VCRuntimeMinMajor then
    Result := False
  else if (Major = VCRuntimeMinMajor) and (Minor >= VCRuntimeMinMinor) then
    Result := False;
end;
