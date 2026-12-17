// Проверка состояния системы, починка и переключение версий Codex:
// запуск вспомогательных Python-скриптов рядом с GUI и разбор их JSON.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

use eframe::egui::Color32;
use serde_json::Value;

use crate::theme;

const HEALTH_TIMEOUT: Duration = Duration::from_secs(90);
const REPAIR_TIMEOUT: Duration = Duration::from_secs(180);
const VERSION_TIMEOUT: Duration = Duration::from_secs(60);
const BACKUP_TIMEOUT: Duration = Duration::from_secs(120);
const RESTORE_TIMEOUT: Duration = Duration::from_secs(180);
const DIAGNOSTICS_TIMEOUT: Duration = Duration::from_secs(120);

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Level {
    Ok,
    Warn,
    Fail,
}

impl Level {
    pub fn parse(text: &str) -> Option<Level> {
        match text.trim().to_lowercase().as_str() {
            "ok" | "success" | "good" => Some(Level::Ok),
            "warn" | "warning" => Some(Level::Warn),
            "fail" | "error" | "bad" | "critical" => Some(Level::Fail),
            _ => None,
        }
    }

    fn rank(self) -> u8 {
        match self {
            Level::Ok => 0,
            Level::Warn => 1,
            Level::Fail => 2,
        }
    }

    /// Более тревожный из двух уровней.
    pub fn worst(self, other: Level) -> Level {
        if other.rank() > self.rank() {
            other
        } else {
            self
        }
    }

    pub fn color(self) -> Color32 {
        match self {
            Level::Ok => theme::ACTIVE,
            Level::Warn => theme::NOT_IN_POOL,
            Level::Fail => theme::ERROR,
        }
    }
}

#[derive(Clone, Debug)]
pub struct HealthItem {
    pub id: String,
    pub title: String,
    pub ok: bool,
    pub level: Level,
    pub detail: String,
}

#[derive(Clone, Debug)]
pub struct VersionOption {
    pub id: String,
    pub label: String,
    pub version: String,
    pub active: bool,
    pub available: bool,
}

#[derive(Clone, Debug)]
pub struct VersionInfo {
    pub current: String,
    pub current_version: String,
    pub versions: Vec<VersionOption>,
}

impl VersionInfo {
    pub fn active_version(&self) -> String {
        if !self.current_version.is_empty() {
            return self.current_version.clone();
        }
        self.versions
            .iter()
            .find(|v| v.active)
            .map(|v| v.version.clone())
            .unwrap_or_default()
    }

    /// Идентификатор текущей версии (current из ответа, иначе активная запись).
    pub fn current_id(&self) -> String {
        if !self.current.trim().is_empty() {
            return self.current.clone();
        }
        self.versions
            .iter()
            .find(|v| v.active)
            .map(|v| v.id.clone())
            .unwrap_or_default()
    }

    /// Есть ли на диске текущая версия (бинарник).
    pub fn current_available(&self) -> bool {
        let current_id = self.current_id();
        if !current_id.is_empty() {
            if let Some(entry) = self.versions.iter().find(|v| v.id == current_id) {
                return entry.available;
            }
        }
        if let Some(entry) = self.versions.iter().find(|v| v.active) {
            return entry.available;
        }
        false
    }

    /// Версия, на которую можно переключиться: другая доступная; а если текущая
    /// недоступна — любая доступная.
    pub fn switch_target(&self) -> Option<&VersionOption> {
        let current_id = self.current_id();
        if let Some(other) = self
            .versions
            .iter()
            .find(|v| v.available && v.id != current_id)
        {
            return Some(other);
        }
        if !self.current_available() {
            return self.versions.iter().find(|v| v.available);
        }
        None
    }

    /// Другая доступная версия (не активная).
    pub fn other_available(&self) -> Option<&VersionOption> {
        self.switch_target()
    }

    #[allow(dead_code)]
    pub fn available_count(&self) -> usize {
        self.versions.iter().filter(|v| v.available).count()
    }
}

#[derive(Clone, Debug, Default)]
pub struct QuotaInfo {
    pub updated_at_ms: Option<u64>,
    pub age_min: Option<f64>,
    pub stale: bool,
    pub all_exhausted: bool,
    pub accounts: usize,
}

#[derive(Clone, Debug)]
pub struct HealthStatus {
    pub checked_at_ms: u64,
    pub ok: bool,
    pub summary: String,
    pub items: Vec<HealthItem>,
    pub version: Option<VersionInfo>,
    pub quota: Option<QuotaInfo>,
}

impl HealthStatus {
    pub fn item(&self, id: &str) -> Option<&HealthItem> {
        self.items.iter().find(|item| item.id == id)
    }
}

#[derive(Clone, Debug)]
pub struct RepairStep {
    pub ok: bool,
    pub text: String,
}

#[derive(Clone, Debug)]
pub struct RepairResult {
    pub ok: bool,
    pub steps: Vec<RepairStep>,
    pub message: String,
    pub status: Option<HealthStatus>,
}

#[derive(Clone, Debug)]
pub struct VersionSwitchResult {
    pub ok: bool,
    pub current: String,
    pub message: String,
}

#[derive(Clone, Debug)]
pub struct BackupResult {
    pub ok: bool,
    pub path: String,
    pub size: u64,
    /// Время создания из ответа скрипта (хранится для полноты контракта).
    #[allow(dead_code)]
    pub created_at_ms: u64,
    pub message: String,
}

#[derive(Clone, Debug)]
pub struct BackupEntry {
    pub path: String,
    pub name: String,
    pub size: u64,
    pub mtime_ms: u64,
    pub created_ms: u64,
    pub label: String,
}

#[derive(Clone, Debug, Default)]
pub struct BackupList {
    pub ok: bool,
    pub backups: Vec<BackupEntry>,
    pub message: String,
}

#[derive(Clone, Debug)]
pub struct RestoreResult {
    pub ok: bool,
    pub path: String,
    pub restored: Vec<String>,
    pub safety_backup: Option<String>,
    pub steps: Vec<RepairStep>,
    pub message: String,
}

#[derive(Clone, Debug)]
pub struct DiagnosticExport {
    pub ok: bool,
    pub path: String,
    pub name: String,
    pub size: u64,
    pub message: String,
}

// ---------- разбор JSON ----------

fn parse_object(text: &str) -> Result<Value, String> {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return Err("пустой ответ скрипта".to_string());
    }
    if let Ok(value) = serde_json::from_str::<Value>(trimmed) {
        return Ok(value);
    }
    // Терпимость к предупреждениям/логам вокруг JSON-объекта.
    if let (Some(start), Some(end)) = (trimmed.find('{'), trimmed.rfind('}')) {
        if end > start {
            if let Ok(value) = serde_json::from_str::<Value>(&trimmed[start..=end]) {
                return Ok(value);
            }
        }
    }
    Err(format!(
        "не удалось разобрать JSON: {}",
        crate::util::first_line(trimmed, 160)
    ))
}

fn parse_version_value(value: &Value) -> Option<VersionInfo> {
    let obj = value.as_object()?;
    let current = obj
        .get("current")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let mut versions: Vec<VersionOption> = Vec::new();
    if let Some(list) = obj.get("versions").and_then(Value::as_array) {
        for entry in list {
            let Some(item) = entry.as_object() else {
                continue;
            };
            let id = item
                .get("id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            if id.is_empty() {
                continue;
            }
            let version = item
                .get("version")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let label = item
                .get("label")
                .and_then(Value::as_str)
                .map(str::to_string)
                .unwrap_or_else(|| {
                    if version.is_empty() {
                        id.clone()
                    } else {
                        version.clone()
                    }
                });
            let active = item
                .get("active")
                .and_then(Value::as_bool)
                .unwrap_or(!current.is_empty() && id == current);
            let available = item
                .get("available")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            versions.push(VersionOption {
                id,
                label,
                version,
                active,
                available,
            });
        }
    }
    let current_version = obj
        .get("current_version")
        .and_then(Value::as_str)
        .map(str::to_string)
        .filter(|s| !s.is_empty())
        .or_else(|| {
            versions
                .iter()
                .find(|v| v.active)
                .map(|v| v.version.clone())
        })
        .unwrap_or_default();
    Some(VersionInfo {
        current,
        current_version,
        versions,
    })
}

fn parse_quota_value(value: &Value) -> Option<QuotaInfo> {
    let obj = value.as_object()?;
    let updated_at_ms = match obj.get("updated_at_ms") {
        Some(Value::Number(n)) => n.as_u64().or_else(|| n.as_f64().map(|f| f.max(0.0) as u64)),
        Some(Value::String(s)) => s.trim().parse::<u64>().ok(),
        _ => None,
    };
    let age_min = obj.get("age_min").and_then(|v| {
        v.as_f64()
            .or_else(|| v.as_u64().map(|u| u as f64))
            .filter(|f| f.is_finite())
    });
    Some(QuotaInfo {
        updated_at_ms,
        age_min,
        stale: obj.get("stale").and_then(Value::as_bool).unwrap_or(false),
        all_exhausted: obj
            .get("all_exhausted")
            .and_then(Value::as_bool)
            .unwrap_or(false),
        accounts: obj
            .get("accounts")
            .and_then(Value::as_u64)
            .unwrap_or(0) as usize,
    })
}

fn parse_item_value(value: &Value) -> Option<HealthItem> {
    let obj = value.as_object()?;
    let id = obj
        .get("id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    if id.is_empty() {
        return None;
    }
    let ok = obj.get("ok").and_then(Value::as_bool).unwrap_or(false);
    let level = obj
        .get("level")
        .and_then(Value::as_str)
        .and_then(Level::parse)
        .unwrap_or(if ok { Level::Ok } else { Level::Fail });
    let title = obj
        .get("title")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .map(str::to_string)
        .unwrap_or_else(|| id.clone());
    let detail = obj
        .get("detail")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    Some(HealthItem {
        id,
        title,
        ok,
        level,
        detail,
    })
}

fn parse_status_value(value: &Value) -> Result<HealthStatus, String> {
    let obj = value
        .as_object()
        .ok_or_else(|| "ответ не является JSON-объектом".to_string())?;
    let checked_at_ms = match obj.get("checked_at_ms") {
        Some(Value::Number(n)) => n
            .as_u64()
            .or_else(|| n.as_f64().map(|f| f.max(0.0) as u64))
            .unwrap_or(0),
        Some(Value::String(s)) => s.trim().parse::<u64>().unwrap_or(0),
        _ => 0,
    };
    let ok = obj.get("ok").and_then(Value::as_bool).unwrap_or(false);
    let summary = obj
        .get("summary")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let items = obj
        .get("items")
        .and_then(Value::as_array)
        .map(|list| list.iter().filter_map(parse_item_value).collect())
        .unwrap_or_default();
    let version = obj
        .get("version")
        .filter(|v| v.is_object())
        .and_then(parse_version_value);
    let quota = obj
        .get("quota")
        .filter(|v| v.is_object())
        .and_then(parse_quota_value);
    Ok(HealthStatus {
        checked_at_ms,
        ok,
        summary,
        items,
        version,
        quota,
    })
}

pub fn parse_health_status(text: &str) -> Result<HealthStatus, String> {
    let value = parse_object(text)?;
    parse_status_value(&value)
}

pub fn parse_version_status(text: &str) -> Result<VersionInfo, String> {
    let value = parse_object(text)?;
    parse_version_value(&value).ok_or_else(|| "в ответе нет данных о версиях".to_string())
}

fn parse_steps(value: Option<&Value>) -> Vec<RepairStep> {
    value
        .and_then(Value::as_array)
        .map(|list| {
            list.iter()
                .filter_map(|entry| {
                    let step = entry.as_object()?;
                    let ok = step.get("ok").and_then(Value::as_bool).unwrap_or(false);
                    let text = step
                        .get("text")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string();
                    let text = if text.is_empty() {
                        if ok {
                            "готово".to_string()
                        } else {
                            "ошибка".to_string()
                        }
                    } else {
                        text
                    };
                    Some(RepairStep { ok, text })
                })
                .collect()
        })
        .unwrap_or_default()
}

fn non_negative_u64(value: Option<&Value>) -> u64 {
    match value {
        Some(Value::Number(n)) => n
            .as_u64()
            .or_else(|| {
                n.as_f64()
                    .filter(|f| f.is_finite() && *f >= 0.0)
                    .map(|f| f as u64)
            })
            .unwrap_or(0),
        Some(Value::String(s)) => s.trim().parse::<u64>().unwrap_or(0),
        _ => 0,
    }
}

fn string_or_empty(value: Option<&Value>) -> String {
    value
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string()
}

pub fn parse_repair_result(text: &str) -> Result<RepairResult, String> {
    let value = parse_object(text)?;
    let obj = value
        .as_object()
        .ok_or_else(|| "ответ не является JSON-объектом".to_string())?;
    let ok = obj.get("ok").and_then(Value::as_bool).unwrap_or(false);
    let message = string_or_empty(obj.get("message"));
    let steps = parse_steps(obj.get("steps"));
    let status = obj
        .get("status")
        .filter(|v| v.is_object())
        .and_then(|v| parse_status_value(v).ok());
    Ok(RepairResult {
        ok,
        steps,
        message,
        status,
    })
}

pub fn parse_backup_result(text: &str) -> Result<BackupResult, String> {
    let value = parse_object(text)?;
    let obj = value
        .as_object()
        .ok_or_else(|| "ответ не является JSON-объектом".to_string())?;
    Ok(BackupResult {
        ok: obj.get("ok").and_then(Value::as_bool).unwrap_or(false),
        path: string_or_empty(obj.get("path")),
        size: non_negative_u64(obj.get("size")),
        created_at_ms: non_negative_u64(obj.get("created_at_ms")),
        message: string_or_empty(obj.get("message")),
    })
}

pub fn parse_backup_list(text: &str) -> Result<BackupList, String> {
    let value = parse_object(text)?;
    let obj = value
        .as_object()
        .ok_or_else(|| "ответ не является JSON-объектом".to_string())?;
    let mut backups = Vec::new();
    if let Some(list) = obj.get("backups").and_then(Value::as_array) {
        for entry in list {
            let Some(item) = entry.as_object() else {
                continue;
            };
            let path = string_or_empty(item.get("path"));
            if path.is_empty() {
                continue;
            }
            let mut name = string_or_empty(item.get("name"));
            if name.is_empty() {
                name = Path::new(&path)
                    .file_name()
                    .map(|n| n.to_string_lossy().to_string())
                    .unwrap_or_default();
            }
            let mut label = string_or_empty(item.get("label"));
            if label.is_empty() {
                label = if !name.is_empty() {
                    name.clone()
                } else {
                    path.clone()
                };
            }
            backups.push(BackupEntry {
                path,
                name,
                size: non_negative_u64(item.get("size")),
                mtime_ms: non_negative_u64(item.get("mtime_ms")),
                created_ms: non_negative_u64(item.get("created_ms")),
                label,
            });
        }
    }
    Ok(BackupList {
        ok: obj.get("ok").and_then(Value::as_bool).unwrap_or(false),
        backups,
        message: string_or_empty(obj.get("message")),
    })
}

pub fn parse_restore_result(text: &str) -> Result<RestoreResult, String> {
    let value = parse_object(text)?;
    let obj = value
        .as_object()
        .ok_or_else(|| "ответ не является JSON-объектом".to_string())?;
    let restored = obj
        .get("restored")
        .and_then(Value::as_array)
        .map(|list| {
            list.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default();
    let safety_backup = obj
        .get("safety_backup")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    Ok(RestoreResult {
        ok: obj.get("ok").and_then(Value::as_bool).unwrap_or(false),
        path: string_or_empty(obj.get("path")),
        restored,
        safety_backup,
        steps: parse_steps(obj.get("steps")),
        message: string_or_empty(obj.get("message")),
    })
}

pub fn parse_diagnostic_export(text: &str) -> Result<DiagnosticExport, String> {
    let value = parse_object(text)?;
    let obj = value
        .as_object()
        .ok_or_else(|| "ответ не является JSON-объектом".to_string())?;
    Ok(DiagnosticExport {
        ok: obj.get("ok").and_then(Value::as_bool).unwrap_or(false),
        path: string_or_empty(obj.get("path")),
        name: string_or_empty(obj.get("name")),
        size: non_negative_u64(obj.get("size")),
        message: string_or_empty(obj.get("message")),
    })
}

pub fn parse_version_switch_result(text: &str) -> Result<VersionSwitchResult, String> {
    let value = parse_object(text)?;
    let obj = value
        .as_object()
        .ok_or_else(|| "ответ не является JSON-объектом".to_string())?;
    Ok(VersionSwitchResult {
        ok: obj.get("ok").and_then(Value::as_bool).unwrap_or(false),
        current: obj
            .get("current")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        message: obj
            .get("message")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
    })
}

// ---------- запуск скриптов ----------

/// Папка скриптов: CODEX_ACCOUNTS_DIR, иначе стандартная папка проекта
/// (~/Documents/project/codex-accounts, важно для .app на macOS), иначе каталог
/// бинарника, иначе рабочий каталог.
pub fn script_dir() -> PathBuf {
    if let Some(dir) = std::env::var_os("CODEX_ACCOUNTS_DIR") {
        if !dir.is_empty() {
            return PathBuf::from(dir);
        }
    }
    #[cfg(not(windows))]
    {
        if let Ok(home) = std::env::var("HOME") {
            let default_dir = PathBuf::from(home).join("Documents/project/codex-accounts");
            if default_dir.join("health-check.py").is_file() {
                return default_dir;
            }
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            if parent.join("health-check.py").is_file() {
                return parent.to_path_buf();
            }
        }
    }
    #[cfg(not(windows))]
    {
        if let Ok(home) = std::env::var("HOME") {
            let default_dir = PathBuf::from(home).join("Documents/project/codex-accounts");
            if default_dir.is_dir() {
                return default_dir;
            }
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            return parent.to_path_buf();
        }
    }
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

#[cfg(not(windows))]
fn python_works(candidate: &str) -> bool {
    Command::new(candidate)
        .args(["-c", "import sys"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

#[cfg(not(windows))]
fn resolve_python() -> PathBuf {
    // На macOS /usr/bin/python3 может быть заглушкой Command Line Tools,
    // поэтому проверяем, что интерпретатор реально запускается.
    if let Some(explicit) = std::env::var_os("CODEX_PYTHON") {
        if !explicit.is_empty() {
            let candidate = PathBuf::from(explicit);
            if candidate.is_file() && python_works(&candidate.to_string_lossy()) {
                return candidate;
            }
        }
    }
    let mut candidates: Vec<String> = Vec::new();
    if let Ok(home) = std::env::var("HOME") {
        candidates.push(format!("{home}/.local/bin/python3"));
    }
    candidates.push("/opt/homebrew/bin/python3".to_string());
    candidates.push("/usr/local/bin/python3".to_string());
    candidates.push("python3".to_string());
    candidates.push("/usr/bin/python3".to_string());
    for cand in candidates {
        if (cand == "python3" || Path::new(&cand).is_file()) && python_works(&cand) {
            return PathBuf::from(cand);
        }
    }
    PathBuf::from("python3")
}

fn python_command() -> Command {
    #[cfg(windows)]
    {
        Command::new("py")
    }
    #[cfg(not(windows))]
    {
        Command::new(resolve_python())
    }
}

struct RawOutput {
    stdout: String,
    stderr: String,
    code: Option<i32>,
}

fn run_script_raw(script: &str, args: &[&str], timeout: Duration) -> Result<RawOutput, String> {
    let dir = script_dir();
    let path = dir.join(script);
    if !path.is_file() {
        return Err(format!(
            "не найден {script} (ожидался в {})",
            dir.display()
        ));
    }
    let mut cmd = python_command();
    cmd.arg(&path)
        .args(args)
        .current_dir(&dir)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    // Своя группа процессов, чтобы при таймауте убить и потомков скрипта.
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("не удалось запустить {script}: {e}"))?;

    let (status, stdout_bytes, stderr_bytes) =
        crate::commands::wait_captured_process(&mut child, timeout, script, "не завершился")?;
    let read = |bytes: Vec<u8>| String::from_utf8_lossy(&bytes).trim().to_string();
    Ok(RawOutput {
        stdout: read(stdout_bytes),
        stderr: read(stderr_bytes),
        code: status.code(),
    })
}

fn script_error(script: &str, raw: &RawOutput, parse_error: String) -> String {
    let detail = if !raw.stderr.is_empty() {
        crate::util::first_line(&raw.stderr, 240)
    } else if !raw.stdout.is_empty() {
        crate::util::first_line(&raw.stdout, 240)
    } else {
        match raw.code {
            Some(code) => format!("код возврата {code}"),
            None => "процесс завершился без кода возврата".to_string(),
        }
    };
    format!("{script}: {parse_error} ({detail})")
}

pub fn fetch_health() -> Result<HealthStatus, String> {
    let raw = run_script_raw("health-check.py", &["--json"], HEALTH_TIMEOUT)?;
    parse_health_status(&raw.stdout).map_err(|e| script_error("health-check.py", &raw, e))
}

pub fn fetch_repair() -> Result<RepairResult, String> {
    let raw = run_script_raw(
        "health-check.py",
        &["--repair", "--json"],
        REPAIR_TIMEOUT,
    )?;
    parse_repair_result(&raw.stdout).map_err(|e| script_error("health-check.py", &raw, e))
}

pub fn fetch_version_status() -> Result<VersionInfo, String> {
    let raw = run_script_raw("version-switch.py", &["--status"], VERSION_TIMEOUT)?;
    parse_version_status(&raw.stdout).map_err(|e| script_error("version-switch.py", &raw, e))
}

pub fn switch_version(target: &str) -> Result<VersionSwitchResult, String> {
    if target != "old" && target != "new" {
        return Err(format!("неизвестная версия: {target}"));
    }
    let raw = run_script_raw(
        "version-switch.py",
        &["--set", target],
        VERSION_TIMEOUT,
    )?;
    parse_version_switch_result(&raw.stdout).map_err(|e| script_error("version-switch.py", &raw, e))
}

pub fn create_backup() -> Result<BackupResult, String> {
    let raw = run_script_raw("backup.py", &["--backup"], BACKUP_TIMEOUT)?;
    parse_backup_result(&raw.stdout).map_err(|e| script_error("backup.py", &raw, e))
}

pub fn list_backups() -> Result<BackupList, String> {
    let raw = run_script_raw("backup.py", &["--list"], BACKUP_TIMEOUT)?;
    parse_backup_list(&raw.stdout).map_err(|e| script_error("backup.py", &raw, e))
}

pub fn restore_backup(path: &str) -> Result<RestoreResult, String> {
    let path = path.trim();
    if path.is_empty() {
        return Err("не указан путь к резервной копии".to_string());
    }
    let raw = run_script_raw("backup.py", &["--restore", path], RESTORE_TIMEOUT)?;
    parse_restore_result(&raw.stdout).map_err(|e| script_error("backup.py", &raw, e))
}

pub fn export_diagnostics() -> Result<DiagnosticExport, String> {
    let raw = run_script_raw("diagnostics.py", &["--export"], DIAGNOSTICS_TIMEOUT)?;
    parse_diagnostic_export(&raw.stdout).map_err(|e| script_error("diagnostics.py", &raw, e))
}

#[cfg(test)]
mod tests {
    use super::*;

    const STATUS_JSON: &str = r#"{
        "checked_at_ms": 1760000000000,
        "ok": true,
        "summary": "Всё в порядке",
        "items": [
            {"id":"relay","title":"Прокси","ok":true,"level":"ok","detail":"прокси отвечает"},
            {"id":"internet","title":"Интернет","ok":false,"level":"warn","detail":"медленно"},
            {"id":"router","title":"Роутер","ok":true,"level":"ok","detail":""},
            {"id":"limits","title":"Лимиты","ok":true,"level":"ok","detail":"свежие"},
            {"id":"disk","title":"Диск","ok":true,"level":"ok","detail":"12 ГБ свободно"}
        ],
        "version": {
            "current":"old",
            "current_version":"26.1209.41427",
            "versions":[
                {"id":"old","label":"Рабочая 26.1209.41427","version":"26.1209.41427","active":true,"available":true},
                {"id":"new","label":"Новая 26.1212.32238","version":"26.1212.32238","active":false,"available":true}
            ]
        },
        "quota": {"updated_at_ms":1760000000000,"age_min":5,"stale":false,"all_exhausted":false,"accounts":3}
    }"#;

    #[test]
    fn parse_status_contract() {
        let status = parse_health_status(STATUS_JSON).expect("статус должен разобраться");
        assert!(status.ok);
        assert_eq!(status.summary, "Всё в порядке");
        assert_eq!(status.items.len(), 5);
        assert_eq!(status.item("relay").unwrap().level, Level::Ok);
        assert_eq!(status.item("internet").unwrap().level, Level::Warn);
        let version = status.version.as_ref().unwrap();
        assert_eq!(version.current_version, "26.1209.41427");
        assert_eq!(version.other_available().unwrap().id, "new");
        assert_eq!(version.available_count(), 2);
        let quota = status.quota.as_ref().unwrap();
        assert_eq!(quota.age_min, Some(5.0));
        assert_eq!(quota.accounts, 3);
    }

    #[test]
    fn parse_status_tolerates_wrapper_lines_and_missing_fields() {
        let text = format!("warning: что-то\n{}\nконец", STATUS_JSON);
        let status = parse_health_status(&text).unwrap();
        assert_eq!(status.items.len(), 5);

        let minimal = parse_health_status(r#"{"ok":false,"items":[{"id":"relay","level":"fail"}]}"#)
            .unwrap();
        assert!(!minimal.ok);
        assert!(minimal.version.is_none());
        assert!(minimal.quota.is_none());
        let item = &minimal.items[0];
        assert_eq!(item.title, "relay");
        assert_eq!(item.level, Level::Fail);
        assert_eq!(item.detail, "");
        assert!(parse_health_status("not json").is_err());
    }

    #[test]
    fn parse_repair_contract() {
        let text = r#"{
            "ok": false,
            "steps": [
                {"ok": true, "text": "Роутер перезапущен"},
                {"ok": false, "text": "Прокси не отвечает"}
            ],
            "message": "Починено частично",
            "status": {"ok": false, "summary": "Есть проблемы", "items": []}
        }"#;
        let result = parse_repair_result(text).unwrap();
        assert!(!result.ok);
        assert_eq!(result.message, "Починено частично");
        assert_eq!(result.steps.len(), 2);
        assert!(result.steps[0].ok);
        assert!(!result.steps[1].ok);
        assert_eq!(result.status.as_ref().unwrap().summary, "Есть проблемы");
    }

    #[test]
    fn parse_version_switch_and_status() {
        let switched = parse_version_switch_result(
            r#"{"ok":true,"current":"new","message":"Готово, Codex перезапущен"}"#,
        )
        .unwrap();
        assert!(switched.ok);
        assert_eq!(switched.current, "new");
        assert_eq!(switched.message, "Готово, Codex перезапущен");

        let info = parse_version_status(
            r#"{"current":"new","current_version":"26.1212.32238","versions":[
                {"id":"old","version":"26.1209.41427","active":false,"available":true},
                {"id":"new","version":"26.1212.32238","active":true,"available":true}
            ]}"#,
        )
        .unwrap();
        assert_eq!(info.active_version(), "26.1212.32238");
        assert_eq!(info.other_available().unwrap().id, "old");
    }

    #[test]
    fn version_switch_target_handles_unavailable_current() {
        let parse = |json: &str| parse_version_status(json).unwrap();

        // Текущая версия недоступна (нет бинарника), другая доступна — переключаться можно.
        let info = parse(
            r#"{"current":"old","versions":[
                {"id":"old","version":"1","active":true,"available":false},
                {"id":"new","version":"2","active":false,"available":true}
            ]}"#,
        );
        assert!(!info.current_available());
        assert_eq!(info.switch_target().unwrap().id, "new");

        // Обычный случай: обе доступны, цель — другая.
        let info = parse(
            r#"{"current":"old","versions":[
                {"id":"old","version":"1","active":true,"available":true},
                {"id":"new","version":"2","active":false,"available":true}
            ]}"#,
        );
        assert!(info.current_available());
        assert_eq!(info.switch_target().unwrap().id, "new");

        // Только текущая доступна — переключаться некуда.
        let info = parse(
            r#"{"current":"old","versions":[
                {"id":"old","version":"1","active":true,"available":true},
                {"id":"new","version":"2","active":false,"available":false}
            ]}"#,
        );
        assert!(info.switch_target().is_none());

        // Текущей записи нет в списке, но другая доступна — цель есть.
        let info = parse(
            r#"{"current":"old","versions":[
                {"id":"new","version":"2","active":false,"available":true}
            ]}"#,
        );
        assert!(!info.current_available());
        assert_eq!(info.switch_target().unwrap().id, "new");
    }

    #[test]
    fn parse_backup_contracts() {
        let created = parse_backup_result(
            r#"{"ok":true,"path":"/tmp/backups/codex-2026-12-16.zip","size":2048,"created_at_ms":1760000000000,"message":"Копия создана"}"#,
        )
        .unwrap();
        assert!(created.ok);
        assert_eq!(created.path, "/tmp/backups/codex-2026-12-16.zip");
        assert_eq!(created.size, 2048);
        assert_eq!(created.created_at_ms, 1760000000000);
        assert_eq!(created.message, "Копия создана");

        let list = parse_backup_list(
            r#"{"ok":true,"backups":[
                {"path":"/tmp/a.zip","name":"a.zip","size":1024,"mtime_ms":10,"created_ms":5,"label":"16.12.2026 18:00"},
                {"path":"/tmp/b.zip"},
                {"name":"без пути"}
            ]}"#,
        )
        .unwrap();
        assert!(list.ok);
        assert_eq!(list.backups.len(), 2);
        assert_eq!(list.backups[0].label, "16.12.2026 18:00");
        assert_eq!(list.backups[0].size, 1024);
        assert_eq!(list.backups[1].name, "b.zip");
        assert_eq!(list.backups[1].label, "b.zip");

        let restore = parse_restore_result(
            r#"{"ok":false,"path":"/tmp/a.zip","restored":["accounts.json","auth.json"],
                "safety_backup":"/tmp/safety.zip",
                "steps":[{"ok":true,"text":"Файлы распакованы"},{"ok":false,"text":"Сервис не перезапущен"}],
                "message":"Восстановлено частично"}"#,
        )
        .unwrap();
        assert!(!restore.ok);
        assert_eq!(restore.restored, vec!["accounts.json", "auth.json"]);
        assert_eq!(restore.safety_backup.as_deref(), Some("/tmp/safety.zip"));
        assert_eq!(restore.steps.len(), 2);
        assert!(restore.steps[0].ok);
        assert!(!restore.steps[1].ok);
        assert_eq!(restore.message, "Восстановлено частично");
        assert!(parse_backup_result("{}").unwrap().path.is_empty());
        assert!(parse_backup_list("not json").is_err());
    }

    #[test]
    fn parse_diagnostics_contract() {
        let export = parse_diagnostic_export(
            r#"{"ok":true,"path":"/tmp/reports/report.zip","name":"report.zip","size":4096,"message":"Отчёт готов"}"#,
        )
        .unwrap();
        assert!(export.ok);
        assert_eq!(export.path, "/tmp/reports/report.zip");
        assert_eq!(export.name, "report.zip");
        assert_eq!(export.size, 4096);
        assert_eq!(export.message, "Отчёт готов");
        let minimal = parse_diagnostic_export(r#"{"ok":false}"#).unwrap();
        assert!(!minimal.ok);
        assert!(minimal.path.is_empty());
        assert!(parse_diagnostic_export("broken").is_err());
    }

    #[test]
    fn level_worst_and_color_mapping() {
        assert_eq!(Level::Ok.worst(Level::Warn), Level::Warn);
        assert_eq!(Level::Fail.worst(Level::Ok), Level::Fail);
        assert_eq!(Level::Warn.worst(Level::Warn), Level::Warn);
        assert_eq!(Level::Ok.color(), theme::ACTIVE);
        assert_eq!(Level::Warn.color(), theme::NOT_IN_POOL);
        assert_eq!(Level::Fail.color(), theme::ERROR);
    }
}
