; WhatsApp Recall — Inno Setup script
; Build via: installer\build.ps1 (passes /DAppVersion from pyproject.toml)

#define AppName "WhatsApp Recall"
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define AppPublisher "WhatsApp Recall"
#define AppExeName "whatsapp-recall.exe"

[Setup]
AppId={{B7E2A4C1-3F8D-4A2B-9E6C-5D1F8A3B7C9E}
AppName={#AppName}
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL=https://github.com/dsherizen/whatsapp-recall-release
DefaultDirName={localappdata}\Programs\{#AppName}
DefaultGroupName={#AppName}
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=output
OutputBaseFilename=WhatsAppRecall-Setup
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName}
CloseApplications=yes
; The app is 64-bit (Qt for Windows has no 32-bit build).
ArchitecturesAllowed=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
; Shown only for what's missing; ticked by default, also in silent installs
; (an IT rollout can untick them: /MERGETASKS="!appledevices").
; Claude is set aside for now (ADR 0016): build with /DWithClaude to offer
; it again.
Name: appledevices; Description: "Apple Devices: backs up your iPhone to this PC (free, from Microsoft)"; GroupDescription: "Also install what {#AppName} needs:"; Check: NeedsBackupApp
#ifdef WithClaude
Name: claude;       Description: "Claude: where you ask about your messages"; GroupDescription: "Also install what {#AppName} needs:"; Check: NeedsClaude
#endif
Name: desktopicon;  Description: "Create a &desktop shortcut"; GroupDescription: "Additional icons:"
Name: startup;      Description: "Start {#AppName} automatically when Windows starts"; GroupDescription: "Auto-start:"

[InstallDelete]
; PyInstaller's runtime folder is replaced wholesale on every install/upgrade:
; Inno only ever adds/overwrites, so files a previous build had and this one
; doesn't (the old web build's webview/pythonnet/PIL) would otherwise linger.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\whatsapp-recall\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}";       Filename: "{app}\{#AppExeName}"; Parameters: "app"
Name: "{userdesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Parameters: "app"; Tasks: desktopicon
Name: "{userstartup}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Parameters: "app"; Tasks: startup

[Run]
; The app is native Qt — no WebView2/browser runtime needed.
Filename: "{app}\{#AppExeName}"; Parameters: "app"; \
  Description: "Launch {#AppName} now"; \
  Flags: postinstall nowait skipifsilent

[UninstallRun]
; Kill the running app before uninstalling so files aren't locked
Filename: "taskkill.exe"; Parameters: "/IM {#AppExeName} /F"; Flags: runhidden; RunOnceId: "KillApp"
; Belt and braces: remove any daily-sync tasks left behind (uninstall-cleanup
; below removes the ones it knows about).
Filename: "powershell.exe"; \
  Parameters: "-NoProfile -NonInteractive -Command ""Get-ScheduledTask -TaskName 'whatsapp-recall-daily-*' -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false"""; \
  Flags: runhidden; RunOnceId: "RemoveTasks"

[Code]

// ── Prerequisites: Apple Devices and Claude ─────────────────────────────────
// WhatsApp Recall reads the iPhone backup that Apple Devices makes, and the
// questions are asked in Claude. Whichever is missing is offered as a ticked
// task and installed with winget, the package manager built into Windows 11
// and current Windows 10. Where winget can't (no Store, blocked by policy,
// offline), the Store or download page opens instead.

var
  BackupAppKnown, BackupAppFound, ClaudeKnown, ClaudeFound: Boolean;

function PowerShell(const Command: String): Integer;
var
  Exe: String;
  Code: Integer;
begin
  // The 64-bit PowerShell, also from this 32-bit setup: winget is a 64-bit
  // app started through an app execution alias.
  Exe := ExpandConstant('{sysnative}\WindowsPowerShell\v1.0\powershell.exe');
  if not FileExists(Exe) then
    Exe := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe');
  if not Exec(Exe, '-NoProfile -NonInteractive -ExecutionPolicy Bypass ' +
              '-Command "' + Command + '"', '', SW_HIDE,
              ewWaitUntilTerminated, Code) then
    Code := -1;
  Result := Code;
end;

function BackupAppInstalled(Fresh: Boolean): Boolean;
begin
  if Fresh or not BackupAppKnown then
  begin
    // Apple Devices, or iTunes (Store or desktop), which makes the same
    // backups.
    BackupAppFound :=
      FileExists(ExpandConstant('{commonpf64}\iTunes\iTunes.exe')) or
      (PowerShell('if (Get-AppxPackage -Name *AppleDevices*) { exit 0 }; ' +
                  'if (Get-AppxPackage -Name *iTunes*) { exit 0 }; ' +
                  'exit 1') = 0);
    BackupAppKnown := True;
  end;
  Result := BackupAppFound;
end;

function ClaudeInstalled(Fresh: Boolean): Boolean;
begin
  if Fresh or not ClaudeKnown then
  begin
    ClaudeFound :=
      FileExists(ExpandConstant('{localappdata}\AnthropicClaude\claude.exe')) or
      (PowerShell('if (Get-StartApps | Where-Object { $_.Name -eq ''Claude'' }) ' +
                  '{ exit 0 }; exit 1') = 0);
    ClaudeKnown := True;
  end;
  Result := ClaudeFound;
end;

function NeedsBackupApp(): Boolean;
begin
  Result := not BackupAppInstalled(False);
end;

function NeedsClaude(): Boolean;
begin
  Result := not ClaudeInstalled(False);
end;

function WingetInstall(const Package: String): Integer;
begin
  Result := PowerShell(
    'if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { exit 9009 }; ' +
    '& winget install ' + Package + ' --exact --silent ' +
    '--accept-package-agreements --accept-source-agreements; ' +
    'exit $LASTEXITCODE');
  Log(Format('winget install %s: exit code %d', [Package, Result]));
end;

procedure ShowProgress(const Text: String);
begin
  WizardForm.StatusLabel.Caption := Text;
  WizardForm.FilenameLabel.Caption := '';
  WizardForm.ProgressGauge.Style := npbstMarquee;
end;

// Silent installs (IT rollouts) never open pages or stop to ask.
procedure OpenAndExplain(const Url, Text: String);
var
  ErrorCode: Integer;
begin
  Log('Fallback: ' + Url);
  if WizardSilent() then
    Exit;
  ShellExec('open', Url, '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode);
  MsgBox(Text, mbInformation, MB_OK);
end;

procedure InstallPrerequisites();
begin
  if WizardIsTaskSelected('appledevices') then
  begin
    ShowProgress('Installing Apple Devices from the Microsoft Store. This ' +
                 'can take a few minutes...');
    if (WingetInstall('--id 9NP83LWLPZ9K --source msstore') <> 0) or
       not BackupAppInstalled(True) then
      OpenAndExplain('ms-windows-store://pdp/?ProductId=9NP83LWLPZ9K',
        'Apple Devices couldn''t be installed automatically. The ' +
        'Microsoft Store is opening on its page: click Get.' + #13#10#13#10 +
        'If the Store isn''t available on this PC, install iTunes from ' +
        'apple.com instead, or ask your IT team.');
  end;
#ifdef WithClaude
  if WizardIsTaskSelected('claude') then
  begin
    ShowProgress('Installing Claude. This can take a few minutes...');
    if (WingetInstall('--id Anthropic.Claude --source winget') <> 0) or
       not ClaudeInstalled(True) then
      OpenAndExplain('https://claude.ai/download',
        'Claude couldn''t be installed automatically. Its download page ' +
        'is opening: download Claude for Windows and run it.');
  end;
#endif
end;

// ── Downgrade guard ──────────────────────────────────────────────────────────
// On 2026-10-07 a stale v0.1.0 installer (same file name, sitting in
// Downloads) was run over v0.2.0. It restored the old web-era app, which hung.
// Installers from now on refuse to replace a newer install unasked.

function NextVersionPart(var S: String): Integer;
var
  P: Integer;
begin
  P := Pos('.', S);
  if P = 0 then
  begin
    Result := StrToIntDef(S, 0);
    S := '';
  end
  else
  begin
    Result := StrToIntDef(Copy(S, 1, P - 1), 0);
    Delete(S, 1, P);
  end;
end;

function CompareVersions(A, B: String): Integer;
var
  I, X, Y: Integer;
begin
  Result := 0;
  for I := 1 to 4 do
  begin
    X := NextVersionPart(A);
    Y := NextVersionPart(B);
    if X > Y then begin Result := 1; Exit; end;
    if X < Y then begin Result := -1; Exit; end;
  end;
end;

function InitializeSetup(): Boolean;
var
  Installed: String;
begin
  Result := True;
  if RegQueryStringValue(HKCU,
       'Software\Microsoft\Windows\CurrentVersion\Uninstall\{B7E2A4C1-3F8D-4A2B-9E6C-5D1F8A3B7C9E}_is1',
       'DisplayVersion', Installed)
     and (CompareVersions(Installed, '{#AppVersion}') > 0) then
  begin
    if WizardSilent() then
      Result := False   // never downgrade silently
    else
      Result := MsgBox(
        'A newer WhatsApp Recall (' + Installed + ') is already installed. ' +
        'This installer is older ({#AppVersion}) and would replace it with ' +
        'an outdated version.' + #13#10 + #13#10 +
        'Install the older version anyway?',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES;
  end;
end;

// ── Wizard hooks ─────────────────────────────────────────────────────────────

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    InstallPrerequisites();
end;

// ── Uninstall: forget saved passwords + tasks; the archive only if asked ────

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  ResultCode: Integer;
  Args: String;
begin
  if CurUninstallStep = usUninstall then
  begin
    // Close the running app first: this runs before [UninstallRun]'s
    // taskkill, and an open app would keep the archive and log files locked.
    Exec('taskkill.exe', '/IM {#AppExeName} /F', '', SW_HIDE,
         ewWaitUntilTerminated, ResultCode);
    // Saved backup passwords (Windows Credential Manager) and daily tasks
    // are useless without the app, so they always go. The archive itself is
    // the user's data: kept unless they say otherwise (default: keep).
    Args := 'uninstall-cleanup';
    if not UninstallSilent() then
      if MsgBox(
        'Also delete your WhatsApp Recall archive (your synced messages) ' +
        'from this PC?' + #13#10 + #13#10 +
        'Choose No to keep it: reinstalling later picks up where you ' +
        'left off.',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        Args := Args + ' --delete-data';
    Exec(ExpandConstant('{app}\{#AppExeName}'), Args, '', SW_HIDE,
         ewWaitUntilTerminated, ResultCode);
  end;
end;
