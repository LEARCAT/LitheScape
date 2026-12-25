#!/bin/bash
# 把编译好的二进制打包成 .deb
# 版本号单一来源：Cargo.toml 的 version（与 LitheZones 一致），
# control 的版本号由脚本自动写入，避免多处硬编码不同步。
#
# 产物存放约定（与 LitheZones 统一）：
#   本仓库（lithescape-release）是发布仓库，保持「纯源码、零产物」；
#   .deb 一律输出到开发目录 ../lithescape/，避免同一版本在多处重复存放。
#   需要传参指定其它输出目录时：./package.sh [输出目录]
#
#   本脚本是唯一一份，发布仓库与开发目录共用（开发目录用
#   ../lithescape-release/package.sh 调用），避免两份副本漂移。
#   源码与编译产物位置自动探测，从哪个目录调用都能正常工作。
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"

# 源码根与开发目录：本仓库叫 lithescape-release，开发目录叫 lithescape。
REPO_ROOT="$HERE"
DEV_ROOT="$(dirname "$HERE")/lithescape"

# 源码与编译产物可能分别在发布仓库或开发目录，逐个探测。
SRC_ROOT=""
BINARY=""
BINARY_MTIME=0
for cand in "$REPO_ROOT" "$DEV_ROOT"; do
    [ -f "$cand/Cargo.toml" ] || continue
    [ -z "$SRC_ROOT" ] && SRC_ROOT="$cand"
    # 编译产物只认 target/release/lithescape —— 这是 cargo 真正的输出。
    # 绝不认仓库/开发目录根的同名文件：那是历史遗留拷贝，曾把 v0.2.99
    # 的旧二进制打进 0.3.0 的 deb，导致 deb 元数据与二进制自报版本不符、
    # 更新器反复提示"有新版本"（2026-12-21 踩坑）。
    bin="$cand/target/release/lithescape"
    if [ -f "$bin" ]; then
        mtime=$(stat -c %Y "$bin" 2>/dev/null || echo 0)
        if [ "$mtime" -gt "$BINARY_MTIME" ]; then
            BINARY_MTIME="$mtime"
            BINARY="$bin"
        fi
    fi
done
[ -n "$SRC_ROOT" ] || { echo "找不到源码根目录（Cargo.toml）"; exit 1; }
[ -n "$BINARY" ] || { echo "找不到编译产物 target/release/lithescape，请先运行 cargo build --release"; exit 1; }
echo "==> 使用编译产物: $BINARY ($(date -d "@$BINARY_MTIME" '+%F %T'))"
cd "$SRC_ROOT"

# 从 Cargo.toml [package] 段读取 version
VERSION=$(awk -F'"' '/^version[[:space:]]*=/ {print $2; exit}' Cargo.toml)
[ -n "$VERSION" ] || { echo "无法从 Cargo.toml 读取版本号"; exit 1; }
echo "==> 打包版本: $VERSION"

# 防回归：二进制自报版本必须与 Cargo.toml 一致，否则更新器会反复提示更新。
# --version 形如 "lithescape v0.3.0"，解析出 v 后的数字段即可。
BIN_VER=$("$BINARY" --version 2>/dev/null | sed -n 's/.*v\([0-9][0-9.]*\).*/\1/p')
if [ -n "$BIN_VER" ] && [ "$BIN_VER" != "$VERSION" ]; then
    echo "错误：编译产物自报版本 $BIN_VER 与 Cargo.toml 版本 $VERSION 不一致，请先重新编译" >&2
    exit 1
fi

cp "$BINARY" deb/usr/bin/lithescape
chmod 755 deb/usr/bin/lithescape

# 时间字体资源（0.2.76）：随包安装到系统字体目录，Qt 启动时 addApplicationFont 注册。
# 字体源文件在 src/fonts/，deb 目录里的副本是打包暂存，不入库。
if [ -d "$SRC_ROOT/src/fonts" ]; then
    mkdir -p deb/usr/share/fonts/truetype/lithescape
    cp "$SRC_ROOT"/src/fonts/*.ttf deb/usr/share/fonts/truetype/lithescape/
    chmod 755 deb/usr/share/fonts/truetype/lithescape
    chmod 644 deb/usr/share/fonts/truetype/lithescape/*.ttf
fi

# Lucide 开源图标（0.2.81）：随包安装，Qt 画廊从该目录加载。
if [ -d "$SRC_ROOT/src/icons" ]; then
    mkdir -p deb/usr/share/lithescape/icons
    cp "$SRC_ROOT"/src/icons/*.png deb/usr/share/lithescape/icons/
    chmod 755 deb/usr/share/lithescape/icons
    chmod 644 deb/usr/share/lithescape/icons/*.png
fi

# 内置开源天气图标包（0.3.1）：6 套 × 14 张 + 署名与许可全文，随包安装。
# 署名同时放到标准文档目录，便于用户查看与发行合规。
if [ -d "$SRC_ROOT/src/icons/weather" ]; then
    mkdir -p deb/usr/share/lithescape/icons/weather
    cp -R "$SRC_ROOT"/src/icons/weather/. deb/usr/share/lithescape/icons/weather/
    chmod -R a+rX deb/usr/share/lithescape/icons/weather
    mkdir -p deb/usr/share/doc/lithescape
    cp "$SRC_ROOT/src/icons/weather/CREDITS.txt" deb/usr/share/doc/lithescape/weather-icon-credits.txt
    chmod 644 deb/usr/share/doc/lithescape/weather-icon-credits.txt
fi

# 同步 control 的版本号（保留其余字段不变）
sed -i "s/^Version:.*/Version: $VERSION/" deb/DEBIAN/control

# 输出目录：默认为开发目录（唯一存放处），发布仓库内不落 deb。
OUT_DIR="${1:-$DEV_ROOT}"
mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"

DEB="$OUT_DIR/lithescape_${VERSION}_amd64.deb"
dpkg-deb --build --root-owner-group deb "$DEB"
echo "==> 已生成 $DEB"
dpkg-deb -I "$DEB"

# 生成 SHA256 校验文件（0.3.0 更新器校验用）。
# 与 deb 同目录、同文件名加 .sha256 后缀；发布时须与 deb 一起作为 Release asset 上传。
# 标准 sha256sum 格式："<64位摘要>  <文件名>"，用户也能用 sha256sum -c 手动校验。
(cd "$OUT_DIR" && sha256sum "lithescape_${VERSION}_amd64.deb" > "lithescape_${VERSION}_amd64.deb.sha256")
echo "==> 已生成 $DEB.sha256"
