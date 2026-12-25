; 轻格壁纸 LitheScape —— Windows 用户级安装包（Inno Setup 6）
; 参考同仓库「轻格手写」installer/LitheTouch.iss：
;   · 安装到 %LOCALAPPDATA%\Programs\LitheScape，PrivilegesRequired=lowest，无需管理员
;   · 覆盖安装/升级前先静默卸载旧版，再用 [InstallDelete] 清空安装目录
;   · 用户数据（配置 / 壁纸 / 收藏 / 天气 / 更新包）在 %APPDATA%\LitheScape 与
;     %LOCALAPPDATA%\LitheScape，不在 {app}，卸载与清空都不会碰到
;   · 由 build-windows.ps1 用 Cargo.toml 的 version 替换 #define AppVersion

#define AppName "轻格壁纸 LitheScape"
#define AppVersion "0.3.2"
#define AppPublisher "LiteSoft"
#define AppExeName "LitheScape.exe"

[Setup]
AppId={{3F8C2A71-6E4B-4D9E-8A25-7B1C0F5E9D64}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={localappdata}\Programs\LitheScape
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\artifacts\windows\installer
OutputBaseFilename=LitheScapeSetup-{#AppVersion}
; fast 而非 max：解压更快、双击安装包秒开向导，体积只多约 1~2MB
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName={#AppName} {#AppVersion}
AllowNoIcons=yes
VersionInfoVersion={#AppVersion}.0
SetupIconFile=..\icons\lithescape.ico
UninstallDisplayIcon={app}\lithescape.ico

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式："; Flags: unchecked

[Files]
; build-windows.ps1 把 Rust 主程序、嵌入式 Python + PyQt5 运行库、脚本、图标、
; 字体与署名文件全部汇集到 artifacts\windows\app\，这里整体装进 {app}。
Source: "..\artifacts\windows\app\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; 应用图标（安装器/卸载项/快捷方式/托盘共用，与 icon.svg 同源）
Source: "..\icons\lithescape.ico"; DestDir: "{app}"; Flags: ignoreversion

[InstallDelete]
; 安装新文件前清空目标目录里的旧版残留（旧版有、新版已移除的文件/子目录）。
; 配合下方 PrepareToInstall 的静默卸载，保证每次覆盖安装/升级后目录都是纯净的。
Type: filesandordirs; Name: "{app}\*"

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{group}\卸载 {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
; 全新安装：保留「立即运行」勾选；升级安装：安装完成自动启动（[Code] 中判定）。
Filename: "{app}\{#AppExeName}"; Description: "立即运行 {#AppName}"; Flags: nowait postinstall skipifsilent; Check: FreshInstall
Filename: "{app}\{#AppExeName}"; Flags: nowait skipifsilent; Check: IsUpgrade

[UninstallDelete]
; 连同安装目录一起删除：即使里面有运行期生成的文件也不保留文件夹。
; {app} 是本软件专属目录（%LOCALAPPDATA%\Programs\LitheScape），不碰用户数据。
Type: filesandordirs; Name: "{app}"

[Code]
{ ===== 覆盖安装 / 升级策略：先静默卸载旧版，再安装新版 =====
  默认覆盖式升级只替换同名文件，旧版有、新版没有的文件会残留。
  这里在安装前调用旧版自带的卸载程序彻底卸载，再由 [InstallDelete] 清空目录，
  最后安装新文件，保证安装目录始终纯净。用户数据在 %APPDATA% / %LOCALAPPDATA%
  的 LitheScape 目录，不在 {app}，卸载与清空都不会碰到。 }
const
  LitheUninstallKey = 'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{3F8C2A71-6E4B-4D9E-8A25-7B1C0F5E9D64}_is1';
  LitheExeName = 'LitheScape.exe';

var
  UpgradeDetected: Boolean;

function FreshInstall: Boolean;
begin
  Result := not UpgradeDetected;
end;

function IsUpgrade: Boolean;
begin
  Result := UpgradeDetected;
end;

function StripQuotes(const S: String): String;
var
  P: Integer;
begin
  Result := Trim(S);
  if (Length(Result) > 0) and (Result[1] = '"') then
  begin
    Result := Copy(Result, 2, Length(Result) - 1);
    P := Pos('"', Result);
    if P > 0 then
      Result := Copy(Result, 1, P - 1);
  end;
end;

function OldLitheInstallExists: Boolean;
begin
  Result := RegKeyExists(HKLM, LitheUninstallKey) or
            RegKeyExists(HKCU, LitheUninstallKey);
  if (not Result) and IsWin64 then
    Result := RegKeyExists(HKLM64, LitheUninstallKey);
end;

function SilentUninstallAt(RootKey: Integer): Boolean;
var
  Cmd, Exe: String;
  ErrorCode: Integer;
begin
  Result := False;
  if not RegKeyExists(RootKey, LitheUninstallKey) then
    Exit;
  if not RegQueryStringValue(RootKey, LitheUninstallKey, 'UninstallString', Cmd) then
    Exit;

  Exe := StripQuotes(Cmd);
  if (Exe = '') or (not FileExists(Exe)) then
    Exit;

  { 只结束主程序，不碰独立更新助手 LitheScapeUpdate.exe（否则会自杀）。 }
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM ' + LitheExeName,
       '', SW_HIDE, ewWaitUntilTerminated, ErrorCode);
  Sleep(600);

  if Exec(Exe, '/SILENT /NORESTART /NOCANCEL', '', SW_HIDE, ewWaitUntilTerminated, ErrorCode) then
  begin
    Sleep(800);
    Result := not RegKeyExists(RootKey, LitheUninstallKey);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  UpgradeDetected := OldLitheInstallExists;
  if not UpgradeDetected then
    Exit;

  SilentUninstallAt(HKLM);
  if IsWin64 then
    SilentUninstallAt(HKLM64);
  SilentUninstallAt(HKCU);

  if OldLitheInstallExists then
    Result := '检测到旧版本，但自动卸载失败。' + #13#10 +
              '为避免新旧文件混杂，请先在「设置 - 应用」中卸载「轻格壁纸 LitheScape」后重新安装。';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  VerPath: String;
begin
  { Rust exe 默认不带 VS_VERSION_INFO 版本资源，写一份 installed_version 供
    platform::win::installed_version() 回退读取（更新等待助手据此判定装完）。 }
  if CurStep = ssPostInstall then
  begin
    VerPath := ExpandConstant('{localappdata}\LitheScape\installed_version');
    ForceDirectories(ExtractFilePath(VerPath));
    SaveStringToFile(VerPath, '{#AppVersion}', False);
  end;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID = wpFinished) and UpgradeDetected then
    WizardForm.FinishedLabel.Caption :=
      '轻格壁纸 LitheScape 已成功升级到版本 {#AppVersion}。' + #13#10 +
      '新版本已自动启动，原有壁纸、收藏与设置已保留。';
end;
