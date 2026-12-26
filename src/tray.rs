//! SNI (StatusNotifierItem) 托盘 + DBusMenu 菜单
//!
//! 直接使用 zbus 实现标准协议，不依赖 GTK / AppIndicator。
//! deepin V25 的 dock 同时支持 SNI，图标会在托盘区显示。

use crate::config::{
    current_wallpaper_view_is_fav_from, fav_slideshow_secs, fav_slideshow_timed, is_favorite_mode,
    is_favorite_mode_from, is_favorite_mode_with, load_fav_slideshow, load_favorites, load_state,
    save_fav_slideshow, Config, HistoryItem, MetaInfo, State,
};
use crate::{bing, VERSION};
#[cfg(not(windows))]
use std::collections::HashMap;
#[cfg(not(windows))]
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
#[cfg(not(windows))]
use zbus::interface;
#[cfg(not(windows))]
use zbus::zvariant::{ObjectPath, OwnedValue, Value};
use std::time::{Duration, Instant};
#[cfg(not(windows))]
use tokio::sync::mpsc::UnboundedSender;

// 菜单项 ID：Linux DBusMenu 与 Windows 右键菜单共用同一份定义，防止两端漂移。
pub(crate) const ID_NOW: i32 = 1;
pub(crate) const ID_UPDATE: i32 = 8;
pub(crate) const ID_QUIT: i32 = 9;
pub(crate) const ID_PREVIEW: i32 = 10; // 壁纸画廊
pub(crate) const ID_FAVORITES: i32 = 11; // 壁纸收藏
pub(crate) const ID_SETTINGS: i32 = 12;  // 功能设置
// 0.2.87：左键点托盘图标走 toggle（开则关、关则开），与菜单「壁纸画廊」区分。
pub(crate) const ID_TOGGLE: i32 = 13;

/// 一条预览记录
#[derive(Clone)]
pub struct PreviewItem {
    pub index: i32,
    pub title: String,
    pub date: String,
    pub image_url: String,
    pub meta: MetaInfo,
}

/// 忙碌状态的最大持续时间。超过后强制复位，防止任何意外（线程 panic、
/// 外部命令无响应、异常退出）导致 busy 永久为 true、菜单永久变灰。
const BUSY_STUCK_TIMEOUT: Duration = Duration::from_secs(90);

/// 忙碌状态：记录开始时间，超时自动失效。
#[derive(Clone, Default)]
pub struct BusyState {
    since: Arc<Mutex<Option<Instant>>>,
}

impl BusyState {
    pub fn set(&self, v: bool) {
        if let Ok(mut s) = self.since.lock() {
            *s = if v { Some(Instant::now()) } else { None };
        }
    }

    pub fn is_set(&self) -> bool {
        let mut s = match self.since.lock() {
            Ok(s) => s,
            Err(e) => e.into_inner(),
        };
        match *s {
            Some(t) if t.elapsed() > BUSY_STUCK_TIMEOUT => {
                eprintln!("[warn] 忙碌状态超时，已强制复位");
                *s = None;
                false
            }
            Some(_) => true,
            None => false,
        }
    }
}

/// RAII 守卫：无论正常结束、提前返回还是 panic，离开作用域都清除 busy。
pub struct BusyGuard(Shared);

impl Drop for BusyGuard {
    fn drop(&mut self) {
        self.0.set_busy(false);
    }
}

#[derive(Clone)]
pub struct Shared {
    pub cfg: Arc<Mutex<Config>>,
    pub busy: BusyState,
    pub previews: Arc<Mutex<Vec<PreviewItem>>>,
    pub gallery_port: Arc<Mutex<u16>>,
    /// 更新包下载完成后回传给主循环，主循环退出后再交给助手安装（Linux 专用；
    /// Windows 由 updater_win::launch_apply_helper 直接拉起独立助手）。
    #[cfg(not(windows))]
    pub update_tx: Option<UnboundedSender<PathBuf>>,
}

impl Shared {
    pub fn set_busy(&self, v: bool) {
        self.busy.set(v);
    }
    pub fn is_busy(&self) -> bool {
        self.busy.is_set()
    }
    /// 进入忙碌状态；若已在忙碌中返回 false（避免重复任务）。
    pub fn begin_busy(&self) -> bool {
        if self.is_busy() {
            return false;
        }
        self.set_busy(true);
        true
    }
    pub fn busy_guard(&self) -> BusyGuard {
        BusyGuard(self.clone())
    }
}

#[cfg(not(windows))]
fn menu_item(id: i32, label: &str, enabled: bool) -> OwnedValue {
    let mut props: HashMap<String, OwnedValue> = HashMap::new();
    props.insert("label".into(), Value::new(label).try_to_owned().unwrap());
    props.insert(
        "type".into(),
        Value::new("standard").try_to_owned().unwrap(),
    );
    props.insert(
        "enabled".into(),
        Value::new(enabled).try_to_owned().unwrap(),
    );
    Value::new((id, props, Vec::<OwnedValue>::new()))
        .try_to_owned()
        .unwrap()
}

#[cfg(not(windows))]
fn menu_layout() -> (i32, HashMap<String, OwnedValue>, Vec<OwnedValue>) {
    // 不因 busy 把整组操作置灰：Qt 菜单在项被禁用时会忽略点击，
    // 用户感知就是「托盘点击没反应」。改为全部可用，由 handle_click
    // 内部提示「正在处理」，busy 也有 90 秒超时兜底。
    let children = vec![
        menu_item(ID_NOW, "每日壁纸", true),
        menu_item(ID_PREVIEW, "壁纸画廊", true),
        menu_item(ID_FAVORITES, "壁纸收藏", true),
        menu_item(ID_SETTINGS, "功能设置", true),
        menu_item(ID_UPDATE, "软件更新", true),
        menu_item(ID_QUIT, "退出软件", true),
    ];

    let mut props: HashMap<String, OwnedValue> = HashMap::new();
    props.insert(
        "type".into(),
        Value::new("standard").try_to_owned().unwrap(),
    );
    (0, props, children)
}

#[cfg(not(windows))]
pub struct SniItem {
    /// 菜单/托盘点击统一投递给主循环，绝不在 DBus 回调里做耗时操作
    click_tx: ClickSender,
}

#[cfg(not(windows))]
impl SniItem {
    pub fn new(click_tx: ClickSender) -> Self {
        Self { click_tx }
    }
}

#[cfg(not(windows))]
#[interface(name = "org.kde.StatusNotifierItem")]
impl SniItem {
    #[zbus(property, name = "Category")]
    fn category(&self) -> String {
        "ApplicationStatus".into()
    }

    #[zbus(property, name = "Id")]
    fn id(&self) -> String {
        "lithescape".into()
    }

    #[zbus(property, name = "Title")]
    fn title(&self) -> String {
        let state: State = load_state();
        if state.last_title.is_empty() {
            "LitheScape 轻格壁纸".into()
        } else {
            format!("轻格壁纸 - {}", state.last_title)
        }
    }

    #[zbus(property, name = "Status")]
    fn status(&self) -> String {
        "Active".into()
    }

    #[zbus(property, name = "IconName")]
    fn icon_name(&self) -> String {
        "lithescape".into()
    }

    /// 内嵌 48x48 ARGB32 像素，绕过图标主题缓存问题，确保 dock 一定能显示
    #[zbus(property, name = "IconPixmap")]
    fn icon_pixmap(&self) -> Vec<(i32, i32, Vec<u8>)> {
        const ARGB: &[u8] = include_bytes!("../icon-48.argb");
        vec![(48, 48, ARGB.to_vec())]
    }

    // IconName + IconPixmap 双保险：主题可find则用主题，否则用内嵌像素

    #[zbus(property, name = "Menu")]
    fn menu(&self) -> ObjectPath<'static> {
        ObjectPath::try_from("/Menu").unwrap()
    }

    #[zbus(property, name = "ItemIsMenu")]
    fn item_is_menu(&self) -> bool {
        false
    }

    #[zbus(property, name = "ToolTip")]
    fn tool_tip(
        &self,
    ) -> (
        String,
        Vec<(i32, i32, i32, i32)>,
        String,
        HashMap<String, OwnedValue>,
    ) {
        let state: State = load_state();
        (
            "lithescape".into(),
            vec![(0, 0, 0, 0)],
            if state.last_title.is_empty() {
                "LitheScape 轻格壁纸".into()
            } else {
                state.last_title
            },
            HashMap::new(),
        )
    }

    /// 左键点击托盘 —— 切换壁纸画廊显隐（开则关、关则开）。
    /// 投递给主循环异步处理，不阻塞 SNI 连接。菜单里的「壁纸画廊」仍是纯打开。
    fn activate(&self, _x: i32, _y: i32) {
        if let Some(tx) = self.click_tx.lock().unwrap().as_ref() {
            let _ = tx.send(ID_TOGGLE);
        }
    }

    /// 中键点击托盘 —— 打开功能设置（同样走主循环，避免回调内耗时）
    fn secondary_activate(&self, _x: i32, _y: i32) {
        if let Some(tx) = self.click_tx.lock().unwrap().as_ref() {
            let _ = tx.send(ID_SETTINGS);
        }
    }

    fn context_menu(&self, _x: i32, _y: i32) {
        // DBusMenu 由客户端通过 Menu 属性拉取，无需额外动作
    }
}

/// 菜单点击发送端：由 event() 持有，只负责投递 id，绝不在 DBus 回调里执行业务逻辑。
/// 双端共享同一类型别名，避免 main.rs 与 tray.rs 各自定义漂移。
pub(crate) type ClickSender = Arc<Mutex<Option<UnboundedSender<i32>>>>;

#[cfg(not(windows))]
pub struct DbMenu {
    click_tx: ClickSender,
}

#[cfg(not(windows))]
impl DbMenu {
    pub fn new(click_tx: ClickSender) -> Self {
        Self { click_tx }
    }
}

/// 在主 tokio 循环里处理菜单点击。
/// 与 DBus 回调解耦：所有耗时操作（网络、命令、文件 IO）都在这里或子线程执行，
/// 即使卡住也不会阻塞 SNI 连接，不会拖累整个托盘。
pub fn dispatch_click(shared: &Shared, id: i32) {
    // 按需读 state/config：ID_UPDATE、ID_QUIT 根本用不到，旧实现每次点击
    // 都白白反序列化 state.json 一遍。
    match id {
        ID_NOW => {
            if !shared.begin_busy() {
                crate::platform::notify("请稍候", "正在更换壁纸，完成后再试");
                return;
            }
            let cfg = shared.cfg.lock().map(|c| c.clone()).unwrap_or_default();
            let sh = shared.clone(); // owned 副本，供子线程使用
            std::thread::spawn(move || {
                let _guard = sh.busy_guard();
                match bing::apply(0, true, &cfg) {
                    Ok(msg) => crate::platform::notify("壁纸已更新", &msg),
                    Err(e) => crate::platform::notify("更换失败", &e),
                }
            });
        }
        ID_TOGGLE | ID_PREVIEW | ID_FAVORITES | ID_SETTINGS => {
            // 「壁纸收藏」菜单固定进收藏；左键点托盘则跟随当前壁纸的设置来源——
            // 收藏里设的就进收藏，全部壁纸里设的就进全部。
            // 复用同一次 load_state 的结果，避免为判断视图重复反序列化 state.json。
            let state: State = load_state();
            let favorites = id == ID_FAVORITES || current_wallpaper_view_is_fav_from(&state);
            let settings = id == ID_SETTINGS;
            let toggle = id == ID_TOGGLE;
            let label = if settings { "功能设置" }
                        else if id == ID_FAVORITES { "壁纸收藏" }
                        else { "壁纸画廊" };
            let port = shared.gallery_port.lock().map(|p| *p).unwrap_or(0);
            if port == 0 {
                crate::platform::notify(label, "画廊服务未启动，请重启程序");
                return;
            }
            let items = shared
                .previews
                .lock()
                .map(|p| p.clone())
                .unwrap_or_default();
            if items.is_empty() && !settings {
                crate::platform::notify(label, "壁纸列表加载中，请稍后再点一次");
            }
            // 只预热「当前要显示的那一张」大图：弹窗后画廊立刻要显示它。
            // 不再全量预热所有壁纸——导入大量图片后，逐个下载几百张会和画廊
            // 抢 IO 拖慢弹出；其余缩略图/大图由画廊进程按需、渐进加载。
            let cur_idx = state.current_index as usize;
            if let Some(item) = items.get(cur_idx).cloned() {
                std::thread::spawn(move || {
                    let _ = crate::gallery::ensure_large(&item);
                });
            }
            if settings {
                crate::gallery::open_settings(port);
            } else if toggle {
                // 左键托盘：面板已开则关、未开则开（Qt 端按可见性决定）。
                crate::gallery::toggle(port, favorites, state.current_index);
            } else {
                crate::gallery::open(port, favorites, state.current_index);
            }
        }
        ID_UPDATE => {
            #[cfg(windows)]
            std::thread::spawn(check_update);
            #[cfg(not(windows))]
            {
                if let Some(tx) = shared.update_tx.clone() {
                    std::thread::spawn(move || check_update(tx));
                }
            }
        }
        ID_QUIT => {
            // 桌面天气卡片与画廊同属 Qt 常驻子进程，主程序 exit 不会带走它；
            // 先通知它一起退出，否则用户看到「软件退了、卡片还在」。
            #[cfg(windows)]
            {
                // 让 Win32 托盘消息循环正常结束，以便 WM_DESTROY 删除托盘图标、
                // 再由 main 收尾退出 Qt 子进程（直接 process::exit 会留幽灵图标）。
                crate::tray_win::request_quit();
            }
            #[cfg(not(windows))]
            {
                crate::gallery::quit_qt_gallery();
                std::process::exit(0);
            }
        }
        _ => {}
    }
}

#[cfg(not(windows))]
#[interface(name = "com.canonical.dbusmenu")]
impl DbMenu {
    #[zbus(property, name = "Version")]
    fn version(&self) -> u32 {
        3
    }

    #[zbus(property, name = "TextDirection")]
    fn text_direction(&self) -> String {
        "ltr".into()
    }

    #[zbus(property, name = "Status")]
    fn status(&self) -> String {
        "normal".into()
    }

    #[zbus(out_args("revision", "layout"))]
    fn get_layout(
        &self,
        parent_id: i32,
        _recursion_depth: i32,
        _property_names: Vec<String>,
    ) -> (u32, (i32, HashMap<String, OwnedValue>, Vec<OwnedValue>)) {
        if parent_id != 0 {
            return (1, (parent_id, HashMap::new(), Vec::new()));
        }
        (1, menu_layout())
    }

    /// DBusMenu Event：只把点击 id 投递给主循环，立即返回。
    ///
    /// 关键：绝不能在这个 DBus 回调里做下载壁纸、执行命令、读写文件等耗时操作，
    /// 否则会阻塞整个 SNI 连接；dock 轮询这个连接时超时，会拖累整个托盘区。
    /// 参考 LitheZones 的做法：回调里只发 channel，业务逻辑交给主 tokio 循环。
    fn event(
        &self,
        id: i32,
        event_id: &str,
        _data: OwnedValue,
        _timestamp: u32,
    ) -> zbus::fdo::Result<bool> {
        if event_id == "clicked" {
            if let Some(tx) = self.click_tx.lock().unwrap().as_ref() {
                let _ = tx.send(id);
                return Ok(true);
            }
        }
        Ok(false)
    }

    fn about_to_show(&self, id: i32) -> zbus::fdo::Result<bool> {
        Ok(id == 0)
    }
}

/// 软件更新：检查 + 下载，只发头尾两条通知，最后把 deb 路径回传主循环。
/// 旧进程随后退出释放 D-Bus 名称，由 --apply-update 助手安装。
///
/// deepin V25 的通知中心不渲染 value 进度条，且 replaces_id 不会原地替换，
/// 逐百分比推送会堆一长串通知卡片。因此这里只发两条：
///   头：「正在检查更新…」点击立即反馈
///   尾：下载完成 / 已是最新 / 失败，一条结果
/// 下载过程静默，不弹通知。
fn check_update(#[cfg(not(windows))] update_tx: UnboundedSender<PathBuf>) {
    // 1) 点击即反馈：立刻弹「正在检查更新」，避免用户以为没反应
    let id = crate::platform::notify_progress("软件更新", "正在检查更新…", 0, 0).unwrap_or(0);

    // 2) 下载阶段静默，不逐百分比推送通知
    let (msg, deb) = crate::updater::prepare_update(VERSION);

    // 3) 只发一条结果通知（标准桌面替换头那条；deepin 上呈现为头尾两条）
    let final_msg = if deb.is_some() {
        format!("{msg}，正在安装…")
    } else {
        msg
    };
    let _ = crate::platform::notify_progress("软件更新", &final_msg, 100, id);

    if let Some(path) = deb {
        #[cfg(windows)]
        {
            // Windows：下载完成后拉起独立助手并主动退出，助手等待本进程
            // 退出后静默安装新版并拉起，避免 exe 被占用导致覆盖失败。
            if crate::updater_win::launch_apply_helper(&path) {
                crate::gallery::quit_qt_gallery();
                std::process::exit(0);
            }
        }
        #[cfg(not(windows))]
        {
            let _ = update_tx.send(path);
        }
    }
}

/// 后台预加载壁纸元数据并定时刷新（大图在用户打开画廊时才下载）。
/// Bing 接口只给最近 8 天，这里把拉到的数据合并进本地归档，
/// 画廊数据源 = 归档全部历史，因此用得越久可浏览的天数越多。
pub fn spawn_preview_loader(shared: Shared) {
    std::thread::spawn(move || loop {
        let cfg = shared.cfg.lock().map(|c| c.clone()).unwrap_or_default();
        // Bing 单次上限 8 条，取满
        if let Ok(recent) = bing::fetch_recent(&cfg, 8) {
            let fresh: Vec<crate::config::HistoryItem> = recent
                .into_iter()
                .map(|(meta, image_url)| crate::config::HistoryItem { meta, image_url })
                .collect();
            crate::config::merge_history(fresh);
        }
        // 从归档重建预览列表：按日期倒序，index 0 为最新
        let history = crate::config::load_history();
        let items: Vec<PreviewItem> = history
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
        if !items.is_empty() {
            if let Ok(mut p) = shared.previews.lock() {
                *p = items;
            }
        }
        std::thread::sleep(std::time::Duration::from_secs(3600));
    });
}

/// 启动时执行一次：把壁纸切换为必应每日壁纸（index 0）。
/// 但用户当前用的是收藏壁纸、或已开启收藏自动更换时，绝不覆盖用户的选择。
/// 放在独立线程，不阻塞托盘注册；用 busy 锁避免与用户点击/定时器冲突。
/// 成功不弹通知（静默完成），失败才提示用户。
pub fn spawn_startup_apply(shared: Shared) {
    std::thread::spawn(move || {
        // 让预览加载器先把元数据/历史归档建好，启动换壁纸随后进行
        std::thread::sleep(std::time::Duration::from_secs(1));
        if is_favorite_mode() {
            eprintln!("[info] 当前为用户选定 / 收藏壁纸，启动不切换每日壁纸");
            return;
        }
        // 当前是每日壁纸（或首次运行）：自动切到当日壁纸。
        // 收藏轮播线程只在当前为收藏壁纸时才动作，不会覆盖这里。
        if !shared.begin_busy() {
            return;
        }
        let _guard = shared.busy_guard();
        let cfg = shared.cfg.lock().map(|c| c.clone()).unwrap_or_default();
        match bing::apply(0, false, &cfg) {
            Ok(_) => {
                // 对齐每日壁纸基准到今天，避免 periodic 线程随后再重复换一次。
                let mut d = crate::config::load_daily_mode();
                d.last_date = chrono::Local::now().format("%Y%m%d").to_string();
                crate::config::save_daily_mode(&d);
                eprintln!("[info] 启动已切换为每日壁纸");
            }
            Err(e) => crate::platform::notify("轻格壁纸", &format!("启动时设置壁纸失败：{e}")),
        }
    });
}

/// 「登录时」模式：程序启动、收藏列表就绪后切一次收藏壁纸，之后不按计时器轮询。
pub fn spawn_login_favorite_apply() {
    std::thread::spawn(move || {
        // 等预览加载器把历史归档建好，和启动切每日壁纸同节奏。
        std::thread::sleep(std::time::Duration::from_secs(2));
        let cfg = load_fav_slideshow();
        if cfg.enabled && cfg.unit == "login" {
            // 当前用的是每日壁纸时，收藏轮播（含登录时的一次性切换）必须让位，
            // 否则启动就用收藏壁纸覆盖用户刚选的每日壁纸。
            if !is_favorite_mode() {
                eprintln!("[info] 当前为每日壁纸，登录时不切换收藏壁纸");
                return;
            }
            start_favorite_rotation();
            eprintln!("[info] 登录时模式：启动已切换一次收藏壁纸");
        }
    });
}

/// 顺序轮播时按 last_enddate 找下一张收藏的索引；last_enddate 为空或已不在收藏中则从 0 开始。
fn next_favorite_index(favorites: &[HistoryItem], last_enddate: &str) -> usize {
    if last_enddate.is_empty() {
        return 0;
    }
    favorites
        .iter()
        .position(|h| h.meta.enddate == last_enddate)
        .map(|p| (p + 1) % favorites.len())
        .unwrap_or(0)
}

/// 开启收藏自动更换时立即切到一张收藏壁纸。
/// 必须先进入「收藏壁纸」状态，轮播线程才会接管；否则用户当前还是每日壁纸，
/// 轮播线程按设计不动作，开启后要等到用户手动收藏一张才生效。
pub fn start_favorite_rotation() {
    let favorites = load_favorites();
    if favorites.is_empty() {
        return;
    }
    let mut fav_cfg = load_fav_slideshow();
    let pos = next_favorite_index(&favorites, &fav_cfg.last_enddate);
    let target = favorites[pos].clone();
    match bing::apply_favorite(&target) {
        Ok(_) => {
            fav_cfg.last_switch = chrono::Local::now().timestamp().to_string();
            fav_cfg.last_enddate = target.meta.enddate.clone();
        }
        Err(e) => {
            // 失败时清空计时，下一轮尽快重试
            fav_cfg.last_switch.clear();
            crate::platform::notify("收藏轮播失败", &e);
        }
    }
    save_fav_slideshow(&fav_cfg);
}

/// 收藏壁纸自动更换：按用户设定的「秒/分钟/小时」间隔轮换已收藏壁纸；
/// login/wake 只在程序启动时切换一次。
/// 每 5 秒检查一次到期情况，避免开启后还要等一整个周期才生效。
pub fn spawn_favorite_rotation(shared: Shared) {
    std::thread::spawn(move || loop {
        std::thread::sleep(Duration::from_secs(5));
        let mut fav_cfg = load_fav_slideshow();
        if !fav_cfg.enabled {
            continue;
        }
        // 智能暂停：窗口最大化时不轮换，避免打断游戏或视频。
        if crate::smart_pause::is_paused() {
            continue;
        }
        // 登录时/唤醒时不是计时轮播：只在启动或对应事件触发时切一次。
        // 绝不能用 u64::MAX 当间隔——转成 i64 会变成 -1，导致每 5 秒都判为到期。
        if !fav_slideshow_timed(&fav_cfg) {
            continue;
        }
        // 只在「当前是收藏壁纸」时轮换；用户选用每日壁纸时保持当日壁纸，
        // 不会被收藏轮播覆盖（对应：每日壁纸 = 自动使用当日壁纸）。
        // 判定视图需要收藏列表时，顺带把同一份列表留给下面的轮换使用，
        // 避免每轮重复反序列化 favorites.json。
        let state: State = load_state();
        let mut loaded_favorites: Option<Vec<HistoryItem>> = None;
        let is_fav = if state.wallpaper_mode.is_empty() {
            let f = load_favorites();
            let v = is_favorite_mode_with(&state, &f);
            loaded_favorites = Some(f);
            v
        } else {
            // wallpaper_mode 非空时判定不读收藏列表，保持原有的最少读盘次数。
            is_favorite_mode_from(&state)
        };
        if !is_fav {
            continue;
        }
        let favorites = loaded_favorites.unwrap_or_else(load_favorites);
        if favorites.is_empty() {
            continue;
        }
        let now = chrono::Local::now().timestamp();
        let last = fav_cfg.last_switch.parse::<i64>().unwrap_or(0);
        // 勾选时只记配置、不立即换壁纸：没有计时起点就补齐并跳过，
        // 等到用户选定的间隔到期才切第一张。
        if last == 0 {
            fav_cfg.last_switch = now.to_string();
            save_fav_slideshow(&fav_cfg);
            continue;
        }
        let interval_secs = fav_slideshow_secs(&fav_cfg).min(i64::MAX as u64) as i64;
        if now.saturating_sub(last) < interval_secs {
            continue;
        }
        if !shared.begin_busy() {
            continue;
        }
        let _guard = shared.busy_guard();

        // 0.2.81：更换方式支持顺序 / 随机 / 保持不变。
        // keep=保持不变：直接跳过本次轮换，壁纸停留在当前收藏。
        let prefs = crate::config::load_prefs();
        if prefs.fav_mode == "keep" {
            fav_cfg.last_switch = now.to_string();
            save_fav_slideshow(&fav_cfg);
            continue;
        }
        let pos = if prefs.fav_mode == "random" {
            // 随机：排除当前张，避免"随机"结果和上一张相同（多张时）。
            let cur = favorites
                .iter()
                .position(|h| h.meta.enddate == fav_cfg.last_enddate);
            if favorites.len() <= 1 {
                0
            } else {
                use std::time::{SystemTime, UNIX_EPOCH};
                let seed = SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .map(|d| d.subsec_nanos() as usize)
                    .unwrap_or(0)
                    ^ (now as usize);
                let mut p = seed % favorites.len();
                if Some(p) == cur {
                    p = (p + 1) % favorites.len();
                }
                p
            }
        } else {
            next_favorite_index(&favorites, &fav_cfg.last_enddate)
        };
        let target = favorites[pos].clone();
        // 无论成功失败都记录本次尝试，避免失败时每 5 秒反复重试、刷屏通知
        fav_cfg.last_switch = now.to_string();
        match bing::apply_favorite(&target) {
            Ok(msg) => {
                fav_cfg.last_enddate = target.meta.enddate.clone();
                save_fav_slideshow(&fav_cfg);
                eprintln!("[info] 收藏轮播已切换：{msg}");
            }
            Err(e) => {
                save_fav_slideshow(&fav_cfg);
                crate::platform::notify("收藏轮播失败", &e);
            }
        }
    });
}

/// 定时检查新壁纸
pub fn spawn_periodic(shared: Shared) {
    std::thread::spawn(move || {
        loop {
            let interval = shared
                .cfg
                .lock()
                .map(|c| c.check_interval.max(300))
                .unwrap_or(1800);
            // 分段睡眠：让 Ctrl+C / 退出能及时响应，避免长 sleep 拖住线程
            let mut waited = 0u64;
            while waited < interval {
                let step = interval.saturating_sub(waited).min(5);
                std::thread::sleep(std::time::Duration::from_secs(step));
                waited += step;
            }
            if shared.is_busy() {
                continue;
            }
            // 智能暂停同样作用于每日壁纸的定时切换。
            if crate::smart_pause::is_paused() {
                continue;
            }
            // 每日壁纸模式：开启=每天自动换成必应当天那张壁纸；
            // 关闭=保持用户已选的壁纸，不自动更换（收藏壁纸走收藏轮播线程）。
            let daily = crate::config::load_daily_mode();
            if !daily.enabled {
                continue;
            }
            let state: State = load_state();
            let today = chrono::Local::now().format("%Y%m%d").to_string();
            // 一天只换一次：今天已执行过就跳过，避免 30 分钟轮询里反复换。
            if daily.last_date == today {
                continue;
            }
            // 用户正在用收藏壁纸时不参与每日更换（收藏壁纸由收藏轮播负责）。
            if crate::config::is_favorite_mode_from(&state) {
                continue;
            }
            if !shared.begin_busy() {
                continue;
            }
            let _guard = shared.busy_guard();
            let cfg = shared.cfg.lock().map(|c| c.clone()).unwrap_or_default();
            match bing::apply(0, false, &cfg) {
                Ok(msg) => {
                    let mut d = crate::config::load_daily_mode();
                    d.last_date = today.clone();
                    d.enabled = true;
                    crate::config::save_daily_mode(&d);
                    crate::platform::notify("每日壁纸已更新", &msg);
                }
                Err(e) => crate::platform::notify("检查更新失败", &e),
            }
        }
    });
}
