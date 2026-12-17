// Статус VM-бэкендов из конфигурации router-gateway и запуск vm-control.py.

use std::collections::HashMap;
use std::net::{TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::Value;

pub const VM_STATUS_REFRESH_EVERY: Duration = Duration::from_secs(5);
pub const VM_PROBE_TIMEOUT: Duration = Duration::from_millis(350);
const VM_PROBE_THREADS: usize = 8;
const VM_CONTROL_TIMEOUT: Duration = Duration::from_secs(30);
const VM_CONTROL_SCRIPT: &str = "vm-control.py";

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct VmTarget {
    pub host: String,
    pub port: u16,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct VmConfig {
    pub backends: HashMap<String, VmTarget>,
}

impl VmConfig {
    pub fn is_enabled(&self) -> bool {
        !self.backends.is_empty()
    }
}

#[derive(Clone, Debug, Default)]
pub struct VmSnapshot {
    pub config: VmConfig,
    pub online: HashMap<String, bool>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum VmStatus {
    Online,
    Offline,
    NoVm,
}

impl VmStatus {
    pub fn label(self) -> &'static str {
        match self {
            VmStatus::Online => "VM online",
            VmStatus::Offline => "VM offline",
            VmStatus::NoVm => "VM нет",
        }
    }
}

/// Путь к конфигурации шлюза: CODEX_GATEWAY_CONFIG или
/// ~/.config/codex-multi-auth/router-gateway.json.
pub fn gateway_config_path() -> PathBuf {
    if let Some(path) = std::env::var_os("CODEX_GATEWAY_CONFIG") {
        if !path.is_empty() {
            return PathBuf::from(path);
        }
    }
    crate::storage::home_dir()
        .join(".config")
        .join("codex-multi-auth")
        .join("router-gateway.json")
}

/// Разбирает JSON шлюза: backends[].{email, host, port} -> email_lower -> (host, port).
/// Некорректные записи пропускаются; отсутствие массива backends — ошибка.
pub fn parse_gateway_config(text: &str) -> Result<VmConfig, String> {
    let root: Value = serde_json::from_str(text)
        .map_err(|e| format!("некорректный JSON конфигурации шлюза: {e}"))?;
    let Some(backends) = root.get("backends").and_then(Value::as_array) else {
        return Err("в конфигурации шлюза нет массива backends".to_string());
    };
    let mut map = HashMap::new();
    for item in backends {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let Some(email) = obj
            .get("email")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        let Some(host) = obj
            .get("host")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        let Some(port) = obj
            .get("port")
            .and_then(Value::as_u64)
            .filter(|p| *p > 0 && *p <= u16::MAX as u64)
        else {
            continue;
        };
        map.insert(
            email.to_lowercase(),
            VmTarget {
                host: host.to_string(),
                port: port as u16,
            },
        );
    }
    Ok(VmConfig { backends: map })
}

pub fn load_gateway_config(path: &Path) -> Result<VmConfig, String> {
    let text = std::fs::read_to_string(path)
        .map_err(|e| format!("не удалось прочитать {}: {e}", path.display()))?;
    parse_gateway_config(&text)
}

pub fn load_default_config() -> Result<VmConfig, String> {
    load_gateway_config(&gateway_config_path())
}

/// Статус VM для строки аккаунта. Если бэкенд не настроен — «VM нет».
pub fn status_for_email(
    email: &str,
    config: &VmConfig,
    online: &HashMap<String, bool>,
) -> VmStatus {
    let key = crate::storage::normalize_email(email);
    if !config.backends.contains_key(&key) {
        return VmStatus::NoVm;
    }
    if online.get(&key).copied().unwrap_or(false) {
        VmStatus::Online
    } else {
        VmStatus::Offline
    }
}

fn probe_target(target: &VmTarget, timeout: Duration) -> bool {
    let addrs = match (target.host.as_str(), target.port).to_socket_addrs() {
        Ok(addrs) => addrs,
        Err(_) => return false,
    };
    let deadline = Instant::now() + timeout;
    for addr in addrs {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            break;
        }
        if TcpStream::connect_timeout(&addr, remaining).is_ok() {
            return true;
        }
    }
    false
}

/// Проверяет TCP-доступность всех бэкендов параллельно (не более 8 потоков).
pub fn probe_backends(
    backends: &HashMap<String, VmTarget>,
    timeout: Duration,
) -> HashMap<String, bool> {
    let mut entries: Vec<(&String, &VmTarget)> = backends.iter().collect();
    entries.sort_by(|a, b| a.0.cmp(b.0));
    let mut result = HashMap::with_capacity(entries.len());
    for chunk in entries.chunks(VM_PROBE_THREADS) {
        std::thread::scope(|scope| {
            let handles: Vec<(String, _)> = chunk
                .iter()
                .map(|(email, target)| {
                    let key = (*email).clone();
                    let target = (*target).clone();
                    let handle = scope.spawn(move || probe_target(&target, timeout));
                    (key, handle)
                })
                .collect();
            for (key, handle) in handles {
                let online = handle.join().unwrap_or(false);
                result.insert(key, online);
            }
        });
    }
    result
}

/// Загружает конфигурацию шлюза и проверяет все бэкенды. При отсутствии/ошибке
/// конфига возвращает выключенный снимок (пустые карты).
pub fn probe_default(timeout: Duration) -> VmSnapshot {
    let config = match load_default_config() {
        Ok(config) if config.is_enabled() => config,
        _ => return VmSnapshot::default(),
    };
    let online = probe_backends(&config.backends, timeout);
    VmSnapshot { config, online }
}

/// Запускает `<accounts_dir>/vm-control.py --resume` через python3.
/// Возвращает stdout при коде 0, иначе ошибку с текстом stderr.
pub fn run_vm_resume(accounts_dir: &Path) -> Result<String, String> {
    let script = accounts_dir.join(VM_CONTROL_SCRIPT);
    if !script.is_file() {
        return Err(format!(
            "не найден {VM_CONTROL_SCRIPT} (ожидался в {})",
            accounts_dir.display()
        ));
    }
    let mut cmd = Command::new("python3");
    cmd.arg(&script)
        .arg("--resume")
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
        .map_err(|e| format!("не удалось запустить {VM_CONTROL_SCRIPT}: {e}"))?;
    let (status, stdout_bytes, stderr_bytes) = crate::commands::wait_captured_process(
        &mut child,
        VM_CONTROL_TIMEOUT,
        VM_CONTROL_SCRIPT,
        "не завершился",
    )?;
    let stdout = String::from_utf8_lossy(&stdout_bytes).trim().to_string();
    let stderr = String::from_utf8_lossy(&stderr_bytes).trim().to_string();
    if status.success() {
        return Ok(stdout);
    }
    let detail = if !stderr.is_empty() {
        crate::util::first_line(&stderr, 400)
    } else if !stdout.is_empty() {
        crate::util::first_line(&stdout, 400)
    } else {
        match status.code() {
            Some(code) => format!("код возврата {code}"),
            None => "процесс завершился без кода возврата".to_string(),
        }
    };
    Err(format!("{VM_CONTROL_SCRIPT}: {detail}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config_with(email: &str) -> VmConfig {
        let mut backends = HashMap::new();
        backends.insert(
            email.to_string(),
            VmTarget {
                host: "127.0.0.1".to_string(),
                port: 22,
            },
        );
        VmConfig { backends }
    }

    #[test]
    fn parse_gateway_config_maps_and_normalizes_emails() {
        let json = r#"{
            "backends": [
                {"email": "  User@Example.COM ", "host": " 127.0.0.1 ", "port": 45900},
                {"email": "second@example.com", "host": "10.0.0.2", "port": "22"},
                {"email": "", "host": "10.0.0.3", "port": 22},
                {"email": "bad-port@example.com", "host": "10.0.0.4", "port": 70000},
                "not-an-object"
            ]
        }"#;
        let config = parse_gateway_config(json).expect("конфиг должен разобраться");
        assert_eq!(config.backends.len(), 1);
        assert_eq!(
            config.backends.get("user@example.com"),
            Some(&VmTarget {
                host: "127.0.0.1".to_string(),
                port: 45900,
            })
        );
        assert!(!config.backends.contains_key("second@example.com"));
    }

    #[test]
    fn parse_gateway_config_rejects_invalid_or_missing_backends() {
        assert!(parse_gateway_config("not json").is_err());
        assert!(parse_gateway_config(r#"{"listen_port": 8080}"#).is_err());
        let empty = parse_gateway_config(r#"{"backends": []}"#).unwrap();
        assert!(!empty.is_enabled());
    }

    #[test]
    fn status_selection_is_case_insensitive_and_trims() {
        let config = config_with("user@example.com");
        let mut online = HashMap::new();
        online.insert("user@example.com".to_string(), true);

        assert_eq!(
            status_for_email("  USER@Example.COM ", &config, &online),
            VmStatus::Online
        );
        assert_eq!(
            status_for_email("user@example.com", &config, &HashMap::new()),
            VmStatus::Offline
        );
        assert_eq!(
            status_for_email("other@example.com", &config, &online),
            VmStatus::NoVm
        );
    }

    #[test]
    fn status_labels_match_ui() {
        assert_eq!(VmStatus::Online.label(), "VM online");
        assert_eq!(VmStatus::Offline.label(), "VM offline");
        assert_eq!(VmStatus::NoVm.label(), "VM нет");
    }

    #[test]
    fn missing_gateway_config_is_disabled() {
        let missing = std::env::temp_dir().join(format!(
            "codex-gui-missing-gateway-{}-{}.json",
            std::process::id(),
            crate::util::now_millis()
        ));
        assert!(load_gateway_config(&missing).is_err());
    }

    #[test]
    fn probe_detects_local_listener_and_closed_port() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        let port = listener.local_addr().unwrap().port();
        let open_target = VmTarget {
            host: "127.0.0.1".to_string(),
            port,
        };
        assert!(probe_target(&open_target, Duration::from_millis(350)));

        // После закрытия слушателя тот же порт недоступен.
        drop(listener);
        assert!(!probe_target(&open_target, Duration::from_millis(350)));
    }

    #[test]
    fn run_vm_resume_reports_missing_script() {
        let missing_dir = std::env::temp_dir().join(format!(
            "codex-gui-missing-vm-script-{}-{}",
            std::process::id(),
            crate::util::now_millis()
        ));
        let err = run_vm_resume(&missing_dir).unwrap_err();
        assert!(err.contains("vm-control.py"), "{err}");
    }
}
