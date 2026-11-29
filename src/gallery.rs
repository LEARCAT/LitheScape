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

/// 从大图直链提取 id，拼出 1920x1080 画廊图
fn gallery_url(image_url: &str) -> String {
    if let Some(pos) = image_url.rfind('_') {
        format!("{}_1920x1080.jpg", &image_url[..pos])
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

/// 释放内嵌的 PyQt5 脚本到缓存目录。内容变化才重写，避免每次启动都写盘。
fn ensure_qt_script() -> Option<PathBuf> {
    let path = qt_script_path();
    if let Some(parent) = path.parent() {
        if std::fs::create_dir_all(parent).is_err() {
            return None;
        }
    }
    let want = QT_GALLERY_SCRIPT.as_bytes();
    let fresh = std::fs::read(&path).map(|b| b == want).unwrap_or(false);
    if !fresh && std::fs::write(&path, want).is_err() {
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
        use std::process::Stdio;
        std::process::Command::new("python3")
            .arg(&script)
            .arg(port.to_string())
            .arg(QT_CTRL_PORT.to_string())
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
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
                gallery_path(&item.meta)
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
        let json = serde_json::json!({ "ok": ok, "msg": msg }).to_string();
        respond(
            stream,
            200,
            "application/json; charset=utf-8",
            json.as_bytes(),
        );
    } else if let Some(rest) = path.strip_prefix("/fav/") {
        // /fav/<index> —— 收藏 / 取消收藏，返回切换后的状态
        let idx: i32 = rest.parse().unwrap_or(0);
        let (ok, fav) = toggle_favorite(shared, idx);
        let json = serde_json::json!({ "ok": ok, "fav": fav }).to_string();
        respond(
            stream,
            200,
            "application/json; charset=utf-8",
            json.as_bytes(),
        );
    } else if path == "/favcfg" {
        // 读取收藏自动更换设置
        let c = crate::config::load_fav_slideshow();
        let json = serde_json::json!({
            "enabled": c.enabled,
            "interval": c.interval,
            "unit": c.unit,
        })
        .to_string();
        respond(
            stream,
            200,
            "application/json; charset=utf-8",
            json.as_bytes(),
        );
    } else if path == "/favcfg/set" {
        // 保存收藏自动更换设置。勾选/改时间都只记配置，不立即换壁纸：
        // 计时起点设为当前时刻，轮播线程按用户选定的间隔到期后才切第一张。
        let mut c = crate::config::load_fav_slideshow();
        if let Some(v) = query_param(&query, "enabled") {
            c.enabled = v == "1" || v.eq_ignore_ascii_case("true");
        }
        if let Some(v) = query_param(&query, "interval") {
            if let Ok(n) = v.parse::<u64>() {
                c.interval = n;
            }
        }
        if let Some(v) = query_param(&query, "unit") {
            if matches!(v.as_str(), "sec" | "min" | "hour" | "day" | "login" | "wake") {
                if c.unit != v && (v == "login" || v == "wake") {
                    // 登录/唤醒模式只在程序启动时切一次，清掉旧时间戳保证下次启动生效。
                    c.last_switch.clear();
                    c.last_enddate.clear();
                }
                c.unit = v;
            }
        }
        // 首次开启时补上计时起点，避免轮播线程把「从未切换过」当成立即到期。
        if c.enabled && c.last_switch.is_empty() {
            c.last_switch = chrono::Local::now().timestamp().to_string();
        }
        crate::config::save_fav_slideshow(&c);
        let json = serde_json::json!({
            "ok": true,
            "enabled": c.enabled,
            "interval": c.interval,
            "unit": c.unit,
        })
        .to_string();
        respond(
            stream,
            200,
            "application/json; charset=utf-8",
            json.as_bytes(),
        );
    } else if path == "/import" {
        // /import?path=<urlencoded>&path=<urlencoded>... —— 批量导入本地壁纸并加入收藏。
        // 系统文件对话框一次可多选，这里一次收齐所有路径、只写一次盘；
        // 返回每个新壁纸的 index（与 path 顺序一致），前端据此刷新并定位。
        let paths: Vec<String> = query_params(&query, "path");
        let (ok, msg, indexes) = import_local(&paths);
        let json = serde_json::json!({ "ok": ok, "msg": msg, "indexes": indexes }).to_string();
        respond(
            stream,
            200,
            "application/json; charset=utf-8",
            json.as_bytes(),
        );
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

    for (offset, raw_path) in raw_paths.iter().enumerate() {
        let path = PathBuf::from(url_decode(raw_path));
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
    }

    if items.is_empty() {
        let detail = if errs.is_empty() { "没有可用图片".to_string() } else { errs.join("；") };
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

    let msg = if errs.is_empty() {
        format!("已导入 {} 张本地壁纸", added)
    } else {
        format!("已导入 {} 张，{} 张失败：{}", added, errs.len(), errs.join("；"))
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

/// 取查询串参数（值均为简单 ASCII，无需 URL 解码）
fn query_param(query: &str, key: &str) -> Option<String> {
    query.split('&').find_map(|kv| {
        let (k, v) = kv.split_once('=')?;
        if k == key {
            Some(v.to_string())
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
        // 防止清理/改写时误删收藏、自动更换、缩略图滚动、失焦关闭等逻辑。
        for marker in [
            "WIN_W, WIN_H = 400, 527", "THUMB_COLS = 4", "THUMB_GAP = 10",
            "THUMB_ROWS = 3", "THUMB_BUFFER_ROWS = 1", "def _thumb_cache_path",
            "def _ensure_thumb_tasks", "def _reapply_photo_size", "def _apply_fov_visibility",
            "class FovCheck", "class CheckIcon", "class ThumbScrollArea",
            "class AddThumbCard", "def _import_local", "class NativeFileDialog",
            "gdbus", "monitor", "selectedFiles",
            "self.win_min.clicked.connect(self.hide)",
            "def show_gallery", "def focusOutEvent", "def _check_focus",
            "self._ever_shown", "self._blur_since", "QCursor.pos()",
            "def _workarea_bottom_sample", "self.toast_timer.start(1000)",
            "class ThumbLoadTask", "class ThumbLoadSignals", "QThreadPool",
            "def _on_thumb_loaded", "self._thumb_gen", "self._thumb_inflight",
            "def toggle_fav_by_index", "def _save_fov",
            "def _days_ago_prefix", "QPushButton(\"每日壁纸\")",
        ] {
            assert!(QT_GALLERY_SCRIPT.contains(marker), "缺少脚本标记: {}", marker);
        }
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
        let open_start = src.find("pub fn open(").unwrap();
        let open = &src[open_start..];
        assert!(open.contains("0..200"),
                "首次冷启动等待窗口须足够长（原 1.5s 太短）");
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
