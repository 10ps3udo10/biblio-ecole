; Installateur Windows de la bibliothèque (Inno Setup 6).
;
; Préparer les fichiers puis compiler, sur Windows :
;   python tools\build_windows_bundle.py
;   ISCC /DAppVersion=0.1.2 /DSourceDir=dist\windows\biblio-ecole /DOutputDir=dist tools\installateur.iss
;
; Installation pour l'utilisateur courant, sans droits d'administrateur, dans
; %LOCALAPPDATA%\Programs\Biblio-ecole. Une mise à jour arrête la bibliothèque,
; remplace « app » et « python », et ne touche jamais au dossier « donnees ».

#ifndef AppVersion
  #error "Passez la version : ISCC /DAppVersion=x.y.z"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\windows\biblio-ecole"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif

#define AppName "Bibliothèque de l'école"
#define Launcher "{app}\app\tools\windows_launcher.py"

[Setup]
; Ne jamais changer AppId : c'est lui qui fait reconnaître une mise à jour.
AppId={{6F1E3C2A-8B4D-4E7F-9A15-B1B110E7EC01}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=biblio-ecole
DefaultDirName={autopf}\Biblio-ecole
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir={#OutputDir}
OutputBaseFilename=Installer-Bibliotheque-{#AppVersion}
SetupIconFile={#SourceDir}\biblio.ico
UninstallDisplayIcon={app}\biblio.ico
UninstallDisplayName={#AppName}
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=no

[Languages]
Name: "french"; MessagesFile: "compiler:Languages\French.isl"

[Tasks]
Name: "autostart"; Description: "Ouvrir la bibliothèque automatiquement quand on allume l'ordinateur"; Flags: unchecked

[InstallDelete]
; Repartir d'un programme propre à chaque mise à jour. « donnees » n'est jamais touché.
Type: filesandordirs; Name: "{app}\app"
Type: filesandordirs; Name: "{app}\python"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{userdesktop}\{#AppName}"; Filename: "{app}\python\pythonw.exe"; Parameters: """{#Launcher}"" start"; WorkingDir: "{app}"; IconFilename: "{app}\biblio.ico"
Name: "{userprograms}\{#AppName}"; Filename: "{app}\python\pythonw.exe"; Parameters: """{#Launcher}"" start"; WorkingDir: "{app}"; IconFilename: "{app}\biblio.ico"
Name: "{userprograms}\Guide de la bibliothèque"; Filename: "{app}\LISEZ-MOI.html"
Name: "{userstartup}\{#AppName}"; Filename: "{app}\python\pythonw.exe"; Parameters: """{#Launcher}"" start --sans-navigateur"; WorkingDir: "{app}"; IconFilename: "{app}\biblio.ico"; Tasks: autostart

[Run]
Filename: "{app}\python\pythonw.exe"; Parameters: """{#Launcher}"" start"; WorkingDir: "{app}"; Description: "Ouvrir la bibliothèque maintenant"; Flags: postinstall nowait skipifsilent

[UninstallRun]
Filename: "{app}\python\pythonw.exe"; Parameters: """{#Launcher}"" stop"; WorkingDir: "{app}"; RunOnceId: "ArreterBibliotheque"; Flags: waituntilterminated runhidden

[UninstallDelete]
; Fichiers créés en cours d'utilisation (cache Python). « donnees » reste sur le disque.
Type: filesandordirs; Name: "{app}\app"
Type: filesandordirs; Name: "{app}\python"

[Code]
// Avant une mise à jour : arrêter la bibliothèque si elle est ouverte.
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Python, Launcher: String;
  ResultCode: Integer;
begin
  Result := '';
  Python := ExpandConstant('{app}\python\pythonw.exe');
  Launcher := ExpandConstant('{app}\app\tools\windows_launcher.py');
  if FileExists(Python) and FileExists(Launcher) then
  begin
    if not Exec(Python, '"' + Launcher + '" stop', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode) or (ResultCode <> 0) then
      Result := 'La bibliothèque est encore ouverte. Faites un clic droit sur son icône près de l''horloge, choisissez « Arrêter la bibliothèque », puis relancez l''installation.';
  end;
end;
