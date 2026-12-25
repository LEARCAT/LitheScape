//! Windows 平台实现：壁纸、通知、智能暂停、安装版本读取。
//! 托盘（Shell_NotifyIcon）单独放在 tray_win.rs。

use std::ffi::{c_void, OsStr};
use std::os::windows::ffi::OsStrExt;
use std::path::Path;
use windows_sys::Win32::Storage::FileSystem::{
    GetFileVersionInfoSizeW, GetFileVersionInfoW, VerQueryValueW,
};
use windows_sys::Win32::System::Registry::{
    RegCloseKey, RegOpenKeyExW, RegQueryValueExW, HKEY, HKEY_CURRENT_USER, KEY_READ,
};
use windows_sys::Win32::UI::Shell::{
    Shell_NotifyIconW, NIF_INFO, NIM_ADD, NIM_MODIFY, NOTIFYICONDATAW,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    MessageBoxW, SystemParametersInfoW, MB_ICONINFORMATION, SPIF_SENDCHANGE,
    SPIF_UPDATEINIFILE, SPI_SETDESKWALLPAPER,
};

/// 将 Rust 字符串转成 Windows 需要的 UTF-16（尾部补 0）。
pub(crate) fn to_wide<S: AsRef<OsStr>>(s: S) -> Vec<u16> {
    s.as_ref().encode_wide().chain(std::iter::once(0)).collect()
}

/// 设置系统壁纸：SPI_SETDESKWALLPAPER 支持 JPG/PNG，写入注册表并广播变更。
/// Windows 壁纸实际由 gallery 前端经 Qt/PowerShell 写入，本封装保留为平台能力
/// 与跨端断言锚点（SPI_SETDESKWALLPAPER），暂未从 Rust 侧直接调用。
#[allow(dead_code)]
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
    ok != 0
}

/// 通知：优先用 Shell_NotifyIconW 的气泡通知（NIF_INFO），无窗口时降级为不阻塞的
/// MessageBox（仅在显式更新提示等场景极少触发）。这里用气泡，静默且不抢焦点。
pub fn notify(title: &str, body: &str) {
    let _ = notify_progress(title, body, 0, 0);
}

/// 带进度的通知：Windows 气泡无进度条，只复用 replaces_id 作为同 id 替换。
pub fn notify_progress(title: &str, body: &str, _percent: u32, replaces_id: u32) -> Option<u32> {
    let id = if replaces_id == 0 { 1 } else { replaces_id };
    let mut data: NOTIFYICONDATAW = unsafe { std::mem::zeroed() };
    data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
    data.uFlags = NIF_INFO;
    data.uID = id;
    // 与托盘窗口共享的消息 id（tray_win.rs 里注册），这里只发气泡不依赖回调。
    data.uCallbackMessage = 0x0400 + 1;
    let t = to_wide(title);
    let b = to_wide(body);
    unsafe {
        std::ptr::copy_nonoverlapping(t.as_ptr(), data.szInfoTitle.as_mut_ptr(), t.len().min(64));
        std::ptr::copy_nonoverlapping(b.as_ptr(), data.szInfo.as_mut_ptr(), b.len().min(256));
        data.dwInfoFlags = MB_ICONINFORMATION;
        // 先 NIM_ADD 确保图标存在，再 NIM_MODIFY 显示气泡。
        let _ = Shell_NotifyIconW(NIM_ADD, &data);
        Shell_NotifyIconW(NIM_MODIFY, &data);
    }
    Some(id)
}

/// 读取安装版本：优先取安装目录 LitheScape.exe 的文件版本资源，
/// 回退到 %LOCALAPPDATA%\LitheScape\installed_version 文本。
pub fn installed_version() -> Option<String> {
    let exe = crate::platform::local_appdata_path().join("Programs/LitheScape/LitheScape.exe");
    let wide = to_wide(&exe);
    unsafe {
        let size = GetFileVersionInfoSizeW(wide.as_ptr(), std::ptr::null_mut());
        if size == 0 {
            return fallback_version();
        }
        let mut buf = vec![0u8; size as usize];
        if GetFileVersionInfoW(
            wide.as_ptr(),
            0,
            size,
            buf.as_mut_ptr() as *mut c_void,
        ) == 0 {
            return fallback_version();
        }
        let sub = to_wide(r"\StringFileInfo\040904B0\ProductVersion");
        let mut ptr: *mut c_void = std::ptr::null_mut();
        let mut len: u32 = 0;
        if VerQueryValueW(buf.as_ptr() as *const c_void, sub.as_ptr(), &mut ptr, &mut len) != 0
            && !ptr.is_null() && len > 0
        {
            let slice = std::slice::from_raw_parts(ptr as *const u16, len as usize);
            let s = String::from_utf16_lossy(slice).trim().to_string();
            if !s.is_empty() {
                return Some(s);
            }
        }
    }
    fallback_version()
}

fn fallback_version() -> Option<String> {
    let p = crate::platform::state_dir().join("installed_version");
    std::fs::read_to_string(p).ok().map(|s| s.trim().to_string()).filter(|s| !s.is_empty())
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

/// 极简错误提示（仅用于无法继续的致命错误）。
#[allow(dead_code)]
pub(crate) fn alert(title: &str, body: &str) {
    let t = to_wide(title);
    let b = to_wide(body);
    unsafe {
        MessageBoxW(std::ptr::null_mut(), b.as_ptr(), t.as_ptr(), MB_ICONINFORMATION);
    }
}
