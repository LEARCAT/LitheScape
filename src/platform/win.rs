//! Windows 平台实现：壁纸、通知、智能暂停、开机启动、单实例锁。
//! 托盘（Shell_NotifyIcon）单独放在 tray_win.rs。

use std::ffi::{c_void, OsStr};
use std::os::windows::ffi::OsStrExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use windows_sys::Win32::Foundation::RECT;
use windows_sys::Win32::UI::Shell::{
    Shell_NotifyIconW, NIF_INFO, NIIF_INFO, NIM_MODIFY, NOTIFYICONDATAW,
};
use windows_sys::Win32::System::Registry::{
    RegCloseKey, RegCreateKeyExW, RegDeleteValueW, RegOpenKeyExW, RegQueryValueExW,
    RegSetValueExW, HKEY, HKEY_CURRENT_USER, KEY_READ, KEY_SET_VALUE, REG_SZ,
};
use windows_sys::Win32::Foundation::HWND;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    GetForegroundWindow, GetSystemMetrics, GetWindowRect, IsIconic, IsZoomed,
    SystemParametersInfoW, GWL_STYLE, GetWindowLongPtrW,
    SM_CXSCREEN, SM_CYSCREEN, SPIF_SENDCHANGE, SPIF_UPDATEINIFILE, SPI_SETDESKWALLPAPER,
    WS_POPUP,
};

/// 托盘消息窗口 HWND（由 tray_win::run_tray 注册后写入，供托盘退出与气泡通知复用）。
pub(crate) static TRAY_HWND: AtomicUsize = AtomicUsize::new(0);
/// 托盘图标 ID（NIM_ADD / NIM_MODIFY / NIM_DELETE 统一使用）。
pub(crate) const TRAY_UID: u32 = 1;
/// 禁止创建/继承控制台窗口，所有 Windows 子进程统一使用。
pub(crate) const CREATE_NO_WINDOW: u32 = 0x08000000;

/// 将 Rust 字符串转成 Windows 需要的 UTF-16（尾部补 0）。
pub(crate) fn to_wide<S: AsRef<OsStr>>(s: S) -> Vec<u16> {
    s.as_ref().encode_wide().chain(std::iter::once(0)).collect()
}

/// 静默启动 Windows 子进程：CREATE_NO_WINDOW 禁止创建/继承控制台窗口。
/// 主程序是 GUI 子系统，但 curl/powershell/tasklist 等控制台工具默认会弹出
/// 黑色控制台窗；所有 Windows 子进程都必须经此构造，避免点击托盘菜单时闪黑窗。
pub(crate) fn silent_command<S: AsRef<OsStr>>(program: S) -> std::process::Command {
    use std::os::windows::process::CommandExt;
    let mut cmd = std::process::Command::new(program);
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd
}

/// 设置系统壁纸：SPI_SETDESKWALLPAPER 支持 JPG/PNG，写入注册表并广播变更。
/// 成功后把绝对路径记到状态目录，供开机兜底核对系统壁纸是否被登录阶段覆盖。
pub fn set_wallpaper(path: &Path) -> bool {
    let wide = to_wide(path);
    // SPI_SETDESKWALLPAPER 的 pvparam 是宽字符串指针（PCWSTR）。
    let ok = unsafe {
        SystemParametersInfoW(
            SPI_SETDESKWALLPAPER,
            0,
            wide.as_ptr() as *mut c_void,
            SPIF_UPDATEINIFILE | SPIF_SENDCHANGE,
        )
    };
    let ok = ok != 0;
    if ok {
        remember_wallpaper(path);
    }
    ok
}

/// 记录「上次成功设置的壁纸」绝对路径，独立于 state.json 避免与业务写状态竞争。
fn remember_wallpaper(path: &Path) {
    let file = last_wallpaper_file();
    if let Some(dir) = file.parent() {
        if let Err(e) = std::fs::create_dir_all(dir) {
            eprintln!("[warn] 创建壁纸记录目录失败: {e}");
            return;
        }
    }
    if let Err(e) = std::fs::write(&file, path.to_string_lossy().as_bytes()) {
        eprintln!("[warn] 记录当前壁纸失败: {e}");
    }
}

fn last_wallpaper_file() -> PathBuf {
    crate::platform::state_dir().join("last_wallpaper.txt")
}

fn last_wallpaper_path() -> Option<PathBuf> {
    let raw = std::fs::read_to_string(last_wallpaper_file()).ok()?;
    let s = raw.trim().trim_matches('"');
    if s.is_empty() {
        return None;
    }
    let p = PathBuf::from(s);
    if p.is_file() {
        Some(p)
    } else {
        None
    }
}

/// 读取 HKCU\Control Panel\Desktop\Wallpaper（REG_SZ / REG_EXPAND_SZ）。
fn current_wallpaper_path() -> Option<PathBuf> {
    let mut hkey: HKEY = std::ptr::null_mut();
    let key = to_wide(r"Control Panel\Desktop");
    let val = to_wide("Wallpaper");
    unsafe {
        if RegOpenKeyExW(HKEY_CURRENT_USER, key.as_ptr(), 0, KEY_READ, &mut hkey) != 0 {
            return None;
        }
        let mut kind: u32 = 0;
        let mut buf = [0u16; 1024];
        let mut len = (buf.len() * 2) as u32;
        let ret = RegQueryValueExW(
            hkey,
            val.as_ptr(),
            std::ptr::null(),
            &mut kind,
            buf.as_mut_ptr() as *mut u8,
            &mut len,
        );
        RegCloseKey(hkey);
        // REG_SZ = 1，REG_EXPAND_SZ = 2
        if ret != 0 || (kind != REG_SZ && kind != 2) {
            return None;
        }
        let units = (len as usize) / 2;
        let units = units.min(buf.len());
        let units = units.min(buf[..units].iter().position(|&c| c == 0).unwrap_or(units));
        let s = String::from_utf16_lossy(&buf[..units]);
        let s = s.trim().trim_matches('"');
        if s.is_empty() {
            None
        } else {
            Some(PathBuf::from(s))
        }
    }
}

/// 规范化后比较两条 Windows 路径（忽略大小写与斜杠方向）。
fn same_wallpaper_path(a: &Path, b: &Path) -> bool {
    fn norm(p: &Path) -> String {
        p.to_string_lossy()
            .trim()
            .trim_matches('"')
            .replace('/', "\\")
            .to_lowercase()
    }
    norm(a) == norm(b)
}

/// 开机壁纸兜底：登录阶段 Explorer 重建桌面、主题/个性化刷新或「Windows 聚焦」
/// 可能把 HKCU\Control Panel\Desktop\Wallpaper 改回系统默认；而本程序在收藏/用户
/// 选定模式下启动不主动重设壁纸，导致桌面停在系统壁纸。
/// 这里在登录后分几轮复查注册表壁纸路径与上次成功设置的路径，不一致就补设；
/// 不依赖网络下载，即使当日新图还没下下来也能保证不停在系统默认壁纸。
pub fn spawn_boot_restore_guard() {
    std::thread::spawn(|| {
        for wait in [3u64, 8, 15, 25] {
            std::thread::sleep(std::time::Duration::from_secs(wait));
            let Some(target) = last_wallpaper_path() else { continue };
            let stale = current_wallpaper_path()
                .map(|cur| !same_wallpaper_path(&cur, &target))
                .unwrap_or(true);
            if !stale {
                break;
            }
            if set_wallpaper(&target) {
                eprintln!("[info] 开机壁纸兜底：已恢复轻格壁纸 {}", target.display());
            }
        }
    });
}

/// 开机立即把系统壁纸校准为关机前那张，优先于 tray::spawn_startup_apply 执行。
/// 收藏/用户选定模式下 startup_apply 会直接 return，此处保证登录阶段 Explorer
/// 重建桌面 / 主题刷新后不会先闪成系统默认壁纸；每日壁纸模式随后照常切当日壁纸。
pub fn restore_last_wallpaper_on_boot() {
    let Some(target) = last_wallpaper_path() else {
        return;
    };
    let stale = current_wallpaper_path()
        .map(|cur| !same_wallpaper_path(&cur, &target))
        .unwrap_or(true);
    if stale {
        if set_wallpaper(&target) {
            eprintln!("[info] 开机已恢复关机前壁纸 {}", target.display());
        }
    }
}

/// 通知：与 Linux 侧 notify-send 对齐，所有通知都用 Windows 系统托盘气泡呈现。
/// 气泡文字大小由系统通知样式决定，应用不干预，也不弹控制台窗。
pub fn notify(title: &str, body: &str) {
    let _ = notify_progress(title, body, 0, 0);
}

/// 带进度的通知：Windows 系统气泡无进度条，复用托盘已注册的 (hWnd, uID=1)，
/// 用 NIM_MODIFY + NIF_INFO 弹出/替换气泡，与 Linux 的 gdbus 替换 id 行为对齐。
pub fn notify_progress(title: &str, body: &str, _percent: u32, _replaces_id: u32) -> Option<u32> {
    let hwnd = TRAY_HWND.load(Ordering::Relaxed) as HWND;
    if hwnd.is_null() {
        eprintln!("[info] 托盘未就绪，跳过气泡通知: {title} - {body}");
        return None;
    }
    let mut data: NOTIFYICONDATAW = unsafe { std::mem::zeroed() };
    data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
    data.hWnd = hwnd;
    data.uID = TRAY_UID;
    // 仅 NIF_INFO：复用已注册托盘图标发送气泡，不重设回调消息（NIF_MESSAGE 未置位）
    data.uFlags = NIF_INFO;
    let t = to_wide(title);
    let b = to_wide(body);
    unsafe {
        std::ptr::copy_nonoverlapping(t.as_ptr(), data.szInfoTitle.as_mut_ptr(), t.len().min(63));
        std::ptr::copy_nonoverlapping(b.as_ptr(), data.szInfo.as_mut_ptr(), b.len().min(255));
        data.dwInfoFlags = NIIF_INFO;
        if Shell_NotifyIconW(NIM_MODIFY, &data) == 0 {
            eprintln!("[warn] 气泡通知发送失败: {title} - {body}");
            return None;
        }
    }
    eprintln!("[info] 气泡通知: {title} - {body}");
    Some(1)
}

/// 当前前台窗口是否最大化或全屏（智能暂停用）。
/// 全屏窗口需同时满足 WS_POPUP 且铺满主屏，避免把普通弹窗/菜单误判为全屏。
pub fn is_active_window_maximized() -> bool {
    unsafe {
        let hwnd = GetForegroundWindow();
        if hwnd.is_null() {
            return false;
        }
        if IsZoomed(hwnd) != 0 {
            return true;
        }
        if IsIconic(hwnd) != 0 {
            return false;
        }
        let style = GetWindowLongPtrW(hwnd, GWL_STYLE) as u32;
        if (style & WS_POPUP) == 0 {
            return false;
        }
        let mut rect: RECT = std::mem::zeroed();
        if GetWindowRect(hwnd, &mut rect) == 0 {
            return false;
        }
        (rect.right - rect.left) >= GetSystemMetrics(SM_CXSCREEN)
            && (rect.bottom - rect.top) >= GetSystemMetrics(SM_CYSCREEN)
    }
}

/// 读取 HKCU 下的 REG_DWORD 值（如系统深浅色 SystemUsesLightTheme）。
pub(crate) fn reg_read_dword(subkey: &str, value: &str) -> Option<u32> {
    let mut hkey: HKEY = std::ptr::null_mut();
    let key = to_wide(subkey);
    let val = to_wide(value);
    unsafe {
        if RegOpenKeyExW(HKEY_CURRENT_USER, key.as_ptr(), 0, KEY_READ, &mut hkey) != 0 {
            return None;
        }
        let mut kind: u32 = 0;
        let mut data: u32 = 0;
        let mut len: u32 = std::mem::size_of::<u32>() as u32;
        let ret = RegQueryValueExW(
            hkey,
            val.as_ptr(),
            std::ptr::null(),
            &mut kind,
            &mut data as *mut u32 as *mut u8,
            &mut len,
        );
        RegCloseKey(hkey);
        if ret != 0 || kind != 4 {
            None
        } else {
            Some(data)
        }
    }
}

/// 开机启动（HKCU\...\Run）：参考同仓库「轻格手写」AutoStartService，
/// 只写当前用户注册表，无需管理员权限；值为带引号的 exe 完整路径，兼容含空格目录。
const RUN_KEY_PATH: &str = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run";
const RUN_VALUE_NAME: &str = "LitheScape";

/// 当前安装/运行的品牌 exe 路径（优先当前进程 exe，便携运行同样正确）。
fn auto_start_exe() -> Option<std::path::PathBuf> {
    crate::platform::current_exe()
        .or_else(|| crate::platform::app_dir().map(|d| d.join("LitheScape.exe")))
}

/// 读取 HKCU\...\Run 下的开机启动原始值。
fn run_value() -> Option<String> {
    let mut hkey: HKEY = std::ptr::null_mut();
    let key = to_wide(RUN_KEY_PATH);
    let val = to_wide(RUN_VALUE_NAME);
    unsafe {
        if RegOpenKeyExW(HKEY_CURRENT_USER, key.as_ptr(), 0, KEY_READ, &mut hkey) != 0 {
            return None;
        }
        let mut kind: u32 = 0;
        let mut buf = [0u16; 1024];
        let mut len = (buf.len() * 2) as u32;
        let ret = RegQueryValueExW(
            hkey,
            val.as_ptr(),
            std::ptr::null(),
            &mut kind,
            buf.as_mut_ptr() as *mut u8,
            &mut len,
        );
        RegCloseKey(hkey);
        if ret != 0 || kind != REG_SZ {
            return None;
        }
        let units = (len as usize) / 2;
        Some(String::from_utf16_lossy(&buf[..units.min(buf.len())]))
    }
}

/// 开机启动是否已开启（以注册表 Run 项为准，用户在任务管理器里改也能如实反映）。
pub fn auto_start_enabled() -> bool {
    run_value().map(|s| !s.trim().is_empty()).unwrap_or(false)
}

/// 现有 Run 项是否指向当前品牌 exe 且带引号（兼容含空格路径）。
/// 旧版/手工改过路径时据此纠正，避免开机拉起旧副本或无效路径。
pub fn auto_start_configured_correctly() -> bool {
    let raw = match run_value() {
        Some(s) => s,
        None => return false,
    };
    let trimmed = raw.trim();
    if !trimmed.starts_with('"') || !trimmed.ends_with('"') || trimmed.len() < 3 {
        return false;
    }
    let unquoted = trimmed[1..trimmed.len() - 1].trim();
    let exe = match auto_start_exe() {
        Some(e) => e,
        None => return false,
    };
    let same = std::path::Path::new(unquoted)
        .canonicalize()
        .ok()
        .zip(exe.canonicalize().ok())
        .map(|(a, b)| a == b)
        .unwrap_or_else(|| {
            std::path::Path::new(unquoted).to_string_lossy().eq_ignore_ascii_case(
                &exe.to_string_lossy(),
            )
        });
    same && std::path::Path::new(unquoted).exists()
}

/// 按开关同步 HKCU\...\Run；失败静默返回 false，不影响设置保存。
pub fn auto_start_set(enabled: bool) -> bool {
    let mut hkey: HKEY = std::ptr::null_mut();
    let key = to_wide(RUN_KEY_PATH);
    let val = to_wide(RUN_VALUE_NAME);
    unsafe {
        if RegCreateKeyExW(
            HKEY_CURRENT_USER,
            key.as_ptr(),
            0,
            std::ptr::null(),
            0,
            KEY_SET_VALUE,
            std::ptr::null(),
            &mut hkey,
            std::ptr::null_mut(),
        ) != 0
        {
            return false;
        }
        let ret = if !enabled {
            RegDeleteValueW(hkey, val.as_ptr())
        } else {
            match auto_start_exe() {
                Some(exe) => {
                    let command = format!("\"{}\"", exe.display());
                    let data = to_wide(&command);
                    RegSetValueExW(
                        hkey,
                        val.as_ptr(),
                        0,
                        REG_SZ,
                        data.as_ptr() as *const u8,
                        (data.len() * 2) as u32,
                    )
                }
                None => 1,
            }
        };
        RegCloseKey(hkey);
        ret == 0
    }
}

/// 单实例锁：命名互斥体，返回 true 表示当前是唯一实例。
/// 互斥体句柄保存在静态变量里，进程存活期间不释放。
pub fn acquire_single_instance() -> bool {
    use windows_sys::Win32::Foundation::GetLastError;
    use windows_sys::Win32::System::Threading::CreateMutexW;
    static MUTEX: std::sync::OnceLock<usize> = std::sync::OnceLock::new();
    let name = to_wide(crate::platform::SINGLE_INSTANCE_MUTEX);
    let handle = unsafe { CreateMutexW(std::ptr::null(), 0, name.as_ptr()) };
    if handle.is_null() {
        return false;
    }
    let already = unsafe { GetLastError() } == 183; // ERROR_ALREADY_EXISTS
    if already {
        unsafe { windows_sys::Win32::Foundation::CloseHandle(handle) };
        return false;
    }
    let _ = MUTEX.set(handle as usize);
    true
}
