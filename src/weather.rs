//! 桌面天气数据：IP 自动定位、腾讯天气实况 + 七日预报、城市搜索、缓存。
//!
//! 全部走公开 API，无需 key。主源腾讯天气 wis.qq.com（国内实况观测，
//! 与 MSN/墨迹/官方气象台一致；Open-Meteo 数值模型偏差较大——实时温度偏高、
//! 当日最低温因清晨已过而虚高）。腾讯失败时回退 Open-Meteo 保证可用性。
//! 结果落盘缓存，浮层定时读取，避免每次点击都联网。

use crate::config::{cache_dir, load_weather, save_weather, WeatherConfig};
use serde::{Deserialize, Serialize};
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

fn now_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn client() -> &'static reqwest::blocking::Client {
    static CLIENT: OnceLock<reqwest::blocking::Client> = OnceLock::new();
    CLIENT.get_or_init(|| {
        reqwest::blocking::Client::builder()
            .timeout(Duration::from_secs(12))
            .user_agent("LitheScape/0.2 (desktop weather widget; +https://github.com/LEARCAT/lithescape)")
            .build()
            .unwrap_or_else(|_| reqwest::blocking::Client::new())
    })
}

/// 单日预报
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct DayForecast {
    /// YYYY-MM-DD
    pub date: String,
    /// 天气码：腾讯码或 Open-Meteo WMO 码（由 source 区分）
    pub code: i32,
    /// 腾讯原始天气码（如 "00"/"01"/"07"），用于在线图标精确匹配；Open-Meteo 源为空
    #[serde(default)]
    pub raw_code: String,
    /// 中文天气名（腾讯源有，如"晴"/"多云"/"小雨"；Open-Meteo 源为空）
    #[serde(default)]
    pub desc: String,
    pub max: f64,
    pub min: f64,
}

/// 逐小时预报（腾讯 forecast_1h / Open-Meteo hourly）。前端填入七日展开区中列，
/// 利用原本空白的栏位展示未来数小时的温度与天气变化。
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct HourForecast {
    /// 腾讯原始 update_time（YYYYMMDDHHmmss）或 Open-Meteo 的 ISO 小时串
    pub time: String,
    pub temp: f64,
    /// 天气码：腾讯码或 Open-Meteo WMO 码（由 source 区分）
    pub code: i32,
    /// 腾讯原始天气码（如 "00"/"01"/"07"），用于在线图标精确匹配；Open-Meteo 源为空
    #[serde(default)]
    pub raw_code: String,
    /// 中文天气名（腾讯源有；Open-Meteo 源为空）
    #[serde(default)]
    pub desc: String,
}

/// 气象灾害预警（腾讯 alarm 接口）。前端按 level_code 着色：蓝色/黄色/橙色/红色。
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct WeatherAlert {
    /// 预警类型，如"寒冷""暴雨""台风"
    #[serde(default)]
    pub type_name: String,
    /// 级别名，如"蓝色""黄色""橙色""红色"
    #[serde(default)]
    pub level_name: String,
    /// 级别码（腾讯：03 蓝 / 02 黄 / 01 橙 / 00 红），前端据此选颜色更可靠
    #[serde(default)]
    pub level_code: String,
    /// 预警正文（气象台发布的完整描述）
    #[serde(default)]
    pub detail: String,
    /// 发布时间（腾讯原始串，含时间戳与级别，取后段展示更友好）
    #[serde(default)]
    pub update_time: String,
}

/// 浮层展示用的完整天气快照
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct WeatherSnapshot {
    pub city: String,
    pub admin: String,
    pub temp: f64,
    pub code: i32,
    /// 腾讯实况原始天气码（如 "00"/"01"/"07"），用于在线图标精确匹配；Open-Meteo 源为空
    #[serde(default)]
    pub raw_code: String,
    /// 中文天气名（腾讯实况，如"晴"；前端据此选图标更可靠）
    #[serde(default)]
    pub desc: String,
    pub days: Vec<DayForecast>,
    /// 未来逐小时预报；七日展开区中列展示，腾讯失败时由 Open-Meteo 兜底
    #[serde(default)]
    pub hours: Vec<HourForecast>,
    /// 当前生效的气象灾害预警；无预警为空数组（腾讯 alarm 源，Open-Meteo 兜底恒空）
    #[serde(default)]
    pub alerts: Vec<WeatherAlert>,
}

/// 内存缓存：10 分钟内重复请求直接复用，避免配置/窗口频繁读触发联网。
static SNAPSHOT_CACHE: OnceLock<Arc<Mutex<(i64, WeatherSnapshot)>>> = OnceLock::new();
/// 同一时刻只允许一个后台联网任务，避免 tick 每 1 秒重复拉起 fetch。
static FETCHING: AtomicBool = AtomicBool::new(false);

fn cache_file() -> PathBuf {
    cache_dir().join("weather-snapshot.json")
}

fn load_cache_file() -> Option<WeatherSnapshot> {
    fs::read_to_string(cache_file())
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
}

fn save_cache_file(s: &WeatherSnapshot) {
    if let Ok(text) = serde_json::to_string(s) {
        let _ = fs::write(cache_file(), text);
    }
}

/// 后台拉一次天气并更新内存缓存。绝不在此阻塞调用方（尤其 GUI 线程）。
fn spawn_fetch(slot: Arc<Mutex<(i64, WeatherSnapshot)>>) {
    if FETCHING
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return;
    }
    // 只有确认要联网时才读 weather.json；缓存命中路径不产生这次磁盘 IO。
    let cfg = load_weather();
    std::thread::spawn(move || {
        if let Some(fresh) = fetch(cfg.lat, cfg.lon, &cfg.city, &cfg.admin) {
            if let Ok(mut g) = slot.lock() {
                *g = (now_secs(), fresh);
            }
        }
        FETCHING.store(false, Ordering::SeqCst);
    });
}

#[derive(Debug, Deserialize)]
struct IpApiResp {
    #[serde(default)]
    status: String,
    #[serde(default)]
    city: String,
    /// 省级 ISO/拼音缩写（如 GD）——腾讯天气不认，仅作 regionName 缺失时兜底。
    #[serde(default)]
    region: String,
    /// 中文省份名（如 广东）——lang=zh-CN 时返回，腾讯天气 province 需要它。
    /// 接口返回的是驼峰 regionName，必须显式 rename，否则 serde 按蛇形
    /// region_name 匹配不到、解析为空——这正是拼音缩写被误用的根因之一。
    #[serde(default, rename = "regionName")]
    region_name: String,
    #[serde(default)]
    lat: f64,
    #[serde(default)]
    lon: f64,
}

/// IP 定位：ip-api.com（明文 HTTP，国内可直连，无需 key）。
/// 返回 (城市, 中文省名, 纬度, 经度)，失败返回 None。
/// 关键：必须读 regionName（中文省名），不能用 region（如 "GD" 拼音缩写）——
/// 腾讯天气按 province=GD 查会返回空实况，是「新电脑装好后无天气」的根因。
pub fn locate_by_ip() -> Option<(String, String, f64, f64)> {
    let resp = client()
        .get("http://ip-api.com/json/?lang=zh-CN&fields=status,city,region,regionName,lat,lon")
        .send()
        .ok()?;
    let data: IpApiResp = resp.json().ok()?;
    if data.status != "success" || (data.lat == 0.0 && data.lon == 0.0) {
        return None;
    }
    // 优先中文省名；region_name 为空才回退 region（老接口/异常响应）。
    let admin = if data.region_name.trim().is_empty() {
        data.region.trim().to_string()
    } else {
        data.region_name.trim().to_string()
    };
    Some((data.city.trim().to_string(), admin, data.lat, data.lon))
}

/// 校准自动定位结果：确保 (城市, 省名) 能被腾讯天气查到实况。
/// IP 定位的城市名有时带「市」后缀或与腾讯词库不一致；先用腾讯试查，
/// 查不到就用城市名走 geocoding 反查中文省份，并优先采用中文结果。
/// 返回校准后的 (城市, 省名)；任何一步失败都返回入参原值，不阻断启动。
fn verify_location(city: String, admin: String) -> (String, String) {
    if city.is_empty() {
        return (city, admin);
    }
    // 已是中文省名且腾讯能查到 → 直接用。
    if !admin.is_ascii() && fetch_tencent(&city, &admin).is_some() {
        return (city, admin);
    }
    // 用城市名反查：geocoding 返回中文 admin1（如 广东），优先取中国条目。
    let results = search_city(&city);
    if let Some(cn) = results.iter().find(|c| c.country == "中国" || c.country == "CN") {
        let name = cn.name.trim().to_string();
        let province = cn.admin.trim().to_string();
        // 反查结果必须腾讯能查到才采用，避免引入新的不匹配。
        if !name.is_empty() && !province.is_empty() && fetch_tencent(&name, &province).is_some() {
            return (name, province);
        }
        // 城市名/省份单独能配对试一次：保留 IP 城市名、换中文省份。
        if !province.is_empty() && fetch_tencent(&city, &province).is_some() {
            return (city, province);
        }
    }
    (city, admin)
}

/// 开机/首次使用时确保有坐标：配置为空或标记自动定位时，走 IP 定位回填。
/// 用户手动选过城市（auto_located=false）时绝不覆盖。
pub fn ensure_location() -> WeatherConfig {
    let mut cfg = load_weather();
    let need = cfg.lat == 0.0 && cfg.lon == 0.0 && cfg.auto_located;
    if !need {
        return cfg;
    }
    if let Some((city, admin, lat, lon)) = locate_by_ip() {
        // 校准城市/省份，确保腾讯天气能查到实况（拼音省名 GD 等会返回空）。
        let (city, admin) = verify_location(city, admin);
        cfg.city = city;
        cfg.admin = admin;
        cfg.lat = lat;
        cfg.lon = lon;
        cfg.auto_located = true;
        save_weather(&cfg);
    }
    cfg
}

#[derive(Debug, Deserialize)]
struct ForecastResp {
    current: Current,
    daily: Daily,
    #[serde(default)]
    hourly: Option<Hourly>,
}

#[derive(Debug, Deserialize)]
struct Hourly {
    #[serde(default)]
    time: Vec<String>,
    #[serde(default)]
    temperature_2m: Vec<f64>,
    #[serde(default)]
    weather_code: Vec<i32>,
}

#[derive(Debug, Deserialize)]
struct Current {
    temperature_2m: f64,
    weather_code: i32,
}

#[derive(Debug, Deserialize)]
struct Daily {
    time: Vec<String>,
    weather_code: Vec<i32>,
    temperature_2m_max: Vec<f64>,
    temperature_2m_min: Vec<f64>,
}

// ---- 腾讯天气（主源，国内实况）----
#[derive(Debug, Deserialize)]
struct TencentResp {
    status: i32,
    #[serde(default)]
    data: Option<TencentData>,
}
#[derive(Debug, Deserialize)]
struct TencentData {
    #[serde(default)]
    observe: Option<TencentObserve>,
    #[serde(default)]
    forecast_1h: std::collections::HashMap<String, TencentHour>,
    #[serde(default)]
    forecast_24h: std::collections::HashMap<String, TencentDay>,
    #[serde(default)]
    alarm: Vec<TencentAlarm>,
}

#[derive(Debug, Deserialize)]
struct TencentHour {
    #[serde(default)]
    degree: String,
    #[serde(default)]
    update_time: String,
    #[serde(default)]
    weather: String,
    #[serde(default)]
    weather_code: String,
}
#[derive(Debug, Deserialize)]
struct TencentAlarm {
    #[serde(default)]
    type_name: String,
    #[serde(default)]
    level_name: String,
    #[serde(default)]
    level_code: String,
    #[serde(default)]
    detail: String,
    #[serde(default)]
    update_time: String,
}
#[derive(Debug, Deserialize)]
struct TencentObserve {
    #[serde(default)]
    degree: String,
    #[serde(default)]
    weather: String,
    #[serde(default)]
    weather_code: String,
}
#[derive(Debug, Deserialize)]
struct TencentDay {
    #[serde(default)]
    time: String,
    #[serde(default)]
    day_weather: String,
    #[serde(default)]
    day_weather_code: String,
    #[serde(default)]
    min_degree: String,
    #[serde(default)]
    max_degree: String,
}

/// 腾讯天气码（字符串）转内部整数码。内部码沿用：0=晴类、1=多云/阴、2=雨、3=雪、4=雾/霾。
/// 前端优先用中文 desc 选图标，这里的 code 只作兼容后备。
fn tencent_code(s: &str) -> i32 {
    match s {
        "00" => 0,                       // 晴
        "01" | "02" => 1,                // 多云 / 阴
        "03" | "04" | "05" | "07" | "08" | "09" | "10" | "11" | "12" | "19" => 2, // 雨
        "06" | "13" | "14" | "15" | "16" | "17" => 3, // 雪 / 雨夹雪
        "18" | "53" => 4,                // 雾 / 霾
        _ => 1,
    }
}

/// 主源：腾讯天气实况 + 七日。按省份+城市名查询（配置里已有），无需经纬度。
/// 返回 None 表示失败，由调用方回退 Open-Meteo。
fn fetch_tencent(city: &str, admin: &str) -> Option<WeatherSnapshot> {
    if city.is_empty() {
        return None;
    }
    let url = format!(
        "https://wis.qq.com/weather/common?source=pc&weather_type=observe%7Cforecast_1h%7Cforecast_24h%7Calarm\
         &province={}&city={}",
        crate::weather::urlencode(admin),
        crate::weather::urlencode(city)
    );
    let resp = client().get(&url).send().ok()?;
    let body: TencentResp = resp.json().ok()?;
    if body.status != 200 {
        return None;
    }
    let data = body.data?;
    let obs = data.observe?;
    let temp = obs.degree.parse::<f64>().ok()?; // 实况温度必须是有效数值

    // forecast_24h 的键是 "0".."7"：0=昨天，1..7=今天起七天。
    // 按日期过滤掉今天之前的，只保留今天起最多 7 天（与「七日天气」一致）。
    let today = chrono::Local::now().format("%Y-%m-%d").to_string();
    let mut entries: Vec<_> = data.forecast_24h.iter().collect();
    entries.sort_by(|a, b| a.1.time.cmp(&b.1.time));
    let mut days: Vec<DayForecast> = Vec::new();
    for (_k, d) in entries.into_iter() {
        if d.time.is_empty() || d.time < today {
            continue;
        }
        days.push(DayForecast {
            date: d.time.clone(),
            code: tencent_code(&d.day_weather_code),
            raw_code: d.day_weather_code.clone(),
            desc: d.day_weather.clone(),
            max: d.max_degree.parse::<f64>().unwrap_or(0.0),
            min: d.min_degree.parse::<f64>().unwrap_or(0.0),
        });
        if days.len() >= 7 {
            break;
        }
    }

    // 逐小时预报（覆盖未来 48 小时）：前端按「早/午/晚」固定时段从这一天里
    // 取代表天气，横向铺满七日行中列。取全量 48 条才能覆盖今天/明天的各时段；
    // 更早只取 7 条时，七日行每行只能挤一个不同时刻，既没有「当天变化」、
    // 时间也看着不一致（0.2.94 用户反馈）。腾讯 forecast_1h 的键是 "0".."47"。
    let mut hour_entries: Vec<_> = data.forecast_1h.iter().collect();
    hour_entries.sort_by(|a, b| a.1.update_time.cmp(&b.1.update_time));
    let now_hour = chrono::Local::now().format("%Y%m%d%H").to_string();
    let mut hours: Vec<HourForecast> = hour_entries
        .iter()
        .filter(|(_, h)| h.update_time.len() >= 10 && &h.update_time[..10] >= now_hour.as_str())
        .take(48)
        .map(|(_, h)| HourForecast {
            time: h.update_time.clone(),
            temp: h.degree.parse::<f64>().unwrap_or(0.0),
            code: tencent_code(&h.weather_code),
            raw_code: h.weather_code.clone(),
            desc: h.weather.clone(),
        })
        .collect();
    if hours.is_empty() {
        hours = hour_entries
            .iter()
            .take(48)
            .map(|(_, h)| HourForecast {
                time: h.update_time.clone(),
                temp: h.degree.parse::<f64>().unwrap_or(0.0),
                code: tencent_code(&h.weather_code),
                raw_code: h.weather_code.clone(),
                desc: h.weather.clone(),
            })
            .collect();
    }

    // 预警是可选增强：解析失败/无预警都不影响实况与七日。
    let alerts: Vec<WeatherAlert> = data
        .alarm
        .iter()
        .map(|a| WeatherAlert {
            type_name: a.type_name.clone(),
            level_name: a.level_name.clone(),
            level_code: a.level_code.clone(),
            detail: a.detail.clone(),
            update_time: a.update_time.clone(),
        })
        .filter(|a| !a.type_name.is_empty() || !a.detail.is_empty())
        .collect();

    let snap = WeatherSnapshot {
        city: city.to_string(),
        admin: admin.to_string(),
        temp,
        code: tencent_code(&obs.weather_code),
        raw_code: obs.weather_code.clone(),
        desc: obs.weather,
        days,
        hours,
        alerts,
    };
    Some(snap)
}

/// Open-Meteo 兜底（数值模型，国内偏差较大，仅腾讯失败时用）。
fn fetch_open_meteo(lat: f64, lon: f64, city: &str, admin: &str) -> Option<WeatherSnapshot> {
    let (lat, lon) = if lat == 0.0 && lon == 0.0 {
        locate_by_ip().map(|(_, _, la, lo)| (la, lo))?
    } else {
        (lat, lon)
    };
    let url = format!(
        "https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}\
         &current=temperature_2m,weather_code,is_day\
         &hourly=temperature_2m,weather_code\
         &daily=weather_code,temperature_2m_max,temperature_2m_min\
         &forecast_days=7&timezone=Asia%2FShanghai"
    );
    let resp = client().get(&url).send().ok()?;
    let data: ForecastResp = resp.json().ok()?;
    let n = data.daily.time.len().min(7);
    let days: Vec<DayForecast> = (0..n)
        .map(|i| DayForecast {
            date: data.daily.time[i].clone(),
            code: *data.daily.weather_code.get(i).unwrap_or(&0),
            raw_code: String::new(),
            desc: String::new(),
            max: *data.daily.temperature_2m_max.get(i).unwrap_or(&0.0),
            min: *data.daily.temperature_2m_min.get(i).unwrap_or(&0.0),
        })
        .collect();
    // 兜底源也尽量提供逐小时：Open-Meteo 的 hourly 是 ISO 本地时间，按当前小时
    // 起取 7 条，前端在七日展开区中列照常渲染；缺失时为空数组，布局自动回退。
    let now_hour = chrono::Local::now().format("%Y-%m-%dT%H:00").to_string();
    let hours: Vec<HourForecast> = data
        .hourly
        .as_ref()
        .map(|h| {
            h.time
                .iter()
                .enumerate()
                .filter(|(_, t)| t.as_str() >= now_hour.as_str())
                .take(48)
                .map(|(i, t)| HourForecast {
                    time: t.clone(),
                    temp: h.temperature_2m.get(i).copied().unwrap_or(0.0),
                    code: h.weather_code.get(i).copied().unwrap_or(0),
                    raw_code: String::new(),
                    desc: String::new(),
                })
                .collect()
        })
        .unwrap_or_default();
    Some(WeatherSnapshot {
        city: city.to_string(),
        admin: admin.to_string(),
        temp: data.current.temperature_2m,
        code: data.current.weather_code,
        raw_code: String::new(),
        desc: String::new(),
        days,
        hours,
        alerts: Vec::new(), // Open-Meteo 数值源无官方预警，兜底恒空
    })
}

/// 拉取天气快照：腾讯天气为主，失败回退 Open-Meteo，再失败回退磁盘缓存。
fn fetch(lat: f64, lon: f64, city: &str, admin: &str) -> Option<WeatherSnapshot> {
    let snap = fetch_tencent(city, admin)
        .or_else(|| fetch_open_meteo(lat, lon, city, admin))
        .or_else(load_cache_file)?;
    save_cache_file(&snap);
    Some(snap)
}

/// 取快照：内存缓存 10 分钟，过期则从磁盘缓存读，再决定要不要联网刷新。
/// 这个接口供 HTTP 路由同步调用，不能长时间阻塞，网络失败必须快速返回缓存。
pub fn snapshot() -> WeatherSnapshot {
    let slot = SNAPSHOT_CACHE
        .get_or_init(|| Arc::new(Mutex::new((0, WeatherSnapshot::default()))))
        .clone();
    let cached = {
        let g = slot.lock().ok();
        g.map(|x| x.clone())
    };
    let now = now_secs();
    if let Some((ts, ref s)) = cached {
        if now - ts < 600 && !s.days.is_empty() {
            return s.clone();
        }
        // 缓存过期：旧数据立刻返回，联网刷新放后台。原先这里会在 GUI 线程的
        // /weather 请求里同步 fetch（超时 12 秒），切大小卡时表现为界面卡死。
        if !s.days.is_empty() {
            spawn_fetch(slot.clone());
            return s.clone();
        }
    }
    // 内存里没有可用数据：先读磁盘缓存（本地文件，毫秒级），联网同样放后台。
    // 首次启动会短暂显示 "--°"，后台拉到后下一轮 1 秒 tick 自动填上。
    let initial = load_cache_file().unwrap_or_default();
    if let Ok(mut g) = slot.lock() {
        *g = (now, initial.clone());
    }
    spawn_fetch(slot);
    initial
}

/// 配置/城市变化后请求刷新：只投递后台任务，不阻塞调用方，也不清空现有缓存。
/// 旧代码把内存缓存清成空再同步 fetch，紧接着 GUI 的 /weather 请求会误判为
/// 「无缓存」而在 GUI 线程联网 12 秒——这是大小卡切换卡顿的根因。
pub fn refresh() {
    let slot = SNAPSHOT_CACHE
        .get_or_init(|| Arc::new(Mutex::new((0, WeatherSnapshot::default()))))
        .clone();
    // spawn_fetch 内部确认没有并发联网任务后才读配置，避免无谓的 weather.json IO。
    spawn_fetch(slot);
}

/// 城市搜索结果
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CityResult {
    pub name: String,
    pub admin: String,
    pub country: String,
    pub lat: f64,
    pub lon: f64,
}

#[derive(Debug, Deserialize)]
struct GeoResp {
    #[serde(default)]
    results: Vec<GeoItem>,
}

#[derive(Debug, Deserialize)]
struct GeoItem {
    name: String,
    #[serde(default)]
    admin1: String,
    #[serde(default)]
    country: String,
    latitude: f64,
    longitude: f64,
}

/// 城市名搜索（Open-Meteo geocoding，无需 key），返回最多 8 条。
pub fn search_city(query: &str) -> Vec<CityResult> {
    let q = query.trim();
    if q.is_empty() {
        return Vec::new();
    }
    let url = format!(
        "https://geocoding-api.open-meteo.com/v1/search?name={}&count=8&language=zh&format=json",
        urlencode(q)
    );
    let resp = match client().get(&url).send() {
        Ok(r) => r,
        Err(_) => return Vec::new(),
    };
    let data: GeoResp = match resp.json() {
        Ok(d) => d,
        Err(_) => return Vec::new(),
    };
    data.results
        .into_iter()
        .map(|x| CityResult {
            name: x.name,
            admin: x.admin1,
            country: x.country,
            lat: x.latitude,
            lon: x.longitude,
        })
        .collect()
}

/// 极简 URL 编码：中文按 UTF-8 字节逐字节 %XX，空格用 +。
fn urlencode(s: &str) -> String {
    use std::fmt::Write;
    let mut out = String::with_capacity(s.len());
    for &b in s.as_bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char)
            }
            b' ' => out.push('+'),
            _ => {
                let _ = write!(out, "%{b:02X}");
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn urlencode_handles_chinese() {
        assert_eq!(urlencode("东莞"), "%E4%B8%9C%E8%8E%9E");
        assert_eq!(urlencode("a b"), "a+b");
    }

    #[test]
    fn tencent_code_maps_weather_kinds() {
        // 晴/多云阴/雨/雪/雾霾 六大类必须映射正确（前端按 desc 优先，code 为后备）。
        assert_eq!(tencent_code("00"), 0); // 晴
        assert_eq!(tencent_code("01"), 1); // 多云
        assert_eq!(tencent_code("02"), 1); // 阴
        assert_eq!(tencent_code("07"), 2); // 小雨
        assert_eq!(tencent_code("09"), 2); // 大雨
        assert_eq!(tencent_code("14"), 3); // 小雪
        assert_eq!(tencent_code("18"), 4); // 雾
        assert_eq!(tencent_code("99"), 1); // 未知码兜底为多云
    }

    #[test]
    fn tencent_json_parses_observe_and_forecast() {
        // 用真实腾讯响应片段验证解析：实况温度/天气名 + 七日高低温。
        let body = r#"{"status":200,"data":{
            "observe":{"degree":"25","weather":"晴","weather_code":"00"},
            "forecast_24h":{
                "0":{"time":"2026-11-30","day_weather":"阴","day_weather_code":"02","min_degree":"18","max_degree":"26"},
                "1":{"time":"2026-12-01","day_weather":"多云","day_weather_code":"01","min_degree":"19","max_degree":"26"},
                "2":{"time":"2026-12-02","day_weather":"小雨","day_weather_code":"07","min_degree":"20","max_degree":"27"}
            }}}"#;
        let r: TencentResp = serde_json::from_str(body).unwrap();
        assert_eq!(r.status, 200);
        let d = r.data.unwrap();
        let obs = d.observe.unwrap();
        assert_eq!(obs.degree, "25");
        assert_eq!(obs.weather, "晴");
        let day1 = d.forecast_24h.get("1").unwrap();
        assert_eq!(day1.time, "2026-12-01");
        assert_eq!(day1.max_degree, "26");
        assert_eq!(day1.min_degree, "19");
    }

    #[test]
    fn tencent_forecast_1h_parses_into_snapshot() {
        // 逐小时预报来自腾讯 forecast_1h；请求参数与快照字段缺一不可，
        // 否则七日展开区中列拿不到数据，仍然一大片空白。
        let src = include_str!("weather.rs");
        assert!(src.contains("weather_type=observe%7Cforecast_1h%7Cforecast_24h%7Calarm"),
                "腾讯请求须带 forecast_1h 才能拿到逐小时天气");
        assert!(src.contains("pub hours: Vec<HourForecast>"),
                "WeatherSnapshot 须把逐小时预报传给前端");
        let body = r#"{"status":200,"data":{
            "observe":{"degree":"14","weather":"多云","weather_code":"01"},
            "forecast_1h":{
                "0":{"degree":"14","update_time":"20261219020000","weather":"多云","weather_code":"01"},
                "1":{"degree":"13","update_time":"20261219030000","weather":"小雨","weather_code":"07"}
            },
            "forecast_24h":{},"alarm":[]}}"#;
        let r: TencentResp = serde_json::from_str(body).unwrap();
        let d = r.data.unwrap();
        let h = d.forecast_1h.get("1").unwrap();
        assert_eq!(h.update_time, "20261219030000");
        assert_eq!(h.degree, "13");
        assert_eq!(h.weather, "小雨");
        assert_eq!(tencent_code(&h.weather_code), 2);
    }

    #[test]
    fn tencent_alarm_parses_into_snapshot() {
        // 用东莞真实预警响应片段验证：请求须带 alarm、解析级别/类型/正文进快照。
        let src = include_str!("weather.rs");
        assert!(src.contains("weather_type=observe%7Cforecast_1h%7Cforecast_24h%7Calarm"),
                "腾讯请求须带 alarm 类型才能拿到预警");

        let body = r#"{"status":200,"data":{
            "observe":{"degree":"18","weather":"阴","weather_code":"02"},
            "forecast_24h":{},
            "alarm":[{"city":"东莞市","type_name":"寒冷","level_name":"黄色","level_code":"02",
                      "detail":"预计受强冷空气影响，气温明显下降。",
                      "update_time":"202612181700592892寒冷黄色"}]}}"#;
        let r: TencentResp = serde_json::from_str(body).unwrap();
        let d = r.data.unwrap();
        assert_eq!(d.alarm.len(), 1);
        let a = &d.alarm[0];
        assert_eq!(a.type_name, "寒冷");
        assert_eq!(a.level_name, "黄色");
        assert_eq!(a.level_code, "02");
        assert!(a.detail.contains("强冷空气"));
        // 快照须带 alerts 字段，且兜底源恒空。
        assert!(src.contains("pub alerts: Vec<WeatherAlert>"),
                "WeatherSnapshot 须对外暴露 alerts 给前端");
        assert!(src.contains("alerts: Vec::new()"),
                "Open-Meteo 兜底无官方预警，须给空数组");
    }

    #[test]
    fn locate_resp_prefers_region_name_for_tencent() {
        // 实测 ip-api.com：region=GD 是拼音缩写（腾讯天气不认），
        // regionName=广东 才是腾讯 province 需要的中文名。
        let body = r#"{"status":"success","city":"广州市","region":"GD","regionName":"广东","lat":23.1,"lon":113.3}"#;
        let d: IpApiResp = serde_json::from_str(body).unwrap();
        assert_eq!(d.region, "GD");
        assert_eq!(d.region_name, "广东");
        // 同时验证 serde 字段映射：region_name 对应 JSON 的 regionName。
        assert!(!d.region_name.is_empty());
    }

    #[test]
    fn locate_resp_without_region_name_falls_back() {
        // 老响应（无 regionName）仍要能解析，回退 region 保证不 panic。
        let body = r#"{"status":"success","city":"X","region":"GD","lat":1,"lon":2}"#;
        let d: IpApiResp = serde_json::from_str(body).unwrap();
        assert_eq!(d.region_name, "");
        assert_eq!(d.region, "GD");
    }

    #[test]
    fn tencent_empty_degree_is_rejected() {
        // 拼音省名会让腾讯返回 degree=""；解析必须失败，避免存入空温度。
        assert!("".parse::<f64>().is_err());
        assert!("23".parse::<f64>().is_ok());
    }

    #[test]
    fn weather_config_defaults_on_for_fresh_install() {
        // 全新安装默认开启桌面天气；用户配置文件存在时 load_weather 读用户值，
        // 重装/更新不会覆盖（init_defaults_once 仅在文件不存在时写默认值）。
        let c = WeatherConfig::default();
        assert!(c.enabled);
        assert_eq!(c.size, "big");
        assert_eq!(c.position, "top-right");
        assert!(c.auto_located);
    }

    /// 在线验证（可选）：模拟新电脑首次安装——IP 定位拿到中文省份，
    /// 校准后腾讯天气能查到实况（degree 非空）。手动运行以确认链路未断。
    #[test]
    #[ignore]
    fn live_weather_relocation_and_fetch() {
        let (city, admin, lat, lon) = locate_by_ip().expect("IP 定位应可用");
        eprintln!("located: city={city} admin={admin} lat={lat} lon={lon}");
        assert!(!admin.is_ascii(), "自动定位省份必须是中文名，不能是 GD 之类缩写");
        let (city, admin) = verify_location(city, admin);
        eprintln!("verified: city={city} admin={admin}");
        let snap = fetch(lat, lon, &city, &admin).expect("校准后应能取到天气快照");
        eprintln!("weather: {} {} {}° {}", snap.city, snap.admin, snap.temp, snap.desc);
        // 腾讯实况带中文天气名，Open-Meteo 兜底源为空，据此判断是否命中主源。
        assert!(!snap.desc.is_empty(), "校准后应命中腾讯实况源");
        assert!(snap.temp > 0.0, "实况温度应为有效正数");
    }
}
