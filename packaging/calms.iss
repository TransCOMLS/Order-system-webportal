; Inno Setup script for CALMS.
;
;   iscc /DAppVersion=1.0.0 packaging\calms.iss   ->  Output\CALMS-Setup-1.0.0.exe
;
; It expects dist\calms.exe to exist already; build that first with
; pyinstaller --clean --noconfirm packaging\calms.spec
;
; What this installer is for: turning a computer into the machine the rest of
; the venue talks to. So it does the four things somebody would otherwise have
; to remember — keep the data somewhere writable that survives an upgrade,
; give the installation its own signing key, start on boot without anybody
; logging in, and open the port — and then tells them the one address other
; computers need.

#ifndef AppVersion
  #define AppVersion "0.0.0-dev"
#endif

#define AppName      "CALMS"
#define AppFullName  "Competition, Accommodation, Logistic Management System"
#define AppExe       "calms.exe"
#define TaskName     "CALMS Portal"

[Setup]
AppId={{8E4C1C2A-6A1F-4C6E-9E8B-3C2A7D5F10B4}
AppName={#AppName}
AppVerName={#AppName} {#AppVersion}
AppVersion={#AppVersion}
VersionInfoVersion=0.0.0
AppPublisher=TransCOM Language Service
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
OutputDir=..\Output
OutputBaseFilename={#AppName}-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; The setup file, the panel beside Welcome and Finished, and the mark in the
; corner of every other page. All four are drawn by packaging/make_icon.py,
; which keeps the installer looking like the thing it installs.
SetupIconFile=calms.ico
WizardImageFile=wizard-large.bmp,wizard-large-2x.bmp
WizardSmallImageFile=wizard-small.bmp,wizard-small-2x.bmp
; Modern style drops the welcome page, and this one has something to say:
; the person clicking Next is about to make this machine the one everything
; else at the venue depends on.
DisableWelcomePage=no
; The service runs as SYSTEM, writes under ProgramData and opens a firewall
; port. All three need an administrator, so ask once, at the start.
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName={#AppName} {#AppVersion}

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"

[Messages]
WelcomeLabel1=Welcome to [name] Setup
WelcomeLabel2=This will install [name/ver] on this computer.%n%nThis computer becomes the server. Everyone else at the venue reaches it over the network with a browser, and there is nothing to install on their machines.%n%nNothing needs to be installed here first either — no Python, no database. Keep this computer switched on and on the venue's network for the length of the event.
FinishedHeadingLabel=[name] is ready

[Tasks]
Name: "desktopicon"; Description: "Put a {#AppName} icon on the desktop"; GroupDescription: "Shortcuts:"

[Files]
Source: "..\dist\{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "README-TH.md"; DestDir: "{app}"; Flags: ignoreversion isreadme

; A browser address is an Internet Shortcut, not a program shortcut: [Icons]
; Filename wants a path on disk, so handing it a URL makes a .lnk Windows
; cannot follow. The .url carries the icon out of the executable.
[INI]
Filename: "{app}\Open {#AppName}.url"; Section: "InternetShortcut"; Key: "URL"; String: "{code:LocalUrl}"
Filename: "{app}\Open {#AppName}.url"; Section: "InternetShortcut"; Key: "IconFile"; String: "{app}\{#AppExe}"
Filename: "{app}\Open {#AppName}.url"; Section: "InternetShortcut"; Key: "IconIndex"; String: "0"

; Offered, not done: somebody installing at 2am for tomorrow does not want a
; browser window, and somebody installing to use it now does.
[Run]
Filename: "{app}\Open {#AppName}.url"; Description: "Open {#AppName} now"; Flags: postinstall shellexec nowait skipifsilent

[UninstallDelete]
Type: files; Name: "{app}\Open {#AppName}.url"
Type: files; Name: "{app}\backup.cmd"
Type: files; Name: "{app}\service.cmd"
Type: files; Name: "{app}\access.cmd"
Type: files; Name: "{app}\{#AppExe}.old"

[Icons]
Name: "{group}\Open {#AppName}"; Filename: "{app}\Open {#AppName}.url"; IconFilename: "{app}\{#AppExe}"; IconIndex: 0
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\Open {#AppName}.url"; IconFilename: "{app}\{#AppExe}"; IconIndex: 0; Tasks: desktopicon
Name: "{group}\Data folder"; Filename: "{code:GetDataDir}"
Name: "{group}\Start the service"; Filename: "{app}\service.cmd"; Parameters: "start"; IconFilename: "{app}\{#AppExe}"; IconIndex: 0
Name: "{group}\Stop the service"; Filename: "{app}\service.cmd"; Parameters: "stop"; IconFilename: "{app}\{#AppExe}"; IconIndex: 0
Name: "{group}\Who can reach this"; Filename: "{app}\access.cmd"; IconFilename: "{app}\{#AppExe}"; IconIndex: 0
Name: "{group}\Back up the data now"; Filename: "{app}\backup.cmd"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"

[UninstallRun]
; Leave the machine as it was found: no task, no firewall hole.
Filename: "schtasks.exe"; Parameters: "/End /TN ""{#TaskName}"""; Flags: runhidden; RunOnceId: "StopTask"
; Ending the task leaves the second process a onefile build runs, and that
; one holds calms.exe open, so the uninstaller could not remove it either.
Filename: "{sys}\taskkill.exe"; Parameters: "/F /T /IM ""{#AppExe}"""; Flags: runhidden; RunOnceId: "KillProcess"
Filename: "schtasks.exe"; Parameters: "/Delete /TN ""{#TaskName}"" /F"; Flags: runhidden; RunOnceId: "DropTask"
Filename: "schtasks.exe"; Parameters: "/Delete /TN ""{#TaskName} Backup"" /F"; Flags: runhidden; RunOnceId: "DropBackupTask"
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#AppName}"""; Flags: runhidden; RunOnceId: "DropRule"

[Code]
var
  DataPage: TInputDirWizardPage;
  ReachPage: TInputOptionWizardPage;
  PortLabel: TNewStaticText;
  PortEdit: TNewEdit;
  AdminPage: TInputQueryWizardPage;
  HostPage: TInputQueryWizardPage;
  DoneAddress: String;
  { IsUpgrade asks whether the database is there, which stops being a question
    about upgrading the moment --setup creates it. Both of those are read after
    that point, so they are answered once, while the answer is still true. }
  WasUpgrade: Boolean;
  SettingsLoaded: Boolean;

function GetDataDir(Param: String): String;
begin
  Result := DataPage.Values[0];
end;

{ Reach: 0 = this computer only, 1 = this network, 2 = also from outside }
function Reach: Integer;
begin
  if ReachPage.Values[2] then Result := 2
  else if ReachPage.Values[1] then Result := 1
  else Result := 0;
end;

function BindAddress: String;
begin
  if Reach = 0 then Result := '127.0.0.1' else Result := '0.0.0.0';
end;

function AccessMode: String;
begin
  if Reach = 0 then Result := 'local'
  else if Reach = 1 then Result := 'network'
  else Result := 'internet';
end;

{ Read one KEY=VALUE back out of calms.env. A commented-out line is not a
  setting, so an exact match on the start of the line is the whole test. }
function ReadSetting(Key, Default: String): String;
var
  Lines: TArrayOfString;
  Line: String;
  I: Integer;
begin
  Result := Default;
  if not LoadStringsFromFile(DataPage.Values[0] + '\calms.env', Lines) then
    Exit;
  for I := 0 to GetArrayLength(Lines) - 1 do
  begin
    Line := Trim(Lines[I]);
    if Copy(Line, 1, Length(Key) + 1) = Key + '=' then
    begin
      Result := Trim(Copy(Line, Length(Key) + 2, Length(Line)));
      Exit;
    end;
  end;
end;

{ Said on the last page, where it is the difference between somebody typing
  the name and finding nothing, and knowing why. }
function PublicNote: String;
begin
  Result := '';
  if (Reach = 2) and (HostPage.Values[0] <> '') then
    Result := 'https://' + HostPage.Values[0] + ' does not answer yet. This' + #13#10 +
              'installer does not build the Cloudflare Tunnel: install' + #13#10 +
              'cloudflared here and point it at this computer first.' + #13#10 + #13#10;
end;

function LocalUrl(Param: String): String;
begin
  Result := 'http://localhost:' + PortEdit.Text + '/';
end;

{ The address other computers on this network type. Asking Windows for the
  machine's own name is steadier than guessing which of several adapters
  carries the venue's network. }
function NetworkUrl: String;
var
  Name: String;
begin
  Name := GetComputerNameString;
  if Name = '' then Name := 'this-computer';
  Result := 'http://' + Lowercase(Name) + ':' + PortEdit.Text + '/';
end;

procedure InitializeWizard;
begin
  DataPage := CreateInputDirPage(wpSelectDir,
    'Where the championship data is kept',
    'This is separate from the program, on purpose.',
    'Entries, results, payments and uploaded files are written here. It stays' + #13#10 +
    'behind when you uninstall or upgrade, and it is the folder to back up.',
    False, '');
  DataPage.Add('');
  DataPage.Values[0] := ExpandConstant('{commonappdata}\CALMS');

  ReachPage := CreateInputOptionPage(DataPage.ID,
    'Who can reach this system?',
    'You can change this later, from the Start menu or by installing over this.',
    'This computer becomes the server. Choose who is allowed to talk to it.',
    True, False);
  ReachPage.Add('This computer only — for trying it out. Nobody else can connect.');
  ReachPage.Add('Computers on this network — everyone at the venue. A firewall rule is added.');
  ReachPage.Add('Also from outside, over the internet — you install Cloudflare Tunnel yourself afterwards. This installer does not.');
  ReachPage.SelectedValueIndex := 1;

  { The port belongs with this question rather than on a page of its own. It
    is the other half of how other computers reach this one, and a page that
    asks a single number is a page people click past without reading it. }
  ReachPage.CheckListBox.Height := ReachPage.CheckListBox.Height - ScaleY(52);
  PortLabel := TNewStaticText.Create(WizardForm);
  PortLabel.Parent := ReachPage.Surface;
  PortLabel.Left := 0;
  PortLabel.Top := ReachPage.CheckListBox.Top + ReachPage.CheckListBox.Height + ScaleY(14);
  PortLabel.Caption := 'Port — leave this alone unless something else here already uses it:';
  PortEdit := TNewEdit.Create(WizardForm);
  PortEdit.Parent := ReachPage.Surface;
  PortEdit.Left := 0;
  PortEdit.Top := PortLabel.Top + PortLabel.Height + ScaleY(5);
  PortEdit.Width := ScaleX(84);
  PortEdit.Text := '5000';

  HostPage := CreateInputQueryPage(ReachPage.ID,
    'Name this system',
    'The address people will type from outside the venue, once a tunnel exists.',
    'This is written down so links in email point at the right place. It does' + #13#10 +
    'not make the name work: nothing answers to it until you install' + #13#10 +
    'cloudflared on this computer and point it here. Until then, everyone' + #13#10 +
    'uses the network address instead.' + #13#10 + #13#10 +
    'The certificate comes from Cloudflare and every browser already trusts' + #13#10 +
    'it. You do not need a self-signed certificate, and should not use one.');
  HostPage.Add('Hostname:', False);
  HostPage.Values[0] := '';

  AdminPage := CreateInputQueryPage(HostPage.ID,
    'Create the administrator',
    'This is the only account that exists at first.',
    'Everyone else is added from inside the system. Write the password down' + #13#10 +
    'now: nothing here can read it back to you afterwards.');
  AdminPage.Add('Email address:', False);
  AdminPage.Add('Password:', True);
  AdminPage.Add('Confirm password:', True);
  AdminPage.Values[0] := 'admin@' + Lowercase(GetComputerNameString) + '.local';
end;

{ An upgrade is not a guess: this data folder already has a database in it. }
function IsUpgrade: Boolean;
begin
  Result := FileExists(DataPage.Values[0] + '\portal.db');
end;

{ An upgrade already has the answers in calms.env. Read them back, so the
  access page opens on the current setting rather than the default, and so the
  firewall rule below is written for the port the system is really listening
  on. Guessing 5000 there would open a port nothing answers on and leave the
  real one shut. }
procedure LoadCurrentSettings;
var
  Url: String;
begin
  if SettingsLoaded then Exit;
  SettingsLoaded := True;
  PortEdit.Text := ReadSetting('PORTAL_PORT', '5000');
  Url := ReadSetting('PORTAL_BASE_URL', '');
  if ReadSetting('PORTAL_HOST', '127.0.0.1') = '127.0.0.1' then
    ReachPage.SelectedValueIndex := 0
  else if Url <> '' then
    ReachPage.SelectedValueIndex := 2
  else
    ReachPage.SelectedValueIndex := 1;
  { The box asks for a name, not a URL, so show it the way it was asked for. }
  if Pos('://', Url) > 0 then
    HostPage.Values[0] := Copy(Url, Pos('://', Url) + 3, Length(Url))
  else
    HostPage.Values[0] := Url;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  if IsUpgrade then
  begin
    { Who can reach it is the one answer people do change between events, so
      it is still asked — opened on the current setting, and applied below.
      The rest is not: the port and the hostname are in calms.env, which an
      upgrade leaves alone, and the administrator already exists, so asking
      for a password and then ignoring it is worse than not asking. }
    { The hostname follows the same rule as a first install rather than
      being skipped outright: letting somebody choose "also from outside"
      and then never asking what it is called leaves the choice half made. }
    Result := (PageID = AdminPage.ID)
              or ((PageID = HostPage.ID) and (Reach <> 2));
    Exit;
  end;
  { Only ask for a hostname if they asked to be reachable from outside. }
  Result := (PageID = HostPage.ID) and (Reach <> 2);
end;

{ Windows will not let an installer overwrite calms.exe while anything is
  running it, so the old one has to be out of the way before a file is copied.

  Ending the scheduled task is not enough. A PyInstaller onefile build
  unpacks itself and then re-runs the *same* path as a second process, so
  calms.exe is open twice over; ending the task takes the first and leaves
  the second holding the file. That is the "DeleteFile failed; code 5" an
  upgrade used to stop on. Kill the tree by name, then prove it worked by
  deleting the file rather than assuming.

  If something still has it — a console somebody started it in, an antivirus
  mid-scan — fall back on the one move Windows does allow: a running image
  can be renamed even when it cannot be deleted. The new build then has
  somewhere to land, and the leftover is swept up afterwards. }
function FreeTheExecutable: Boolean;
var
  Exe, Old: String;
  Code, Tries: Integer;
begin
  Result := True;
  Exe := ExpandConstant('{app}\{#AppExe}');
  if not FileExists(Exe) then Exit;
  Exec('schtasks.exe', '/End /TN "{#TaskName}"', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM "{#AppExe}"', '',
       SW_HIDE, ewWaitUntilTerminated, Code);
  for Tries := 1 to 12 do
  begin
    if DeleteFile(Exe) then Exit;
    Sleep(500);
  end;
  Old := Exe + '.old';
  DeleteFile(Old);
  Result := RenameFile(Exe, Old);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  WasUpgrade := IsUpgrade;
  if not FreeTheExecutable then
    Result := '{#AppName} is still running, and Windows will not replace a' + #13#10 +
              'program while it runs.' + #13#10 + #13#10 +
              'Open the Start menu, run "Stop the service", then start this' + #13#10 +
              'installer again. If that does not help, restart the computer.';
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Port: Integer;
begin
  Result := True;
  if (CurPageID = DataPage.ID) and IsUpgrade then
    LoadCurrentSettings
  else if CurPageID = ReachPage.ID then
  begin
    Port := StrToIntDef(PortEdit.Text, -1);
    if (Port < 1) or (Port > 65535) then
    begin
      MsgBox('A port is a number between 1 and 65535.', mbError, MB_OK);
      Result := False;
    end;
  end
  else if CurPageID = AdminPage.ID then
  begin
    if Pos('@', AdminPage.Values[0]) = 0 then
    begin
      MsgBox('That does not look like an email address. It is the name this' + #13#10 +
             'administrator signs in with.', mbError, MB_OK);
      Result := False;
    end
    else if Length(AdminPage.Values[1]) < 8 then
    begin
      MsgBox('Give the administrator a password of at least 8 characters.', mbError, MB_OK);
      Result := False;
    end
    else if AdminPage.Values[1] <> AdminPage.Values[2] then
    begin
      MsgBox('The two passwords are not the same.', mbError, MB_OK);
      Result := False;
    end;
  end;
end;

{ True if it wrote the file. False means one was already there and was left
  alone, so whatever was chosen in the wizard still has to be applied to it. }
function WriteSettingsFile: Boolean;
var
  Lines: TArrayOfString;
  Count: Integer;
begin
  { An upgrade must not blow away a mail password somebody typed in here. }
  Result := False;
  if FileExists(DataPage.Values[0] + '\calms.env') then
    Exit;
  SetArrayLength(Lines, 12);
  Count := 0;
  Lines[Count] := '# CALMS settings. One KEY=VALUE per line, # starts a comment.'; Count := Count + 1;
  Lines[Count] := '# Written by the installer; edit it and restart the service to change a setting.'; Count := Count + 1;
  Lines[Count] := '# Anything set in the real environment wins over this file.'; Count := Count + 1;
  Lines[Count] := ''; Count := Count + 1;
  Lines[Count] := 'PORTAL_HOST=' + BindAddress; Count := Count + 1;
  Lines[Count] := 'PORTAL_PORT=' + PortEdit.Text; Count := Count + 1;
  if (Reach = 2) and (HostPage.Values[0] <> '') then
  begin
    Lines[Count] := 'PORTAL_BASE_URL=https://' + HostPage.Values[0]; Count := Count + 1;
  end
  else
  begin
    Lines[Count] := '# PORTAL_BASE_URL=https://calms.example.org'; Count := Count + 1;
  end;
  Lines[Count] := ''; Count := Count + 1;
  Lines[Count] := '# Mail. Until a host is set, notifications stay inside the system.'; Count := Count + 1;
  Lines[Count] := '# PORTAL_SMTP_HOST='; Count := Count + 1;
  Lines[Count] := '# PORTAL_SMTP_USER='; Count := Count + 1;
  Lines[Count] := '# PORTAL_SMTP_PASSWORD='; Count := Count + 1;
  SetArrayLength(Lines, Count);
  SaveStringsToFile(DataPage.Values[0] + '\calms.env', Lines, False);
  Result := True;
end;

{ Run from the Start menu by a person, and at 03:00 by the scheduler. The
  argument is what tells the two apart: a nightly run that stopped on `pause`
  would sit there as SYSTEM until the machine was rebooted, having backed up
  once and never again. }
procedure WriteBackupScript;
var
  Lines: TArrayOfString;
  Data: String;
  Count: Integer;
begin
  Data := DataPage.Values[0];
  SetArrayLength(Lines, 32);
  Count := 0;
  Lines[Count] := '@echo off'; Count := Count + 1;
  Lines[Count] := 'rem Copy the database somewhere dated. SQLite in WAL mode is safe to'; Count := Count + 1;
  Lines[Count] := 'rem copy while the service runs, as long as the -wal file goes too.'; Count := Count + 1;
  Lines[Count] := 'set STAMP=%DATE:/=-%_%TIME::=-%'; Count := Count + 1;
  Lines[Count] := 'set "STAMP=%STAMP: =0%"'; Count := Count + 1;
  Lines[Count] := 'set "STAMP=%STAMP:.=-%"'; Count := Count + 1;
  { A folder per run. The old script worked out a timestamp and then never
    used it, copying over the same three files every time: running the backup
    twice destroyed the first one, which is the opposite of a backup. }
  Lines[Count] := 'md "' + Data + '\backups\%STAMP%" 2>nul'; Count := Count + 1;
  Lines[Count] := 'copy /Y "' + Data + '\portal.db*" "' + Data + '\backups\%STAMP%\" >nul'; Count := Count + 1;
  Lines[Count] := 'echo Backed up to ' + Data + '\backups\%STAMP%'; Count := Count + 1;
  { Nightly for a season is a lot of copies of a growing database. }
  Lines[Count] := 'rem Keep the most recent 30 and no more.'; Count := Count + 1;
  Lines[Count] := 'for /f "skip=30 delims=" %%d in (''dir /b /ad /o-d "' + Data + '\backups" 2^>nul'') do rd /s /q "' + Data + '\backups\%%d"'; Count := Count + 1;
  Lines[Count] := 'if /I not "%1"=="quiet" pause'; Count := Count + 1;
  SetArrayLength(Lines, Count);
  SaveStringsToFile(ExpandConstant('{app}') + '\backup.cmd', Lines, False);
end;

procedure WriteServiceScript;
var
  Lines: TArrayOfString;
begin
  SetArrayLength(Lines, 13);
  Lines[0] := '@echo off';
  Lines[1] := 'rem Starting and stopping a task that runs as SYSTEM needs an';
  Lines[2] := 'rem administrator, which a Start menu shortcut does not come with.';
  Lines[3] := 'rem Ask for one rather than failing where nobody can see it.';
  Lines[4] := 'net session >nul 2>&1';
  Lines[5] := 'if %errorlevel% neq 0 (';
  Lines[6] := '  powershell -NoProfile -Command "Start-Process -Verb RunAs -FilePath ''%~f0'' -ArgumentList ''%1''"';
  Lines[7] := '  exit /b';
  Lines[8] := ')';
  Lines[9] := 'if /I "%1"=="start" schtasks /Run /TN "{#TaskName}"';
  Lines[10] := 'if /I "%1"=="stop" schtasks /End /TN "{#TaskName}"';
  { Same reason as FreeTheExecutable: ending the task leaves the second copy
    a onefile build runs, so "Stop the service" would not actually stop it. }
  Lines[11] := 'if /I "%1"=="stop" taskkill /F /T /IM "{#AppExe}" >nul 2>&1';
  Lines[12] := 'timeout /t 3 /nobreak >nul';
  SaveStringsToFile(ExpandConstant('{app}') + '\service.cmd', Lines, False);
end;

{ Switching between the three answers means a line in the settings file, a
  firewall rule and a restart. Three chores done by hand at a venue is three
  chances to do two of them, so it is one menu. The port is read back out of
  the settings file rather than baked in here, because somebody may have
  changed it since. }
procedure WriteAccessScript;
var
  Lines: TArrayOfString;
  Exe, Data: String;
  Count: Integer;
begin
  Exe := ExpandConstant('{app}\{#AppExe}');
  Data := DataPage.Values[0];
  { Sized generously and trimmed to what was written, so adding a line here
    is not also an arithmetic exercise. }
  SetArrayLength(Lines, 64);
  Count := 0;
  Lines[Count] := '@echo off'; Count := Count + 1;
  Lines[Count] := 'title {#AppName} - who can reach this'; Count := Count + 1;
  Lines[Count] := 'net session >nul 2>&1'; Count := Count + 1;
  Lines[Count] := 'if %errorlevel% neq 0 ('; Count := Count + 1;
  Lines[Count] := '  powershell -NoProfile -Command "Start-Process -Verb RunAs -FilePath ''%~f0''"'; Count := Count + 1;
  Lines[Count] := '  exit /b'; Count := Count + 1;
  Lines[Count] := ')'; Count := Count + 1;
  { Cleared rather than assumed: an unrecognised answer must leave the system
    alone, and it would not if MODE already held something. }
  Lines[Count] := 'set "MODE="'; Count := Count + 1;
  Lines[Count] := 'set "PUBLIC="'; Count := Count + 1;
  Lines[Count] := 'set "PORT=5000"'; Count := Count + 1;
  Lines[Count] := 'for /f "tokens=2 delims==" %%a in (''findstr /b "PORTAL_PORT=" "' + Data + '\calms.env"'') do set "PORT=%%a"'; Count := Count + 1;
  Lines[Count] := 'echo.'; Count := Count + 1;
  Lines[Count] := '"' + Exe + '" --home "' + Data + '" --access | findstr /b "Reachable"'; Count := Count + 1;
  Lines[Count] := 'echo.'; Count := Count + 1;
  Lines[Count] := 'echo    Who should be able to reach {#AppName}?'; Count := Count + 1;
  Lines[Count] := 'echo.'; Count := Count + 1;
  Lines[Count] := 'echo      1  This computer only'; Count := Count + 1;
  Lines[Count] := 'echo      2  Computers on this network'; Count := Count + 1;
  Lines[Count] := 'echo      3  Also from outside, over the internet'; Count := Count + 1;
  Lines[Count] := 'echo.'; Count := Count + 1;
  Lines[Count] := 'set /p choice=   Choose 1, 2 or 3 (anything else leaves it alone): '; Count := Count + 1;
  Lines[Count] := 'if "%choice%"=="1" set "MODE=local"'; Count := Count + 1;
  Lines[Count] := 'if "%choice%"=="2" set "MODE=network"'; Count := Count + 1;
  Lines[Count] := 'if "%choice%"=="3" set "MODE=internet"'; Count := Count + 1;
  Lines[Count] := 'if not defined MODE exit /b'; Count := Count + 1;
  { Choosing the third answer without being asked what the system is called
    leaves the choice half made, so ask here too. Blank keeps what is set. }
  Lines[Count] := 'if not "%MODE%"=="internet" goto apply'; Count := Count + 1;
  Lines[Count] := 'echo.'; Count := Count + 1;
  Lines[Count] := 'echo    The address people outside the venue will type, once the'; Count := Count + 1;
  Lines[Count] := 'echo    Cloudflare Tunnel is set up. Blank leaves it as it is.'; Count := Count + 1;
  Lines[Count] := 'echo.'; Count := Count + 1;
  Lines[Count] := 'set /p PUBLIC=   Hostname: '; Count := Count + 1;
  Lines[Count] := 'if defined PUBLIC "' + Exe + '" --home "' + Data + '" --base-url "%PUBLIC%"'; Count := Count + 1;
  Lines[Count] := ':apply'; Count := Count + 1;
  Lines[Count] := '"' + Exe + '" --home "' + Data + '" --access %MODE%'; Count := Count + 1;
  Lines[Count] := 'netsh advfirewall firewall delete rule name="{#AppName}" >nul 2>&1'; Count := Count + 1;
  Lines[Count] := 'if not "%MODE%"=="local" netsh advfirewall firewall add rule name="{#AppName}" dir=in action=allow protocol=TCP localport=%PORT% profile=private,domain >nul'; Count := Count + 1;
  Lines[Count] := 'schtasks /End /TN "{#TaskName}" >nul 2>&1'; Count := Count + 1;
  Lines[Count] := 'timeout /t 2 /nobreak >nul'; Count := Count + 1;
  Lines[Count] := 'schtasks /Run /TN "{#TaskName}" >nul'; Count := Count + 1;
  Lines[Count] := 'echo.'; Count := Count + 1;
  Lines[Count] := 'echo    Done. The firewall has been set and the service restarted.'; Count := Count + 1;
  Lines[Count] := 'pause'; Count := Count + 1;
  SetArrayLength(Lines, Count);
  SaveStringsToFile(ExpandConstant('{app}') + '\access.cmd', Lines, False);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Code: Integer;
  Exe, Data, Port, Command: String;
  Fresh: Boolean;
begin
  if CurStep <> ssPostInstall then Exit;

  Exe := ExpandConstant('{app}\{#AppExe}');
  Data := DataPage.Values[0];
  Port := PortEdit.Text;

  WizardForm.StatusLabel.Caption := 'Preparing the data folder...';
  ForceDirectories(Data);
  Fresh := WriteSettingsFile;
  WriteBackupScript;
  WriteServiceScript;
  WriteAccessScript;
  { If the old build had to be renamed rather than deleted, it is free now. }
  DeleteFile(Exe + '.old');

  { WriteSettingsFile leaves an existing calms.env alone so a mail password
    survives, which means the access answer cannot be applied by rewriting the
    file. --access changes that one line and nothing else, and it is the same
    command the Start menu shortcut runs. This covers an upgrade, and also a
    first install into a folder a previous attempt had already left a settings
    file in — where the answer would otherwise be quietly dropped. }
  if not Fresh then
  begin
    Exec(Exe, '--home "' + Data + '" --access ' + AccessMode, '',
         SW_HIDE, ewWaitUntilTerminated, Code);
    if (Reach = 2) and (HostPage.Values[0] <> '') then
      Exec(Exe, '--home "' + Data + '" --base-url "' + HostPage.Values[0] + '"', '',
           SW_HIDE, ewWaitUntilTerminated, Code);
  end;

  { Prepare the database and create the administrator. --setup, never --empty:
    --empty wipes and then serves, so an upgrade would take the championship
    with it and this step would never return. The password reaches the program
    as an environment variable belonging to this one short-lived process, so it
    is never written to the registry or left in a file. }
  WizardForm.StatusLabel.Caption := 'Preparing the database and the administrator...';
  Command := '/C set "PORTAL_ADMIN_EMAIL=' + AdminPage.Values[0] + '" && ' +
             'set "PORTAL_ADMIN_PASSWORD=' + AdminPage.Values[1] + '" && ' +
             '"' + Exe + '" --home "' + Data + '" --setup';
  if not Exec(ExpandConstant('{cmd}'), Command, '', SW_HIDE, ewWaitUntilTerminated, Code) then
    MsgBox('Could not prepare the database. You can run' + #13#10 +
           Exe + ' --setup' + #13#10 + 'from a command prompt afterwards.', mbError, MB_OK);

  { Start on boot, as SYSTEM, with nobody logged in. A scheduled task does this
    without a third-party service wrapper, which keeps the installer to one
    file and one thing to trust. }
  WizardForm.StatusLabel.Caption := 'Registering the service so it starts on boot...';
  Command := '/Create /TN "{#TaskName}" /TR "\"' + Exe + '\" --home \"' + Data +
             '\"" /SC ONSTART /RU SYSTEM /RL HIGHEST /F';
  Exec('schtasks.exe', Command, '', SW_HIDE, ewWaitUntilTerminated, Code);
  Exec('schtasks.exe', '/Run /TN "{#TaskName}"', '', SW_HIDE, ewWaitUntilTerminated, Code);

  { A backup nobody remembers to take is not a backup. 03:00 because the
    venue is asleep and the database is quiet. }
  WizardForm.StatusLabel.Caption := 'Scheduling the nightly backup for 03:00...';
  Command := '/Create /TN "{#TaskName} Backup" /TR "\"' + ExpandConstant('{app}\backup.cmd') +
             '\" quiet" /SC DAILY /ST 03:00 /RU SYSTEM /RL HIGHEST /F';
  Exec('schtasks.exe', Command, '', SW_HIDE, ewWaitUntilTerminated, Code);

  { A server that falls asleep takes the whole venue with it. Only when it is
    actually serving others — somebody trying it out on their laptop should
    keep their battery. The monitor is left alone; it is the machine that
    matters. }
  if Reach >= 1 then
  begin
    WizardForm.StatusLabel.Caption := 'Stopping this computer from going to sleep...';
    Exec('powercfg.exe', '/change standby-timeout-ac 0', '', SW_HIDE, ewWaitUntilTerminated, Code);
    Exec('powercfg.exe', '/change hibernate-timeout-ac 0', '', SW_HIDE, ewWaitUntilTerminated, Code);
    Exec('powercfg.exe', '/change disk-timeout-ac 0', '', SW_HIDE, ewWaitUntilTerminated, Code);
  end;

  WizardForm.StatusLabel.Caption := 'Setting the firewall rule...';
  { netsh adds a second rule rather than replacing one, so clear it first —
    on every install, because an upgrade may have just narrowed the answer and
    a rule left open would make that change a lie. }
  Exec('netsh.exe', 'advfirewall firewall delete rule name="{#AppName}"', '',
       SW_HIDE, ewWaitUntilTerminated, Code);
  if Reach >= 1 then
  begin
    Command := 'advfirewall firewall add rule name="{#AppName}" dir=in action=allow' +
               ' protocol=TCP localport=' + Port + ' profile=private,domain';
    Exec('netsh.exe', Command, '', SW_HIDE, ewWaitUntilTerminated, Code);
  end;

  { Always the address that answers today. The public name is said separately,
    with what is still missing, rather than printed here as though it worked. }
  if Reach = 0 then
    DoneAddress := LocalUrl('')
  else
    DoneAddress := NetworkUrl;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if CurPageID = wpFinished then
  begin
    if WasUpgrade then
    begin
      WizardForm.FinishedLabel.Caption :=
        '{#AppName} has been updated.' + #13#10 + #13#10 +
        'Your championship data, your settings and your administrator account' + #13#10 +
        'were left exactly as they were, and the service is running again.' + #13#10 + #13#10 +
        'Other computers at the venue open:' + #13#10 +
        '    ' + DoneAddress + #13#10 + #13#10 + PublicNote +
        'To change who can reach it without running this again, use' + #13#10 +
        '"Who can reach this" in the Start menu. Settings are in' + #13#10 +
        '    ' + DataPage.Values[0] + '\calms.env';
      Exit;
    end;
    WizardForm.FinishedLabel.Caption :=
      '{#AppName} is running.' + #13#10 + #13#10 +
      'Other computers at the venue open:' + #13#10 +
      '    ' + DoneAddress + #13#10 + #13#10 +
      'On this computer you can also use ' + LocalUrl('') + #13#10 + #13#10 + PublicNote +
      'Sign in as ' + AdminPage.Values[0] + '. The data is in' + #13#10 +
      '    ' + DataPage.Values[0] + #13#10 + #13#10 +
      'To change who can reach it later, use "Who can reach this"' + #13#10 +
      'in the Start menu.';
  end;
end;
