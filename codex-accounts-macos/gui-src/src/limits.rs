// Запуск `codex-multi-auth limits --json --refresh` и оборонительный разбор квот.
//
// Известный формат (schemaVersion 1):
//   quota: { status, planType, primary: {usedPercent, windowMinutes, resetAtMs},
//            secondary: {usedPercent, windowMinutes, resetAtMs} }
// Но парсер не полагается на него: любые числа с ключами primary/secondary/
// weekly/window/percent/remaining/used собираются в общем виде.

use serde_json::Value;
use std::path::PathBuf;
use std::time::Duration;

use crate::util::{fmt_number, fmt_percent};

#[derive(Debug, Clone, Default)]
pub struct LimitsData {
    pub pinned_index: Option<i64>,
    pub mode: String,
    pub generated_at_ms: Option<f64>,
    /// Локальное время успешного получения ответа CLI (мс Unix).
    pub fetched_at_ms: Option<u64>,
    pub accounts: Vec<LimitsAccount>,
}

impl LimitsData {
    /// Время снимка данных в миллисекундах: generatedAt от CLI, иначе время получения.
    pub fn snapshot_at_ms(&self) -> Option<f64> {
        if let Some(ms) = self.generated_at_ms {
            if ms.is_finite() && ms > 0.0 {
                return Some(ms);
            }
        }
        self.fetched_at_ms.map(|ms| ms as f64)
    }

    /// Время снимка в секундах Unix (для пересчёта resetAfterSeconds).
    pub fn snapshot_at_secs(&self) -> Option<u64> {
        let ms = self.snapshot_at_ms()?;
        let secs = if ms > 1_000_000_000_000.0 {
            ms / 1000.0
        } else {
            ms
        };
        if secs > 1_000_000_000.0 {
            Some(secs as u64)
        } else {
            None
        }
    }
}

#[derive(Debug, Clone, Default)]
pub struct LimitsAccount {
    pub index: Option<usize>,
    pub label: String,
    pub current: bool,
    pub quota: Option<QuotaView>,
}

#[derive(Debug, Clone, Default)]
pub struct QuotaView {
    pub five_hour: Option<WindowView>,
    pub week: Option<WindowView>,
    pub extras: Vec<String>,
    pub status: Option<String>,
    pub error_code: Option<String>,
    pub error_message: Option<String>,
}

/// Явные признаки того, что сам аккаунт удалён/деактивирован/заблокирован
/// OpenAI. Сам по себе HTTP 401/403 (истёкший токен, регион, Cloudflare)
/// баном не считается.
const ACCOUNT_BAN_MARKERS: &[&str] = &[
    "account_deactivated",
    "deleted or deactivated",
    "account is deactivated",
    "account has been deactivated",
    "account has been deleted",
    "account is suspended",
    "account has been suspended",
    "account_suspended",
    "account was deactivated",
    "account was suspended",
    "account deactivated",
    "account suspended",
    "account_disabled",
    "account is disabled",
    "account has been disabled",
];

impl QuotaView {
    /// Аккаунт считается «заблокированным», только если в полях ошибки
    /// зонда есть явный признак деактивации/удаления аккаунта.
    pub fn is_banned(&self) -> bool {
        let mut texts: Vec<String> = Vec::new();
        if let Some(code) = self.error_code.as_deref() {
            texts.push(code.to_lowercase());
        }
        if let Some(message) = self.error_message.as_deref() {
            texts.push(message.to_lowercase());
        }
        texts.iter().any(|text| {
            ACCOUNT_BAN_MARKERS
                .iter()
                .any(|marker| text.contains(marker))
        })
    }
}

#[derive(Debug, Clone, Default)]
pub struct WindowView {
    pub used_percent: Option<f64>,
    pub remaining_percent: Option<f64>,
    pub remaining: Option<f64>,
    pub used: Option<f64>,
    pub limit: Option<f64>,
    pub reset_at: Option<f64>,
    pub reset_after_secs: Option<f64>,
    pub window_minutes: Option<f64>,
}

impl WindowView {
    pub fn used_percent_value(&self) -> Option<f64> {
        if let Some(v) = self.used_percent {
            return Some(v.max(0.0));
        }
        if let Some(v) = self.remaining_percent {
            return Some((100.0 - v).max(0.0));
        }
        if let (Some(used), Some(limit)) = (self.used, self.limit) {
            if limit > 0.0 {
                return Some((used / limit * 100.0).max(0.0));
            }
        }
        None
    }

    fn has_data(&self) -> bool {
        self.used_percent.is_some()
            || self.remaining_percent.is_some()
            || self.remaining.is_some()
            || self.used.is_some()
            || self.limit.is_some()
            || self.reset_at.is_some()
            || self.reset_after_secs.is_some()
    }

    #[allow(dead_code)]
    pub fn seconds_until_reset(&self, now_secs: u64) -> Option<i64> {
        self.seconds_until_reset_at(now_secs, None)
    }

    /// Секунды до сброса с учётом возраста снимка: resetAfterSeconds в ответе
    /// CLI отсчитывается от момента генерации данных, а не от текущего кадра.
    pub fn seconds_until_reset_at(&self, now_secs: u64, snapshot_secs: Option<u64>) -> Option<i64> {
        if let Some(after) = self.reset_after_secs {
            let elapsed = snapshot_secs
                .map(|snap| now_secs.saturating_sub(snap) as f64)
                .unwrap_or(0.0);
            return Some((after - elapsed).max(0.0) as i64);
        }
        let at = self.reset_at?;
        let at_secs = if at > 1_000_000_000_000.0 {
            at / 1000.0
        } else {
            at
        };
        let delta = at_secs as i64 - now_secs as i64;
        if delta > -86_400 && delta < 60 * 60 * 24 * 60 {
            Some(delta.max(0))
        } else {
            None
        }
    }

    /// Время сброса уже прошло (delta ≤ 0): окно обновляется, но кэш ещё
    /// держит старый процент (CLI перепрашивает аккаунт не чаще раза в
    /// несколько минут). В этом случае UI показывает «сброс идёт…» вместо
    /// мёртвого «0 с».
    #[allow(dead_code)]
    pub fn reset_passed(&self, now_secs: u64) -> bool {
        self.reset_passed_at(now_secs, None)
    }

    pub fn reset_passed_at(&self, now_secs: u64, snapshot_secs: Option<u64>) -> bool {
        if let Some(after) = self.reset_after_secs {
            // Без времени снимка нельзя понять, сколько прошло с генерации.
            let Some(snap) = snapshot_secs else {
                return false;
            };
            let elapsed = now_secs.saturating_sub(snap) as f64;
            return elapsed >= after && elapsed < 86_400.0;
        }
        match self.reset_at {
            Some(at) => {
                let at_secs = if at > 1_000_000_000_000.0 {
                    at / 1000.0
                } else {
                    at
                };
                let delta = at_secs as i64 - now_secs as i64;
                delta <= 0 && delta > -86_400
            }
            None => false,
        }
    }
}

/// Текст строки «сброс через …» для карточки лимита.
///
/// Если время сброса уже прошло, а кэш ещё держит старый процент (CLI
/// перепрашивает аккаунт не чаще раза в несколько минут), возвращаем
/// «сброс идёт…» вместо мёртвого «сброс через 0 с».
#[allow(dead_code)]
pub fn reset_display(window: Option<&WindowView>, now_secs: u64) -> Option<String> {
    reset_display_at(window, now_secs, None)
}

pub fn reset_display_at(
    window: Option<&WindowView>,
    now_secs: u64,
    snapshot_secs: Option<u64>,
) -> Option<String> {
    match window {
        Some(w) if w.reset_passed_at(now_secs, snapshot_secs) => Some("сброс идёт…".to_owned()),
        Some(w) => w
            .seconds_until_reset_at(now_secs, snapshot_secs)
            .map(|s| format!("сброс через {}", crate::util::duration_ru(s.max(0) as u64))),
        None => None,
    }
}

pub fn fetch_limits(refresh: bool) -> Result<LimitsData, String> {
    let mut args = vec!["limits", "--json"];
    if refresh {
        args.push("--refresh");
    }
    let stdout = crate::commands::run_codex(&args)?;
    let mut data = parse_limits(&stdout)?;
    data.fetched_at_ms = Some(crate::util::now_millis());
    Ok(data)
}

fn limits_lock_path() -> PathBuf {
    crate::storage::state_dir().join("limits.lock")
}

struct LimitsLock {
    path: PathBuf,
    token: String,
    #[cfg(unix)]
    dev: u64,
    #[cfg(unix)]
    ino: u64,
}

impl LimitsLock {
    /// Наш ли ещё файл: совпадают токен (вторая строка) и inode/dev на unix.
    /// Чужой lock (перехваченный или пересозданный) не удаляем.
    fn owns(&self) -> bool {
        let Ok(content) = std::fs::read_to_string(&self.path) else {
            return false;
        };
        if content.lines().nth(1).map(str::trim) != Some(self.token.as_str()) {
            return false;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            match std::fs::metadata(&self.path) {
                Ok(meta) if meta.dev() == self.dev && meta.ino() == self.ino => {}
                _ => return false,
            }
        }
        true
    }
}

impl Drop for LimitsLock {
    fn drop(&mut self) {
        if self.owns() {
            let _ = std::fs::remove_file(&self.path);
        }
    }
}

fn new_lock_token() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    static SEQ: AtomicU64 = AtomicU64::new(0);
    let seq = SEQ.fetch_add(1, Ordering::Relaxed);
    format!("{}-{}-{}", std::process::id(), crate::util::now_millis(), seq)
}

/// Защита от одновременного запуска нескольких опросов лимитов (в т.ч.
/// несколькими окнами GUI): lock-файл создаётся атомарно O_CREAT|O_EXCL.
fn acquire_limits_lock() -> Result<Option<LimitsLock>, String> {
    let path = limits_lock_path();
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|e| format!("не удалось создать {}: {e}", parent.display()))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o700));
        }
    }

    for attempt in 0..2 {
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        match options.open(&path) {
            Ok(mut file) => {
                use std::io::Write;
                let token = new_lock_token();
                let _ = write!(file, "{}\n{}", std::process::id(), token);
                let _ = file.flush();
                #[cfg(unix)]
                let (dev, ino) = {
                    use std::os::unix::fs::MetadataExt;
                    match file.metadata() {
                        Ok(meta) => (meta.dev(), meta.ino()),
                        Err(_) => (0, 0),
                    }
                };
                return Ok(Some(LimitsLock {
                    path,
                    token,
                    #[cfg(unix)]
                    dev,
                    #[cfg(unix)]
                    ino,
                }));
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                if attempt == 0 && lock_is_stale(&path) {
                    let _ = std::fs::remove_file(&path);
                    continue;
                }
                return Ok(None);
            }
            Err(e) => {
                return Err(format!("не удалось создать {}: {e}", path.display()));
            }
        }
    }
    Ok(None)
}

fn pid_is_alive(pid: u32) -> bool {
    #[cfg(target_os = "linux")]
    if std::path::Path::new("/proc").is_dir() {
        return std::path::Path::new(&format!("/proc/{pid}")).exists();
    }
    #[cfg(unix)]
    {
        let result = std::process::Command::new("kill")
            .arg("-0")
            .arg("--")
            .arg(pid.to_string())
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status();
        return result.map(|s| s.success()).unwrap_or(false);
    }
    #[cfg(not(unix))]
    {
        let _ = pid;
        true
    }
}

fn lock_is_stale(path: &std::path::Path) -> bool {
    let Ok(meta) = std::fs::metadata(path) else {
        return false;
    };
    let old = meta
        .modified()
        .ok()
        .and_then(|modified| modified.elapsed().ok())
        .map(|age| age > Duration::from_secs(300))
        .unwrap_or(false);
    // Если в lock записан PID и он жив — lock не устарел.
    if let Ok(content) = std::fs::read_to_string(path) {
        if let Some(pid) = content
            .lines()
            .next()
            .and_then(|line| line.trim().parse::<u32>().ok())
        {
            if pid_is_alive(pid) {
                return false;
            }
            return true;
        }
    }
    old
}

/// Как fetch_limits, но не запускает второй параллельный опрос: если lock
/// занят другим процессом, возвращает Ok(None).
pub fn fetch_limits_shared(refresh: bool) -> Result<Option<LimitsData>, String> {
    let Some(_guard) = acquire_limits_lock()? else {
        return Ok(None);
    };
    fetch_limits(refresh).map(Some)
}

fn extract_json(text: &str) -> Option<&str> {
    let start = text.find('{')?;
    let end = text.rfind('}')?;
    if end <= start {
        return None;
    }
    Some(&text[start..=end])
}

pub fn parse_limits(text: &str) -> Result<LimitsData, String> {
    let json_text =
        extract_json(text).ok_or_else(|| "ответ limits не содержит JSON".to_string())?;
    let value: Value = serde_json::from_str(json_text)
        .map_err(|e| format!("не удалось разобрать JSON от limits: {e}"))?;

    let map = match &value {
        Value::Object(map) => map,
        _ => return Err("неизвестный формат ответа limits".to_string()),
    };

    let mut data = LimitsData::default();

    if let Some(selection) = map.get("selection").and_then(Value::as_object) {
        data.pinned_index = selection.get("pinnedIndex").and_then(Value::as_i64);
    }
    data.mode = map
        .get("mode")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    data.generated_at_ms = map.get("generatedAt").and_then(Value::as_f64);

    if let Some(accounts) = map.get("accounts").and_then(Value::as_array) {
        for item in accounts {
            let Some(acc) = item.as_object() else {
                continue;
            };
            let index = acc.get("index").and_then(Value::as_u64).map(|v| v as usize);
            let label = acc
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let current = acc.get("current").and_then(Value::as_bool).unwrap_or(false);
            let quota = acc.get("quota").filter(|q| !q.is_null()).map(parse_quota);
            data.accounts.push(LimitsAccount {
                index,
                label,
                current,
                quota,
            });
        }
    }

    Ok(data)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum WindowKind {
    FiveHour,
    Week,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Metric {
    UsedPercent,
    RemainingPercent,
    Remaining,
    Used,
    Limit,
    ResetAt,
    ResetAfter,
    WindowMinutes,
    Skip,
}

fn classify_window(path: &str) -> Option<WindowKind> {
    let p = path.to_lowercase();
    if p.contains("primary")
        || p.contains("five_hour")
        || p.contains("fivehour")
        || p.contains("five-hour")
        || p.contains("5h")
        || p.contains("5_h")
        || p.contains("session")
    {
        return Some(WindowKind::FiveHour);
    }
    if p.contains("secondary") || p.contains("weekly") || p.contains("week") {
        return Some(WindowKind::Week);
    }
    if p.contains("hour") {
        return Some(WindowKind::FiveHour);
    }
    None
}

fn metric_of(path: &str) -> Metric {
    let key = path.rsplit('.').next().unwrap_or(path).to_lowercase();

    if key.contains("window") || key.contains("duration") || key.contains("minutes") {
        return Metric::WindowMinutes;
    }

    if key.contains("percent")
        || key.contains("pct")
        || key.contains("utilization")
        || key.contains("utilization")
        || key.contains("ratio")
        || key.contains("fraction")
    {
        if key.contains("remaining") || key.contains("left") || key.contains("available") {
            return Metric::RemainingPercent;
        }
        return Metric::UsedPercent;
    }

    if key.contains("reset") || key.contains("expire") {
        if key.contains("after")
            || key.contains("ttl")
            || key.contains("in_seconds")
            || key.contains("insecs")
            || key.contains("duration")
            || (key.contains("seconds") && !key.contains("_at"))
        {
            return Metric::ResetAfter;
        }
        return Metric::ResetAt;
    }

    if key.contains("remaining") || key.contains("left") || key.contains("available") {
        return Metric::Remaining;
    }
    if key.contains("used") {
        return Metric::Used;
    }
    if key.contains("limit") || key.contains("total") || key.contains("max") {
        return Metric::Limit;
    }
    if key.contains("updated")
        || key.contains("generated")
        || key.contains("status")
        || key.contains("plan")
        || key.contains("index")
        || key.contains("time")
        || key.ends_with("ms")
    {
        return Metric::Skip;
    }
    Metric::Skip
}

fn collect_numbers(value: &Value, path: &str, out: &mut Vec<(String, f64)>) {
    match value {
        Value::Number(number) => {
            if let Some(v) = number.as_f64() {
                out.push((path.to_string(), v));
            }
        }
        Value::String(text) => {
            let cleaned = text
                .trim()
                .replace('%', "")
                .replace(' ', "")
                .replace(',', ".");
            if !cleaned.is_empty() {
                if let Ok(v) = cleaned.parse::<f64>() {
                    out.push((path.to_string(), v));
                }
            }
        }
        Value::Object(map) => {
            for (key, sub) in map {
                let lowered = key.to_lowercase();
                let next = if path.is_empty() {
                    lowered
                } else {
                    format!("{path}.{lowered}")
                };
                collect_numbers(sub, &next, out);
            }
        }
        Value::Array(items) => {
            for (index, sub) in items.iter().enumerate() {
                let next = format!("{path}[{index}]");
                collect_numbers(sub, &next, out);
            }
        }
        _ => {}
    }
}

fn pretty_key(path: &str) -> String {
    path.rsplit('.')
        .next()
        .unwrap_or(path)
        .to_lowercase()
        .replace('_', " ")
}

fn apply_metric(window: &mut WindowView, metric: Metric, value: f64) {
    match metric {
        Metric::UsedPercent => {
            if window.used_percent.is_none() {
                window.used_percent = Some(value);
            }
        }
        Metric::RemainingPercent => {
            if window.remaining_percent.is_none() {
                window.remaining_percent = Some(value);
            }
        }
        Metric::Remaining => {
            if window.remaining.is_none() {
                window.remaining = Some(value);
            }
        }
        Metric::Used => {
            if window.used.is_none() {
                window.used = Some(value);
            }
        }
        Metric::Limit => {
            if window.limit.is_none() {
                window.limit = Some(value);
            }
        }
        Metric::ResetAt => {
            if window.reset_at.is_none() {
                window.reset_at = Some(value);
            }
        }
        Metric::ResetAfter => {
            if window.reset_after_secs.is_none() {
                window.reset_after_secs = Some(value);
            }
        }
        Metric::WindowMinutes => {
            if window.window_minutes.is_none() {
                window.window_minutes = Some(value);
            }
        }
        Metric::Skip => {}
    }
}

fn parse_window(value: &Value) -> WindowView {
    let mut leaves = Vec::new();
    collect_numbers(value, "", &mut leaves);
    let mut window = WindowView::default();
    for (path, number) in leaves {
        apply_metric(&mut window, metric_of(&path), number);
    }
    window
}

fn rebalance(quota: &mut QuotaView) {
    let mut five = quota.five_hour.take();
    let mut week = quota.week.take();

    if let Some(window) = &five {
        if window.window_minutes.map(|m| m >= 1440.0).unwrap_or(false) && week.is_none() {
            week = five.take();
        }
    }
    if let Some(window) = &week {
        if window
            .window_minutes
            .map(|m| m > 0.0 && m < 1440.0)
            .unwrap_or(false)
            && five.is_none()
        {
            five = week.take();
        }
    }

    quota.five_hour = five;
    quota.week = week;
}

/// Достаёт строки ошибки из значения ключа quota. Если это строка, кладёт её
/// в error_code или error_message в зависимости от ключа; если объект —
/// ищет вложенные code/errorCode/error_code и message/error/detail.
fn extract_error_strings(value: &Value, is_code_key: bool) -> (Option<String>, Option<String>) {
    let clean = |v: &Value| -> Option<String> {
        let s = v.as_str()?.trim();
        if s.is_empty() {
            None
        } else {
            Some(s.to_string())
        }
    };
    match value {
        Value::String(_) => {
            let Some(text) = clean(value) else {
                return (None, None);
            };
            if is_code_key {
                (Some(text), None)
            } else {
                (None, Some(text))
            }
        }
        Value::Object(map) => {
            let mut code = None;
            let mut message = None;
            for (key, sub) in map {
                let lowered = key.to_lowercase();
                if matches!(lowered.as_str(), "code" | "errorcode" | "error_code") {
                    if code.is_none() {
                        code = clean(sub);
                    }
                } else if matches!(
                    lowered.as_str(),
                    "message" | "error" | "detail" | "errormessage" | "error_message"
                ) {
                    if message.is_none() {
                        message = clean(sub);
                    }
                }
            }
            (code, message)
        }
        _ => (None, None),
    }
}

fn parse_quota(value: &Value) -> QuotaView {
    let mut quota = QuotaView::default();

    let map = match value {
        Value::Object(map) => map,
        Value::Number(number) => {
            if let Some(v) = number.as_f64() {
                quota.extras.push(format!("квота: {}", fmt_number(v)));
            }
            return quota;
        }
        _ => return quota,
    };

    let mut found_windows = false;
    for (key, sub) in map {
        let lowered = key.to_lowercase();
        if lowered == "status" {
            // CLI пишет статус числом (HTTP-код зонда: 200/429/403...),
            // но парсер терпит и строку.
            quota.status = sub
                .as_str()
                .map(str::to_string)
                .or_else(|| sub.as_i64().map(|n| n.to_string()));
            continue;
        }
        let is_code_key = matches!(lowered.as_str(), "errorcode" | "error_code" | "code");
        let is_message_key = matches!(
            lowered.as_str(),
            "error" | "message" | "errormessage" | "error_message" | "detail"
        );
        if is_code_key || is_message_key {
            let (code, message) = extract_error_strings(sub, is_code_key);
            if quota.error_code.is_none() {
                quota.error_code = code;
            }
            if quota.error_message.is_none() {
                quota.error_message = message;
            }
            continue;
        }
        if !sub.is_object() {
            continue;
        }
        let Some(kind) = classify_window(&lowered) else {
            continue;
        };
        let window = parse_window(sub);
        match kind {
            WindowKind::FiveHour => {
                if quota.five_hour.is_none() {
                    quota.five_hour = Some(window);
                    found_windows = true;
                }
            }
            WindowKind::Week => {
                if quota.week.is_none() {
                    quota.week = Some(window);
                    found_windows = true;
                }
            }
        }
    }

    if found_windows {
        rebalance(&mut quota);
        return quota;
    }

    // Неизвестная структура: ищем любые числа с подходящими именами ключей.
    let mut leaves = Vec::new();
    collect_numbers(value, "", &mut leaves);

    let mut five = WindowView::default();
    let mut week = WindowView::default();
    let mut extras = Vec::new();

    for (path, number) in leaves {
        let metric = metric_of(&path);
        match classify_window(&path) {
            Some(WindowKind::FiveHour) => apply_metric(&mut five, metric, number),
            Some(WindowKind::Week) => apply_metric(&mut week, metric, number),
            None => match metric {
                Metric::UsedPercent | Metric::RemainingPercent => {
                    extras.push(format!("{}: {}", pretty_key(&path), fmt_percent(number)))
                }
                Metric::Remaining | Metric::Used | Metric::Limit => {
                    extras.push(format!("{}: {}", pretty_key(&path), fmt_number(number)))
                }
                _ => {}
            },
        }
    }

    if five.has_data() {
        quota.five_hour = Some(five);
    }
    if week.has_data() {
        quota.week = Some(week);
    }
    extras.dedup();
    quota.extras = extras.into_iter().take(4).collect();
    rebalance(&mut quota);
    quota
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: u64 = 1_797_325_000;

    fn window(reset_at_ms: f64) -> WindowView {
        WindowView {
            used_percent: Some(100.0),
            reset_at: Some(reset_at_ms),
            window_minutes: Some(300.0),
            ..Default::default()
        }
    }

    #[test]
    fn reset_passed_when_time_is_past() {
        // Сброс был 60 секунд назад.
        let w = window((NOW as f64 - 60.0) * 1000.0);
        assert!(w.reset_passed(NOW));
    }

    #[test]
    fn reset_not_passed_when_time_is_future() {
        let w = window((NOW as f64 + 3600.0) * 1000.0);
        assert!(!w.reset_passed(NOW));
    }

    #[test]
    fn reset_passed_ignores_ancient() {
        // Давнее суток — не считаем «вот-вот сбросится».
        let w = window((NOW as f64 - 2.0 * 86_400.0) * 1000.0);
        assert!(!w.reset_passed(NOW));
    }

    #[test]
    fn display_says_reset_in_progress_when_passed() {
        let w = window((NOW as f64 - 30.0) * 1000.0);
        assert_eq!(
            reset_display(Some(&w), NOW).as_deref(),
            Some("сброс идёт…")
        );
    }

    #[test]
    fn display_shows_countdown_when_future() {
        let w = window((NOW as f64 + 600.0) * 1000.0);
        assert_eq!(
            reset_display(Some(&w), NOW).as_deref(),
            Some("сброс через 10 мин")
        );
    }

    #[test]
    fn display_none_without_window() {
        assert_eq!(reset_display(None, NOW), None);
    }

    #[test]
    fn reset_after_secs_recalculated_from_snapshot_time() {
        let w = WindowView {
            used_percent: Some(50.0),
            reset_after_secs: Some(600.0),
            ..Default::default()
        };
        // Снимок сделан 100 секунд назад: осталось 500 секунд.
        assert_eq!(w.seconds_until_reset_at(NOW, Some(NOW - 100)), Some(500));
        assert!(!w.reset_passed_at(NOW, Some(NOW - 100)));
        assert_eq!(
            reset_display_at(Some(&w), NOW, Some(NOW - 100)).as_deref(),
            Some("сброс через 8 мин")
        );
        // Снимок старше самого resetAfterSeconds: сброс уже идёт.
        assert!(w.reset_passed_at(NOW, Some(NOW - 700)));
        assert_eq!(
            reset_display_at(Some(&w), NOW, Some(NOW - 700)).as_deref(),
            Some("сброс идёт…")
        );
    }

    fn test_lock(name: &str, content: &str) -> PathBuf {
        let path = std::env::temp_dir().join(format!(
            "codex_limits_{name}_{}_{}.lock",
            std::process::id(),
            crate::util::now_millis()
        ));
        let _ = std::fs::remove_file(&path);
        std::fs::write(&path, content).unwrap();
        path
    }

    #[test]
    fn limits_lock_removes_only_own_file() {
        let path = test_lock("own", &format!("{}\nmy-token\n", std::process::id()));
        #[cfg(unix)]
        let (dev, ino) = {
            use std::os::unix::fs::MetadataExt;
            let meta = std::fs::metadata(&path).unwrap();
            (meta.dev(), meta.ino())
        };
        let lock = LimitsLock {
            path: path.clone(),
            token: "my-token".to_string(),
            #[cfg(unix)]
            dev,
            #[cfg(unix)]
            ino,
        };
        // Файл перехвачен другим владельцем (токен другой, inode тот же).
        std::fs::write(&path, format!("{}\nother-token\n", std::process::id())).unwrap();
        drop(lock);
        assert!(path.exists(), "чужой lock удалять нельзя");
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn lock_is_stale_by_dead_pid() {
        let path = test_lock("stale", "999999999\nx\n");
        assert!(lock_is_stale(&path));
        let _ = std::fs::remove_file(&path);

        let path = test_lock("alive", &format!("{}\nx\n", std::process::id()));
        assert!(!lock_is_stale(&path));
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn status_401_alone_is_not_ban() {
        let quota = parse_quota(&serde_json::json!({"status": 401}));
        assert_eq!(quota.status.as_deref(), Some("401"));
        assert!(!quota.is_banned());
    }

    #[test]
    fn status_403_without_error_is_not_ban() {
        let quota = parse_quota(&serde_json::json!({"status": 403}));
        assert!(!quota.is_banned());
    }

    #[test]
    fn region_error_403_is_not_ban() {
        let quota = parse_quota(&serde_json::json!({
            "status": 403,
            "error": {"code": "unsupported_country_region_territory"}
        }));
        assert_eq!(
            quota.error_code.as_deref(),
            Some("unsupported_country_region_territory")
        );
        assert!(!quota.is_banned());
    }

    #[test]
    fn account_deactivated_code_is_ban() {
        let quota = parse_quota(&serde_json::json!({
            "status": 401,
            "error": {"code": "account_deactivated", "message": "Account deactivated."}
        }));
        assert_eq!(quota.error_code.as_deref(), Some("account_deactivated"));
        assert!(quota.is_banned());
    }

    #[test]
    fn deleted_or_deactivated_message_is_ban() {
        let quota = parse_quota(&serde_json::json!({
            "status": 403,
            "error": {
                "message": "You do not have an account because it has been deleted or deactivated"
            }
        }));
        assert_eq!(
            quota.error_message.as_deref(),
            Some("You do not have an account because it has been deleted or deactivated")
        );
        assert!(quota.is_banned());
    }

    #[test]
    fn parse_limits_reads_top_level_error_fields() {
        let json = r#"{
            "accounts": [
                {"index": 0, "label": "a@b.c", "current": true,
                 "quota": {"status": 401, "error_code": "account_suspended"}},
                {"index": 1, "label": "d@e.f", "current": false,
                 "quota": {"status": 401, "message": "token expired"}}
            ]
        }"#;
        let data = parse_limits(json).unwrap();
        assert!(data.accounts[0].quota.as_ref().unwrap().is_banned());
        assert_eq!(
            data.accounts[0].quota.as_ref().unwrap().error_code.as_deref(),
            Some("account_suspended")
        );
        assert!(!data.accounts[1].quota.as_ref().unwrap().is_banned());
    }

    #[test]
    fn snapshot_time_prefers_generated_at_then_fetched() {
        let mut data = LimitsData {
            generated_at_ms: Some(1_797_325_000_000.0),
            fetched_at_ms: Some(1_797_325_100_000),
            ..Default::default()
        };
        assert_eq!(data.snapshot_at_secs(), Some(NOW));
        data.generated_at_ms = None;
        assert_eq!(data.snapshot_at_secs(), Some(NOW + 100));
    }
}
