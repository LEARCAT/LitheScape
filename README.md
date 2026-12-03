# 轻格壁纸 LitheScape

一个为 **deepin V25** 编写的桌面壁纸与天气应用。Rust 单二进制 + zbus 直连 SNI，不依赖 GTK / AppIndicator；壁纸画廊为 **PyQt5 原生窗口**，托盘常驻，支持必应每日壁纸、收藏壁纸轮播与桌面天气浮层。

- 当前版本：**0.2.75**
- 适用环境：deepin V25、amd64（二进制依赖 GLIBC 2.34 及以上）
- 许可证：[GPL-3.0-or-later](LICENSE)

## 仓库与下载

- Gitee 源码：<https://gitee.com/learcat/lithescape>
- GitHub 源码：<https://github.com/learcat/lithescape>
- deb 下载（GitHub）：<https://github.com/learcat/lithescape/releases/latest>
- Gitee Release：<https://gitee.com/learcat/lithescape/releases/latest>
  - Gitee 与 GitHub 两端 Release 均挂载 `lithescape_<版本>_amd64.deb`；软件更新器国内优先 Gitee、GitHub 兜底。

## 依赖（重要）

deb 包已在 `Depends` 中声明以下依赖，图形安装器一般会自动处理；若提示缺依赖，按下方命令补齐即可。

| 依赖 | 作用 |
| --- | --- |
| `libc6 (>= 2.34)` | Rust 主程序运行的 glibc 最低版本，deepin V25 已满足 |
| `python3` | 运行内嵌的画廊脚本（主程序首次运行时释放到 `~/.cache/lithescape/`） |
| `python3-pyqt5` | 壁纸画廊的原生窗口与绘制（PyQt5 / Qt5） |
| `xdotool` | 失焦检测兜底：查询当前活动窗口，实现点击画廊外部立即关闭 |

安装依赖（deepin / Debian 系）：

```bash
sudo apt install python3 python3-pyqt5 xdotool
```

> 画廊是常驻的 Python 进程，由 Rust 主程序通过本地 TCP 端口控制（不对外监听）。若 `python3-pyqt5` 未安装，托盘菜单仍可用，但壁纸画廊无法弹出。

## 功能

- **启动时自动切换为必应每日壁纸**（后台执行，不卡托盘；若你当前用的是收藏壁纸则不覆盖）
- 自动获取并设置必应每日壁纸，**默认优先 4K/UHD（3840x2160）**，下载失败自动回退 1920x1080 → 1366x768 → 1280x720；也可在配置里固定分辨率
- **功能设置里的「每日壁纸」开关**：开启时立即切到当日壁纸并保持自动更换；关闭时保持当前壁纸，不再自动换
- **左键点击托盘图标打开壁纸画廊，中键打开功能设置**
- 托盘菜单：每日壁纸、壁纸画廊、壁纸收藏、功能设置、软件更新、退出软件
- **壁纸画廊（PyQt5 原生窗口）**：固定 400×497，弹出定位在屏幕右下角，点击窗口外部立即关闭；大图 + 三行缩略图（每行 4 张），左右箭头切换；日期在预览图左下角、收藏心形在右下角，同一水平线
- **每日壁纸 / 我的收藏两个标签**：「每日壁纸」只展示必应壁纸；「我的收藏」里可收藏壁纸，也可通过末尾的 + 号导入本地图片（直接引用原文件，不复制进软件图库）。每个标签各自记住上次选中的壁纸——在收藏里设的壁纸不会串到每日视图，切回每日视图会恢复你之前在每日里点过的那张
- **点托盘图标不会换壁纸**：按当前壁纸的设置来源打开对应视图（收藏里设的进「我的收藏」，其余进「每日壁纸」），并把选中项对准当前桌面壁纸；即使视图记忆项不同、进程重启过或壁纸由收藏轮播切换，也不会被改掉
- **壁纸收藏**：每张壁纸一键收藏 / 取消收藏，收藏项独立存 `favorites.json`，不受 365 天历史裁剪影响；保存提示为绿圆白勾图标，停留 1 秒不挡操作
- **收藏自动更换**：「我的收藏」页的「自动更换」勾选框控制开关，右侧时间下拉选择间隔：30秒 / 1分钟 / 5分钟 / 10分钟 / 15分钟 / 30分钟 / 1小时 / 登录时 / 唤醒时。选择即保存。登录时 = 软件启动后换一张；唤醒时 = 点开壁纸画廊面板时换一张（不按计时器高频轮换）。配置存 `fav-slideshow.json`
- **智能暂停**（功能设置页开关，默认关闭）：开启后，检测到窗口最大化（全屏也算）时自动暂停壁纸轮换，窗口恢复普通状态后继续；暂停期间不会打断游戏、视频或办公，恢复后不会立刻连切壁纸
- **桌面天气浮层**：透明背景 + 白字描边，层级固定在壁纸之上、应用之下；支持大图/小图与右上/右下角定位，显示时间、农历、腾讯天气实况和七日预报；显示桌面后点其它窗口会自动恢复
- **天气城市与数据源**：功能设置里搜索城市（候选弹窗为圆角实色卡片，居中显示在输入框上方），主源为腾讯天气实况与七日预报，Open-Meteo 仅兜底；点击七日天气任意一行打开当前城市的腾讯天气页面
- 历史归档：必应接口硬上限 8 天，程序把每天拉到的壁纸存档到本地，**用得越久可浏览的历史越多**（最多 365 天）
- 启动时自动禁用 deepin 自带壁纸轮播，退出可用 `--restore-slideshow` 恢复
- **软件更新**：托盘菜单「软件更新」自动检查 Gitee / GitHub Release，发现新版后下载 deb 并安装

> 开机自启：请在启动器里右键「轻格壁纸」图标设置，程序不再接管，避免与系统设置冲突。

## 界面预览

**壁纸画廊 — 每日壁纸**（大图预览 + 三行缩略图，日期在左下、收藏心形在右下）：

![壁纸画廊 - 每日壁纸](screenshots/gallery-daily.png)

**壁纸画廊 — 我的收藏与自动更换**（收藏壁纸轮播，可勾选自动更换并选择间隔）：

![壁纸画廊 - 我的收藏与自动更换](screenshots/gallery-favorites.png)

**桌面天气浮层 — 紧凑模式**（时间、农历、腾讯天气实况与七日预报入口）：

![桌面天气浮层 - 紧凑模式](screenshots/weather-compact.png)

**桌面天气浮层 — 七日预报**（展开当前城市的七日天气）：

![桌面天气浮层 - 七日预报](screenshots/weather-forecast.png)

## 安装

图形方式：双击 `lithescape_0.2.75_amd64.deb`，用系统安装器安装。

命令行方式：

```bash
sudo dpkg -i lithescape_0.2.75_amd64.deb
sudo apt install -f        # 如提示缺依赖，自动补齐
```

装前先退出旧实例（`pkill -f lithescape`）。启动器图标若未刷新，注销重登一次。

启动器图标左下角若出现小角标，那是 deepin 启动器的**开机自启标记**（不是安装来源问题）——在启动器里右键图标关掉开机自启即消失。

安装 / 升级完成后由 deb 的 postinst 自动拉起托盘；纯命令行安装（无图形会话）会跳过。

## 软件更新

启动时会自动静默检查一次：只有发现新版本才弹出系统通知，已是最新或网络不可达时不会打扰。通知只做提示，不自动下载安装。

点托盘菜单「软件更新」后会**立刻弹出通知**，全程在**同一条通知**上原地更新（不刷屏）：正在检查 → 发现新版本 → 下载进度条（百分比）→ 下载完成、正在安装。随后程序会：

1. 同时检查 Gitee 与 GitHub 两端 Release，版本号取两者较高者（与 LitheZones 对齐）
2. 下载 deb 到 `~/.cache/lithescape/`，装完即清理，不长期堆积
3. 旧进程先退出释放 D-Bus 单实例锁，再由独立 `--apply-update` 助手进程安装
4. 助手依次尝试 `sudo -n`（免密静默）→ `pkexec`（弹一次系统密码框）→ `xdg-open`（交给系统安装器）。密码不经过本程序。
5. 装完即自动启动由 deb 的 postinst 保证，不依赖旧托盘进程

网络不可达或已是最新版时会给出对应提示，不会卡住托盘。

## 构建

需要 Rust（rustup）、`curl` 与 `gcc`：

```bash
./build.sh        # cargo build --release，产出 ./lithescape
./package.sh      # 从 Cargo.toml 读版本号，打包出 lithescape_<版本>_amd64.deb
```

版本号单一来源为 `Cargo.toml` 的 `version`，`package.sh` 同步 `deb/DEBIAN/control`；`deb/DEBIAN/changelog` 记录各版本变更。

画廊脚本 `src/gallery_qt.py` 通过 `include_str!` 内嵌进二进制，改完 Python 需重新编译才会进入 deb。

受限环境（如安全策略拦截 cargo 设置 mtime）下 `build.sh` 会自动启用 `nomtime.c` 时间戳兼容层，正常环境无害。

## 配置

配置文件位于 `~/.config/lithescape/config.json`：

```json
{
  "market": "zh-CN",
  "resolution": "auto",
  "check_interval": 1800,
  "update_url": ""
}
```

- `market`：必应市场，如 `zh-CN`、`en-US`
- `resolution`：**默认 `auto` = 优先 4K/UHD**；也可固定为 `4K` / `UHD` / `1920x1080` / `1366x768` / `1280x720`
- `check_interval`：自动检查间隔（秒），最小 300
- `update_url`：旧版自定义更新源字段，新版软件更新走内置 Gitee / GitHub Release，无需配置

壁纸归档（`history.json`）、收藏（`favorites.json`）、收藏轮播配置（`fav-slideshow.json`）与天气配置/快照（`weather.json`）在 `~/.local/state/lithescape/`，大图与画廊脚本缓存在 `~/.cache/lithescape/`。
