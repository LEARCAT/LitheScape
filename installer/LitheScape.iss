; 轻格壁纸 LitheScape —— Windows 用户级安装包（Inno Setup 6）
; 参考同仓库「轻格手写」installer/LitheTouch.iss：
;   · 默认安装到 D:\LitheSoft\LitheScape（无 D 盘时回退 %LOCALAPPDATA%\Programs\LitheScape），
;     PrivilegesRequired=lowest，无需管理员；开机启动 Run 项始终指向用户实际选择的 {app}
;   · 覆盖安装/升级前先静默卸载旧版，再用 [InstallDelete] 清空安装目录
;   · 用户数据（配置 / 壁纸 / 收藏 / 天气 / 更新包）在 %APPDATA%\LitheScape 与
;     %LOCALAPPDATA%\LitheScape，不在 {app}，卸载与清空都不会碰到
;   · 由 build-windows.ps1 用 Cargo.toml 的 version 替换 #define AppVersion

#define AppName "轻格壁纸 LitheScape"
#define AppVersion "0.3.3"
#define AppPublisher "LiteSoft"
#define AppExeName "LitheScape.exe"

[Setup]
AppId={{3F8C2A71-6E4B-4D9E-8A25-7B1C0F5E9D64}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
; 默认装到 D:\LitheSoft\LitheScape（沿用轻格手写 installer/LitheTouch.iss 的可写检测与回退策略），
; 无 D 盘或当前账户不可写时回退 %LOCALAPPDATA%\Programs\LitheScape。
DefaultDirName={code:GetDefaultInstallDir}
; 让上面的 D 盘默认值真正生效，不沿用旧版安装的目录。
UsePreviousAppDir=no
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

[Messages]
; 覆盖 Inno Setup 简体中文默认文案，将「一定要」统一改为「确定要」（与轻格手写一致）
DiskSpaceWarning=安装程序至少需要 %1 KB 的可用空间才能安装，但选定驱动器只有 %2 KB 的可用空间。%n%n您确定要继续吗？
DirExists=文件夹：%n%n%1%n%n已经存在。您确定要安装到这个文件夹中吗？
NoUninstallWarning=安装程序检测到下列组件已在您的电脑中安装：%n%n%1%n%n取消选定这些组件将不能卸载它们。%n%n您确定要继续吗？

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式："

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

[Registry]
; 开机启动：与「轻格手写」一致，写当前用户 HKCU\...\Run，无需管理员权限；
; 值用引号包裹完整 exe 路径，兼容含空格的安装目录；卸载时删除该值。
Root: HKCU; Subkey: "SOFTWARE\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "LitheScape"; ValueData: """{app}\{#AppExeName}"""; Flags: uninsdeletevalue

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\lithescape.ico"
Name: "{group}\卸载 {#AppName}"; Filename: "{uninstallexe}"; IconFilename: "{app}\lithescape.ico"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\lithescape.ico"; Tasks: desktopicon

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
  的 LitheScape 目录，不在安装目录内，卸载与清空都不会碰到。 }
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
  { 写入 installed_version 标记当前安装版本，供跨端排查；Windows 更新由
    Inno Setup 静默安装直接完成，不依赖 Linux 的 dpkg 版本轮询。 }
  if CurStep = ssPostInstall then
  begin
    VerPath := ExpandConstant('{localappdata}\LitheScape\installed_version');
    ForceDirectories(ExtractFilePath(VerPath));
    SaveStringToFile(VerPath, '{#AppVersion}', False);
  end;
end;

{ 用户级安装时检测目标目录是否可写，避免标准账户装到 D 盘根目录被拒。
  与轻格手写 installer/LitheTouch.iss 的 CanWriteToDir 实现一致。 }
function CanWriteToDir(const Dir: String): Boolean;
var
  TestFile: String;
begin
  Result := False;
  TestFile := AddBackslash(Dir) + 'lithescape_write_test.tmp';
  if not SaveStringToFile(TestFile, '', False) then
    Exit;
  DeleteFile(TestFile);
  Result := True;
end;

{ 默认安装目录：D 盘存在且可写时默认 D:\LitheSoft\LitheScape，否则回退用户目录，
  保证无需管理员也能直接安装。开机启动 Run 项由 [Registry] 写入实际安装目录，
  始终指向用户所选的路径。 }
function GetDefaultInstallDir(Param: String): String;
var
  Target: String;
  Parent: String;
begin
  Result := ExpandConstant('{localappdata}\Programs\LitheScape');
  if not DirExists('D:\') then
    Exit;
  Target := 'D:\LitheSoft\LitheScape';
  if DirExists(Target) then
  begin
    if CanWriteToDir(Target) then
      Result := Target;
    Exit;
  end;
  Parent := 'D:\LitheSoft';
  if not DirExists(Parent) then
    Parent := 'D:\';
  if CanWriteToDir(Parent) then
    Result := Target;
end;

procedure InitializeWizard;
begin
  { 「准备安装」页的摘要框默认带横竖滚动条且为浅灰底；关闭滚动条、允许换行、
    改为白底无边框，与前几页的白色背景保持一致。 }
  WizardForm.ReadyMemo.ScrollBars := ssNone;
  WizardForm.ReadyMemo.WordWrap := True;
  WizardForm.ReadyMemo.Color := clWhite;
  WizardForm.ReadyMemo.BorderStyle := bsNone;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID = wpFinished) and UpgradeDetected then
    WizardForm.FinishedLabel.Caption :=
      '轻格壁纸 LitheScape 已成功升级到版本 {#AppVersion}。' + #13#10 +
      '新版本已自动启动，原有壁纸、收藏与设置已保留。';
end;
