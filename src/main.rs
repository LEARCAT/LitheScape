//! LitheScape 轻格壁纸 —— deepin V25 桌面壁纸与天气应用（Rust / zbus SNI）

// Windows 正式版使用 GUI 子系统：双击运行不再弹出黑色控制台窗口；
// debug 构建保留控制台，方便 cargo run 查看 [info] 日志。
#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

mod bing;
mod config;
mod gallery;
mod platform;
mod smart_pause;
mod tray;
mod updater;
mod weather;

#[cfg(not(windows))]
use tray::{dispatch_click, BusyState, ClickSender, DbMenu, Shared, SniItem};
#[cfg(windows)]
mod tray_win;
#[cfg(windows)]
mod updater_win;
#[cfg(windows)]
use tray::{BusyState, ClickSender, Shared};
#[cfg(not(windows))]
use zbus::zvariant::ObjectPath;
#[cfg(not(windows))]
use zbus::Connection;

/// 版本号单一来源：直接取 Cargo.toml 的 version，避免多处硬编码不同步
/// （参考 LitheZones 的做法）
pub const VERSION: &str = env!("CARGO_PKG_VERSION");
/// 单实例锁：固定 DBus 名称，重复启动时由 DBus 自动拒绝第二个实例（Linux 专用）
#[cfg(not(windows))]
const SINGLE_INSTANCE_NAME: &str = "com.deepin.LitheScape";

#[cfg(not(windows))]
#[zbus::proxy(
    interface = "org.kde.StatusNotifierWatcher",
    default_service = "org.kde.StatusNotifierWatcher",
    default_path = "/StatusNotifierWatcher"
)]
trait StatusNotifierWatcher {
    fn register_status_notifier_item(&self, service: &str) -> zbus::Result<()>;
}

/// 拉起当前可执行文件的新实例（setsid 脱离会话，父进程退出后仍存活；Linux 专用）。
#[cfg(not(windows))]
fn spawn_current_binary() {
    let exe = match platform::current_exe() {
        Some(p) => p,
        None => {
            eprintln!("[warn] 自动启动失败：无法定位可执行文件");
            return;
        }
    };
    if platform::spawn_detached(&exe, &[]) {
        eprintln!("[info] 已自动启动新版: {}", exe.display());
    }
}

/// 从 deb 文件名解析版本号：lithescape_0.2.1_amd64.deb -> 0.2.1（Linux 专用）
/// 提取版本段后复用 updater::parse_version 做三段数字校验，避免非法文件名混入。
#[cfg(not(windows))]
fn version_from_deb(path: &std::path::Path) -> Option<String> {
    let name = path.file_name()?.to_str()?;
    let rest = name.strip_prefix("lithescape_")?;
    let ver = rest.split('_').next()?;
    updater::parse_version(ver).map(|_| ver.to_string())
}

/// 拉起一个脱离会话的等待助手：系统安装器装完新版后由它自动启动程序并清理缓存 deb。
#[cfg(not(windows))]
fn spawn_waiter(deb: &std::path::Path) {
    let exe = match platform::current_exe() {
        Some(p) => p,
        None => return,
    };
    let arg = deb.to_string_lossy().to_string();
    platform::spawn_detached(&exe, &["--wait-and-start", &arg]);
}

/// 最多等 15 分钟，每 2 秒查一次 dpkg 版本；新版本落地后清理缓存 deb 并自动拉起程序。
/// 用户取消安装则超时静默退出，不会留下常驻进程（Linux 专用）。
#[cfg(not(windows))]
fn wait_for_install_then_start(deb: &std::path::PathBuf) {
    let version = version_from_deb(deb);
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(900);
    while std::time::Instant::now() < deadline {
        std::thread::sleep(std::time::Duration::from_secs(2));
        if version
            .as_deref()
            .map_or(false, |v| platform::installed_version().as_deref() == Some(v))
        {
            // 给安装器的配置收尾留一点时间，避免拉起时被替换中的旧二进制影响
            std::thread::sleep(std::time::Duration::from_millis(800));
            // 安装器已读完 deb，此时清理本次缓存包
            if let Err(e) = std::fs::remove_file(deb) {
                eprintln!("[warn] 清理更新缓存失败: {e}");
            }
            platform::notify("软件更新", "安装完成，已自动启动轻格壁纸");
            spawn_current_binary();
            return;
        }
    }
    eprintln!("[info] 等待安装超时，未自动启动");
}

#[tokio::main]
async fn main() {
    let args: Vec<String> = std::env::args().collect();

    // 首次启动初始化新功能默认值（仅当配置文件不存在，绝不覆盖用户设置）。
    // 诊断/更新助手等子命令不需要写配置，跳过。
    if !args.iter().any(|a| a.starts_with("--")) {
        config::init_defaults_once();
        // Windows 开机启动：默认开启，按持久化开关同步 HKCU\...\Run 项
        // （路径失效或升级后自动纠正；用户手动关闭后尊重其选择）。
        #[cfg(windows)]
        platform::sync_auto_start();
    }

    // 命令行参数：--restore-slideshow 恢复系统壁纸轮播后退出
    if args.iter().any(|a| a == "--restore-slideshow") {
        let st = config::load_state();
        if platform::restore_slideshow(&st.original_slideshow) {
            eprintln!("[info] 已恢复系统壁纸自动更换");
        } else {
            eprintln!("[warn] 无保存的轮播配置，或恢复失败");
        }
        return;
    }

    if args.iter().any(|a| a == "--version") {
        println!("lithescape v{VERSION}");
        return;
    }

    // 样式演示：只起画廊服务并打开窗口，不注册托盘、不改壁纸、不参与单实例锁。
    // 便于验证小窗/大窗排版与浅色/深色跟随，不影响正在运行的实例。
    if args.iter().any(|a| a == "--gallery-demo") {
        let cfg = config::load_config();
        let shared = Shared {
            cfg: std::sync::Arc::new(std::sync::Mutex::new(cfg)),
            busy: BusyState::default(),
            previews: std::sync::Arc::new(std::sync::Mutex::new(Vec::new())),
            gallery_port: std::sync::Arc::new(std::sync::Mutex::new(0)),
            #[cfg(not(windows))]
            update_tx: None,
        };
        if let Ok(port) = gallery::start(shared.clone()) {
            *shared.gallery_port.lock().unwrap() = port;
            eprintln!("[info] 画廊演示服务 127.0.0.1:{port}");
            gallery::open(port, false, -1);
            std::thread::sleep(std::time::Duration::from_secs(600));
        }
        return;
    }

    // 安装等待助手：系统安装器完成安装后清理缓存 deb 并自动拉起新版（Linux 专用）。
    #[cfg(not(windows))]
    if let Some(pos) = args.iter().position(|a| a == "--wait-and-start") {
        if let Some(deb) = args.get(pos + 1) {
            wait_for_install_then_start(&std::path::PathBuf::from(deb));
        }
        return;
    }

    // 更新助手模式：旧进程已退出并释放单实例锁，这里只负责安装 + 启动新版。
    if args.iter().any(|a| a == "--apply-update") {
        #[cfg(windows)]
        {
            // Inno Setup 静默安装助手（对应 LitheTouch UpdateHelper）：
            // --apply-update <installer.exe> --wait-pid <pid> --launch <exe>
            updater_win::apply_update(&args);
        }
        #[cfg(not(windows))]
        if let Some(pos) = args.iter().position(|a| a == "--apply-update") {
            if let Some(deb) = args.get(pos + 1) {
                let path = std::path::PathBuf::from(deb);
                let (msg, outcome) = updater::apply_downloaded(&path);
                platform::notify("软件更新", &msg);
                match outcome {
                    updater::InstallOutcome::Installed => {
                        // dpkg 已真正装好：稍等收尾后立即启动新版
                        std::thread::sleep(std::time::Duration::from_millis(500));
                        spawn_current_binary();
                    }
                    updater::InstallOutcome::OpenedInstaller => {
                        // 安装器还要用户点几步，交给等待助手：装完清理缓存 deb 并自动启动
                        spawn_waiter(&path);
                    }
                    updater::InstallOutcome::Failed => {}
                }
            }
        }
        return;
    }

    // 诊断：手动跑一次更新检查，打印结果，不下载不安装。
    if args.iter().any(|a| a == "--check-update") {
        match updater::startup_hint(VERSION) {
            Some(msg) => println!("需要更新：{msg}"),
            None => println!("当前已是最新版本 v{VERSION}，无需更新"),
        }
        return;
    }

    // Linux DBus 菜单点击与更新包回传 channel；Windows 走 Win32 托盘消息循环，
    // 更新由独立助手处理，无需这三条 channel（避免创建后直接丢弃的死代码）。
    #[cfg(not(windows))]
    let (click_tx, mut click_rx) = tokio::sync::mpsc::unbounded_channel::<i32>();
    #[cfg(not(windows))]
    let (update_tx, mut update_rx) = tokio::sync::mpsc::unbounded_channel::<std::path::PathBuf>();
    #[cfg(not(windows))]
    let click_tx: ClickSender = std::sync::Arc::new(std::sync::Mutex::new(Some(click_tx)));

    let cfg = config::load_config();
    let shared = Shared {
        cfg: std::sync::Arc::new(std::sync::Mutex::new(cfg)),
        busy: BusyState::default(),
        previews: std::sync::Arc::new(std::sync::Mutex::new(Vec::new())),
        gallery_port: std::sync::Arc::new(std::sync::Mutex::new(0)),
        #[cfg(not(windows))]
        update_tx: Some(update_tx),
    };

    // 启动本地画廊服务（127.0.0.1 随机端口），供「壁纸预览」打开大图
    match gallery::start(shared.clone()) {
        Ok(port) => {
            if let Ok(mut p) = shared.gallery_port.lock() {
                *p = port;
            }
            eprintln!("[info] 画廊服务已启动于 127.0.0.1:{port}");
        }
        Err(e) => eprintln!("[warn] 画廊服务启动失败: {e}"),
    }

    // 禁用 deepin 系统自带的壁纸自动更换，避免与轻格壁纸冲突
    {
        let original = platform::disable_system_slideshow();
        if !original.is_empty() {
            let mut st = config::load_state();
            st.original_slideshow = original;
            config::save_state(&st);
            eprintln!(
                "[info] 已禁用系统壁纸自动更换（原配置已保存，可用 --restore-slideshow 恢复）"
            );
        }
    }

    // D-Bus 会话必须活到主循环结束：SNI 对象服务器、单实例锁与 SNI 服务名都
    // 依附于这个 Connection，一旦 drop，dock 侧注册即失效（托盘图标消失）。
    // 因此绑定在 main 顶层作用域，不能放进下面的 #[cfg(not(windows))] 局部块。
    #[cfg(not(windows))]
    let session = match Connection::session().await {
        Ok(s) => s,
        Err(e) => {
            eprintln!("[error] 连接 D-Bus 会话失败: {e}");
            return;
        }
    };

    #[cfg(not(windows))]
    {
        // 单实例锁：flags=1（DO_NOT_QUEUE），若名称已被占用说明已有实例在运行，直接退出。
        // DBus RequestName 返回 1=成功, 2=已有人占用, 3=排队中。
        let name_reply: u32 = session
            .call_method(
                Some("org.freedesktop.DBus"),
                ObjectPath::try_from("/org/freedesktop/DBus").unwrap(),
                Some("org.freedesktop.DBus"),
                "RequestName",
                &(SINGLE_INSTANCE_NAME, 1u32),
            )
            .await
            .map(|r| r.body().deserialize::<u32>().unwrap_or(0))
            .unwrap_or(0);
        if name_reply == 2 {
            eprintln!("[info] 轻格壁纸已在运行，本次启动退出（避免多实例争抢状态）");
            return;
        }

        // SNI 服务名要求唯一，通常用 org.kde.StatusNotifierItem-<pid>
        let service_name = format!("org.kde.StatusNotifierItem-{}", std::process::id());
        if let Err(e) = session
            .call_method(
                Some("org.freedesktop.DBus"),
                ObjectPath::try_from("/org/freedesktop/DBus").unwrap(),
                Some("org.freedesktop.DBus"),
                "RequestName",
                &(service_name.as_str(), 0u32),
            )
            .await
        {
            eprintln!("[warn] 注册 SNI 服务名失败: {e}");
        }

        // 注册两个对象：托盘图标 + 菜单
        let item_path = ObjectPath::try_from("/StatusNotifierItem").unwrap();
        let menu_path = ObjectPath::try_from("/Menu").unwrap();
        if let Err(e) = session
            .object_server()
            .at(item_path.clone(), SniItem::new(click_tx.clone()))
            .await
        {
            eprintln!("[warn] 注册托盘对象失败: {e}");
        }
        if let Err(e) = session.object_server().at(menu_path, DbMenu::new(click_tx)).await {
            eprintln!("[warn] 注册菜单对象失败: {e}");
        }

        // 通知 watcher（deepin 的 dock 实现了它）
        match StatusNotifierWatcherProxy::new(&session).await {
            Ok(proxy) => {
                if let Err(e) = proxy.register_status_notifier_item(&service_name).await {
                    eprintln!("[warn] 注册托盘失败: {e}");
                }
            }
            Err(e) => eprintln!("[warn] 找不到 StatusNotifierWatcher: {e}"),
        }
    }
    #[cfg(windows)]
    {
        // 单实例锁：命名互斥体，已有实例运行时直接退出。
        if !platform::win::acquire_single_instance() {
            eprintln!("[info] 轻格壁纸已在运行，本次启动退出（避免多实例争抢状态）");
            return;
        }
    }

    // 开机时把收藏轮播的计时基准对齐到「当前实际壁纸 + 当前时刻」。
    // 否则关机/休眠的时长会被算进间隔，轮播线程开机一启动就误判到期，
    // 立刻把壁纸切成旧基准指向的收藏，随后又被用户/启动逻辑纠正回来，
    // 表现为「开机壁纸闪一下又变回去」。从本次启动重新计时即可避免。
    platform::sync_rotation_baseline(&config::load_state().last_date);

    // 开机无条件校准 DDE 恢复表为上次壁纸：新壁纸若还没下载下来，
    // DDE 按恢复表恢复时也必须拿到上次那张，绝不闪成系统默认壁纸。
    // 必须在 spawn_startup_apply（会尝试下载+切换）之前跑，先清掉历史脏记录。
    platform::calibrate_restore_on_boot();

    // 天气浮层：后台确保有一次 IP 定位（仅当配置为空且允许自动定位时），
    // 再按需拉起画廊 Qt 进程并显示浮层。网络操作放后台线程，不阻塞托盘注册。
    {
        let port = shared.gallery_port.lock().map(|p| *p).unwrap_or(0);
        std::thread::spawn(move || {
            // 0.2.81：城市定位开关关闭后不再 IP 自动定位，保留用户手动选择的城市。
            let cfg = if config::load_prefs().city_auto {
                weather::ensure_location()
            } else {
                config::load_weather()
            };
            if cfg.enabled && port != 0 {
                crate::gallery::open_weather(port);
            }
        });
    }

    tray::spawn_preview_loader(shared.clone());
    // 启动即切每日壁纸（后台线程，不阻塞托盘）
    tray::spawn_startup_apply(shared.clone());
    // 开机壁纸兜底：DDE 启动稳定后复查脏恢复表并补设，防止桌面停在系统默认壁纸
    platform::spawn_boot_restore_guard();
    tray::spawn_periodic(shared.clone());
    tray::spawn_favorite_rotation(shared.clone());
    // 智能暂停：窗口最大化时暂停轮换，常驻检测。
    crate::smart_pause::spawn_smart_pause();
    // 「登录时」：只在软件启动后切一次收藏壁纸。
    tray::spawn_login_favorite_apply();

    // 启动时静默检查一次更新：只有发现新版本才弹系统通知，
    // 已是最新或网络不可达都不提示。放在独立线程，不阻塞托盘启动。
    // Windows 与 Linux 行为一致（子进程静默启动，不会弹控制台黑窗）。
    tokio::task::spawn_blocking(|| {
        if let Some(hint) = updater::startup_hint(VERSION) {
            platform::notify("软件更新", &hint);
        }
    });

    eprintln!("[info] 轻格壁纸托盘已启动 v{VERSION}");

    // 主循环：菜单点击、更新包下载完成与 Ctrl+C 一起处理。
    // 点击处理在独立 tokio 任务里同步派发，DBus 回调早已返回，
    // 因此即使壁纸下载/命令执行卡住，也不会阻塞 SNI 连接、不会拖累托盘。
    #[cfg(not(windows))]
    let mut pending_update: Option<std::path::PathBuf> = None;
    #[cfg(not(windows))]
    loop {
        tokio::select! {
            Some(id) = click_rx.recv() => {
                let s = shared.clone();
                tokio::task::spawn_blocking(move || dispatch_click(&s, id));
            }
            Some(deb) = update_rx.recv() => {
                eprintln!("[info] 更新包已下载，退出旧版后安装: {}", deb.display());
                pending_update = Some(deb);
                break;
            }
            _ = tokio::signal::ctrl_c() => {
                eprintln!("[info] 收到退出信号");
                break;
            }
        }
    }
    #[cfg(windows)]
    {
        // Windows 用 Win32 托盘消息循环；菜单点击直接派发到同一个 dispatch_click。
        // 更新包下载完成后由 updater 的后台线程启动独立助手，不再走主循环 pending_update。
        tray_win::run_tray(shared.clone());
    }

    // 主循环退出（Ctrl+C / 软件更新）：同样通知 Qt 子进程连同桌面天气卡片
    // 一起退出。更新场景由助手装完再拉起新版、新版重新 spawn 卡片；这里若
    // 不通知，旧卡片会滞留到看门狗 40 秒后自杀，与新卡片短暂重叠。
    gallery::quit_qt_gallery();

    // 本进程已准备退出、单实例锁即将释放；现在拉起独立助手安装更新包。
    // 助手装完再启动新版，全程不会与旧实例争抢单实例锁。
    #[cfg(not(windows))]
    if let Some(deb) = pending_update {
        let exe = platform::current_exe()
            .unwrap_or_else(|| std::path::PathBuf::from("/usr/bin/lithescape"));
        let arg = deb.to_string_lossy().to_string();
        platform::spawn_detached(&exe, &["--apply-update", &arg]);
        eprintln!("[info] 已拉起更新助手: {}", deb.display());
    }
}

#[cfg(all(test, not(windows)))]
mod tests {
    use super::*;

    #[test]
    fn deb_version_parsing() {
        assert_eq!(
            version_from_deb(std::path::Path::new(
                "/home/user/.cache/lithescape/lithescape_0.2.1_amd64.deb"
            )),
            Some("0.2.1".to_string())
        );
        assert_eq!(
            version_from_deb(std::path::Path::new("/tmp/lithescape_1.10.0_amd64.deb")),
            Some("1.10.0".to_string())
        );
        assert_eq!(version_from_deb(std::path::Path::new("/tmp/other.deb")), None);
    }
}
