//! 智能暂停：活动窗口最大化时暂停壁纸轮换，恢复普通窗口后自动继续。
//!
//! 检测走 X11 的 _NET_ACTIVE_WINDOW / _NET_WM_STATE，
//! 不引入 x11rb 依赖（本项目当前无 X11 crate，外部 xprop 在 deepin 上稳定可用）。
//! 暂停状态放在进程内原子量里，轮播线程只读；仅在恢复时读写一次收藏轮播配置，
//! 把计时起点顺延暂停时长。

#[cfg(not(windows))]
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::time::Duration;

use crate::config::{load_fav_slideshow, load_smart_pause, save_fav_slideshow};

static PAUSED: AtomicBool = AtomicBool::new(false);
static PAUSE_START: AtomicI64 = AtomicI64::new(0);

/// 当前是否处于智能暂停状态（轮播线程读取）。
pub fn is_paused() -> bool {
    PAUSED.load(Ordering::Relaxed)
}

/// 从 `xprop -root _NET_ACTIVE_WINDOW` 的输出里取窗口 id。
#[cfg(not(windows))]
fn parse_active_window(out: &str) -> Option<String> {
    let hex = out.split('#').nth(1)?.trim().split_whitespace().next()?;
    if hex.starts_with("0x") && hex.len() > 2 {
        Some(hex.to_string())
    } else {
        None
    }
}

/// 读取当前活动窗口的 _NET_WM_STATE 文本。
#[cfg(not(windows))]
fn active_window_state() -> Option<String> {
    let out = Command::new("xprop")
        .args(["-root", "_NET_ACTIVE_WINDOW"])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let text = String::from_utf8_lossy(&out.stdout).to_string();
    let win = parse_active_window(&text)?;
    let out = Command::new("xprop")
        .args(["-id", &win, "_NET_WM_STATE"])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    Some(String::from_utf8_lossy(&out.stdout).to_string())
}

/// xprop 的 _NET_WM_STATE 属性是否表示最大化或全屏（纯函数，便于单测）。
fn is_maximized_state(props: &str) -> bool {
    props.contains("_NET_WM_STATE_MAXIMIZED_HORZ")
        || props.contains("_NET_WM_STATE_MAXIMIZED_VERT")
        || props.contains("_NET_WM_STATE_FULLSCREEN")
}

/// 当前活动窗口是否最大化（全屏也视为最大化）。
/// Windows 直接走 Win32 实现；Linux 由 active_window_state + is_maximized_state 判定。
#[cfg(windows)]
pub fn detect() -> bool {
    crate::platform::win::is_active_window_maximized()
}

#[cfg(not(windows))]
pub fn detect() -> bool {
    active_window_state().map(|props| is_maximized_state(&props)).unwrap_or(false)
}

/// 切换暂停状态。恢复时把收藏轮播的计时起点往后推同样的时长，
/// 避免暂停了 20 分钟后一恢复就立刻连切一张。
fn set_paused(paused: bool, reason: &str) {
    if paused == PAUSED.load(Ordering::Relaxed) {
        return;
    }
    let now = chrono::Local::now().timestamp();
    if paused {
        PAUSE_START.store(now, Ordering::Relaxed);
        PAUSED.store(true, Ordering::Relaxed);
        eprintln!("[info] 智能暂停：{reason}，壁纸轮换已暂停");
        return;
    }
    let started = PAUSE_START.load(Ordering::Relaxed);
    PAUSED.store(false, Ordering::Relaxed);
    PAUSE_START.store(0, Ordering::Relaxed);
    if started > 0 {
        let mut cfg = load_fav_slideshow();
        if let Ok(last) = cfg.last_switch.parse::<i64>() {
            // last > started 说明暂停期间用户改过间隔（/favcfg/set 已重置基准），
            // 此时不再重复补偿。
            if last > 0 && last <= started {
                cfg.last_switch = (last + (now - started).max(0)).to_string();
                save_fav_slideshow(&cfg);
            }
        }
    }
    eprintln!("[info] 智能暂停：{reason}，壁纸轮换已恢复");
}

/// 手动清除暂停（关闭功能时立即调用，不必等下一轮检测）。
pub fn clear_pause() {
    // set_paused 内部已对「状态未变」早退，无需再查一次（也消除 TOCTOU 窗口）。
    set_paused(false, "功能已关闭");
}

/// 常驻检测线程，每 2 秒检查一次。关闭功能时立即清除暂停状态。
pub fn spawn_smart_pause() {
    std::thread::spawn(|| loop {
        std::thread::sleep(Duration::from_secs(2));
        let cfg = load_smart_pause();
        if !cfg.enabled {
            clear_pause();
            continue;
        }
        // set_paused 自带幂等早退，直接按检测结果调用即可。
        if detect() {
            set_paused(true, "窗口最大化");
        } else {
            set_paused(false, "窗口已恢复");
        }
    });
}

#[cfg(all(test, not(windows)))]
mod tests {
    use super::{is_maximized_state, parse_active_window};

    #[test]
    fn parse_window_and_maximized_state() {
        let root = "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x440000b\n";
        assert_eq!(parse_active_window(root).as_deref(), Some("0x440000b"));
        assert_eq!(parse_active_window("no window here"), None);
        // 最大化（横/竖任一）或全屏都算暂停条件
        for state in [
            "_NET_WM_STATE(ATOM) = _NET_WM_STATE_MAXIMIZED_HORZ, _NET_WM_STATE_MAXIMIZED_VERT\n",
            "_NET_WM_STATE(ATOM) = _NET_WM_STATE_MAXIMIZED_VERT\n",
            "_NET_WM_STATE(ATOM) = _NET_WM_STATE_FULLSCREEN\n",
        ] {
            assert!(is_maximized_state(state), "应判定为最大化/全屏: {state:?}");
        }
        for normal in [
            "_NET_WM_STATE(ATOM) = _NET_WM_STATE_FOCUSED\n",
            "_NET_WM_STATE(ATOM) = _NET_WM_STATE_HIDDEN\n",
            "",
        ] {
            assert!(!is_maximized_state(normal), "不应判定为最大化: {normal:?}");
        }
    }

    #[test]
    fn default_disabled() {
        let c = crate::config::SmartPause::default();
        assert!(!c.enabled);
    }
}
