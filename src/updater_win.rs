//! Windows 更新助手：对应 LitheTouch 的 UpdateHelper。
//!
//! 主程序退出后由独立进程运行本逻辑：
//!   1. 等待父进程真正退出（--wait-pid），避免旧 exe 被占用导致覆盖失败；
//!   2. 以 Inno Setup 静默参数运行安装包（/VERYSILENT /NORESTART /SP- /SUPPRESSMSGBOXES）；
//!   3. 安装成功后清理安装包，并拉起新版 exe（--launch）。

use std::path::{Path, PathBuf};
use std::time::Duration;

/// 等待指定 pid 退出（最多 60 秒），父进程已不存在时立即返回。
fn wait_pid(pid: u32) {
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    while std::time::Instant::now() < deadline {
        // tasklist 查询指定 pid 是否仍存活（silent_command 杜绝控制台黑窗）
        let out = crate::platform::win::silent_command("tasklist")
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

/// 当前安装目录的 exe 路径（优先当前进程，其次安装目录资源）。
/// 默认 D:\LitheSoft\LitheScape，自定义安装与便携运行同样适用。
pub fn installed_exe() -> PathBuf {
    crate::platform::current_exe()
        .filter(|p| p.file_name().and_then(|n| n.to_str()) == Some("LitheScape.exe"))
        .or_else(|| crate::platform::app_dir().map(|d| d.join("LitheScape.exe")))
        .unwrap_or_else(|| {
            crate::platform::local_appdata_path()
                .join("Programs/LitheScape/LitheScape.exe")
        })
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

    // --launch 由主程序按 current_exe() 传入，代表用户实际安装目录的 exe。
    // 安装包设了 UsePreviousAppDir=no，必须显式传 /DIR 覆盖同一目录，
    // 否则自定义安装的用户更新后会被装回默认路径，导致启动的还是旧版本。
    let launch = find_value(args, "--launch").map(PathBuf::from);
    let mut run = crate::platform::win::silent_command(&installer);
    run.args(["/VERYSILENT", "/NORESTART", "/SP-", "/SUPPRESSMSGBOXES"]);
    if let Some(dir) = launch.as_ref().and_then(|p| p.parent()) {
        if !dir.as_os_str().is_empty() {
            // 不要手工加引号：Rust Command 在 Windows 上会自动为含空格的参数
            // 加引号，手工引号会被二次转义，导致 Inno Setup 收到带引号的非法路径。
            run.arg(format!("/DIR={}", dir.display()));
        }
    }
    let status = run.status();
    let ok = matches!(status, Ok(s) if s.success());
    if !ok {
        eprintln!("[warn] 更新助手：静默安装失败，保留安装包 {:?}", status);
        return false;
    }
    eprintln!("[info] 更新助手：安装完成，目标目录 {:?}", launch.as_ref().and_then(|p| p.parent()));
    let _ = std::fs::remove_file(&installer);

    if let Some(launch) = launch {
        if launch.is_file() {
            use std::process::Stdio;
            let _ = crate::platform::win::silent_command(&launch)
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn();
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
