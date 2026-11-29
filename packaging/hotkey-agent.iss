; Inno Setup 6 script for hotkey-agent.
; Build (scripts/build.ps1 does this after PyInstaller):
;   ISCC.exe /DAppVersion=<x.y.z> packaging\hotkey-agent.iss
; Input:  dist\hotkey-agent\ (PyInstaller one-folder: hotkey-agent.exe, hk-mcp-proxy.exe, _internal\)
; Output: dist\hotkey-agent-setup-<x.y.z>.exe (the name updater.py looks for in GitHub releases)

#ifndef AppVersion
  #error AppVersion is not defined: run ISCC with /DAppVersion=x.y.z
#endif
; VersionInfoVersion must be numeric (x.y.z): build.ps1 passes the version without a pre-release suffix.
#ifndef AppFileVersion
  #define AppFileVersion AppVersion
#endif

#if Ver < EncodeVer(6,3,0)
  #error Inno Setup 6.3 or newer is required (ArchitecturesAllowed=x64compatible)
#endif

#define AppName "Hotkey Agent"
#define AppExe "hotkey-agent.exe"
#define ProxyExe "hk-mcp-proxy.exe"

[Setup]
; Fixed forever: identifies the product for upgrades and uninstall.
AppId={{6BDAAA64-1229-4DD2-B8F6-C4E737F4CC93}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=hotkey-agent
AppPublisherURL=https://github.com/asdevius-ai/hotkey-agent
AppSupportURL=https://github.com/asdevius-ai/hotkey-agent/issues
AppUpdatesURL=https://github.com/asdevius-ai/hotkey-agent/releases
VersionInfoVersion={#AppFileVersion}
; Per-machine install into Program Files, which needs elevation. This is deliberate: the optional admin
; mode starts {app}\hotkey-agent.exe elevated through a Task Scheduler task without a UAC prompt. If the
; exe lived in a user-writable folder, any unelevated process could replace it and get admin rights for
; free. Program Files is writable only by administrators, and the app enables admin mode only when it
; runs from there (App.admin_mode_allowed).
PrivilegesRequired=admin
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\dist
OutputBaseFilename=hotkey-agent-setup-{#AppVersion}
SetupIconFile=..\build\app.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ShowLanguageDialog=auto
; Running instances are stopped in [Code] (taskkill) before files are replaced or removed; the Restart
; Manager stays on as a fallback for anything else that holds a file.
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "uk"; MessagesFile: "compiler:Languages\Ukrainian.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

; No "start with Windows" task here: autostart (HKCU Run value or the admin scheduled task) is controlled
; by the app's own settings, so there is exactly one place that owns it.

[Files]
Source: "..\dist\hotkey-agent\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[InstallDelete]
; Upgrades must not keep stale Qt/Python binaries from the previous version.
Type: filesandordirs; Name: "{app}\_internal"

[Run]
; Start the app as the user who ran the setup (not as the elevated installer account).
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallRun]
; Removes the HKCU Run value and the elevated "hotkey-agent-admin" scheduled task. The task is machine
; wide, so it is always removed. HKCU is per account: the Run value is removed for the account that runs
; the uninstaller (with over-the-shoulder elevation by another admin account, the user's own Run value
; would stay; it then points at a missing exe and Windows ignores it).
Filename: "{app}\{#AppExe}"; Parameters: "--uninstall-cleanup"; Flags: runhidden waituntilterminated; RunOnceId: "HotkeyAgentCleanup"

; No [UninstallDelete] for user data: %APPDATA%\hotkey-agent (settings, history, macros, logs) is kept
; on purpose (see README); everything under {app} is removed by the uninstaller.

[Code]
procedure KillImage(const Image: String);
var
  ResultCode: Integer;
begin
  { No /T: programs the agent opened for the user are descendants of the app's helpers and must survive. }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM "' + Image + '"', '', SW_HIDE,
       ewWaitUntilTerminated, ResultCode);
end;

procedure StopRunningApp();
begin
  { Force-stop the GUI first, then the proxy (killed without /T on purpose). claude and windows-mcp are
    not killed here: they exit on their own when their stdin closes. }
  KillImage('{#AppExe}');
  Sleep(1500);
  KillImage('{#ProxyExe}');
  Sleep(300);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopRunningApp();
  Result := '';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  { Only after the user confirmed the removal, so cancelling the prompt does not kill the app. }
  if CurUninstallStep = usUninstall then
    StopRunningApp();
end;
