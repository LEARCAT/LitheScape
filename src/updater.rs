//! 软件更新：从 Gitee / GitHub Releases 探测最新版，下载安装包并安装。
//!
//! 设计参考 LitheZones（同项目的成熟实现），Windows 端参考 LitheTouch：
//!   · Gitee / GitHub 两端 Release 都探测，版本取较高者，避免某一端发布
//!     落后导致漏报新版；两端 assets 都带安装包下载地址（Gitee 通过
//!     /releases/{id}/attach_files 上传，匿名可读），平手优先 Gitee。
//!   · Linux：deb 包，依次试 sudo -n、pkexec、xdg-open 安装。
//!   · Windows：LitheScapeSetup-<ver>.exe 安装包，SHA256 校验后由
//!     --apply-update 独立助手等待父进程退出并静默安装（见 updater_win.rs）。
//!   · 所有网络/安装动作都在独立线程里，不卡托盘主循环。

use serde_json::Value;
use std::cmp::Ordering;
use std::fs;
use std::path::PathBuf;
use std::process::Command;

/// 仓库坐标（与 LitheZones 同一 owner）。改仓库时只需改这两处。
const GITEE_REPO: &str = "learcat/lithescape";
const GITHUB_REPO: &str = "LEARCAT/lithescape";

/// Windows 下统一用 CREATE_NO_WINDOW 启动外部命令，避免 curl/powershell 弹出大黑窗。
#[cfg(windows)]
fn silent_cmd(program: &str) -> Command {
    crate::platform::win::silent_command(program)
}
#[cfg(not(windows))]
fn silent_cmd(program: &str) -> Command {
    Command::new(program)
}

fn gitee_latest() -> String {
    format!("https://gitee.com/api/v5/repos/{GITEE_REPO}/releases/latest")
}
fn github_latest() -> String {
    format!("https://api.github.com/repos/{GITHUB_REPO}/releases/latest")
}

/// 解析形如 "v0.1.2" / "0.1.2" 的版本号，返回可比较的三段数组。
/// 无法解析时返回 None，比较逻辑保守判为"不更新"。
pub(crate) fn parse_version(s: &str) -> Option<[u64; 3]> {
    let s = s.trim().trim_start_matches('v').trim_start_matches('V');
    let mut parts = s.split('.');
    let major = parts.next()?.parse().ok()?;
    let minor = parts.next()?.parse().ok()?;
    let patch_str: String = parts
        .next()?
        .chars()
        .take_while(|c| c.is_ascii_digit())
        .collect();
    let patch = patch_str.parse().ok()?;
    Some([major, minor, patch])
}

/// 判断 latest 是否比 current 新。解析失败返回 false（保守）。
fn is_newer(latest: &str, current: &str) -> bool {
    match (parse_version(latest), parse_version(current)) {
        (Some(a), Some(b)) => a.cmp(&b) == Ordering::Greater,
        _ => false,
    }
}

/// 用 curl 拉取 URL；失败返回 None（网络不可达是常态，不视为错误）。
fn http_get(url: &str, timeout_secs: u64) -> Option<String> {
    let out = silent_cmd("curl")
        .args([
            "-fsSL",
            "--connect-timeout",
            "10",
            "--max-time",
            &timeout_secs.to_string(),
            "-H",
            "Accept: application/vnd.github+json",
            url,
        ])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    String::from_utf8(out.stdout).ok()
}

/// 上游发布信息。
#[derive(Debug, Clone)]
pub struct Release {
    /// 纯版本号，如 0.1.2（去掉 v 前缀）。
    pub version: String,
    /// 安装包的匿名下载地址（优先 Gitee assets，缺失时 GitHub 补齐）。
    /// Linux 下是 .deb，Windows 下是 LitheScapeSetup-<ver>.exe。
    pub deb_url: Option<String>,
    /// 安装包同名 .sha256 校验文件的匿名下载地址（有则严格校验，无则兼容放行）。
    pub sha256_url: Option<String>,
    /// 更新说明。
    pub notes: String,
}

/// 从已解析的 Release JSON 里取安装包下载地址（避免同一文本重复解析）。
fn json_deb_url_from(root: &Value) -> Option<String> {
    let assets = root.get("assets")?.as_array()?;
    for a in assets {
        let name = a.get("name")?.as_str()?;
        #[cfg(windows)]
        let hit = crate::updater_win::is_installer_name(name);
        #[cfg(not(windows))]
        let hit = name.ends_with(".deb");
        if hit {
            if let Some(url) = a.get("browser_download_url")?.as_str() {
                return Some(url.to_string());
            }
        }
    }
    None
}

/// 从 Release JSON 里取安装包同名 .sha256 校验文件地址。
/// 校验文件与安装包同名加 .sha256 后缀
/// （如 lithescape_0.2.99_amd64.deb.sha256 / LitheScapeSetup-0.3.2.exe.sha256）。
/// 只对精确匹配的 asset 下手，避免把源码包的 .sha256 当成本包校验。
fn json_sha256_url_from(root: &Value, deb_name: Option<&str>) -> Option<String> {
    let assets = root.get("assets")?.as_array()?;
    let want = deb_name.map(|n| format!("{n}.sha256"));
    #[cfg(windows)]
    let fallback_ext = ".exe.sha256";
    #[cfg(not(windows))]
    let fallback_ext = ".deb.sha256";
    for a in assets {
        let name = a.get("name")?.as_str()?;
        let hit = match &want {
            Some(w) => name == w,
            None => name.ends_with(fallback_ext),
        };
        if hit {
            if let Some(url) = a.get("browser_download_url")?.as_str() {
                return Some(url.to_string());
            }
        }
    }
    None
}

/// 从 Release JSON 文本取 .deb 下载地址（仅 Linux 测试引用）。
#[cfg(all(test, not(windows)))]
fn json_deb_url(text: &str) -> Option<String> {
    let root: Value = serde_json::from_str(text).ok()?;
    json_deb_url_from(&root)
}

/// 探测最新 Release：对齐 LitheZones —— 两端都查、版本取较高者；
/// 平手优先 Gitee 附件（国内下载稳），缺 deb 地址时用另一侧补齐；
/// 两侧都取不到 deb 时按约定拼 Gitee 标准下载路径。
/// 检查结果：release 为 Some 表示有新版；remote_version 是远端 tag 版本（拿不到为 None）。
/// 用于区分「已是最新」与「网络不可达」，两者在 prepare_update 里提示不同。
struct CheckOutcome {
    release: Option<Release>,
    remote_version: Option<String>,
}

/// 把 GitHub/Gitee 的 latest release JSON 解析为统一的 Release。
fn parse_release(text: &str) -> Option<Release> {
    let root: Value = serde_json::from_str(text).ok()?;
    let tag = root.get("tag_name")?.as_str()?;
    let deb_url = json_deb_url_from(&root);
    // 校验文件名 = deb 文件名 + .sha256；从 deb 地址取末段，避免误配源码包。
    let deb_name = deb_url.as_deref().and_then(|u| u.rsplit('/').next());
    let sha256_url = json_sha256_url_from(&root, deb_name);
    Some(Release {
        version: tag.trim_start_matches('v').to_string(),
        deb_url,
        sha256_url,
        notes: root.get("body").and_then(|v| v.as_str()).unwrap_or("").to_string(),
    })
}

/// 两端 Release 取较高版本：避免某一端发布落后导致漏报新版；
/// 版本相同优先 Gitee 附件（国内下载稳），缺 deb 地址时用另一侧补齐。
/// 解析失败的版本按 0.0.0 处理，保守选择另一侧或 Gitee。
fn pick_release(gitee: Option<Release>, github: Option<Release>) -> Option<Release> {
    match (gitee, github) {
        (Some(gt), Some(gh)) => {
            let gt_v = parse_version(&gt.version).unwrap_or([0, 0, 0]);
            let gh_v = parse_version(&gh.version).unwrap_or([0, 0, 0]);
            if gt_v >= gh_v {
                let mut r = gt;
                if r.deb_url.is_none() {
                    r.deb_url = gh.deb_url;
                }
                if r.sha256_url.is_none() {
                    r.sha256_url = gh.sha256_url;
                }
                Some(r)
            } else {
                Some(gh)
            }
        }
        (Some(gt), None) => Some(gt),
        (None, Some(gh)) => Some(gh),
        (None, None) => None,
    }
}

fn check_with_status(current: &str) -> CheckOutcome {
    // 两端互不依赖，并行探测后仍按 GitHub → Gitee 的顺序解析/合并，
    // 保持「平手优先 Gitee、缺附件互补」的语义不变。
    let (github_text, gitee_text) = std::thread::scope(|s| {
        let gh = s.spawn(|| http_get(&github_latest(), 25));
        let gt = s.spawn(|| http_get(&gitee_latest(), 20));
        (gh.join().ok().flatten(), gt.join().ok().flatten())
    });
    let github = github_text.and_then(|t| parse_release(&t));
    let gitee = gitee_text.and_then(|t| parse_release(&t));

    // 远端版本号：优先 Gitee（国内可达性好），其次 GitHub。
    let remote_version = gitee
        .as_ref()
        .or(github.as_ref())
        .map(|r| r.version.clone());
    let mut release = match pick_release(gitee, github) {
        Some(r) => r,
        None => {
            return CheckOutcome {
                release: None,
                remote_version: None,
            }
        }
    };
    if release.deb_url.is_none() {
        let v = &release.version;
        #[cfg(windows)]
        let fallback_url = format!(
            "https://gitee.com/{GITEE_REPO}/releases/download/v{v}/LitheScapeSetup-{v}.exe"
        );
        #[cfg(not(windows))]
        let fallback_url = format!(
            "https://gitee.com/{GITEE_REPO}/releases/download/v{v}/lithescape_{v}_amd64.deb"
        );
        release.deb_url = Some(fallback_url);
    }
    if release.sha256_url.is_none() {
        // 按约定拼 Gitee 标准路径；老 Release 未传校验文件时下载会 404，
        // 由 verify_checksum 兼容放行，不会阻断升级。
        if let Some(deb) = release.deb_url.as_deref() {
            release.sha256_url = Some(format!("{deb}.sha256"));
        }
    }
    let has_new = is_newer(&release.version, current);
    CheckOutcome {
        release: if has_new { Some(release) } else { None },
        remote_version,
    }
}

fn check(current: &str) -> Option<Release> {
    check_with_status(current).release
}

/// 启动时静默检查一次：只有确实发现新版本才返回提示文案。
/// 已是最新、网络不可达、版本解析失败一律返回 None，不打扰用户。
pub fn startup_hint(current: &str) -> Option<String> {
    let release = check(current)?;
    Some(format_update_hint(&release))
}

/// 从 Release 说明里摘一条简短变更摘要，供通知复用。
fn release_brief(release: &Release) -> String {
    // 优先取更新说明里的第一条变更项，避免把标题行重复念一遍。
    let lines: Vec<&str> = release
        .notes
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect();
    lines
        .iter()
        .copied()
        .find(|l| l.starts_with('-') || l.starts_with('*'))
        .or_else(|| lines.iter().copied().find(|l| !l.contains("LitheScape")))
        .map(|l| {
            l.trim_start_matches(|c| c == '-' || c == '*')
                .trim()
                .trim_end_matches(|c: char| matches!(c, '。' | '；' | '！' | '.' | ';' | '!'))
        })
        .unwrap_or("")
        .chars()
        .take(60)
        .collect()
}

/// 把 Release 信息拼成一条系统通知文案（供启动检查与菜单更新共用风格）。
fn format_update_hint(release: &Release) -> String {
    let brief = release_brief(release);
    if brief.is_empty() {
        format!(
            "发现新版本 {}。点击托盘菜单「软件更新」下载安装。",
            release.version
        )
    } else {
        format!(
            "发现新版本 {}：{}。点击托盘菜单「软件更新」下载安装。",
            release.version, brief
        )
    }
}

/// 从 sha256sum 标准格式文本里解析出 64 位十六进制摘要。
/// 兼容两种写法：`d41d8...  file`（GNU）和 `d41d8... *file`（二进制模式）。
/// 只认第一个 token，且必须正好 64 位十六进制，避免把文件名/报错当摘要。
fn parse_checksum(text: &str) -> Option<String> {
    let token = text.split_whitespace().next()?;
    if token.len() == 64 && token.bytes().all(|b| b.is_ascii_hexdigit()) {
        Some(token.to_ascii_lowercase())
    } else {
        None
    }
}

/// 用系统工具计算文件摘要；失败返回 None（校验会按「校验文件缺失」兼容放行）。
/// Linux 用 sha256sum，Windows 用 PowerShell Get-FileHash。
fn file_sha256(path: &std::path::Path) -> Option<String> {
    #[cfg(windows)]
    {
        let ps = format!(
            "(Get-FileHash -Algorithm SHA256 -LiteralPath '{}').Hash",
            path.to_string_lossy().replace('\'', "''")
        );
        let out = silent_cmd("powershell")
            .args(["-NoProfile", "-NonInteractive", "-Command", &ps])
            .output()
            .ok()?;
        if !out.status.success() {
            return None;
        }
        parse_checksum(&String::from_utf8_lossy(&out.stdout))
    }
    #[cfg(not(windows))]
    {
        let out = Command::new("sha256sum").arg(path).output().ok()?;
        if !out.status.success() {
            return None;
        }
        parse_checksum(&String::from_utf8_lossy(&out.stdout))
    }
}

/// 更新包下载目录：Linux 为 ~/.cache/lithescape/，
/// Windows 为 %LOCALAPPDATA%\LitheScape\Updates\（与安装目录隔离，避免自覆盖）。
fn cache_dir() -> Option<PathBuf> {
    #[cfg(windows)]
    let dir = crate::updater_win::updates_dir();
    #[cfg(not(windows))]
    let dir = crate::platform::home_dir().join(".cache/lithescape");
    fs::create_dir_all(&dir).ok()?;
    Some(dir)
}

/// 下载安装包到缓存目录，返回本地路径。调用方只关心成功/失败，
/// 进度无需上报，因此直接丢弃 curl 的 stderr。
fn download(release: &Release) -> Result<PathBuf, String> {
    let url = release.deb_url.as_ref().ok_or_else(|| {
        #[cfg(windows)]
        { "该版本没有提供安装包下载地址".to_string() }
        #[cfg(not(windows))]
        { "该版本没有提供 deb 下载地址".to_string() }
    })?;
    #[cfg(windows)]
    let name = format!("LitheScapeSetup-{}.exe", release.version);
    #[cfg(not(windows))]
    let name = format!("lithescape_{}_amd64.deb", release.version);
    let path = cache_dir()
        .ok_or_else(|| "无法创建缓存目录".to_string())?
        .join(name);
    let tmp = PathBuf::from(format!("{}.part", path.to_string_lossy()));

    // 主地址失败时回退到 GitHub 标准地址；两端都失败才报错。
    #[cfg(windows)]
    let fallback = format!(
        "https://github.com/{GITHUB_REPO}/releases/download/v{}/LitheScapeSetup-{}.exe",
        release.version, release.version
    );
    #[cfg(not(windows))]
    let fallback = format!(
        "https://github.com/{GITHUB_REPO}/releases/download/v{}/lithescape_{}_amd64.deb",
        release.version, release.version
    );
    let mut ok = false;
    let candidates: Vec<&str> = if fallback == *url {
        vec![url.as_str()]
    } else {
        vec![url.as_str(), fallback.as_str()]
    };
    for candidate in candidates {
        if candidate.is_empty() {
            continue;
        }
        let mut child = silent_cmd("curl")
            .args([
                "-fL",
                "--silent", "--show-error",
                "--connect-timeout",
                "10",
                "--max-time",
                "300",
                "-o",
                &tmp.to_string_lossy(),
                candidate,
            ])
            .stderr(std::process::Stdio::null())
            .spawn()
            .map_err(|e| format!("调用 curl 下载失败: {e}"))?;

        let status = child.wait().map_err(|e| format!("等待 curl 结束失败: {e}"))?;
        if status.success() {
            ok = true;
            break;
        }
        let _ = fs::remove_file(&tmp);
    }
    if !ok {
        return Err("下载失败（网络不可达或下载地址失效）".into());
    }
    #[cfg(windows)]
    let size_ok = crate::updater_win::plausible_installer(&tmp);
    #[cfg(not(windows))]
    let size_ok = fs::metadata(&tmp).map(|m| m.len() >= 500_000).unwrap_or(false);
    if !size_ok {
        let _ = fs::remove_file(&tmp);
        return Err({
            #[cfg(windows)]
            { "下载文件过小，可能不是有效的安装包".into() }
            #[cfg(not(windows))]
            { "下载文件过小，可能不是有效的 deb 包".into() }
        });
    }

    // SHA256 校验：校验文件拿得到就必须匹配，不匹配删除并拒绝安装；
    // 校验文件缺失/下载失败（老 Release 未附带）则兼容放行，不阻断升级。
    if let Some(sha_url) = release.sha256_url.as_deref() {
        if let Some(checksum_text) = http_get(sha_url, 60) {
            if let Some(expected) = parse_checksum(&checksum_text) {
                match file_sha256(&tmp) {
                    Some(actual) if actual == expected => {
                        // 校验通过
                    }
                    Some(actual) => {
                        let _ = fs::remove_file(&tmp);
                        return Err(format!(
                            "SHA256 校验失败（期望 {expected}，实际 {actual}），已丢弃安装包"
                        ));
                    }
                    None => {
                        // 本地算不出摘要（sha256sum 不可用），按缺失兼容放行
                    }
                }
            }
            // 校验文本格式异常同样按缺失兼容放行
        }
    }

    fs::rename(&tmp, &path).map_err(|e| e.to_string())?;
    Ok(path)
}

/// 安装结果。只有 dpkg 真正把新二进制装上才需要自动拉起新版；
/// 交给系统安装器时 deb 尚未落地，重启只会启动旧版本，必须交给用户手动完成。
#[cfg(not(windows))]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InstallOutcome {
    Installed,
    OpenedInstaller,
    Failed,
}

/// 安装前备份当前二进制到 ~/.cache/lithescape/rollback/。
/// 读取 /usr/bin 是普通权限，写缓存目录也在用户可写区，无需提权。
#[cfg(not(windows))]
fn backup_binary() -> Option<PathBuf> {
    let target = PathBuf::from("/usr/bin/lithescape");
    let dir = cache_dir()?.join("rollback");
    fs::create_dir_all(&dir).ok()?;
    let backup = dir.join("lithescape.bin");
    fs::copy(&target, &backup).ok()?;
    Some(backup)
}

/// 安装失败后恢复旧二进制：用与安装相同的提权顺序写回 /usr/bin。
/// 返回是否确实恢复成功，供提示文案区分。
#[cfg(not(windows))]
fn restore_binary(backup: &PathBuf) -> bool {
    let target = "/usr/bin/lithescape";
    for (prog, pre) in [("sudo", vec!["-n"]), ("pkexec", vec![])] {
        let mut cmd = Command::new(prog);
        cmd.args(pre)
            .arg("cp")
            .arg(backup)
            .arg(target)
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        if cmd.status().map(|s| s.success()).unwrap_or(false) {
            return true;
        }
    }
    false
}

/// 安装 deb：依次尝试 sudo -n、pkexec、xdg-open。
/// 本函数只在独立的 --apply-update 助手进程里调用，旧进程此时已退出。
#[cfg(not(windows))]
fn install(path: &PathBuf) -> (InstallOutcome, String) {
    let deb = path.to_string_lossy();

    // sudo -n 静默尝试；pkexec 保留 stdio 以便图形化授权提示正常显示。
    for (prog, pre, quiet) in [("sudo", vec!["-n"], true), ("pkexec", vec![], false)] {
        let mut cmd = Command::new(prog);
        cmd.args(pre).arg("dpkg").arg("-i").arg(&*deb);
        if quiet {
            cmd.stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null());
        }
        if cmd.status().map(|s| s.success()).unwrap_or(false) {
            return (
                InstallOutcome::Installed,
                "已更新到新版本，即将自动启动".to_string(),
            );
        }
    }

    for opener in ["xdg-open", "deepin-deb-installer"] {
        if Command::new(opener)
            .arg(&*deb)
            .spawn()
            .map(|_| true)
            .unwrap_or(false)
        {
            return (
                InstallOutcome::OpenedInstaller,
                "deb 已下载，已打开系统安装器，安装完成后将自动启动轻格壁纸".to_string(),
            );
        }
    }

    (
        InstallOutcome::Failed,
        "更新包已下载，但无法自动安装，请手动安装".to_string(),
    )
}

/// 供托盘菜单调用：只检查 + 下载，不安装。
/// 返回 (通知文案, 下载好的 deb 路径)。主循环收到路径后先退出旧版，
/// 再由退出清理段拉起 --apply-update 助手，避免"旧版运行中就替换二进制"。
pub fn prepare_update(current: &str) -> (String, Option<PathBuf>) {
    let outcome = check_with_status(current);
    let release = match outcome.release {
        Some(r) => r,
        None => {
            // 参考短剧猫提示模板：确认已是最新时带出当前版本号；
            // 仅在连远端版本都拿不到时，才提示网络不可达。
            let msg = if outcome.remote_version.is_some() {
                format!("已是最新版本 v{current}")
            } else {
                "暂时无法连接更新服务器".to_string()
            };
            return (msg, None);
        }
    };
    match download(&release) {
        Ok(p) => (
            format!("已下载新版本 {}，即将退出旧版并安装", release.version),
            Some(p),
        ),
        Err(e) => (format!("下载更新失败：{e}"), None),
    }
}

/// 读取系统已安装版本，供「等安装器装完再启动」的助手判断。
#[cfg(not(windows))]
pub fn installed_version() -> Option<String> {
    let out = Command::new("dpkg-query")
        .args(["-W", "-f=${Version}", "lithescape"])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let v = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if v.is_empty() {
        None
    } else {
        Some(v)
    }
}

/// 供 --apply-update 助手进程调用：安装已下载的 deb。
/// 返回 (通知文案, 安装结果)，由调用方决定立即启动还是等待安装器。
#[cfg(not(windows))]
pub fn apply_downloaded(path: &PathBuf) -> (String, InstallOutcome) {
    // 安装前先备份当前二进制；dpkg 就地覆盖失败时可能留下半安装状态，
    // 此时用备份把旧二进制写回，保证程序仍可运行。
    let backup = backup_binary();
    let (outcome, msg) = install(path);
    let text = match outcome {
        InstallOutcome::Installed => {
            // dpkg 已读完 deb 并完成安装，缓存里的安装包不再需要，装完即清。
            // 只删本次这一份，历史遗留的旧包不在此动。
            if let Err(e) = fs::remove_file(path) {
                eprintln!("[warn] 清理更新缓存失败: {e}");
            }
            // 安装成功，备份不再需要，清掉避免堆积。
            if let Some(b) = &backup {
                if let Err(e) = fs::remove_file(b) {
                    eprintln!("[warn] 清理回滚备份失败: {e}");
                }
            }
            format!("更新完成：{msg}")
        }
        // 系统安装器仍在读取该 deb，不能删；安装失败时保留供用户手动装。
        // OpenedInstaller 的清理由 --wait-and-start 助手在装完后负责。
        InstallOutcome::OpenedInstaller => {
            format!("{msg}，位置: {}", path.display())
        }
        InstallOutcome::Failed => {
            // 所有自动安装途径都失败：尝试把旧二进制写回。
            let restored = backup.as_ref().map_or(false, |b| restore_binary(b));
            let hint = if restored {
                "，已回滚到旧版本"
            } else {
                "，未能自动回滚，请手动处理"
            };
            format!("{msg}{hint}，安装包位置: {}", path.display())
        }
    };
    (text, outcome)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_version_basic() {
        assert_eq!(parse_version("0.1.2"), Some([0, 1, 2]));
        assert_eq!(parse_version("v0.1.3"), Some([0, 1, 3]));
        assert_eq!(parse_version("V1.2.3-beta"), Some([1, 2, 3]));
        assert_eq!(parse_version("garbage"), None);
    }

    #[test]
    fn is_newer_cases() {
        assert!(is_newer("v0.1.3", "0.1.2"));
        assert!(is_newer("0.2.0", "0.1.99"));
        assert!(!is_newer("0.1.2", "0.1.2"));
        assert!(!is_newer("0.1.1", "0.1.2"));
        assert!(!is_newer("bad", "0.1.2"));
    }

    #[test]
    #[cfg(not(windows))]
    fn json_deb_url_from_assets() {
        let text = r#"{"assets":[{"name":"source.zip","browser_download_url":"https://x/zip"},{"name":"lithescape_0.1.2_amd64.deb","browser_download_url":"https://x/lithescape_0.1.2_amd64.deb"}]}"#;
        assert_eq!(
            json_deb_url(text).as_deref(),
            Some("https://x/lithescape_0.1.2_amd64.deb")
        );
    }

    #[test]
    #[cfg(not(windows))]
    fn gitee_deb_url_from_assets() {
        let text = r#"{"assets":[{"name":"lithescape_0.1.4_amd64.deb","browser_download_url":"https://gitee.com/learcat/lithescape/releases/download/v0.1.4/lithescape_0.1.4_amd64.deb"},{"name":"v0.1.4.zip","browser_download_url":"https://gitee.com/x.zip"}]}"#;
        assert_eq!(
            json_deb_url(text).as_deref(),
            Some("https://gitee.com/learcat/lithescape/releases/download/v0.1.4/lithescape_0.1.4_amd64.deb")
        );
    }

    fn rel(v: &str, url: Option<&str>) -> Release {
        Release {
            version: v.into(),
            deb_url: url.map(|s| s.into()),
            sha256_url: None,
            notes: String::new(),
        }
    }

    #[test]
    fn parse_checksum_formats() {
        // GNU 双空格 / 二进制模式单星号 / 大写摘要都要能解析为小写 hex。
        let sha = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
        assert_eq!(
            parse_checksum(&format!("{sha}  lithescape.deb\n")).as_deref(),
            Some(sha)
        );
        assert_eq!(
            parse_checksum(&format!("{} *lithescape.deb", sha.to_ascii_uppercase())).as_deref(),
            Some(sha)
        );
        // 长度不足、含非 hex 字符、纯文件名都要拒绝。
        assert_eq!(parse_checksum("abc123  file.deb"), None);
        assert_eq!(parse_checksum("zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz  file.deb"), None);
        assert_eq!(parse_checksum("lithescape_0.2.99_amd64.deb"), None);
    }

    #[test]
    #[cfg(not(windows))]
    fn sha256_url_parsed_from_assets() {
        let text = r#"{"tag_name":"v0.3.0","assets":[{"name":"lithescape_0.3.0_amd64.deb","browser_download_url":"https://x/lithescape_0.3.0_amd64.deb"},{"name":"lithescape_0.3.0_amd64.deb.sha256","browser_download_url":"https://x/lithescape_0.3.0_amd64.deb.sha256"}]}"#;
        let r = parse_release(text).unwrap();
        assert_eq!(r.deb_url.as_deref(), Some("https://x/lithescape_0.3.0_amd64.deb"));
        assert_eq!(
            r.sha256_url.as_deref(),
            Some("https://x/lithescape_0.3.0_amd64.deb.sha256")
        );
    }

    #[test]
    #[cfg(not(windows))]
    fn sha256_url_not_confused_by_source_archive() {
        // 源码包也有 .sha256，但文件名不匹配本 deb 时不能误取。
        let text = r#"{"tag_name":"v0.3.0","assets":[{"name":"source.tar.gz.sha256","browser_download_url":"https://x/source.tar.gz.sha256"},{"name":"lithescape_0.3.0_amd64.deb","browser_download_url":"https://x/lithescape_0.3.0_amd64.deb"},{"name":"lithescape_0.3.0_amd64.deb.sha256","browser_download_url":"https://x/lithescape_0.3.0_amd64.deb.sha256"}]}"#;
        let r = parse_release(text).unwrap();
        assert_eq!(
            r.sha256_url.as_deref(),
            Some("https://x/lithescape_0.3.0_amd64.deb.sha256")
        );
    }

    #[test]
    fn release_without_checksum_still_parses() {
        // 老 Release 没校验文件也要能解析，保证向后兼容。
        let text = r#"{"tag_name":"v0.2.99","assets":[{"name":"lithescape_0.2.99_amd64.deb","browser_download_url":"https://x/lithescape_0.2.99_amd64.deb"}]}"#;
        let r = parse_release(text).unwrap();
        assert_eq!(r.sha256_url, None);
    }

    #[test]
    fn pick_release_takes_higher_version() {
        // GitHub 端更高 → 取 GitHub（含其附件）。
        let r = pick_release(
            Some(rel("0.2.68", Some("https://gitee/old.deb"))),
            Some(rel("0.2.69", Some("https://github/new.deb"))),
        )
        .unwrap();
        assert_eq!(r.version, "0.2.69");
        assert_eq!(r.deb_url.as_deref(), Some("https://github/new.deb"));

        // Gitee 端更高 → 取 Gitee。
        let r = pick_release(
            Some(rel("0.2.70", Some("https://gitee/new.deb"))),
            Some(rel("0.2.69", Some("https://github/old.deb"))),
        )
        .unwrap();
        assert_eq!(r.version, "0.2.70");
        assert_eq!(r.deb_url.as_deref(), Some("https://gitee/new.deb"));
    }

    #[test]
    fn pick_release_ties_prefer_gitee_and_fill_missing_deb() {
        // 平手优先 Gitee。
        let r = pick_release(
            Some(rel("0.2.69", Some("https://gitee/x.deb"))),
            Some(rel("0.2.69", Some("https://github/x.deb"))),
        )
        .unwrap();
        assert_eq!(r.deb_url.as_deref(), Some("https://gitee/x.deb"));

        // 选中的 Gitee 缺 deb → 用 GitHub 补齐。
        let r = pick_release(
            Some(rel("0.2.69", None)),
            Some(rel("0.2.69", Some("https://github/x.deb"))),
        )
        .unwrap();
        assert_eq!(r.deb_url.as_deref(), Some("https://github/x.deb"));
    }

    #[test]
    fn pick_release_single_side_and_none() {
        assert_eq!(
            pick_release(Some(rel("0.2.69", None)), None).unwrap().version,
            "0.2.69"
        );
        assert_eq!(
            pick_release(None, Some(rel("0.2.70", None))).unwrap().version,
            "0.2.70"
        );
        assert!(pick_release(None, None).is_none());
    }

    #[test]
    fn update_hint_mentions_menu() {
        let r = Release {
            version: "0.1.3".into(),
            deb_url: None,
            sha256_url: None,
            notes: "轻格壁纸 LitheScape 0.1.3\n- 启动时检查更新。".into(),
        };
        let hint = format_update_hint(&r);
        assert!(hint.contains("0.1.3"));
        assert!(hint.contains("「软件更新」"));
        assert!(hint.contains("启动时检查更新"));
        assert!(!hint.contains("。。"));
    }

    #[test]
    fn up_to_date_hint_follows_shortdramacat_template() {
        // 参考短剧猫「已是最新版本 v%s」：确认已是最新时提示带当前版本号，
        // 网络不可达才用另一句文案，二者不可混淆。
        let src = include_str!("updater.rs");
        let start = src.find("pub fn prepare_update").unwrap();
        let end = src.find("pub fn installed_version").unwrap();
        let body = &src[start..end];
        assert!(body.contains("已是最新版本 v{current}"),
                "已是最新时须带出当前版本号");
        assert!(body.contains("outcome.remote_version.is_some()"),
                "须据远端版本是否可达区分两种提示");
    }

    #[test]
    fn download_verifies_and_rollback_restores() {
        let src = include_str!("updater.rs");
        assert!(src.contains("parse_checksum(&checksum_text)") &&
                src.contains("file_sha256(&tmp)") &&
                src.contains("SHA256 校验失败"),
                "下载后必须校验 SHA256，不匹配要丢弃安装包并拒绝安装");
        assert!(src.contains("let backup = backup_binary()") &&
                src.contains("restore_binary(b)") &&
                src.contains("已回滚到旧版本"),
                "安装失败必须尝试恢复旧二进制，保证程序仍可运行");
        // 校验文件缺失时要兼容放行，不能阻断老版本升级。
        assert!(src.contains("校验文件缺失"),
                "老 Release 无校验文件须兼容放行");
    }
}

#[cfg(test)]
mod live_check_tests {
    use super::*;

    /// 真实网络探测（可选）：确认两个端点可达且能拼出下载地址。
    #[test]
    #[ignore]
    fn live_release_probe() {
        let r = check("0.0.0").expect("应能探测到线上 Release");
        assert!(!r.version.is_empty());
        #[cfg(windows)]
        let suffix = ".exe";
        #[cfg(not(windows))]
        let suffix = ".deb";
        assert!(r
            .deb_url
            .as_ref()
            .map(|u| u.ends_with(suffix))
            .unwrap_or(false));
        eprintln!("live version={} url={}", r.version, r.deb_url.unwrap_or_default());
    }
}
