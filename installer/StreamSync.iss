; StreamSync's Windows installer (Inno Setup 6).
;
; Per user, so it never asks for admin: StreamSync goes into
; %LOCALAPPDATA%\Programs\StreamSync, which is also the one place the
; in-app updater will replace (updater.installed_exe_path). That is why
; the folder cannot be changed here - an install anywhere else could not
; update itself.
;
; Built by .github/workflows/build-windows.yml from PyInstaller's
; dist\StreamSync folder:
;   iscc /DAppVersion=2.0.0 /DOutputBase=StreamSync-2.0.0-windows-x64-abc1234-setup installer\StreamSync.iss
;
; Updates run this same installer silently (updater.SETUP_ARGS):
; /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /relaunch=1. It closes a
; running StreamSync first and, given /relaunch=1, starts StreamSync again
; when it is done. Settings and logs live in the user's home folder,
; outside {app}, so an update or an uninstall leaves them alone.
;
; An update that fails must leave the version that was there working.
; Inno Setup's own rollback cannot do that: it deletes the files it added
; but brings back none it replaced or deleted. So nothing of the installed
; version is touched while the new one is copied in:
; - each build's libraries are in a folder of their own name (Contents,
;   from build_exe.ps1), so they land beside the installed ones;
; - the new exe is copied last, as StreamSync.new.exe;
; - once everything is installed, that exe replaces StreamSync.exe in one
;   step (SwitchOver), and only then do the old libraries go.
; Stopped at any point before that step - a full disk, a locked file, the
; power - StreamSync.exe and its libraries are still the old version's.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\StreamSync"
#endif
#ifndef OutputBase
  #define OutputBase "StreamSync-setup"
#endif

; The build's library folder: _internal-<version>-<time>, or plain
; _internal in a build older than those names.
#define ContentsFind FindFirst(AddBackslash(SourceDir) + "_internal*", faDirectory)
#if !ContentsFind
  #error There is no _internal folder in SourceDir. Run build_exe.ps1 first.
#endif
#define Contents FindGetFileName(ContentsFind)
#expr FindClose(ContentsFind)

[Setup]
; Never change the AppId: Windows knows an installed StreamSync by it, and
; a new one would install a second copy beside the first.
AppId={{DD7E9DD2-921F-4429-9816-2D38D54DF06B}
AppName=StreamSync
AppVersion={#AppVersion}
AppVerName=StreamSync {#AppVersion}
AppPublisher=StreamSync
AppPublisherURL=https://github.com/gBear97/StreamSync
AppSupportURL=https://github.com/gBear97/StreamSync/issues
AppUpdatesURL=https://github.com/gBear97/StreamSync/releases
VersionInfoVersion={#AppVersion}
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\StreamSync
DisableDirPage=yes
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename={#OutputBase}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; an update must replace files the running app has open: close it first
CloseApplications=force
RestartApplications=no
UninstallDisplayName=StreamSync
UninstallDisplayIcon={app}\StreamSync.exe

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; Excludes: "\StreamSync.exe"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#SourceDir}\StreamSync.exe"; DestDir: "{app}"; DestName: "StreamSync.new.exe"; Flags: ignoreversion

[Icons]
; An update makes only the ones that are missing: a rollback deletes every
; shortcut its install made, those that were already there included.
Name: "{autoprograms}\StreamSync"; Filename: "{app}\StreamSync.exe"; Check: Wanted('{autoprograms}\StreamSync.lnk')
Name: "{autodesktop}\StreamSync"; Filename: "{app}\StreamSync.exe"; Tasks: desktopicon; Check: Wanted('{autodesktop}\StreamSync.lnk')

[Run]
; an install by hand offers to start it on the last page
Filename: "{app}\StreamSync.exe"; Description: "{cm:LaunchProgram,StreamSync}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; put there by SwitchOver, which the uninstaller's own list knows nothing of
Type: files; Name: "{app}\StreamSync.exe"
Type: filesandordirs; Name: "{app}\_internal*"

[Code]
const
  MOVEFILE_REPLACE_EXISTING = 1;
  MOVEFILE_WRITE_THROUGH = 8;
  NotSwitchedExitCode = 20;    { Setup's own codes stop at 8 }

var
  Problem: String;             { why the installed version was kept }
  HadExe: Boolean;             { an update, not a first install }
  HadContents: Boolean;        { this very build was installed already }

function MoveFileEx(OldName, NewName: String; Flags: Cardinal): Boolean;
  external 'MoveFileExW@kernel32.dll stdcall';

function Wanted(Shortcut: String): Boolean;
begin
  Result := not HadExe or not FileExists(ExpandConstant(Shortcut));
end;

{ The app reads this line in the log (updater.SETUP_READY) before it closes:
  from here on DeinitializeSetup runs however this ends. Before it, Setup
  can still be stopped without a word, by an antivirus or a full disk. }
function InitializeSetup: Boolean;
begin
  Log('This installer opens StreamSync again');
  Result := True;
end;

function InAppUpdate: Boolean;
begin
  Result := WizardSilent and (ExpandConstant('{param:relaunch|0}') = '1');
end;

{ CloseApplications looks for whoever has the files in [Files] open, and
  StreamSync.exe is no longer one of them. }
procedure RegisterExtraCloseApplicationsResources;
begin
  RegisterExtraCloseApplicationsResource(False, ExpandConstant('{app}\StreamSync.exe'));
end;

#if Contents != "_internal"
{ Does the new version start on this PC? Returns why not. It answers in a
  file (streamsync.py --starts), and is not simply waited for: one that has
  lost its Python sits on an error box until somebody clicks it. }
function Starts(NewExe: String): String;
var
  Answer: String;
  Said: AnsiString;
  Code, I: Integer;
begin
  Answer := ExpandConstant('{tmp}\starts.txt');
  if not Exec(NewExe, '--starts "' + Answer + '"', ExpandConstant('{app}'), SW_HIDE, ewNoWait, Code) then
  begin
    Result := 'the new version could not be run: ' + SysErrorMessage(Code);
    Exit;
  end;
  { 90 seconds; it answers within 60 itself, however slow the PC is }
  for I := 1 to 450 do
  begin
    if LoadStringFromFile(Answer, Said) then
    begin
      if Said = '0' then
        Result := ''
      else
        Result := 'the new version does not start on this PC';
      Exit;
    end;
    Sleep(200);
  end;
  { or its own file could not be deleted }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM StreamSync.new.exe', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Result := 'the new version did not start on this PC in 90 seconds';
end;
#endif

{ The new exe takes StreamSync.exe's name, in one step. Returns why not. }
function SwitchOver: String;
var
  Exe, NewExe: String;
  I: Integer;
begin
  Exe := ExpandConstant('{app}\StreamSync.exe');
  NewExe := ExpandConstant('{app}\StreamSync.new.exe');
#if Contents != "_internal"
  { An update nobody is watching first has to show that it starts on this
    PC: an antivirus that took one of its files is found out here, with
    the old version still in place. An install by hand is not held up. }
  if InAppUpdate and HadExe then
  begin
    Result := Starts(NewExe);
    if Result <> '' then
      Exit;
  end;
#endif
  { ten seconds of tries: a virus scanner can hold a new file for a moment }
  for I := 1 to 40 do
  begin
    if MoveFileEx(NewExe, Exe, MOVEFILE_REPLACE_EXISTING or MOVEFILE_WRITE_THROUGH) then
    begin
      Result := '';            { not what an earlier try left there }
      Exit;
    end;
    Result := 'StreamSync.exe could not be replaced: ' + SysErrorMessage(DLLGetLastError);
    Sleep(250);
  end;
end;

{ The libraries of every version but this one. }
procedure ClearOldContents;
var
  Found: TFindRec;
begin
  if not FindFirst(ExpandConstant('{app}\_internal*'), Found) then
    Exit;
  try
    repeat
      if (Found.Attributes and FILE_ATTRIBUTE_DIRECTORY <> 0) and
         (CompareText(Found.Name, '{#Contents}') <> 0) then
        if not DelTree(ExpandConstant('{app}\') + Found.Name, True, True, True) then
          Log('Left for the next update to clear: ' + Found.Name);
    until not FindNext(Found);
  finally
    FindClose(Found);
  end;
end;

{ The new exe, still under its own name. It may have been running a moment
  ago, and a file cannot be deleted while it runs. }
function RemoveNewExe: Boolean;
var
  I: Integer;
begin
  for I := 1 to 15 do
  begin
    Result := DeleteFile(ExpandConstant('{app}\StreamSync.new.exe'));
    if Result then
      Exit;
    Sleep(200);
  end;
end;

{ ssPostInstall is past the last step that can roll back, so nothing can
  take the new libraries away again once StreamSync.exe needs them. }
procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
  begin
    HadExe := FileExists(ExpandConstant('{app}\StreamSync.exe'));
    HadContents := DirExists(ExpandConstant('{app}\{#Contents}'));
  end
  else if CurStep = ssPostInstall then
  begin
    Problem := SwitchOver;
    if Problem = '' then
      ClearOldContents
    else
    begin
      Log('The installed version was kept: ' + Problem);
      { it was still there, so StreamSync.exe is not the new one, and does
        not need the new libraries }
      if RemoveNewExe and not HadContents then
        DelTree(ExpandConstant('{app}\{#Contents}'), True, True, True);
      if not WizardSilent then
        MsgBox('StreamSync {#AppVersion} was not installed. If you had another version, it is unchanged.' + #13#10#13#10 +
               Problem, mbError, MB_OK);
    end;
  end;
end;

function GetCustomSetupExitCode: Integer;
begin
  if Problem = '' then
    Result := 0
  else
    Result := NotSwitchedExitCode;
end;

{ Every way out of an in-app update comes through here, failed ones
  included, and StreamSync closed itself for it. So whichever version is
  in place now is started: the new one, or the old one back again. }
procedure DeinitializeSetup;
var
  Folder: String;
  Code: Integer;
begin
  if not InAppUpdate then
    Exit;
  try
    Folder := ExpandConstant('{app}');
  except
    // stopped before the folder was settled, and there is only one it can be
    Folder := ExpandConstant('{localappdata}\Programs\StreamSync');
  end;
  if not Exec(Folder + '\StreamSync.exe', '', Folder, SW_SHOWNORMAL, ewNoWait, Code) then
    Log('StreamSync could not be started again: ' + SysErrorMessage(Code));
end;
