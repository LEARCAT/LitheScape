//! 平台抽象层：把与操作系统绑定的操作收口在一处，Linux/deepin 与 Windows 各自实现。
//!
//! 业务模块（bing / config / smart_pause / updater / main / gallery）只调用本模块，
//! 不直接写死 dbus-send / gsettings / xprop / dpkg / Win32 API，保证两端共享同一套
//! 壁纸库、天气、画廊、更新逻辑，功能与样式一致。
//!
//! 目录约定（与 LitheTouch 一致，用户级安装，无需管理员权限）：
//!   Linux   : 配置 ~/.config/lithescape，状态 ~/.local/state/lithescape，
//!             壁纸 ~/Pictures/BingWallpaper，缩略图 ~/.cache/lithescape/thumbs
//!   Windows : 配置 %APPDATA%\LitheScape，状态/壁纸/缩略图 %LOCALAPPDATA%\LitheScape，
//!             程序与资源随安装目录（默认 D:\LitheSoft\LitheScape，无 D 盘时
//!             回退 %LOCALAPPDATA%\Programs\LitheScape）

use std::path::{Path, PathBuf};

/// 用户主目录（Windows 用 USERPROFILE，Linux 用 HOME）。
pub fn home_dir() -> PathBuf {
    #[cfg(windows)]
    {
        std::env::var_os("USERPROFILE")
            .map(PathBuf::from)
            .or_else(|| std::env::var_os("HOMEDRIVE").and_then(|d| {
                std::env::var_os("HOMEPATH").map(|p| PathBuf::from(d).join(p))
            }))
            .unwrap_or_else(|| PathBuf::from(r"C:\"))
    }
    #[cfg(not(windows))]
    {
        std::env::var_os("HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/tmp"))
    }
}

/// 配置文件目录（config.json）。
pub fn config_dir() -> PathBuf {
    #[cfg(windows)]
    {
        std::env::var_os("APPDATA")
            .map(PathBuf::from)
            .unwrap_or_else(|| home_dir().join("AppData/Roaming"))
            .join("LitheScape")
    }
    #[cfg(not(windows))]
    {
        home_dir().join(".config/lithescape")
    }
}

/// 应用状态目录（state / history / favorites / weather / prefs / updates 等）。
pub fn state_dir() -> PathBuf {
    #[cfg(windows)]
    {
        local_appdata_path().join("LitheScape")
    }
    #[cfg(not(windows))]
    {
        home_dir().join(".local/state/lithescape")
    }
}

/// 壁纸保存目录。
pub fn save_dir() -> PathBuf {
    #[cfg(windows)]
    {
        state_dir().join("Wallpapers")
    }
    #[cfg(not(windows))]
    {
        home_dir().join("Pictures/BingWallpaper")
    }
}

/// 缩略图与脚本缓存目录。
pub fn cache_dir() -> PathBuf {
    #[cfg(windows)]
    {
        state_dir().join("cache")
    }
    #[cfg(not(windows))]
    {
        home_dir().join(".cache/lithescape/thumbs")
    }
}

/// 单实例互斥体名称（Windows 专用；Linux 用 DBus 名，见 main.rs）。
// 用户级安装无需跨会话共享；Global\ 命名空间在非提权/不同会话下可能
// 因 SeCreateGlobalPrivilege 报 ERROR_ACCESS_DENIED，导致程序误判已有实例。
#[cfg(windows)]
pub const SINGLE_INSTANCE_MUTEX: &str = r"Local\LitheScape_SingleInstance";

#[cfg(windows)]
pub fn local_appdata_path() -> PathBuf {
    std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join("AppData/Local"))
}

/// 设置系统壁纸；返回是否成功。Windows 用 SystemParametersInfoW(SPI_SETDESKWALLPAPER)。
pub fn set_wallpaper(path: &Path) -> bool {
    #[cfg(windows)]
    {
        win::set_wallpaper(path)
    }
    #[cfg(not(windows))]
    {
        crate::bing::set_wallpaper(path)
    }
}

/// 发送一条普通桌面通知。
pub fn notify(title: &str, body: &str) {
    #[cfg(windows)]
    {
        win::notify(title, body);
    }
    #[cfg(not(windows))]
    {
        crate::bing::notify(title, body);
    }
}

/// 发送带进度与替换 id 的通知，返回通知 id 供后续替换。
pub fn notify_progress(title: &str, body: &str, percent: u32, replaces_id: u32) -> Option<u32> {
    #[cfg(windows)]
    {
        win::notify_progress(title, body, percent, replaces_id)
    }
    #[cfg(not(windows))]
    {
        crate::bing::notify_progress(title, body, percent, replaces_id)
    }
}

/// 禁用系统自带的壁纸自动轮播；返回原始配置串供恢复（Windows 为空串）。
pub fn disable_system_slideshow() -> String {
    #[cfg(windows)]
    {
        String::new()
    }
    #[cfg(not(windows))]
    {
        crate::bing::disable_system_slideshow()
    }
}

/// 恢复系统壁纸轮播（Windows 为无操作）。
pub fn restore_slideshow(raw: &str) -> bool {
    #[cfg(windows)]
    {
        let _ = raw;
        true
    }
    #[cfg(not(windows))]
    {
        crate::bing::restore_slideshow(raw)
    }
}

/// 开机壁纸兜底：Linux 复查 DDE 恢复表并补设，Windows 比对注册表壁纸路径并补设。
pub fn spawn_boot_restore_guard() {
    #[cfg(windows)]
    win::spawn_boot_restore_guard();
    #[cfg(not(windows))]
    crate::bing::spawn_boot_restore_guard();
}

/// 开机校准上次壁纸：Windows 立即用 last_wallpaper.txt 恢复关机前那张，
/// Linux 校准 DDE 恢复表；均须早于 spawn_startup_apply 执行。
pub fn calibrate_restore_on_boot() {
    #[cfg(windows)]
    win::restore_last_wallpaper_on_boot();
    #[cfg(not(windows))]
    crate::bing::calibrate_restore_on_boot();
}

/// 对齐收藏轮播计时基准：两端均需在开机时重置，避免关机时长被算进间隔。
pub fn sync_rotation_baseline(enddate: &str) {
    crate::bing::sync_rotation_baseline(enddate);
}

/// 读取系统已安装版本（供 Linux 更新等待助手判断 dpkg 版本）。
/// Windows 更新由 Inno Setup 静默安装直接完成，无需此轮询路径。
#[cfg(not(windows))]
pub fn installed_version() -> Option<String> {
    crate::updater::installed_version()
}

/// 启动一个脱离父会话的独立进程（用于更新助手等）。
#[cfg(windows)]
pub fn spawn_detached(program: &Path, args: &[&str]) -> bool {
    use std::os::windows::process::CommandExt;
    use std::process::Stdio;
    // CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP：脱离父进程且不弹黑窗
    // （DETACHED_PROCESS 与 CREATE_NO_WINDOW 互斥，GUI 主程序无控制台，此处只需后者）。
    const CREATE_NEW_PROCESS_GROUP: u32 = 0x00000200;
    win::silent_command(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(win::CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)
        .spawn()
        .is_ok()
}

#[cfg(not(windows))]
pub fn spawn_detached(program: &Path, args: &[&str]) -> bool {
    use std::process::Stdio;
    // Linux 用 setsid 脱离会话，父进程退出后仍存活。
    if std::process::Command::new("setsid")
        .arg(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .is_ok()
    {
        return true;
    }
    std::process::Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .is_ok()
}

/// 应用可执行文件路径。
pub fn current_exe() -> Option<PathBuf> {
    std::env::current_exe().ok()
}

/// 安装目录（Windows 为当前 exe 所在目录，含 runtime/ 与 lithescape.ico；
/// 便携/自定义安装同样适用，仅找不到资源时才回退旧标准目录）。
/// Linux 由系统 deb 统一安装到 /usr，无需此路径。
/// 供 Qt 子进程通过 LITHESCAPE_APP_DIR 定位图标、字体与署名文件。
#[cfg(windows)]
pub fn app_dir() -> Option<PathBuf> {
    // 优先当前 exe 所在目录（便于便携运行与实测），否则回退标准安装目录。
    if let Some(dir) = current_exe().and_then(|p| p.parent().map(|d| d.to_path_buf())) {
        if dir.join("runtime").is_dir() || dir.join("lithescape.ico").is_file() {
            return Some(dir);
        }
    }
    Some(local_appdata_path().join("Programs/LitheScape"))
}

/// 开机启动是否已开启（Windows 读 HKCU\...\Run；Linux 不支持，恒 false）。
#[cfg(windows)]
pub fn auto_start_enabled() -> bool {
    win::auto_start_enabled()
}

/// 设置开机启动（Windows 写/删 HKCU\...\Run 项）。
#[cfg(windows)]
pub fn set_auto_start(enabled: bool) -> bool {
    win::auto_start_set(enabled)
}

/// 启动时按持久化开关同步开机启动注册表项（默认开启；参考轻格手写 AutoStartService）。
/// 仅当开关开启且 Run 项缺失/失效（未加引号、指向旧副本）时纠正，
/// 用户手动关闭后重启不会被重新打开。
#[cfg(windows)]
pub fn sync_auto_start() {
    let cfg = crate::config::load_auto_start();
    if cfg.enabled {
        if !win::auto_start_configured_correctly() {
            let _ = win::auto_start_set(true);
        }
    } else {
        let _ = win::auto_start_set(false);
    }
}

/// 系统是否处于深色主题（画廊「界面模式 = 自动」用）。
/// Linux 读 deepin gsettings，Windows 读 HKCU 的 AppsUseLightTheme（0=深色，默认应用模式）。
pub fn system_dark() -> bool {
    #[cfg(windows)]
    {
        win::reg_read_dword(
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            "AppsUseLightTheme",
        )
        .map(|v| v == 0)
        .unwrap_or(false)
    }
    #[cfg(not(windows))]
    {
        std::process::Command::new("gsettings")
            .args(["get", "com.deepin.dde.appearance", "gtk-theme"])
            .output()
            .ok()
            .map(|o| {
                String::from_utf8_lossy(&o.stdout)
                    .to_ascii_lowercase()
                    .contains("dark")
            })
            .unwrap_or(false)
    }
}

/// 设置壁纸失败时的平台化提示（Windows 共用 bing::apply / apply_from_preview，
/// 不能显示 Linux 专属的 DDE / gsettings 措辞）。
pub fn wallpaper_error_hint() -> &'static str {
    #[cfg(windows)]
    {
        "壁纸设置失败，请检查系统权限"
    }
    #[cfg(not(windows))]
    {
        "壁纸设置失败，DDE 接口与 gsettings 均不可用"
    }
}

#[cfg(windows)]
pub mod win;
