// Запуск внешних команд: codex-multi-auth (CLI) и python auto-login.py.

use std::fs::File;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[cfg(windows)]
pub const CLI: &str = "codex-multi-auth.cmd";
#[cfg(not(windows))]
pub const CLI: &str = "codex-multi-auth";

struct RunError {
    spawn_failed: bool,
    message: String,
}

fn base_command(program: &str) -> Command {
    #[cfg(windows)]
    let mut cmd = Command::new(program);
    #[cfg(not(windows))]
    let cmd = Command::new(program);
    #[cfg(windows)]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    cmd
}

/// Запускает `codex-multi-auth <args>`, ждёт завершения и отдаёт stdout.
pub fn run_codex(args: &[&str]) -> Result<String, String> {
    #[cfg(windows)]
    {
        let mut cmd = base_command(CLI);
        cmd.args(args);
        match run_captured(CLI, &mut cmd, Duration::from_secs(180)) {
            Ok(stdout) => Ok(stdout),
            Err(err) if err.spawn_failed => {
                // .cmd иногда нельзя запустить напрямую — пробуем через cmd.exe.
                let mut alt = base_command("cmd");
                alt.arg("/C").arg(CLI).args(args);
                run_captured("cmd /C", &mut alt, Duration::from_secs(180)).map_err(|e| e.message)
            }
            Err(err) => Err(err.message),
        }
    }
    #[cfg(not(windows))]
    {
        // CLI мог установиться в пользовательский каталог npm, которого нет в PATH
        // процесса, запустившего GUI; шеврон скрипта (env node) дополнительно требует
        // `node` в PATH. Поэтому резолвим абсолютный путь из известных расположений
        // и передаём потомку расширенный PATH.
        let ext_path = extended_path();
        for cand in cli_path_candidates(&ext_path) {
            let display = cand.to_string_lossy().to_string();
            let mut cmd = base_command(&display);
            cmd.args(args).env("PATH", &ext_path);
            match run_captured(&display, &mut cmd, Duration::from_secs(180)) {
                Ok(stdout) => return Ok(stdout),
                Err(e) if e.spawn_failed => continue,
                Err(e) => return Err(e.message),
            }
        }
        Err(format!(
            "не удалось запустить {CLI}: не найден в PATH и в известных расположениях"
        ))
    }
}

/// Расширенный PATH: сначала пользовательские каталоги node/npm/python и
/// Homebrew/local (важно для macOS .app и запуска из Finder), затем текущий PATH.
#[cfg(not(windows))]
fn extended_path() -> String {
    let mut dirs: Vec<String> = Vec::new();
    let mut push_unique = |dir: String, dirs: &mut Vec<String>| {
        if !dir.is_empty() && !dirs.iter().any(|d| d == &dir) {
            dirs.push(dir);
        }
    };
    if let Ok(home) = std::env::var("HOME") {
        for dir in [".local/node/bin", ".local/npm/bin", ".local/bin", ".npm-global/bin"] {
            push_unique(format!("{home}/{dir}"), &mut dirs);
        }
    }
    for dir in ["/opt/homebrew/bin", "/usr/local/bin"] {
        push_unique(dir.to_string(), &mut dirs);
    }
    for dir in std::env::var("PATH")
        .unwrap_or_default()
        .split(':')
        .filter(|d| !d.is_empty())
    {
        push_unique(dir.to_string(), &mut dirs);
    }
    dirs.join(":")
}

/// Кандидаты пути к CLI (unix): сначала голое имя, резолвнутое по расширенному
/// PATH, затем абсолютные пути из известных расположений. Без дубликатов.
#[cfg(not(windows))]
fn cli_path_candidates(ext_path: &str) -> Vec<PathBuf> {
    let mut paths: Vec<PathBuf> = Vec::new();
    let push = |p: PathBuf, paths: &mut Vec<PathBuf>| {
        if p.is_file() && !paths.contains(&p) {
            paths.push(p);
        }
    };
    for dir in ext_path.split(':') {
        push(Path::new(dir).join(CLI), &mut paths);
    }
    if let Ok(home) = std::env::var("HOME") {
        for dir in [".local/node/bin", ".local/npm/bin", ".local/bin", ".npm-global/bin"] {
            push(Path::new(&home).join(dir).join(CLI), &mut paths);
        }
    }
    push(PathBuf::from("/usr/local/bin").join(CLI), &mut paths);
    paths
}

/// Читает pipe в фоновом потоке, складывая данные в общий буфер, и шлёт сигнал
/// о завершении чтения. Позволяет не ждать поток бесконечно, если потомок
/// унаследовал pipe и не закрывает его.
fn collect_pipe<R: std::io::Read + Send + 'static>(
    pipe: Option<R>,
) -> (Receiver<()>, Arc<Mutex<Vec<u8>>>) {
    let shared = Arc::new(Mutex::new(Vec::new()));
    let (tx, rx) = mpsc::channel();
    let target = shared.clone();
    std::thread::spawn(move || {
        if let Some(mut pipe) = pipe {
            let mut chunk = [0u8; 8192];
            loop {
                match pipe.read(&mut chunk) {
                    Ok(0) => break,
                    Ok(n) => {
                        if let Ok(mut guard) = target.lock() {
                            guard.extend_from_slice(&chunk[..n]);
                        }
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                    Err(_) => break,
                }
            }
        }
        let _ = tx.send(());
    });
    (rx, shared)
}

/// Ждёт завершения процесса с ограничением по времени. При таймауте убивает
/// всю группу процессов (потомки не держат pipe), а сбор выводов ограничен
/// двумя секундами ожидания — зависнуть навсегда невозможно.
pub(crate) fn wait_captured_process(
    child: &mut Child,
    timeout: Duration,
    label: &str,
    timeout_word: &str,
) -> Result<(std::process::ExitStatus, Vec<u8>, Vec<u8>), String> {
    let pid = child.id();
    let (out_rx, out_buf) = collect_pipe(child.stdout.take());
    let (err_rx, err_buf) = collect_pipe(child.stderr.take());

    let started = Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {
                if started.elapsed() > timeout {
                    terminate_login_group(pid, true);
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(format!(
                        "{label} {timeout_word} за {} с",
                        timeout.as_secs()
                    ));
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            Err(e) => {
                terminate_login_group(pid, true);
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("ошибка ожидания {label}: {e}"));
            }
        }
    };

    let deadline = Instant::now() + Duration::from_secs(2);
    let _ = out_rx.recv_timeout(deadline.saturating_duration_since(Instant::now()));
    let _ = err_rx.recv_timeout(deadline.saturating_duration_since(Instant::now()));
    let stdout = out_buf.lock().map(|g| g.clone()).unwrap_or_default();
    let stderr = err_buf.lock().map(|g| g.clone()).unwrap_or_default();
    Ok((status, stdout, stderr))
}

fn run_captured(display: &str, cmd: &mut Command, timeout: Duration) -> Result<String, RunError> {
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // Своя группа процессов: при таймауте убиваем всю ветку потомков.
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }

    let mut child = cmd.spawn().map_err(|e| RunError {
        spawn_failed: true,
        message: format!("не удалось запустить {display}: {e}"),
    })?;

    let (status, stdout_bytes, stderr_bytes) =
        wait_captured_process(&mut child, timeout, display, "не завершилась").map_err(|message| {
            RunError {
                spawn_failed: false,
                message,
            }
        })?;

    let stdout = String::from_utf8_lossy(&stdout_bytes).trim().to_string();
    let stderr = String::from_utf8_lossy(&stderr_bytes).trim().to_string();

    if status.success() {
        return Ok(stdout);
    }

    let detail = if !stderr.is_empty() {
        stderr
    } else if !stdout.is_empty() {
        stdout
    } else {
        match status.code() {
            Some(code) => format!("код возврата {code}"),
            None => "процесс завершился без кода возврата".to_string(),
        }
    };
    Err(RunError {
        spawn_failed: false,
        message: format!(
            "{display} вернула ошибку: {}",
            crate::util::first_line(&detail, 400)
        ),
    })
}

/// Каталог логов входа (приватный, внутри каталога состояния GUI).
pub fn login_logs_dir() -> PathBuf {
    crate::storage::state_dir().join("logs")
}

/// Файл, в который пишется stdout/stderr процесса входа.
/// Отдельный на каждый аккаунт: параллельные входы не затирают друг друга.
pub fn login_log_path(email: &str) -> PathBuf {
    let safe: String = email
        .trim()
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '-' || c == '_' || c == '.' || c == '+' {
                c
            } else {
                '_'
            }
        })
        .collect();
    let safe = if safe.is_empty() {
        "unknown".to_string()
    } else {
        safe
    };
    login_logs_dir().join(format!("login-{safe}.log"))
}

fn create_private_log(path: &Path) -> Result<File, String> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| {
            format!(
                "не удалось создать каталог {}: {e}",
                parent.display()
            )
        })?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o700));
        }
    }

    let mut options = std::fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let file = options
        .open(path)
        .map_err(|e| format!("не удалось создать {}: {e}", path.display()))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
    }
    Ok(file)
}

fn newest_log_in_dir(dir: &Path, legacy_prefix: Option<&str>) -> Option<PathBuf> {
    let entries = std::fs::read_dir(dir).ok()?;
    let mut best: Option<(PathBuf, std::time::SystemTime)> = None;
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if !name.ends_with(".log") {
            continue;
        }
        if let Some(prefix) = legacy_prefix {
            if !name.starts_with(prefix) {
                continue;
            }
        }
        let Ok(meta) = entry.metadata() else {
            continue;
        };
        let Ok(modified) = meta.modified() else {
            continue;
        };
        if best.as_ref().map_or(true, |(_, t)| modified > *t) {
            best = Some((entry.path(), modified));
        }
    }
    best.map(|(path, _)| path)
}

/// Самый свежий лог входа — только запасной вариант, когда аккаунт не выбран.
/// Сначала смотрим новый приватный каталог, затем старые файлы во временном
/// каталоге (их не трогаем и не переносим).
pub fn latest_login_log() -> Option<PathBuf> {
    if let Some(path) = newest_log_in_dir(&login_logs_dir(), None) {
        return Some(path);
    }
    newest_log_in_dir(&std::env::temp_dir(), Some("codex-gui-login-"))
}

/// Запускает интерактивный вход.
///
/// stdout/stderr перенаправляются в файл лога: у GUI-процесса нет консоли,
/// а `auto-login.py` активно печатает через `print`.
/// `proxy_slot` (0-база) — какой прокси взять первым; auto-login.py чередует
/// их дальше при ретраях.
pub fn spawn_login(email: &str, workdir: &Path, proxy_slot: usize) -> Result<Child, String> {
    let log_path = login_log_path(email);
    let stdout = create_private_log(&log_path)?;
    let stderr = stdout
        .try_clone()
        .map_err(|e| format!("не удалось подготовить лог входа: {e}"))?;

    let mut cmd = base_command(python_launcher());
    cmd.arg("auto-login.py")
        .arg(email)
        .arg(format!("--proxy={}", proxy_slot + 1))
        .current_dir(workdir)
        .stdin(Stdio::null())
        .stdout(Stdio::from(stdout))
        .stderr(Stdio::from(stderr));
    // auto-login.py запускает codex-multi-auth; у GUI PATH может быть урезан
    // (.desktop-автозапуск) — передаём потомку расширенный PATH.
    #[cfg(not(windows))]
    cmd.env("PATH", extended_path());
    // Своя группа процессов: при отмене входа убиваем всю ветку потомков
    // (python + codex-multi-auth + браузер/вспомогательные процессы) одним сигналом группе.
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    cmd.spawn()
        .map_err(|e| format!("не удалось запустить {} auto-login.py: {e}", python_launcher()))
}

/// Python-лаунчер: Windows-«py» или unix-«python3».
#[cfg(windows)]
fn python_launcher() -> &'static str {
    "py"
}
#[cfg(not(windows))]
fn python_launcher() -> &'static str {
    "python3"
}

/// Завершает процесс входа вместе с дочерними: на unix — сигналом всей группе
/// процессов (spawn_login запускает её через process_group(0)), на Windows — taskkill /T.
pub fn terminate_login_group(pid: u32, force: bool) {
    #[cfg(unix)]
    {
        let signal = if force { "-KILL" } else { "-TERM" };
        let _ = Command::new("kill")
            .arg(signal)
            .arg("--")
            .arg(format!("-{pid}"))
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
        // Если группа уже распалась, добиваем сам процесс.
        if force {
            let _ = Command::new("kill")
                .arg("-KILL")
                .arg("--")
                .arg(pid.to_string())
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status();
        }
    }
    #[cfg(windows)]
    {
        let mut cmd = base_command("taskkill");
        cmd.arg("/PID")
            .arg(pid.to_string())
            .arg("/T");
        if force {
            cmd.arg("/F");
        }
        let _ = cmd
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (pid, force);
    }
}

pub struct LoginWaitOutcome {
    pub result: Result<i32, String>,
    pub cancelled: bool,
}

/// Ждёт завершения дочернего процесса входа, опрашивая его состояние.
/// Если `cancel` выставлен — шлёт SIGTERM всей группе, через 1.5 с добивает SIGKILL.
pub fn wait_child(child: &mut Child, timeout: Duration, cancel: &AtomicBool) -> LoginWaitOutcome {
    let started = Instant::now();
    let pid = child.id();
    let mut term_sent = false;
    let mut kill_sent = false;
    let mut term_at: Option<Instant> = None;
    loop {
        let cancelled = cancel.load(Ordering::SeqCst);
        if cancelled && !term_sent {
            terminate_login_group(pid, false);
            term_sent = true;
            term_at = Some(Instant::now());
        }
        if cancelled
            && term_sent
            && !kill_sent
            && term_at.map_or(true, |t| t.elapsed() >= Duration::from_millis(1500))
        {
            terminate_login_group(pid, true);
            kill_sent = true;
        }
        match child.try_wait() {
            Ok(Some(status)) => {
                // Если процесс уже успешно завершился, это не отмена.
                return LoginWaitOutcome {
                    result: Ok(status.code().unwrap_or(-1)),
                    cancelled: cancel.load(Ordering::SeqCst) && !status.success(),
                };
            }
            Ok(None) => {
                if started.elapsed() > timeout {
                    terminate_login_group(pid, true);
                    let _ = child.kill();
                    let _ = child.wait();
                    return LoginWaitOutcome {
                        result: Err("превышено время ожидания входа".to_string()),
                        cancelled: false,
                    };
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            Err(e) => {
                terminate_login_group(pid, true);
                let _ = child.kill();
                let _ = child.wait();
                return LoginWaitOutcome {
                    result: Err(format!("ошибка ожидания процесса входа: {e}")),
                    cancelled: cancel.load(Ordering::SeqCst),
                };
            }
        }
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    #[test]
    fn run_captured_reads_large_output_without_deadlock() {
        let mut cmd = Command::new("sh");
        cmd.args([
            "-c",
            "head -c 200000 /dev/zero | tr '\\0' 'a' >&1; echo 'warn' >&2",
        ]);
        let stdout = run_captured("sh", &mut cmd, Duration::from_secs(5))
            .unwrap_or_else(|e| panic!("ожидался успех: {}", e.message));
        assert_eq!(stdout.len(), 200000);
    }

    #[test]
    fn run_captured_keeps_error_format() {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", "echo 'oops' >&2; exit 3"]);
        let err = run_captured("sh", &mut cmd, Duration::from_secs(5)).unwrap_err();
        assert!(!err.spawn_failed);
        assert!(err.message.contains("sh вернула ошибку: oops"), "{}", err.message);
    }

    #[test]
    fn run_captured_timeout_kills_process_and_joins() {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", "exec sleep 5"]);
        let started = Instant::now();
        let err = run_captured("sh", &mut cmd, Duration::from_millis(200)).unwrap_err();
        assert!(err.message.contains("не завершилась"), "{}", err.message);
        assert!(started.elapsed() < Duration::from_secs(2));
    }

    #[test]
    fn login_log_path_uses_safe_filename_in_private_dir() {
        let path = login_log_path("User+tag@Example.com/../x");
        let name = path.file_name().unwrap().to_string_lossy().to_string();
        assert!(name.starts_with("login-"));
        assert!(name.ends_with(".log"));
        assert!(!name.contains('/') && !name.contains('\\'));
        assert!(path.starts_with(login_logs_dir()));
    }

    #[test]
    fn wait_child_cancels_process_group() {
        use std::os::unix::process::CommandExt;
        use std::sync::Arc;

        let mut cmd = Command::new("sh");
        // Игнорируем SIGTERM, чтобы проверить и добивание SIGKILL.
        cmd.args(["-c", "trap '' TERM; sleep 10"]);
        cmd.process_group(0);
        let mut child = cmd.spawn().expect("sh должен запуститься");
        let cancel = Arc::new(AtomicBool::new(false));
        let setter = cancel.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(150));
            setter.store(true, Ordering::SeqCst);
        });
        let started = Instant::now();
        let outcome = wait_child(&mut child, Duration::from_secs(10), &cancel);
        assert!(outcome.cancelled);
        assert!(
            started.elapsed() < Duration::from_secs(4),
            "отмена должна завершить процесс быстро, прошло {:?}",
            started.elapsed()
        );
    }

    #[test]
    fn wait_child_success_is_not_cancelled() {
        let mut child = Command::new("sh")
            .args(["-c", "exit 0"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("sh должен запуститься");
        // Даём процессу завершиться, затем выставляем отмену: успешный выход — не отмена.
        std::thread::sleep(Duration::from_millis(200));
        let cancel = AtomicBool::new(true);
        let outcome = wait_child(&mut child, Duration::from_secs(5), &cancel);
        assert!(!outcome.cancelled);
        assert_eq!(outcome.result, Ok(0));
    }
}
