//! LitheScape 轻格壁纸：API、下载、壁纸设置

use crate::config::{
    load_fav_slideshow, load_history, load_state, save_dir, save_fav_slideshow, save_state, Config,
    HistoryItem, MetaInfo, State,
};
use crate::platform::home_dir;
use reqwest::blocking::Client;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
#[cfg(not(windows))]
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::Duration;

/// 单个外部命令的最长等待时间。DDE 的 DBus 服务在异常时可能永不回复，
/// 若用 Command::output() 无限等待，后台线程会永久卡住并让 busy 无法复位，
/// 表现为「托盘点击没反应」。所有外部命令都必须经此封装。
#[cfg(not(windows))]
const CMD_TIMEOUT: Duration = Duration::from_secs(8);

const API_URL: &str = "https://www.bing.com/HPImageArchive.aspx";
const BING_BASE: &str = "https://www.bing.com";
const UA: &str = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36";

/// 必应支持的图片尺寸档（从大到小），下载失败时逐档回退。
const RESOLUTIONS: &[&str] = &["UHD", "1920x1080", "1366x768", "1280x720"];

/// reqwest blocking Client 自带连接池与 TLS 会话复用。原先每次请求都新建 Client，
/// 等于每次都重建内部 runtime 和 TCP 连接（一轮下载最多建 4 个）。改为全局单例。
fn client() -> &'static Client {
    static CLIENT: OnceLock<Client> = OnceLock::new();
    CLIENT.get_or_init(|| {
        Client::builder()
            .timeout(Duration::from_secs(30))
            .user_agent(UA)
            .build()
            .unwrap_or_else(|_| Client::new())
    })
}

/// 解析最终使用的分辨率档。
/// auto / 4K / UHD 一律优先 4K（_UHD.jpg 实测 3840x2160），
/// 下载失败时由 download_best_image 逐档回退；用户显式配置较低档时尊重配置。
fn effective_resolution(cfg: &Config) -> String {
    let r = cfg.resolution.trim();
    if r.is_empty()
        || r.eq_ignore_ascii_case("auto")
        || r.eq_ignore_ascii_case("4k")
        || r.eq_ignore_ascii_case("uhd")
    {
        "UHD".to_string()
    } else {
        r.to_string()
    }
}

/// 拉取必应图片元数据：idx=0 今天，1..=7 过去几天；n 为一次拉取的条数。
fn fetch_images(cfg: &Config, idx: i32, n: i32) -> Result<Vec<(MetaInfo, String)>, String> {
    let url = format!("{}?format=js&idx={}&n={}&mkt={}", API_URL, idx, n, cfg.market);
    let resp = client()
        .get(&url)
        .send()
        .map_err(|e| format!("请求失败: {e}"))?;
    let json: serde_json::Value = resp.json().map_err(|e| format!("解析失败: {e}"))?;
    let images = json
        .get("images")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "接口未返回图片数据".to_string())?;
    let res = effective_resolution(cfg);
    let mut out = Vec::new();
    for image in images {
        let s = |k: &str| -> String {
            image
                .get(k)
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string()
        };
        let meta = MetaInfo {
            enddate: s("enddate"),
            title: s("title"),
            copyright: s("copyright"),
            copyrightlink: s("copyrightlink"),
        };
        let url = image_url_for(&s("urlbase"), &s("url"), &res);
        out.push((meta, url));
    }
    Ok(out)
}

/// 拉取单张图片元数据；index=0 今天，1..=7 过去几天。
fn fetch_metadata(cfg: &Config, index: i32) -> Result<(MetaInfo, String), String> {
    fetch_images(cfg, index, 1)?
        .into_iter()
        .next()
        .ok_or_else(|| "接口未返回图片数据".to_string())
}

/// 根据 urlbase 和尺寸档拼出直链
fn image_url_for(urlbase: &str, raw_url: &str, res: &str) -> String {
    if urlbase.is_empty() {
        format!("{}{}", BING_BASE, raw_url)
    } else if res.eq_ignore_ascii_case("UHD") || res.eq_ignore_ascii_case("4K") {
        format!("{}{}_UHD.jpg", BING_BASE, urlbase)
    } else {
        format!("{}{}_{}.jpg", BING_BASE, urlbase, res)
    }
}

/// 从直链反推 urlbase（去掉末尾的 _<档位>.jpg）
fn urlbase_from(image_url: &str) -> Option<&str> {
    for name in RESOLUTIONS {
        let suffix = format!("_{name}.jpg");
        if let Some(base) = image_url.strip_suffix(&suffix) {
            return Some(base);
        }
    }
    None
}

/// 按从高到低生成候选直链；旧历史里存的 1080p 链接也会被升级到 UHD。
fn candidate_urls(image_url: &str) -> Vec<String> {
    match urlbase_from(image_url) {
        Some(base) => RESOLUTIONS
            .iter()
            .map(|name| format!("{base}_{name}.jpg"))
            .collect(),
        None => vec![image_url.to_string()],
    }
}

/// 依次尝试各分辨率档，返回实际下载成功的直链。
fn download_best_image(candidates: &[String], dest: &Path) -> Result<String, String> {
    let mut last = String::new();
    for url in candidates {
        match download_image_min(url, dest, 20_000) {
            Ok(()) => return Ok(url.clone()),
            Err(e) => last = e,
        }
    }
    Err(format!("所有分辨率均下载失败：{last}"))
}

/// 从实际直链判断分辨率档，用于缓存文件名。
fn resolution_from_url(image_url: &str) -> String {
    for name in RESOLUTIONS {
        if image_url.ends_with(&format!("_{name}.jpg")) {
            return (*name).to_string();
        }
    }
    "unknown".to_string()
}

/// 批量拉取最近 N 天元数据（一次 API 调用）
pub fn fetch_recent(cfg: &Config, n: i32) -> Result<Vec<(MetaInfo, String)>, String> {
    fetch_images(cfg, 0, n)
}

fn slug(url: &str) -> String {
    let last = url.rsplit('=').next().unwrap_or("daily");
    last.chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '-' || c == '_' {
                c
            } else {
                '_'
            }
        })
        .collect::<String>()
        .trim_matches('_')
        .to_string()
}

/// 壁纸对应的本地文件路径。
/// 用户导入的本地壁纸 image_url 是 file:// 原路径，直接引用、不复制进软件图库；
/// 必应壁纸仍按归档规则解析到save_dir。文件不存在也不重新下载本地图。
fn wallpaper_file(meta: &MetaInfo, image_url: &str) -> PathBuf {
    if let Some(p) = image_url.strip_prefix("file://") {
        return PathBuf::from(p);
    }
    image_path(meta, image_url)
}

pub fn image_path(meta: &MetaInfo, image_url: &str) -> PathBuf {
    let date = if meta.enddate.is_empty() {
        "daily".to_string()
    } else {
        meta.enddate.clone()
    };
    let res = resolution_from_url(image_url);
    let name = format!("bing_{}_{}_{}.jpg", date, slug(image_url), res);
    save_dir().join(name)
}

/// 带最小字节数的下载（缩略图阈值更低）
pub fn download_image_min(url: &str, dest: &Path, min_bytes: usize) -> Result<(), String> {
    let resp = client()
        .get(url)
        .header("Referer", "https://www.bing.com/")
        .send()
        .map_err(|e| format!("下载失败: {e}"))?;

    let bytes = resp.bytes().map_err(|e| format!("读取失败: {e}"))?;
    if bytes.len() < min_bytes {
        return Err(format!("图片过小: {} 字节", bytes.len()));
    }
    if bytes.len() < 2 || bytes[0] != 0xff || bytes[1] != 0xd8 {
        return Err("下载内容不是 JPEG".into());
    }

    if let Some(parent) = dest.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("创建目录失败: {e}"))?;
    }
    let tmp = dest.with_extension("jpg.part");
    let mut file = fs::File::create(&tmp).map_err(|e| format!("写入失败: {e}"))?;
    file.write_all(&bytes)
        .map_err(|e| format!("写入失败: {e}"))?;
    drop(file);
    fs::rename(&tmp, dest).map_err(|e| format!("保存失败: {e}"))?;
    Ok(())
}

/// 带超时地执行外部命令并捕获输出。
/// 关键点：把子进程放进独立进程组，超时后整组杀掉，避免 dbus-send/gsettings
/// 挂在 DDE 无响应的 DBus 调用上时留下僵尸进程或继续占用资源。
#[cfg(not(windows))]
fn cmd_output(argv: &[&str]) -> Option<std::process::Output> {
    use std::sync::mpsc;

    let mut command = Command::new(argv[0]);
    command.args(&argv[1..]);
    use std::os::unix::process::CommandExt;
    // 独立进程组，便于超时后连带子进程一起清理
    command.process_group(0);
    let child = match command
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(c) => c,
        Err(_) => return None,
    };
    let pid = child.id();
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(child.wait_with_output());
    });
    match rx.recv_timeout(CMD_TIMEOUT) {
        Ok(Ok(out)) => Some(out),
        _ => {
            // 杀掉整个进程组（负 pid 已包含子进程本身，无需再单独杀一次）
            let _ = Command::new("kill")
                .args(["-9", &format!("-{pid}")])
                .output();
            eprintln!("[warn] 命令超时已终止: {} (pid {pid})", argv[0]);
            None
        }
    }
}

#[cfg(not(windows))]
fn cmd(argv: &[&str]) -> Option<String> {
    cmd_output(argv).map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
}

/// DDE Appearance1 的 dbus-send 公共参数前缀，集中维护以保证各调用的参数顺序一致。
/// `print_reply` 对应个别调用点原本就不带 --print-reply 的历史差异，原样保留。
#[cfg(not(windows))]
fn appearance_dbus<'a>(method: &'a str, args: &[&'a str], print_reply: bool) -> Vec<&'a str> {
    let mut argv = vec![
        "dbus-send",
        "--session",
        "--dest=org.deepin.dde.Appearance1",
        "--type=method_call",
    ];
    if print_reply {
        argv.push("--print-reply");
    }
    argv.push("/org/deepin/dde/Appearance1");
    argv.push(method);
    argv.extend_from_slice(args);
    argv
}

#[cfg(not(windows))]
fn gv_quote(s: &str) -> String {
    format!("'{}'", s.replace('\\', "\\\\").replace('\'', "\\'"))
}

/// DDE 恢复表里的显示器名合法性：只接受短且不含空白/控制字符的名字。
/// DBus 超时会把整段错误文本写进 wpIndex（如 `1+Did not receive a reply...`），
/// dconfig 会据此判定整个 config.json 为非法值，桌面开机读不到壁纸而回退到
/// 系统默认。所有写回恢复表的入口都先剔除这种脏条目。
#[cfg(any(not(windows), test))]
fn valid_monitor_name(mon: &str) -> bool {
    !mon.is_empty()
        && mon.len() <= 32
        && !mon.chars().any(|c| c.is_whitespace() || c.is_control())
}

/// 读取当前壁纸 URI 列表，用于写入后校验是否真正生效
#[cfg(not(windows))]
pub fn current_background_uris() -> Vec<String> {
    let out = cmd(&[
        "gsettings",
        "get",
        "com.deepin.dde.appearance",
        "background-uris",
    ])
    .unwrap_or_default();
    let inner = out.trim().trim_start_matches('[').trim_end_matches(']');
    inner
        .split(',')
        .map(|s| s.trim().trim_matches('\'').to_string())
        .filter(|s| !s.is_empty())
        .collect()
}

/// 把当前桌面壁纸同步到 deepin 锁屏壁纸（Accounts1.User.SetGreeterBackground）。
/// 实测免密、不写脏 ~/.config/dde-appearance/config.json、不新增缓存目录文件
/// （直接把 file:// 原图路径写进 GreeterBackground 属性，不走自定义壁纸缓存复制）。
/// 仅在「同步锁屏」开关开启时生效；非 deepin / Accounts1 不可用时静默跳过。
#[cfg(not(windows))]
pub fn sync_greeter_wallpaper(uri: &str) {
    if !crate::config::load_lock_sync().enabled {
        return;
    }
    let uid = cmd(&["id", "-u"]).unwrap_or_else(|| "1000".into());
    let obj = format!("/org/deepin/dde/Accounts1/User{uid}");
    let arg_uri = format!("string:{uri}");
    let argv = vec![
        "dbus-send",
        "--system",
        "--dest=org.deepin.dde.Accounts1",
        "--type=method_call",
        "--print-reply",
        &obj,
        "org.deepin.dde.Accounts1.User.SetGreeterBackground",
        &arg_uri,
    ];
    let _ = cmd_output(&argv);
}

/// 原子化设置壁纸：一次 DBus 触发桌面重绘 + 紧跟纯文件原子替换恢复表。
///
/// 根因：DDE 的 Set*Background* 系列 DBus 调用会把 QDBusError 文本写进恢复表
/// ~/.config/dde-appearance/config.json 的 wpIndex，dconfig 只要发现一条非法
/// 显示器名就判整份配置非法，重启后 dde-shell 直接渲染系统默认壁纸且不再重绘。
/// 因此每次换壁纸只发**一次** DBus（SetCurrentWorkspaceBackground，用于让桌面
/// 真正重绘），随后立刻纯文件清理并把所有恢复表条目统一成目标壁纸，绝不发
/// SetWorkspaceBackgroundForMonitor 的 N 次循环，也不读回重试追加 DBus——
/// 把写脏窗口压到最低，且在函数返回时恢复表必定是 0 脏的一致状态。
/// gsettings 保底与校验补写只落配置、不触发 DDE 重绘，不会写脏。
#[cfg(not(windows))]
pub fn set_wallpaper(path: &Path) -> bool {
    let uri = format!("file://{}", path.display());
    let mut ok = false;

    if let Some(out) = cmd(&appearance_dbus(
        "org.deepin.dde.Appearance1.SetCurrentWorkspaceBackground",
        &[&format!("string:{uri}")],
        true,
    )) {
        if !out.contains("Error") {
            ok = true;
        }
    }

    let value = format!("[{}]", gv_quote(&uri));
    if let Some(o) = cmd_output(&[
        "gsettings",
        "set",
        "com.deepin.dde.appearance",
        "background-uris",
        &value,
    ]) {
        if o.status.success() {
            ok = true;
        }
    }

    // 校验最终生效值，未同步则补写
    if ok && !current_background_uris().iter().any(|u| u == &uri) {
        let _ = cmd(&[
            "gsettings",
            "set",
            "com.deepin.dde.appearance",
            "background-uris",
            &value,
        ]);
    }

    // 紧跟 DBus 之后原子替换恢复表，覆盖 DDE 刚写入的脏条目与其余工作区/显示器，
    // 让「设壁纸」与「恢复表一致」在本次调用内闭环完成。
    if ok {
        sync_dde_restore_wallpaper(&uri);
        // 同步锁屏壁纸（独立开关，默认跟随桌面壁纸；system bus，实测免密且不影响 config.json）
        sync_greeter_wallpaper(&uri);
    }
    ok
}

/// 纯文件清理 DDE 恢复表：不发任何 DBus，剔除非法显示器名并把所有条目
/// （含 onlyIndex 兜底项）的 uri 统一成当前壁纸、custom 置 true 后原子写回。
///
/// DDE 开机可能从别的工作区恢复，且 DBus 枚举显示器超时会把 QDBusError 文本
/// 写进 wpIndex。这里只做文件层原子替换：既不让 dconfig 判非法，也保证无论
/// DDE 按哪一条恢复，拿到的都是上次关机前那张；同时避免再触发 DDE 写脏。
#[cfg(not(windows))]
pub fn sync_dde_restore_wallpaper(uri: &str) {
    let path = restore_table_path();
    let raw = match fs::read_to_string(&path) {
        Ok(s) => s,
        Err(_) => return, // 非 deepin / 恢复表尚未生成，跳过
    };
    if let Ok(mut root) = serde_json::from_str::<serde_json::Value>(&raw) {
        clean_restore_root(&mut root, uri);
        write_restore_root(&path, &root);
    }
}

/// 纯文件层清理恢复表：剔除 DBus 超时写进 wpIndex 的脏显示器名，并把所有剩余
/// 条目（含 onlyIndex 兜底项）的 uri 统一成当前壁纸、custom 置 true。
/// 不发任何 DBus 调用——开机兜底复查要用它，避免再触发 DDE 的 DBus 超时写脏。
#[cfg(not(windows))]
fn clean_restore_root(root: &mut serde_json::Value, uri: &str) {
    if let Some(groups) = root.as_array_mut() {
        let uri_key = "uri".to_string();
        let uri_value = serde_json::Value::String(uri.to_string());
        let custom_key = "custom".to_string();
        let custom_value = serde_json::Value::Bool(true);
        for g in groups.iter_mut() {
            let group_type = g
                .get("type")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            if let Some(infos) = g.get_mut("wallpaperInfo").and_then(|v| v.as_array_mut()) {
                if group_type == "index+monitorName" {
                    infos.retain(|info| {
                        let Some(wp) = info.get("wpIndex").and_then(|v| v.as_str()) else {
                            return false;
                        };
                        let Some((_, mon)) = wp.split_once('+') else {
                            return false;
                        };
                        valid_monitor_name(mon)
                    });
                }
                for info in infos.iter_mut() {
                    if let Some(obj) = info.as_object_mut() {
                        obj.insert(uri_key.clone(), uri_value.clone());
                        obj.insert(custom_key.clone(), custom_value.clone());
                    }
                }
            }
        }
    }
}

#[cfg(not(windows))]
fn write_restore_root(path: &Path, root: &serde_json::Value) {
    if let Ok(text) = serde_json::to_string_pretty(root) {
        let tmp = path.with_extension("json.sync.tmp");
        if fs::write(&tmp, text).is_ok() {
            let _ = fs::rename(&tmp, path);
        }
    }
}

fn restore_table_path() -> PathBuf {
    home_dir().join(".config/dde-appearance/config.json")
}

/// 判定系统默认壁纸 URI：DDE 自带壁纸或缺失壁纸，均视为「尚未换成本软件壁纸」。
/// 三处判定（set_wallpaper 读回、恢复表脏数据、开机守护）统一复用，避免口径漂移。
fn is_system_default_wallpaper(uri: &str) -> bool {
    uri.contains("/usr/share/wallpapers/")
        || uri.contains("/usr/share/backgrounds/")
        || uri.contains("default_background")
}

/// 恢复表是否含脏数据：非法显示器名（DBus 超时错误文本）或指向系统壁纸的条目。
/// dconfig 只要发现一条非法 wpIndex 就判整个配置非法，桌面会回退系统默认壁纸。
#[cfg(not(windows))]
fn restore_table_is_dirty() -> bool {
    let Ok(raw) = fs::read_to_string(restore_table_path()) else {
        return false;
    };
    let Ok(root) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return false;
    };
    let Some(groups) = root.as_array() else { return false };
    for g in groups {
        let group_type = g.get("type").and_then(|v| v.as_str()).unwrap_or("");
        let Some(infos) = g.get("wallpaperInfo").and_then(|v| v.as_array()) else {
            continue;
        };
        for info in infos {
            if let Some(uri) = info.get("uri").and_then(|v| v.as_str()) {
                if is_system_default_wallpaper(uri) {
                    return true;
                }
            }
            if group_type == "index+monitorName" {
                let Some(wp) = info.get("wpIndex").and_then(|v| v.as_str()) else {
                    return true;
                };
                let Some((_, mon)) = wp.split_once('+') else {
                    return true;
                };
                if !valid_monitor_name(mon) {
                    return true;
                }
            }
        }
    }
    false
}

/// 开机壁纸兜底守护（纯文件，零 DBus）：DDE 自身在开机阶段 DBus 超时，会把
/// QDBusError 文本当显示器名写进恢复表 wpIndex，时点可能**晚于**本软件启动换
/// 壁纸（实测 03:01:35 > 03:01:28）。dconfig 判整个 config.json 非法后，
/// dde-shell 直接渲染系统默认壁纸。
///
/// 这里在 DDE 启动稳定后分几轮延迟复查，仅做纯文件清理恢复表（复用
/// sync_dde_restore_wallpaper，不发任何 DBus），把晚到的脏条目原子抹平，
/// 同时不制造新的 DBus 超时写脏。仅在开机调用一次，不拖慢日常手动换壁纸。
#[cfg(not(windows))]
pub fn spawn_boot_restore_guard() {
    std::thread::spawn(move || {
        for wait in [3u64, 8, 15] {
            std::thread::sleep(Duration::from_secs(wait));
            let target = current_background_uris()
                .into_iter()
                .find(|u| !is_system_default_wallpaper(u))
                .or_else(|| last_known_wallpaper().map(|p| format!("file://{}", p.display())));
            let Some(uri) = target else { continue };
            let dirty = restore_table_is_dirty();
            // 纯文件兜底：绝不发 DBus，避免开机阶段再次触发 DDE 写脏
            sync_dde_restore_wallpaper(&uri);
            if dirty {
                eprintln!("[info] 开机壁纸兜底：已纯文件清理恢复表脏条目 -> {uri}");
            }
        }
    });
}

/// 推出「上次成功设置的壁纸」的本地路径。
///
/// 用于开机校准 DDE 恢复表：新壁纸还没下载下来时，必须让恢复表里全是上次那张，
/// 绝不能残留指向 /usr/share/wallpapers/... 的系统壁纸脏记录（否则 DDE 开机按
/// 恢复表恢复时会把壁纸切成系统默认）。按 state.last_date 匹配：
///   1) 每日壁纸：本地归档里 bing_{enddate}_*.jpg（enddate 为 8 位日期）；
///   2) 收藏/本地图：历史与收藏里 enddate 命中、且 image_url 是存在的 file:// 路径。
/// 返回 None 表示找不到可靠的旧壁纸，此时调用方应跳过校准，绝不用空值写表。
#[cfg(not(windows))]
pub fn last_known_wallpaper() -> Option<PathBuf> {
    let st: State = load_state();
    if st.last_date.is_empty() {
        return None;
    }
    let date = &st.last_date;

    // 1) 每日壁纸：按日期前缀在归档目录里找已下载的 jpg（UHD 优先）。
    if date.len() == 8 && date.bytes().all(|b| b.is_ascii_digit()) {
        let dir = save_dir();
        if let Ok(rd) = fs::read_dir(&dir) {
            let mut hits: Vec<PathBuf> = rd
                .flatten()
                .map(|e| e.path())
                .filter(|p| {
                    p.is_file()
                        && p.file_name()
                            .and_then(|n| n.to_str())
                            .map(|n| n.starts_with(&format!("bing_{date}_")) && n.ends_with(".jpg"))
                            .unwrap_or(false)
                })
                .collect();
            // 同日多档时优先 UHD，保证清晰度与之前一致。
            hits.sort_by(|a, b| {
                let ah = a.to_string_lossy().contains("_UHD.jpg");
                let bh = b.to_string_lossy().contains("_UHD.jpg");
                bh.cmp(&ah)
            });
            if let Some(p) = hits.into_iter().next() {
                return Some(p);
            }
        }
    }

    // 2) 收藏/本地图：enddate 命中且 file:// 路径仍存在。
    for item in load_history().into_iter().chain(crate::config::load_favorites()) {
        if item.meta.enddate != *date {
            continue;
        }
        if let Some(p) = item.image_url.strip_prefix("file://") {
            let pb = PathBuf::from(p);
            if pb.is_file() {
                return Some(pb);
            }
        }
    }
    None
}

/// 开机时无条件把 DDE 恢复表校准为「上次成功设置的壁纸」。
///
/// 与 sync_dde_restore_wallpaper 的区别：后者只在 set_wallpaper 成功时被调用，
/// 新壁纸下载失败时不会执行，导致恢复表里残留历史脏记录（如 DBus 超时写入的
/// 系统壁纸 uri）。开机先跑这个，即使新壁纸没下载下来，DDE 按恢复表恢复的也是
/// 上次那张，不会闪成系统壁纸；等下载完成 apply/set_wallpaper 再切成新的。
#[cfg(not(windows))]
pub fn calibrate_restore_on_boot() {
    let Some(path) = last_known_wallpaper() else {
        return; // 找不到可靠旧壁纸，保持恢复表原样，绝不用空值写坏
    };
    let uri = format!("file://{}", path.display());
    sync_dde_restore_wallpaper(&uri);
    eprintln!("[info] 开机已校准 DDE 恢复表为上次壁纸: {uri}");
}

/// 用户主动设壁纸后，重置收藏轮播的计时基准。
///
/// 根因：开机闪变来自「实际壁纸」与「轮播记录」不一致——用户在画廊手动设了
/// 某张壁纸（state.last_date 更新），但收藏轮播的 last_switch/last_enddate 仍是
/// 更早一次切换留下的旧值。下次开机轮播一启动就判定「间隔早已到期」，立刻把
/// 壁纸切成 last_enddate 指向的旧收藏，随后又被纠正回来，表现为闪一下。
/// 统一在每次成功设壁纸后把轮播基准对齐到当前壁纸与当前时刻，即可根治。
pub fn sync_rotation_baseline(enddate: &str) {
    let mut c = load_fav_slideshow();
    if !c.enabled {
        return;
    }
    c.last_switch = chrono::Local::now().timestamp().to_string();
    c.last_enddate = enddate.to_string();
    save_fav_slideshow(&c);
}

/// 执行一次换壁纸，返回展示用的描述文字
pub fn apply(index: i32, force: bool, cfg: &Config) -> Result<String, String> {
    // Bing 接口只给最近 8 天（idx 再大返回重复数据）。翻页到更早的日期时，
    // 从本地历史归档读取；只有「今天」或强制刷新才实时请求接口。
    let (meta, mut image_url) = if force || index == 0 {
        let fetched = fetch_metadata(cfg, index)?;
        // 顺手归档，日积月累形成比 8 天更长的历史
        crate::config::merge_history(vec![HistoryItem {
            meta: fetched.0.clone(),
            image_url: fetched.1.clone(),
        }]);
        fetched
    } else if let Some(h) = load_history().get(index as usize) {
        (h.meta.clone(), h.image_url.clone())
    } else {
        // 归档尚无此日期（首次运行），回退到接口；idx 超过 7 时接口会返回重复数据
        fetch_metadata(cfg, index)?
    };
    let dest = image_path(&meta, &image_url);

    if !dest.exists() || force {
        let candidates = candidate_urls(&image_url);
        let used = download_best_image(&candidates, &dest)?;
        if used != image_url {
            image_url = used;
            // 旧归档里的 1080p 链接升级为实际可用的最高档，下次直接用 4K。
            crate::config::merge_history(vec![HistoryItem {
                meta: meta.clone(),
                image_url: image_url.clone(),
            }]);
        }
    }

    let mut state: State = load_state();
    if !crate::platform::set_wallpaper(&dest) {
        return Err(crate::platform::wallpaper_error_hint().into());
    }

    state.current_index = index;
    state.last_date = meta.enddate.clone();
    state.last_title = meta.title.clone();
    // index 0 = 每日壁纸；翻页到历史日期则是用户选定壁纸
    state.wallpaper_mode = if index == 0 { "daily" } else { "favorite" }.into();
    // 每日壁纸入口（托盘「每日壁纸」/启动/定时）来自全部壁纸视图
    state.wallpaper_view = "all".into();
    state.meta.insert(index.to_string(), meta.clone());
    save_state(&state);
    // 同步轮播基准：本次是用户/定时主动切到该壁纸，轮播应从这张重新计时，
    // 避免下次启动时用旧时间戳误判到期而闪变。
    sync_rotation_baseline(&meta.enddate);

    Ok(if meta.copyright.is_empty() {
        meta.title
    } else {
        meta.copyright
    })
}

/// 从预览项直接设置壁纸（元数据已拉取，避免重复请求）
pub fn apply_from_preview(
    meta: &MetaInfo,
    image_url: &str,
    index: i32,
    view: &str,
) -> Result<String, String> {
    let dest = wallpaper_file(meta, image_url);
    // 本地壁纸直接引用原文件，不下载；已存在的归档图也跳过下载。
    if !dest.exists() && !image_url.starts_with("file://") {
        let candidates = candidate_urls(image_url);
        let _ = download_best_image(&candidates, &dest)?;
    }
    if !dest.exists() {
        return Err("壁纸文件不存在".into());
    }
    let mut state: State = load_state();
    if !crate::platform::set_wallpaper(&dest) {
        return Err(crate::platform::wallpaper_error_hint().into());
    }
    state.current_index = index;
    state.last_date = meta.enddate.clone();
    state.last_title = meta.title.clone();
    // 壁纸来源跟着标签走：在「我的收藏」(fav) 选的归收藏模式，由收藏轮播接管；
    // 在「每日壁纸」(all) 选的归每日模式，收藏自动切换必须让位，
    // 改由每日壁纸规则决定（每日开关开=按日更换，关=保持当前不换）。
    // 收藏轮播自身切换走 apply_favorite → view=fav，仍是 favorite 模式。
    state.wallpaper_mode = if view == "fav" { "favorite" } else { "daily" }.into();
    // 0.2.90：设置页「壁纸图库」读的是 prefs.wallpaper_source（不是 state.wallpaper_mode），
    // 此前只改 state，导致收藏壁纸已应用但设置页仍显示「每日壁纸」，更换方式/频率
    // 的显隐也跟着错。按同一 view 同步偏好，让界面与当前壁纸来源一致。
    {
        let src = if view == "fav" { "favorite" } else { "daily" };
        let mut prefs = crate::config::load_prefs();
        if prefs.wallpaper_source != src {
            prefs.wallpaper_source = src.into();
            crate::config::save_prefs(&prefs);
        }
    }
    // 记住是在哪个视图设的，托盘左键据此打开对应视图
    state.wallpaper_view = view.into();
    // 记住该视图上次设的壁纸，供点标签时恢复各自模式的壁纸（重启后仍保留）。
    // 手动点选设的壁纸仍算「用户选定」（wallpaper_mode=favorite），这里只记位置。
    if view == "fav" {
        state.fav_pick = index;
    } else {
        state.daily_pick = index;
    }
    state.meta.insert(index.to_string(), meta.clone());
    save_state(&state);
    // 用户在「我的收藏」里设壁纸 → 改走收藏轮播逻辑，同时关闭「每日壁纸」开关，
    // 避免两套自动更换逻辑打架（每日壁纸线程仍在跑就会把收藏壁纸换掉）。
    if view == "fav" {
        // 关闭前先备份开关状态，供切回每日标签时恢复（恢复策略）。
        crate::config::backup_daily_enabled();
        let mut d = crate::config::load_daily_mode();
        if d.enabled {
            d.enabled = false;
            crate::config::save_daily_mode(&d);
        }
    }
    // 同步轮播基准：画廊选图/收藏轮播都走这里，切换后从当前壁纸重新计时。
    sync_rotation_baseline(&meta.enddate);

    Ok(if meta.copyright.is_empty() {
        meta.title.clone()
    } else {
        meta.copyright.clone()
    })
}

/// 应用一张收藏壁纸（收藏自动更换用）。
/// 从历史归档里找回这张壁纸的真实序号，让托盘「图片故事 / 上一张 / 下一张」
/// 在收藏轮播状态下依然按真实日期工作；归档已裁剪时用 0 兜底。
pub fn apply_favorite(item: &crate::config::HistoryItem) -> Result<String, String> {
    let index = load_history()
        .iter()
        .position(|h| h.meta.enddate == item.meta.enddate)
        .map(|i| i as i32)
        .unwrap_or(0);
    apply_from_preview(&item.meta, &item.image_url, index, "fav")
}

/// 读取系统壁纸轮播配置（DBus 属性 WallpaperSlideShow，形如 {"DP-0&&1":"900"}）
#[cfg(not(windows))]
fn get_slideshow() -> String {
    cmd(&appearance_dbus(
        "org.freedesktop.DBus.Properties.Get",
        &["string:org.deepin.dde.Appearance1", "string:WallpaperSlideShow"],
        true,
    ))
    .and_then(|out| {
        // 输出末行形如: variant       string "{"DP-0&&1":"900"}"
        let line = out.lines().last()?;
        let start = line.find('"')? + 1;
        let end = line.rfind('"')?;
        if start <= end {
            Some(line[start..end].to_string())
        } else {
            None
        }
    })
    .unwrap_or_default()
}

/// 禁用 deepin 系统自带的壁纸自动更换（把每个监控的轮播间隔设为 0）
/// 返回原配置 JSON，供将来恢复；已禁用或读取失败时返回空串
#[cfg(not(windows))]
pub fn disable_system_slideshow() -> String {
    let raw = get_slideshow();
    if raw.is_empty() || raw == "{}" {
        return String::new();
    }
    let map: serde_json::Map<String, serde_json::Value> = match serde_json::from_str(&raw) {
        Ok(m) => m,
        Err(_) => return String::new(),
    };
    if map.is_empty() {
        return String::new();
    }
    // 若所有监控都已是 0（已禁用），说明系统轮播本来就没在跑，
    // 不返回配置，避免把禁用状态误当"原值"覆盖掉真正的恢复点
    if map.values().all(|v| v.as_str() == Some("0")) {
        return String::new();
    }
    for (monitor, interval) in &map {
        // 已经是 0 的跳过
        if interval.as_str() == Some("0") {
            continue;
        }
        // DBus 方法期望裸监控名（如 DP-0），它自己会补 &&<工作区> 后缀
        let bare = monitor.split("&&").next().unwrap_or(monitor);
        let _ = cmd(&appearance_dbus(
            "org.deepin.dde.Appearance1.SetWallpaperSlideShow",
            &[&format!("string:{}", bare), "string:0"],
            true,
        ));
    }
    raw
}

/// 恢复系统壁纸轮播配置
#[cfg(not(windows))]
pub fn restore_slideshow(raw: &str) -> bool {
    if raw.is_empty() {
        return false;
    }
    let map: serde_json::Map<String, serde_json::Value> = match serde_json::from_str(raw) {
        Ok(m) => m,
        Err(_) => return false,
    };
    let mut ok = true;
    for (monitor, interval) in map {
        let secs = interval.as_str().unwrap_or("0");
        let bare = monitor.split("&&").next().unwrap_or(&monitor);
        let succeeded = cmd_output(&appearance_dbus(
            "org.deepin.dde.Appearance1.SetWallpaperSlideShow",
            &[&format!("string:{}", bare), &format!("string:{}", secs)],
            true,
        ))
        .map(|o| o.status.success())
        .unwrap_or(false);
        if !succeeded {
            ok = false;
        }
    }
    ok
}

#[cfg(not(windows))]
pub fn notify(title: &str, body: &str) {
    // 0.2.87：通知开关已从界面与配置中移除，通知恒开启。
    let _ = Command::new("notify-send")
        .args(["-a", "轻格壁纸", "-i", "lithescape", title, body])
        .spawn();
}

/// 发送一条带 replaces_id 的通知，返回通知 id 供后续替换。
/// 用 gdbus 直接调 org.freedesktop.Notifications.Notify；percent 写入 value
/// 提示，调用方只传 0/100 表示开始与结束。
#[cfg(not(windows))]
pub fn notify_progress(title: &str, body: &str, percent: u32, replaces_id: u32) -> Option<u32> {
    // 0.2.87：更新通知开关已移除，进度通知恒开启。
    let pct = percent.min(100) as i32;
    let hints = format!("{{'value': <int32 {pct}>}}");
    let out = Command::new("gdbus")
        .args([
            "call",
            "--session",
            "--dest",
            "org.freedesktop.Notifications",
            "--object-path",
            "/org/freedesktop/Notifications",
            "--method",
            "org.freedesktop.Notifications.Notify",
            "轻格壁纸",
            &replaces_id.to_string(),
            "lithescape",
            title,
            body,
            "@as []",
            &hints,
            "10000",
        ])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    // 输出形如 "(uint32 76,)" —— 提取数字作为下次替换用的 id
    let text = String::from_utf8_lossy(&out.stdout);
    let id = text
        .split("uint32")
        .nth(1)?
        .split(|c: char| !c.is_ascii_digit())
        .next()?
        .parse::<u32>()
        .ok()?;
    Some(id)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::Config;

    #[test]
    fn auto_prefers_4k() {
        let cfg = Config {
            resolution: "auto".into(),
            ..Config::default()
        };
        assert_eq!(effective_resolution(&cfg), "UHD");
        let cfg4k = Config {
            resolution: "4K".into(),
            ..Config::default()
        };
        assert_eq!(effective_resolution(&cfg4k), "UHD");
        let cfg1080 = Config {
            resolution: "1920x1080".into(),
            ..Config::default()
        };
        assert_eq!(effective_resolution(&cfg1080), "1920x1080");
    }

    #[test]
    fn uhd_url_and_fallback_order() {
        let url = "https://www.bing.com/th?id=OHR.Test_UHD.jpg";
        let urls = candidate_urls(url);
        assert_eq!(urls.len(), RESOLUTIONS.len());
        assert!(urls[0].ends_with("_UHD.jpg"));
        assert!(urls[1].ends_with("_1920x1080.jpg"));
        assert_eq!(urlbase_from(url), Some("https://www.bing.com/th?id=OHR.Test"));
    }

    #[test]
    fn old_1080p_history_upgrades_to_uhd() {
        let url = "https://www.bing.com/th?id=OHR.Test_1920x1080.jpg";
        let urls = candidate_urls(url);
        assert!(urls[0].ends_with("_UHD.jpg"));
        assert_eq!(resolution_from_url(&urls[0]), "UHD");
    }

    #[test]
    fn every_wallpaper_apply_syncs_rotation_baseline() {
        // 防止回归：开机闪变的根因是实际壁纸与轮播基准不同步。
        // 三个入口（每日壁纸/画廊选图、启动对齐）都必须调用同步函数。
        let src = include_str!("bing.rs");
        // 分别切出两个 apply 函数体（到下一个 pub fn 为止），各自须含一次同步调用。
        let apply_body = &src[src.find("pub fn apply(").unwrap()
            ..src.find("pub fn apply_from_preview(").unwrap()];
        let preview_body = &src[src.find("pub fn apply_from_preview(").unwrap()
            ..src.find("/// 应用一张收藏壁纸").unwrap()];
        assert!(apply_body.contains("sync_rotation_baseline(&meta.enddate)"),
                "apply 须同步轮播基准");
        assert!(preview_body.contains("sync_rotation_baseline(&meta.enddate)"),
                "apply_from_preview 须同步轮播基准");
        let sync = &src[src.find("pub fn sync_rotation_baseline").unwrap()..];
        assert!(sync.contains("last_switch = chrono::Local::now()"),
                "同步须重置计时起点为当前时刻");
        assert!(sync.contains("last_enddate = enddate"),
                "同步须把切换基准对齐到当前壁纸");

        let main_src = include_str!("main.rs");
        assert!(main_src.contains("platform::sync_rotation_baseline(&config::load_state().last_date)"),
                "启动时须按当前实际壁纸对齐轮播基准");
        assert!(include_str!("platform.rs").contains("crate::bing::sync_rotation_baseline(enddate)"),
                "platform 的 Linux 分支须转发到 bing::sync_rotation_baseline");
    }

    #[test]
    fn boot_calibrates_restore_table_even_if_download_fails() {
        // 回归：新壁纸没下载下来时，DDE 按恢复表恢复会读到历史脏记录
        // （DBus 超时写入的系统壁纸 uri），开机先昨天的、后闪成系统默认。
        // 必须在启动线程尝试下载/切换之前，无条件把恢复表校准为上次壁纸。
        let src = include_str!("bing.rs");
        let start = src.find("pub fn last_known_wallpaper").unwrap();
        let end = src.find("/// 用户主动设壁纸后").unwrap();
        let block = &src[start..end];
        assert!(block.contains("pub fn calibrate_restore_on_boot()"),
                "须提供开机校准入口");
        assert!(block.contains("let Some(path) = last_known_wallpaper() else"),
                "找不到可靠旧壁纸时须跳过，绝不用空值写恢复表");
        assert!(block.contains("sync_dde_restore_wallpaper(&uri)"),
                "校准须复用恢复表统一逻辑，覆盖所有工作区/显示器条目");
        // 上次壁纸须能按 state.last_date 从本地归档反推，不依赖网络。
        assert!(block.contains("bing_{date}_") && block.contains("date.bytes().all"),
                "须按 8 位日期前缀在本地归档找上次每日壁纸");
        assert!(block.contains("strip_prefix(\"file://\")"),
                "收藏/本地图的 file:// 路径也须能反推");

        let main_src = include_str!("main.rs");
        let cal = main_src.find("platform::calibrate_restore_on_boot()").unwrap();
        let apply = main_src.find("tray::spawn_startup_apply").unwrap();
        assert!(cal < apply,
                "恢复表校准必须在启动换壁纸线程之前执行，先清脏记录");
    }

    #[test]
    fn dirty_monitor_names_are_rejected() {
        assert!(valid_monitor_name("DP-0"));
        assert!(valid_monitor_name("eDP-1"));
        assert!(valid_monitor_name("HDMI-0"));
        assert!(!valid_monitor_name(""));
        assert!(!valid_monitor_name("DP 0"));
        assert!(!valid_monitor_name(
            "Did not receive a reply. Possible causes include: the remote application..."
        ));
    }

    #[test]
    fn atomic_wallpaper_set_and_pure_file_restore() {
        // 方案「原子化设壁纸 + 开机纯文件兜底」防回归：
        // 每次换壁纸只发一次 SetCurrentWorkspaceBackground DBus 触发重绘，
        // 紧跟纯文件原子替换恢复表，绝不再发 N 次 SetWorkspaceBackgroundForMonitor
        // 或读回重试——DDE 每次 DBus 都可能把 QDBusError 文本写进 wpIndex，
        // 让 dconfig 判整份 config.json 非法、重启回退系统默认壁纸。
        let src = include_str!("bing.rs");
        let setter = &src[src.find("pub fn set_wallpaper(").unwrap()
            ..src.find("/// 纯文件清理 DDE 恢复表").unwrap()];
        let sync = &src[src.find("pub fn sync_dde_restore_wallpaper(").unwrap()
            ..src.find("/// 纯文件层清理恢复表").unwrap()];
        let clean = &src[src.find("fn clean_restore_root(").unwrap()
            ..src.find("fn restore_table_path()").unwrap()];
        let guard = &src[src.find("pub fn spawn_boot_restore_guard").unwrap()
            ..src.find("/// 推出「上次成功设置的壁纸」").unwrap()];

        // 1) set_wallpaper 恰好一次 DBus，且成功后紧跟纯文件同步
        assert_eq!(setter.matches("appearance_dbus(").count(), 1,
                "set_wallpaper 只能发一次 DBus，避免 DDE 反复写脏恢复表");
        assert!(setter.contains("SetCurrentWorkspaceBackground"),
                "唯一一次 DBus 须用于触发桌面重绘");
        assert!(!setter.contains("SetWorkspaceBackgroundForMonitor") &&
                !setter.contains("GetCurrentWorkspaceBackground"),
                "set_wallpaper 不得再发循环设置或读回重试 DBus");
        assert!(setter.contains("sync_dde_restore_wallpaper(&uri);") &&
                setter.contains("sync_greeter_wallpaper(&uri);"),
                "set_wallpaper 成功后须紧跟纯文件同步恢复表，并同步锁屏壁纸");

        // 2) sync_dde_restore_wallpaper 退化为纯文件清理，零 DBus
        assert!(!sync.contains("appearance_dbus(") && !sync.contains("cmd("),
                "sync_dde_restore_wallpaper 不得发任何 DBus 或外部命令");
        assert!(sync.contains("clean_restore_root(&mut root, uri)") &&
                sync.contains("write_restore_root(&path, &root)"),
                "同步须纯文件清理并原子写回");

        // 3) 清理逻辑覆盖两组 wallpaperInfo、剔除脏显示器名、统一 uri 与 custom、原子写回
        assert!(clean.contains("let uri_value = serde_json::Value::String(uri.to_string())") &&
                clean.contains("obj.insert(uri_key.clone(), uri_value.clone())"),
                "须把恢复表每条记录的 uri 改成当前壁纸（键值提到循环外复用，避免重复分配）");
        assert!(clean.contains("infos.retain(|info|") && clean.contains("valid_monitor_name(mon)"),
                "须剔除 DBus 超时写进 wpIndex 的脏显示器名，避免 dconfig 判非法");
        assert!(clean.contains("g.get_mut(\"wallpaperInfo\")"),
                "须覆盖 index+monitorName 与 onlyIndex 两组 wallpaperInfo");
        assert!(clean.contains("fs::rename(&tmp, path)"),
                "须原子写回，避免 DDE 读到半截文件");
        assert!(src.contains("fn is_system_default_wallpaper(uri: &str) -> bool") &&
                src.contains("uri.contains(\"/usr/share/wallpapers/\")") &&
                src.contains("uri.contains(\"/usr/share/backgrounds/\")") &&
                src.contains("uri.contains(\"default_background\")"),
                "系统默认壁纸判定须统一覆盖三类路径，避免三处口径漂移");

        // 4) 开机兜底仅做延迟纯文件清理，零 DBus
        assert!(!guard.contains("appearance_dbus(") && !guard.contains("cmd("),
                "开机兜底不得发任何 DBus，避免开机阶段再次触发写脏");
        assert!(guard.contains("restore_table_is_dirty()") &&
                guard.contains("sync_dde_restore_wallpaper(&uri)"),
                "开机兜底须复查脏表并纯文件清理恢复表");
        assert!(guard.contains("for wait in [3u64, 8, 15]"),
                "守护须分多轮延时复查，覆盖 DDE 慢启动的写脏窗口");
        assert!(src.contains("fn restore_table_is_dirty()") &&
                src.contains("!valid_monitor_name(mon)"),
                "脏表判定须同时覆盖非法显示器名与系统壁纸 uri");

        let main_src = include_str!("main.rs");
        let wire = main_src.find("platform::spawn_boot_restore_guard()").unwrap();
        let startup = main_src.find("tray::spawn_startup_apply").unwrap();
        assert!(wire > startup,
                "开机兜底守护须在启动换壁纸之后挂上，覆盖其后的 DDE 写脏");
        let cal = main_src.find("platform::calibrate_restore_on_boot()").unwrap();
        assert!(cal < startup,
                "开机纯文件校准须在启动换壁纸之前执行，先清脏记录");
    }

    #[test]
    fn greeter_wallpaper_sync_is_gated_by_switch() {
        // 回归：同步锁屏壁纸受独立开关控制，默认跟随桌面壁纸；走 system bus
        // 的 Accounts1.User.SetGreeterBackground，实测免密、不写脏 config.json、
        // 不新增自定义壁纸缓存。开关关闭时直接返回，不发任何外部命令。
        let src = include_str!("bing.rs");
        let greeter = &src[src.find("pub fn sync_greeter_wallpaper(").unwrap()
            ..src.find("/// 原子化设置壁纸").unwrap()];
        assert!(greeter.contains("crate::config::load_lock_sync().enabled"),
                "同步锁屏须受独立开关控制");
        assert!(greeter.contains("--system") &&
                greeter.contains("org.deepin.dde.Accounts1") &&
                greeter.contains("org.deepin.dde.Accounts1.User.SetGreeterBackground"),
                "锁屏壁纸须走 system bus 的 Accounts1.User.SetGreeterBackground");
        assert!(greeter.contains("cmd_output(&argv)"),
                "锁屏调用须带超时保护，避免 Accounts1 无响应时挂死");

        let cfg = include_str!("config.rs");
        let lock = &cfg[cfg.find("pub struct LockSync").unwrap()
            ..cfg.find("/// 界面偏好").unwrap()];
        assert!(lock.contains("pub enabled: bool") &&
                lock.contains("Self { enabled: true }"),
                "同步锁屏开关默认开启（跟随桌面壁纸），老配置缺文件也按开启处理");
        assert!(lock.contains("\"lock-sync.json\""),
                "同步锁屏开关须独立持久化，不污染其它配置");
    }


    #[test]
    fn gallery_pick_wallpaper_mode_follows_view() {
        // 回归：用户开着收藏自动切换时选了「每日壁纸」，收藏轮播必须让位，
        // 由每日规则接管。壁纸来源必须跟着画廊标签走：
        //   view=fav → favorite（收藏轮播接管）
        //   view=all → daily（收藏轮播停止，走每日规则）
        let src = include_str!("bing.rs");
        let preview_body = &src[src.find("pub fn apply_from_preview(").unwrap()
            ..src.find("/// 应用一张收藏壁纸").unwrap()];
        assert!(
            preview_body.contains("if view == \"fav\" { \"favorite\" } else { \"daily\" }"),
            "画廊选图的壁纸来源须按标签设置：fav→favorite, all→daily"
        );
        // 0.2.90 回归：设置页读的是 prefs.wallpaper_source，必须与 state 同步，
        // 否则收藏壁纸已应用但「壁纸图库」仍显示每日壁纸、更换方式/频率显隐也错。
        assert!(preview_body.contains("crate::config::load_prefs()"),
                "设壁纸时须同步 prefs.wallpaper_source 给设置页回显");
        assert!(preview_body.contains("prefs.wallpaper_source = src.into()"),
                "须按 view 写入壁纸图库偏好");
        assert!(preview_body.contains("crate::config::save_prefs(&prefs)"),
                "同步后的偏好须落盘，重启后仍一致");
        // 收藏轮播自身切换必须仍显式传 fav，避免被误判为 daily 而停用自己。
        let fav_apply = &src[src.find("pub fn apply_favorite(").unwrap()..];
        assert!(fav_apply.contains("apply_from_preview(&item.meta, &item.image_url, index, \"fav\")"),
                "收藏轮播切换须以 fav 来源应用壁纸");
    }

}
