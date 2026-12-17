// Чтение пула аккаунтов codex-multi-auth и файла accounts.txt.

use serde::Deserialize;
use std::fs;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

pub fn home_dir() -> PathBuf {
    std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
}

/// Приватный каталог состояния GUI: логи входов, lock-файл лимитов.
pub fn state_dir() -> PathBuf {
    if let Some(xdg) = std::env::var_os("XDG_STATE_HOME").filter(|v| !v.is_empty()) {
        PathBuf::from(xdg).join("codex-accounts")
    } else {
        home_dir().join(".local").join("state").join("codex-accounts")
    }
}

/// Атомарная запись: временный файл в той же директории, fsync и rename.
/// При любой ошибке старый файл остаётся нетронутым, временный удаляется.
fn write_atomic(path: &Path, bytes: &[u8]) -> Result<(), String> {
    use std::io::Write;

    static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let file_name = path.file_name().ok_or_else(|| {
        format!(
            "не удалось записать {}: некорректный путь",
            path.display()
        )
    })?;
    let name = file_name.to_string_lossy();
    let pid = std::process::id();

    let (tmp_path, mut file) = loop {
        let counter = TEMP_COUNTER.fetch_add(1, Ordering::Relaxed);
        let tmp_path = parent.join(format!(".{name}.tmp-{pid}-{counter}"));
        let mut options = fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        match options.open(&tmp_path) {
            Ok(file) => break (tmp_path, file),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => {
                return Err(format!("не удалось записать {}: {e}", path.display()));
            }
        }
    };

    let write_result = (|| -> std::io::Result<()> {
        file.write_all(bytes)?;
        file.sync_all()?;
        Ok(())
    })();
    if let Err(e) = write_result {
        drop(file);
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("не удалось записать {}: {e}", path.display()));
    }
    drop(file);

    if let Err(e) = fs::rename(&tmp_path, path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("не удалось записать {}: {e}", path.display()));
    }

    #[cfg(unix)]
    {
        if let Ok(dir) = fs::File::open(parent) {
            let _ = dir.sync_all();
        }
    }
    Ok(())
}

pub fn normalize_email(email: &str) -> String {
    email.trim().to_lowercase()
}

/// Имя для файлов-меток аккаунта: часть email до `@`, недопустимые символы
/// (всё кроме `A-Za-z0-9._-`) заменяются на `_`, подряд идущие — одним `_`,
/// результат обрезается до 60 символов; пустое имя -> `account`.
/// Должно совпадать с `_safe_name` в auto-login.py.
pub fn safe_account_name(email: &str) -> String {
    let local = email.split('@').next().unwrap_or("");
    let mut out = String::new();
    let mut in_bad = false;
    for ch in local.chars() {
        let valid = ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-');
        if valid {
            out.push(ch);
            in_bad = false;
        } else if !in_bad {
            out.push('_');
            in_bad = true;
        }
    }
    out.truncate(60);
    if out.is_empty() {
        "account".to_string()
    } else {
        out
    }
}

fn deactivated_marker_in(dir: &Path, email: &str) -> PathBuf {
    dir.join(format!("deactivated-{}.json", safe_account_name(email)))
}

/// Путь к файлу-метке «аккаунт удалён/деактивирован OpenAI».
/// None — пустой email.
pub fn deactivated_marker(email: &str) -> Option<PathBuf> {
    let email = email.trim();
    if email.is_empty() {
        return None;
    }
    Some(deactivated_marker_in(&state_dir(), email))
}

fn is_account_deactivated_in(dir: &Path, email: &str) -> bool {
    !email.trim().is_empty() && deactivated_marker_in(dir, email).is_file()
}

/// Есть ли метка: аккаунт удалён/деактивирован OpenAI, повторный вход бесполезен.
pub fn is_account_deactivated(email: &str) -> bool {
    let email = email.trim();
    if email.is_empty() {
        return false;
    }
    deactivated_marker_in(&state_dir(), email).is_file()
}

fn delete_deactivated_marker_in(dir: &Path, email: &str) -> Result<bool, String> {
    let email = email.trim();
    if email.is_empty() {
        return Ok(false);
    }
    let marker = deactivated_marker_in(dir, email);
    match fs::remove_file(&marker) {
        Ok(()) => Ok(true),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(format!("не удалось удалить {}: {e}", marker.display())),
    }
}

/// Удаляет метку «аккаунт удалён/деактивирован OpenAI». false — метки не было.
pub fn delete_deactivated_marker(email: &str) -> Result<bool, String> {
    delete_deactivated_marker_in(&state_dir(), email)
}

/// Удаляет привязку email -> прокси из account-proxies.json, сохраняя остальные
/// ключи (включая `_comment`). false — файла нет или привязки не было.
pub fn remove_account_proxy_binding(path: &Path, email: &str) -> Result<bool, String> {
    let bytes = match fs::read(path) {
        Ok(bytes) => bytes,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(format!("не удалось прочитать {}: {e}", path.display())),
    };
    let mut value: serde_json::Value = serde_json::from_slice(strip_bom(&bytes))
        .map_err(|e| format!("ошибка JSON в {}: {e}", path.display()))?;
    let Some(map) = value.as_object_mut() else {
        return Err(format!("ожидался JSON-объект в {}", path.display()));
    };
    let target = normalize_email(email);
    let key = map
        .keys()
        .find(|k| normalize_email(k) == target)
        .cloned();
    let Some(key) = key else {
        return Ok(false);
    };
    map.remove(&key);
    let text = serde_json::to_string_pretty(&value)
        .map_err(|e| format!("ошибка сериализации: {e}"))?;
    write_atomic(path, text.as_bytes())?;
    Ok(true)
}

#[derive(Debug, Clone)]
pub struct PoolAccount {
    pub email: String,
    pub label: String,
    pub enabled: bool,
    pub account_id: Option<String>,
    pub last_used_ms: Option<f64>,
    pub auth_invalidated_at: Option<f64>,
    pub auth_invalidation_error_code: Option<String>,
    pub cooldown_reason: Option<String>,
    /// Время окончания кулдауна из пул-файла (хранится для полноты разбора).
    #[allow(dead_code)]
    pub cooling_down_until: Option<f64>,
}

impl PoolAccount {
    /// Вход в аккаунт истёк и требует повторной активации через auto-login.
    /// Признаки из пул-файла: отметка инвалидации, код ошибки инвалидации
    /// или причина кулдауна «auth-failure». Отсутствующие/null поля — false.
    pub fn is_login_expired(&self) -> bool {
        if self
            .auth_invalidated_at
            .map_or(false, |v| v.is_finite() && v > 0.0)
        {
            return true;
        }
        if self
            .auth_invalidation_error_code
            .as_deref()
            .map(str::trim)
            .map_or(false, |s| !s.is_empty())
        {
            return true;
        }
        if self
            .cooldown_reason
            .as_deref()
            .map(str::trim)
            .map_or(false, |s| s.eq_ignore_ascii_case("auth-failure"))
        {
            return true;
        }
        false
    }
}

#[derive(Debug, Clone, Default)]
pub struct PoolData {
    pub accounts: Vec<PoolAccount>,
    /// Устаревший индекс из пул-файла: GUI его не использует для метки «Активный»
    /// (только реальный lastAccountId роутера), поле оставлено для тестов/совместимости.
    #[allow(dead_code)]
    pub active_index: Option<usize>,
}

/// Суммарный расход токенов по журналу usage-ledger.jsonl.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct UsageSummary {
    pub total_tokens: u64,
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub cached_input_tokens: u64,
    pub reasoning_tokens: u64,
    pub requests: u64,
}

fn token_field(tokens: &serde_json::Map<String, serde_json::Value>, key: &str) -> u64 {
    match tokens.get(key) {
        Some(serde_json::Value::Number(n)) => n
            .as_u64()
            .or_else(|| {
                n.as_f64()
                    .filter(|f| f.is_finite() && *f >= 0.0)
                    .map(|f| f as u64)
            })
            .unwrap_or(0),
        Some(serde_json::Value::String(s)) => s.trim().parse::<u64>().unwrap_or(0),
        _ => 0,
    }
}

/// Читает JSONL-журнал использования построчно и суммирует токены.
/// None — файла нет или он не читается; битые строки и записи без `tokens`
/// пропускаются. `requests` — число валидных строк, где есть объект `tokens`.
pub fn load_usage_summary(path: &Path) -> Option<UsageSummary> {
    let file = fs::File::open(path).ok()?;
    let reader = BufReader::new(file);
    let mut summary = UsageSummary::default();
    for line in reader.lines().map_while(Result::ok) {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let Ok(value) = serde_json::from_str::<serde_json::Value>(line) else {
            continue;
        };
        let Some(tokens) = value.get("tokens").and_then(|v| v.as_object()) else {
            continue;
        };
        summary.requests = summary.requests.saturating_add(1);
        summary.total_tokens = summary
            .total_tokens
            .saturating_add(token_field(tokens, "totalTokens"));
        summary.input_tokens = summary
            .input_tokens
            .saturating_add(token_field(tokens, "inputTokens"));
        summary.output_tokens = summary
            .output_tokens
            .saturating_add(token_field(tokens, "outputTokens"));
        summary.cached_input_tokens = summary
            .cached_input_tokens
            .saturating_add(token_field(tokens, "cachedInputTokens"));
        summary.reasoning_tokens = summary
            .reasoning_tokens
            .saturating_add(token_field(tokens, "reasoningTokens"));
    }
    Some(summary)
}

#[derive(Debug, Clone, Default)]
pub struct UserAccount {
    pub email: String,
    pub password: String,
    pub secret: String,
    pub phone: String,
}

fn default_true() -> bool {
    true
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct PoolFileRaw {
    #[serde(default)]
    accounts: Vec<PoolAccountRaw>,
    #[serde(default)]
    active_index: Option<f64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct PoolAccountRaw {
    #[serde(default)]
    email: Option<String>,
    #[serde(default)]
    account_label: Option<String>,
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default)]
    account_id: Option<String>,
    #[serde(default)]
    last_used: Option<f64>,
    #[serde(default)]
    auth_invalidated_at: Option<f64>,
    #[serde(default)]
    auth_invalidation_error_code: Option<String>,
    #[serde(default)]
    cooldown_reason: Option<String>,
    #[serde(default)]
    cooling_down_until: Option<f64>,
}

fn strip_bom(bytes: &[u8]) -> &[u8] {
    bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(bytes)
}

pub fn load_pool(path: &Path) -> Result<PoolData, String> {
    let bytes =
        fs::read(path).map_err(|e| format!("не удалось прочитать {}: {e}", path.display()))?;
    let raw: PoolFileRaw = serde_json::from_slice(strip_bom(&bytes))
        .map_err(|e| format!("ошибка JSON в {}: {e}", path.display()))?;

    let accounts = raw
        .accounts
        .into_iter()
        .map(|a| PoolAccount {
            email: a.email.unwrap_or_default().trim().to_string(),
            label: a.account_label.unwrap_or_default(),
            enabled: a.enabled,
            account_id: a.account_id,
            last_used_ms: a.last_used,
            auth_invalidated_at: a.auth_invalidated_at,
            auth_invalidation_error_code: a.auth_invalidation_error_code,
            cooldown_reason: a.cooldown_reason,
            cooling_down_until: a.cooling_down_until,
        })
        .collect();

    let active_index = raw
        .active_index
        .filter(|v| v.is_finite() && *v >= 0.0)
        .map(|v| v as usize);

    Ok(PoolData {
        accounts,
        active_index,
    })
}

/// Строгое чтение статуса роутера: Err — файла нет, он не читается или битый JSON;
/// Ok(None) — файл валиден, но активного аккаунта в нём нет (поле отсутствует,
/// null или пустая строка). Ok(Some(id)) — активный аккаунт.
pub fn read_router_active_account_id_checked(path: &Path) -> Result<Option<String>, String> {
    let bytes = fs::read(path)
        .map_err(|e| format!("не удалось прочитать {}: {e}", path.display()))?;
    let text = String::from_utf8_lossy(&bytes);
    let text = text.strip_prefix('\u{feff}').unwrap_or(&text);
    let value: serde_json::Value = serde_json::from_str(text)
        .map_err(|e| format!("ошибка JSON в {}: {e}", path.display()))?;
    let id = value
        .get("lastAccountId")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    Ok(id)
}

/// Читает статус роутера и возвращает lastAccountId — аккаунт, который реально
/// обслуживает запросы прямо сейчас. Файл пишет сам роутер на каждый запрос.
pub fn read_router_active_account_id(path: &Path) -> Option<String> {
    read_router_active_account_id_checked(path).ok().flatten()
}

pub fn load_user_accounts(path: &Path) -> Result<Vec<UserAccount>, String> {
    if !path.exists() {
        return Ok(Vec::new());
    }
    let bytes =
        fs::read(path).map_err(|e| format!("не удалось прочитать {}: {e}", path.display()))?;
    let text = String::from_utf8_lossy(&bytes);
    let text = text.strip_prefix('\u{feff}').unwrap_or(&text);

    let mut accounts = Vec::new();
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let parts: Vec<&str> = line.split('|').map(str::trim).collect();
        if parts.len() < 3 || parts[0].is_empty() {
            continue;
        }
        accounts.push(UserAccount {
            email: parts[0].to_string(),
            password: parts[1].to_string(),
            secret: parts[2].to_string(),
            phone: parts.get(3).map(|s| s.to_string()).unwrap_or_default(),
        });
    }
    Ok(accounts)
}

fn read_lines(path: &Path) -> Result<Vec<String>, String> {
    if !path.exists() {
        return Ok(Vec::new());
    }
    let bytes =
        fs::read(path).map_err(|e| format!("не удалось прочитать {}: {e}", path.display()))?;
    let text = String::from_utf8_lossy(&bytes).into_owned();
    let text = text.strip_prefix('\u{feff}').unwrap_or(&text);
    Ok(text.lines().map(|l| l.trim_end().to_string()).collect())
}

fn write_lines(path: &Path, lines: &[String]) -> Result<(), String> {
    let mut end = lines.len();
    while end > 0 && lines[end - 1].trim().is_empty() {
        end -= 1;
    }

    let mut content = lines[..end].join("\r\n");
    content.push_str("\r\n");
    let mut bytes = Vec::with_capacity(content.len() + 3);
    bytes.extend_from_slice(&[0xEF, 0xBB, 0xBF]);
    bytes.extend_from_slice(content.as_bytes());

    write_atomic(path, &bytes)
}

fn format_line(account: &UserAccount) -> String {
    let email = account.email.trim();
    let secret = account.secret.trim();
    let password = account.password.trim();
    let phone = account.phone.trim();
    if phone.is_empty() {
        format!("{email} | {password} | {secret}")
    } else {
        format!("{email} | {password} | {secret} | {phone}")
    }
}

/// Вычленяет email из произвольного фрагмента текста (окружение '@' по «словесным»
/// символам). Мусор вокруг email (номера строк, подписи) отбрасывается сам.
fn extract_email(fragment: &str) -> Option<String> {
    let at = fragment.find('@')?;
    let b = fragment.as_bytes();
    let is_local = |c: u8| c.is_ascii_alphanumeric() || c == b'.' || c == b'_' || c == b'%' || c == b'+' || c == b'-';
    let mut start = at;
    while start > 0 && is_local(b[start - 1]) {
        start -= 1;
    }
    let mut end = at + 1;
    while end < b.len() && (b[end].is_ascii_alphanumeric() || b[end] == b'.' || b[end] == b'-') {
        end += 1;
    }
    let email = fragment[start..end].trim_end_matches('.');
    let (local, domain) = email.rsplit_once('@')?;
    if local.is_empty() || local.len() > 64 {
        return None;
    }
    let dot = domain.rfind('.')?;
    if dot == 0 || domain.len() - dot - 1 < 2 {
        return None; // нужен домен с TLD из двух+ символов
    }
    Some(email.to_string())
}

/// Разбирает одну строку произвольного вида. Поддерживает:
/// - "email | пароль | totp-секрет [| телефон]" (мусор до email в первой части отбрасывается);
/// - строку без '|': email ищется внутри, остальное (через пробел/двоеточие) — пароль/секрет.
fn parse_account_line(line: &str) -> Option<UserAccount> {
    if line.contains('|') {
        let parts: Vec<&str> = line
            .split('|')
            .map(str::trim)
            .filter(|p| !p.is_empty())
            .collect();
        let idx = parts.iter().position(|p| extract_email(p).is_some())?;
        let email = extract_email(parts[idx])?;
        return Some(UserAccount {
            email,
            password: parts.get(idx + 1).copied().unwrap_or("").to_string(),
            secret: parts.get(idx + 2).copied().unwrap_or("").to_string(),
            phone: parts.get(idx + 3).copied().unwrap_or("").to_string(),
        });
    }
    let email = extract_email(line)?;
    let after = line
        .split_once(&email)
        .map(|(_, rest)| rest)
        .unwrap_or("");
    let after = after.trim_start_matches(|c: char| c == ':' || c == '=' || c == ',' || c == ' ' || c == '\t');
    let mut tokens = after
        .split(|c: char| c == ' ' || c == '\t' || c == ':' || c == ',' || c == ';')
        .filter(|t| !t.is_empty());
    Some(UserAccount {
        email,
        password: tokens.next().unwrap_or("").to_string(),
        secret: tokens.next().unwrap_or("").to_string(),
        phone: String::new(),
    })
}

/// Вычленяет все аккаунты из текста любого вида (письмо о покупке, дамп и т.п.).
/// Пустые строки и комментарии пропускаются; дубликаты email схлопываются.
pub fn parse_accounts_text(text: &str) -> Vec<UserAccount> {
    let mut accounts: Vec<UserAccount> = Vec::new();
    let mut seen: Vec<String> = Vec::new();
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some(account) = parse_account_line(line) {
            let key = normalize_email(&account.email);
            if !seen.contains(&key) {
                seen.push(key);
                accounts.push(account);
            }
        }
    }
    accounts
}

/// Нормализованный email строки; None для пустых строк и комментариев.
fn line_email(line: &str) -> Option<String> {
    let trimmed = line.trim();
    if trimmed.is_empty() || trimmed.starts_with('#') {
        return None;
    }
    let first = trimmed.split('|').next().unwrap_or("").trim();
    if first.is_empty() {
        return None;
    }
    Some(normalize_email(first))
}

/// Дописывает строку в accounts.txt или заменяет существующую с тем же email.
/// Возвращает true, если строка была заменена.
pub fn save_user_account(path: &Path, account: &UserAccount) -> Result<bool, String> {
    let mut lines = read_lines(path)?;
    let new_line = format_line(account);
    let email = normalize_email(&account.email);

    let mut replaced = false;
    for line in lines.iter_mut() {
        if line_email(line).as_deref() == Some(email.as_str()) {
            *line = new_line.clone();
            replaced = true;
            break;
        }
    }
    if !replaced {
        lines.push(new_line);
    }

    write_lines(path, &lines)?;
    Ok(replaced)
}

/// Массовое сохранение за одну атомарную запись: сначала применяем все строки
/// в памяти, затем один раз пишем файл. Возвращает (добавлено, обновлено).
pub fn save_user_accounts(
    path: &Path,
    accounts: &[UserAccount],
) -> Result<(usize, usize), String> {
    if accounts.is_empty() {
        return Ok((0, 0));
    }
    let mut lines = read_lines(path)?;
    let mut added = 0usize;
    let mut updated = 0usize;

    for account in accounts {
        let new_line = format_line(account);
        let email = normalize_email(&account.email);
        let replaced = lines
            .iter_mut()
            .find(|line| line_email(line).as_deref() == Some(email.as_str()));
        match replaced {
            Some(line) => {
                *line = new_line;
                updated += 1;
            }
            None => {
                lines.push(new_line);
                added += 1;
            }
        }
    }

    write_lines(path, &lines)?;
    Ok((added, updated))
}

/// Заменяет строку с original_email на месте; если её нет - дописывает в конец.
pub fn update_user_account(
    path: &Path,
    original_email: &str,
    account: &UserAccount,
) -> Result<(), String> {
    let mut lines = read_lines(path)?;
    let original = normalize_email(original_email);
    let new_email = normalize_email(&account.email);
    let new_line = format_line(account);

    let index = lines
        .iter()
        .position(|l| line_email(l).as_deref() == Some(original.as_str()));

    match index {
        Some(index) => {
            if new_email != original
                && lines
                    .iter()
                    .enumerate()
                    .any(|(i, l)| i != index && line_email(l).as_deref() == Some(new_email.as_str()))
            {
                return Err(format!(
                    "аккаунт {} уже есть в accounts.txt",
                    account.email.trim()
                ));
            }
            lines[index] = new_line;
        }
        None => lines.push(new_line),
    }

    write_lines(path, &lines)
}

/// Удаляет строку с указанным email. false - строки не было, файл не переписывается.
pub fn delete_user_account(path: &Path, email: &str) -> Result<bool, String> {
    let mut lines = read_lines(path)?;
    let target = normalize_email(email);
    let before = lines.len();
    lines.retain(|l| line_email(l).as_deref() != Some(target.as_str()));
    if lines.len() == before {
        return Ok(false);
    }

    write_lines(path, &lines)?;
    Ok(true)
}

/// Записывает пул обратно (pretty-JSON), не трогая остальные поля файла.
fn write_pool(path: &Path, value: &serde_json::Value) -> Result<(), String> {
    let text =
        serde_json::to_string_pretty(value).map_err(|e| format!("ошибка сериализации: {e}"))?;
    write_atomic(path, text.as_bytes())
}

fn pool_accounts_mut(value: &mut serde_json::Value) -> Result<&mut Vec<serde_json::Value>, String> {
    value
        .get_mut("accounts")
        .and_then(|a| a.as_array_mut())
        .ok_or_else(|| "в пул-файле нет массива accounts".to_string())
}

/// Удаляет аккаунт из пула по email, сохраняя все остальные поля файла.
/// Возвращает удалённую запись целиком — для кнопки «Вернуть». None - не нашли.
pub fn remove_pool_account(path: &Path, email: &str) -> Result<Option<serde_json::Value>, String> {
    let bytes =
        fs::read(path).map_err(|e| format!("не удалось прочитать {}: {e}", path.display()))?;
    let mut value: serde_json::Value = serde_json::from_slice(strip_bom(&bytes))
        .map_err(|e| format!("ошибка JSON в {}: {e}", path.display()))?;

    let target = normalize_email(email);
    let accounts = pool_accounts_mut(&mut value)?;
    let pos = accounts.iter().position(|a| {
        a.get("email")
            .and_then(|e| e.as_str())
            .map(|e| normalize_email(e) == target)
            .unwrap_or(false)
    });
    let Some(pos) = pos else {
        return Ok(None);
    };
    let removed = accounts.remove(pos);
    let new_len = value
        .get("accounts")
        .and_then(|a| a.as_array())
        .map(|a| a.len())
        .unwrap_or(0);

    // Индексы: удалённый элемент сдвигает только те, что правее него.
    // Если индекс указывал ровно на удалённый, он остаётся тем же числом —
    // на его место встаёт следующий элемент; в конце массив обрезается clamp-ом.
    if let Some(active_index) = value.get_mut("activeIndex") {
        adjust_pool_index_value(active_index, pos, new_len);
    }
    if let Some(families) = value.get_mut("activeIndexByFamily") {
        match families {
            serde_json::Value::Object(map) => {
                for index_value in map.values_mut() {
                    adjust_pool_index_value(index_value, pos, new_len);
                }
            }
            serde_json::Value::Array(list) => {
                for index_value in list.iter_mut() {
                    adjust_pool_index_value(index_value, pos, new_len);
                }
            }
            _ => {}
        }
    }

    write_pool(path, &value)?;
    Ok(Some(removed))
}

/// Сдвигает индекс аккаунта после удаления позиции `removed_pos` при новой длине
/// `new_len`, сохраняя целочисленный/дробный вид JSON-числа и игнорируя мусор.
fn adjust_pool_index_value(value: &mut serde_json::Value, removed_pos: usize, new_len: usize) {
    let Some(raw) = value.as_f64() else {
        return;
    };
    if !raw.is_finite() || raw < 0.0 {
        return;
    }
    let index = raw as usize;
    let adjusted = if index > removed_pos {
        index - 1
    } else {
        index
    };
    let clamped = if new_len == 0 {
        0
    } else {
        adjusted.min(new_len - 1)
    };
    let was_integer = value.is_i64() || value.is_u64();
    *value = if was_integer {
        serde_json::json!(clamped)
    } else {
        serde_json::json!(clamped as f64)
    };
}

/// Возвращает запись в пул (для «Вернуть» после удаления): дописывает в конец.
pub fn restore_pool_account(path: &Path, account: &serde_json::Value) -> Result<(), String> {
    let bytes =
        fs::read(path).map_err(|e| format!("не удалось прочитать {}: {e}", path.display()))?;
    let mut value: serde_json::Value = serde_json::from_slice(strip_bom(&bytes))
        .map_err(|e| format!("ошибка JSON в {}: {e}", path.display()))?;

    pool_accounts_mut(&mut value)?.push(account.clone());
    write_pool(path, &value)
}

#[cfg(test)]
#[path = "storage_tests.rs"]
mod tests;
