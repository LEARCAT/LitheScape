//! Windows 更新助手：对应 LitheTouch 的 UpdateHelper。
//!
//! 主程序退出后由独立进程运行本逻辑：
//!   1. 等待父进程真正退出（--wait-pid），避免旧 exe 被占用导致覆盖失败；
//!   2. 以 Inno Setup 静默参数运行安装包（/VERYSILENT /NORESTART /SP- /SUPPRESSMSGBOXES）；
//!   3. 安装成功后清理安装包，并拉起新版 exe（--launch）。

use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

/// 等待指定 pid 退出（最多 60 秒），父进程已不存在时立即返回。
fn wait_pid(pid: u32) {
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    while std::time::Instant::now() < deadline {
        // tasklist 查询指定 pid 是否仍存活
        let out = Command::new("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH"])
            .output();
        match out {
            Ok(o) => {
                let text = String::from_utf8_lossy(&o.stdout);
                if !text.contains(&format!(" {pid} ")) {
                    return;
                }
            }
            Err(_) => return,
        }
        std::thread::sleep(Duration::from_millis(400));
    }
}

fn find_value(args: &[String], flag: &str) -> Option<String> {
    args.windows(2)
        .find(|w| w[0].eq_ignore_ascii_case(flag))
        .map(|w| w[1].trim_matches('"').to_string())
}

/// 标准安装位置（与 installer/LitheScape.iss 的 DefaultDirName 一致）。
pub fn installed_exe() -> PathBuf {
    crate::platform::local_appdata_path()
        .join("Programs/LitheScape/LitheScape.exe")
}

/// 运行 --apply-update 助手流程。返回是否安装成功。
pub fn apply_update(args: &[String]) -> bool {
    let installer = match find_value(args, "--apply-update") {
        Some(s) => PathBuf::from(s),
        None => return false,
    };
    if !installer.is_file() {
        eprintln!("[warn] 更新助手：找不到安装包 {}", installer.display());
        return false;
    }
    if let Some(pid) = find_value(args, "--wait-pid").and_then(|s| s.parse::<u32>().ok()) {
        if pid > 0 {
            wait_pid(pid);
        }
    }

    let status = Command::new(&installer)
        .args(["/VERYSILENT", "/NORESTART", "/SP-", "/SUPPRESSMSGBOXES"])
        .status();
    let ok = matches!(status, Ok(s) if s.success());
    if !ok {
        eprintln!("[warn] 更新助手：静默安装失败，保留安装包 {:?}", status);
        return false;
    }
    let _ = std::fs::remove_file(&installer);
    eprintln!("[info] 更新助手：安装完成，已清理安装包");

    if let Some(launch) = find_value(args, "--launch").map(PathBuf::from) {
        if launch.is_file() {
            let _ = Command::new(&launch).spawn();
        }
    }
    true
}

/// 当前安装包文件名（供 updater.rs 的 asset 匹配）。
pub fn is_installer_name(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    lower.ends_with(".exe") && lower.contains("setup")
}

/// 安装包下载目录。与安装目录 {app} 隔离，避免 Inno Setup 清空目录时误删待装包。
pub fn updates_dir() -> PathBuf {
    crate::platform::state_dir().join("Updates")
}

/// 校验安装包是否具备合理体积（Inno Setup 安装包通常 > 500KB）。
pub fn plausible_installer(path: &Path) -> bool {
    std::fs::metadata(path).map(|m| m.len() >= 500_000).unwrap_or(false)
}

/// 下载完成后由托盘线程调用：把当前 exe 复制一份独立助手到 Updates 目录，
/// 脱离安装目录运行，避免与 Inno Setup 的 [InstallDelete] / 覆盖安装冲突
/// （安装包内 PrepareToInstall 会 taskkill /F /T /IM LitheScape.exe，
///  助手改名为 LitheScapeUpdate.exe 就不会被误杀）。
/// 随后主程序应主动退出，助手等待其退出后静默安装并启动新版。
pub fn launch_apply_helper(installer: &Path) -> bool {
    let exe = match crate::platform::current_exe() {
        Some(p) => p,
        None => return false,
    };
    let helper_dir = updates_dir();
    if std::fs::create_dir_all(&helper_dir).is_err() {
        return false;
    }
    let helper = helper_dir.join("LitheScapeUpdate.exe");
    let _ = std::fs::remove_file(&helper);
    if std::fs::copy(&exe, &helper).is_err() && !helper.is_file() {
        return false;
    }
    let pid = std::process::id().to_string();
    let launch = installed_exe().to_string_lossy().to_string();
    let inst = installer.to_string_lossy().to_string();
    crate::platform::spawn_detached(
        &helper,
        &[
            "--apply-update",
            &inst,
            "--wait-pid",
            &pid,
            "--launch",
            &launch,
        ],
    )
}
