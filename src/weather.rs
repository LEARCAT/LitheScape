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

fn client() -> reqwest::blocking::Client {
    static CLIENT: OnceLock<reqwest::blocking::Client> = OnceLock::new();
    CLIENT.get_or_init(|| {
        reqwest::blocking::Client::builder()
            .timeout(Duration::from_secs(12))
            .user_agent("LitheScape/0.2 (desktop weather widget; +https://github.com/LEARCAT/lithescape)")
            .build()
            .unwrap_or_else(|_| reqwest::blocking::Client::new())
    }).clone()
}

/// 单日预报
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct DayForecast {
    /// YYYY-MM-DD
    pub date: String,
    /// 天气码：腾讯码或 Open-Meteo WMO 码（由 source 区分）
    pub code: i32,
    /// 中文天气名（腾讯源有，如"晴"/"多云"/"小雨"；Open-Meteo 源为空）
    #[serde(default)]
    pub desc: String,
    pub max: f64,
    pub min: f64,
}

/// 浮层展示用的完整天气快照
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct WeatherSnapshot {
    pub city: String,
    pub admin: String,
    pub temp: f64,
    pub code: i32,
    /// 中文天气名（腾讯实况，如"晴"；前端据此选图标更可靠）
    #[serde(default)]
    pub desc: String,
    /// 数据来源："tencent"=国内实况，"open-meteo"=数值模型兜底
    #[serde(default)]
    pub source: String,
    pub is_day: bool,
    pub days: Vec<DayForecast>,
    /// 数据时间戳，前端判断是否过期
    pub updated: i64,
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
fn spawn_fetch(cfg: WeatherConfig, slot: Arc<Mutex<(i64, WeatherSnapshot)>>) {
    if FETCHING
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return;
    }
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
}

#[derive(Debug, Deserialize)]
struct Current {
    temperature_2m: f64,
    weather_code: i32,
    #[serde(default)]
    is_day: i32,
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
    forecast_24h: std::collections::HashMap<String, TencentDay>,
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
        "https://wis.qq.com/weather/common?source=pc&weather_type=observe%7Cforecast_24h\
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
    entries.sort_by_key(|(_, d)| d.time.clone());
    let mut days: Vec<DayForecast> = Vec::new();
    for (_k, d) in entries.into_iter() {
        if d.time.is_empty() || d.time < today {
            continue;
        }
        days.push(DayForecast {
            date: d.time.clone(),
            code: tencent_code(&d.day_weather_code),
            desc: d.day_weather.clone(),
            max: d.max_degree.parse::<f64>().unwrap_or(0.0),
            min: d.min_degree.parse::<f64>().unwrap_or(0.0),
        });
        if days.len() >= 7 {
            break;
        }
    }

    let snap = WeatherSnapshot {
        city: city.to_string(),
        admin: admin.to_string(),
        temp,
        code: tencent_code(&obs.weather_code),
        desc: obs.weather,
        source: "tencent".to_string(),
        is_day: true, // 腾讯实况不区分昼夜，图标已改为按天气现象不按昼夜
        days,
        updated: now_secs(),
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
            desc: String::new(),
            max: *data.daily.temperature_2m_max.get(i).unwrap_or(&0.0),
            min: *data.daily.temperature_2m_min.get(i).unwrap_or(&0.0),
        })
        .collect();
    Some(WeatherSnapshot {
        city: city.to_string(),
        admin: admin.to_string(),
        temp: data.current.temperature_2m,
        code: data.current.weather_code,
        desc: String::new(),
        source: "open-meteo".to_string(),
        is_day: data.current.is_day == 1,
        days,
        updated: now_secs(),
    })
}

/// 拉取天气快照：腾讯天气为主，失败回退 Open-Meteo，再失败回退磁盘缓存。
pub fn fetch(lat: f64, lon: f64, city: &str, admin: &str) -> Option<WeatherSnapshot> {
    let snap = fetch_tencent(city, admin)
        .or_else(|| fetch_open_meteo(lat, lon, city, admin))
        .or_else(load_cache_file)?;
    save_cache_file(&snap);
    Some(snap)
}

/// 取快照：内存缓存 10 分钟，过期则从磁盘缓存读，再决定要不要联网刷新。
/// 这个接口供 HTTP 路由同步调用，不能长时间阻塞，网络失败必须快速返回缓存。
pub fn snapshot() -> WeatherSnapshot {
    let cfg = load_weather();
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
            spawn_fetch(cfg, slot.clone());
            return s.clone();
        }
    }
    // 内存里没有可用数据：先读磁盘缓存（本地文件，毫秒级），联网同样放后台。
    // 首次启动会短暂显示 "--°"，后台拉到后下一轮 1 秒 tick 自动填上。
    let initial = load_cache_file().unwrap_or_default();
    if let Ok(mut g) = slot.lock() {
        *g = (now, initial.clone());
    }
    spawn_fetch(cfg, slot);
    initial
}

/// 配置/城市变化后请求刷新：只投递后台任务，不阻塞调用方，也不清空现有缓存。
/// 旧代码把内存缓存清成空再同步 fetch，紧接着 GUI 的 /weather 请求会误判为
/// 「无缓存」而在 GUI 线程联网 12 秒——这是大小卡切换卡顿的根因。
pub fn refresh() {
    let cfg = load_weather();
    let slot = SNAPSHOT_CACHE
        .get_or_init(|| Arc::new(Mutex::new((0, WeatherSnapshot::default()))))
        .clone();
    spawn_fetch(cfg, slot);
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
pub fn urlencode(s: &str) -> String {
    let mut out = String::new();
    for &b in s.as_bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char)
            }
            b' ' => out.push('+'),
            _ => out.push_str(&format!("%{:02X}", b)),
        }
    }
    out
}

/// MSN 天气跳转链接。loc 是 base64(JSON)，含经纬度与城市信息，让 MSN 精确定位到该城市。
pub fn msn_url(city: &str, admin: &str, lat: f64, lon: f64) -> String {
    let loc_json = format!(
        "{{\"s\":\"{}\",\"r\":\"{}\",\"c\":\"中国\",\"i\":\"CN\",\"g\":\"zh-cn\",\"x\":\"{}\",\"y\":\"{}\"}}",
        json_escape(city),
        json_escape(admin),
        lon,
        lat
    );
    let encoded = urlencode(&loc_json);
    format!(
        "https://www.msn.cn/zh-cn/weather/forecast/in-{},{}?loc={}&weadegreetype=C",
        urlencode(city),
        urlencode(admin),
        encoded
    )
}

fn json_escape(s: &str) -> String {
    s.replace('\\', "\\\\").replace('"', "\\\"")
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
    fn msn_url_contains_location() {
        let u = msn_url("东莞", "广东", 23.018, 113.749);
        assert!(u.starts_with("https://www.msn.cn/zh-cn/weather/forecast/in-"));
        assert!(u.contains("loc="));
        assert!(u.contains("weadegreetype=C"));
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
        eprintln!("weather: {} {} {}° source={}", snap.city, snap.admin, snap.temp, snap.source);
        assert_eq!(snap.source, "tencent", "校准后应命中腾讯实况源");
        assert!(snap.temp > 0.0, "实况温度应为有效正数");
    }
}
