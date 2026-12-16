//! 大图画廊：本地回环 HTTP 服务 + PyQt5 原生窗口
//!
//! 后端只监听 127.0.0.1，提供数据/图片/设壁纸/收藏等接口；前端是内嵌的 PyQt5
//! 脚本释放到缓存目录后以独立进程常驻，通过本地 TCP 控制端口接收显示命令。
//! 原生窗口不属于浏览器进程：不进浏览器 dock、关浏览器不受影响、唤回毫秒级。

use crate::bing;
use crate::config::cache_dir;
use crate::tray::{PreviewItem, Shared};
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// 系统主题查询结果带 15 秒短缓存：gsettings 单次约 70ms，
/// 画廊每次请求数据都同步查一次会明显拖慢弹出；短 TTL 仍允许切换主题后自动跟随。
static DARK_VALUE: AtomicBool = AtomicBool::new(false);
static DARK_CHECKED_AT: AtomicI64 = AtomicI64::new(0);

/// 历史归档与收藏列表按文件戳缓存：数据接口和内嵌图片每次请求都要解析这两个 JSON，
/// 原实现重复读盘 + 反序列化。文件被改动（mtime/大小变化）时缓存自动失效。
type Stamp = (i64, u64);
type ItemCache = Mutex<(Stamp, Vec<crate::config::HistoryItem>)>;
static HISTORY_CACHE: OnceLock<ItemCache> = OnceLock::new();
static FAVORITES_CACHE: OnceLock<ItemCache> = OnceLock::new();

/// PyQt5 画廊窗口控制端口（仅本地回环）。Python 端 QTcpServer 监听此端口。
const QT_CTRL_PORT: u16 = 28765;

/// 内嵌的 PyQt5 画廊脚本，运行时释放到缓存目录。
const QT_GALLERY_SCRIPT: &str = include_str!("gallery_qt.py");

fn unix_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn unix_millis() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

/// 文件戳：修改时间（纳秒）+ 大小，足以识别 atomic_write 后的内容变化。
fn file_stamp(path: &Path) -> Stamp {
    match std::fs::metadata(path) {
        Ok(m) => {
            let stamp = m
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_nanos() as i64)
                .unwrap_or(0);
            (stamp, m.len())
        }
        Err(_) => (0, 0),
    }
}

fn cached_items(cache: &'static OnceLock<ItemCache>, path: &Path, load: fn() -> Vec<crate::config::HistoryItem>) -> Vec<crate::config::HistoryItem> {
    let stamp = file_stamp(path);
    let mutex = cache.get_or_init(|| Mutex::new(((0, 0), Vec::new())));
    let mut guard = mutex.lock().unwrap_or_else(|e| e.into_inner());
    if guard.0 != stamp {
        let items = load();
        *guard = (stamp, items);
    }
    guard.1.clone()
}

fn cached_history() -> Vec<crate::config::HistoryItem> {
    cached_items(&HISTORY_CACHE, &crate::config::history_path(), crate::config::load_history)
}

fn cached_favorites() -> Vec<crate::config::HistoryItem> {
    cached_items(&FAVORITES_CACHE, &crate::config::favorites_path(), crate::config::load_favorites)
}

/// 画廊大图缓存路径（按日期，避免重复下载）
fn gallery_path(meta: &crate::config::MetaInfo) -> PathBuf {
    let date = if meta.enddate.is_empty() {
        "daily"
    } else {
        &meta.enddate
    };
    cache_dir().join(format!("gallery_{}_1920x1080.jpg", date))
}

/// 缩略图小图缓存路径（640x360，与大图分开存，避免缩略图请求触发 1920x1080 下载）
fn thumb_path(meta: &crate::config::MetaInfo) -> PathBuf {
    let date = if meta.enddate.is_empty() {
        "daily"
    } else {
        &meta.enddate
    };
    cache_dir().join(format!("gallery_{}_640x360.jpg", date))
}

/// 从大图直链提取 id，拼出 1920x1080 画廊图
fn gallery_url(image_url: &str) -> String {
    if let Some(pos) = image_url.rfind('_') {
        format!("{}_1920x1080.jpg", &image_url[..pos])
    } else {
        image_url.to_string()
    }
}

/// 从大图直链提取 id，拼出 640x360 缩略图（必应标准尺寸，实测约 40KB）
fn thumb_url(image_url: &str) -> String {
    if let Some(pos) = image_url.rfind('_') {
        format!("{}_640x360.jpg", &image_url[..pos])
    } else {
        image_url.to_string()
    }
}

/// 确保画廊大图已下载（1920x1080，兼顾清晰度与加载速度）
pub fn ensure_large(item: &PreviewItem) -> Result<PathBuf, String> {
    let dest = gallery_path(&item.meta);
    if dest.exists() {
        return Ok(dest);
    }
    bing::download_image_min(&gallery_url(&item.image_url), &dest, 20_000)?;
    Ok(dest)
}

/// 确保缩略图小图已下载（640x360）；失败时由 /thumb 接口回退到大图。
pub fn ensure_thumb(item: &PreviewItem) -> Result<PathBuf, String> {
    let dest = thumb_path(&item.meta);
    if dest.exists() {
        return Ok(dest);
    }
    bing::download_image_min(&thumb_url(&item.image_url), &dest, 6_000)?;
    Ok(dest)
}

/// 本地回环服务：绑定 127.0.0.1 随机端口，在独立线程运行
pub fn start(shared: Shared) -> std::io::Result<u16> {
    let listener = TcpListener::bind("127.0.0.1:0")?;
    let port = listener.local_addr()?.port();
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            if let Ok(mut s) = stream {
                let shared = shared.clone();
                std::thread::spawn(move || handle(&mut s, &shared));
            }
        }
    });
    // 预热 PyQt5 常驻进程：import PyQt5 + 加载数据/图片约数百毫秒，
    // 放到软件启动时后台做，点托盘时只剩 show 命令，首次也能快速弹出。
    // 进程只起不显示窗口（无弹窗），完全不打扰桌面。
    std::thread::spawn(move || {
        if qt_ctrl_alive() {
            return;
        }
        // 不再延迟：软件启动后立即后台预热，确保用户点托盘时进程已就绪。
        spawn_qt_gallery(port);
    });
    Ok(port)
}

/// PyQt5 脚本释放路径（~/.cache/lithescape/gallery_qt.py，随版本更新覆盖）
fn qt_script_path() -> PathBuf {
    cache_dir()
        .parent()
        .map(|p| p.join("gallery_qt.py"))
        .unwrap_or_else(|| cache_dir().join("gallery_qt.py"))
}

/// 磁盘上的 PyQt5 脚本是否与当前内嵌版本不同（= 用户装了新版）。
/// 文件不存在时返回 false（首次启动由 ensure_qt_script 正常释放即可）。
fn qt_script_stale() -> bool {
    match std::fs::read(qt_script_path()) {
        Ok(old) => old.as_slice() != QT_GALLERY_SCRIPT.as_bytes(),
        Err(_) => false,
    }
}

/// 释放内嵌的 PyQt5 脚本到缓存目录。内容变化才重写，避免每次启动都写盘。
/// 旧进程退出由 spawn_qt_gallery 在调用本函数前完成（见 qt_script_stale 处注释）。
fn ensure_qt_script() -> Option<PathBuf> {
    let path = qt_script_path();
    if let Some(parent) = path.parent() {
        if std::fs::create_dir_all(parent).is_err() {
            return None;
        }
    }
    let want = QT_GALLERY_SCRIPT.as_bytes();
    let old = std::fs::read(&path).ok();
    if old.as_deref() != Some(want) && std::fs::write(&path, want).is_err() {
        return None;
    }
    Some(path)
}

/// 控制端口是否已有 PyQt5 画廊进程在监听（连得上即视为常驻进程存活）
fn qt_ctrl_alive() -> bool {
    TcpStream::connect(("127.0.0.1", QT_CTRL_PORT))
        .map(|_| true)
        .unwrap_or(false)
}

/// 拉起标志：只标记「正在 spawn 这一次」，进程起来后必须立即释放。
/// 旧实现成功后永久占用，导致预热进程尚未监听控制端口时，首次点击因拿不到
/// 这个标志而直接放弃（表现为第一次点托盘没反应）。
static QT_SPAWNING: AtomicBool = AtomicBool::new(false);
/// 最近一次成功拉起的时刻（毫秒）：3 秒内视为「进程正在 import PyQt5，尚未监听端口」，
/// 期间点击只等待不再重复 spawn，避免两个 Python 进程抢同一控制端口。
static QT_LAST_SPAWN_MS: AtomicI64 = AtomicI64::new(0);
const QT_SPAWN_COOLDOWN_MS: i64 = 3000;

/// 启动 PyQt5 画廊常驻进程。脚本里带 --noproxy 无关；用 python3 执行。
/// 返回 true 表示「已有进程在监听 / 正在启动中 / 本次成功拉起」；
/// 返回 false 仅表示确实拉起失败（缺 python3/pyqt5），调用方才应报错退出。
fn spawn_qt_gallery(port: u16) -> bool {
    // 版本升级检测必须先于「已有进程就返回」：旧实现把 ensure_qt_script 放在
    // spawn 分支里，旧进程还活着时 qt_ctrl_alive() 直接 return，脚本永远不更新，
    // 旧进程一直跑旧脚本。用户升级装新版后旧进程存活 → 切大小出现两个浮层卡片
    // 重叠（一大一小错开），即「切换大小出现多个卡片」的根因。
    // 这里每次启动都先比对磁盘脚本与内嵌版本，不一致就发 quit 让旧进程退出、
    // 轮询等端口释放，再由 ensure_qt_script 覆盖写新脚本。
    if qt_script_stale() {
        let _ = send_qt_cmd("quit\n");
        for _ in 0..30 {
            if !qt_ctrl_alive() {
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        let _ = ensure_qt_script();
    }
    // 已有常驻进程：无需重复拉起。
    if qt_ctrl_alive() {
        return true;
    }
    // 冷却期内：预热线程刚拉起、进程仍在加载，等待即可，别再起第二个。
    let now = unix_millis();
    let last = QT_LAST_SPAWN_MS.load(Ordering::Relaxed);
    if last > 0 && now.saturating_sub(last) < QT_SPAWN_COOLDOWN_MS {
        return true;
    }
    if QT_SPAWNING
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Relaxed)
        .is_err()
    {
        // 另一个线程正在拉起：返回 true 让调用方进入轮询等待，而不是放弃。
        return true;
    }
    let result = (|| {
        let script = match ensure_qt_script() {
            Some(s) => s,
            None => return false,
        };
        // 未来系统若切到纯 Wayland 会话（Treeland），xcb 插件需依赖 XWayland。
        // 留一条父进程日志，便于一眼判断画廊起不来是会话类型还是别的原因。
        if std::env::var("XDG_SESSION_TYPE").unwrap_or_default() == "wayland" {
            eprintln!("[warn] Wayland 会话：画廊使用 xcb 插件，需 XWayland；面板打不开请切 X11 会话");
        }
        use std::process::Stdio;
        std::process::Command::new("python3")
            .arg(&script)
            .arg(port.to_string())
            .arg(QT_CTRL_PORT.to_string())
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            // 系统升级加固：外部注入的 QT_QPA_PLATFORM_PLUGIN_PATH / QT_PLUGIN_PATH
            // 可能指向系统 Qt6 插件目录，PyQt5 加载错 ABI 的 libqxcb.so 会直接崩溃。
            .env_remove("QT_QPA_PLATFORM_PLUGIN_PATH")
            .env_remove("QT_PLUGIN_PATH")
            // deepin 会话里 QT_QPA_PLATFORM="dxcb;xcb"，但 pip 装的 PyQt5 自带
            // Qt 插件目录只有 libqxcb.so，没有 dxcb → Qt 启动即报
            // "Could not find the Qt platform plugin dxcb" 并退出，表现为
            // 开机后画廊打不开、桌面天气浮层不加载。这里显式钉死 xcb。
            .env("QT_QPA_PLATFORM", "xcb")
            .spawn()
            .is_ok()
    })();
    if result {
        QT_LAST_SPAWN_MS.store(unix_millis(), Ordering::Release);
    }
    // 无论成败都释放：进程存活与否由控制端口探测判断，不靠这个标志长期占用。
    QT_SPAWNING.store(false, Ordering::Release);
    result
}

/// 向常驻的 PyQt5 画廊发一行控制命令（show\tall / show\tfav / quit）
fn send_qt_cmd(cmd: &str) -> bool {
    let addr = format!("127.0.0.1:{QT_CTRL_PORT}");
    let mut stream = match TcpStream::connect_timeout(
        &addr.parse().unwrap(),
        Duration::from_millis(200),
    ) {
        Ok(s) => s,
        Err(_) => return false,
    };
    use std::io::Write;
    let _ = stream.set_write_timeout(Some(Duration::from_millis(200)));
    stream.write_all(cmd.as_bytes()).is_ok()
}

/// 在原生画廊窗口显示壁纸。favorites=true 进入「我的收藏」标签。
/// 窗口为 PyQt5 常驻进程：首次点击拉起进程，之后只发控制命令，唤回毫秒级。
pub fn open(port: u16, favorites: bool, cur_wall_id: i32) {
    let view = if favorites { "fav" } else { "all" };
    // 带上当前桌面壁纸的真实序号，画廊打开后把选中项对准它，
    // 避免视图记忆项把它顶掉、导致点托盘就换壁纸。
    let cmd = format!("show\t{view}\t{cur_wall_id}\n");
    // 直接发命令即完成存活探测：原实现先 connect 探测再 connect 发命令，
    // 白白多一次本地 TCP 往返；本地回环连接被拒是瞬时的，不会引入了望延迟。
    // 常驻进程已就绪时，这一句就是毫秒级唤起，不引入任何额外等待。
    if send_qt_cmd(&cmd) {
        return;
    }
    // 控制端口没人监听：拉起常驻进程，等它 import PyQt5 + 加载数据完成后再发命令。
    if !spawn_qt_gallery(port) {
        eprintln!("[warn] 启动 PyQt5 画廊失败（需要 python3 + python3-pyqt5）");
        return;
    }
    // 25ms 轮询，最长等 5s：冷启动首次 import PyQt5 可能要 1~3s，
    // 旧实现只等 1.5s，用户首次点击常因进程未就绪而「点了没反应」。
    for _ in 0..200 {
        std::thread::sleep(Duration::from_millis(25));
        if send_qt_cmd(&cmd) {
            return;
        }
    }
    eprintln!("[warn] PyQt5 画廊控制端口未就绪（等待 5s 超时）");
}


/// 左键点托盘：面板可见则关闭，否则打开。Qt 端按自身可见性决定，不依赖后端。
/// 与 open() 的区别：只有控制端口完全无人监听（进程未启动）时才拉起画廊；
/// 进程在但面板正开着时，只发 toggle 命令让它收起。
pub fn toggle(port: u16, favorites: bool, cur_wall_id: i32) {
    let view = if favorites { "fav" } else { "all" };
    let cmd = format!("toggle\t{view}\t{cur_wall_id}\n");
    if send_qt_cmd(&cmd) {
        return;
    }
    // 命令没送达：可能是进程没起，也可能正忙；拉起流程与 open 一致。
    if !spawn_qt_gallery(port) {
        eprintln!("[warn] 启动 PyQt5 画廊失败（需要 python3 + python3-pyqt5）");
        return;
    }
    for _ in 0..200 {
        std::thread::sleep(Duration::from_millis(25));
        if send_qt_cmd(&cmd) {
            return;
        }
    }
    eprintln!("[warn] PyQt5 画廊控制端口未就绪（等待 5s 超时）");
}

/// 打开画廊「功能设置」视图。
pub fn open_settings(port: u16) {
    let cmd = "show\tsettings\n";
    if send_qt_cmd(cmd) {
        return;
    }
    if !spawn_qt_gallery(port) {
        return;
    }
    for _ in 0..200 {
        std::thread::sleep(Duration::from_millis(25));
        if send_qt_cmd(cmd) {
            return;
        }
    }
}

/// 让桌面天气浮层显示/重载。复用画廊同一个 Qt 常驻进程：
/// 进程在则发 weather 控制命令（毫秒级），不在则先拉起再发。
pub fn open_weather(port: u16) {
    let cfg = crate::config::load_weather();
    let cmd = format!("weather\t{}\t{}\t{}\n", cfg.enabled, cfg.size, cfg.position);
    if send_qt_cmd(&cmd) {
        return;
    }
    if !spawn_qt_gallery(port) {
        return;
    }
    for _ in 0..200 {
        std::thread::sleep(Duration::from_millis(25));
        if send_qt_cmd(&cmd) {
            return;
        }
    }
}

/// 实时从本地归档构造画廊列表（按日期倒序，index 0 最新）。
/// 归档为空时回退到内存快照，保证首次启动也能显示。
fn current_items(shared: &Shared) -> Vec<PreviewItem> {
    let history = cached_history();
    if !history.is_empty() {
        return history
            .into_iter()
            .enumerate()
            .map(|(i, h)| PreviewItem {
                index: i as i32,
                title: h.meta.title.clone(),
                date: h.meta.enddate.clone(),
                image_url: h.image_url,
                meta: h.meta,
            })
            .collect();
    }
    shared
        .previews
        .lock()
        .map(|p| p.clone())
        .unwrap_or_default()
}

fn handle(stream: &mut TcpStream, shared: &Shared) {
    // 批量导入时查询串会拼接多个经 URL 编码的本地路径（中文路径膨胀明显），
    // 2KB 容易被截断；放宽到 64KB，覆盖一次选几十张的场景。
    let mut buf = [0u8; 65536];
    let n = match stream.read(&mut buf) {
        Ok(n) => n,
        Err(_) => return,
    };
    let req = String::from_utf8_lossy(&buf[..n]);
    let raw_path = req.split_whitespace().nth(1).unwrap_or("/");
    // 浏览器会给图片 URL 加 ?t=时间戳 绕过缓存，必须先剥掉查询串再解析索引
    let path = raw_path.split('?').next().unwrap_or(raw_path);
    let query = raw_path.split_once('?').map(|(_, q)| q).unwrap_or("");

    if let Some(rest) = path.strip_prefix("/img/") {
        // /img/<index>.jpg
        let idx: i32 = rest.trim_end_matches(".jpg").parse().unwrap_or(0);
        let previews = current_items(shared);
        if let Some(item) = previews.iter().find(|p| p.index == idx) {
            // 本地壁纸直接读原文件，不经过软件图库缓存。
            let file = if item.image_url.starts_with("file://") {
                PathBuf::from(item.image_url.trim_start_matches("file://"))
            } else {
                let p = gallery_path(&item.meta);
                // 原图缓存缺失时按需补下载：此前 /img 只读本地缓存，没点开过的
                // 归档壁纸一律 404，缩略图/大图永久灰色。这里同步下载后再读，
                // 下载失败仍落到下面的 404，前端保留重试。
                if !p.exists() {
                    let _ = ensure_large(item);
                }
                p
            };
            if let Ok(bytes) = std::fs::read(&file) {
                respond(stream, 200, "image/jpeg", &bytes);
                return;
            }
        }
        respond(stream, 404, "image/jpeg", b"");
    } else if let Some(rest) = path.strip_prefix("/thumb/") {
        // /thumb/<index>.jpg —— 缩略图走 640x360 小图，避免为每格下 1920x1080 原图。
        let idx: i32 = rest.trim_end_matches(".jpg").parse().unwrap_or(0);
        let previews = current_items(shared);
        if let Some(item) = previews.iter().find(|p| p.index == idx) {
            let file = if item.image_url.starts_with("file://") {
                PathBuf::from(item.image_url.trim_start_matches("file://"))
            } else {
                let p = thumb_path(&item.meta);
                if !p.exists() {
                    // 小图下载失败时回退到大图：宁可多传点字节，也不让缩略图永久空白。
                    if ensure_thumb(item).is_err() {
                        let _ = ensure_large(item);
                        gallery_path(&item.meta)
                    } else {
                        p
                    }
                } else {
                    p
                }
            };
            if let Ok(bytes) = std::fs::read(&file) {
                respond(stream, 200, "image/jpeg", &bytes);
                return;
            }
        }
        respond(stream, 404, "image/jpeg", b"");
    } else if let Some(rest) = path.strip_prefix("/set/") {
        // /set/<index> —— 设为壁纸
        // 默认发桌面通知（托盘入口沿用）；画廊「切到哪张自动用哪张」带 quiet=1，
        // 避免连续切换时通知中心堆积，改由画廊内 toast 反馈。
        let idx: i32 = rest.parse().unwrap_or(0);
        let quiet = query_param(&query, "quiet").as_deref() == Some("1");
        // 画廊前端带上当前视图（all/fav），记录壁纸是在哪设置的；
        // 老前端或其他调用不带时默认 all，保持原有行为。
        let view = query_param(&query, "view").unwrap_or_else(|| "all".into());
        let view = if view == "fav" { "fav" } else { "all" };
        let (ok, msg) = set_wallpaper(shared, idx, view);
        if !quiet {
            if ok {
                bing::notify("壁纸已更新", &msg);
            } else {
                bing::notify("设置失败", &msg);
            }
        }
        json_response(stream, serde_json::json!({ "ok": ok, "msg": msg }));
    } else if let Some(rest) = path.strip_prefix("/fav/") {
        // /fav/<index> —— 收藏 / 取消收藏，返回切换后的状态
        let idx: i32 = rest.parse().unwrap_or(0);
        let (ok, fav) = toggle_favorite(shared, idx);
        json_response(stream, serde_json::json!({ "ok": ok, "fav": fav }));
    } else if path == "/favcfg" {
        // 读取收藏自动更换设置
        let c = crate::config::load_fav_slideshow();
        json_response(stream, serde_json::json!({
            "enabled": c.enabled,
            "interval": c.interval,
            "unit": c.unit,
        }));
    } else if path == "/favcfg/set" {
        // 保存收藏自动更换设置。勾选/改时间都只记配置，不立即换壁纸：
        // 计时起点设为当前时刻，轮播线程按用户选定的间隔到期后才切第一张。
        let mut c = crate::config::load_fav_slideshow();
        // 只要用户改了开关/间隔/单位，就从当前时刻重新计时。
        // 旧实现沿用上一次切换留下的 last_switch：从「30秒」改成「10分钟」
        // 后，第一次到期是「上次切换 + 10分钟」而非「选择时刻 + 10分钟」，
        // 可能刚选完没多久就换，和下拉显示的间隔对不上。
        let mut schedule_changed = false;
        if let Some(v) = query_param(&query, "enabled") {
            let next = parse_bool(&v);
            if c.enabled != next {
                schedule_changed = true;
            }
            c.enabled = next;
        }
        if let Some(v) = query_param(&query, "interval") {
            if let Ok(n) = v.parse::<u64>() {
                if c.interval != n {
                    c.interval = n;
                    schedule_changed = true;
                }
            }
        }
        if let Some(v) = query_param(&query, "unit") {
            if matches!(v.as_str(), "sec" | "min" | "hour" | "day" | "login" | "wake") {
                if c.unit != v {
                    let clear_enddate = v == "login" || v == "wake";
                    c.unit = v;
                    schedule_changed = true;
                    if clear_enddate {
                        // 登录/唤醒模式只在程序启动时切一次，清掉旧壁纸基准。
                        c.last_enddate.clear();
                    }
                }
            }
        }
        // 首次开启 / 改了间隔或单位都重置计时起点：
        // 轮播线程只按「now - last_switch >= 间隔」判断，重置后下一张严格
        // 在用户选定时长到期时才切，不允许沿用旧基准提前触发。
        if c.enabled && (schedule_changed || c.last_switch.is_empty()) {
            c.last_switch = chrono::Local::now().timestamp().to_string();
        }
        crate::config::save_fav_slideshow(&c);
        json_response(stream, serde_json::json!({
            "ok": true,
            "enabled": c.enabled,
            "interval": c.interval,
            "unit": c.unit,
        }));
    } else if path == "/import" {
        // /import?path=<urlencoded>&path=<urlencoded>... —— 批量导入本地壁纸并加入收藏。
        // 系统文件对话框一次可多选，这里一次收齐所有路径、只写一次盘；
        // 返回每个新壁纸的 index（与 path 顺序一致），前端据此刷新并定位。
        let paths: Vec<String> = query_params(&query, "path");
        let (ok, msg, indexes) = import_local(&paths);
        json_response(stream, serde_json::json!({ "ok": ok, "msg": msg, "indexes": indexes }));
    } else if path == "/data" {
        // PyQt5 画廊的数据接口：返回内嵌页面同款 items 数组 + 主题。
        // 数据按「最旧 → 今天」排列，index 仍是真实序号（/img /set /fav 按它查找）。
        let json = gallery_data_json(shared);
        respond(
            stream,
            200,
            "application/json; charset=utf-8",
            json.as_bytes(),
        );
    } else if path == "/weather" {
        // 桌面天气浮层数据：当前天气 + 七日预报快照（带缓存）
        let snap = crate::weather::snapshot();
        let json = serde_json::to_string(&snap).unwrap_or_else(|_| "{}".into());
        respond(
            stream,
            200,
            "application/json; charset=utf-8",
            json.as_bytes(),
        );
    } else if path == "/weathercfg" {
        // 读取天气浮层配置
        let c = crate::config::load_weather();
        json_response(stream, serde_json::json!({
            "enabled": c.enabled,
            "size": c.size,
            "position": c.position,
            "city": c.city,
            "admin": c.admin,
            "lat": c.lat,
            "lon": c.lon,
            "auto_located": c.auto_located,
            "time_font": c.time_font,
            "time_font_scale": c.time_font_scale,
            "time_font_offset": c.time_font_offset,
            "show_date": c.show_date,
            "show_weather": c.show_weather,
            "style": c.style,
            "styles": c.styles,
        }));
    } else if path == "/weathercfg/set" {
        // 保存天气浮层配置。enabled/size/city/admin/lat/lon 均可单独更新。
        let mut c = crate::config::load_weather();
        // 卡片风格切换：先把当前 7 项存进旧风格快照，再把新风格应用到顶层。
        // 城市/定位/总开关全局共享，不受风格切换影响。
        if let Some(v) = query_param(&query, "style") {
            if crate::config::WEATHER_STYLES.iter().any(|(k, _)| *k == v) && v != c.style {
                let old = c.style.clone();
                c.styles.insert(old, c.snapshot_style());
                c.apply_style(&v);
                c.style = v;
            }
        }
        if let Some(v) = query_param(&query, "enabled") {
            c.enabled = parse_bool(&v);
        }
        if let Some(v) = query_param(&query, "size") {
            if v == "big" || v == "small" {
                c.size = v;
            }
        }
        if let Some(v) = query_param(&query, "position") {
            if v == "top-right" || v == "bottom-right" {
                c.position = v;
            }
        }
        if let Some(v) = query_param(&query, "show_date") {
            c.show_date = parse_bool(&v);
        }
        if let Some(v) = query_param(&query, "show_weather") {
            c.show_weather = parse_bool(&v);
        }
        if let Some(v) = query_param(&query, "city") {
            c.city = v;
        }
        if let Some(v) = query_param(&query, "admin") {
            c.admin = v;
        }
        if let Some(v) = query_param(&query, "lat") {
            if let Ok(n) = v.parse::<f64>() {
                c.lat = n;
            }
        }
        if let Some(v) = query_param(&query, "lon") {
            if let Ok(n) = v.parse::<f64>() {
                c.lon = n;
            }
        }
        if let Some(v) = query_param(&query, "auto_located") {
            c.auto_located = parse_bool(&v);
        }
        // 只接受内置字体 key，避免把任意字符串写进配置影响 Qt 渲染。
        const FONT_KEYS: &[&str] = &[
            "default", "led", "orbitron", "sharetech", "oxanium", "audiowide",
            "rajdhani", "grotesk", "wallpoet", "monoton",
            "tektur", "chakrapetch", "quantico", "aldrich", "electrolize",
            "blackops", "russo", "keania", "dseg7", "sairastencil", "fugaz",
        ];
        if let Some(v) = query_param(&query, "time_font") {
            if FONT_KEYS.contains(&v.as_str()) {
                c.time_font = v;
            }
        }
        // 按字体单独记忆字号/位置：fontkey 指定字体，fontscale/fontoffset 写对应值。
        if let (Some(key), Some(v)) = (query_param(&query, "fontkey"), query_param(&query, "fontscale")) {
            if FONT_KEYS.contains(&key.as_str()) {
                if let Ok(n) = v.parse::<i32>() {
                    c.time_font_scale.insert(key, n.clamp(80, 120));
                }
            }
        }
        if let (Some(key), Some(v)) = (query_param(&query, "fontkey"), query_param(&query, "fontoffset")) {
            if FONT_KEYS.contains(&key.as_str()) {
                if let Ok(n) = v.parse::<i32>() {
                    c.time_font_offset.insert(key, n.clamp(-15, 15));
                }
            }
        }
        // 手动指定城市后不再让 IP 定位覆盖
        if c.lat != 0.0 && c.lon != 0.0 {
            c.auto_located = false;
        }
        // 7 项样式字段的任何改动都同步写回当前风格快照，这样切换风格后
        // 各自的设置能保留。enabled/city/lat/lon 是全局字段，不进快照。
        c.styles.insert(c.style.clone(), c.snapshot_style());
        crate::config::save_weather(&c);
        // 天气刷新只投递后台任务、不清空现有缓存，也不会卡住 GUI 线程的
        // /weather 请求（旧实现清空缓存后会让 GUI 同步联网 12 秒，切大小卡很卡）。
        if c.lat != 0.0 || c.lon != 0.0 {
            crate::weather::refresh();
        }
        // 通知浮层重载配置/尺寸/显隐（进程在则立即生效）。
        // 「城市定位」重新开启时坐标被清零，旧实现只等下次启动才回填，
        // 用户看到开关开了但城市还是空的。这里后台补一次 IP 定位，
        // 定位完成后再通知浮层刷新，HTTP 请求本身不被网络阻塞。
        let cmd = format!("weathercfg\t{}\t{}\t{}\n", c.enabled, c.size, c.position);
        if c.auto_located && c.lat == 0.0 && c.lon == 0.0 {
            std::thread::spawn(move || {
                let located = crate::weather::ensure_location();
                if located.lat != 0.0 || located.lon != 0.0 {
                    crate::weather::refresh();
                }
                let cmd2 = format!("weathercfg\t{}\t{}\t{}\n",
                                   located.enabled, located.size, located.position);
                let _ = send_qt_cmd(&cmd2);
            });
        } else {
            let _ = send_qt_cmd(&cmd);
        }
        json_response(stream, serde_json::json!({
            "ok": true,
            "enabled": c.enabled,
            "size": c.size,
            "position": c.position,
            "city": c.city,
            "time_font": c.time_font,
            "time_font_scale": c.time_font_scale,
            "time_font_offset": c.time_font_offset,
            "show_date": c.show_date,
            "show_weather": c.show_weather,
            "style": c.style,
            "styles": c.styles,
        }));
    } else if path == "/smartpause" {
        // 智能暂停配置与当前状态（功能设置页开关读取）
        let c = crate::config::load_smart_pause();
        json_response(stream, serde_json::json!({
            "enabled": c.enabled,
            "paused": crate::smart_pause::is_paused(),
        }));
    } else if path == "/smartpause/set" {
        // 智能暂停开关
        let mut c = crate::config::load_smart_pause();
        if let Some(v) = query_param(&query, "enabled") {
            c.enabled = parse_bool(&v);
        }
        crate::config::save_smart_pause(&c);
        if !c.enabled {
            crate::smart_pause::clear_pause();
        }
        json_response(stream, serde_json::json!({
            "ok": true,
            "enabled": c.enabled,
            "paused": crate::smart_pause::is_paused(),
        }));
    } else if path == "/citysearch" {
        // 城市名搜索：?q=<城市>，返回下拉候选
        let q = query_param(&query, "q").unwrap_or_default();
        let list = crate::weather::search_city(&q);
        let json = serde_json::to_string(&list).unwrap_or_else(|_| "[]".into());
        respond(
            stream,
            200,
            "application/json; charset=utf-8",
            json.as_bytes(),
        );
    } else if path == "/viewpick" {
        // 两个标签各自上次「设为壁纸」的 index（-1=该标签还没设过）。
        // 前端切标签时据此决定是否恢复壁纸：有记忆才换，没有就只切画廊。
        let st = crate::config::load_state();
        json_response(stream, serde_json::json!({
            "daily": st.daily_pick,
            "fav": st.fav_pick,
        }));
    } else if path == "/prefs" {
        // 界面偏好（0.2.81 设计稿新增项），前端只读这份。
        let c = crate::config::load_prefs();
        json_response(stream, serde_json::json!({
            "wallpaper_source": c.wallpaper_source,
            "fav_mode": c.fav_mode,
            "theme_color": c.theme_color,
            "ui_mode": c.ui_mode,
            "city_auto": c.city_auto,
        }));
    } else if path == "/prefs/set" {
        // 写单个偏好字段。白名单避免任意字段写入。
        let mut c = crate::config::load_prefs();
        let mut changed = false;
        for (key, val) in [
            ("wallpaper_source", c.wallpaper_source.clone()),
            ("fav_mode", c.fav_mode.clone()),
            ("theme_color", c.theme_color.clone()),
            ("ui_mode", c.ui_mode.clone()),
        ] {
            if let Some(v) = query_param(query, key) {
                if v != val {
                    match key {
                        "wallpaper_source" => c.wallpaper_source = v,
                        "fav_mode" => c.fav_mode = v,
                        "theme_color" => c.theme_color = v,
                        "ui_mode" => c.ui_mode = v,
                        _ => {}
                    }
                    changed = true;
                }
            }
        }
        for (key, field) in [
            ("city_auto", &mut c.city_auto),
        ] {
            if let Some(v) = query_param(query, key) {
                let b = matches!(v.as_str(), "1" | "true" | "on");
                if *field != b {
                    *field = b;
                    changed = true;
                }
            }
        }
        if changed {
            crate::config::save_prefs(&c);
        }
        let json = serde_json::json!({"ok": true}).to_string();
        respond(stream, 200, "application/json; charset=utf-8", json.as_bytes());
    } else if path == "/dailymode" {
        // 每日壁纸模式开关：开启=每天自动换成必应当天那张；关闭=保持当前选的每日壁纸
        let c = crate::config::load_daily_mode();
        json_response(stream, serde_json::json!({"enabled": c.enabled}));
    } else if path == "/dailymode/restore" {
        // 切回「每日壁纸」标签：按恢复策略静默还原开关状态（不触发换当日壁纸）。
        // 壁纸本体由前端 apply_current 用 daily_pick 那张恢复；这里只管开关。
        // 若恢复为开启，必须把 last_date 设为今天，否则下一次 30 分钟轮询
        // 会因 last_date != today 而把壁纸换成当日，破坏「恢复之前设定」。
        let mut c = crate::config::load_daily_mode();
        c.enabled = c.snapshot_enabled;
        if c.enabled {
            c.last_date = chrono::Local::now().format("%Y%m%d").to_string();
        }
        crate::config::save_daily_mode(&c);
        json_response(stream, serde_json::json!({"ok": true, "enabled": c.enabled}));
    } else if path == "/dailymode/leave-fav" {
        // 切到「我的收藏」标签：备份当前每日开关状态，再关闭（不动壁纸本体）。
        // 备份用于切回每日标签时的「恢复策略」——恢复成离开前的开关状态。
        crate::config::backup_daily_enabled();
        let mut c = crate::config::load_daily_mode();
        c.enabled = false;
        crate::config::save_daily_mode(&c);
        json_response(stream, serde_json::json!({"ok": true, "enabled": false}));
    } else if path == "/dailymode/set" {
        let mut c = crate::config::load_daily_mode();
        if let Some(v) = query_param(&query, "enabled") {
            c.enabled = parse_bool(&v);
            // 功能设置里手动切换是用户明确意图，同步更新快照：
            // 之后切收藏再切回每日，就恢复到用户这次手动设定的状态。
            c.snapshot_enabled = c.enabled;
        }
        // 用户语义（0.2.64）：开启=立即换成当日壁纸并保持每天自动换；
        // 关闭=保持当前壁纸不动。清 last_date 让定时线程按今天重新计时。
        c.last_date.clear();
        crate::config::save_daily_mode(&c);
        if c.enabled {
            // 后台线程切换，避免阻塞画廊 UI（应用壁纸含下载，可能数秒）。
            // apply(0) 会把 state 切回 wallpaper_mode=daily / view=all，
            // 收藏轮播线程检测 !is_favorite_mode 后自动让位，两套逻辑不打架。
            let shared = shared.clone();
            std::thread::spawn(move || {
                // 等其它壁纸操作释放 busy，避免并发设置同一张壁纸。
                for _ in 0..25 {
                    if !shared.is_busy() {
                        break;
                    }
                    std::thread::sleep(std::time::Duration::from_millis(200));
                }
                if !shared.begin_busy() {
                    return;
                }
                let _guard = shared.busy_guard();
                let cfg = shared.cfg.lock().map(|x| x.clone()).unwrap_or_default();
                match crate::bing::apply(0, false, &cfg) {
                    Ok(msg) => {
                        let mut d = crate::config::load_daily_mode();
                        // 期间用户可能又关掉开关，尊重最新状态。
                        if d.enabled {
                            d.last_date = chrono::Local::now().format("%Y%m%d").to_string();
                            crate::config::save_daily_mode(&d);
                        }
                        crate::bing::notify("每日壁纸已更新", &msg);
                    }
                    Err(e) => crate::bing::notify("切换当日壁纸失败", &e),
                }
            });
        }
        json_response(stream, serde_json::json!({"ok": true, "enabled": c.enabled}));
    } else if path == "/favicon.ico" || path == "/favicon.png" {
        // 网页标签图标用软件自身图标（内嵌 32x32 PNG，不依赖安装路径）
        const FAVICON: &[u8] =
            include_bytes!("../deb/usr/share/icons/hicolor/32x32/apps/lithescape.png");
        respond(stream, 200, "image/png", FAVICON);
    } else {
        respond(stream, 404, "text/plain", b"not found");
    }
}

/// 简单 URL 解码：把 %XX 与 + 还原，供本地文件路径查询串使用。
fn url_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'%' if i + 2 < bytes.len() => {
                let h = (bytes[i + 1] as char).to_digit(16);
                let l = (bytes[i + 2] as char).to_digit(16);
                if let (Some(h), Some(l)) = (h, l) {
                    out.push((h * 16 + l) as u8);
                    i += 3;
                    continue;
                }
                out.push(bytes[i]);
            }
            b'+' => out.push(b' '),
            c => out.push(c),
        }
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// 本地壁纸去重键：把路径规范化成唯一字符串。canonicalize 解析符号链接与
/// `.`/`..`，同一文件的不同写法得到同一个 key；文件可能已被删，失败时退回
/// 原路径字符串。大小写不折叠（Linux 文件系统区分大小写）。
fn canonical_file_key_path(path: &Path) -> String {
    match std::fs::canonicalize(path) {
        Ok(p) => p.to_string_lossy().into_owned(),
        Err(_) => path.to_string_lossy().into_owned(),
    }
}

/// 从收藏项的 image_url（file://...）取出规范化去重键。
fn canonical_file_key(url: &str) -> String {
    canonical_file_key_path(Path::new(url.strip_prefix("file://").unwrap_or(url)))
}

/// 导入本地图片为壁纸：复制到壁纸目录 + 画廊缓存，加入历史归档与收藏。
/// enddate 用 local_<毫秒时间戳> 保证唯一（与必应 YYYYMMDD 不冲突）。
/// 批量导入本地壁纸，返回 (是否全部成功, 提示, 每个新壁纸的 index 列表)。
///
/// 系统文件对话框一次可多选：所有路径收齐后只写一次 history.json、一次收藏文件。
/// 旧实现每张都走一遍 merge_history + toggle_favorite（各自 load+save 全量 JSON），
/// 一次选 30 张就是 60 次全量写盘，明显卡顿。
fn import_local(raw_paths: &[String]) -> (bool, String, Vec<i32>) {
    if raw_paths.is_empty() {
        return (false, "未提供图片路径".to_string(), vec![]);
    }
    let base_millis = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    let mut items: Vec<crate::config::HistoryItem> = Vec::new();
    let mut errs: Vec<String> = Vec::new();
    let mut dup_count = 0usize;
    // 已有收藏的图片路径集合：本地壁纸按路径判重（enddate 每次导入都不同，
    // 按 enddate 去重等于没去重）。canonicalize 抹掉 ./ 与符号链接差异。
    let favs_existing = crate::config::load_favorites();
    let mut seen: Vec<String> = favs_existing.iter()
        .filter(|h| h.image_url.starts_with("file://"))
        .map(|h| canonical_file_key(&h.image_url))
        .collect();

    for (offset, raw_path) in raw_paths.iter().enumerate() {
        let path = PathBuf::from(url_decode(raw_path));
        // 同一张图重复导入：按规范化路径判重，命中就跳过，不生成新的 local_ id。
        let key = canonical_file_key_path(&path);
        if seen.iter().any(|k| k == &key) {
            dup_count += 1;
            continue;
        }
        if !path.is_file() {
            errs.push(format!("{}：文件不存在", path.file_name().unwrap_or_default().to_string_lossy()));
            continue;
        }
        let ext = path
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        if !matches!(ext.as_str(), "jpg" | "jpeg" | "png" | "bmp" | "webp") {
            errs.push(format!("{}：仅支持 jpg/png/bmp/webp", path.file_name().unwrap_or_default().to_string_lossy()));
            continue;
        }
        // 只查 metadata，不把整张图片读进内存；可读性由后续 /img 请求自然验证。
        match std::fs::metadata(&path) {
            Ok(m) if m.len() > 1024 => {}
            Ok(_) => {
                errs.push(format!("{}：图片文件过小", path.file_name().unwrap_or_default().to_string_lossy()));
                continue;
            }
            Err(e) => {
                errs.push(format!("{}：{}", path.file_name().unwrap_or_default().to_string_lossy(), e));
                continue;
            }
        }
        // 用递增毫秒做 id，保证同批多张不撞 enddate。
        let enddate = format!("local_{}", base_millis + offset as u128);
        let title = path
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("本地壁纸")
            .to_string();
        let meta = crate::config::MetaInfo {
            enddate,
            title,
            copyright: String::new(),
            copyrightlink: String::new(),
        };
        // 直接引用原文件，不复制进软件图库（save_dir / 画廊缓存都不写）。
        // /img 与设壁纸都通过 file:// URL 读取这个原路径。
        items.push(crate::config::HistoryItem {
            meta,
            image_url: format!("file://{}", path.display()),
        });
        // 同批里再选到同一文件也跳过（key 已规范化，符号链接/相对写法同样命中）。
        seen.push(key);
    }

    if items.is_empty() {
        let detail = if dup_count > 0 {
            format!("{} 张已在收藏中", dup_count)
        } else if errs.is_empty() {
            "没有可用图片".to_string()
        } else {
            errs.join("；")
        };
        return (false, detail, vec![]);
    }

    let added = items.len();
    // 一次写历史归档（负责 /data 列表与 /img 索引）。
    crate::config::merge_history(items.clone());
    // 一次写收藏文件：读取现有收藏，按 enddate 去重后整批追加。
    let mut favs = crate::config::load_favorites();
    for item in &items {
        if !favs.iter().any(|h| h.meta.enddate == item.meta.enddate) {
            favs.push(item.clone());
        }
    }
    crate::config::save_favorites(&favs);

    // current_items 走 cached_history()，按文件戳自动失效；merge_history 改写了
    // history.json，下次 /data 请求会自动重载，无需手动刷新 shared 预览。
    let history = crate::config::load_history();
    let indexes: Vec<i32> = items
        .iter()
        .map(|it| {
            history
                .iter()
                .position(|h| h.meta.enddate == it.meta.enddate)
                .map(|i| i as i32)
                .unwrap_or(-1)
        })
        .collect();

    let dup_msg = if dup_count > 0 {
        format!("，{} 张已存在跳过", dup_count)
    } else {
        String::new()
    };
    let msg = if errs.is_empty() {
        format!("已导入 {} 张本地壁纸{}", added, dup_msg)
    } else {
        format!("已导入 {} 张，{} 张失败：{}{}", added, errs.len(), errs.join("；"), dup_msg)
    };
    (true, msg, indexes)
}

fn set_wallpaper(shared: &Shared, idx: i32, view: &str) -> (bool, String) {
    if shared.is_busy() {
        return (false, "正在更换壁纸，请稍候".into());
    }
    let previews = current_items(shared);
    let item = match previews.iter().find(|p| p.index == idx) {
        Some(i) => i.clone(),
        None => return (false, "图片数据尚未加载".into()),
    };
    if !shared.begin_busy() {
        return (false, "正在更换壁纸，请稍候".into());
    }
    let _guard = shared.busy_guard();
    let result = bing::apply_from_preview(&item.meta, &item.image_url, idx, view);
    match result {
        Ok(msg) => (true, msg),
        Err(e) => (false, e),
    }
}

/// 切换某张壁纸的收藏状态，返回 (是否成功, 切换后是否已收藏)
fn toggle_favorite(shared: &Shared, idx: i32) -> (bool, bool) {
    let previews = current_items(shared);
    let item = match previews.iter().find(|p| p.index == idx) {
        Some(i) => i,
        None => return (false, false),
    };
    let hist = crate::config::HistoryItem {
        meta: item.meta.clone(),
        image_url: item.image_url.clone(),
    };
    let fav = crate::config::toggle_favorite(hist);
    (true, fav)
}

/// 查询串布尔值："1" / "true"（忽略大小写）为真，其余为假。
/// 各设置路由共用，避免多处写法漂移。
fn parse_bool(v: &str) -> bool {
    v == "1" || v.eq_ignore_ascii_case("true")
}

/// 取查询串参数。城市名等中文参数由前端 quote() 编码，必须解码后使用，
/// 否则配置里存的是 %E4%B8%9C%E8%8E%9E 这种乱码（手动设置城市不生效的根因）。
fn query_param(query: &str, key: &str) -> Option<String> {
    query.split('&').find_map(|kv| {
        let (k, v) = kv.split_once('=')?;
        if k == key {
            Some(url_decode(v))
        } else {
            None
        }
    })
}

/// 取查询串里所有同名参数（批量导入用，值已由前端 URL 编码）
fn query_params(query: &str, key: &str) -> Vec<String> {
    query
        .split('&')
        .filter_map(|kv| {
            let (k, v) = kv.split_once('=')?;
            if k == key { Some(v.to_string()) } else { None }
        })
        .collect()
}

/// 统一返回 JSON 200 响应（设置类路由共用，序列化与响应头只写一处）。
fn json_response(stream: &mut TcpStream, value: serde_json::Value) {
    let body = value.to_string();
    respond(stream, 200, "application/json; charset=utf-8", body.as_bytes());
}

fn respond(stream: &mut TcpStream, status: u16, content_type: &str, body: &[u8]) {
    let reason = if status == 200 { "OK" } else { "Not Found" };
    let header = format!(
        "HTTP/1.1 {} {}\r\nContent-Type: {}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n",
        status,
        reason,
        content_type,
        body.len()
    );
    let _ = stream.write_all(header.as_bytes());
    let _ = stream.write_all(body);
    let _ = stream.flush();
}

fn escape_json(s: &str) -> String {
    serde_json::to_string(s).unwrap_or_else(|_| "\"\"".into())
}

/// 读取 deepin 系统主题：gtk-theme 含 dark 即为深色。
/// 不依赖浏览器的 prefers-color-scheme（deepin 下 Edge 未必跟随），
/// 由服务端直接注入主题，保证「跟随系统」真实生效。
fn system_dark() -> bool {
    let now = unix_secs();
    let last = DARK_CHECKED_AT.load(Ordering::Acquire);
    // 15 秒内直接复用结果，省掉每次约 70ms 的 gsettings 同步等待
    if last != 0 && now >= last && now - last < 15 {
        return DARK_VALUE.load(Ordering::Acquire);
    }
    use std::process::Command;
    let dark = Command::new("gsettings")
        .args(["get", "com.deepin.dde.appearance", "gtk-theme"])
        .output()
        .ok()
        .map(|o| String::from_utf8_lossy(&o.stdout).to_ascii_lowercase().contains("dark"))
        .unwrap_or(false);
    DARK_VALUE.store(dark, Ordering::Release);
    DARK_CHECKED_AT.store(now, Ordering::Release);
    dark
}

/// 构造画廊 items JSON 数组（HTML 内嵌数据与 /data 接口共用）。
/// 按「更早 → 今天」排列，index 仍是真实序号（/img /set /fav 按它查找）。
fn gallery_items_json(shared: &Shared) -> String {
    let previews = current_items(shared);
    // 已收藏日期集合：按 enddate 判定，历史归档更新也不会丢收藏状态
    let favorites = cached_favorites();
    let fav_dates: std::collections::HashSet<&str> = favorites
        .iter()
        .map(|h| h.meta.enddate.as_str())
        .collect();
    let mut items = Vec::new();
    for item in previews.iter().rev() {
        let story = if item.meta.copyrightlink.is_empty() {
            String::new()
        } else {
            item.meta.copyrightlink.clone()
        };
        let fav = fav_dates.contains(item.date.as_str());
        items.push(format!(
            "{{\"i\":{},\"t\":{},\"d\":{},\"c\":{},\"s\":{},\"f\":{}}}",
            item.index,
            escape_json(&item.title),
            escape_json(&item.date),
            escape_json(&item.meta.copyright),
            escape_json(&story),
            if fav { "true" } else { "false" }
        ));
    }
    format!("[{}]", items.join(","))
}

/// PyQt5 画廊的数据接口：items + 系统主题
fn gallery_data_json(shared: &Shared) -> String {
    let items = gallery_items_json(shared);
    let theme = if system_dark() { "dark" } else { "light" };
    format!("{{\"items\":{items},\"theme\":\"{theme}\"}}")
}


#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::Config;
    use crate::tray::BusyState;
    use std::sync::Arc;

    fn shared() -> Shared {
        Shared {
            cfg: Arc::new(std::sync::Mutex::new(Config::default())),
            busy: BusyState::default(),
            previews: Arc::new(std::sync::Mutex::new(Vec::new())),
            gallery_port: Arc::new(std::sync::Mutex::new(0)),
            update_tx: None,
        }
    }

    #[test]
    fn favcfg_route_returns_settings_json() {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let mut client = std::net::TcpStream::connect(addr).unwrap();
        let (mut server, _) = listener.accept().unwrap();
        let worker = std::thread::spawn(move || handle(&mut server, &shared()));
        client
            .write_all(b"GET /favcfg HTTP/1.1\r\nHost: localhost\r\n\r\n")
            .unwrap();
        let mut resp = String::new();
        client.read_to_string(&mut resp).unwrap();
        worker.join().unwrap();
        assert!(resp.contains("HTTP/1.1 200 OK"));
        assert!(resp.contains("\"enabled\""));
        assert!(resp.contains("\"interval\""));
        assert!(resp.contains("\"unit\""));
    }

    #[test]
    fn prefs_route_returns_all_new_settings() {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let mut client = std::net::TcpStream::connect(addr).unwrap();
        let (mut server, _) = listener.accept().unwrap();
        let worker = std::thread::spawn(move || handle(&mut server, &shared()));
        client
            .write_all(b"GET /prefs HTTP/1.1\r\nHost: localhost\r\n\r\n")
            .unwrap();
        let mut resp = String::new();
        client.read_to_string(&mut resp).unwrap();
        worker.join().unwrap();
        assert!(resp.contains("HTTP/1.1 200 OK"));
        for key in ["wallpaper_source", "fav_mode", "theme_color", "ui_mode", "city_auto"] {
            assert!(resp.contains(&format!("\"{}\"", key)), "缺少字段 {}", key);
        }
    }

    #[test]
    fn viewpick_route_returns_both_picks() {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let mut client = std::net::TcpStream::connect(addr).unwrap();
        let (mut server, _) = listener.accept().unwrap();
        let worker = std::thread::spawn(move || handle(&mut server, &shared()));
        client
            .write_all(b"GET /viewpick HTTP/1.1\r\nHost: localhost\r\n\r\n")
            .unwrap();
        let mut resp = String::new();
        client.read_to_string(&mut resp).unwrap();
        worker.join().unwrap();
        assert!(resp.contains("HTTP/1.1 200 OK"));
        assert!(resp.contains("\"daily\""), "缺少每日标签记忆字段");
        assert!(resp.contains("\"fav\""), "缺少收藏标签记忆字段");
    }

    #[test]
    fn daily_restore_strategy_routes_present() {
        // 切标签恢复策略的后端链路必须存在：
        // leave-fav 备份开关再关、restore 静默还原并设 last_date、set 手动改同步快照。
        let src = include_str!("gallery.rs");
        assert!(src.contains("path == \"/dailymode/leave-fav\""),
                "缺少切收藏备份关开关路由");
        assert!(src.contains("path == \"/dailymode/restore\""),
                "缺少切回每日恢复开关路由");
        let restore = &src[src.find("path == \"/dailymode/restore\"").unwrap()
            ..src.find("path == \"/dailymode/leave-fav\"").unwrap()];
        assert!(restore.contains("c.enabled = c.snapshot_enabled"),
                "restore 应按快照恢复开关");
        assert!(restore.contains("c.last_date = chrono::Local::now().format"),
                "恢复为开时必须设今天，避免轮询立刻换成当日");
        let set = &src[src.find("path == \"/dailymode/set\"").unwrap()..];
        assert!(set.contains("c.snapshot_enabled = c.enabled"),
                "手动开关应同步快照");
    }

    #[test]
    fn daily_manual_off_keeps_current_wallpaper() {
        // 场景：每日壁纸状态下，在功能设置手动关闭每日开关 → 不再自动换，
        // 且保持当前壁纸不动（不触发 apply(0)，壁纸由谁设的就停在谁那张）。
        let src = include_str!("gallery.rs");
        let set = &src[src.find("path == \"/dailymode/set\"").unwrap()
            ..src.find("path == \"/favicon.ico\"").unwrap()];
        // 换壁纸的 apply(0) 必须只在 enabled 为真时执行；关闭分支不得换壁纸。
        let apply_pos = set.find("crate::bing::apply(0, false").unwrap();
        let enabled_guard = set.find("if c.enabled {").unwrap();
        assert!(apply_pos > enabled_guard,
                "手动开启才 apply(0) 换当日壁纸，关闭分支不得切换壁纸");
        // 手动关闭同步快照为 false，保证之后切收藏/切回每日仍保持关闭，
        // 不会被「恢复策略」误重新打开。
        assert!(set.contains("c.snapshot_enabled = c.enabled"),
                "手动关闭须同步快照为 false");
        // 定时轮播线程必须尊重 enabled：关闭后停止自动换壁纸。
        let tray = include_str!("tray.rs");
        assert!(tray.contains("if !daily.enabled {"),
                "每日轮播须在关闭后跳过，不再自动换壁纸");
    }

    #[test]
    fn state_view_picks_default_to_minus_one() {
        // 老版本 state.json 没有这两个字段时，反序列化必须得到 -1（未记录），
        // 否则默认 0 会被当成「每日标签设过 index 0」而误恢复壁纸。
        let old = r#"{"current_index":3,"last_date":"20261201"}"#;
        let st: crate::config::State = serde_json::from_str(old).unwrap();
        assert_eq!(st.daily_pick, -1);
        assert_eq!(st.fav_pick, -1);
    }

    #[test]
    fn favorite_rotation_waits_for_interval() {
        // 勾选「自动更换」只记配置 + 设计时起点，绝不立即换壁纸；
        // 轮播线程也不再有「从未切换过就立即执行」的分支。
        let src = include_str!("gallery.rs");
        let start = src.find("path == \"/favcfg/set\"").unwrap();
        let end = src.find("} else if path == \"/data\"").unwrap();
        let route = &src[start..end];
        assert!(!route.contains("start_favorite_rotation"),
                "勾选时不应立即切换壁纸");
        assert!(route.contains("last_switch.is_empty()"),
                "首次开启应补计时起点");
        assert!(route.contains("schedule_changed"),
                "改开关/间隔/单位须标记为新计时周期");
        assert!(route.contains("if c.enabled && (schedule_changed || c.last_switch.is_empty())"),
                "改间隔/单位后应重置 last_switch，从选择时刻重新计时");

        let tray = include_str!("tray.rs");
        let loop_start = tray.find("pub fn spawn_favorite_rotation").unwrap();
        let rotation = &tray[loop_start..];
        assert!(!rotation.contains("从未切换过"),
                "轮播线程不应有首次立即执行的分支");
        assert!(rotation.contains("last == 0"),
                "无计时起点时应补当前时间并跳过");
    }

    #[test]
    fn query_param_parses_simple_values() {
        assert_eq!(query_param("enabled=1&interval=45&unit=hour", "unit"), Some("hour".into()));
        assert_eq!(query_param("enabled=1&interval=45", "missing"), None);
    }

    #[test]
    fn query_params_collects_repeated_keys() {
        // 系统文件管理器多选导入：一次请求带多个 path 参数。
        let q = "path=%2Fhome%2Fa.jpg&path=%2Fhome%2Fb.png&other=1";
        let v = query_params(q, "path");
        assert_eq!(v, vec!["%2Fhome%2Fa.jpg", "%2Fhome%2Fb.png"]);
        assert!(query_params(q, "missing").is_empty());
    }

    #[test]
    fn import_local_is_batch_and_writes_once() {
        // 多选导入须遍历所有路径，且 history / 收藏各只写一次盘。
        let src = include_str!("gallery.rs");
        let start = src.find("fn import_local(").unwrap();
        let end = src.find("fn set_wallpaper(").unwrap();
        let body = &src[start..end];
        assert!(body.contains("for (offset, raw_path) in raw_paths.iter().enumerate()"),
                "须遍历所有选中路径");
        assert_eq!(body.matches("crate::config::merge_history(").count(), 1,
                   "history.json 只写一次");
        assert_eq!(body.matches("crate::config::save_favorites(").count(), 1,
                   "收藏文件只写一次");
        assert!(body.contains("base_millis + offset as u128"),
                "同批多张须用递增 id 防 enddate 碰撞");
        // 0.2.91：本地壁纸按图片路径去重，防止同一文件重复导入产生多条收藏。
        assert!(body.contains("canonical_file_key_path(&path)"),
                "本地壁纸须按规范化路径算去重键");
        assert!(body.contains("seen.iter().any(|k| k == &key)"),
                "已有收藏中同路径须跳过，避免重复收藏");
        assert!(body.contains("seen.push(key)"),
                "同批导入须登记新 key，防止本批内重复");
        assert!(body.contains("dup_count"), "跳过重复时须计数并提示");
        // 辅助函数本身要存在，否则上面的调用无法编译/生效。
        let helpers = &src[src.find("fn canonical_file_key_path(").unwrap()
                          ..src.find("/// 导入本地图片").unwrap()];
        assert!(helpers.contains("std::fs::canonicalize"),
                "去重键须 canonicalize 抹平 ./ 与符号链接差异");
    }

    #[test]
    fn gallery_data_has_items_and_theme() {
        let s = shared();
        let json = gallery_data_json(&s);
        assert!(json.contains("\"items\""));
        assert!(json.contains("\"theme\""));
        assert!(json.contains("\"dark\"") || json.contains("\"light\""));
    }

    #[test]
    fn qt_script_has_gallery_interactions() {
        // 原生画廊已取代旧浏览器页面：校验内嵌 PyQt5 脚本覆盖关键交互，
        // 防止清理/改写时误删收藏、缩略图滚动、失焦关闭等逻辑。
        for marker in [
            "WIN_W, WIN_H = 360, 520", "THUMB_COLS = 4", "THUMB_GAP = 8",
            "THUMB_ROWS = 4", "THUMB_BUFFER_ROWS = 1", "def _thumb_cache_path",
            "def _ensure_thumb_tasks", "def _reapply_photo_size",
            // 0.2.89 后续：缩略图滚动按整行吸附，内容底部留 6px 让 max 对齐行步进。
            "def _scroll_by(self, delta, snap=True)", "target = base - (rows * step if delta > 0 else -rows * step)",
            "self.thumb_area._snap_step = self._init_th + THUMB_GAP",
            "self.thumb_layout.setContentsMargins(0, 0, 0, 6)",
            // 0.2.81 后续修复：宽高必须同时达标，且长版权英文部分走马灯。
            "iw >= expect_w * 0.9 and ih >= expect_h * 0.9",
            "def _set_sub_text", "def _refresh_sub_text", "def _tick_sub_marquee",
            // 底栏固定、弹层不误关、缩略图定位、壁纸图库只改设置不跳栏目。
            "self.stage.setFixedHeight(197)", "QApplication.activeModalWidget() is not None",
            // 0.2.89：大图 16:9 完整显示——用 KeepAspectRatio 而非 ByExpanding 裁切。
            "scaled = pm.scaled(target_w, target_h,\n                           Qt.KeepAspectRatio, Qt.SmoothTransformation)",
            "def _scroll_cur_thumb", "壁纸图库已设为%s",
            // 0.2.89：点缩略图设壁纸不再居中跳动；切标签只按整行滚到刚好可见。
            "if first <= row < first + rows_in_view:",
            "target = row if row < first else row - rows_in_view + 1",
            // 0.2.90：缩略图布局未稳定时 maximum 偏小会把定位 clamp 到顶部；
            // 收藏上百张时目标行滚不到位，延迟重试到目标行真正可见。
            "self._scroll_retry = tries + 1",
            // 0.2.89：面板 520 高，缩略图上下留白用两个等权 spacer 均分。
            "self._top_bar_spacer = QSpacerItem(0, 0, QSizePolicy.Minimum, QSizePolicy.Expanding)",
            "self._bot_bar_spacer = QSpacerItem(0, 0, QSizePolicy.Minimum, QSizePolicy.Expanding)",
            "self._top_bar_spacer.changeSize(0, 0, QSizePolicy.Minimum, QSizePolicy.Fixed)",
            "\"壁纸图库\", \"每日壁纸 / 我的收藏\"",
            // 0.2.89：设置页紧凑卡长名称缩字号完整显示，不用走马灯。
            "def _fit_cwc_name", "QTimer.singleShot(0, self._fit_cwc_name)",
            "self.cwc_name.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)",
            "self.cwc_name.setStyleSheet(\"font-size:%dpx;\" % size)",
            // 0.2.82：大图左右箭头 + 收藏更换方式联动 + 心形描边视觉等大。
            "heart_shape(self.hsize + 1)", "def _nav_target", "def _update_nav_enabled",
            "self.prev.setVisible(show_nav)", "random.randrange(n - 1)",
            // 0.2.83：箭头去圈、底栏回退、设置页缩略图补加载、下拉圆角、本地图信息。
            // 0.2.84：底栏恢复透明底蓝字蓝图标、缩略图日期安全解析、
            // 真实 X11 下拉不再点开即关、收藏页按当前项定位。
            "t._icon_on = QIcon(icon_pixmap(ic_on, 20, dy=1))", "t.setIconSize(QSize(20, 20))",
            "QPushButton#tab:checked { color:%s; font-weight:500; }",
            // 0.2.89：选中导航图标必须按 accent 重染，不能沿用源图的写死蓝色。
            "t._icon_on_name = ic_on",
            "on = QIcon(icon_pixmap(on_name, 18, accent, dy=1))",
            // 0.2.86 后续：导航字体/图标略增，标题文字下移，设置区宽度对齐，
            // 预览图去阴影，圆角档「直角」改名「小圆角」，窗口遮罩改抗锯齿位图。
            // 0.2.89 后续：导航字 13→12，图标墨迹下移 1px 与文字中心对齐。
            "font-size:12px", "def icon_pixmap(name, size, color=None, dy=0)",
            "self.title.setFixedHeight(22)", "padding-top:4px",
            // 0.2.87 后续：圆角按区域固定、横线下移到与标题同距、导航文字上提。
            "for key, val in ((\"radius\", system_window_radius()),", "bl.addItem(self._bot_bar_spacer)",
            "t.setFixedHeight(31)", "padding:0px 10px 10px 10px",
            "min-height:31px", "(\"radius_photo\", 10), (\"radius_thumb\", 4)",
            "self.settings_layout.setContentsMargins(0, 0, 0, 2)",
            // 0.2.89：面板四角跟随系统圆角 + 抗锯齿自绘，移除 setMask 二值遮罩。
            "org.deepin.xsettings", "dtk-window-radius", "def system_window_radius",
            "Qt.WA_TranslucentBackground, True", "Qt.WA_NoSystemBackground, True",
            "path.addRoundedRect(QRectF(0, 0, self.width(), self.height()), r, r)",
            "p.fillPath(path, QBrush(QColor(self.c[\"bg\"])))",
            // 0.2.89：当前壁纸卡背板边线与「壁纸图库」行一致。
            "QWidget#curwallcard {{ background:{surface}; border:1px solid {border_soft};",
            "def _is_popup_self", "QApplication.topLevelWidgets()",
            "self._popup = None", "d[:8].isdigit()",
            // 0.2.85：圆角偏好真正参与绘制、底部分隔线挂窗口级、
            // 深色主题图标/提示条随主题重染。
            "QWidget#navsep { background:%s; }", "radius_photo",
            // 0.2.85 后续修复：分隔线两端按 GUTTER 内缩、导航按钮不吃焦点。
            "sep_row = QHBoxLayout()", "sep_row.setContentsMargins(GUTTER, 0, GUTTER, 0)",
            "t.setFocusPolicy(Qt.NoFocus)",
            "QWidget#gallery { background:transparent; }", "qt_scrollarea_viewport",
            "QWidget#settingshost {{ background:{bg}; }}",
            "def refresh_row_icon", "def tint_pixmap", "icon_pixmap(name, 18, tint, dy=1)",
            "def _set_cwc_thumb", "self._set_cwc_thumb(it)", "def wallpaper_date_text",
            "self._popup.set_owner(self.value_btn)", "def _on_pick(self, item)",
            "self.input.setFixedWidth(82)", "self.findChildren(QWidget)]",
            "class CheckIcon", "class ThumbScrollArea",
            "class AddThumbCard", "def _import_local", "class NativeFileDialog",
            "class StoryButton", "self.photo_story.clicked.connect(self.open_story)",
            "bool(it.get(\"s\")) and not is_local", "QFontMetricsF", "br.center()",
            "gdbus", "monitor", "selectedFiles", "QFileDialog", "_fallback_dialog",
            "self.win_min.clicked.connect(self.hide)",
            "def show_gallery", "def focusOutEvent", "def _check_focus",
            "self._ever_shown", "self._blur_since", "QCursor.pos()",
            "def _workarea_bottom_sample", "self.toast_timer.start(1000)",
            "class ThumbLoadTask", "class ThumbLoadSignals", "QThreadPool",
            "def _on_thumb_loaded", "self._thumb_gen", "self._thumb_inflight",
            "def toggle_fav_by_index",
            // 0.2.89：缩略图心形角标只在该卡允许时绘制/响应；每日壁纸仅已收藏显示，
            // 收藏库整页不显示（列表本身即收藏），避免看不到图标却误触取消收藏。
            "show_fav = (self.view == \"all\" and fav)",
            "def __init__(self, pm, active, fav, c, on_click, on_fav, show_fav=True)",
            "if self.show_fav and hx <= pos.x() <= hx + fs and hy <= pos.y() <= hy + fs:",

            "QPushButton(\"每日壁纸\")",
            // 桌面时间天气浮层 + 功能设置页
            "class WeatherOverlay", "class WeatherIcon", "class WeatherDayRow",
            "def _lunar_info", "def _wx_kind", "def _toggle_expand",
            "def _open_tencent", "tianqi.qq.com/?province=",
            "class SettingsToggle", "class SettingsSegment", "class CitySetting",
            "class CityListPopup", "Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool",
            // 时间下拉复用城市弹窗的自绘圆角（deepin 原生 Qt.Popup 会出方角）。
            "class RoundedCombo(QComboBox)", "self._popup = CityListPopup(c)",
            // 0.2.73 时间下拉崩溃：RoundedCombo 展开时调用 setCurrentRow，
            // CityListPopup 必须代理到内部 QListWidget，否则一点下拉就退出。
            "self.setCurrentRow = self.inner.setCurrentRow",
            "def paintEvent", "fillPath(path, QBrush(QColor(self._c[\"surface\"])))",
            "max_x = min(win.right()",
            "def _build_settings", "def _render_settings",
            "QPushButton(\"功能设置\")", "self.tab_set", "卡片位置",
            "bottom-right", "self.stack.insertWidget(0, self.week)",
            // 点标签恢复各模式壁纸（0.2.65）
            "def _switch_restore_wallpaper", "/viewpick", "self._suppress_apply",
            "/dailymode/leave-fav", "/dailymode/restore",
            // 智能暂停：功能设置页开关，窗口最大化时暂停轮换
            "self.set_pause", "智能暂停", "/smartpause/set?enabled=%d",
            "窗口最大化时暂停壁纸轮换",
            // 0.2.81 设计稿：分组标题 + 壁纸仓库两态 + 假开关全部接线
            "class SettingsSection", "self.set_source", "self.set_mode", "self.set_freq",
            "self.set_city_auto", "self.set_theme_color", "self.set_ui_mode",
            "/prefs", "/prefs/set", "_sync_wallpaper_settings_visibility",
            "_apply_theme_prefs", "QPalette.Highlight", "更换频率", "主题颜色",
            // 0.2.90：显隐以底部 tab 实际视图为准（修复切 tab 后偶尔错位）
            "def _effective_source(self)", "src = source or self._effective_source()",
            "self._sync_wallpaper_settings_visibility()",
            "if v in (\"all\", \"fav\"):", "self._view_before_settings",
            // 0.2.89：深色=黑白（忽略主题色偏好）、深色不被 /data theme 覆盖、
            // 导航 hover 图标跟文字一起变色。
            "c[\"accent\"] = \"#D8DCE3\"", "c[\"accent2\"] = \"#AEB4BF\"",
            "key = (dark, None if dark else accent)",
            "self._system_dark = (theme == \"dark\")", "self._apply_theme_prefs()",
            "hover_color = self.c.get(\"text\")", "def _tab_icon_for(self, tab)",
            "t._hovered = False", "t.installEventFilter(self)",
            "hov = QIcon(icon_pixmap(name, 18, hover_color, dy=1))",
            // 时间字体（0.2.76）：功能设置页下拉 + 浮层动态字号 + 内置字体注册
            "class SettingsFontRow", "self.set_time_font", "def _apply_time_font",
            "time_font_meta", "register_time_fonts", "/weathercfg/set?time_font=",
            "QFontDatabase.addApplicationFont",
        ] {
            assert!(QT_GALLERY_SCRIPT.contains(marker), "缺少脚本标记: {}", marker);
        }
        // 0.2.87：三项设置已从界面移除，圆角按区域固定、值紧凑贴右、
        // 缩略图选中框 1px 圆角、壁纸卡名去强调色。
        for gone in ["self.set_round", "self.set_update_notify", "self.set_wall_notify",
                     "def _on_window_round_change", "def _on_update_notify_toggle",
                     "def _on_wallpaper_notify_toggle"] {
            assert!(!QT_GALLERY_SCRIPT.contains(gone), "已移除的设置项仍在脚本中: {}", gone);
        }
        for marker in ["QLabel#cwcname {{ color:{text}",
                       "QComboBox#setcombo::drop-down",
                       "self.combo.addItem(\"%s ›\" % label, val)",
                       "p.drawPath(path)"] {
            assert!(QT_GALLERY_SCRIPT.contains(marker), "缺少 0.2.87 脚本标记: {}", marker);
        }
        // 0.2.87 第二轮：值贴右自适应宽度、切页异步防抖、失焦加速、托盘 toggle。
        for marker in ["def fit_value_width", "QFontMetricsF(le.font() if le is not None else self.font())",
                       "def fit_value_width(self, pad=30)",
                       // 0.2.89 根治：值文字与箭头改为自绘，不再依赖 QStyle 绘制期内缩
                       // （负 textMargin 在 deepin 实机无效）。两类值控件共用同一绘制函数。
                       "def paint_value_with_arrow", "class ValueArrowButton",
                       "_le.setStyleSheet(\"QLineEdit { color:transparent; }\")",
                       "fm.tightBoundingRect(text)", "def paintEvent(self, e):",
                       // 0.2.89 重影修复：透明背景控件换值后旧字残留，
                       // 按钮先铺卡片底色、combo 改不透明背景，并在缩窄时刷父卡。
                       "p.fillRect(self.rect(), QColor(c.get(\"surface\", \"#ffffff\")))",
                       "parent.update(old.united(self.geometry()).adjusted(-2, -2, 2, 2))",
                       "QComboBox#setcombo { background:%s; border:0; ",
                       // 用户说「重影」实为子像素 AA 彩边；自绘字体必须启用 NoSubpixelAntialias。
                       "font.setStyleStrategy(font.styleStrategy() | QFont.NoSubpixelAntialias)",
                       // 下拉行「两个字」真因：原生 lineEdit 文字没被透明样式挡住，
                       // 与自绘值叠在一起；换成完全不绘制的 lineEdit 子类。
                       "class _NoPaintLineEdit(QLineEdit):",
                       "def paintEvent(self, e):\n        pass\n\n\nclass RoundedCombo",
                       "self.setLineEdit(_le)",
                       "\"自动定位\", \"开启自动定位，关闭后手动搜索\"",
                       "(self.set_city, \"set_city_map\"),",
                       "(self.set_city_auto, \"set_city\"),",
                       "class HttpJsonTask", "class HttpJsonSignals",
                       "self._http_signals.done.connect(self._on_set_wall_done)",
                       "def _on_set_wall_done", "self._switch_timer.start(16)",
                       // 重复点同一 tab：设互斥防止 uncheck 发黑，切页前强制同步 checked 与图标。
                       "t.setAutoExclusive(True)",
                       "for tab, key in ((self.tab_all, \"all\"), (self.tab_fav, \"fav\"),",
                       "tab.setChecked(key == v)",
                       "def _do_switch_view", "grace = 0.6 if not self._ever_shown else 0.06",
                       "now - self._blur_since < 0.08", "parts[0] == \"toggle\"",
                       // 0.2.89 优化：农历表/心形/天气图标缩放走缓存，走马灯二分测量，
                       // 大图幂等短路；删掉不可达的太阳/月亮图标 base64（约 73KB）。
                       "def _lunar_info_cached", "_LUNAR_TABLE = [",
                       "@functools.lru_cache(maxsize=32)\ndef heart_shape",
                       "_WX_SCALED_CACHE = {}", "ck = (name, target)",
                       "fm.width(shown[:mid]) <= room",
                       "iw0 >= expect_w0 * 0.9"] {
            assert!(QT_GALLERY_SCRIPT.contains(marker), "缺少 0.2.87 交互标记: {}", marker);
        }
        // 不可达的太阳/月亮图标 base64 已删除（约 73KB），不应再出现。
        for gone in ["\"moon\": \"iVBOR", "\"sun\": \"iVBOR",
                     "\"moon-cloud\": \"iVBOR", "\"sun-cloud\": \"iVBOR"] {
            assert!(!QT_GALLERY_SCRIPT.contains(gone), "死图标 base64 未删除: {}", gone);
        }
        let tray_src = include_str!("tray.rs");
        assert!(tray_src.contains("const ID_TOGGLE: i32 = 13"), "托盘缺少 toggle ID");
        assert!(tray_src.contains("tx.send(ID_TOGGLE)"), "左键托盘应发 toggle");
        assert!(tray_src.contains("crate::gallery::toggle(port, favorites, state.current_index)"),
                "托盘左键应调用 toggle");
        let gallery_src = include_str!("gallery.rs");
        assert!(gallery_src.contains("pub fn toggle(port: u16, favorites: bool, cur_wall_id: i32)"),
                "gallery 应提供 toggle 命令");
        assert!(gallery_src.contains("format!(\"toggle\\t{view}\\t{cur_wall_id}\\n\")"),
                "toggle 应发 toggle 控制命令");
        assert!(QT_GALLERY_SCRIPT.contains(
            "subcontrol-position:right center; width:0px; border:0;"));
        assert!(!QT_GALLERY_SCRIPT.contains("_open_msn("),
                "七日行已改为跳腾讯天气，不应再保留 MSN 跳转");
        assert!(!QT_GALLERY_SCRIPT.contains("self.list = QListWidget()"),
                "城市搜索弹窗已改自绘圆角窗口，不应再用裸 QListWidget 弹窗");
        // 主窗口自身用 setMask 跟随「窗口圆角」偏好；城市弹层仍需自绘圆角，
        // 不能退回 setMask（deepin 会在四角露方角）。只看弹层类那段代码。
        let popup_start = QT_GALLERY_SCRIPT.find("class CityListPopup").unwrap();
        let popup_end = QT_GALLERY_SCRIPT.find("class RoundedCombo").unwrap();
        let popup = &QT_GALLERY_SCRIPT[popup_start..popup_end];
        assert!(!popup.contains("setMask(QRegion"),
                "城市搜索弹窗不应再依赖窗口遮罩裁圆角（deepin 会露方角）");
        assert!(!QT_GALLERY_SCRIPT.contains("QPushButton(\"图片故事\")"),
                "底部「图片故事」文字按钮应已移除");
    }

    #[test]
    fn time_font_is_wired_end_to_end() {
        // 配置字段 + 路由白名单 + 字体文件 + Qt 渲染，缺一不可。
        let cfg = include_str!("config.rs");
        assert!(cfg.contains("pub time_font: String"));
        let route = include_str!("gallery.rs");
        assert!(route.contains("query_param(&query, \"time_font\")"));
        assert!(route.contains("\"time_font\": c.time_font"));
        for key in ["default", "led", "orbitron", "sharetech", "oxanium", "audiowide",
                    "rajdhani", "grotesk", "wallpoet", "monoton",
                    "tektur", "chakrapetch", "quantico", "aldrich", "electrolize",
                    "blackops", "russo", "keania", "dseg7", "sairastencil", "fugaz"] {
            let needle = format!("\"{}\"", key);
            assert!(route.contains(needle.as_str()), "字体 key 未纳入白名单: {}", key);
        }
        // 20 款随包字体必须存在（系统默认不打包）
        assert!(std::path::Path::new("src/fonts").exists(), "字体目录缺失");
        for f in ["LED.ttf", "Orbitron.ttf", "ShareTechMono.ttf", "Oxanium.ttf",
                  "Audiowide.ttf", "RajdhaniLight.ttf", "SpaceGrotesk.ttf",
                  "Wallpoet.ttf", "Monoton.ttf", "Tektur.ttf", "ChakraPetch.ttf",
                  "Quantico.ttf", "Aldrich.ttf", "Electrolize.ttf", "BlackOpsOne.ttf",
                  "RussoOne.ttf", "KeaniaOne.ttf", "DSEG7Classic.ttf",
                  "SairaStencilOne.ttf", "FugazOne.ttf"] {
            let p = format!("src/fonts/{}", f);
            assert!(std::path::Path::new(&p).exists(), "缺少字体文件: {}", p);
        }
        // package.sh 必须把字体装进 deb
        assert!(include_str!("../package.sh").contains("src/fonts")
                && include_str!("../package.sh").contains("usr/share/fonts/truetype/lithescape"));
    }

    #[test]
    fn time_font_scale_offset_are_per_font() {
        // 配置字段（按字体 map）+ 路由写入 + Qt 三处消费，缺一不可。
        let cfg = include_str!("config.rs");
        assert!(cfg.contains("pub time_font_scale: std::collections::HashMap<String, i32>"));
        assert!(cfg.contains("pub time_font_offset: std::collections::HashMap<String, i32>"));
        let route = include_str!("gallery.rs");
        assert!(route.contains("\"time_font_scale\": c.time_font_scale"));
        assert!(route.contains("\"time_font_offset\": c.time_font_offset"));
        assert!(route.contains("query_param(&query, \"fontscale\")"));
        assert!(route.contains("query_param(&query, \"fontoffset\")"));
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("self.set_font_scale = SettingsComboRow"));
        assert!(qt.contains("self.set_font_pos = SettingsComboRow"));
        assert!(qt.contains("_on_font_scale_change"));
        assert!(qt.contains("_on_font_pos_change"));
        // 字体元数据用具名字段访问，杜绝按位置解包错位导致 Qt 脚本崩溃
        assert!(qt.contains("TimeFont = namedtuple(\"TimeFont\", \"key label family weight bundled\")"));
        assert_eq!(qt.matches("TimeFont(\"").count(), 21, "时间字体清单应为 21 款");
        assert!(qt.contains("font = time_font_meta(key)"));
        assert!(qt.contains("family, weight = font.family, font.weight"));
        assert!(qt.contains("(cfg.get(\"time_font_scale\") or {}).get(key, 100)"));
        assert!(qt.contains("(cfg.get(\"time_font_offset\") or {}).get(key, 0)"));
        // 字号变大时框高联动，避免切底
        assert!(qt.contains("self._time_offset = offset"));
        assert!(qt.contains("h = m[1] + top_h + m[3]"));
        // 原生文件对话框必须显式 setAcceptMode(AcceptOpen)，否则 deepin
        // statusbar 的确认/取消按钮栏不会渲染（只弹纯文件管理器窗口）。
        assert!(qt.contains("'acceptMode'") && qt.contains("\"<0>\""));
        // 系统升级加固：原生 DBus 对话框失效时须降级到 Qt 标准对话框。
        assert!(qt.contains("QFileDialog.getOpenFileNames")
                && qt.contains("def _fallback_dialog"),
                "原生对话框失败时须能降级到 Qt 标准对话框");
    }

    #[test]
    fn weather_content_toggles_are_wired_end_to_end() {
        // 配置字段 + 路由读写 + Qt 设置项 + 可见性/布局，缺一不可。
        let cfg = include_str!("config.rs");
        assert!(cfg.contains("pub show_date: bool"));
        assert!(cfg.contains("pub show_weather: bool"));
        assert!(cfg.contains("show_date: true"));
        assert!(cfg.contains("show_weather: true"));
        let route = include_str!("gallery.rs");
        assert!(route.contains("query_param(&query, \"show_date\")"));
        assert!(route.contains("query_param(&query, \"show_weather\")"));
        assert!(route.contains("\"show_date\": c.show_date"));
        assert!(route.contains("\"show_weather\": c.show_weather"));
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("\"显示日期\""));
        assert!(qt.contains("\"显示天气\""));
        assert!(qt.contains("_on_show_date_toggle"));
        assert!(qt.contains("_on_show_weather_toggle"));
        assert!(qt.contains("_sync_weather_settings_visibility"));
        assert!(qt.contains("def _apply_visibility(self):"));
        assert!(qt.contains("self.right.setVisible(show_weather)"));
        assert!(qt.contains("top_h = max(left_h, weather_h) if show_weather else left_h"));
        // 开关必须直接作用于浮层，不能只等后端回发 weathercfg 命令。
        assert!(qt.contains("def apply_content_flags(self, show_date=None, show_weather=None):"));
        assert!(qt.contains("self.weather.apply_content_flags(show_date=on)"));
        assert!(qt.contains("self.weather.apply_content_flags(show_weather=on)"));
    }

    #[test]
    fn weather_card_styles_are_wired_end_to_end() {
        // 数据结构：两种风格常量 + 快照/应用方法 + 顶层 style 字段。
        let cfg = include_str!("config.rs");
        assert!(cfg.contains("pub struct WeatherStyleCfg"));
        assert!(cfg.contains("pub style: String"));
        assert!(cfg.contains("pub styles: std::collections::HashMap<String, WeatherStyleCfg>"));
        assert!(cfg.contains("WEATHER_STYLES"));
        for key in ["classic", "minimal"] {
            assert!(cfg.contains(&format!("(\"{}\",", key)));
        }
        // glass/temp 已下线，不能出现在可选风格目录里。
        assert!(!cfg.contains("(\"glass\","));
        assert!(!cfg.contains("(\"temp\","));
        assert!(cfg.contains("pub fn snapshot_style(&self)"));
        assert!(cfg.contains("pub fn apply_style(&mut self, key: &str)"));
        // 路由：GET 返回 style/styles，SET 支持切换并同步快照。
        let route = include_str!("gallery.rs");
        assert!(route.contains("query_param(&query, \"style\")"));
        assert!(route.contains("\"style\": c.style"));
        assert!(route.contains("\"styles\": c.styles"));
        assert!(route.contains("c.snapshot_style()"));
        // Qt：两种风格参数表 + 风格控件 + 设置面板改名 + 切换回调。
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("_STYLE_METRICS"));
        for key in ["classic", "minimal"] {
            assert!(qt.contains(&format!("\"{}\":", key)));
        }
        assert!(!qt.contains("\"glass\""));
        assert!(!qt.contains("\"temp\": \""));
        assert!(qt.contains("\"卡片风格\""));
        assert!(qt.contains("\"卡片大小\""));
        assert!(qt.contains("\"时钟天气\""));
        assert!(qt.contains("def _on_style_change(self, val):"));
        assert!(qt.contains("def _stage_style(self, met):"));
        assert!(qt.contains("http_json(\"/weathercfg/set?style=\" + val)"));
        // 按示意图排版：极致简约竖线分隔横排，无底色。
        assert!(!qt.contains("self.temp_panel"));
        assert!(qt.contains("self.min_panel"));
        assert!(qt.contains("self.m3_sep"));
        assert!(qt.contains("self._apply_alt_geometry(small)"));
        // 经典风格必须零回归：中性倍率 + 独立面板显隐。
        assert!(qt.contains("\"classic\": dict(time=1.0, temp=1.0, icon=1.0, lunar=True, range=True"));
        assert!(qt.contains("panel=\"top\""));
    }

    #[test]
    fn style_switch_does_not_break_size_sync() {
        // 回归测试：切风格时 _sync_style_controls 曾把 'classic' 强转 int
        // 抛 ValueError，打断 set_size/reload_cfg，出现「面板大图、浮层小图」。
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("if isinstance(val, str):"),
                "SettingsComboRow.set_value 必须先按字符串 itemData 匹配");
        assert!(qt.contains("_write_exception(\"_sync_style_controls\")"),
                "单个控件同步异常不能打断后续 reload_cfg");
        // reload_cfg 短路分支也要同步 size/position 实例字段。
        assert!(qt.contains("self.size_mode = cfg.get(\"size\", \"big\")"),
                "短路分支前必须同步 size_mode");
        // 下拉选中项白字看不清：自绘弹层必须显式定义选中态。
        assert!(qt.contains("QListWidget#citylist::item:selected"),
                "城市/风格弹层必须设置 ::item:selected 配色");
    }

    #[test]
    fn minimal_style_time_font_controls_are_supported() {
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("def _alt_time_font(self, label, px, scale=100, offset=0):"),
                "极致简约时间字体必须接受字号倍率与位置偏移");
        assert!(qt.contains("time_px = self._alt_time_font(self.m3_time, base_time_px, scale, offset)"),
                "极致简约几何必须把倍率/偏移应用到时间");
        assert!(qt.contains("self.m3_time.setGeometry(0, offset + ink_y, tw, th)"),
                "位置偏移必须用绝对定位平移时间，不能用 padding 撑大布局");
        assert!(qt.contains("ink_y = int(round(-getattr(self, \"_m3_ink_bias\", 0.0)))"),
                "绝对定位必须叠加字体墨迹中心补偿，个别字体默认位置才不会偏高/偏低");
        assert!(qt.contains("def time_ink_bias(font):") &&
                qt.contains("self._m3_ink_bias = time_ink_bias(self.m3_time.font())"),
                "墨迹补偿必须走公共函数，新增字体注册到 TIME_FONTS 即自动适用");
        assert!(qt.contains("self.m3_time.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)"),
                "时间必须左对齐，短文本才不会居中贴到竖线");
        assert!(!qt.contains("font_supported = style != \"minimal\""),
                "极致简约不能再隐藏字体三项设置");
        assert!(qt.contains("MINI_SMALL_SCALE = 230.0 / 320.0"),
                "极致简约小图必须与大图共用单一等比缩放系数");
        assert!(qt.contains("k = self.MINI_SMALL_SCALE if small else 1.0"),
                "大小图尺寸必须由同一系数推导");
        assert!(qt.contains("base_time_px = px(80)"),
                "时间基准必须参与等比缩放");
        assert!(qt.contains("temp_px = px(34)") && qt.contains("date_px = px(21)"),
                "温度/日期字号必须参与等比缩放");
        assert!(qt.contains("icon_sz = px(38)") && qt.contains("base_sep_h = px(68)"),
                "天气图标/竖线必须参与等比缩放");
        assert!(qt.contains("gap = px(14)") && qt.contains("self.m3_top.layout().setSpacing(px(4))"),
                "横排间距也必须等比缩放");
        assert!(!qt.contains("45 if small else 80"),
                "不能再给小图单独写死时间字号");
        assert!(qt.matches("self.min_panel.layout().activate()").count() >= 2,
                "占位块尺寸变化后必须再次激活布局，避免极端字号/偏移裁切时间");
    }

    #[test]
    fn time_width_uses_88_reference_and_widest_digit_guard() {
        let qt = include_str!("gallery_qt.py");
        // 视觉标准以 88:88 为准：字号不按最宽数字压缩，避免宽体字被压小。
        assert!(qt.contains("w_ref = QFontMetricsF(f).width(\"88:88\")"),
                "字号压缩比必须以 88:88 为标准，不能按最宽数字");
        assert!(qt.contains("def _fit_time_width(font):"),
                "浮光掠影仍保留按字体微调字间距的逻辑");
        assert!(qt.contains("font.setLetterSpacing(QFont.AbsoluteSpacing, tighten)"),
                "浮光掠影字距收紧必须温和且与字体字宽挂钩");
        // 浮光掠影：holder 按 88:88 定宽，label 自身用最宽数字防裁。
        assert!(qt.contains("QFontMetricsF(self.lbl_time.font()).width(\"88:88\")"),
                "浮光掠影 holder 必须以 88:88 为标准宽度");
        assert!(qt.contains("def _widest_time_width(font):"),
                "必须保留最宽数字测量，用于浮光掠影 label 的防裁兜底");
        assert!(qt.contains("need_w = self.time_holder.width() + self.right.sizeHint().width() + m[0] + m[2]"),
                "浮光掠影极端字号必须自动加宽卡片，避免天气列被挤");
        // 极致简约：按当前文本宽度动态布局，竖线/天气靠右固定，时间向左扩展。
        assert!(qt.contains("QFontMetricsF(self.m3_time.font()).width(self.m3_time.text())"),
                "极致简约时间占位必须按当前文本宽度，字符变宽时向左扩展");
        assert!(qt.contains("need_w = tw + gap * 2 + 1 + right_w + m[0] + m[2]"),
                "极致简约卡片宽度必须动态，右侧竖线/天气固定");
        assert!(qt.contains("base_w = int(math.ceil(need_w))"),
                "极致简约不能再固定卡片宽度，否则宽数字会挤到竖线");
        assert!(qt.contains("self._m3_time_w = tw"),
                "必须记录时间宽度，分钟变化时才重算几何避免闪烁");
        assert!(qt.contains("if w_need != getattr(self, \"_m3_time_w\", None):"),
                "极致简约必须在时间文本宽度变化时重算几何");
    }

    #[test]
    fn minimal_hides_and_ignores_content_toggles() {
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("极致简约固定显示日期与天气"),
                "极致简约必须固定显示天气，不受 show_weather 开关影响");
        assert!(qt.contains("self.m3_sep.setVisible(True)") &&
                qt.contains("self.m3_right.setVisible(True)"),
                "极致简约天气侧不能因开关被隐藏");
        assert!(qt.contains("base_top_h = px(116)"),
                "极致简约不能再按 show_weather=false 收紧高度");
        assert!(qt.contains("if style == \"minimal\":") &&
                qt.contains("self.set_show_date.setVisible(False)") &&
                qt.contains("self.set_show_weather.setVisible(False)"),
                "极致简约下两个内容开关必须隐藏");
    }

    #[test]
    fn weather_click_routes_by_style_and_size() {
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("def _weather_clicked(self):"),
                "天气点击必须走统一分流入口");
        assert!(qt.contains("if self._style_key() == \"classic\" and self.size_mode == \"big\":"),
                "只有浮光掠影大图保持点击天气展开七天");
        assert!(qt.contains("self._toggle_expand()"),
                "浮光掠影大图原有展开行为必须保留");
        assert!(qt.contains("self._open_tencent()"),
                "其余情况点击天气应打开腾讯天气");
        assert!(qt.matches("w.mouseReleaseEvent = lambda e: self._weather_clicked()").count() >= 2,
                "经典天气列与极致简约天气侧都必须绑定新分流入口");
        assert!(qt.contains("self.m3_icon, self.m3_temp, self.m3_date, self.m3_right"),
                "极致简约天气侧（图标/温度/日期范围）必须可点击跳腾讯天气");
        assert!(qt.contains("for w in (self.icon_cell, self.lbl_temp, self.lbl_range):"),
                "浮光掠影天气列仍保留原有点击区域");
    }

    #[test]
    fn time_offset_does_not_move_other_labels() {
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("self.time_holder = QWidget()"),
                "经典风格时间必须放在占位 widget 里，避免撑大布局");
        assert!(qt.contains("self.lbl_time.setParent(self.left)"),
                "经典时间 label 必须绝对定位，不参与布局");
        assert!(qt.contains("self.lbl_time.setGeometry(tx, off + ink_y, self.lbl_time.width(), time_h)"),
                "时间偏移须叠加墨迹中心补偿，天气隐藏时 tx 让时间贴右列保持右边距");
        assert!(qt.contains("tx = 0 if show_weather else max(0, self.left.width() - self.lbl_time.width())"),
                "关闭天气后时间必须贴左列右缘，否则不同字体屏幕右边距会乱跳");
        assert!(qt.contains("time_h 是日期/农历/天气列的布局基准"),
                "墨迹补偿绝不能改 time_h，否则日期/农历/天气整列会被推走");
        assert!(qt.contains("ink_y = int(round(-time_ink_bias(self.lbl_time.font())))"),
                "经典墨迹补偿必须走公共函数，新字体才能自动适用");
        assert!(!qt.contains("time_h += abs(getattr(self, \"_time_offset\", 0))"),
                "时间框高度不能再计入偏移，否则日期/天气整列会被推走");
        assert!(qt.contains("self.m3_time.setParent(self.m3_time_holder)"),
                "极致简约时间也必须绝对定位");
        assert!(qt.contains("self.m3_time.setGeometry(0, offset + ink_y, tw, th)"),
                "极致简约时间偏移必须相对 holder 定位，并叠加墨迹中心补偿");
    }

    #[test]
    fn time_combos_support_mouse_wheel() {
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("self.combo.on_wheel = self._on_wheel"),
                "时间字体下拉必须支持滚轮");
        assert!(qt.contains("wheel=True, wheel_step=-1"),
                "上下位置下拉必须支持滚轮，且上滚对应上移");
        assert!(qt.contains("\"时间字号\", \"当前字体的数字大小\", scale_opts, cur_scale, c, wheel=True"));
        assert!(qt.contains("def wheelEvent(self, e):"));
        assert!(qt.contains("if cb is not None and _is_descendant(self, obj):"),
                "弹层内滚轮必须转给宿主下拉，不能滚动菜单");
        // isAncestorOf 只接受 QWidget；QWindow 需安全过滤，否则异常打断事件处理。
        assert!(qt.contains("def _is_descendant(parent, obj):"));
    }

    #[test]
    fn weather_toggle_reasserts_below_after_show() {
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("def _reassert_below(self):"));
        assert!(qt.contains("self._reassert_below()"),
                "重新显示天气卡片后必须重发 EWMH BELOW，避免盖住其它窗口");
        assert!(qt.contains("cfg = dict(getattr(self.weather, \"cfg\", None) or {})"),
                "启动命令只能更新基础字段，不能覆盖持久化的字体设置");
    }

    #[test]
    fn weather_overlay_font_state_survives_restart() {
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("self.weather.reload_cfg()"),
                "启动时应从磁盘恢复天气浮层配置");
        assert!(qt.contains("cfg.update({"),
                "Rust 启动命令只能 merge 基础字段，不能清空字体配置");
    }

    #[test]
    fn time_style_controls_do_not_restart_overlay() {
        let qt = include_str!("gallery_qt.py");
        // 字号/位置的 itemData 是 int：信号必须是 object，不能是 str，
        // 否则 emit 抛 TypeError，回调不执行（用户看到「改了没反应」）。
        assert!(qt.contains("class SettingsComboRow(QWidget):"));
        assert!(qt.contains("changed = pyqtSignal(object)"));
        assert!(qt.contains("self.weather.apply_time_style(key, scale=val)"));
        assert!(qt.contains("self.weather.apply_time_style(key, offset=val)"));
        // 纯样式变更只重排，不走 show/hide + 联网刷新。
        assert!(qt.contains("basic_same = bool(old) and all(old.get(k) == cfg.get(k) for k in basic_keys)"),
                "非样式字段未变时必须只重排，否则天气卡片会 show/hide 重启");
        assert!(qt.contains("_settings_busy_until = time.time() + 20"),
                "样式调整期间必须屏蔽看门狗自杀");
        assert!(qt.contains("if time.time() < getattr(self, \"_settings_busy_until\", 0):"),
                "看门狗未屏蔽设置期请求");
        assert!(qt.contains("def apply_time_style(self, key, scale=None, offset=None):"));
        assert!(qt.contains("避免一次字体切换把整张天气卡片带崩"),
                "字体渲染缺少异常回退，可能把卡片带崩");
    }

    #[test]
    fn font_change_cannot_crash_weather_overlay() {
        let qt = include_str!("gallery_qt.py");
        // Python 层兜底：漏网异常只记日志，绝不把常驻画廊/天气卡片带崩。
        assert!(qt.contains("def _install_exception_guard():"));
        assert!(qt.contains("_install_exception_guard()"),
                "main() 必须安装全局异常钩子");
        assert!(qt.contains("sys.excepthook = hook"));
        // CSS 字重必须转成 Qt 合法值：setWeight(500) 实测会变成 116。
        assert!(qt.contains("def _qt_weight(weight):"));
        assert!(qt.contains("f.setWeight(_qt_weight(weight))"));
        assert!(qt.contains("f.setWeight(_qt_weight(400))"));
        // 字体相关槽/布局全部包一层：异常只回退默认字体，不冒泡。
        assert!(qt.matches("@_guard_slot").count() >= 6,
                "字体回调与布局缺少异常隔离");
        assert!(qt.contains("def _fallback_time_font(self):"));
        assert!(qt.contains("self._fallback_time_font()"));
        assert!(qt.contains("def _apply_geometry_impl(self):"));
        // 看门狗先看父进程：Rust 还活着时，后端线程忙导致的 TCP 抖动不算退出。
        assert!(qt.contains("def _parent_alive():"));
        assert!(qt.contains("if self._parent_alive():"));
    }

    #[test]
    fn time_font_scale_uses_wheel_and_signed_position_labels() {
        let qt = include_str!("gallery_qt.py");
        // 三个时间下拉都启用滚轮：字号上滚加大；位置列表上方是“+”，上滚上移。
        assert!(qt.contains("wheel=False, wheel_step=1):"));
        assert!(qt.contains("self.combo.on_wheel = self._on_wheel"));
        assert!(qt.contains("def wheelEvent(self, e):"),
                "QComboBox 默认滚轮会连菜单一起滚，必须覆盖");
        assert!(qt.contains("cb = getattr(owner, \"on_wheel\", None)"),
                "弹层里的滚轮也要调字号而不是滚菜单");
        assert!(qt.contains("step = self._wheel_step if delta > 0 else -self._wheel_step"));
        assert!(qt.contains("cur_scale, c, wheel=True"));
        // 位置文案：上为正、下为负。
        assert!(qt.contains("(\"+%d\" % -v) if v < 0 else (\"-%d\" % v) if v > 0 else \"适中\""));
        assert!(qt.contains("(\"+%d\" % -int(val) if int(val) < 0 else \"-%d\" % int(val))"));
        assert!(!qt.contains("上移 %d"), "旧的上移提示仍在");
        assert!(!qt.contains("下移 %d"), "旧的下移提示仍在");
    }

    #[test]
    fn local_http_bypasses_proxy_and_watchdog_uses_tcp() {
        let qt = include_str!("gallery_qt.py");
        // 本机 HTTP 必须绕过 http_proxy：代理 502/超时会让看门狗误杀常驻进程。
        assert!(qt.contains("_LOCAL_OPENER = urllib.request.build_opener("));
        assert!(qt.contains("urllib.request.ProxyHandler({})"));
        assert!(qt.contains("with _LOCAL_OPENER.open(BASE + path, timeout=timeout)"));
        // 看门狗只探后端 TCP 端口，HTTP 层抖动不再计入「父进程已退出」。
        assert!(qt.contains("s = socket.create_connection((\"127.0.0.1\", PORT), timeout=2)"));
        // 仅窗口图标允许读 /favicon.png；看门狗段必须已换成 TCP 探测。
        assert_eq!(qt.matches("http_get(\"/favicon.png\", timeout=2)").count(), 1,
                   "看门狗仍在用 HTTP 响应判断存活");
    }

    #[test]
    fn dropdown_popups_close_on_outside_click() {
        let qt = include_str!("gallery_qt.py");
        // 自绘圆角弹层补上 Qt.Popup 自带的「点外面收起」行为。
        assert!(qt.contains("app.installEventFilter(self)"));
        assert!(qt.contains("def eventFilter(self, obj, e):"));
        // 0.2.84：只在 press 时判外部点击，避免 X11 下 release 错位误关；
        // 事件目标可能是 QWindow，需用 _is_popup_self 兼容。
        assert!(qt.contains("elif t == QEvent.MouseButtonPress:"));
        assert!(qt.contains("if _is_popup_self(self, obj):"));
        assert!(qt.contains("self._popup.set_owner(self)"));
        assert!(qt.contains("self.list.set_owner(self.input)"));
        // 0.2.87：下拉宽度按「值 ›」自适应，右边缘贴到行末（用户截图红框反馈）。
        assert!(qt.contains("def fit_value_width"), "下拉应支持按值自适应宽度");
        assert!(qt.matches("self.combo.fit_value_width()").count() >= 2,
                "字体行与通用下拉行都应使用自适应宽度");
        assert!(!qt.contains("self.combo.setFixedSize(110, 28)"),
                "不应再固定 110px 宽（否则值文字离右边缘一截）");
        assert!(qt.contains("class RightAlignDelegate"), "设置值应统一右对齐");
        assert!(qt.contains("self.nav_sep.setObjectName(\"navsep\")"),
                "底部导航上方应有分隔线");
        assert!(qt.contains("sep_row.addWidget(self.nav_sep)"),
                "分隔线应放在带 GUTTER 的布局里，两端与上方内容对齐");
        assert!(qt.contains("t.setFocusPolicy(Qt.NoFocus)"),
                "底部导航不应残留蓝色焦点框");
        // 0.2.83：城市输入框收窄到 82px，与右侧值区/时间下拉协调。
        assert!(qt.contains("self.input.setFixedWidth(82)"));
    }

    #[test]
    fn time_style_ranges_are_narrow() {
        let qt = include_str!("gallery_qt.py");
        let route = include_str!("gallery.rs");
        assert!(qt.contains("TIME_SCALE_VALUES = (80, 90, 100, 110, 120)"));
        assert!(qt.contains("TIME_OFFSET_VALUES = (-15, -10, -5, 0, 5, 10, 15)"));
        assert!(qt.contains("for v in TIME_SCALE_VALUES"));
        assert!(qt.contains("for v in TIME_OFFSET_VALUES"));
        assert!(qt.contains("TIME_SCALE_MIN, TIME_SCALE_MAX = TIME_SCALE_VALUES[0], TIME_SCALE_VALUES[-1]"));
        assert!(qt.contains("TIME_OFFSET_MIN, TIME_OFFSET_MAX = TIME_OFFSET_VALUES[0], TIME_OFFSET_VALUES[-1]"));
        assert!(route.contains("n.clamp(80, 120)"));
        assert!(route.contains("n.clamp(-15, 15)"));
    }

    #[test]
    fn wide_font_scale_is_not_cancelled() {
        let qt = include_str!("gallery_qt.py");
        // 压缩比按参考字号量一次后固定：旧写法 base*limit/w 中 w 与 base
        // 成正比，把 scale 完全抵消，宽体字三档字号最终一样。
        assert!(qt.contains("w_ref = QFontMetricsF(f).width(\"88:88\")"),
                "压缩比必须以 88:88 为视觉标准量一次后固定，不能按最宽数字");
        assert!(qt.contains("ratio = limit_ref / w_ref"));
        assert!(qt.contains("base_ref * scale / 100.0 * ratio"));
        // Qt 缓存 label.font() 导致框高用首次字号，必须记录实际字号。
        assert!(qt.contains("self._time_px = f.pixelSize()"));
        assert!(qt.contains("time_px = getattr(self, \"_time_px\", None)"));
        // 老配置里的超范围档位要钳到最近合法值，否则切换字体后下拉
        // 停留在上一款的值，用户再点同一档位不触发信号。
        assert!(qt.contains("v = min(vals, key=lambda x: abs(x - v))"));
    }

    #[test]
    fn first_frame_geometry_no_time_date_overlap() {
        let qt = include_str!("gallery_qt.py");
        // 开机首帧必须在构造期就用磁盘配置 + 真实时间文本算好几何。
        // 此前只靠 _tick 里 minimal 且 isVisible() 才重算，构造期窗口未 show，
        // 时间/日期/天气全堆在 (0,0)，天气没拿到时看不到配置刷新就一直重叠。
        assert!(qt.contains("_boot_cfg = self._read_weather_cfg_file()"),
                "构造期必须直读磁盘配置，不能等 3 秒兜底");
        assert!(qt.contains("self.lbl_time.setText(_now.strftime(\"%H:%M\"))"),
                "首帧必须先填真实时间，不能用 --:-- 占位定宽");
        assert!(qt.contains("self._sync_alt_panels()\n            self._apply_geometry()"),
                "首帧必须在填完文本后算一次几何");
        // 天气晚到会改写 m3_date（变长），未展开时也必须重算几何，
        // 否则只有日期时定宽的卡片会让日期文字溢出右缘。
        assert!(qt.contains("geo_key = (self.m3_date.text(), self.lbl_temp.text())"),
                "天气变化必须能触发几何重算");
        assert!(qt.contains("geo_key != getattr(self, \"_prev_geo_key\", None)"),
                "天气文本变化时必须重排，且数据未变时跳过避免无谓 move");
    }

    #[test]
    fn weather_day_row_columns_have_equal_width() {
        let qt = include_str!("gallery_qt.py");
        // 七日预报：日期列与右侧温度列等宽，日期居中占满该列。
        assert!(qt.contains("dt.setFixedWidth(64)"));
        assert!(qt.contains("dt.setAlignment(Qt.AlignHCenter | Qt.AlignVCenter)"));
        assert!(qt.contains("temp.setFixedWidth(64)"));
    }

    #[test]
    fn source_font_song_is_removed() {
        let qt = include_str!("gallery_qt.py");
        let route = include_str!("gallery.rs");
        assert!(!qt.contains("(\"song\","), "思源宋体仍在字体清单里");
        assert!(!qt.contains("\"思源宋体\""), "思源宋体仍在下拉文案里");
        assert!(!route.contains("\"song\""), "思源宋体仍在后端白名单里");
        assert!(qt.contains("not in {f.key for f in TIME_FONTS}"),
                "老配置里的 song 未回退到默认字体");
    }

    #[test]
    fn smart_pause_is_wired_end_to_end() {
        // 后端路由 + 常驻检测线程 + 两处轮播检查 + 前端开关，缺一不可。
        let route = include_str!("gallery.rs");
        assert!(route.contains("path == \"/smartpause\""));
        assert!(route.contains("path == \"/smartpause/set\""));
        assert!(route.contains("crate::smart_pause::clear_pause()"));
        let main = include_str!("main.rs");
        assert!(main.contains("spawn_smart_pause()"));
        let tray = include_str!("tray.rs");
        assert_eq!(tray.matches("crate::smart_pause::is_paused()").count(), 2,
                   "收藏轮播与每日壁纸定时切换都要检查智能暂停");
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("/smartpause"));
        assert!(qt.contains("窗口最大化时暂停壁纸轮换"));
        assert!(!qt.contains("blacklist"), "智能暂停不应带进程名单等非相关设置");
    }

    #[test]
    fn qt_core_imports_are_complete() {
        // 0.2.34 曾因 QProcess/QObject 被误放进 QtWidgets 导入、且 QtCore 漏导入，
        // 导致画廊进程启动即 ImportError 崩溃、托盘点击弹不出窗口。
        // py_compile 只查语法不查导入，故这里直接校验导入行，防止复发。
        let core_line = QT_GALLERY_SCRIPT
            .lines()
            .find(|l| l.contains("from PyQt5.QtCore import"))
            .expect("须有 QtCore 导入");
        // QtCore 块是多行括号导入，取到闭合括号为止
        let core_start = QT_GALLERY_SCRIPT.find(core_line).unwrap();
        let core_end = QT_GALLERY_SCRIPT[core_start..]
            .find(')')
            .map(|i| core_start + i)
            .unwrap();
        let core_block = &QT_GALLERY_SCRIPT[core_start..=core_end];
        for name in ["QTimer", "pyqtSignal", "QProcess", "QObject"] {
            assert!(core_block.contains(name), "QtCore 导入缺少: {}", name);
        }
        // QProcess/QObject 绝不能出现在 QtWidgets 导入块里
        let w_start = QT_GALLERY_SCRIPT.find("from PyQt5.QtWidgets import").unwrap();
        let w_end = QT_GALLERY_SCRIPT[w_start..].find(')').map(|i| w_start + i).unwrap();
        let widgets_block = &QT_GALLERY_SCRIPT[w_start..=w_end];
        assert!(!widgets_block.contains("QProcess"), "QProcess 不属于 QtWidgets");
        assert!(!widgets_block.contains("QObject"), "QObject 不属于 QtWidgets");
    }

    #[test]
    fn local_wallpaper_uses_original_path_and_daily_only_bing() {
        // 本地导入的壁纸直接引用原文件，不复制进软件图库；
        // /img 读取时本地图走 file:// 原路径，必应图走画廊缓存。
        let route = include_str!("gallery.rs");
        let img_start = route.find("if let Some(rest) = path.strip_prefix(\"/img/\")").unwrap();
        let img_end = route.find("} else if let Some(rest) = path.strip_prefix(\"/set/\")").unwrap();
        let img_route = &route[img_start..img_end];
        assert!(img_route.contains("starts_with(\"file://\")"),
                "/img 须对本地图读原路径");
        assert!(img_route.contains("gallery_path(&item.meta)"),
                "必应图仍走画廊缓存");

        let import_start = route.find("fn import_local(").unwrap();
        let import_end = route.find("fn set_wallpaper(").unwrap();
        let import = &route[import_start..import_end];
        assert!(!import.contains("std::fs::write(&dest"),
                "本地图不应复制进壁纸目录");
        assert!(!import.contains("std::fs::write(&thumb"),
                "本地图不应复制进画廊缓存");

        // 「每日壁纸」视图只显示必应：前端 all 视图排除 local_ 前缀。
        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("not x.get(\"d\", \"\").startswith(\"local_\")"),
                "每日壁纸视图须排除本地导入图");
    }

    #[test]
    fn missing_wallpaper_is_downloaded_on_demand() {
        // /img 只读本地缓存会让未点开的归档壁纸永久 404（缩略图灰色），
        // 必须在文件缺失时补下载；/thumb 走 640x360 小图，失败回退大图。
        let route = include_str!("gallery.rs");
        let img_start = route.find("if let Some(rest) = path.strip_prefix(\"/img/\")").unwrap();
        let thumb_start = route.find("} else if let Some(rest) = path.strip_prefix(\"/thumb/\")").unwrap();
        let set_start = route.find("} else if let Some(rest) = path.strip_prefix(\"/set/\")").unwrap();
        let img_route = &route[img_start..thumb_start];
        let thumb_route = &route[thumb_start..set_start];
        assert!(img_route.contains("if !p.exists()") && img_route.contains("ensure_large(item)"),
                "/img 须在缓存缺失时按需补下载大图");
        assert!(thumb_route.contains("ensure_thumb(item)"),
                "/thumb 须走缩略图小图接口");
        assert!(thumb_route.contains("ensure_large(item)"),
                "/thumb 小图下载失败须回退大图");
        assert!(route.contains("fn thumb_path(") && route.contains("_640x360.jpg"),
                "缩略图小图须用独立缓存路径");

        let qt = include_str!("gallery_qt.py");
        assert!(qt.contains("\"/thumb/%d.jpg\""),
                "前端缩略图须走 /thumb 小图接口");
        assert!(qt.contains("\"/img/%d.jpg\""),
                "前端大图仍走 /img，失败回退须保留");
    }

    #[test]
    fn qt_startup_handshake_does_not_drop_first_click() {
        // 首次点击「没反应」根因：spawn 成功后永久占用 QT_SPAWNING，
        // 预热进程尚未监听控制端口时点击会拿不到标志而直接放弃。
        let src = include_str!("gallery.rs");
        let start = src.find("fn spawn_qt_gallery").unwrap();
        let end = src.find("/// 向常驻的 PyQt5 画廊发一行控制命令").unwrap();
        let spawn = &src[start..end];
        assert!(spawn.contains("if qt_ctrl_alive()"),
                "已有常驻进程时不应重复 spawn");
        assert!(spawn.contains("QT_SPAWN_COOLDOWN_MS"),
                "刚拉起过应进入冷却期，避免两个进程抢控制端口");
        assert!(spawn.contains("QT_SPAWNING.store(false, Ordering::Release);"),
                "无论成败都须释放拉起标志");
        assert!(spawn.contains("env_remove(\"QT_QPA_PLATFORM_PLUGIN_PATH\")"),
                "须清除外部注入的插件路径，防止 Qt5 加载 Qt6 插件崩溃");
        assert!(spawn.contains("env_remove(\"QT_PLUGIN_PATH\")"));
        assert!(spawn.contains("XDG_SESSION_TYPE"),
                "Wayland 会话须留下诊断日志");
        let open_start = src.find("pub fn open(").unwrap();
        let open = &src[open_start..];
        assert!(open.contains("0..200"),
                "首次冷启动等待窗口须足够长（原 1.5s 太短）");
    }

    #[test]
    fn weathercfg_auto_locate_reloads_overlay() {
        // 「城市定位」开启时必须立刻补做 IP 定位并通知浮层，
        // 不能只写 auto_located=1 等下次启动才回填（用户看到没生效）。
        let src = include_str!("gallery.rs");
        let start = src.find("path == \"/weathercfg/set\"").unwrap();
        let end = src.find("path == \"/smartpause\"").unwrap();
        let route = &src[start..end];
        assert!(route.contains("crate::weather::ensure_location()"));
        assert!(route.contains("cmd2 = format!(\"weathercfg"));
    }

    #[test]
    fn browser_gallery_routes_removed() {
        // 旧浏览器画廊的 /、/index.html、/view 已移除；
        // 本地端口只剩图片/数据接口供 PyQt5 原生画廊使用。
        use std::io::{Read, Write};
        for req_path in ["/", "/index.html", "/view"] {
            let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let addr = listener.local_addr().unwrap();
            let mut client = std::net::TcpStream::connect(addr).unwrap();
            let (mut server, _) = listener.accept().unwrap();
            let worker = std::thread::spawn(move || handle(&mut server, &shared()));
            client
                .write_all(
                    format!("GET {} HTTP/1.1\r\nHost: localhost\r\n\r\n", req_path).as_bytes(),
                )
                .unwrap();
            let mut resp = String::new();
            client.read_to_string(&mut resp).unwrap();
            worker.join().unwrap();
            assert!(resp.starts_with("HTTP/1.1 404"), "{} 应返回 404: {}", req_path, resp);
        }
    }
}
