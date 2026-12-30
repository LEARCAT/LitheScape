//! 配置与状态持久化

use serde::{de::DeserializeOwned, Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};

/// 从 JSON 文件载入配置：读失败/解析失败一律回退到默认值。
fn load_json<T: DeserializeOwned + Default>(path: &Path) -> T {
    fs::read_to_string(path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default()
}

///  pretty JSON 原子写盘；序列化或写盘失败静默忽略（配置丢失不影响主流程）。
fn save_json<T: Serialize + ?Sized>(path: &Path, value: &T) {
    if let Ok(s) = serde_json::to_string_pretty(value) {
        let _ = atomic_write(path, &s);
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct Config {
    pub market: String,
    pub resolution: String,
    pub check_interval: u64,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            market: "zh-CN".into(),
            resolution: "auto".into(),
            check_interval: 1800,
        }
    }
}

/// 视图壁纸记忆的默认值：-1 表示该视图尚未记录过。
fn default_pick() -> i32 { -1 }

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct State {
    pub current_index: i32,
    pub last_date: String,
    pub last_title: String,
    /// 启动前的系统壁纸轮播配置（JSON），供恢复用
    pub original_slideshow: String,
    /// 壁纸来源模式：daily=跟随每日壁纸，favorite=用户选定/收藏的壁纸
    pub wallpaper_mode: String,
    /// 壁纸是在哪个画廊视图设置的：all=全部壁纸，fav=我的收藏。
    /// 托盘左键据此打开对应视图；空串为老版本状态，按 wallpaper_mode 推断。
    pub wallpaper_view: String,
    /// 各画廊视图上次「设为壁纸」的 index，供点标签时恢复该模式壁纸。
    /// -1 表示该视图还没记录过（老版本升级上来时按 -1 处理）。
    #[serde(default = "default_pick")]
    pub daily_pick: i32,
    #[serde(default = "default_pick")]
    pub fav_pick: i32,
    /// 每一天的元信息，键为 idx (0..=7)
    pub meta: std::collections::HashMap<String, MetaInfo>,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default, PartialEq)]
#[serde(default)]
pub struct MetaInfo {
    pub enddate: String,
    pub title: String,
    pub copyright: String,
    pub copyrightlink: String,
}

/// 历史归档条目：Bing 接口只给最近 8 天，把每天拉到的壁纸存下来，
/// 用得越久历史越长。按 enddate 去重。
#[derive(Debug, Clone, Serialize, Deserialize, Default, PartialEq)]
#[serde(default)]
pub struct HistoryItem {
    pub meta: MetaInfo,
    pub image_url: String,
}

/// 归档最多保留天数，防止无限增长（一年足够）
const HISTORY_MAX: usize = 365;

pub fn config_path() -> PathBuf {
    crate::platform::config_dir().join("config.json")
}

pub fn state_path() -> PathBuf {
    crate::platform::state_dir().join("state.json")
}

pub fn save_dir() -> PathBuf {
    crate::platform::save_dir()
}

pub fn cache_dir() -> PathBuf {
    crate::platform::cache_dir()
}

/// 历史归档文件路径
pub fn history_path() -> PathBuf {
    crate::platform::state_dir().join("history.json")
}

/// 收藏文件路径：与历史归档分开，不受 365 天裁剪影响，长期保留。
pub fn favorites_path() -> PathBuf {
    crate::platform::state_dir().join("favorites.json")
}

/// 读取收藏列表，按日期倒序（最新在前）。
pub fn load_favorites() -> Vec<HistoryItem> {
    let mut items: Vec<HistoryItem> = load_json(&favorites_path());
    items.retain(|h| !h.meta.enddate.is_empty());
    items.sort_by(|a, b| b.meta.enddate.cmp(&a.meta.enddate));
    items
}

pub fn save_favorites(items: &[HistoryItem]) {
    save_json(&favorites_path(), items);
}

/// 指定日期是否已收藏
pub fn is_favorite(enddate: &str) -> bool {
    load_favorites().iter().any(|h| h.meta.enddate == enddate)
}

/// 当前是否处于「收藏 / 用户选定壁纸」模式。
/// 老版本 state 没有 wallpaper_mode 字段时，每次调用都按当前壁纸是否已收藏推断。
pub fn is_favorite_mode() -> bool {
    is_favorite_mode_from(&load_state())
}

/// 当前壁纸是在哪个画廊视图设置的，供托盘左键打开对应视图。
/// 复用已加载的 State，避免调用方重复反序列化 state.json。
/// 优先用设置时记录的 wallpaper_view；老状态没有该字段时回退到
/// wallpaper_mode（收藏 / 用户选定视为收藏视图，每日壁纸视为全部视图）。
pub(crate) fn current_wallpaper_view_is_fav_from(st: &State) -> bool {
    if !st.wallpaper_view.is_empty() {
        return st.wallpaper_view == "fav";
    }
    // 老状态没有设置来源字段。wallpaper_mode=favorite 同时涵盖「收藏里设的」
    // 和「全部里设的历史壁纸」，不能直接当收藏视图；用当前壁纸是否真在收藏夹
    // 里来区分。每日壁纸（daily）归全部视图。
    st.wallpaper_mode != "daily" && is_favorite_from(st)
}

/// 当前壁纸是否已收藏（无 IO 版本，复用已有 State）。
fn is_favorite_from(st: &State) -> bool {
    !st.last_date.is_empty() && is_favorite(&st.last_date)
}

/// is_favorite_mode 的无 IO 版本，供已有 State 复用（tray 轮播线程也用它避免重复读盘）。
pub(crate) fn is_favorite_mode_from(st: &State) -> bool {
    if !st.wallpaper_mode.is_empty() {
        return st.wallpaper_mode == "favorite";
    }
    is_favorite_from(st)
}

/// is_favorite_mode 的无 IO 版本，同时复用已加载的收藏列表，
/// 供轮播线程避免重复读 favorites.json。
pub(crate) fn is_favorite_mode_with(st: &State, favorites: &[HistoryItem]) -> bool {
    if !st.wallpaper_mode.is_empty() {
        return st.wallpaper_mode == "favorite";
    }
    !st.last_date.is_empty() && favorites.iter().any(|h| h.meta.enddate == st.last_date)
}

/// 桌面天气浮层配置（独立 JSON，避免动壁纸主配置）
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct WeatherConfig {
    /// 是否显示桌面时间天气浮层
    pub enabled: bool,
    /// 卡片规格：big / small
    pub size: String,
    /// 卡片位置：top-right / bottom-right（默认右上）
    pub position: String,
    /// 城市名（自动定位或手动选择后回填，用于天气查询与展示）
    pub city: String,
    /// 行政区/省份，用于天气查询
    pub admin: String,
    /// 纬度
    pub lat: f64,
    /// 经度
    pub lon: f64,
    /// 是否由 IP 自动定位得到（手动选择后置 false，不再被自动覆盖）
    pub auto_located: bool,
    /// 时间字体 key（默认/数码字体/...，空串按默认处理）
    pub time_font: String,
    /// 每款字体单独记忆的字号倍率（百分比 80~120），key 为字体 key
    #[serde(default)]
    pub time_font_scale: std::collections::HashMap<String, i32>,
    /// 每款字体单独记忆的垂直位置偏移（像素 -15~15），key 为字体 key
    #[serde(default)]
    pub time_font_offset: std::collections::HashMap<String, i32>,
    /// 是否在天气卡片显示日期/农历
    pub show_date: bool,
    /// 是否在天气卡片显示天气图标/温度/温度范围
    pub show_weather: bool,
    /// 是否在天气卡片显示气象灾害预警（默认开启）
    pub show_alerts: bool,
    /// 当前卡片风格 key：classic / minimal / almanac
    pub style: String,
    /// 天气图标来源（见 WEATHER_ICON_SOURCES）：builtin（轻格白描，默认）、
    /// tencent（腾讯在线图标），以及 6 套内置开源图标包（Meteocons 四风格、
    /// 和风天气·填充、Weather Icons）。全局字段，老配置缺此字段默认 builtin。
    #[serde(default)]
    pub icon_source: String,
    /// 每种卡片风格独立保存的 7 项配置（size/position/show_date/show_weather/
    /// time_font/scale/offset）。城市、定位、总开关全局共享，不放这里。
    #[serde(default)]
    pub styles: std::collections::HashMap<String, WeatherStyleCfg>,
}

/// 单套卡片风格独立保存的配置快照。
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct WeatherStyleCfg {
    pub size: String,
    pub position: String,
    pub show_date: bool,
    pub show_weather: bool,
    /// 该风格是否显示预警信息（默认开启）
    pub show_alerts: bool,
    pub time_font: String,
    #[serde(default)]
    pub time_font_scale: std::collections::HashMap<String, i32>,
    #[serde(default)]
    pub time_font_offset: std::collections::HashMap<String, i32>,
}

impl Default for WeatherStyleCfg {
    fn default() -> Self {
        Self {
            size: "big".into(),
            position: "top-right".into(),
            show_date: true,
            show_weather: true,
            show_alerts: true,
            time_font: String::new(),
            time_font_scale: std::collections::HashMap::new(),
            time_font_offset: std::collections::HashMap::new(),
        }
    }
}

/// 三种内置卡片风格及其显示名（Qt 下拉与 Rust 校验共用同一组 key）。
pub const WEATHER_STYLES: &[(&str, &str)] = &[
    ("classic", "浮光掠影"),
    ("minimal", "极致简约"),
    ("almanac", "岁序迁流"),
];

/// 天气图标来源及其显示名（Qt 下拉与 Rust 校验共用同一组 key）。
/// builtin 为内嵌白色线描图标（默认），tencent 为腾讯天气在线彩色图标（不内置）；
/// 其余 6 套为内置开源图标包（随 deb 安装到 /usr/share/lithescape/icons/weather/，
/// 署名见 /usr/share/doc/lithescape/weather-icon-credits.txt）。
pub const WEATHER_ICON_SOURCES: &[(&str, &str)] = &[
    ("builtin", "轻格白描"),
    ("tencent", "腾讯天气"),
    ("meteocons_fill", "Meteocons fill"),
    ("meteocons_flat", "Meteocons flat"),
    ("meteocons_line", "Meteocons line"),
    ("meteocons_mono", "Meteocons mono"),
    ("qweather_fill", "和风天气 · 填充"),
    ("weathericons", "Weather Icons"),
];

impl WeatherConfig {
    /// 把当前顶层 7 项存成一份风格快照。
    pub fn snapshot_style(&self) -> WeatherStyleCfg {
        WeatherStyleCfg {
            size: self.size.clone(),
            position: self.position.clone(),
            show_date: self.show_date,
            show_weather: self.show_weather,
            show_alerts: self.show_alerts,
            time_font: self.time_font.clone(),
            time_font_scale: self.time_font_scale.clone(),
            time_font_offset: self.time_font_offset.clone(),
        }
    }

    /// 把某套风格的配置应用到顶层生效字段（不存在则用默认）。
    /// 卡片大小、卡片位置都是独立设置：切换风格既不改变 size，也不改变 position
    /// （snapshot 仍保留旧字段兼容历史配置，但不再回写到顶层）。
    pub fn apply_style(&mut self, key: &str) {
        let s = self.styles.get(key).cloned().unwrap_or_default();
        self.show_date = s.show_date;
        self.show_weather = s.show_weather;
        self.show_alerts = s.show_alerts;
        self.time_font = s.time_font;
        self.time_font_scale = s.time_font_scale;
        self.time_font_offset = s.time_font_offset;
    }
}

impl Default for WeatherConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            size: "big".into(),
            position: "top-right".into(),
            city: String::new(),
            admin: String::new(),
            lat: 0.0,
            lon: 0.0,
            auto_located: true,
            time_font: String::new(),
            time_font_scale: std::collections::HashMap::new(),
            time_font_offset: std::collections::HashMap::new(),
            show_date: true,
            show_weather: true,
            show_alerts: true,
            style: "classic".into(),
            icon_source: "builtin".into(),
            styles: std::collections::HashMap::new(),
        }
    }
}

/// 每日壁纸模式：开启后每天自动换成必应当天那张；关闭则保持用户当前选的
/// 每日壁纸不自动换。若用户在「我的收藏」里设了壁纸，则改走收藏轮换逻辑，
/// 同时把本开关置为 false（由 set_wallpaper 视图=fav 时自动关闭）。
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct DailyMode {
    pub enabled: bool,
    /// 上次执行所在日期 YYYYMMDD，避免一天内重复触发
    pub last_date: String,
    /// 切到「我的收藏」前的每日开关状态，供切回每日标签时「恢复策略」用。
    /// 老配置缺此字段时默认 true（默认每日是开的）。
    pub snapshot_enabled: bool,
}

impl Default for DailyMode {
    fn default() -> Self {
        Self {
            enabled: true,
            last_date: String::new(),
            snapshot_enabled: true,
        }
    }
}

pub fn weather_path() -> PathBuf {
    crate::platform::state_dir().join("weather.json")
}

/// 把已下线的卡片风格回退到 classic。0.2.78 早期版本曾提供 glass 风格，
/// 老配置里残留时设置页显示经典、浮层却卡在已删除的背板风格，故读取时归一。
/// 0.3.1 起第三种风格的内部 key 由 glance 改为 almanac，旧配置与其独立快照
/// 一并迁移，避免已选风格和 7 项设置丢失。
pub fn normalize_weather_style(c: &mut WeatherConfig) {
    if c.style == "glance" {
        c.style = "almanac".into();
    }
    if let Some(snap) = c.styles.remove("glance") {
        c.styles.entry("almanac".into()).or_insert(snap);
    }
    if !WEATHER_STYLES.iter().any(|(k, _)| *k == c.style) {
        c.style = "classic".into();
    }
    if c.icon_source.is_empty()
        || !WEATHER_ICON_SOURCES.iter().any(|(k, _)| *k == c.icon_source)
    {
        c.icon_source = "builtin".into();
    }
}

pub fn load_weather() -> WeatherConfig {
    let mut c: WeatherConfig = load_json(&weather_path());
    normalize_weather_style(&mut c);
    c
}

pub fn save_weather(cfg: &WeatherConfig) {
    save_json(&weather_path(), cfg);
}

pub fn daily_mode_path() -> PathBuf {
    crate::platform::state_dir().join("daily-mode.json")
}

pub fn load_daily_mode() -> DailyMode {
    load_json(&daily_mode_path())
}

pub fn save_daily_mode(cfg: &DailyMode) {
    save_json(&daily_mode_path(), cfg);
}

/// 切到「我的收藏」前备份每日开关状态，供切回每日标签时恢复。
/// 只在开关仍开启时更新快照，避免收藏态下反复关闭把快照污染成 false。
pub fn backup_daily_enabled() {
    let mut c = load_daily_mode();
    if c.enabled {
        c.snapshot_enabled = true;
        save_daily_mode(&c);
    }
}

/// 首次初始化：仅在配置文件不存在时执行，绝不覆盖用户已有设置。
/// 默认开启每日壁纸；但若用户当前壁纸来自「我的收藏」，则关闭该开关，
/// 避免全新功能在升级后把用户正在用的收藏壁纸替换掉。
pub fn init_defaults_once() {
    if !daily_mode_path().exists() {
        let st = load_state();
        let mut d = DailyMode::default();
        if st.wallpaper_mode == "favorite" {
            d.enabled = false;
        }
        d.last_date = chrono::Local::now().format("%Y%m%d").to_string();
        save_daily_mode(&d);
    }
    if !weather_path().exists() {
        save_weather(&WeatherConfig::default());
    }
}

/// 收藏壁纸自动更换配置
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct FavSlideshow {
    pub enabled: bool,
    /// 间隔数量，配合 unit 使用
    pub interval: u64,
    /// 单位：sec / min / hour（day 仅为兼容旧配置保留）
    /// login / wake 表示只在程序启动时切换一次，不按计时器轮询。
    pub unit: String,
    /// 上次切换的 Unix 秒（字符串，容错且便于直接查看）
    pub last_switch: String,
    /// 上次切换到的壁纸 enddate，用于确定下一张
    pub last_enddate: String,
}

impl Default for FavSlideshow {
    fn default() -> Self {
        Self {
            enabled: false,
            interval: 30,
            unit: "min".into(),
            last_switch: String::new(),
            last_enddate: String::new(),
        }
    }
}

pub fn fav_slideshow_path() -> PathBuf {
    crate::platform::state_dir().join("fav-slideshow.json")
}

pub fn load_fav_slideshow() -> FavSlideshow {
    load_json(&fav_slideshow_path())
}

pub fn save_fav_slideshow(cfg: &FavSlideshow) {
    save_json(&fav_slideshow_path(), cfg);
}

/// login/wake 由启动或对应事件触发，不参与 5 秒一次的计时轮询。
pub fn fav_slideshow_timed(cfg: &FavSlideshow) -> bool {
    cfg.unit != "login" && cfg.unit != "wake"
}

/// 把「数值 + 单位」换算成秒。
/// sec 允许 30 秒；login/wake 不按计时器切换，返回极大值。
/// 其余限制在 1 分钟 ~ 365 天之间。
pub fn fav_slideshow_secs(cfg: &FavSlideshow) -> u64 {
    if !fav_slideshow_timed(cfg) {
        return u64::MAX;
    }
    let n = cfg.interval.max(1);
    let unit = match cfg.unit.as_str() {
        "sec" => 1,
        "hour" => 3600,
        "day" => 86400,
        _ => 60,
    };
    let min_secs = if cfg.unit == "sec" { 30 } else { 60 };
    n.saturating_mul(unit).clamp(min_secs, 365 * 86400)
}

/// 智能暂停：活动窗口最大化时暂停壁纸轮换，避免打断游戏/视频。
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct SmartPause {
    pub enabled: bool,
}

impl Default for SmartPause {
    fn default() -> Self {
        Self { enabled: false }
    }
}

pub fn smart_pause_path() -> PathBuf {
    crate::platform::state_dir().join("smart-pause.json")
}

pub fn load_smart_pause() -> SmartPause {
    load_json(&smart_pause_path())
}

pub fn save_smart_pause(cfg: &SmartPause) {
    save_json(&smart_pause_path(), cfg);
}

/// 锁屏壁纸同步开关（Linux deepin 专属）：开启后每次换桌面壁纸同步到锁屏壁纸。
/// 默认开启（跟随桌面壁纸），用户可在「壁纸设置」里关闭；老配置缺文件时按
/// Default 视为开启，升级后无需迁移。
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct LockSync {
    pub enabled: bool,
}

impl Default for LockSync {
    fn default() -> Self {
        Self { enabled: true }
    }
}

pub fn lock_sync_path() -> PathBuf {
    crate::platform::state_dir().join("lock-sync.json")
}

pub fn load_lock_sync() -> LockSync {
    load_json(&lock_sync_path())
}

pub fn save_lock_sync(cfg: &LockSync) {
    save_json(&lock_sync_path(), cfg);
}

/// Windows 开机启动开关（对齐轻格手写 AppSettings.AutoStart，默认开启）。
/// 独立于其它配置，用户可在功能设置里随时关闭；关闭后重启不会自动再打开。
#[cfg(windows)]
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct AutoStartCfg {
    pub enabled: bool,
}

#[cfg(windows)]
impl Default for AutoStartCfg {
    fn default() -> Self {
        Self { enabled: true }
    }
}

#[cfg(windows)]
pub fn auto_start_path() -> PathBuf {
    crate::platform::state_dir().join("auto-start.json")
}

#[cfg(windows)]
pub fn load_auto_start() -> AutoStartCfg {
    load_json(&auto_start_path())
}

#[cfg(windows)]
pub fn save_auto_start(cfg: &AutoStartCfg) {
    save_json(&auto_start_path(), cfg);
}

/// 界面偏好（0.2.81 设计稿新增项）：与业务配置分开存放，避免改动旧结构引发回归。
/// 全部字段带默认值，老用户升级后首次读取即为"跟随系统 / 全部开启"的稳妥状态。
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct Prefs {
    /// 壁纸仓库：daily=每日壁纸（每日自动换） / favorite=我的收藏（轮播设置生效）
    pub wallpaper_source: String,
    /// 收藏轮播方式：order=顺序 / random=随机 / keep=保持不变
    pub fav_mode: String,
    /// 主题颜色：system=跟随系统 / blue / teal / violet / amber / rose / slate
    pub theme_color: String,
    /// 界面模式：system / light / dark
    pub ui_mode: String,
    /// 城市定位开关：true=自动定位 / false=手动搜索
    pub city_auto: bool,
}

impl Default for Prefs {
    fn default() -> Self {
        Self {
            wallpaper_source: "daily".into(),
            fav_mode: "order".into(),
            theme_color: "system".into(),
            ui_mode: "system".into(),
            city_auto: true,
        }
    }
}

pub fn prefs_path() -> PathBuf {
    crate::platform::state_dir().join("prefs.json")
}

pub fn load_prefs() -> Prefs {
    load_json(&prefs_path())
}

pub fn save_prefs(cfg: &Prefs) {
    save_json(&prefs_path(), cfg);
}

/// 切换收藏状态，返回切换后是否已收藏
pub fn toggle_favorite(item: HistoryItem) -> bool {
    let mut all = load_favorites();
    if let Some(pos) = all.iter().position(|h| h.meta.enddate == item.meta.enddate) {
        all.remove(pos);
        save_favorites(&all);
        false
    } else {
        all.push(item);
        save_favorites(&all);
        true
    }
}

fn atomic_write(path: &Path, content: &str) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let tmp = path.with_extension("json.tmp");
    fs::write(&tmp, content)?;
    fs::rename(&tmp, path)
}

pub fn load_config() -> Config {
    load_json(&config_path())
}

pub fn load_state() -> State {
    load_json(&state_path())
}

pub fn save_state(state: &State) {
    save_json(&state_path(), state);
}

/// 读取历史归档
pub fn load_history() -> Vec<HistoryItem> {
    load_json(&history_path())
}

/// 保存历史归档
pub fn save_history(items: &[HistoryItem]) {
    save_json(&history_path(), items);
}

/// 把新拉取的壁纸合并进归档：按 enddate 去重，按日期倒序（最新在前），
/// 超过 HISTORY_MAX 的旧记录丢弃。内容真正变化才写盘——每小时的预览加载器也会
/// 调用它，旧实现无论有无新壁纸都重写 history.json，白白产生磁盘 IO 并让
/// gallery 侧的文件戳缓存误判失效。返回是否有变化。
pub fn merge_history(fresh: Vec<HistoryItem>) -> bool {
    let mut all = load_history();
    // HistoryItem 全由字符串字段组成，逐字段相等 ⇔ JSON 序列化结果相等。
    // 保留一份改动前的克隆做比较，避免为了判定变化把整表序列化两遍。
    let before = all.clone();
    // 用 enddate 作键：新数据覆盖同日期旧数据
    for item in fresh {
        if item.meta.enddate.is_empty() {
            continue;
        }
        if let Some(old) = all.iter_mut().find(|h| h.meta.enddate == item.meta.enddate) {
            *old = item;
        } else {
            all.push(item);
        }
    }
    // 日期倒序（enddate 是 YYYYMMDD，字符串比较即可）
    all.sort_by(|a, b| b.meta.enddate.cmp(&a.meta.enddate));
    if all.len() > HISTORY_MAX {
        all.truncate(HISTORY_MAX);
    }
    let changed = before != all;
    if changed {
        save_history(&all);
    }
    changed
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample(enddate: &str) -> HistoryItem {
        HistoryItem {
            meta: MetaInfo {
                enddate: enddate.into(),
                title: "晴天".into(),
                copyright: "© test".into(),
                ..Default::default()
            },
            image_url: "https://www.bing.com/th?id=OHR.Sunny_ZH-CN1_UHD.jpg".into(),
        }
    }

    #[test]
    fn favorites_toggle_and_persist() {
        // 用临时 HOME / LOCALAPPDATA / APPDATA 隔离，避免污染用户真实收藏
        // （Windows 下 platform::state_dir 读 LOCALAPPDATA，只设 HOME 无效）。
        let tmp = std::env::temp_dir().join(format!("lithescape-fav-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        let _ = fs::create_dir_all(&tmp);
        let orig: Vec<(&str, Option<std::ffi::OsString>)> = ["HOME", "LOCALAPPDATA", "APPDATA"]
            .iter()
            .map(|k| (*k, std::env::var_os(k)))
            .collect();
        std::env::set_var("HOME", &tmp);
        std::env::set_var("LOCALAPPDATA", &tmp);
        std::env::set_var("APPDATA", &tmp);

        assert!(load_favorites().is_empty());
        assert!(!is_favorite("20261127"));

        // 收藏 → 落盘 → 再读仍存在
        assert!(toggle_favorite(sample("20261127")));
        assert!(is_favorite("20261127"));
        assert_eq!(load_favorites().len(), 1);

        // 同一天重复收藏不会增加条目
        assert!(!toggle_favorite(sample("20261127")));
        assert_eq!(load_favorites().len(), 0);

        // 不同日期独立存放，按日期倒序
        assert!(toggle_favorite(sample("20261126")));
        assert!(toggle_favorite(sample("20261127")));
        let all = load_favorites();
        assert_eq!(all.len(), 2);
        assert_eq!(all[0].meta.enddate, "20261127");

        let _ = fs::remove_dir_all(&tmp);
        for (k, v) in orig {
            match v {
                Some(x) => std::env::set_var(k, x),
                None => std::env::remove_var(k),
            }
        }
    }

    #[test]
    fn fav_slideshow_unit_conversion() {
        let cfg = FavSlideshow::default();
        assert_eq!(fav_slideshow_secs(&cfg), 30 * 60);

        let hour = FavSlideshow {
            interval: 2,
            unit: "hour".into(),
            ..Default::default()
        };
        assert_eq!(fav_slideshow_secs(&hour), 2 * 3600);

        let sec = FavSlideshow {
            interval: 30,
            unit: "sec".into(),
            ..Default::default()
        };
        assert_eq!(fav_slideshow_secs(&sec), 30);

        let day = FavSlideshow {
            interval: 1,
            unit: "day".into(),
            ..Default::default()
        };
        assert_eq!(fav_slideshow_secs(&day), 86400);

        // 登录/唤醒：不按计时器轮询，只在程序启动时切换一次
        let login = FavSlideshow {
            unit: "login".into(),
            ..Default::default()
        };
        assert_eq!(fav_slideshow_secs(&login), u64::MAX);
        assert!(!fav_slideshow_timed(&login));
        let wake = FavSlideshow {
            unit: "wake".into(),
            ..Default::default()
        };
        assert_eq!(fav_slideshow_secs(&wake), u64::MAX);
        assert!(!fav_slideshow_timed(&wake));
        assert!(fav_slideshow_timed(&FavSlideshow::default()));

        // 未知单位按分钟处理；0 与超大值被夹到合法范围
        let weird = FavSlideshow {
            interval: 0,
            unit: "???".into(),
            ..Default::default()
        };
        assert_eq!(fav_slideshow_secs(&weird), 60);
        let huge = FavSlideshow {
            interval: 9999,
            unit: "day".into(),
            ..Default::default()
        };
        assert_eq!(fav_slideshow_secs(&huge), 365 * 86400);
    }

    #[test]
    fn weather_styles_keep_seven_fields_isolated() {
        let mut c = WeatherConfig::default();
        c.city = "北京".into();
        c.lat = 39.9;
        c.lon = 116.4;
        // classic 上改两项并存快照
        c.size = "small".into();
        c.show_date = false;
        c.styles.insert(c.style.clone(), c.snapshot_style());
        // 切到 minimal：恢复该风格的日期/字体，但卡片大小与位置都保持原值
        // （样式、大小、位置是三个独立设置，切换风格不得联动改 size/position）。
        let old = c.style.clone();
        c.styles.insert(old, c.snapshot_style());
        c.style = "minimal".into();
        c.apply_style("minimal");
        assert_eq!(c.size, "small");
        assert!(c.show_date);
        assert_eq!(c.position, "top-right");
        // 城市/定位全局字段不受影响
        assert_eq!(c.city, "北京");
        assert_eq!(c.lat, 39.9);
        // minimal 上改位置与字体并存快照
        c.position = "bottom-right".into();
        c.time_font = "orbitron".into();
        c.styles.insert(c.style.clone(), c.snapshot_style());
        // 切回 classic：恢复日期关/默认字体，size/position 仍是各自独立设置的值
        c.style = "classic".into();
        c.apply_style("classic");
        assert_eq!(c.size, "small");
        assert!(!c.show_date);
        assert_eq!(c.position, "bottom-right");
        assert!(c.time_font.is_empty() || c.time_font == "default");
        // 再切 minimal：位置保持用户独立设置的值，字体按风格恢复
        c.style = "minimal".into();
        c.apply_style("minimal");
        assert_eq!(c.position, "bottom-right");
        assert_eq!(c.time_font, "orbitron");
        assert_eq!(c.city, "北京");
    }

    #[test]
    fn removed_styles_are_not_in_catalog() {
        for removed in ["glass", "temp"] {
            assert!(WEATHER_STYLES.iter().all(|(k, _)| *k != removed));
        }
        assert_eq!(WEATHER_STYLES.len(), 3);
    }

    #[test]
    fn legacy_removed_styles_fall_back_to_classic() {
        let mut c = WeatherConfig::default();
        for removed in ["glass", "temp"] {
            c.style = removed.into();
            normalize_weather_style(&mut c);
            assert_eq!(c.style, "classic");
        }
        // 有效风格不受影响
        for keep in ["classic", "minimal", "almanac"] {
            c.style = keep.into();
            normalize_weather_style(&mut c);
            assert_eq!(c.style, keep);
        }
    }

    #[test]
    fn legacy_glance_key_migrates_to_almanac_with_snapshot() {
        let mut c = WeatherConfig::default();
        c.style = "glance".into();
        let mut snap = WeatherStyleCfg::default();
        snap.size = "small".into();
        snap.time_font = "Noto Serif CJK SC".into();
        c.styles.insert("glance".into(), snap);
        normalize_weather_style(&mut c);
        assert_eq!(c.style, "almanac");
        assert!(!c.styles.contains_key("glance"));
        let migrated = c.styles.get("almanac").expect("旧快照须迁到 almanac");
        assert_eq!(migrated.size, "small");
        assert_eq!(migrated.time_font, "Noto Serif CJK SC");
        // 若 almanac 已有快照，不覆盖
        c.style = "glance".into();
        let mut newer = WeatherStyleCfg::default();
        newer.size = "big".into();
        c.styles.insert("glance".into(), WeatherStyleCfg::default());
        c.styles.insert("almanac".into(), newer);
        normalize_weather_style(&mut c);
        assert_eq!(c.styles.get("almanac").unwrap().size, "big");
        assert!(!c.styles.contains_key("glance"));
    }
}
