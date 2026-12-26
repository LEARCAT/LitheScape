<#
.SYNOPSIS
    构建轻格壁纸 LitheScape Windows 用户级安装包（Inno Setup 6）。

.DESCRIPTION
    1. 从 Cargo.toml 读取版本号，校验 installer/LitheScape.iss 的 AppVersion 一致
    2. cargo test（可选）+ cargo build --release --target <Target>
    3. 汇集主程序、嵌入式 Python/PyQt5 运行时、图标、字体与署名到
       artifacts\windows\app\（安装目录镜像）
    4. 调用 ISCC.exe 编译出 LitheScapeSetup-<version>.exe
    5. 生成同名 .sha256 校验文件，供 Windows 更新器下载后校验

.PARAMETER Target
    编译目标三元组。不传时自动探测已安装 target，优先 x86_64-pc-windows-gnu
    （便携 MinGW 工具链），否则 x86_64-pc-windows-msvc。

.PARAMETER RuntimeDir
    预先准备好的 Windows Python + PyQt5 运行时目录（内含 pythonw.exe 与 PyQt5）。
    不传时尝试用 -PythonExe 现场创建 venv 并安装 PyQt5。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\build-windows.ps1 `
        -IsccPath "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" `
        -RuntimeDir "D:\lithescape\runtime"
#>
[CmdletBinding()]
param(
    [string]$Target = '',
    [string]$IsccPath = 'C:\Program Files (x86)\Inno Setup 6\ISCC.exe',
    [string]$RuntimeDir = '',
    [string]$PythonExe = '',
    [switch]$SkipTests
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$artDir = Join-Path $root 'artifacts\windows'
$appDir = Join-Path $artDir 'app'
$iss = Join-Path $root 'installer\LitheScape.iss'

function Write-Step([string]$text) {
    Write-Host ''
    Write-Host "==> $text" -ForegroundColor Cyan
}

Write-Step '读取版本号（Cargo.toml 单一来源）'
$cargoToml = Get-Content (Join-Path $root 'Cargo.toml') -Raw
if ($cargoToml -match '(?m)^\s*version\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"') {
    $version = $Matches[1]
} else {
    throw '无法从 Cargo.toml 解析版本号'
}
$issText = Get-Content $iss -Raw
if ($issText -notmatch ('#define AppVersion "' + [regex]::Escape($version) + '"')) {
    throw "installer/LitheScape.iss 的 AppVersion 与 Cargo.toml ($version) 不一致"
}
if (-not $Target) {
    $installed = @(& rustup target list --installed 2>$null)
    if ($installed -contains 'x86_64-pc-windows-gnu') {
        $Target = 'x86_64-pc-windows-gnu'
    } elseif ($installed -contains 'x86_64-pc-windows-msvc') {
        $Target = 'x86_64-pc-windows-msvc'
    } else {
        $Target = 'x86_64-pc-windows-gnu'
    }
}
Write-Host "版本: $version  |  目标: $Target"

Write-Step '编译 Rust 主程序'
if (-not $SkipTests) {
    & cargo test --offline
    if ($LASTEXITCODE -ne 0) { throw '单元测试失败' }
}
& cargo build --release --offline --target $Target
if ($LASTEXITCODE -ne 0) { throw 'cargo build 失败' }
$binName = if ($Target -like '*windows*') { 'lithescape.exe' } else { 'lithescape' }
$bin = Join-Path $root "target\$Target\release\$binName"
if (-not (Test-Path -LiteralPath $bin)) { throw "找不到编译产物: $bin" }

Write-Step "汇集安装目录镜像 ($appDir)"
if (Test-Path -LiteralPath $appDir) {
    Remove-Item -LiteralPath $appDir -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $appDir | Out-Null
Copy-Item -LiteralPath $bin -Destination (Join-Path $appDir 'LitheScape.exe') -Force

# 前端资源：图标、字体、署名（与 Linux deb 完全同一套，保证样式一致）
$resources = @(
    @('src\icons', 'icons'),
    @('src\fonts', 'fonts'),
    @('src\icons\weather\CREDITS.txt', 'CREDITS-weather-icons.txt')
)
foreach ($pair in $resources) {
    $src = Join-Path $root $pair[0]
    $dst = Join-Path $appDir $pair[1]
    if (-not (Test-Path -LiteralPath $src)) { throw "缺少资源: $src" }
    Copy-Item -LiteralPath $src -Destination $dst -Recurse -Force
}
Copy-Item -LiteralPath (Join-Path $root 'LICENSE') -Destination (Join-Path $appDir 'LICENSE.txt') -Force

Write-Step '准备嵌入式 Python + PyQt5 运行时'
$rtDir = Join-Path $appDir 'runtime'
if ($RuntimeDir) {
    if (-not (Test-Path -LiteralPath $RuntimeDir)) { throw "找不到 RuntimeDir: $RuntimeDir" }
    Copy-Item -LiteralPath $RuntimeDir -Destination $rtDir -Recurse -Force
} else {
    $py = $PythonExe
    if (-not $py) {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if ($cmd) { $py = $cmd.Source }
    }
    if (-not $py -or -not (Test-Path -LiteralPath $py)) {
        throw '请提供 -RuntimeDir（预置 Python+PyQt5 目录）或 -PythonExe（本机 Python 3）'
    }
    $venv = Join-Path $artDir 'pyvenv'
    if (Test-Path -LiteralPath $venv) { Remove-Item -LiteralPath $venv -Recurse -Force }
    & $py -m venv $venv
    if ($LASTEXITCODE -ne 0) { throw '创建 venv 失败' }
    $venvPy = Join-Path $venv 'Scripts\python.exe'
    & $venvPy -m pip install --disable-pip-version-check PyQt5
    if ($LASTEXITCODE -ne 0) { throw '安装 PyQt5 失败' }
    # venv 不含 python3.dll / 部分 CRT，需从基础 Python 目录补齐
    $baseDir = Split-Path -Parent $py
    foreach ($dll in @('python3.dll', 'vcruntime140.dll', 'vcruntime140_1.dll')) {
        $cand = Join-Path $baseDir $dll
        if (Test-Path -LiteralPath $cand) {
            Copy-Item -LiteralPath $cand -Destination (Join-Path $venv 'Scripts') -Force
        }
    }
    Copy-Item -LiteralPath $venv -Destination $rtDir -Recurse -Force
}
$pythonw = Get-ChildItem -LiteralPath $rtDir -Filter 'pythonw.exe' -Recurse | Select-Object -First 1
if (-not $pythonw) { throw '运行时中缺少 pythonw.exe（Qt 需用无控制台解释器启动）' }
$pyQt5 = Get-ChildItem -LiteralPath $rtDir -Filter 'PyQt5' -Directory -Recurse | Select-Object -First 1
if (-not $pyQt5) { throw '运行时中缺少 PyQt5' }
Write-Host "Python: $($pythonw.FullName)"
Write-Host "PyQt5 : $($pyQt5.FullName)"

# Qt5 默认 GDI 引擎在分层窗口上仅灰度抗锯齿；强制 FreeType 与 Linux 清晰度一致。
# 写在 pythonw.exe 同目录，Qt 启动时自动读取；不依赖预置 RuntimeDir 是否带此文件。
Write-Step '写入 Qt 字体引擎配置（FreeType）'
$qtConf = Join-Path $pythonw.DirectoryName 'qt.conf'
[System.IO.File]::WriteAllText(
    $qtConf,
    "[Platforms]`nWindowsArguments = fontengine=freetype`n",
    (New-Object System.Text.UTF8Encoding($false)))
Write-Host "qt.conf: $qtConf"

Write-Step '编译 Inno Setup 安装包'
if (-not (Test-Path -LiteralPath $IsccPath)) { throw "找不到 ISCC.exe: $IsccPath" }
$outDir = Join-Path $artDir 'installer'
New-Item -ItemType Directory -Force -Path $outDir | Out-Null
& $IsccPath $iss "/O$outDir" "/FLitheScapeSetup-$version"
if ($LASTEXITCODE -ne 0) { throw 'Inno Setup 编译失败' }
$setup = Join-Path $outDir "LitheScapeSetup-$version.exe"
if (-not (Test-Path -LiteralPath $setup)) { throw '未生成安装包' }

$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $setup).Hash.ToLowerInvariant()
$checksum = Join-Path $outDir "LitheScapeSetup-$version.exe.sha256"
[System.IO.File]::WriteAllText(
    $checksum,
    "$hash  LitheScapeSetup-$version.exe`n",
    (New-Object System.Text.UTF8Encoding($false)))

Write-Host ''
Write-Host "完成: $setup" -ForegroundColor Green
Write-Host "校验: $checksum" -ForegroundColor Green
Write-Host "SHA256: $hash"
