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
    LoadIconW, LoadImageW, PostMessageW, SetForegroundWindow, SetWindowLongPtrW,
    RegisterClassExW, TrackPopupMenu, TranslateMessage, WNDCLASSEXW,
    HICON, HMENU, IDI_APPLICATION, IMAGE_ICON, LR_LOADFROMFILE, MSG, MF_STRING,
    TPM_LEFTALIGN, TPM_RETURNCMD, TPM_RIGHTBUTTON,
    WM_DESTROY, WM_LBUTTONUP, WM_MBUTTONUP, WM_NULL, WM_QUIT, WM_RBUTTONUP,
};

use crate::platform::win::{to_wide, TRAY_UID};
use crate::tray::{
    dispatch_click, Shared, ID_FAVORITES, ID_NOW, ID_PREVIEW, ID_QUIT, ID_SETTINGS, ID_TOGGLE,
    ID_UPDATE,
};

/// 与 WM_APP + 1 一致；仅用于托盘图标回调消息。
const WM_TRAYICON: u32 = 0x8000 + 1;

/// 窗口过程里用到的共享状态（通过 CreateWindowExW 的 lpCreateParams 传入，
/// 存到窗口用户数据 GWLP_USERDATA，WM_TRAYICON 时取出）。
struct TrayCtx {
    shared: Shared,
}

/// 加载应用图标（安装目录 lithescape.ico，与 icon.svg 同源）；缺失时回退系统默认图标。
fn load_app_icon() -> HICON {
    let path = crate::platform::app_dir()
        .map(|d| d.join("lithescape.ico"))
        .unwrap_or_default();
    if path.is_file() {
        let w = to_wide(&path);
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
            if ev == WM_RBUTTONUP || ev == WM_LBUTTONUP || ev == WM_MBUTTONUP {
                let ptr = GetWindowLongPtrW(hwnd, GWLP_USERDATA) as *mut TrayCtx;
                if !ptr.is_null() {
                    let ctx = &*ptr;
                    // 与 Linux SNI 一致：左键切换画廊、中键打开功能设置、右键弹菜单。
                    let id = if ev == WM_LBUTTONUP {
                        ID_TOGGLE
                    } else if ev == WM_MBUTTONUP {
                        ID_SETTINGS
                    } else {
                        show_menu(hwnd)
                    };
                    if id != 0 {
                        let shared = ctx.shared.clone();
                        std::thread::spawn(move || dispatch_click(&shared, id));
                    }
                }
            }
            0
        }
        WM_DESTROY => {
            remove_tray_icon(hwnd);
            0
        }
        _ => DefWindowProcW(hwnd, msg, wparam, lparam),
    }
}

/// 弹出右键菜单，返回用户选中的菜单 id（0 表示取消）。
unsafe fn show_menu(hwnd: HWND) -> i32 {
    let menu: HMENU = CreatePopupMenu();
    if menu.is_null() {
        return 0;
    }
    let items: &[(i32, &str)] = &[
        (ID_NOW, "每日壁纸"),
        (ID_PREVIEW, "壁纸画廊"),
        (ID_FAVORITES, "壁纸收藏"),
        (ID_SETTINGS, "功能设置"),
        (ID_UPDATE, "软件更新"),
        (ID_QUIT, "退出软件"),
    ];
    for &(id, label) in items {
        let text = to_wide(label);
        AppendMenuW(menu, MF_STRING, id as usize, text.as_ptr());
    }
    let mut pt = windows_sys::Win32::Foundation::POINT { x: 0, y: 0 };
    GetCursorPos(&mut pt);
    // 先 SetForegroundWindow 让菜单在失焦时正常收起（Windows 托盘菜单经典要求）。
    SetForegroundWindow(hwnd);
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
    // Windows 托盘菜单经典要求：菜单关闭后给隐藏窗口发一个 WM_NULL，
    // 否则下次右键点击时菜单可能收不起来。
    PostMessageW(hwnd, WM_NULL, 0, 0);
    cmd
}

/// 从托盘删除通知图标（必须带 hWnd 与 uID，否则图标会残留在任务栏）。
unsafe fn remove_tray_icon(hwnd: HWND) {
    let mut data: NOTIFYICONDATAW = std::mem::zeroed();
    data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
    data.hWnd = hwnd;
    data.uID = TRAY_UID;
    Shell_NotifyIconW(NIM_DELETE, &data);
}

/// 运行 Windows 托盘消息循环（阻塞直到 WM_QUIT / 退出菜单）。
pub fn run_tray(shared: Shared) {
    let class_name = to_wide("LitheScapeTrayClass");
    let title = to_wide("LitheScape");
    unsafe {
        let hinstance: HINSTANCE = GetModuleHandleW(std::ptr::null());
        let icon = load_app_icon();
        let mut wc: WNDCLASSEXW = std::mem::zeroed();
        wc.cbSize = std::mem::size_of::<WNDCLASSEXW>() as u32;
        wc.lpfnWndProc = Some(wnd_proc);
        wc.hInstance = hinstance;
        wc.hIcon = icon;
        wc.hCursor = std::ptr::null_mut();
        wc.lpszClassName = class_name.as_ptr();
        RegisterClassExW(&wc);

        let mut ctx = Box::new(TrayCtx { shared: shared.clone() });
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
        crate::platform::win::TRAY_HWND.store(hwnd as usize, std::sync::atomic::Ordering::Relaxed);
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, &mut *ctx as *mut TrayCtx as isize);

        // 注册通知图标：复用窗口类图标（IDI_APPLICATION 兜底），避免重复加载。
        let mut data: NOTIFYICONDATAW = std::mem::zeroed();
        data.cbSize = std::mem::size_of::<NOTIFYICONDATAW>() as u32;
        data.hWnd = hwnd;
        data.uID = TRAY_UID;
        data.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP;
        data.uCallbackMessage = WM_TRAYICON;
        data.hIcon = icon;
        let tip = to_wide("轻格壁纸 LitheScape");
        std::ptr::copy_nonoverlapping(tip.as_ptr(), data.szTip.as_mut_ptr(), tip.len().min(128));
        if Shell_NotifyIconW(NIM_ADD, &data) == 0 {
            eprintln!("[warn] 注册托盘图标失败");
        }

        let mut msg: MSG = std::mem::zeroed();
        while GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0) > 0 {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        // WM_QUIT 不经过 WndProc，这里显式清理托盘图标，避免留下幽灵图标。
        remove_tray_icon(hwnd);
        crate::platform::win::TRAY_HWND.store(0, std::sync::atomic::Ordering::Relaxed);
        // TrayCtx 持有 shared，须存活到消息循环结束
        drop(ctx);
    }
}

/// 请求托盘退出（可从任意线程调用：向托盘窗口线程投递 WM_QUIT）。
pub fn request_quit() {
    let hwnd = crate::platform::win::TRAY_HWND.load(std::sync::atomic::Ordering::Relaxed) as HWND;
    if !hwnd.is_null() {
        unsafe { PostMessageW(hwnd, WM_QUIT, 0, 0) };
    }
}
