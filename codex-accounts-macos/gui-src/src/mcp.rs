// Реестр MCP-серверов и запуск помощника mcp-manage.py.

use std::collections::BTreeMap;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use serde_json::{json, Map, Value};

pub const MCP_MANAGE_SCRIPT: &str = "mcp-manage.py";
pub const MCP_REGISTRY_VERSION: u64 = 1;
pub const MCP_HELPER_TIMEOUT: Duration = Duration::from_secs(45);
const MCP_NAME_MAX_LEN: usize = 48;

/// Путь к реестру MCP-серверов: CODEX_MCP_SERVERS_CONFIG или
/// ~/.config/codex-accounts/mcp-servers.json.
pub fn registry_path() -> PathBuf {
    if let Some(path) = std::env::var_os("CODEX_MCP_SERVERS_CONFIG") {
        if !path.is_empty() {
            return PathBuf::from(path);
        }
    }
    crate::storage::home_dir()
        .join(".config")
        .join("codex-accounts")
        .join("mcp-servers.json")
}

/// Реестр MCP-серверов. Корневой JSON сохраняется целиком, чтобы не терять
/// незнакомые поля верхнего уровня и отдельных серверов.
#[derive(Clone, Debug, PartialEq)]
pub struct Registry {
    root: Value,
}

impl Default for Registry {
    fn default() -> Self {
        Self::empty()
    }
}

impl Registry {
    pub fn empty() -> Self {
        Self {
            root: json!({
                "version": MCP_REGISTRY_VERSION,
                "servers": [],
            }),
        }
    }

    fn normalize(mut root: Value) -> Result<Self, String> {
        let Some(obj) = root.as_object_mut() else {
            return Err("корень реестра MCP должен быть JSON-объектом".to_string());
        };
        if !obj.get("version").map(Value::is_number).unwrap_or(false) {
            obj.insert("version".to_string(), json!(MCP_REGISTRY_VERSION));
        }
        match obj.get("servers") {
            Some(Value::Array(_)) => {}
            Some(_) => return Err("поле servers в реестре MCP должно быть массивом".to_string()),
            None => {
                obj.insert("servers".to_string(), Value::Array(Vec::new()));
            }
        }
        Ok(Self { root })
    }

    pub fn parse(text: &str) -> Result<Self, String> {
        let root: Value = serde_json::from_str(text)
            .map_err(|e| format!("некорректный JSON реестра MCP: {e}"))?;
        Self::normalize(root)
    }

    fn servers_ref(&self) -> &Vec<Value> {
        self.root
            .get("servers")
            .and_then(Value::as_array)
            .expect("normalize guarantees servers array")
    }

    fn servers_mut(&mut self) -> &mut Vec<Value> {
        self.root
            .get_mut("servers")
            .and_then(Value::as_array_mut)
            .expect("normalize guarantees servers array")
    }

    pub fn entries(&self) -> &[Value] {
        self.servers_ref().as_slice()
    }

    pub fn len(&self) -> usize {
        self.entries().len()
    }

    #[allow(dead_code)]
    pub fn is_empty(&self) -> bool {
        self.entries().is_empty()
    }

    #[allow(dead_code)]
    pub fn names(&self) -> Vec<String> {
        self.entries()
            .iter()
            .filter_map(|entry| entry.get("name").and_then(Value::as_str))
            .map(str::to_string)
            .collect()
    }

    pub fn find(&self, name: &str) -> Option<&Value> {
        self.entries()
            .iter()
            .find(|entry| entry.get("name").and_then(Value::as_str) == Some(name))
    }

    /// Проверяет имена всех записей: формат и уникальность.
    pub fn validate(&self) -> Result<(), String> {
        let mut seen = std::collections::HashSet::new();
        for (index, entry) in self.entries().iter().enumerate() {
            let Some(obj) = entry.as_object() else {
                return Err(format!("запись №{} в реестре MCP не является объектом", index + 1));
            };
            let Some(name) = obj.get("name").and_then(Value::as_str) else {
                return Err(format!("у записи №{} в реестре MCP нет имени", index + 1));
            };
            validate_name(name)?;
            if !seen.insert(name.to_string()) {
                return Err(format!("Имя MCP-сервера повторяется: {name}"));
            }
        }
        Ok(())
    }

    pub fn add(&mut self, entry: Value) -> Result<(), String> {
        let name = entry
            .get("name")
            .and_then(Value::as_str)
            .ok_or_else(|| "У MCP-сервера нет имени".to_string())?;
        validate_name(name)?;
        if entry.get("kind").and_then(Value::as_str).is_none() {
            return Err("У MCP-сервера не указан тип (kind)".to_string());
        }
        if self.find(name).is_some() {
            return Err(format!("MCP-сервер с именем «{name}» уже есть"));
        }
        self.servers_mut().push(entry);
        self.ensure_version();
        self.validate()
    }

    pub fn remove(&mut self, name: &str) -> Option<Value> {
        let servers = self.servers_mut();
        let index = servers
            .iter()
            .position(|entry| entry.get("name").and_then(Value::as_str) == Some(name))?;
        Some(servers.remove(index))
    }

    pub fn set_enabled(&mut self, name: &str, enabled: bool) -> Result<(), String> {
        let entry = self
            .servers_mut()
            .iter_mut()
            .find(|entry| entry.get("name").and_then(Value::as_str) == Some(name))
            .ok_or_else(|| format!("MCP-сервер «{name}» не найден"))?;
        let obj = entry
            .as_object_mut()
            .ok_or_else(|| "запись MCP-сервера повреждена".to_string())?;
        obj.insert("enabled".to_string(), Value::Bool(enabled));
        Ok(())
    }

    fn ensure_version(&mut self) {
        if let Some(obj) = self.root.as_object_mut() {
            if !obj.get("version").map(Value::is_number).unwrap_or(false) {
                obj.insert("version".to_string(), json!(MCP_REGISTRY_VERSION));
            }
        }
    }

    pub fn to_json_string(&self) -> Result<String, String> {
        self.validate()?;
        let mut text = serde_json::to_string_pretty(&self.root)
            .map_err(|e| format!("не удалось сериализовать реестр MCP: {e}"))?;
        text.push('\n');
        Ok(text)
    }
}

/// Ошибка чтения или повреждённый файл дают пустой реестр без падения.
pub fn load_registry(path: &Path) -> Registry {
    let Ok(text) = fs::read_to_string(path) else {
        return Registry::empty();
    };
    Registry::parse(&text).unwrap_or_else(|_| Registry::empty())
}

pub fn save_registry(path: &Path, registry: &Registry) -> Result<(), String> {
    let text = registry.to_json_string()?;
    ensure_parent_dir(path)?;
    write_atomic_private(path, text.as_bytes())
}

fn ensure_parent_dir(path: &Path) -> Result<(), String> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    fs::create_dir_all(parent)
        .map_err(|e| format!("не удалось создать папку {}: {e}", parent.display()))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        // Не меняем права у общих системных папок вроде /tmp или корня,
        // если путь к реестру указан через переменную окружения.
        let shared = parent == std::env::temp_dir()
            || parent.parent().is_none()
            || parent == crate::storage::home_dir();
        if !shared {
            fs::set_permissions(parent, fs::Permissions::from_mode(0o700))
                .map_err(|e| format!("не удалось выставить права на {}: {e}", parent.display()))?;
        }
    }
    Ok(())
}

/// Атомарная запись: временный файл в той же папке (0600), fsync, rename.
fn write_atomic_private(path: &Path, bytes: &[u8]) -> Result<(), String> {
    static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let file_name = path
        .file_name()
        .ok_or_else(|| format!("не удалось записать {}: некорректный путь", path.display()))?;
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
            Err(e) => return Err(format!("не удалось записать {}: {e}", path.display())),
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

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(&tmp_path, fs::Permissions::from_mode(0o600));
    }

    if let Err(e) = fs::rename(&tmp_path, path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("не удалось записать {}: {e}", path.display()));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o600));
    }
    #[cfg(unix)]
    {
        if let Ok(dir) = fs::File::open(parent) {
            let _ = dir.sync_all();
        }
    }
    Ok(())
}

pub fn validate_name(name: &str) -> Result<(), String> {
    let valid = !name.is_empty()
        && name.len() <= MCP_NAME_MAX_LEN
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-');
    if valid {
        Ok(())
    } else {
        Err(format!(
            "Имя должно состоять из латинских букв, цифр, _ и - (до {NAME_MAX} символов)",
            NAME_MAX = MCP_NAME_MAX_LEN
        ))
    }
}

/// Аргументы команды: по одному в строке, пустые строки пропускаются.
pub fn parse_args_lines(text: &str) -> Vec<String> {
    text.lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .map(str::to_string)
        .collect()
}

fn validate_env_key(key: &str) -> bool {
    let mut chars = key.chars();
    match chars.next() {
        Some(c) if c.is_ascii_alphabetic() || c == '_' => {}
        _ => return false,
    }
    chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// Переменные окружения: строки KEY=VALUE, пустые строки пропускаются.
/// Ошибки не содержат значений (там могут быть секреты).
pub fn parse_env_lines(text: &str) -> Result<BTreeMap<String, String>, String> {
    let mut env = BTreeMap::new();
    for (index, raw) in text.lines().enumerate() {
        let line = raw.trim();
        if line.is_empty() {
            continue;
        }
        let Some((key, value)) = line.split_once('=') else {
            return Err(format!(
                "Строка {} переменных окружения без «=» (нужно KEY=VALUE)",
                index + 1
            ));
        };
        let key = key.trim();
        if !validate_env_key(key) {
            return Err(format!(
                "Некорректное имя переменной окружения в строке {}",
                index + 1
            ));
        }
        env.insert(key.to_string(), value.trim().to_string());
    }
    Ok(env)
}

pub fn build_gmail_entry(
    name: &str,
    email: &str,
    app_password: &str,
    proxy_url: &str,
) -> Result<Value, String> {
    let name = if name.trim().is_empty() {
        "gmail"
    } else {
        name.trim()
    };
    validate_name(name)?;
    let email = email.trim();
    if email.is_empty() || !email.contains('@') {
        return Err("Укажите корректный Gmail-адрес".to_string());
    }
    let app_password = app_password.trim();
    if app_password.is_empty() {
        return Err("Укажите пароль приложения Google".to_string());
    }
    let mut obj = Map::new();
    obj.insert("name".to_string(), json!(name));
    obj.insert("enabled".to_string(), json!(true));
    obj.insert("kind".to_string(), json!("gmail"));
    obj.insert("gmail_email".to_string(), json!(email));
    obj.insert("gmail_app_password".to_string(), json!(app_password));
    let proxy = proxy_url.trim();
    if !proxy.is_empty() {
        obj.insert("gmail_proxy_url".to_string(), json!(proxy));
    }
    Ok(Value::Object(obj))
}

pub fn build_stdio_entry(
    name: &str,
    command: &str,
    args_text: &str,
    env_text: &str,
    cwd: &str,
) -> Result<Value, String> {
    let name = name.trim();
    validate_name(name)?;
    let command = command.trim();
    if command.is_empty() {
        return Err("Укажите команду запуска".to_string());
    }
    let args = parse_args_lines(args_text);
    let env = parse_env_lines(env_text)?;
    let mut obj = Map::new();
    obj.insert("name".to_string(), json!(name));
    obj.insert("enabled".to_string(), json!(true));
    obj.insert("kind".to_string(), json!("stdio"));
    obj.insert("command".to_string(), json!(command));
    obj.insert("args".to_string(), json!(args));
    if !env.is_empty() {
        let mut env_obj = Map::new();
        for (key, value) in env {
            env_obj.insert(key, Value::String(value));
        }
        obj.insert("env".to_string(), Value::Object(env_obj));
    }
    let cwd = cwd.trim();
    if !cwd.is_empty() {
        obj.insert("cwd".to_string(), json!(cwd));
    }
    Ok(Value::Object(obj))
}

pub fn build_http_entry(
    name: &str,
    url: &str,
    bearer_token: &str,
    bearer_token_env_var: &str,
) -> Result<Value, String> {
    let name = name.trim();
    validate_name(name)?;
    let url = url.trim();
    if url.is_empty() {
        return Err("Укажите URL MCP-сервера".to_string());
    }
    let lower = url.to_ascii_lowercase();
    if !lower.starts_with("http://") && !lower.starts_with("https://") {
        return Err("URL должен начинаться с http:// или https://".to_string());
    }
    let token = bearer_token.trim();
    let env_var = bearer_token_env_var.trim();
    let mut obj = Map::new();
    obj.insert("name".to_string(), json!(name));
    obj.insert("enabled".to_string(), json!(true));
    obj.insert("kind".to_string(), json!("http"));
    obj.insert("url".to_string(), json!(url));
    if !token.is_empty() {
        let mut headers = Map::new();
        headers.insert(
            "Authorization".to_string(),
            Value::String(format!("Bearer {token}")),
        );
        obj.insert("http_headers".to_string(), Value::Object(headers));
    } else if !env_var.is_empty() {
        if !validate_env_key(env_var) {
            return Err("Некорректное имя переменной окружения для токена".to_string());
        }
        obj.insert("bearer_token_env_var".to_string(), json!(env_var));
    }
    Ok(Value::Object(obj))
}

/// Короткое описание сервера для списка в окне (без паролей и токенов).
pub fn describe_entry(entry: &Value) -> String {
    match entry.get("kind").and_then(Value::as_str).unwrap_or("") {
        "gmail" => {
            let email = entry
                .get("gmail_email")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            if email.is_empty() {
                "Gmail".to_string()
            } else {
                format!("Gmail: {email}")
            }
        }
        "stdio" => {
            let command = entry
                .get("command")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            let args: Vec<String> = entry
                .get("args")
                .and_then(Value::as_array)
                .map(|items| {
                    items
                        .iter()
                        .filter_map(Value::as_str)
                        .map(str::to_string)
                        .collect()
                })
                .unwrap_or_default();
            if args.is_empty() {
                format!("stdio: {command}")
            } else {
                format!("stdio: {command} {}", args.join(" "))
            }
        }
        "http" => {
            let url = entry
                .get("url")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            format!("HTTP: {url}")
        }
        other => {
            let url = entry.get("url").and_then(Value::as_str).unwrap_or("");
            if other.is_empty() {
                format!("MCP: {url}")
            } else {
                format!("{other}: {url}")
            }
        }
    }
}

pub fn entry_name(entry: &Value) -> &str {
    entry.get("name").and_then(Value::as_str).unwrap_or("")
}

pub fn entry_enabled(entry: &Value) -> bool {
    entry
        .get("enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true)
}

/// Разобранный ответ mcp-manage.py (одна JSON-строка в stdout).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct McpCliResponse {
    pub ok: bool,
    pub name: Option<String>,
    pub kind: Option<String>,
    pub tools: Vec<String>,
    pub detail: Option<String>,
    pub error: Option<String>,
    pub count: Option<u64>,
    pub config: Option<String>,
}

impl McpCliResponse {
    pub fn from_value(value: &Value) -> Result<Self, String> {
        let Some(obj) = value.as_object() else {
            return Err("ответ mcp-manage.py не является JSON-объектом".to_string());
        };
        let ok = obj
            .get("ok")
            .and_then(Value::as_bool)
            .ok_or_else(|| "в ответе mcp-manage.py нет поля ok".to_string())?;
        let opt_string = |key: &str| -> Option<String> {
            obj.get(key)
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
        };
        let tools = obj
            .get("tools")
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::to_string)
                    .collect()
            })
            .unwrap_or_default();
        Ok(Self {
            ok,
            name: opt_string("name"),
            kind: opt_string("kind"),
            tools,
            detail: opt_string("detail"),
            error: opt_string("error"),
            count: obj.get("count").and_then(Value::as_u64),
            config: opt_string("config"),
        })
    }
}

/// Берёт последнюю непустую строку stdout и разбирает её как JSON.
pub fn parse_cli_output(stdout: &str) -> Result<McpCliResponse, String> {
    let line = stdout
        .lines()
        .map(str::trim)
        .rev()
        .find(|line| !line.is_empty())
        .ok_or_else(|| "mcp-manage.py ничего не вывел".to_string())?;
    let value: Value = serde_json::from_str(line)
        .map_err(|e| format!("некорректный JSON от mcp-manage.py: {e}"))?;
    McpCliResponse::from_value(&value)
}

pub fn helper_script_path(accounts_dir: &Path) -> PathBuf {
    accounts_dir.join(MCP_MANAGE_SCRIPT)
}

fn parse_helper_output_for_error(stdout: &str) -> Option<String> {
    parse_cli_output(stdout)
        .ok()
        .and_then(|response| response.error.or(response.detail))
}

/// Запускает `python3 <accounts_dir>/mcp-manage.py <args...>`.
/// Возвращает разобранный ответ при ok=true, иначе понятную ошибку.
pub fn run_helper(accounts_dir: &Path, args: &[&str]) -> Result<McpCliResponse, String> {
    let script = helper_script_path(accounts_dir);
    if !script.is_file() {
        return Err(format!(
            "не найден {MCP_MANAGE_SCRIPT} (ожидался в {})",
            accounts_dir.display()
        ));
    }
    let mut cmd = Command::new("python3");
    cmd.arg(&script)
        .args(args)
        .current_dir(accounts_dir)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000);
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("не удалось запустить {MCP_MANAGE_SCRIPT}: {e}"))?;
    let (status, stdout_bytes, stderr_bytes) = crate::commands::wait_captured_process(
        &mut child,
        MCP_HELPER_TIMEOUT,
        MCP_MANAGE_SCRIPT,
        "не завершился",
    )?;
    let stdout = String::from_utf8_lossy(&stdout_bytes).trim().to_string();
    let stderr = String::from_utf8_lossy(&stderr_bytes).trim().to_string();

    match parse_cli_output(&stdout) {
        Ok(response) => {
            if response.ok && status.success() {
                Ok(response)
            } else {
                let detail = response
                    .error
                    .clone()
                    .or_else(|| response.detail.clone())
                    .or_else(|| {
                        if stderr.is_empty() {
                            None
                        } else {
                            Some(crate::util::first_line(&stderr, 400))
                        }
                    })
                    .unwrap_or_else(|| match status.code() {
                        Some(code) => format!("код возврата {code}"),
                        None => "процесс завершился без кода возврата".to_string(),
                    });
                Err(format!("{MCP_MANAGE_SCRIPT}: {detail}"))
            }
        }
        Err(parse_err) => {
            if status.success() {
                Err(format!("{MCP_MANAGE_SCRIPT}: {parse_err}"))
            } else {
                let detail = if !stderr.is_empty() {
                    crate::util::first_line(&stderr, 400)
                } else if let Some(field) = parse_helper_output_for_error(&stdout) {
                    crate::util::first_line(&field, 400)
                } else if !stdout.is_empty() {
                    crate::util::first_line(&stdout, 400)
                } else {
                    match status.code() {
                        Some(code) => format!("код возврата {code}"),
                        None => "процесс завершился без кода возврата".to_string(),
                    }
                };
                Err(format!("{MCP_MANAGE_SCRIPT}: {detail}"))
            }
        }
    }
}

pub fn run_apply(accounts_dir: &Path) -> Result<McpCliResponse, String> {
    run_helper(accounts_dir, &["apply"])
}

pub fn run_test(accounts_dir: &Path, name: &str) -> Result<McpCliResponse, String> {
    validate_name(name)?;
    run_helper(accounts_dir, &["test", name])
}

/// Последний результат проверки сервера (для строки списка в GUI).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ServerStatus {
    pub ok: bool,
    pub tools: Vec<String>,
    pub error: Option<String>,
    pub text: String,
}

impl ServerStatus {
    pub fn from_response(response: &McpCliResponse) -> Self {
        let tools = response.tools.clone();
        if response.ok {
            let mut text = if tools.is_empty() {
                "OK · инструментов нет".to_string()
            } else {
                format!(
                    "OK · инструментов: {} ({})",
                    tools.len(),
                    crate::util::truncate(&tools.join(", "), 140)
                )
            };
            if let Some(detail) = response.detail.as_ref().filter(|s| !s.trim().is_empty()) {
                text.push_str(&format!(" · {}", crate::util::truncate(detail.trim(), 80)));
            }
            Self {
                ok: true,
                tools,
                error: None,
                text,
            }
        } else {
            let detail = response
                .error
                .clone()
                .or_else(|| response.detail.clone())
                .unwrap_or_else(|| "проверка не удалась".to_string());
            Self::error(detail)
        }
    }

    pub fn error(text: impl Into<String>) -> Self {
        let line = crate::util::first_line(&text.into(), 400);
        let text = if line.is_empty() {
            "ошибка".to_string()
        } else {
            format!("Ошибка: {}", crate::util::truncate(&line, 220))
        };
        Self {
            ok: false,
            tools: Vec::new(),
            error: Some(text.clone()),
            text,
        }
    }

    pub fn from_result(result: &Result<McpCliResponse, String>) -> Self {
        match result {
            Ok(response) => Self::from_response(response),
            Err(err) => Self::error(err),
        }
    }
}

/// Хранилище статусов проверок по имени сервера.
#[derive(Clone, Debug, Default)]
pub struct StatusStore {
    results: std::collections::HashMap<String, ServerStatus>,
}

impl StatusStore {
    pub fn get(&self, name: &str) -> Option<&ServerStatus> {
        self.results.get(name)
    }

    pub fn insert(&mut self, name: impl Into<String>, status: ServerStatus) {
        self.results.insert(name.into(), status);
    }

    pub fn remove(&mut self, name: &str) {
        self.results.remove(name);
    }

    #[allow(dead_code)]
    pub fn set_result(&mut self, name: &str, result: &Result<McpCliResponse, String>) {
        self.results
            .insert(name.to_string(), ServerStatus::from_result(result));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(tag: &str) -> PathBuf {
        static COUNTER: AtomicU64 = AtomicU64::new(0);
        let n = COUNTER.fetch_add(1, Ordering::Relaxed);
        let base = std::env::var_os("CODEX_GUI_TEST_TMP")
            .map(PathBuf::from)
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or_else(|| {
                crate::storage::home_dir()
                    .join(".cache")
                    .join("codex-gui-mcp-tests")
            });
        let dir = base.join(format!(
            "codex-gui-mcp-{tag}-{}-{}-{}",
            std::process::id(),
            crate::util::now_millis(),
            n
        ));
        fs::create_dir_all(&dir).expect("temp dir");
        dir
    }

    #[test]
    fn parse_and_save_preserve_fields_and_mode_600() {
        let dir = temp_dir("registry");
        let path = dir.join("nested").join("mcp-servers.json");
        let text = r#"{
            "version": 1,
            "custom_top": "keep-me",
            "servers": [
                {
                    "name": "gmail",
                    "enabled": true,
                    "kind": "gmail",
                    "gmail_email": "user@example.com",
                    "gmail_app_password": "test-app-password",
                    "gmail_proxy_url": "http://127.0.0.1:17890",
                    "future_field": {"x": 1}
                },
                {"name": "docs", "enabled": false, "kind": "http", "url": "https://example.com/mcp"}
            ]
        }"#;
        let registry = Registry::parse(text).expect("parse");
        assert_eq!(registry.len(), 2);
        assert_eq!(registry.entries()[0]["future_field"]["x"], 1);
        save_registry(&path, &registry).expect("save");

        let raw = fs::read_to_string(&path).expect("read");
        let value: Value = serde_json::from_str(&raw).expect("json");
        assert_eq!(value["custom_top"], "keep-me");
        assert_eq!(value["servers"][0]["future_field"]["x"], 1);
        assert_eq!(value["servers"][1]["enabled"], false);

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
            let dir_mode = fs::metadata(path.parent().unwrap())
                .unwrap()
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(dir_mode, 0o700);
        }

        let loaded = load_registry(&path);
        assert_eq!(loaded.entries(), registry.entries());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn missing_or_invalid_registry_is_empty() {
        let dir = temp_dir("invalid");
        let missing = dir.join("missing.json");
        assert!(load_registry(&missing).is_empty());
        let broken = dir.join("broken.json");
        fs::write(&broken, "{not json").unwrap();
        assert!(load_registry(&broken).is_empty());
        fs::write(&broken, r#"{"version":1,"servers":"nope"}"#).unwrap();
        assert!(load_registry(&broken).is_empty());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn validate_names_format_and_uniqueness() {
        assert!(validate_name("gmail").is_ok());
        assert!(validate_name("my-server_2").is_ok());
        assert!(validate_name("").is_err());
        assert!(validate_name("bad name").is_err());
        assert!(validate_name("имя").is_err());
        assert!(validate_name(&"a".repeat(49)).is_err());
        assert!(validate_name(&"a".repeat(48)).is_ok());

        let mut registry = Registry::empty();
        let entry = build_gmail_entry("mail", "user@example.com", "secret", "").unwrap();
        registry.add(entry.clone()).unwrap();
        let err = registry.add(entry).unwrap_err();
        assert!(err.contains("уже есть"), "{err}");
        assert!(registry.remove("mail").is_some());
        assert!(registry.is_empty());
    }

    #[test]
    fn parse_args_and_env_lines() {
        assert_eq!(
            parse_args_lines(" --flag \n\n value with spaces \n"),
            vec!["--flag".to_string(), "value with spaces".to_string()]
        );
        let env = parse_env_lines("FOO=bar\n\n EMPTY=\nPATH=/bin:/usr/bin\n").unwrap();
        assert_eq!(env.get("FOO").map(String::as_str), Some("bar"));
        assert_eq!(env.get("EMPTY").map(String::as_str), Some(""));
        assert_eq!(env.get("PATH").map(String::as_str), Some("/bin:/usr/bin"));

        let missing_eq = parse_env_lines("FOO=bar\nNO_EQUALS").unwrap_err();
        assert!(missing_eq.contains("Строка 2"), "{missing_eq}");
        let bad_key = parse_env_lines("1BAD=value").unwrap_err();
        assert!(bad_key.contains("строке 1"), "{bad_key}");
        assert!(!bad_key.contains("value"));
    }

    #[test]
    fn build_entries_gmail_stdio_http() {
        let gmail = build_gmail_entry(
            "gmail",
            " user@example.com ",
            " app-password ",
            " http://127.0.0.1:17890 ",
        )
        .unwrap();
        assert_eq!(gmail["kind"], "gmail");
        assert_eq!(gmail["enabled"], true);
        assert_eq!(gmail["name"], "gmail");
        assert_eq!(gmail["gmail_email"], "user@example.com");
        assert_eq!(gmail["gmail_app_password"], "app-password");
        assert_eq!(gmail["gmail_proxy_url"], "http://127.0.0.1:17890");
        let no_proxy = build_gmail_entry("gmail2", "user@example.com", "pw", "").unwrap();
        assert!(no_proxy.get("gmail_proxy_url").is_none());
        let default_name = build_gmail_entry("", "user@example.com", "pw", "").unwrap();
        assert_eq!(default_name["name"], "gmail");

        let stdio = build_stdio_entry(
            "fs",
            "npx",
            "-y\n@modelcontextprotocol/server-filesystem\n/tmp\n",
            "TOKEN=abc\nDEBUG=1\n",
            "/work",
        )
        .unwrap();
        assert_eq!(stdio["kind"], "stdio");
        assert_eq!(stdio["command"], "npx");
        assert_eq!(stdio["args"].as_array().unwrap().len(), 3);
        assert_eq!(stdio["env"]["TOKEN"], "abc");
        assert_eq!(stdio["cwd"], "/work");
        let no_cwd = build_stdio_entry("fs2", "cmd", "", "", "").unwrap();
        assert!(no_cwd.get("cwd").is_none());
        assert!(no_cwd.get("env").is_none());
        assert!(build_stdio_entry("fs3", "cmd", "", "BAD", "").is_err());

        let http_token = build_http_entry(
            "web",
            "https://example.com/mcp",
            "secret-token",
            "SHOULD_NOT_BE_USED",
        )
        .unwrap();
        assert_eq!(http_token["kind"], "http");
        assert_eq!(http_token["url"], "https://example.com/mcp");
        assert_eq!(
            http_token["http_headers"]["Authorization"],
            "Bearer secret-token"
        );
        assert!(http_token.get("bearer_token_env_var").is_none());

        let http_env = build_http_entry("web2", "http://localhost:8080/mcp", "", "MCP_TOKEN").unwrap();
        assert_eq!(http_env["bearer_token_env_var"], "MCP_TOKEN");
        assert!(http_env.get("http_headers").is_none());

        let bad_url = build_http_entry("web3", "ftp://example.com", "", "").unwrap_err();
        assert!(bad_url.contains("http"));
        let err = build_gmail_entry("bad name", "u@e.com", "secret-pw", "").unwrap_err();
        assert!(!err.contains("secret-pw"));
    }

    #[test]
    fn parse_cli_json_success_and_error() {
        let ok = parse_cli_output(
            "warning line\n{\"ok\":true,\"name\":\"mail\",\"kind\":\"gmail\",\"tools\":[\"send\",\"list\"],\"detail\":\"connected\"}\n",
        )
        .unwrap();
        assert!(ok.ok);
        assert_eq!(ok.name.as_deref(), Some("mail"));
        assert_eq!(ok.kind.as_deref(), Some("gmail"));
        assert_eq!(ok.tools, vec!["send".to_string(), "list".to_string()]);
        assert_eq!(ok.detail.as_deref(), Some("connected"));

        let apply = parse_cli_output(
            "{\"ok\":true,\"count\":3,\"config\":\"/tmp/config.toml\"}",
        )
        .unwrap();
        assert_eq!(apply.count, Some(3));
        assert_eq!(apply.config.as_deref(), Some("/tmp/config.toml"));

        let bad = parse_cli_output("{\"ok\":false,\"error\":\"boom\"}").unwrap();
        assert!(!bad.ok);
        assert_eq!(bad.error.as_deref(), Some("boom"));
        assert!(parse_cli_output("no json here").is_err());
        assert!(parse_cli_output("{\"count\":1}").is_err());
        assert!(parse_cli_output("").is_err());

        let status = ServerStatus::from_response(&ok);
        assert!(status.ok);
        assert_eq!(status.tools.len(), 2);
        assert!(status.text.contains("2"));
        let err_status =
            ServerStatus::from_response(&McpCliResponse::from_value(&json!({"ok": false, "error": "boom"}))
                .unwrap());
        assert!(!err_status.ok);
        assert!(err_status.text.contains("boom"));

        let mut store = StatusStore::default();
        store.insert("mail", status);
        assert!(store.get("mail").unwrap().ok);
        store.remove("mail");
        assert!(store.get("mail").is_none());
    }

    #[test]
    fn helper_missing_returns_clear_error() {
        let dir = temp_dir("missing-helper");
        let err = run_apply(&dir).unwrap_err();
        assert!(err.contains("mcp-manage.py"), "{err}");
        assert!(err.contains(&dir.display().to_string()), "{err}");
        let err = run_test(&dir, "gmail").unwrap_err();
        assert!(err.contains("mcp-manage.py"), "{err}");
        assert!(validate_name("bad name").is_err());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn status_does_not_store_credentials() {
        let entry = build_gmail_entry("gmail", "user@example.com", "super-secret-password", "").unwrap();
        assert_eq!(entry["gmail_app_password"], "super-secret-password");
        let desc = describe_entry(&entry);
        assert_eq!(desc, "Gmail: user@example.com");
        assert!(!desc.contains("super-secret-password"));
        let err = build_gmail_entry("gmail", "user@example.com", "", "").unwrap_err();
        assert!(!err.contains("super-secret"));
    }
}
