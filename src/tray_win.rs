//! Windows 托盘：Win32 隐藏消息窗口 + Shell_NotifyIcon + 右键菜单。
//!
//! 菜单项与 Linux SNI（tray.rs）完全一一对应，点击后投递同一个菜单 id 给
//! tray::dispatch_click，保证两端功能与行为一致。

use std::ffi::c_void;
use windows_sys::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, WPARAM};
use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
use windows_sys::Win32::UI::Shell::{
    Shell_NotifyIconW, NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NOTIFYICONDATAW,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyMenu,
    DispatchMessageW, GetCursorPos, GetMessageW, GetWindowLongPtrW, GWLP_USERDATA,
    LoadIconW, LoadImageW, PostQuitMessage, SetWindowLongPtrW,
    RegisterClassExW, TrackPopupMenu, TranslateMessage, WNDCLASSEXW,
    CS_HREDRAW, CS_VREDRAW, HICON, HMENU, IDI_APPLICATION, IMAGE_ICON,
    LR_LOADFROMFILE, MSG, MF_STRING,
    TPM_LEFTALIGN, TPM_RETURNCMD, TPM_RIGHTBUTTON, WM_APP,
    WM_DESTROY, WM_RBUTTONUP, WM_LBUTTONUP,
};

use crate::tray::{dispatch_click, Shared};

const WM_TRAYICON: u32 = WM_APP + 1;
const TRAY_UID: u32 = 1;

// 与 tray.rs 的菜单 ID 保持一致
const ID_NOW: usize = 1;
const ID_UPDATE: usize = 8;
const ID_QUIT: usize = 9;
const ID_PREVIEW: usize = 10;
const ID_FAVORITES: usize = 11;
const ID_SETTINGS: usize = 12;
const ID_TOGGLE: usize = 13;

/// 窗口过程里用到的共享状态（通过 CreateWindowExW 的 lpCreateParams 传入，
/// 存到窗口用户数据 GWLP_USERDATA，WM_TRAYICON 时取出）。
struct TrayCtx {
    shared: Shared,
    hwnd: HWND,
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

/// 加载应用图标（安装目录 lithescape.ico，与 icon.svg 同源）；缺失时回退系统默认图标。
fn load_app_icon() -> HICON {
    let path = crate::platform::app_dir()
        .map(|d| d.join("lithescape.ico"))
        .unwrap_or_default();
    if path.is_file() {
        let w = crate::platform::win::to_wide(&path);
        let h = unsafe {
            LoadImageW(
                std::ptr::null_mut(),
                w.as_ptr(),
                IMAGE_ICON,
                16,
                16,
                LR_LOADFROMFILE,
            )
        };
        if !h.is_null() {
            return h;
        }
    }
    unsafe { LoadIconW(std::ptr::null_mut(), IDI_APPLICATION as *const u16) }
}

unsafe extern "system" fn wnd_proc(
    hwnd: HWND,
    msg: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    match msg {
        WM_TRAYICON => {
            let ev = lparam as u32;
            if ev == WM_RBUTTONUP || ev == WM_LBUTTONUP {
                let ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *mut TrayCtx;
                if !ptr.is_null() {
                    let ctx = &*ptr;
                    let id = if ev == WM_LBUTTONUP {
                        ID_TOGGLE
                    } else {
                        show_menu(hwnd)
                    };
                    if id != 0 {
                        let shared = ctx.shared.clone();
                        std::thread::spawn(move || dispatch_click(&shared, id as i32));
                    }
                }
            }
            0
        }
        WM_DESTROY => {
            let mut data: NOTIFYICONDATAW = std::mem::zeroed();
            data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
            data.uID = TRAY_UID;
            Shell_NotifyIconW(NIM_DELETE, &data);
            PostQuitMessage(0);
            0
        }
        _ => DefWindowProcW(hwnd, msg, wparam, lparam),
    }
}

/// 弹出右键菜单，返回用户选中的菜单 id（0 表示取消）。
unsafe fn show_menu(hwnd: HWND) -> usize {
    let menu: HMENU = CreatePopupMenu();
    if menu.is_null() {
        return 0;
    }
    let items: &[(usize, &str)] = &[
        (ID_NOW, "立即更换壁纸"),
        (ID_PREVIEW, "壁纸画廊"),
        (ID_FAVORITES, "壁纸收藏"),
        (ID_SETTINGS, "功能设置"),
        (ID_UPDATE, "软件更新"),
        (ID_QUIT, "退出"),
    ];
    for &(id, label) in items {
        let text = wide(label);
        AppendMenuW(menu, MF_STRING, id, text.as_ptr());
    }
    let mut pt = windows_sys::Win32::Foundation::POINT { x: 0, y: 0 };
    GetCursorPos(&mut pt);
    // 先 SetForegroundWindow 让菜单在失焦时正常收起（Windows 托盘菜单经典要求）。
    windows_sys::Win32::UI::WindowsAndMessaging::SetForegroundWindow(hwnd);
    let cmd = TrackPopupMenu(
        menu,
        TPM_RETURNCMD | TPM_LEFTALIGN | TPM_RIGHTBUTTON,
        pt.x,
        pt.y,
        0,
        hwnd,
        std::ptr::null(),
    );
    DestroyMenu(menu);
    cmd as usize
}

/// 运行 Windows 托盘消息循环（阻塞直到 WM_QUIT / 退出菜单）。
pub fn run_tray(shared: Shared) {
    let class_name = wide("LitheScapeTrayClass");
    let title = wide("LitheScape");
    unsafe {
        let hinstance: HINSTANCE = GetModuleHandleW(std::ptr::null());
        let mut wc: WNDCLASSEXW = std::mem::zeroed();
        wc.cbSize = std::mem::size_of::<WNDCLASSEXW>() as u32;
        wc.style = CS_HREDRAW | CS_VREDRAW;
        wc.lpfnWndProc = Some(wnd_proc);
        wc.hInstance = hinstance;
        wc.hIcon = load_app_icon();
        wc.hCursor = std::ptr::null_mut();
        wc.lpszClassName = class_name.as_ptr();
        RegisterClassExW(&wc);

        let mut ctx = Box::new(TrayCtx {
            shared: shared.clone(),
            hwnd: std::ptr::null_mut(),
        });
        let hwnd = CreateWindowExW(
            0,
            class_name.as_ptr(),
            title.as_ptr(),
            0,
            0,
            0,
            0,
            0,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            hinstance,
            &mut *ctx as *mut TrayCtx as *mut c_void,
        );
        if hwnd.is_null() {
            eprintln!("[error] 创建托盘窗口失败");
            return;
        }
        ctx.hwnd = hwnd;
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, &mut *ctx as *mut TrayCtx as isize);

        // 注册通知图标：图标用程序自带 exe 图标（IDI_APPLICATION 兜底）。
        let mut data: NOTIFYICONDATAW = std::mem::zeroed();
        data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
        data.hWnd = hwnd;
        data.uID = TRAY_UID;
        data.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP;
        data.uCallbackMessage = WM_TRAYICON;
        data.hIcon = load_app_icon();
        let tip = wide("轻格壁纸 LitheScape");
        std::ptr::copy_nonoverlapping(tip.as_ptr(), data.szTip.as_mut_ptr(), tip.len().min(128));
        if Shell_NotifyIconW(NIM_ADD, &data) == 0 {
            eprintln!("[warn] 注册托盘图标失败");
        }

        let mut msg: MSG = std::mem::zeroed();
        while GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0) > 0 {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        // 保持 ctx 存活到消息循环结束（Box 在作用域末尾释放）。
        let _ = ctx.hwnd;
    }
}
