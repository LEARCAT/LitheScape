// 仅 Windows GNU 目标：把 lithescape.ico 作为 Win32 图标资源嵌入 exe，
// 让资源管理器、任务栏与桌面快捷方式都能显示应用图标（无需额外 .lnk 图标配置）。
fn main() {
    println!("cargo:rerun-if-changed=icons/lithescape.ico");
    println!("cargo:rerun-if-changed=icons/lithescape.rc");

    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }
    if std::env::var("CARGO_CFG_TARGET_ENV").as_deref() != Ok("gnu") {
        return;
    }

    let out = std::path::PathBuf::from(std::env::var("OUT_DIR").expect("OUT_DIR"))
        .join("lithescape.res");
    let windres = std::env::var("WINDRES")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "windres".to_string());

    let status = std::process::Command::new(&windres)
        .args(["-i", "icons/lithescape.rc", "-O", "coff", "-o"])
        .arg(&out)
        .status()
        .unwrap_or_else(|e| panic!("无法运行 windres ({windres}): {e}"));
    assert!(status.success(), "windres 编译图标资源失败: {status}");
    println!("cargo:rustc-link-arg={}", out.display());
}
