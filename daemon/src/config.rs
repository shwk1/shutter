//! Configuration loading, schedule resolution, playlist filtering, and monitor policy matching.
//! Mirrors the JSON schema written by Shutter's Python GUI (`src/shutter/core/schema.py`).

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};

pub const DEFAULT_INTERVAL_MINUTES: u32 = 15;
pub const MIN_INTERVAL_MINUTES: u32 = 1;
pub const MAX_INTERVAL_MINUTES: u32 = 1440;
pub const DEFAULT_DURATION_MS: u32 = 650;
pub const MAX_DURATION_MS: u32 = 5000;

/// Supported still image extensions (matches Python `media.py` `IMAGE_EXTS`).
const STILL_IMAGE_EXTS: &[&str] = &["jpg", "jpeg", "png", "webp", "bmp"];
/// Animated image extension whose first frame can be decoded statically.
const GIF_EXTS: &[&str] = &["gif"];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum FillMode {
    Crop,
    Fit,
    Stretch,
}

impl FillMode {
    pub fn parse(raw: &str) -> Self {
        match raw {
            "fit" => Self::Fit,
            "stretch" => Self::Stretch,
            _ => Self::Crop,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Crop => "crop",
            Self::Fit => "fit",
            Self::Stretch => "stretch",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Easing {
    InOutCubic,
    OutCubic,
    InOutQuad,
    Linear,
}

impl Easing {
    pub fn parse(raw: &str) -> Self {
        match raw {
            "out_cubic" => Self::OutCubic,
            "in_out_quad" => Self::InOutQuad,
            "linear" => Self::Linear,
            _ => Self::InOutCubic,
        }
    }

    /// Evaluate easing curve for progress `t` clamped to `[0.0, 1.0]`.
    pub fn apply(self, t: f64) -> f64 {
        let t = t.clamp(0.0, 1.0);
        match self {
            Self::Linear => t,
            Self::OutCubic => {
                let u = 1.0 - t;
                1.0 - u * u * u
            }
            Self::InOutQuad => {
                if t < 0.5 {
                    2.0 * t * t
                } else {
                    let u = -2.0 * t + 2.0;
                    1.0 - (u * u) / 2.0
                }
            }
            Self::InOutCubic => {
                if t < 0.5 {
                    4.0 * t * t * t
                } else {
                    let u = -2.0 * t + 2.0;
                    1.0 - (u * u * u) / 2.0
                }
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TransitionKind {
    Cut,
    Crossfade,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TransitionConfig {
    pub kind_name: String,
    pub duration_ms: u32,
    pub easing: Easing,
    pub mode: String,
    pub pool: Vec<String>,
}

impl Default for TransitionConfig {
    fn default() -> Self {
        Self {
            kind_name: "crossfade".to_string(),
            duration_ms: DEFAULT_DURATION_MS,
            easing: Easing::InOutCubic,
            mode: "single".to_string(),
            pool: vec![
                "crossfade".to_string(),
                "wipe_right".to_string(),
                "slide_left".to_string(),
                "zoom_fade".to_string(),
            ],
        }
    }
}

impl TransitionConfig {
    /// Resolve the requested transition to either `Cut` or `Crossfade`.
    /// Logs a warning once per distinct unsupported transition name (including inside pools).
    pub fn resolve(&self, warned: &mut HashSet<String>) -> (TransitionKind, u32, Easing) {
        if self.duration_ms == 0 {
            return (TransitionKind::Cut, 0, self.easing);
        }
        fn normalize(name: &str) -> &str {
            match name {
                "wipe" => "wipe_right",
                other => other,
            }
        }
        match self.mode.as_str() {
            "single" => match normalize(self.kind_name.as_str()) {
                "none" => (TransitionKind::Cut, 0, self.easing),
                "crossfade" => (TransitionKind::Crossfade, self.duration_ms, self.easing),
                other => {
                    if warned.insert(other.to_string()) {
                        eprintln!(
                            "shutterd: transition '{other}' is not implemented yet; falling back to crossfade"
                        );
                    }
                    (TransitionKind::Crossfade, self.duration_ms, self.easing)
                }
            },
            "random_pool" | "cycle_pool" => {
                if self.pool.is_empty() {
                    return match normalize(self.kind_name.as_str()) {
                        "none" => (TransitionKind::Cut, 0, self.easing),
                        "crossfade" => (TransitionKind::Crossfade, self.duration_ms, self.easing),
                        other => {
                            if warned.insert(other.to_string()) {
                                eprintln!(
                                    "shutterd: transition '{other}' is not implemented yet; falling back to crossfade"
                                );
                            }
                            (TransitionKind::Crossfade, self.duration_ms, self.easing)
                        }
                    };
                }
                let mut newly_warned = Vec::new();
                for item in &self.pool {
                    let norm = normalize(item.as_str());
                    if norm != "none" && norm != "crossfade" && warned.insert(norm.to_string()) {
                        newly_warned.push(norm);
                    }
                }
                if !newly_warned.is_empty() {
                    eprintln!(
                        "shutterd: transition mode '{}' includes unimplemented transitions ({}); falling back to crossfade",
                        self.mode,
                        newly_warned.join(", ")
                    );
                }
                (TransitionKind::Crossfade, self.duration_ms, self.easing)
            }
            "random_all" => {
                if warned.insert("random_all".to_string()) {
                    eprintln!(
                        "shutterd: transition mode 'random_all' is not implemented yet; falling back to crossfade"
                    );
                }
                (TransitionKind::Crossfade, self.duration_ms, self.easing)
            }
            other => {
                if warned.insert(other.to_string()) {
                    eprintln!(
                        "shutterd: transition mode '{other}' is not implemented yet; falling back to crossfade"
                    );
                }
                (TransitionKind::Crossfade, self.duration_ms, self.easing)
            }
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Playlist {
    pub name: String,
    pub folder_path: String,
    pub media_kind: String,
    pub include_pattern: String,
    pub files: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScheduleRule {
    pub name: String,
    pub enabled: bool,
    pub start_minutes: u16,
    pub end_minutes: u16,
    pub playlist_name: String,
    pub folder_path: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MonitorOverride {
    pub monitor_key: String,
    pub enabled: bool,
    pub folder_path: String,
    pub interval_minutes: Option<u32>,
    pub random_order: Option<bool>,
    pub playlist_name: String,
    pub transition: Option<TransitionConfig>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ShutterConfig {
    pub folder_path: String,
    pub fallback_image: String,
    pub interval_minutes: u32,
    pub random_order: bool,
    pub paused: bool,
    pub fill_mode: FillMode,
    pub active_playlist: String,
    pub transition: TransitionConfig,
    pub monitors: HashMap<String, MonitorOverride>,
    pub playlists: Vec<Playlist>,
    pub schedules: Vec<ScheduleRule>,
}

impl ShutterConfig {
    pub fn has_enabled_schedules(&self) -> bool {
        self.schedules.iter().any(|r| r.enabled)
    }
}

impl Default for ShutterConfig {
    fn default() -> Self {
        Self {
            folder_path: default_wallpaper_dir(),
            fallback_image: default_fallback_image(),
            interval_minutes: DEFAULT_INTERVAL_MINUTES,
            random_order: true,
            paused: false,
            fill_mode: FillMode::Crop,
            active_playlist: String::new(),
            transition: TransitionConfig::default(),
            monitors: HashMap::new(),
            playlists: Vec::new(),
            schedules: Vec::new(),
        }
    }
}

/// Effective resolved policy for one monitor at a given local time.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EffectivePolicy {
    pub folder_path: PathBuf,
    pub playlist: Option<Playlist>,
    pub interval_minutes: u32,
    pub random_order: bool,
    pub fill_mode: FillMode,
    pub transition: TransitionConfig,
    pub fallback_image: Option<PathBuf>,
}

/// Local wall-clock time-of-day in minutes (`0..1440`) and seconds within the minute (`0..60`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct LocalClock {
    pub minutes_since_midnight: u16,
    pub second: u8,
}

impl LocalClock {
    pub fn now() -> Self {
        let mut now: libc::time_t = 0;
        let mut tm: libc::tm = unsafe { std::mem::zeroed() };
        // SAFETY: `tzset` refreshes timezone rules (e.g. TZ/localtime changes); `now` and `tm`
        // are valid stack locals for libc `time` / `localtime_r`.
        unsafe {
            libc::tzset();
            libc::time(&mut now);
            libc::localtime_r(&now, &mut tm);
        }
        let hour = tm.tm_hour.clamp(0, 23) as u16;
        let min = tm.tm_min.clamp(0, 59) as u16;
        let sec = tm.tm_sec.clamp(0, 59) as u8;
        Self {
            minutes_since_midnight: hour * 60 + min,
            second: sec,
        }
    }
}

pub fn default_config_path() -> PathBuf {
    if let Ok(xdg) = std::env::var("XDG_CONFIG_HOME") {
        let trimmed = xdg.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed).join("shutter").join("config.json");
        }
    }
    home_dir()
        .join(".config")
        .join("shutter")
        .join("config.json")
}

fn home_dir() -> PathBuf {
    std::env::var_os("HOME")
        .filter(|h| !h.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/"))
}

fn default_wallpaper_dir() -> String {
    home_dir()
        .join("Pictures")
        .join("Wallpapers")
        .to_string_lossy()
        .into_owned()
}

fn default_fallback_image() -> String {
    home_dir()
        .join(".local")
        .join("share")
        .join("wallpapers")
        .join("win98-wallpaper.jpg")
        .to_string_lossy()
        .into_owned()
}

/// Expand leading `~` or `~/` using `$HOME`.
pub fn expand_tilde(raw: &str) -> PathBuf {
    let trimmed = raw.trim();
    if trimmed == "~" {
        return home_dir();
    }
    if let Some(rest) = trimmed.strip_prefix("~/") {
        return home_dir().join(rest);
    }
    PathBuf::from(trimmed)
}

pub fn load_config(path: &Path) -> Result<ShutterConfig, String> {
    if !path.is_file() {
        return Ok(ShutterConfig::default());
    }
    let meta = fs::metadata(path).map_err(|e| format!("cannot stat {}: {e}", path.display()))?;
    if meta.len() > 2 * 1024 * 1024 {
        return Err(format!(
            "config file too large (>2 MiB): {}",
            path.display()
        ));
    }
    let text =
        fs::read_to_string(path).map_err(|e| format!("cannot read {}: {e}", path.display()))?;
    parse_config_str(&text)
}

pub fn parse_config_str(text: &str) -> Result<ShutterConfig, String> {
    let root: serde_json::Value =
        serde_json::from_str(text).map_err(|e| format!("invalid config JSON: {e}"))?;
    let Some(map) = root.as_object() else {
        return Err("config root must be a JSON object".to_string());
    };
    Ok(parse_config_map(map))
}

fn get_str(map: &serde_json::Map<String, serde_json::Value>, key: &str, fallback: &str) -> String {
    map.get(key)
        .and_then(serde_json::Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| fallback.to_string())
}

fn get_str_allow_empty(map: &serde_json::Map<String, serde_json::Value>, key: &str) -> String {
    map.get(key)
        .and_then(serde_json::Value::as_str)
        .map(|s| s.trim().to_string())
        .unwrap_or_default()
}

fn get_bool(map: &serde_json::Map<String, serde_json::Value>, key: &str, fallback: bool) -> bool {
    map.get(key)
        .and_then(serde_json::Value::as_bool)
        .unwrap_or(fallback)
}

fn get_clamped_u32(
    map: &serde_json::Map<String, serde_json::Value>,
    key: &str,
    lo: u32,
    hi: u32,
    fallback: u32,
) -> u32 {
    let Some(val) = map.get(key) else {
        return fallback;
    };
    if let Some(n) = val.as_i64() {
        return n.clamp(i64::from(lo), i64::from(hi)) as u32;
    }
    if let Some(n) = val.as_u64() {
        return n.clamp(u64::from(lo), u64::from(hi)) as u32;
    }
    if let Some(f) = val.as_f64().filter(|f| f.is_finite()) {
        return (f as i64).clamp(i64::from(lo), i64::from(hi)) as u32;
    }
    fallback
}

fn parse_transition(val: Option<&serde_json::Value>) -> TransitionConfig {
    let Some(obj) = val.and_then(serde_json::Value::as_object) else {
        return TransitionConfig::default();
    };
    let kind_name = get_str(obj, "type", "crossfade");
    let duration_ms = get_clamped_u32(obj, "duration_ms", 0, MAX_DURATION_MS, DEFAULT_DURATION_MS);
    let easing = Easing::parse(&get_str(obj, "easing", "in_out_cubic"));
    let mode = get_str(obj, "mode", "single");
    let pool = obj
        .get("pool")
        .and_then(serde_json::Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(serde_json::Value::as_str)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty() && s != "none")
                .collect()
        })
        .unwrap_or_else(|| TransitionConfig::default().pool);

    TransitionConfig {
        kind_name,
        duration_ms,
        easing,
        mode,
        pool,
    }
}

pub fn parse_hhmm(raw: &str, fallback_minutes: u16) -> u16 {
    let mut parts = raw.trim().split(':');
    let (Some(h), Some(m), None) = (parts.next(), parts.next(), parts.next()) else {
        return fallback_minutes;
    };
    let (Ok(h), Ok(m)) = (h.parse::<u16>(), m.parse::<u16>()) else {
        return fallback_minutes;
    };
    if h <= 23 && m <= 59 {
        h * 60 + m
    } else {
        fallback_minutes
    }
}

fn parse_config_map(map: &serde_json::Map<String, serde_json::Value>) -> ShutterConfig {
    let def_folder = default_wallpaper_dir();
    let def_fallback = default_fallback_image();

    let folder_path = get_str(map, "folder_path", &def_folder);
    let fallback_image = map
        .get("fallback_image")
        .and_then(serde_json::Value::as_str)
        .map(|s| s.trim().to_string())
        .unwrap_or(def_fallback);
    let interval_minutes = get_clamped_u32(
        map,
        "interval_minutes",
        MIN_INTERVAL_MINUTES,
        MAX_INTERVAL_MINUTES,
        DEFAULT_INTERVAL_MINUTES,
    );
    let random_order = get_bool(map, "random_order", true);
    let paused = get_bool(map, "paused", false);
    let fill_mode = FillMode::parse(&get_str(map, "fill_mode", "crop"));
    let active_playlist = get_str_allow_empty(map, "active_playlist");
    let transition = parse_transition(map.get("transition"));

    let mut monitors = HashMap::new();
    if let Some(mon_map) = map.get("monitors").and_then(serde_json::Value::as_object) {
        for (key, val) in mon_map {
            let Some(obj) = val.as_object() else {
                continue;
            };
            let monitor_key = get_str(obj, "monitor_key", key);
            let enabled = get_bool(obj, "enabled", false);
            let mon_folder = get_str_allow_empty(obj, "folder_path");
            let mon_playlist = get_str_allow_empty(obj, "playlist_name");
            let mon_interval = if obj.get("interval_minutes").is_some_and(|v| !v.is_null()) {
                Some(get_clamped_u32(
                    obj,
                    "interval_minutes",
                    MIN_INTERVAL_MINUTES,
                    MAX_INTERVAL_MINUTES,
                    DEFAULT_INTERVAL_MINUTES,
                ))
            } else {
                None
            };
            let mon_random = obj.get("random_order").and_then(serde_json::Value::as_bool);
            let mon_transition = obj
                .get("transition")
                .filter(|v| v.is_object())
                .map(|v| parse_transition(Some(v)));

            monitors.insert(
                key.clone(),
                MonitorOverride {
                    monitor_key,
                    enabled,
                    folder_path: mon_folder,
                    interval_minutes: mon_interval,
                    random_order: mon_random,
                    playlist_name: mon_playlist,
                    transition: mon_transition,
                },
            );
        }
    }

    let mut playlists = Vec::new();
    if let Some(arr) = map.get("playlists").and_then(serde_json::Value::as_array) {
        for item in arr {
            let Some(obj) = item.as_object() else {
                continue;
            };
            let name = get_str(obj, "name", "Sin nombre");
            let pl_folder = get_str_allow_empty(obj, "folder_path");
            let media_kind = match get_str(obj, "media_kind", "all").as_str() {
                "images" => "images".to_string(),
                "animated" => "animated".to_string(),
                _ => "all".to_string(),
            };
            let include_pattern = get_str_allow_empty(obj, "include_pattern");
            let files = obj
                .get("files")
                .and_then(serde_json::Value::as_array)
                .map(|list| {
                    list.iter()
                        .filter_map(serde_json::Value::as_str)
                        .map(|s| s.trim().to_string())
                        .filter(|s| !s.is_empty())
                        .collect()
                })
                .unwrap_or_default();
            playlists.push(Playlist {
                name,
                folder_path: pl_folder,
                media_kind,
                include_pattern,
                files,
            });
        }
    }

    let mut schedules = Vec::new();
    if let Some(arr) = map.get("schedules").and_then(serde_json::Value::as_array) {
        for item in arr {
            let Some(obj) = item.as_object() else {
                continue;
            };
            let name = get_str(obj, "name", "Regla");
            let enabled = get_bool(obj, "enabled", true);
            let start_minutes = parse_hhmm(&get_str(obj, "start_time", "07:00"), 7 * 60);
            let end_minutes = parse_hhmm(&get_str(obj, "end_time", "19:00"), 19 * 60);
            let playlist_name = get_str_allow_empty(obj, "playlist_name");
            let sched_folder = get_str_allow_empty(obj, "folder_path");
            schedules.push(ScheduleRule {
                name,
                enabled,
                start_minutes,
                end_minutes,
                playlist_name,
                folder_path: sched_folder,
            });
        }
    }

    ShutterConfig {
        folder_path,
        fallback_image,
        interval_minutes,
        random_order,
        paused,
        fill_mode,
        active_playlist,
        transition,
        monitors,
        playlists,
        schedules,
    }
}

/// First enabled schedule rule matching `minutes_since_midnight` (supports overnight wrap).
pub fn resolve_active_schedule(
    rules: &[ScheduleRule],
    minutes_since_midnight: u16,
) -> Option<&ScheduleRule> {
    for rule in rules {
        if !rule.enabled {
            continue;
        }
        let s = rule.start_minutes;
        let e = rule.end_minutes;
        if s == e {
            return Some(rule);
        }
        if s < e {
            if minutes_since_midnight >= s && minutes_since_midnight < e {
                return Some(rule);
            }
        } else if minutes_since_midnight >= s || minutes_since_midnight < e {
            return Some(rule);
        }
    }
    None
}

/// Compute exact seconds until the next enabled schedule boundary, so the daemon sleeps without polling.
pub fn seconds_until_next_schedule_change(rules: &[ScheduleRule], now: LocalClock) -> Option<u64> {
    let mut min_delta_mins: Option<u16> = None;
    for rule in rules {
        if !rule.enabled || rule.start_minutes == rule.end_minutes {
            continue;
        }
        for boundary in [rule.start_minutes, rule.end_minutes] {
            let delta = if boundary > now.minutes_since_midnight {
                boundary - now.minutes_since_midnight
            } else {
                1440 - now.minutes_since_midnight + boundary
            };
            min_delta_mins = Some(min_delta_mins.map_or(delta, |cur| cur.min(delta)));
        }
    }
    min_delta_mins.map(|mins| {
        let total_secs = u64::from(mins) * 60;
        total_secs.saturating_sub(u64::from(now.second)).max(1)
    })
}

/// Match monitor override by connector name first, then logical WxH, then physical WxH.
/// Matches Plasma `main.qml:36-45`: if a higher-priority entry exists (e.g. connector) and is
/// disabled, it masks lower-priority resolution entries and falls back to global settings.
pub fn find_monitor_override<'a>(
    config: &'a ShutterConfig,
    connector: &str,
    logical_size: (u32, u32),
    physical_size: (u32, u32),
) -> Option<&'a MonitorOverride> {
    let logical_key = format!("{}x{}", logical_size.0, logical_size.1);
    let physical_key = format!("{}x{}", physical_size.0, physical_size.1);

    for key in [connector, logical_key.as_str(), physical_key.as_str()] {
        if key.is_empty() {
            continue;
        }
        let found = config
            .monitors
            .get(key)
            .or_else(|| config.monitors.values().find(|ov| ov.monitor_key == key));
        if let Some(ov) = found {
            return ov.enabled.then_some(ov);
        }
    }
    None
}

pub fn resolve_monitor_policy(
    config: &ShutterConfig,
    connector: &str,
    logical_size: (u32, u32),
    physical_size: (u32, u32),
    now_minutes: u16,
) -> EffectivePolicy {
    let ov = find_monitor_override(config, connector, logical_size, physical_size);
    let sched = resolve_active_schedule(&config.schedules, now_minutes);

    let playlist_name = ov
        .map(|m| m.playlist_name.as_str())
        .filter(|s| !s.is_empty())
        .or_else(|| {
            sched
                .map(|r| r.playlist_name.as_str())
                .filter(|s| !s.is_empty())
        })
        .or_else(|| {
            (!config.active_playlist.is_empty()).then_some(config.active_playlist.as_str())
        });

    let playlist =
        playlist_name.and_then(|name| config.playlists.iter().find(|p| p.name == name).cloned());

    let folder_str = ov
        .map(|m| m.folder_path.as_str())
        .filter(|s| !s.is_empty())
        .or_else(|| {
            sched
                .map(|r| r.folder_path.as_str())
                .filter(|s| !s.is_empty())
        })
        .unwrap_or(config.folder_path.as_str());

    let interval_minutes = ov
        .and_then(|m| m.interval_minutes)
        .unwrap_or(config.interval_minutes)
        .clamp(MIN_INTERVAL_MINUTES, MAX_INTERVAL_MINUTES);

    let random_order = ov
        .and_then(|m| m.random_order)
        .unwrap_or(config.random_order);

    let transition = ov
        .and_then(|m| m.transition.clone())
        .unwrap_or_else(|| config.transition.clone());

    let fallback_image =
        (!config.fallback_image.is_empty()).then(|| expand_tilde(&config.fallback_image));

    EffectivePolicy {
        folder_path: expand_tilde(folder_str),
        playlist,
        interval_minutes,
        random_order,
        fill_mode: config.fill_mode,
        transition,
        fallback_image,
    }
}

/// Flat non-recursive listing of supported image files in `folder`, sorted case-insensitively.
pub fn list_media_files(folder: &Path, media_kind: &str) -> Vec<PathBuf> {
    let Ok(entries) = fs::read_dir(folder) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for entry in entries.flatten() {
        let name = entry.file_name();
        let name_str = name.to_string_lossy();
        if name_str.starts_with('.') {
            continue;
        }
        let path = entry.path();
        if !path.is_file() {
            continue;
        }
        let ext = path
            .extension()
            .and_then(|e| e.to_str())
            .map(str::to_ascii_lowercase)
            .unwrap_or_default();
        let allowed = match media_kind {
            "images" => STILL_IMAGE_EXTS.contains(&ext.as_str()),
            "animated" => GIF_EXTS.contains(&ext.as_str()),
            _ => STILL_IMAGE_EXTS.contains(&ext.as_str()) || GIF_EXTS.contains(&ext.as_str()),
        };
        if allowed {
            out.push(path);
        }
    }
    out.sort_by(|a, b| {
        let al = a
            .file_name()
            .map(|n| n.to_string_lossy().to_lowercase())
            .unwrap_or_default();
        let bl = b
            .file_name()
            .map(|n| n.to_string_lossy().to_lowercase())
            .unwrap_or_default();
        al.cmp(&bl)
    });
    out
}

/// Case-insensitive glob matcher supporting `*` and `?` (matching Python `fnmatch` for Shutter rules).
pub fn glob_match(pattern: &str, text: &str) -> bool {
    let p: Vec<char> = pattern.chars().collect();
    let t: Vec<char> = text.chars().collect();
    let (mut pi, mut ti) = (0usize, 0usize);
    let mut star_pi: Option<usize> = None;
    let mut star_ti = 0usize;

    while ti < t.len() {
        if pi < p.len() && (p[pi] == '?' || p[pi] == t[ti]) {
            pi += 1;
            ti += 1;
        } else if pi < p.len() && p[pi] == '*' {
            star_pi = Some(pi);
            pi += 1;
            star_ti = ti;
        } else if let Some(sp) = star_pi {
            pi = sp + 1;
            star_ti += 1;
            ti = star_ti;
        } else {
            return false;
        }
    }
    while pi < p.len() && p[pi] == '*' {
        pi += 1;
    }
    pi == p.len()
}

pub fn candidates_for_policy(policy: &EffectivePolicy) -> Vec<PathBuf> {
    let Some(playlist) = &policy.playlist else {
        return list_media_files(&policy.folder_path, "all");
    };
    let folder = if playlist.folder_path.is_empty() {
        policy.folder_path.clone()
    } else {
        expand_tilde(&playlist.folder_path)
    };
    let mut candidates = list_media_files(&folder, &playlist.media_kind);

    if !playlist.files.is_empty() {
        let wanted: HashSet<String> = playlist.files.iter().map(|s| s.to_lowercase()).collect();
        candidates.retain(|p| {
            let full = p.to_string_lossy().to_lowercase();
            let base = p
                .file_name()
                .map(|n| n.to_string_lossy().to_lowercase())
                .unwrap_or_default();
            wanted.contains(&base) || wanted.contains(&full)
        });
    }

    if !playlist.include_pattern.is_empty() {
        let tokens: Vec<String> = playlist
            .include_pattern
            .split(',')
            .map(|t| t.trim().to_lowercase())
            .filter(|t| !t.is_empty())
            .collect();
        if !tokens.is_empty() {
            candidates.retain(|p| {
                let name = p
                    .file_name()
                    .map(|n| n.to_string_lossy().to_lowercase())
                    .unwrap_or_default();
                tokens.iter().any(|tok| {
                    if tok.contains('*') || tok.contains('?') {
                        glob_match(tok, &name)
                    } else {
                        name.contains(tok.as_str())
                    }
                })
            });
        }
    }

    candidates
}

/// Stateful per-monitor order picker (sequential wrap or random without immediate repeat).
#[derive(Debug, Clone)]
pub struct OrderSelector {
    seq_index: usize,
    rng_state: u64,
}

impl OrderSelector {
    pub fn new(seed: u64) -> Self {
        Self {
            seq_index: 0,
            rng_state: if seed == 0 {
                0x9E37_79B9_7F4A_7C15
            } else {
                seed
            },
        }
    }

    fn next_u64(&mut self) -> u64 {
        // SplitMix64 step — small, deterministic in tests, non-crypto randomness for wallpaper shuffle.
        self.rng_state = self.rng_state.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.rng_state;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    /// Advance sequential cursor past the candidate index that actually succeeded.
    pub fn record_chosen(&mut self, chosen_idx: usize, candidate_count: usize) {
        if candidate_count > 0 {
            self.seq_index = (chosen_idx + 1) % candidate_count;
        }
    }

    /// Build an ordered list of candidate indices to try (stops cleanly after all candidates fail).
    pub fn next_attempt_order(
        &mut self,
        candidates: &[PathBuf],
        random_order: bool,
        last: Option<&Path>,
    ) -> Vec<usize> {
        let n = candidates.len();
        if n == 0 {
            return Vec::new();
        }
        if !random_order {
            let start = self.seq_index % n;
            self.seq_index = (start + 1) % n;
            return (0..n).map(|offset| (start + offset) % n).collect();
        }

        let mut indices: Vec<usize> = (0..n).collect();
        // Fisher-Yates shuffle
        for i in (1..n).rev() {
            let j = (self.next_u64() as usize) % (i + 1);
            indices.swap(i, j);
        }
        // Avoid repeating `last` as the first choice when there are 2+ candidates.
        if n > 1
            && let Some(last_path) = last
            && candidates[indices[0]] == last_path
        {
            indices.swap(0, 1);
        }
        indices
    }
}

#[cfg(test)]
#[allow(clippy::expect_used, clippy::unwrap_used)]
mod tests {
    use super::*;

    #[test]
    fn parse_config_clamps_and_handles_hostile_types() {
        let raw = r#"{
            "folder_path": "/tmp/walls",
            "interval_minutes": 99999,
            "random_order": false,
            "paused": true,
            "fill_mode": "fit",
            "transition": {"type": "wipe", "duration_ms": 99999, "easing": "linear"},
            "playlists": [null, {"name": "Night", "files": ["a.png", 123, ""], "include_pattern": "dark*, moon"}],
            "schedules": [{"name": "Noche", "enabled": true, "start_time": "19:00", "end_time": "07:00", "playlist_name": "Night"}],
            "monitors": {
                "DP-1": {"enabled": true, "folder_path": "/tmp/dp1", "interval_minutes": 0},
                "1920x1200": {"enabled": true, "folder_path": "/tmp/res"}
            }
        }"#;
        let cfg = parse_config_str(raw).expect("valid JSON must parse");
        assert_eq!(cfg.interval_minutes, MAX_INTERVAL_MINUTES);
        assert_eq!(cfg.transition.duration_ms, MAX_DURATION_MS);
        assert_eq!(cfg.transition.easing, Easing::Linear);
        assert_eq!(cfg.fill_mode, FillMode::Fit);
        assert!(cfg.paused);
        assert_eq!(cfg.playlists.len(), 1);
        assert_eq!(cfg.playlists[0].files, vec!["a.png"]);
        assert_eq!(cfg.monitors["DP-1"].interval_minutes, Some(1));
    }

    #[test]
    fn schedule_supports_daytime_and_overnight_wrap() {
        let rules = vec![
            ScheduleRule {
                name: "Day".into(),
                enabled: true,
                start_minutes: 7 * 60,
                end_minutes: 19 * 60,
                playlist_name: "DayList".into(),
                folder_path: String::new(),
            },
            ScheduleRule {
                name: "Night".into(),
                enabled: true,
                start_minutes: 19 * 60,
                end_minutes: 7 * 60,
                playlist_name: "NightList".into(),
                folder_path: String::new(),
            },
        ];
        assert_eq!(
            resolve_active_schedule(&rules, 12 * 60).map(|r| r.name.as_str()),
            Some("Day")
        );
        assert_eq!(
            resolve_active_schedule(&rules, 23 * 60 + 30).map(|r| r.name.as_str()),
            Some("Night")
        );
        assert_eq!(
            resolve_active_schedule(&rules, 2 * 60).map(|r| r.name.as_str()),
            Some("Night")
        );
        let secs = seconds_until_next_schedule_change(
            &rules,
            LocalClock {
                minutes_since_midnight: 18 * 60 + 55,
                second: 20,
            },
        );
        assert_eq!(secs, Some(5 * 60 - 20));
    }

    #[test]
    fn monitor_override_prefers_connector_and_disabled_connector_masks_resolution() {
        let raw = r#"{
            "folder_path": "/global",
            "monitors": {
                "DP-1": {"enabled": true, "folder_path": "/by-connector", "interval_minutes": 5},
                "1920x1200": {"enabled": true, "folder_path": "/by-res", "interval_minutes": 10},
                "DP-2": {"enabled": false, "folder_path": "/disabled"}
            }
        }"#;
        let cfg = parse_config_str(raw).expect("valid config");
        let p1 = resolve_monitor_policy(&cfg, "DP-1", (1920, 1200), (1920, 1200), 12 * 60);
        assert_eq!(p1.folder_path, PathBuf::from("/by-connector"));
        assert_eq!(p1.interval_minutes, 5);

        // Disabled connector entry masks enabled resolution entry (matches Plasma main.qml:36-45).
        let p2 = resolve_monitor_policy(&cfg, "DP-2", (1920, 1200), (1920, 1200), 12 * 60);
        assert_eq!(p2.folder_path, PathBuf::from("/global"));
        assert_eq!(p2.interval_minutes, DEFAULT_INTERVAL_MINUTES);

        // Unlisted connector falls back to enabled resolution entry.
        let p3 = resolve_monitor_policy(&cfg, "DP-3", (1920, 1200), (1920, 1200), 12 * 60);
        assert_eq!(p3.folder_path, PathBuf::from("/by-res"));
        assert_eq!(p3.interval_minutes, 10);

        let p4 = resolve_monitor_policy(&cfg, "HDMI-1", (2560, 1440), (2560, 1440), 12 * 60);
        assert_eq!(p4.folder_path, PathBuf::from("/global"));
    }

    #[test]
    fn order_selector_wraps_sequentially_and_avoids_random_repeat() {
        let files = vec![
            PathBuf::from("a.png"),
            PathBuf::from("b.png"),
            PathBuf::from("c.png"),
        ];
        let mut seq = OrderSelector::new(42);
        let first = seq.next_attempt_order(&files, false, None);
        assert_eq!(first[0], 0);
        // Simulate index 0 failing and index 1 succeeding: next call must start at index 2.
        seq.record_chosen(1, files.len());
        assert_eq!(seq.next_attempt_order(&files, false, None)[0], 2);
        assert_eq!(seq.next_attempt_order(&files, false, None)[0], 0);

        let mut rnd = OrderSelector::new(12345);
        let mut prev = PathBuf::from("a.png");
        for _ in 0..20 {
            let order = rnd.next_attempt_order(&files, true, Some(&prev));
            assert_eq!(order.len(), 3);
            assert_ne!(files[order[0]], prev);
            prev = files[order[0]].clone();
        }
    }

    #[test]
    fn transition_fallback_warns_once_and_returns_crossfade() {
        let mut warned = HashSet::new();
        let t = TransitionConfig {
            kind_name: "spin_fade".into(),
            duration_ms: 500,
            easing: Easing::OutCubic,
            mode: "single".into(),
            pool: Vec::new(),
        };
        let (k1, d1, _) = t.resolve(&mut warned);
        assert_eq!(k1, TransitionKind::Crossfade);
        assert_eq!(d1, 500);
        assert!(warned.contains("spin_fade"));

        let cut = TransitionConfig {
            kind_name: "none".into(),
            duration_ms: 500,
            ..TransitionConfig::default()
        };
        assert_eq!(cut.resolve(&mut warned).0, TransitionKind::Cut);

        // Finding 12: cycle_pool starting with "crossfade" must still record & warn for unsupported items.
        let mut pool_warned = HashSet::new();
        let cycle = TransitionConfig {
            kind_name: "crossfade".into(),
            duration_ms: 650,
            easing: Easing::InOutCubic,
            mode: "cycle_pool".into(),
            pool: vec!["crossfade".into(), "wipe_right".into(), "slide_left".into()],
        };
        assert_eq!(cycle.resolve(&mut pool_warned).0, TransitionKind::Crossfade);
        assert!(pool_warned.contains("wipe_right"));
        assert!(pool_warned.contains("slide_left"));
        assert!(!pool_warned.contains("crossfade"));
    }

    #[test]
    fn glob_and_playlist_filtering_match_patterns_and_media_kind() {
        assert!(glob_match("dark*", "dark_forest.png"));
        assert!(glob_match("wall_?.jpg", "wall_1.jpg"));
        assert!(!glob_match("wall_?.jpg", "wall_12.jpg"));

        let dir = std::env::temp_dir().join(format!("shutterd-pl-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("mkdir");
        for name in [
            ".hidden.png",
            "dark_01.png",
            "light_02.jpg",
            "anim.gif",
            "notes.txt",
        ] {
            fs::write(dir.join(name), b"x").expect("write");
        }
        let mk_policy = |media_kind: &str| EffectivePolicy {
            folder_path: dir.clone(),
            playlist: Some(Playlist {
                name: "Night".into(),
                folder_path: String::new(),
                media_kind: media_kind.into(),
                include_pattern: "dark*, anim".into(),
                files: Vec::new(),
            }),
            interval_minutes: 15,
            random_order: false,
            fill_mode: FillMode::Crop,
            transition: TransitionConfig::default(),
            fallback_image: None,
        };
        let names_of = |found: Vec<PathBuf>| -> Vec<String> {
            found
                .iter()
                .filter_map(|p| p.file_name().map(|n| n.to_string_lossy().into_owned()))
                .collect()
        };

        // Finding 8: "images" must exclude .gif; "animated" includes .gif; "all" includes both.
        assert_eq!(
            names_of(candidates_for_policy(&mk_policy("images"))),
            vec!["dark_01.png"]
        );
        assert_eq!(
            names_of(candidates_for_policy(&mk_policy("animated"))),
            vec!["anim.gif"]
        );
        assert_eq!(
            names_of(candidates_for_policy(&mk_policy("all"))),
            vec!["anim.gif", "dark_01.png"]
        );
        let _ = fs::remove_dir_all(&dir);
    }
}
