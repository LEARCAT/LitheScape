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
//!             程序与资源 %LOCALAPPDATA%\Programs\LitheScape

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
        roaming_appdata().join("LitheScape")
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
        local_appdata().join("LitheScape")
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
        local_appdata().join("LitheScape").join("Wallpapers")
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
        local_appdata().join("LitheScape").join("cache")
    }
    #[cfg(not(windows))]
    {
        home_dir().join(".cache/lithescape/thumbs")
    }
}

/// 单实例锁名称：Windows 用命名互斥体（Linux 用 main.rs 的 DBus 名）。
#[cfg(windows)]
pub const SINGLE_INSTANCE_MUTEX: &str = r"Global\LitheScape_SingleInstance";

#[cfg(windows)]
fn roaming_appdata() -> PathBuf {
    std::env::var_os("APPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join("AppData/Roaming"))
}

#[cfg(windows)]
pub fn local_appdata_path() -> PathBuf {
    std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir().join("AppData/Local"))
}

#[cfg(windows)]
fn local_appdata() -> PathBuf {
    local_appdata_path()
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

/// 开机壁纸兜底：Windows 无需 DDE 恢复表校准。
pub fn spawn_boot_restore_guard() {
    #[cfg(not(windows))]
    crate::bing::spawn_boot_restore_guard();
}

/// 开机校准恢复表：Windows 无操作。
pub fn calibrate_restore_on_boot() {
    #[cfg(not(windows))]
    crate::bing::calibrate_restore_on_boot();
}

/// 对齐收藏轮播计时基准：Windows 无操作。
#[cfg_attr(windows, allow(unused_variables))]
pub fn sync_rotation_baseline(enddate: &str) {
    #[cfg(not(windows))]
    crate::bing::sync_rotation_baseline(enddate);
}

/// 读取系统已安装版本（供更新等待助手判断）。Windows 从安装目录 exe 的版本信息或
/// %LOCALAPPDATA%\LitheScape\installed_version 读取。
pub fn installed_version() -> Option<String> {
    #[cfg(windows)]
    {
        win::installed_version()
    }
    #[cfg(not(windows))]
    {
        crate::updater::installed_version()
    }
}

/// 启动一个脱离父会话的独立进程（用于更新助手等）。
pub fn spawn_detached(program: &Path, args: &[&str]) -> bool {
    use std::process::Stdio;
    let mut cmd = std::process::Command::new(program);
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(not(windows))]
    {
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
    }
    #[cfg(windows)]
    {
        // Windows 用 DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP 脱离父进程。
        use std::os::windows::process::CommandExt;
        const DETACHED_PROCESS: u32 = 0x00000008;
        const CREATE_NEW_PROCESS_GROUP: u32 = 0x00000200;
        cmd.creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP);
    }
    cmd.spawn().is_ok()
}

/// 应用可执行文件路径。
pub fn current_exe() -> Option<PathBuf> {
    std::env::current_exe().ok()
}

/// 安装目录（Windows 为 %LOCALAPPDATA%\Programs\LitheScape，含 runtime/ 与资源；
/// Linux 由系统 deb 统一安装到 /usr，返回 None）。
/// 供 Qt 子进程通过 LITHESCAPE_APP_DIR 定位图标、字体与署名文件。
#[cfg_attr(not(windows), allow(dead_code))]
pub fn app_dir() -> Option<PathBuf> {
    #[cfg(windows)]
    {
        // 优先当前 exe 所在目录（便于便携运行与实测），否则回退标准安装目录。
        if let Some(dir) = current_exe().and_then(|p| p.parent().map(|d| d.to_path_buf())) {
            if dir.join("runtime").is_dir() {
                return Some(dir);
            }
        }
        Some(local_appdata_path().join("Programs/LitheScape"))
    }
    #[cfg(not(windows))]
    {
        None
    }
}

/// 系统是否处于深色主题（画廊「跟随系统」用）。
/// Linux 读 deepin gsettings，Windows 读 HKCU 的 SystemUsesLightTheme（0=深色）。
pub fn system_dark() -> bool {
    #[cfg(windows)]
    {
        win::reg_read_dword(
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            "SystemUsesLightTheme",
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

#[cfg(windows)]
pub mod win;
