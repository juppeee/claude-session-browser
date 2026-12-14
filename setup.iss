; ==========================================================================
; Claude Session Browser - Inno Setup installer script
; ==========================================================================
; Builds a per-user installer (no admin needed) that installs the onedir
; build to %LOCALAPPDATA%\Programs\ClaudeSessionBrowser\.
;
; IMPORTANT: the installer NEVER touches %USERPROFILE%\.claude\ - that is
; where the user's settings and the JSONL session files live. Neither
; install nor uninstall may touch it.
;
; Silent install (for the auto-updater):
;   ClaudeSessionBrowser-Setup.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART
; ==========================================================================

#define MyAppName "Claude Session Browser"
#define MyAppVersion "1.8.2"
#define MyAppPublisher "juppeee"
#define MyAppURL "https://github.com/juppeee/claude-session-browser"
#define MyAppExeName "ClaudeSessionBrowser.exe"

[Setup]
; AppId is a stable GUID - it MUST stay the same across all versions, so
; Inno recognises upgrades instead of installing side by side.
AppId={{A2E1C4F8-9B3D-4E5A-8F2B-7C6D5A4E3F21}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
VersionInfoVersion={#MyAppVersion}
VersionInfoCompany={#MyAppPublisher}
VersionInfoProductName={#MyAppName}

; Per-user install (no admin prompt)
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog

; Default-Zielordner: %LOCALAPPDATA%\Programs\ClaudeSessionBrowser\
DefaultDirName={autopf}\ClaudeSessionBrowser
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
DisableWelcomePage=no
DisableReadyPage=no
DisableDirPage=no
DisableFinishedPage=no

; Uninstall entry in Windows' "Apps & features"
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\{#MyAppExeName}

; Ausgabe
OutputDir=dist
OutputBaseFilename=ClaudeSessionBrowser-Setup
SetupIconFile=claude_sessions.ico
Compression=lzma2
SolidCompression=yes
; Look: Windows 11 style that follows the system's light/dark mode, in
; Setup and Uninstall alike, with Clawd on the welcome/finish panel and in the
; page corner (images from tools/render_installer_images.py, several sizes so
; Inno picks a sharp one at any display scaling). Needs Inno Setup 6.6 for the
; style and 6.5.2 for PNG images; older compilers build the plain look, so a
; local build.bat with an older Inno still works.
#if VER >= EncodeVer(6,6,0)
WizardStyle=modern dynamic windows11
WizardImageFile=installer\wizard-164.png,installer\wizard-205.png,installer\wizard-246.png,installer\wizard-328.png
WizardSmallImageFile=installer\small-58.png,installer\small-72.png,installer\small-87.png,installer\small-116.png
; Same images in dark mode: the panel is dark anyway, the corner image is
; transparent around Clawd.
WizardImageFileDynamicDark=installer\wizard-164.png,installer\wizard-205.png,installer\wizard-246.png,installer\wizard-328.png
WizardSmallImageFileDynamicDark=installer\small-58.png,installer\small-72.png,installer\small-87.png,installer\small-116.png
#else
WizardStyle=modern
#endif

; No restart, no ready dialogs in silent mode
CloseApplications=force
RestartApplications=no
; Close ONLY the main app through the Restart Manager. Without this filter
; Inno also goes for csb_updater.exe - which is the one running the update.
; The installer then waited forever for the updater to exit.
CloseApplicationsFilter=ClaudeSessionBrowser.exe

; English only - on purpose. Two languages mean an extra selection dialog
; before installing; the project faces outward in English. The app itself
; still follows the Windows language.
[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "startupicon"; Description: "Start automatically when Windows starts"; GroupDescription: "System integration"; Flags: unchecked

[Files]
; The complete onedir output: the runner itself + all DLLs + _internal.
Source: "dist\ClaudeSessionBrowser\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "dist\ClaudeSessionBrowser\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
; Separate updater (like Chrome/VS Code). restartreplace: if an old updater
; is running from this folder, the file is locked - it is then replaced at
; the next restart instead of failing the install.
Source: "dist\csb_updater.exe"; DestDir: "{app}"; Flags: ignoreversion restartreplace
; Status line helper. The app copies it to ~/.claude/csb/ when the user turns
; on "Take usage from Claude Code"; this is the source of that copy.
Source: "dist\csb_statusline\*"; DestDir: "{app}\statusline"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
; Autostart entry - only if the user opts in in the wizard
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; \
    ValueType: string; ValueName: "ClaudeSessionBrowser"; \
    ValueData: """{app}\{#MyAppExeName}"""; \
    Flags: uninsdeletevalue; Tasks: startupicon

[Run]
; Start after installing - IMPORTANT: also after a silent install!
; The old update batch (v1.1.2/v1.1.3) had a bug in its relaunch. With the
; installer starting the app itself, the batch doesn't matter.
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; \
    Flags: nowait postinstall

[InstallDelete]
; 1.8.1 shipped the status line helper as a single file next to the app;
; since then it is a folder (statusline\).
Type: files; Name: "{app}\csb_statusline.exe"

[UninstallRun]
; End a running instance before files are deleted (prevents locks)
Filename: "{cmd}"; Parameters: "/c taskkill /F /IM {#MyAppExeName} /T"; \
    Flags: runhidden; RunOnceId: "KillRunner"

[UninstallDelete]
; Remove only {app} (Inno does that anyway). Deliberately NOT deleted:
;   - %USERPROFILE%\.claude\session_browser_settings.json  (settings)
;   - %USERPROFILE%\.claude\projects\                       (the user's sessions)
; Those stay with the user after uninstalling.
Type: filesandordirs; Name: "{app}\_internal"
; The desktop shortcut can also come from the app's settings rather than
; from the installer task, so remove it explicitly.
Type: files; Name: "{autodesktop}\{#MyAppName}.lnk"

[Code]
var
  InstallLog: String;

procedure Log(Msg: String);
var
  LogFile: String;
begin
  LogFile := ExpandConstant('{tmp}\csb_installer_debug.log');
  SaveStringToFile(LogFile, Msg + #13#10, True);
end;

function InitializeSetup(): Boolean;
var
  LockFile: String;
begin
  Result := True;
  InstallLog := ExpandConstant('{tmp}\csb_installer_debug.log');
  SaveStringToFile(InstallLog, '=== CSB Installer Start ===' + #13#10, False);

  if WizardSilent then
  begin
    Log('Silent-Mode erkannt');

    // NO taskkill through cmd any more: every such call flashed a console
    // window (SW_HIDE or not). The updater already ends the running app,
    // CloseApplications=force does the rest.
    Sleep(1000);

    // Delete the lock file
    LockFile := ExpandConstant('{localappdata}\ClaudeSessionBrowser.instance.lock');
    if FileExists(LockFile) then
    begin
      Log('Loesche Lock-File: ' + LockFile);
      DeleteFile(LockFile);
    end;

    Log('InitializeSetup fertig');
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    Log('PostInstall - App-Pfad: ' + ExpandConstant('{app}'));
    Log('PostInstall fertig');
  end;
end;

procedure DeinitializeSetup();
var
  AppPath: String;
  ResultCode: Integer;
begin
  Log('DeinitializeSetup - Finaler Start der App');

  // Safety start: in case [Run] didn't work
  if WizardSilent then
  begin
    AppPath := ExpandConstant('{app}\{#MyAppExeName}');
    Log('Starte App: ' + AppPath);
    if FileExists(AppPath) then
    begin
      Exec(AppPath, '', '', SW_SHOW, ewNoWait, ResultCode);
      Log('App gestartet, ResultCode: ' + IntToStr(ResultCode));
    end
    else
      Log('FEHLER: App nicht gefunden: ' + AppPath);
  end;

  Log('=== Installer Ende ===');
end;
