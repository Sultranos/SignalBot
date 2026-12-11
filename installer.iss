; Installateur de SignalBot V2 : compiler avec `ISCC installer.iss` après `python build.py`.
#define MyAppVersion "2.2.0"
; Sortie de build.py (dossier du projet), sinon dist\ à côté du dossier du projet.
#if DirExists("dist\SignalBotV2")
  #define BuildDir "dist\SignalBotV2"
#else
  #define BuildDir "..\dist\SignalBotV2"
#endif

[Setup]
AppId={{3F6D2C84-7B1E-4A59-9C0D-5E8A12B47F63}
AppName=SignalBot V2
AppVersion={#MyAppVersion}
; Dossier utilisateur : data\, logs\ et la session Telethon restent inscriptibles sans droits administrateur.
DefaultDirName={localappdata}\SignalBotV2
DefaultGroupName=SignalBot V2
PrivilegesRequired=lowest
OutputDir=..\dist\installer
OutputBaseFilename=SignalBotV2_Setup_{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\SignalBotV2.exe
; Mise à jour silencieuse (lancée par l'application) : SignalBotV2.exe et ses workers sont fermés pour être remplacés.
; Pas d'AppMutex : l'application s'arrête elle-même avant l'installation, et un mutex ferait échouer l'installation silencieuse.
CloseApplications=yes
RestartApplications=yes

[Languages]
Name: "french"; MessagesFile: "compiler:Languages\French.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Dirs]
; Données utilisateur : créées une fois, conservées à la mise à jour comme à la désinstallation.
Name: "{app}\data"; Flags: uninsneveruninstall
Name: "{app}\logs"; Flags: uninsneveruninstall

[Files]
; Jamais embarqués ni écrasés : data\, logs\, .env, bases SQLite et sessions Telegram.
Source: "{#BuildDir}\*"; DestDir: "{app}"; Excludes: "data\*,logs\*,.env,*.env,accounts.json,*.db,*.db-wal,*.db-shm,*.session*"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\SignalBot V2"; Filename: "{app}\SignalBotV2.exe"
Name: "{group}\{cm:UninstallProgram,SignalBot V2}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\SignalBot V2"; Filename: "{app}\SignalBotV2.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\SignalBotV2.exe"; Description: "{cm:LaunchProgram,SignalBot V2}"; Flags: nowait postinstall skipifsilent
; Installation silencieuse (mise à jour automatique) : relance du bot sauf si Windows l'a déjà redémarré.
Filename: "{app}\SignalBotV2.exe"; Flags: nowait; Check: WizardSilent and AppNotRunning

[Code]
function AppNotRunning: Boolean;
var
  ResultCode: Integer;
begin
  Result := True;
  if Exec(ExpandConstant('{cmd}'), '/C tasklist /FI "IMAGENAME eq SignalBotV2.exe" | find /I "SignalBotV2.exe"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    Result := ResultCode <> 0;
end;
