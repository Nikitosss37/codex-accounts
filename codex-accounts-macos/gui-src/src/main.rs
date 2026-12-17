#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

mod commands;
mod form;
mod health;
mod limits;
mod log_view;
mod mcp;
mod storage;
mod theme;
mod totp;
mod util;
mod vm;

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::Arc;
use std::time::{Duration, Instant};

use eframe::egui::{self, RichText};

use form::{AccountForm, FormAction};
use health::{HealthItem, HealthStatus, Level, RepairResult, VersionInfo};
use limits::{LimitsAccount, LimitsData};
use log_view::LoginLogWindow;
use storage::{PoolData, UserAccount};

const FILES_REFRESH_EVERY: Duration = Duration::from_secs(10);
const LIMITS_MIN_INTERVAL: Duration = Duration::from_secs(60);
// Принудительное обновление (--refresh) не чаще раза в 5 минут; между ними
// читаем кэш CLI обычным `limits --json`, чтобы не дублировать watchdog.
const LIMITS_REFRESH_EVERY: Duration = Duration::from_secs(5 * 60);
const LOGIN_TIMEOUT: Duration = Duration::from_secs(20 * 60);
// Автопроверка состояния системы — не чаще раза в 30 секунд.
const HEALTH_EVERY: Duration = Duration::from_secs(30);
// Проверка TCP-доступности VM-бэкендов — раз в 5 секунд в фоне.
const VM_STATUS_REFRESH_EVERY: Duration = vm::VM_STATUS_REFRESH_EVERY;
// Повторное обновление статуса VM после включения: VM поднимаются ~30 секунд.
const VM_RESUME_FOLLOWUP: Duration = Duration::from_secs(15);
// Пауза перед автоповтором входа для одного и того же аккаунта.
const AUTO_LOGIN_COOLDOWN: Duration = Duration::from_secs(15 * 60);
// Пауза между автоматическими входами: от 90 до 180 секунд (90 + случайные 0..=90).
const AUTO_LOGIN_PAUSE_MIN_SECS: u64 = 90;
const AUTO_LOGIN_PAUSE_JITTER_SECS: u64 = 90;

/// Длительность паузы между автовходами по псевдослучайному seed (0..=u64::MAX).
fn auto_login_pause_secs(seed: u64) -> u64 {
    AUTO_LOGIN_PAUSE_MIN_SECS + seed % (AUTO_LOGIN_PAUSE_JITTER_SECS + 1)
}

fn random_auto_login_pause() -> Duration {
    use std::time::{SystemTime, UNIX_EPOCH};
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    Duration::from_secs(auto_login_pause_secs(nanos))
}

/// Чистая проверка планировщика: можно ли сейчас запускать автовход.
/// Нельзя, если есть любой активный вход или ещё не прошла пауза.
fn auto_login_allowed(has_active_login: bool, next_at: Option<Instant>, now: Instant) -> bool {
    !has_active_login && next_at.map_or(true, |at| now >= at)
}

/// Чистый выбор цели автовхода: не более одной, первой в порядке пула,
/// и только если планировщик разрешает запуск.
fn pick_auto_login_target<T>(
    has_active_login: bool,
    next_at: Option<Instant>,
    now: Instant,
    eligible: Vec<T>,
) -> Option<T> {
    if !auto_login_allowed(has_active_login, next_at, now) {
        return None;
    }
    eligible.into_iter().next()
}

// Компактное окно: ширина фиксированная, высота считается по числу аккаунтов.
const WINDOW_WIDTH: f32 = 520.0;
const TOP_HEIGHT: f32 = 192.0;
const ROW_HEIGHT: f32 = 140.0;
const STATUS_HEIGHT: f32 = 30.0;
const MIN_WINDOW_HEIGHT: f32 = 360.0;

const TOAST_TTL: Duration = Duration::from_secs(3);
const TOAST_TTL_ERROR: Duration = Duration::from_secs(6);
// Уведомлению с кнопкой — дольше: успеть нажать «Вернуть» или «Журнал».
const TOAST_TTL_ACTION: Duration = Duration::from_secs(8);
const TOASTS_MAX: usize = 3;
const TOAST_ENTER: Duration = Duration::from_millis(180);
const TOAST_EXIT: Duration = Duration::from_millis(140);

fn main() -> eframe::Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();

    // CLI-режим: прочитать текст из stdin и напечатать распознанные аккаунты.
    if args.iter().any(|a| a == "--parse") {
        let mut text = String::new();
        std::io::Read::read_to_string(&mut std::io::stdin(), &mut text).ok();
        for account in storage::parse_accounts_text(&text) {
            let mut parts = vec![account.email, account.password, account.secret];
            if !account.phone.is_empty() {
                parts.push(account.phone);
            }
            println!("{}", parts.join(" | "));
        }
        return Ok(());
    }

    let demo_bulk = args.iter().any(|a| a == "--demo-bulk");
    let row_count = count_rows();
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title("Codex Accounts")
            .with_icon(std::sync::Arc::new(
                eframe::icon_data::from_png_bytes(include_bytes!("../assets/icon-256.png")).unwrap_or_default(),
            ))
            .with_inner_size(compact_window_size(row_count))
            .with_min_inner_size([420.0, 260.0]),
        ..Default::default()
    };

    eframe::run_native(
        "Codex Accounts",
        options,
        Box::new(move |cc| {
            let mut app = App::new(cc, row_count);
            if demo_bulk {
                app.form.open_bulk(
                    "[1/3] Ваша покупка:\n\n\
                     demo-user-1@example.com | demo-password-1 | demo-totp-secret-1\n\n\
                     [2/3] Ваша покупка:\n\n\
                     demo-user-2@example.com | demo-password-2 | demo-totp-secret-2\n\n\
                     [3/3] Ваша покупка:\n\n\
                     demo-user-3@example.com | demo-password-3 | demo-totp-secret-3\n",
                );
            }
            Ok(Box::new(app))
        }),
    )
}

fn compact_window_size(row_count: usize) -> egui::Vec2 {
    let height = TOP_HEIGHT + ROW_HEIGHT * row_count as f32 + STATUS_HEIGHT;
    egui::vec2(WINDOW_WIDTH, height.clamp(MIN_WINDOW_HEIGHT, 900.0))
}

fn count_rows() -> usize {
    let paths = Paths::resolve();
    let mut keys: Vec<String> = Vec::new();

    if let Ok(pool) = storage::load_pool(&paths.pool) {
        for account in &pool.accounts {
            let email = if account.email.trim().is_empty() {
                &account.label
            } else {
                &account.email
            };
            keys.push(storage::normalize_email(email));
        }
    }

    if let Ok(users) = storage::load_user_accounts(&paths.accounts) {
        for user in &users {
            let key = storage::normalize_email(&user.email);
            if !keys.contains(&key) {
                keys.push(key);
            }
        }
    }

    keys.len()
}

struct Paths {
    pool: PathBuf,
    accounts: PathBuf,
    accounts_dir: PathBuf,
    router_status: PathBuf,
    router_status_legacy: PathBuf,
    usage_ledger: PathBuf,
}

impl Paths {
    fn resolve() -> Self {
        let home = storage::home_dir();
        // Папка с аккаунтами: переменная среды CODEX_ACCOUNTS_DIR или стандартное место.
        let accounts_dir = std::env::var_os("CODEX_ACCOUNTS_DIR")
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join("Documents").join("project").join("codex-accounts"));
        Self {
            pool: home
                .join(".codex")
                .join("multi-auth")
                .join("openai-codex-accounts.json"),
            accounts: accounts_dir.join("accounts.txt"),
            accounts_dir,
            // Актуальный статус роутера пишется в ~/.local/state/codex-multi-auth/app-bind;
            // старый путь ~/.codex/multi-auth/app-bind оставлен только как fallback.
            router_status: home
                .join(".local")
                .join("state")
                .join("codex-multi-auth")
                .join("app-bind")
                .join("runtime-rotation-app-bind-status.json"),
            router_status_legacy: home
                .join(".codex")
                .join("multi-auth")
                .join("app-bind")
                .join("runtime-rotation-app-bind-status.json"),
            usage_ledger: home
                .join(".codex")
                .join("multi-auth")
                .join("usage")
                .join("usage-ledger.jsonl"),
        }
    }
}

enum BgMsg {
    Limits(u64, Result<Option<LimitsData>, String>),
    Action {
        label: String,
        result: Result<String, String>,
    },
    LoginFinished {
        email: String,
        result: Result<i32, String>,
        cancelled: bool,
    },
    Health {
        request_id: u64,
        result: Result<HealthStatus, String>,
    },
    Repair(Result<RepairResult, String>),
    Version {
        request_id: u64,
        result: Result<VersionInfo, String>,
    },
    VersionSwitched {
        target: String,
        result: Result<health::VersionSwitchResult, String>,
    },
    Backup(Result<health::BackupResult, String>),
    BackupList(Result<health::BackupList, String>),
    RestoreBackup(Result<health::RestoreResult, String>),
    Diagnostics(Result<health::DiagnosticExport, String>),
    VmStatus {
        request_id: u64,
        snapshot: vm::VmSnapshot,
    },
    VmResume(Result<String, String>),
    McpApply {
        then_test: Option<String>,
        success_text: String,
        result: Result<mcp::McpCliResponse, String>,
        test_result: Option<Result<mcp::McpCliResponse, String>>,
    },
    McpTest {
        name: String,
        result: Result<mcp::McpCliResponse, String>,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum McpFormKind {
    Gmail,
    Stdio,
    Http,
}

struct McpForm {
    kind: McpFormKind,
    name: String,
    gmail_email: String,
    gmail_password: String,
    gmail_proxy: String,
    stdio_command: String,
    stdio_args: String,
    stdio_env: String,
    stdio_cwd: String,
    http_url: String,
    http_token: String,
    http_token_env: String,
    error: Option<String>,
}

impl Default for McpForm {
    fn default() -> Self {
        Self {
            kind: McpFormKind::Gmail,
            name: "gmail".to_string(),
            gmail_email: String::new(),
            gmail_password: String::new(),
            gmail_proxy: String::new(),
            stdio_command: String::new(),
            stdio_args: String::new(),
            stdio_env: String::new(),
            stdio_cwd: String::new(),
            http_url: String::new(),
            http_token: String::new(),
            http_token_env: String::new(),
            error: None,
        }
    }
}

impl McpForm {
    fn clear_fields(&mut self) {
        let kind = self.kind;
        let name = if kind == McpFormKind::Gmail {
            "gmail".to_string()
        } else {
            String::new()
        };
        self.name = name;
        self.gmail_email.clear();
        self.gmail_password.clear();
        self.gmail_proxy.clear();
        self.stdio_command.clear();
        self.stdio_args.clear();
        self.stdio_env.clear();
        self.stdio_cwd.clear();
        self.http_url.clear();
        self.http_token.clear();
        self.http_token_env.clear();
        self.error = None;
    }

    fn build_entry(&self) -> Result<serde_json::Value, String> {
        match self.kind {
            McpFormKind::Gmail => {
                let name = if self.name.trim().is_empty() {
                    "gmail"
                } else {
                    self.name.trim()
                };
                mcp::build_gmail_entry(
                    name,
                    &self.gmail_email,
                    &self.gmail_password,
                    &self.gmail_proxy,
                )
            }
            McpFormKind::Stdio => mcp::build_stdio_entry(
                self.name.trim(),
                &self.stdio_command,
                &self.stdio_args,
                &self.stdio_env,
                &self.stdio_cwd,
            ),
            McpFormKind::Http => mcp::build_http_entry(
                self.name.trim(),
                &self.http_url,
                &self.http_token,
                &self.http_token_env,
            ),
        }
    }
}

fn mcp_caption(ui: &mut egui::Ui, text: &str) {
    ui.label(RichText::new(text).size(10.0).color(theme::TEXT_MUTED));
}

/// Запущенный вход в аккаунт: время старта и флаг отмены для потока-ожидателя.
struct LoginState {
    started: Instant,
    cancelling: bool,
    cancel: Arc<AtomicBool>,
}

/// Короткая заметка о последнем результате входа для строки аккаунта.
#[derive(Clone)]
struct LoginNote {
    ok: bool,
    text: String,
}

struct StatusChip {
    label: String,
    color: egui::Color32,
    tip: String,
}

struct Toast {
    id: u64,
    text: String,
    error: bool,
    created: Instant,
    hiding: Option<Instant>,
    action: Option<ToastAction>,
}

/// Кнопка внутри уведомления: вернуть удалённый аккаунт или открыть журнал входа.
#[derive(Clone)]
enum ToastAction {
    Undo(UserAccount),
    /// Вернуть запись в пул-файл после «Удалить из пула».
    RestorePool {
        email: String,
        account: serde_json::Value,
    },
    OpenLog {
        email: Option<String>,
    },
}

impl ToastAction {
    fn label(&self) -> &'static str {
        match self {
            ToastAction::Undo(_) => "Вернуть",
            ToastAction::RestorePool { .. } => "Вернуть",
            ToastAction::OpenLog { .. } => "Журнал",
        }
    }
}

struct RowData {
    key: String,
    email: String,
    pool_index: Option<usize>,
    in_pool: bool,
    enabled: bool,
    active: bool,
    pinned: bool,
    last_used_ms: Option<f64>,
    /// Бан по квоте из ответа limits (для строк, не помеченных login_blocked).
    banned: bool,
    /// Вход истёк (authInvalidatedAt / authInvalidationErrorCode / cooldownReason
    /// auth-failure в пул-файле): нужна повторная активация входа.
    login_expired: bool,
    /// Аккаунт удалён/деактивирован OpenAI (есть метка deactivated-*.json):
    /// повторный вход бесполезен, автоматически не запускаем.
    login_blocked: bool,
    /// Когда все аккаунты выжжены — верх списка: тот, чей сброс ближе всего
    /// (его выберет роутер следующим).
    next_up: bool,
    /// Подсветить «сброс через …»: только у аккаунта с ближайшим ресетом.
    highlight_reset: bool,
    /// Статус VM-бэкенда; None — функция VM не настроена (бейдж скрыт).
    vm_status: Option<vm::VmStatus>,
}

/// Ключ сортировки строк списка: (группа, доп. величина, закреплённость).
///   группа 0 — верх: текущий аккаунт (или при всех выжженных — ближайший ресет);
///   группа 1 — доступны по 5h: доп. величина = остаток; больше остаток — выше
///              (очередь «кто отработает следующим»);
///   группа 2 — выжженные по 5h: доп. величина = секунды до сброса (раньше — выше);
///   группа 3 — выжженные по недельному: по времени сброса недели (раньше — выше);
///   группа 4 — нет данных 5h;
///   группа 5 — бан: ниже обычных;
///   группа 6 — вход истёк: ещё ниже бана, требует повторной активации;
///   группа 7 — аккаунт заблокирован/удалён OpenAI: ниже истёкших, вход невозможен.
/// Сортировка устойчивая: при равных ключах порядок пула сохраняется.
fn row_sort_key(
    top: bool,
    pinned: bool,
    banned: bool,
    login_expired: bool,
    login_blocked: bool,
    five: Option<(bool, Option<i64>, f64)>,
    week: Option<(bool, Option<i64>)>,
) -> (u8, i64, u8) {
    let pin = u8::from(!pinned);
    if login_blocked {
        return (7, 0, pin);
    }
    if login_expired {
        return (6, 0, pin);
    }
    if banned {
        return (5, 0, pin);
    }
    if top {
        return (0, 0, pin);
    }
    if week.map(|(burned, _)| burned).unwrap_or(false) {
        return (
            3,
            week.and_then(|(_, reset)| reset).unwrap_or(i64::MAX),
            pin,
        );
    }
    match five {
        Some((burned, reset, remaining)) => {
            if burned {
                (2, reset.unwrap_or(i64::MAX), pin)
            } else {
                // Больше остаток — выше: этот аккаунт пойдёт работать раньше.
                (1, -((remaining.max(0.0)) * 100.0).round() as i64, pin)
            }
        }
        None => (4, 0, pin),
    }
}

struct App {
    paths: Paths,
    pool: Option<PoolData>,
    pool_error: Option<String>,
    /// Индекс аккаунта, который реально использует роутер (из его статус-файла).
    router_active: Option<usize>,
    users: Vec<UserAccount>,
    users_error: Option<String>,
    /// Email'ы, которые уже «видел» GUI: новые запускают вход автоматически.
    known_emails: HashSet<String>,
    known_seeded: bool,
    /// Счётчик прокси-слотов: каждый запуск входа (ручной или авто) получает следующий.
    next_proxy_slot: usize,
    limits: Option<LimitsData>,
    limits_error: Option<String>,
    usage: Option<storage::UsageSummary>,
    limits_stale: bool,
    limits_epoch: u64,
    limits_in_flight: bool,
    last_limits_start: Option<Instant>,
    last_limits_refresh: Option<Instant>,
    action_in_flight: bool,
    last_files_refresh: Option<Instant>,
    last_tick: Option<u64>,
    last_row_count: Option<usize>,
    selected: Option<String>,
    logins: HashMap<String, LoginState>,
    /// Время последней попытки автовхода/ручного входа по email (нормализованному).
    auto_login_last_attempt: HashMap<String, Instant>,
    /// Не раньше этого времени можно запускать следующий автоматический вход.
    auto_login_next_at: Option<Instant>,
    /// Последний результат входа по email для подписи в строке.
    login_notes: HashMap<String, LoginNote>,
    /// Путь лога входа для каждого email (ключ — нормализованный email).
    login_logs: HashMap<String, PathBuf>,
    health: Option<HealthStatus>,
    health_error: Option<String>,
    health_in_flight: bool,
    health_pending: bool,
    last_health_start: Option<Instant>,
    health_request_seq: u64,
    health_details_open: bool,
    last_repair: Option<RepairResult>,
    repair_in_flight: bool,
    version: Option<VersionInfo>,
    version_error: Option<String>,
    version_switching: bool,
    version_status_in_flight: bool,
    version_pending: bool,
    version_request_seq: u64,
    backups_open: bool,
    backup_list: Option<health::BackupList>,
    backup_list_error: Option<String>,
    backup_list_in_flight: bool,
    backup_list_pending: bool,
    backup_create_in_flight: bool,
    backup_restore_in_flight: bool,
    backup_restore_confirm: Option<String>,
    backup_restoring_path: Option<String>,
    /// Заблокированный аккаунт, ожидающий подтверждения удаления.
    pending_delete: Option<String>,
    diagnostics_in_flight: bool,
    vm_config: vm::VmConfig,
    vm_online: HashMap<String, bool>,
    vm_status_in_flight: bool,
    vm_status_pending: bool,
    last_vm_status_start: Option<Instant>,
    vm_status_seq: u64,
    vm_resume_in_flight: bool,
    vm_refresh_due_at: Option<Instant>,
    mcp_window_open: bool,
    mcp_registry_path: PathBuf,
    mcp_registry: mcp::Registry,
    mcp_statuses: mcp::StatusStore,
    mcp_action_in_flight: bool,
    mcp_action_label: String,
    mcp_pending_name: Option<String>,
    mcp_form: McpForm,
    tx: Sender<BgMsg>,
    rx: Receiver<BgMsg>,
    toasts: Vec<Toast>,
    next_toast_id: u64,
    search: String,
    hovered_rows: HashSet<String>,
    form: AccountForm,
    log_view: LoginLogWindow,
}

impl App {
    fn new(cc: &eframe::CreationContext<'_>, row_count: usize) -> Self {
        theme::install_fonts(&cc.egui_ctx);
        theme::configure_style(&cc.egui_ctx);

        let (tx, rx) = channel();
        let mcp_registry_path = mcp::registry_path();
        let mcp_registry = mcp::load_registry(&mcp_registry_path);
        let mut app = Self {
            paths: Paths::resolve(),
            pool: None,
            pool_error: None,
            router_active: None,
            users: Vec::new(),
            users_error: None,
            known_emails: HashSet::new(),
            known_seeded: false,
            next_proxy_slot: 0,
            limits: None,
            limits_error: None,
            usage: None,
            limits_stale: false,
            limits_epoch: 0,
            limits_in_flight: false,
            last_limits_start: None,
            last_limits_refresh: None,
            action_in_flight: false,
            last_files_refresh: None,
            last_tick: None,
            last_row_count: Some(row_count),
            selected: None,
            logins: HashMap::new(),
            auto_login_last_attempt: HashMap::new(),
            auto_login_next_at: None,
            login_notes: HashMap::new(),
            login_logs: HashMap::new(),
            health: None,
            health_error: None,
            health_in_flight: false,
            health_pending: false,
            last_health_start: None,
            health_request_seq: 0,
            health_details_open: false,
            last_repair: None,
            repair_in_flight: false,
            version: None,
            version_error: None,
            version_switching: false,
            version_status_in_flight: false,
            version_pending: false,
            version_request_seq: 0,
            backups_open: false,
            backup_list: None,
            backup_list_error: None,
            backup_list_in_flight: false,
            backup_list_pending: false,
            backup_create_in_flight: false,
            backup_restore_in_flight: false,
            backup_restore_confirm: None,
            backup_restoring_path: None,
            pending_delete: None,
            diagnostics_in_flight: false,
            vm_config: vm::VmConfig::default(),
            vm_online: HashMap::new(),
            vm_status_in_flight: false,
            vm_status_pending: false,
            last_vm_status_start: None,
            vm_status_seq: 0,
            vm_resume_in_flight: false,
            vm_refresh_due_at: None,
            mcp_window_open: false,
            mcp_registry_path,
            mcp_registry,
            mcp_statuses: mcp::StatusStore::default(),
            mcp_action_in_flight: false,
            mcp_action_label: String::new(),
            mcp_pending_name: None,
            mcp_form: McpForm::default(),
            tx,
            rx,
            toasts: Vec::new(),
            next_toast_id: 0,
            search: String::new(),
            hovered_rows: HashSet::new(),
            form: AccountForm::default(),
            log_view: LoginLogWindow::default(),
        };

        app.reload_files();
        // Лимиты подтягиваются сразу при старте, дальше — не чаще раза в 60 секунд.
        app.request_limits(true);
        // Статус системы и активная версия Codex — сразу при старте.
        app.request_health();
        app.request_version_status();
        app
    }

    // ---------- данные ----------

    fn reload_files(&mut self) {
        self.last_files_refresh = Some(Instant::now());
        self.reload_pool();
        self.reload_users();
        // Журнал использования читаем только здесь (не каждый кадр): обновление раз в 10 с.
        self.usage = storage::load_usage_summary(&self.paths.usage_ledger);
        if !self.mcp_action_in_flight {
            self.mcp_registry = mcp::load_registry(&self.mcp_registry_path);
        }
        self.maybe_auto_login();
        self.request_vm_status();
    }

    /// Статус VM для строки аккаунта. None — функция VM не настроена.
    fn vm_status_for(&self, email: &str) -> Option<vm::VmStatus> {
        if !self.vm_config.is_enabled() {
            return None;
        }
        Some(vm::status_for_email(email, &self.vm_config, &self.vm_online))
    }

    /// Ставит паузу перед следующим автоматическим входом (90–180 секунд),
    /// чтобы входы шли по одному и не выглядели массовой атакой.
    fn schedule_auto_login_pause(&mut self) {
        self.auto_login_next_at = Some(Instant::now() + random_auto_login_pause());
    }

    /// Автоматически запускает вход для истёкших аккаунтов из пула, у которых
    /// есть пользователь в accounts.txt, нет активного входа и не истёк кулдаун.
    /// Заблокированные/удалённые OpenAI пропускаются.
    /// За раз запускается не более одного входа, между запусками — пауза.
    fn maybe_auto_login(&mut self) {
        let now = Instant::now();
        let has_active_login = !self.logins.is_empty();
        if !auto_login_allowed(has_active_login, self.auto_login_next_at, now) {
            return;
        }
        let targets: Vec<(String, String)> = {
            let Some(pool) = self.pool.as_ref() else {
                return;
            };
            let mut still_expired: HashSet<String> = HashSet::new();
            let mut targets = Vec::new();
            for (index, account) in pool.accounts.iter().enumerate() {
                if !account.is_login_expired() {
                    continue;
                }
                let email = if account.email.trim().is_empty() {
                    account.label.trim().to_string()
                } else {
                    account.email.trim().to_string()
                };
                if email.is_empty() {
                    continue;
                }
                if storage::is_account_deactivated(&email) || self.account_banned(Some(index)) {
                    continue;
                }
                let key = storage::normalize_email(&email);
                still_expired.insert(key.clone());
                if self.user_for(&key).is_none() {
                    continue;
                }
                if self.logins.contains_key(&key) {
                    continue;
                }
                if let Some(last) = self.auto_login_last_attempt.get(&key) {
                    if last.elapsed() < AUTO_LOGIN_COOLDOWN {
                        continue;
                    }
                }
                targets.push((key, email));
            }
            // Успешный вход/заблокированный аккаунт больше не ждём — чистим записи.
            self.auto_login_last_attempt
                .retain(|key, _| still_expired.contains(key));
            targets
        };

        let Some((key, email)) =
            pick_auto_login_target(has_active_login, self.auto_login_next_at, now, targets)
        else {
            return;
        };
        self.auto_login_last_attempt.insert(key, Instant::now());
        if self.start_login_inner(&email, false) {
            self.notify(format!("Автовход: запущен вход: {email}"), false);
        }
    }

    fn reload_pool(&mut self) {
        match storage::load_pool(&self.paths.pool) {
            Ok(pool) => {
                // Метка «Активный» = аккаунт, который реально использует роутер
                // (lastAccountId из его статус-файла), а не устаревший active_index.
                // Если новый статус-файл существует и валиден — legacy не читаем:
                // отсутствие активного там означает «активного сейчас нет».
                let router_account_id =
                    match storage::read_router_active_account_id_checked(&self.paths.router_status) {
                        Ok(id) => id,
                        Err(_) => storage::read_router_active_account_id(
                            &self.paths.router_status_legacy,
                        ),
                    };
                let router_active = router_account_id.as_deref().and_then(|id| {
                    pool.accounts
                        .iter()
                        .position(|a| a.account_id.as_deref() == Some(id))
                });
                self.router_active = router_active;
                self.pool = Some(pool);
                self.pool_error = None;
            }
            Err(err) => self.pool_error = Some(err),
        }
    }

    fn reload_users(&mut self) {
        match storage::load_user_accounts(&self.paths.accounts) {
            Ok(users) => {
                self.users = users;
                self.users_error = None;

                // Первое чтение: только запоминаем, что уже есть — входы не запускаем.
                if !self.known_seeded {
                    self.known_seeded = true;
                    for user in &self.users {
                        self.known_emails
                            .insert(storage::normalize_email(&user.email));
                    }
                    return;
                }

                // Новые аккаунты (через GUI или правкой файла) — сразу запускать вход.
                // Несколько новых идут параллельно, каждый со следующим прокси.
                let mut fresh: Vec<String> = Vec::new();
                for user in &self.users {
                    let email = user.email.trim();
                    if !email.is_empty()
                        && self
                            .known_emails
                            .insert(storage::normalize_email(email))
                    {
                        fresh.push(email.to_string());
                    }
                }
                for email in fresh {
                    self.start_login(&email);
                }
            }
            Err(err) => self.users_error = Some(err),
        }
    }

    fn user_for(&self, key: &str) -> Option<&UserAccount> {
        self.users
            .iter()
            .find(|u| storage::normalize_email(&u.email) == key)
    }

    fn limits_account(&self, index: usize) -> Option<&LimitsAccount> {
        let limits = self.limits.as_ref()?;
        limits
            .accounts
            .iter()
            .find(|a| a.index == Some(index))
            .or_else(|| limits.accounts.get(index).filter(|a| a.index.is_none()))
    }

    /// Общий расход недельного лимита: сумма процентов по аккаунтам с данными
    /// (не среднее и без ограничения 100%; 100% = один полный недельный лимит).
    fn weekly_spent_total(&self) -> Option<f64> {
        weekly_spent_total_from(self.limits.as_ref()?)
    }

    /// Время снимка лимитов в секундах Unix (generatedAt или время получения).
    fn limits_snapshot_secs(&self) -> Option<u64> {
        self.limits.as_ref()?.snapshot_at_secs()
    }

    /// Пометка свежести лимитов для шапки: (текст, устарели ли данные).
    fn limits_freshness(&self, now_ms: u64) -> Option<(String, bool)> {
        let limits = self.limits.as_ref()?;
        let snapshot_ms = limits.snapshot_at_ms()?;
        // snapshot_at_ms может быть в миллисекундах (CLI) или секундах — приводим к мс.
        let snapshot_ms_for_ui = if snapshot_ms > 1_000_000_000_000.0 {
            snapshot_ms
        } else {
            snapshot_ms * 1000.0
        };
        let when = util::relative_time(snapshot_ms_for_ui, now_ms);
        if self.limits_stale {
            Some((format!("лимиты устарели · обновлено {when}"), true))
        } else {
            Some((format!("обновлено {when}"), false))
        }
    }

    fn open_login_log(&mut self, email: Option<&str>) {
        match email.map(str::trim).filter(|e| !e.is_empty()) {
            Some(email) => {
                let key = storage::normalize_email(email);
                let path = self
                    .login_logs
                    .get(&key)
                    .cloned()
                    .unwrap_or_else(|| commands::login_log_path(email));
                self.log_view.open_path(Some(email), path);
            }
            None => self.log_view.open(),
        }
    }

    /// Состояние 5-часового лимита аккаунта из пула:
    /// (выжжен ли, секунд до сброса, остаток лимита в %). None — данных нет.
    fn five_hour_state(
        &self,
        pool_index: Option<usize>,
        now_secs: u64,
    ) -> Option<(bool, Option<i64>, f64)> {
        let index = pool_index?;
        let snapshot = self.limits_snapshot_secs();
        let window = self.limits_account(index)?.quota.as_ref()?.five_hour.as_ref()?;
        let used = window.used_percent_value()?;
        let remaining = (100.0 - used).clamp(0.0, 100.0);
        Some((
            used >= 100.0,
            window.seconds_until_reset_at(now_secs, snapshot),
            remaining,
        ))
    }

    /// Состояние недельного лимита: (выжжен ли, секунд до сброса). None — данных нет.
    fn week_state(&self, pool_index: Option<usize>, now_secs: u64) -> Option<(bool, Option<i64>)> {
        let index = pool_index?;
        let snapshot = self.limits_snapshot_secs();
        let window = self.limits_account(index)?.quota.as_ref()?.week.as_ref()?;
        let used = window.used_percent_value()?;
        Some((used >= 100.0, window.seconds_until_reset_at(now_secs, snapshot)))
    }

    /// Аккаунт подтверждённо деактивирован/заблокирован OpenAI (по ошибке зонда).
    fn account_banned(&self, pool_index: Option<usize>) -> bool {
        pool_index
            .and_then(|index| self.limits_account(index))
            .and_then(|account| account.quota.as_ref())
            .map(|quota| quota.is_banned())
            .unwrap_or(false)
    }

    /// Данные баннера: все включённые аккаунты выжжены по 5-часовому лимиту.
    /// Возвращает email аккаунта, который ресетнется скорее всех (может быть пустым),
    /// и секунды до его сброса. None — баннер не нужен.
    fn all_burned_out(&self) -> Option<(String, Option<i64>)> {
        let now_secs = util::now_secs();
        let pool = self.pool.as_ref()?;
        let mut checked = 0;
        let mut earliest: Option<(String, i64)> = None;
        for (index, account) in pool.accounts.iter().enumerate() {
            if !account.enabled || account.is_login_expired() {
                continue;
            }
            // Хотя бы у одного аккаунта нет данных 5h — «все выжжены» не заявляем.
            let (burned, reset, _) = self.five_hour_state(Some(index), now_secs)?;
            if !burned {
                return None;
            }
            checked += 1;
            if let Some(secs) = reset {
                if earliest.as_ref().map(|(_, best)| secs < *best).unwrap_or(true) {
                    let email = if account.email.trim().is_empty() {
                        account.label.clone()
                    } else {
                        account.email.clone()
                    };
                    earliest = Some((email, secs));
                }
            }
        }
        if checked == 0 {
            return None;
        }
        Some(match earliest {
            Some((email, secs)) => (email, Some(secs)),
            None => (String::new(), None),
        })
    }

    fn pinned_index(&self) -> Option<usize> {
        let raw = self.limits.as_ref()?.pinned_index?;
        if raw < 0 {
            return None;
        }
        let index = raw as usize;
        let len = self.pool.as_ref().map(|p| p.accounts.len()).unwrap_or(0);
        if index < len {
            Some(index)
        } else {
            None
        }
    }

    fn build_rows(&self, now_secs: u64) -> Vec<RowData> {
        let mut rows = Vec::new();
        // Активный — только реальный lastAccountId роутера; устаревший active_index
        // и чужие id не назначаем.
        let active = self.router_active;
        let pinned = self.pinned_index();

        if let Some(pool) = &self.pool {
            for (index, account) in pool.accounts.iter().enumerate() {
                let email = if account.email.trim().is_empty() {
                    account.label.clone()
                } else {
                    account.email.clone()
                };
                let login_expired = account.is_login_expired();
                let quota_banned = self.account_banned(Some(index));
                let login_blocked =
                    storage::is_account_deactivated(&email) || quota_banned;
                let vm_status = self.vm_status_for(&email);
                rows.push(RowData {
                    key: storage::normalize_email(&email),
                    email,
                    pool_index: Some(index),
                    in_pool: true,
                    enabled: account.enabled,
                    // Истёкший/заблокированный вход не показываем активным/рабочим.
                    active: active == Some(index) && !login_expired && !login_blocked,
                    pinned: pinned == Some(index),
                    last_used_ms: account.last_used_ms,
                    banned: false,
                    login_expired,
                    login_blocked,
                    next_up: false,
                    highlight_reset: false,
                    vm_status,
                });
            }
        }

        for user in &self.users {
            let key = storage::normalize_email(&user.email);
            if rows.iter().any(|row| row.key == key) {
                continue;
            }
            let vm_status = self.vm_status_for(&user.email);
            rows.push(RowData {
                key,
                email: user.email.clone(),
                pool_index: None,
                in_pool: false,
                enabled: true,
                active: false,
                pinned: false,
                last_used_ms: None,
                banned: false,
                login_expired: false,
                login_blocked: storage::is_account_deactivated(&user.email),
                next_up: false,
                highlight_reset: false,
                vm_status,
            });
        }

        // Состояние лимитов каждой строки. Истёкший вход важнее «бана» по
        // квоте: карточка остаётся обычной, с бейджем и кнопкой активации.
        let states: Vec<(bool, Option<(bool, Option<i64>, f64)>, Option<(bool, Option<i64>)>)> =
            rows.iter()
                .map(|row| {
                    (
                        self.account_banned(row.pool_index)
                            && !row.login_expired
                            && !row.login_blocked,
                        self.five_hour_state(row.pool_index, now_secs),
                        self.week_state(row.pool_index, now_secs),
                    )
                })
                .collect();

        // Когда ВСЕ включённые аккаунты выжжены по 5h, верх занимает тот,
        // чей сброс ближе всего: его роутер выберет следующим.
        let mut all_burned = true;
        let mut any = false;
        let mut nearest: Option<(usize, i64)> = None;
        for (row, (_, five, _)) in rows.iter().zip(&states) {
            if !row.in_pool || !row.enabled || row.login_expired || row.login_blocked {
                continue;
            }
            match five {
                Some((burned, reset, _)) => {
                    any = true;
                    if !burned {
                        all_burned = false;
                    } else if let (Some(secs), Some(index)) = (*reset, row.pool_index) {
                        if nearest.map(|(_, best)| secs < best).unwrap_or(true) {
                            nearest = Some((index, secs));
                        }
                    }
                }
                // Нет данных 5h — «все выжжены» не заявляем.
                None => all_burned = false,
            }
        }
        let top_index: Option<usize> = if all_burned && any {
            nearest.map(|(index, _)| index)
        } else {
            active
        };
        let next_up_index = if all_burned && any {
            nearest.map(|(index, _)| index)
        } else {
            None
        };

        // Подсветка времени сброса — у аккаунта, чей сброс ближе всего
        // (среди выжженных по 5h).
        let mut highlight: Option<(usize, i64)> = None;
        for (row, (_, five, _)) in rows.iter().zip(&states) {
            if row.login_expired || row.login_blocked {
                continue;
            }
            if let (Some((true, Some(secs), _)), Some(index)) = (*five, row.pool_index) {
                if highlight.map(|(_, best)| secs < best).unwrap_or(true) {
                    highlight = Some((index, secs));
                }
            }
        }
        let highlight_index = highlight.map(|(index, _)| index);

        // Порядок: сверху текущий аккаунт (или ближайший ресет при всех
        // выжженных); ниже доступные — по остатку (больше остаток — выше,
        // очередь «кто отработает следующим»); затем выжженные по 5h — по
        // времени сброса (раньше — выше); затем выжженные по недельному;
        // затем без данных; забаненные — ниже всего.
        let mut keyed: Vec<((u8, i64, u8), RowData)> = rows
            .into_iter()
            .zip(states)
            .map(|(mut row, (banned, five, week))| {
                row.banned = banned;
                row.next_up = !row.login_expired
                    && !row.login_blocked
                    && next_up_index == row.pool_index
                    && row.pool_index.is_some();
                row.highlight_reset = !row.login_expired
                    && !row.login_blocked
                    && highlight_index == row.pool_index
                    && row.pool_index.is_some();
                let top = !row.login_expired
                    && !row.login_blocked
                    && top_index == row.pool_index
                    && row.pool_index.is_some();
                (
                    row_sort_key(
                        top,
                        row.pinned,
                        banned,
                        row.login_expired,
                        row.login_blocked,
                        five,
                        week,
                    ),
                    row,
                )
            })
            .collect();
        keyed.sort_by(|a, b| a.0.cmp(&b.0));
        keyed.into_iter().map(|(_, row)| row).collect()
    }

    // ---------- уведомления ----------

    fn notify(&mut self, text: impl Into<String>, error: bool) {
        self.notify_action(text, error, None);
    }

    fn notify_action(&mut self, text: impl Into<String>, error: bool, action: Option<ToastAction>) {
        self.next_toast_id += 1;
        self.toasts.push(Toast {
            id: self.next_toast_id,
            text: text.into(),
            error,
            created: Instant::now(),
            hiding: None,
            action,
        });
        if self.toasts.len() > TOASTS_MAX {
            self.toasts.remove(0);
        }
    }

    fn draw_toasts(&mut self, ctx: &egui::Context) {
        let now = Instant::now();
        for toast in &mut self.toasts {
            if toast.hiding.is_none() {
                let ttl = if toast.action.is_some() {
                    TOAST_TTL_ACTION
                } else if toast.error {
                    TOAST_TTL_ERROR
                } else {
                    TOAST_TTL
                };
                let deadline = toast.created + ttl;
                if now >= deadline {
                    toast.hiding = Some(deadline);
                }
            }
        }
        self.toasts.retain(|toast| {
            toast
                .hiding
                .map_or(true, |start| now.duration_since(start) < TOAST_EXIT)
        });
        if self.toasts.is_empty() {
            return;
        }

        let reduced = theme::reduced_motion();
        let mut below = 0.0_f32;
        let mut pressed: Option<(u64, ToastAction)> = None;
        for toast in self.toasts.iter().rev() {
            let id = egui::Id::new(("toast", toast.id));
            let target_y = -12.0 - below;
            let stack_y = if reduced {
                target_y
            } else {
                ctx.animate_value_with_time(id.with("y"), target_y, 0.16)
            };

            let enter = (now.duration_since(toast.created).as_secs_f32()
                / TOAST_ENTER.as_secs_f32())
            .clamp(0.0, 1.0);
            let enter_e = theme::ease_out(enter);
            let enter_dy = if reduced {
                0.0
            } else {
                8.0 * (1.0 - enter_e)
            };
            let exit_t = toast.hiding.map(|start| {
                (now.duration_since(start).as_secs_f32() / TOAST_EXIT.as_secs_f32()).clamp(0.0, 1.0)
            });
            let alpha = match exit_t {
                Some(exit) => 1.0 - theme::ease_out(exit),
                None => enter_e,
            };
            let exit_dy = match exit_t {
                Some(exit) if !reduced => 8.0 * theme::ease_out(exit),
                _ => 0.0,
            };
            if enter < 1.0
                || toast.hiding.is_some()
                || (!reduced && (stack_y - target_y).abs() > 0.01)
            {
                ctx.request_repaint();
            }

            let color = if toast.error {
                theme::ERROR
            } else {
                theme::ACTIVE
            };
            let area = egui::Area::new(id)
                .anchor(
                    egui::Align2::CENTER_BOTTOM,
                    [0.0, stack_y + enter_dy + exit_dy],
                )
                .order(egui::Order::Foreground)
                .interactable(toast.action.is_some() && toast.hiding.is_none())
                .show(ctx, |ui| {
                    egui::Frame::default()
                        .fill(theme::CARD_HOVER.gamma_multiply(alpha))
                        .stroke(egui::Stroke::new(
                            1.0_f32,
                            theme::CARD_STROKE.gamma_multiply(alpha),
                        ))
                        .corner_radius(egui::CornerRadius::same(255))
                        .shadow(egui::Shadow {
                            offset: [0, 8],
                            blur: 24,
                            spread: 0,
                            color: egui::Color32::from_black_alpha((110.0 * alpha) as u8),
                        })
                        .inner_margin(egui::Margin {
                            left: 14,
                            right: 16,
                            top: 8,
                            bottom: 8,
                        })
                        .show(ui, |ui| {
                            ui.horizontal(|ui| {
                                ui.spacing_mut().item_spacing.x = 8.0;
                                let (dot, _) = ui.allocate_exact_size(
                                    egui::vec2(14.0, 18.0),
                                    egui::Sense::hover(),
                                );
                                if toast.error {
                                    ui.painter().circle_filled(dot.center(), 4.0, color.gamma_multiply(alpha));
                                } else {
                                    theme::paint_icon(ui.painter(), dot, theme::Icon::Check, color.gamma_multiply(alpha));
                                }
                                ui.add(
                                    egui::Label::new(
                                        RichText::new(&toast.text)
                                            .font(theme::bold(12.0))
                                            .color(theme::TEXT.gamma_multiply(alpha)),
                                    )
                                    .extend(),
                                );
                                if let Some(action) = &toast.action {
                                    let button = ui.add(
                                        egui::Label::new(
                                            RichText::new(action.label())
                                                .font(theme::bold(12.0))
                                                .color(theme::ACCENT.gamma_multiply(alpha)),
                                        )
                                        .sense(egui::Sense::click()),
                                    );
                                    if button.hovered() {
                                        ui.ctx().set_cursor_icon(egui::CursorIcon::PointingHand);
                                    }
                                    if button.clicked() {
                                        pressed = Some((toast.id, action.clone()));
                                    }
                                }
                            });
                        });
                });
            below += area.response.rect.height() + 6.0;
        }

        if let Some((id, action)) = pressed {
            if let Some(toast) = self.toasts.iter_mut().find(|t| t.id == id) {
                toast.hiding = Some(Instant::now());
                toast.action = None;
            }
            match action {
                ToastAction::Undo(account) => {
                    match storage::save_user_account(&self.paths.accounts, &account) {
                        Ok(_) => {
                            self.reload_users();
                            self.notify(format!("Аккаунт возвращён: {}", account.email), false);
                        }
                        Err(err) => self.notify(format!("Не удалось вернуть: {err}"), true),
                    }
                }
                ToastAction::RestorePool { email, account } => {
                    match storage::restore_pool_account(&self.paths.pool, &account) {
                        Ok(_) => {
                            self.reload_pool();
                            self.invalidate_limits();
                            self.notify(format!("Аккаунт возвращён в пул: {email}"), false);
                        }
                        Err(err) => self.notify(format!("Не удалось вернуть: {err}"), true),
                    }
                }
                ToastAction::OpenLog { email } => self.open_login_log(email.as_deref()),
            }
        }
    }

    // ---------- фоновые задачи ----------

    fn poll_background(&mut self) {
        while let Ok(message) = self.rx.try_recv() {
            match message {
                BgMsg::Limits(epoch, result) => {
                    if epoch != self.limits_epoch {
                        continue;
                    }
                    self.limits_in_flight = false;
                    // Отсчитываем интервал от завершения, чтобы не спамить при медленном ответе.
                    self.last_limits_start = Some(Instant::now());
                    match result {
                        Ok(Some(data)) => {
                            self.limits = Some(data);
                            self.limits_error = None;
                            self.limits_stale = false;
                        }
                        Ok(None) => {
                            // Другой процесс уже обновляет лимиты — оставляем текущие данные.
                        }
                        Err(err) => {
                            if self.limits.is_some() {
                                self.limits_stale = true;
                            }
                            self.limits_error = Some(err);
                        }
                    }
                }
                BgMsg::Action { label, result } => {
                    self.action_in_flight = false;
                    match result {
                        Ok(output) => {
                            let detail = util::first_line(&output, 120);
                            if detail.is_empty() {
                                self.notify(format!("{label}: готово"), false);
                            } else {
                                self.notify(format!("{label}: готово — {detail}"), false);
                            }
                            self.reload_files();
                            self.last_limits_start = None;
                        }
                        Err(err) => {
                            self.notify(format!("{label}: {err}"), true);
                            self.reload_files();
                        }
                    }
                }
                BgMsg::LoginFinished {
                    email,
                    result,
                    cancelled,
                } => {
                    let key = storage::normalize_email(&email);
                    let login_started = self.logins.get(&key).map(|s| s.started);
                    self.logins.remove(&key);
                    // Если вход шёл дольше кулдауна, после завершения даём
                    // паузу 15 минут перед автоповтором.
                    if login_started
                        .map_or(false, |started| started.elapsed() >= AUTO_LOGIN_COOLDOWN)
                    {
                        self.auto_login_last_attempt
                            .insert(key.clone(), Instant::now());
                    }
                    // После завершения любого входа не запускаем следующий сразу.
                    self.schedule_auto_login_pause();
                    let log_email = Some(email.clone());
                    if cancelled {
                        self.notify(format!("Вход отменён: {email}"), false);
                    } else {
                        match result {
                            Ok(0) => {
                                self.login_notes.insert(
                                    key,
                                    LoginNote {
                                        ok: true,
                                        text: "Вход выполнен".to_string(),
                                    },
                                );
                                self.notify(format!("Вход завершён: {email}"), false);
                            }
                            Ok(code) => {
                                self.login_notes.insert(
                                    key,
                                    LoginNote {
                                        ok: false,
                                        text: "Ошибка входа".to_string(),
                                    },
                                );
                                self.notify_action(
                                    format!("Вход не удался (код {code}): {email}"),
                                    true,
                                    Some(ToastAction::OpenLog { email: log_email }),
                                );
                            }
                            Err(err) => {
                                self.login_notes.insert(
                                    key,
                                    LoginNote {
                                        ok: false,
                                        text: "Ошибка входа".to_string(),
                                    },
                                );
                                self.notify_action(
                                    format!("Вход не удался: {err}"),
                                    true,
                                    Some(ToastAction::OpenLog { email: log_email }),
                                );
                            }
                        }
                    }
                    self.reload_files();
                    self.last_limits_start = None;
                }
                BgMsg::Health {
                    request_id,
                    result,
                } => {
                    self.health_in_flight = false;
                    self.last_health_start = Some(Instant::now());
                    // Устаревший ответ (поколение старше) не перезаписывает свежий.
                    if request_id == self.health_request_seq {
                        match result {
                            Ok(status) => {
                                if !self.version_switching {
                                    if let Some(version) = &status.version {
                                        self.version = Some(version.clone());
                                    }
                                }
                                self.health = Some(status);
                                self.health_error = None;
                            }
                            Err(err) => {
                                self.health_error = Some(err);
                            }
                        }
                    }
                    if self.health_pending {
                        self.health_pending = false;
                        self.request_health();
                    }
                }
                BgMsg::Repair(result) => {
                    self.repair_in_flight = false;
                    match result {
                        Ok(res) => {
                            let failed: Vec<&str> = res
                                .steps
                                .iter()
                                .filter(|s| !s.ok)
                                .map(|s| s.text.as_str())
                                .collect();
                            let done: Vec<&str> = res
                                .steps
                                .iter()
                                .filter(|s| s.ok)
                                .map(|s| s.text.as_str())
                                .collect();
                            if res.ok {
                                let base = if !res.message.trim().is_empty() {
                                    res.message.clone()
                                } else if !done.is_empty() {
                                    done.join("; ")
                                } else {
                                    "готово".to_string()
                                };
                                self.notify(
                                    format!("Починка: {}", util::first_line(&base, 160)),
                                    false,
                                );
                            } else {
                                let base = if !failed.is_empty() {
                                    failed.join("; ")
                                } else if !res.message.trim().is_empty() {
                                    res.message.clone()
                                } else {
                                    "не удалось".to_string()
                                };
                                self.notify(
                                    format!("Починка: {}", util::first_line(&base, 200)),
                                    true,
                                );
                            }
                            if let Some(status) = &res.status {
                                // Статус из починки свежее любого идущего опроса:
                                // его поколение становится устаревшим, а новый опрос
                                // запустится после завершения текущего (без параллели).
                                self.health_request_seq = self.health_request_seq.wrapping_add(1);
                                if !self.version_switching {
                                    if let Some(version) = &status.version {
                                        self.version = Some(version.clone());
                                    }
                                }
                                self.health = Some(status.clone());
                                self.health_error = None;
                                if self.health_in_flight {
                                    self.health_pending = true;
                                }
                            }
                            self.last_repair = Some(res);
                            self.reload_files();
                            self.last_limits_start = None;
                            self.request_health();
                        }
                        Err(err) => {
                            self.notify(
                                format!("Починка не удалась: {}", util::first_line(&err, 200)),
                                true,
                            );
                            self.request_health();
                        }
                    }
                }
                BgMsg::Version {
                    request_id,
                    result,
                } => {
                    self.version_status_in_flight = false;
                    // Ответ устаревшего поколения (до переключения/починки) игнорируем.
                    if request_id == self.version_request_seq {
                        match result {
                            Ok(info) => {
                                self.version_error = None;
                                if !self.version_switching {
                                    self.version = Some(info);
                                }
                            }
                            Err(err) => {
                                self.version_error = Some(err);
                            }
                        }
                    }
                    if self.version_pending {
                        self.version_pending = false;
                        self.request_version_status();
                    }
                }
                BgMsg::VersionSwitched { target, result } => {
                    self.version_switching = false;
                    match result {
                        Ok(res) => {
                            if res.ok {
                                let detail = if res.message.trim().is_empty() {
                                    if res.current.trim().is_empty() {
                                        target.clone()
                                    } else {
                                        res.current.clone()
                                    }
                                } else {
                                    res.message.clone()
                                };
                                self.notify(
                                    format!("Codex: {}", util::first_line(&detail, 160)),
                                    false,
                                );
                            } else {
                                let detail = if res.message.trim().is_empty() {
                                    target.clone()
                                } else {
                                    res.message.clone()
                                };
                                self.version_error = Some(detail.clone());
                                self.notify(
                                    format!(
                                        "Не удалось переключить версию: {}",
                                        util::first_line(&detail, 160)
                                    ),
                                    true,
                                );
                            }
                        }
                        Err(err) => {
                            self.version_error = Some(err.clone());
                            self.notify(
                                format!(
                                    "Не удалось переключить версию: {}",
                                    util::first_line(&err, 160)
                                ),
                                true,
                            );
                        }
                    }
                    // Статус версии, запрошенный до переключения, теперь устарел.
                    self.version_request_seq = self.version_request_seq.wrapping_add(1);
                    if self.version_status_in_flight {
                        self.version_pending = true;
                    } else {
                        self.request_version_status();
                    }
                    self.health_request_seq = self.health_request_seq.wrapping_add(1);
                    if self.health_in_flight {
                        self.health_pending = true;
                    } else {
                        self.request_health();
                    }
                }
                BgMsg::Backup(result) => {
                    self.backup_create_in_flight = false;
                    match result {
                        Ok(res) => {
                            if res.ok {
                                let mut text = if res.message.trim().is_empty() {
                                    "Резервная копия создана".to_string()
                                } else {
                                    res.message.trim().to_string()
                                };
                                let path = res.path.trim();
                                if !path.is_empty() && !text.contains(path) {
                                    text = format!("{text}: {path}");
                                }
                                if res.size > 0 {
                                    text = format!("{text} ({})", fmt_size(res.size));
                                }
                                self.notify(
                                    format!("Копия: {}", util::truncate(&text, 180)),
                                    false,
                                );
                            } else {
                                let detail = if res.message.trim().is_empty() {
                                    "не удалось создать копию"
                                } else {
                                    res.message.trim()
                                };
                                self.notify(
                                    format!("Копия не создана: {}", util::truncate(detail, 160)),
                                    true,
                                );
                            }
                        }
                        Err(err) => self.notify(
                            format!("Копия не создана: {}", util::truncate(&err, 160)),
                            true,
                        ),
                    }
                    self.request_backup_list();
                }
                BgMsg::BackupList(result) => {
                    self.backup_list_in_flight = false;
                    match result {
                        Ok(list) => {
                            self.backup_list = Some(list);
                            self.backup_list_error = None;
                        }
                        Err(err) => {
                            self.backup_list_error = Some(err);
                        }
                    }
                    if self.backup_list_pending {
                        self.backup_list_pending = false;
                        self.request_backup_list();
                    }
                }
                BgMsg::RestoreBackup(result) => {
                    self.backup_restore_in_flight = false;
                    self.backup_restoring_path = None;
                    match result {
                        Ok(res) => {
                            if res.ok {
                                let mut text = if res.message.trim().is_empty() {
                                    format!("из {}", res.path.trim())
                                } else {
                                    res.message.trim().to_string()
                                };
                                if !res.restored.is_empty() {
                                    text = format!("{text} · файлов: {}", res.restored.len());
                                }
                                if let Some(safety) = &res.safety_backup {
                                    text = format!("{text} · страховка: {safety}");
                                }
                                self.notify(
                                    format!("Копия восстановлена: {}", util::truncate(&text, 190)),
                                    false,
                                );
                                self.reload_files();
                                self.last_limits_start = None;
                                self.request_limits(true);
                                self.request_health();
                                self.request_version_status();
                            } else {
                                let failed: Vec<&str> = res
                                    .steps
                                    .iter()
                                    .filter(|s| !s.ok)
                                    .map(|s| s.text.as_str())
                                    .collect();
                                let base = if !failed.is_empty() {
                                    failed.join("; ")
                                } else if !res.message.trim().is_empty() {
                                    res.message.trim().to_string()
                                } else {
                                    "не удалось восстановить".to_string()
                                };
                                self.notify(
                                    format!(
                                        "Восстановление не удалось: {}",
                                        util::truncate(&base, 180)
                                    ),
                                    true,
                                );
                            }
                        }
                        Err(err) => self.notify(
                            format!("Восстановление не удалось: {}", util::truncate(&err, 180)),
                            true,
                        ),
                    }
                    self.request_backup_list();
                }
                BgMsg::Diagnostics(result) => {
                    self.diagnostics_in_flight = false;
                    match result {
                        Ok(res) => {
                            if res.ok {
                                let target = if !res.path.trim().is_empty() {
                                    res.path.trim().to_string()
                                } else if !res.name.trim().is_empty() {
                                    res.name.trim().to_string()
                                } else {
                                    String::new()
                                };
                                let mut text = if target.is_empty() {
                                    if res.message.trim().is_empty() {
                                        "Отчёт сохранён".to_string()
                                    } else {
                                        format!("Отчёт сохранён: {}", res.message.trim())
                                    }
                                } else {
                                    format!("Отчёт сохранён: {}", util::truncate(&target, 64))
                                };
                                if res.size > 0 {
                                    text = format!("{text} ({})", fmt_size(res.size));
                                }
                                self.notify(text, false);
                            } else {
                                let detail = if !res.message.trim().is_empty() {
                                    res.message.trim().to_string()
                                } else if !res.path.trim().is_empty() {
                                    res.path.trim().to_string()
                                } else {
                                    "ошибка экспорта".to_string()
                                };
                                self.notify(
                                    format!(
                                        "Не удалось сохранить отчёт: {}",
                                        util::truncate(&detail, 160)
                                    ),
                                    true,
                                );
                            }
                        }
                        Err(err) => self.notify(
                            format!(
                                "Не удалось сохранить отчёт: {}",
                                util::truncate(&err, 160)
                            ),
                            true,
                        ),
                    }
                }
                BgMsg::VmStatus {
                    request_id,
                    snapshot,
                } => {
                    self.vm_status_in_flight = false;
                    self.last_vm_status_start = Some(Instant::now());
                    if request_id == self.vm_status_seq {
                        self.vm_config = snapshot.config;
                        self.vm_online = snapshot.online;
                    }
                    if self.vm_status_pending {
                        self.vm_status_pending = false;
                        self.request_vm_status();
                    }
                }
                BgMsg::VmResume(result) => {
                    self.vm_resume_in_flight = false;
                    match result {
                        Ok(_) => {
                            self.notify("VM включаются, подождите ~30 секунд", false);
                            self.vm_refresh_due_at =
                                Some(Instant::now() + VM_RESUME_FOLLOWUP);
                            self.request_vm_status();
                        }
                        Err(err) => {
                            self.notify(
                                format!(
                                    "Не удалось включить VM: {}",
                                    util::first_line(&err, 200)
                                ),
                                true,
                            );
                        }
                    }
                }
                BgMsg::McpApply {
                    then_test,
                    success_text,
                    result,
                    test_result,
                } => {
                    self.mcp_action_in_flight = false;
                    self.mcp_action_label.clear();
                    self.mcp_pending_name = None;
                    match result {
                        Ok(_) => {
                            if let Some(name) = then_test {
                                self.mcp_form.clear_fields();
                                let test_res = test_result.unwrap_or_else(|| {
                                    Err("проверка не запускалась".to_string())
                                });
                                self.mcp_statuses.insert(
                                    name.clone(),
                                    mcp::ServerStatus::from_result(&test_res),
                                );
                                match test_res {
                                    Ok(response) => {
                                        let mut text = format!("MCP сервер подключён: {name}");
                                        if !response.tools.is_empty() {
                                            text.push_str(&format!(
                                                " · инструментов: {}",
                                                response.tools.len()
                                            ));
                                        }
                                        self.notify(text, false);
                                    }
                                    Err(err) => {
                                        self.notify(
                                            format!(
                                                "MCP сервер {name}: {}",
                                                util::first_line(&err, 200)
                                            ),
                                            true,
                                        );
                                    }
                                }
                            } else {
                                self.notify(success_text, false);
                            }
                        }
                        Err(err) => {
                            if let Some(name) = then_test {
                                // Сервер не подключился: откатываем добавление,
                                // чтобы форма осталась заполненной и имя не дублировалось.
                                self.mcp_registry.remove(&name);
                                let _ = mcp::save_registry(
                                    &self.mcp_registry_path,
                                    &self.mcp_registry,
                                );
                                self.mcp_statuses.remove(&name);
                                self.mcp_form.error = Some(format!(
                                    "Не удалось подключить: {}",
                                    util::first_line(&err, 260)
                                ));
                            }
                            self.notify(
                                format!("MCP: {}", util::first_line(&err, 200)),
                                true,
                            );
                        }
                    }
                }
                BgMsg::McpTest { name, result } => {
                    self.mcp_action_in_flight = false;
                    self.mcp_action_label.clear();
                    self.mcp_pending_name = None;
                    self.mcp_statuses
                        .insert(name.clone(), mcp::ServerStatus::from_result(&result));
                    match result {
                        Ok(response) => {
                            let mut text = format!("MCP {name}: OK");
                            if !response.tools.is_empty() {
                                text.push_str(&format!(
                                    " · инструментов: {}",
                                    response.tools.len()
                                ));
                            }
                            self.notify(text, false);
                        }
                        Err(err) => {
                            self.notify(
                                format!("MCP {name}: {}", util::first_line(&err, 200)),
                                true,
                            );
                        }
                    }
                }
            }
        }
    }

    fn request_vm_status(&mut self) {
        if self.vm_status_in_flight {
            self.vm_status_pending = true;
            return;
        }
        self.vm_status_seq = self.vm_status_seq.wrapping_add(1);
        let request_id = self.vm_status_seq;
        self.vm_status_in_flight = true;
        self.last_vm_status_start = Some(Instant::now());
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let snapshot = vm::probe_default(vm::VM_PROBE_TIMEOUT);
            let _ = tx.send(BgMsg::VmStatus {
                request_id,
                snapshot,
            });
        });
    }

    fn request_vm_resume(&mut self) {
        if self.vm_resume_in_flight {
            return;
        }
        self.vm_resume_in_flight = true;
        let accounts_dir = self.paths.accounts_dir.clone();
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let result = vm::run_vm_resume(&accounts_dir);
            let _ = tx.send(BgMsg::VmResume(result));
        });
    }

    fn start_mcp_apply_job(
        &mut self,
        then_test: Option<String>,
        success_text: String,
        label: &str,
        pending_name: Option<String>,
    ) {
        self.mcp_action_in_flight = true;
        self.mcp_action_label = label.to_string();
        self.mcp_pending_name = pending_name;
        let accounts_dir = self.paths.accounts_dir.clone();
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let result = mcp::run_apply(&accounts_dir);
            let test_result = match &then_test {
                Some(name) if result.is_ok() => Some(mcp::run_test(&accounts_dir, name)),
                _ => None,
            };
            let _ = tx.send(BgMsg::McpApply {
                then_test,
                success_text,
                result,
                test_result,
            });
        });
    }

    fn submit_mcp_form(&mut self) {
        if self.mcp_action_in_flight {
            self.notify("Дождитесь завершения предыдущего действия MCP", true);
            return;
        }
        let entry = match self.mcp_form.build_entry() {
            Ok(entry) => entry,
            Err(err) => {
                self.mcp_form.error = Some(err);
                return;
            }
        };
        let name = mcp::entry_name(&entry).to_string();
        let mut next = self.mcp_registry.clone();
        if let Err(err) = next.add(entry) {
            self.mcp_form.error = Some(err);
            return;
        }
        if let Err(err) = mcp::save_registry(&self.mcp_registry_path, &next) {
            self.mcp_form.error = Some(err.clone());
            self.notify(
                format!("MCP: не удалось сохранить: {}", util::first_line(&err, 180)),
                true,
            );
            return;
        }
        self.mcp_registry = next;
        self.start_mcp_apply_job(
            Some(name.clone()),
            format!("MCP сервер добавлен: {name}"),
            "Сохранение и подключение…",
            Some(name),
        );
    }

    fn mcp_set_enabled(&mut self, name: &str, enabled: bool) {
        if self.mcp_action_in_flight {
            self.notify("Дождитесь завершения предыдущего действия MCP", true);
            return;
        }
        let mut next = self.mcp_registry.clone();
        if let Err(err) = next.set_enabled(name, enabled) {
            self.notify(
                format!("MCP: {}", util::first_line(&err, 180)),
                true,
            );
            return;
        }
        if let Err(err) = mcp::save_registry(&self.mcp_registry_path, &next) {
            self.notify(
                format!("MCP: не удалось сохранить: {}", util::first_line(&err, 180)),
                true,
            );
            return;
        }
        self.mcp_registry = next;
        let success_text = if enabled {
            format!("MCP сервер включён: {name}")
        } else {
            format!("MCP сервер выключен: {name}")
        };
        self.start_mcp_apply_job(
            None,
            success_text,
            "Применение…",
            Some(name.to_string()),
        );
    }

    fn mcp_delete(&mut self, name: &str) {
        if self.mcp_action_in_flight {
            self.notify("Дождитесь завершения предыдущего действия MCP", true);
            return;
        }
        let mut next = self.mcp_registry.clone();
        if next.remove(name).is_none() {
            self.notify(format!("MCP-сервер не найден: {name}"), true);
            return;
        }
        if let Err(err) = mcp::save_registry(&self.mcp_registry_path, &next) {
            self.notify(
                format!("MCP: не удалось сохранить: {}", util::first_line(&err, 180)),
                true,
            );
            return;
        }
        self.mcp_registry = next;
        self.mcp_statuses.remove(name);
        self.start_mcp_apply_job(
            None,
            format!("MCP сервер удалён: {name}"),
            "Удаление…",
            Some(name.to_string()),
        );
    }

    fn mcp_test(&mut self, name: &str) {
        if self.mcp_action_in_flight {
            self.notify("Дождитесь завершения предыдущего действия MCP", true);
            return;
        }
        self.mcp_action_in_flight = true;
        self.mcp_action_label = format!("Проверка {name}…");
        self.mcp_pending_name = Some(name.to_string());
        let accounts_dir = self.paths.accounts_dir.clone();
        let name = name.to_string();
        let tx = self.tx.clone();
        let thread_name = name.clone();
        std::thread::spawn(move || {
            let result = mcp::run_test(&accounts_dir, &thread_name);
            let _ = tx.send(BgMsg::McpTest {
                name: thread_name,
                result,
            });
        });
    }

    fn request_health(&mut self) {
        if self.health_in_flight {
            self.health_pending = true;
            return;
        }
        self.health_request_seq = self.health_request_seq.wrapping_add(1);
        let request_id = self.health_request_seq;
        self.health_in_flight = true;
        self.last_health_start = Some(Instant::now());
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let result = health::fetch_health();
            let _ = tx.send(BgMsg::Health { request_id, result });
        });
    }

    fn request_repair(&mut self) {
        if self.repair_in_flight {
            self.notify("Проверка и починка уже выполняется…", false);
            return;
        }
        self.repair_in_flight = true;
        self.notify("Проверка и починка: выполняется…", false);
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let result = health::fetch_repair();
            let _ = tx.send(BgMsg::Repair(result));
        });
    }

    fn request_version_status(&mut self) {
        // Не запускаем параллельный опрос: если уже идёт — запомним, что нужен свежий.
        if self.version_status_in_flight {
            self.version_pending = true;
            return;
        }
        self.version_request_seq = self.version_request_seq.wrapping_add(1);
        let request_id = self.version_request_seq;
        self.version_status_in_flight = true;
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let result = health::fetch_version_status();
            let _ = tx.send(BgMsg::Version { request_id, result });
        });
    }

    fn switch_version(&mut self) {
        if self.version_switching {
            return;
        }
        let target = match self.version.as_ref().and_then(|v| v.switch_target()) {
            Some(other) => other.id.clone(),
            None => {
                self.notify("Другая версия Codex недоступна", false);
                return;
            }
        };

        self.version_switching = true;
        let tx = self.tx.clone();
        let target_thread = target.clone();
        std::thread::spawn(move || {
            let result = health::switch_version(&target_thread);
            let _ = tx.send(BgMsg::VersionSwitched {
                target: target_thread,
                result,
            });
        });
    }

    fn cancel_login(&mut self, key: &str) {
        if let Some(state) = self.logins.get_mut(key) {
            if !state.cancelling {
                state.cancelling = true;
                state.cancel.store(true, Ordering::SeqCst);
            }
        }
    }

    /// Запустить вход для всех истёкших аккаунтов, у которых вход ещё не идёт.
    fn start_logins_for_expired(&mut self, rows: &[RowData]) {
        let targets: Vec<String> = rows
            .iter()
            .filter(|row| row.login_expired && !row.login_blocked)
            .map(|row| row.email.clone())
            .collect();
        let mut started = 0usize;
        let mut already = 0usize;
        for email in targets {
            if email.trim().is_empty() {
                continue;
            }
            let key = storage::normalize_email(&email);
            if self.logins.contains_key(&key) {
                already += 1;
                continue;
            }
            self.start_login(&email);
            if self.logins.contains_key(&key) {
                started += 1;
            }
        }
        if started > 0 {
            self.notify(format!("Запущено входов: {started}"), false);
        } else if already > 0 {
            self.notify(
                format!("Входы уже выполняются для всех истёкших аккаунтов ({already})"),
                false,
            );
        }
    }

    fn request_backup_list(&mut self) {
        if self.backup_list_in_flight {
            self.backup_list_pending = true;
            return;
        }
        self.backup_list_in_flight = true;
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let result = health::list_backups();
            let _ = tx.send(BgMsg::BackupList(result));
        });
    }

    fn request_backup_create(&mut self) {
        if self.backup_create_in_flight || self.backup_restore_in_flight {
            self.notify("Операция с резервными копиями уже выполняется…", false);
            return;
        }
        self.backup_create_in_flight = true;
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let result = health::create_backup();
            let _ = tx.send(BgMsg::Backup(result));
        });
    }

    fn request_restore(&mut self, path: &str) {
        if path.trim().is_empty() {
            self.notify("Не указан путь резервной копии", true);
            return;
        }
        if self.backup_create_in_flight || self.backup_restore_in_flight {
            self.notify("Операция с резервными копиями уже выполняется…", false);
            return;
        }
        self.backup_restore_confirm = None;
        self.backup_restore_in_flight = true;
        let path = path.trim().to_string();
        self.backup_restoring_path = Some(path.clone());
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let result = health::restore_backup(&path);
            let _ = tx.send(BgMsg::RestoreBackup(result));
        });
    }

    fn request_diagnostics(&mut self) {
        if self.diagnostics_in_flight {
            return;
        }
        self.diagnostics_in_flight = true;
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let result = health::export_diagnostics();
            let _ = tx.send(BgMsg::Diagnostics(result));
        });
    }

    fn request_limits(&mut self, force: bool) {
        if self.limits_in_flight {
            if force {
                self.notify("Лимиты уже обновляются…", false);
            }
            return;
        }
        if !force {
            if let Some(started) = self.last_limits_start {
                if started.elapsed() < LIMITS_MIN_INTERVAL {
                    return;
                }
            }
        }

        self.limits_in_flight = true;
        self.last_limits_start = Some(Instant::now());
        // Принудительный --refresh не чаще раза в LIMITS_REFRESH_EVERY (и при
        // первом запросе); остальные опросы читают кэш CLI без --refresh.
        let refresh = force
            || self.limits.is_none()
            || self
                .last_limits_refresh
                .map_or(true, |t| t.elapsed() >= LIMITS_REFRESH_EVERY);
        if refresh {
            self.last_limits_refresh = Some(Instant::now());
        }
        let epoch = self.limits_epoch;
        let tx = self.tx.clone();
        std::thread::spawn(move || {
            let result = limits::fetch_limits_shared(refresh);
            let _ = tx.send(BgMsg::Limits(epoch, result));
        });
    }

    fn invalidate_limits(&mut self) {
        self.limits = None;
        self.limits_error = None;
        self.limits_stale = false;
        self.limits_epoch = self.limits_epoch.wrapping_add(1);
        self.limits_in_flight = false;
        self.last_limits_start = None;
        self.request_limits(false);
    }

    fn spawn_action<F>(&mut self, label: String, job: F)
    where
        F: FnOnce() -> Result<String, String> + Send + 'static,
    {
        if self.action_in_flight {
            self.notify("Дождитесь завершения предыдущей команды", true);
            return;
        }
        self.action_in_flight = true;
        let tx = self.tx.clone();
        let thread_label = label.clone();
        std::thread::spawn(move || {
            let result = job();
            let _ = tx.send(BgMsg::Action {
                label: thread_label,
                result,
            });
        });
        self.notify(format!("{label}: выполняется…"), false);
    }

    fn pin_account(&mut self, index: usize) {
        let number = index + 1;
        let args: Vec<String> = vec!["switch".to_string(), number.to_string()];
        self.spawn_action(
            format!("Закрепить аккаунт #{number}"),
            move || {
                let refs: Vec<&str> = args.iter().map(String::as_str).collect();
                commands::run_codex(&refs)
            },
        );
    }

    fn unpin(&mut self) {
        self.spawn_action("Снять закрепление".to_string(), || {
            commands::run_codex(&["unpin"])
        });
    }

    fn start_login(&mut self, email: &str) {
        self.start_login_inner(email, true);
    }

    /// Запускает вход; возвращает true, если процесс входа реально стартовал.
    fn start_login_inner(&mut self, email: &str, announce: bool) -> bool {
        let email = email.trim().to_string();
        if email.is_empty() {
            if announce {
                self.notify("У аккаунта не указан email", true);
            }
            return false;
        }
        let key = storage::normalize_email(&email);
        if self.logins.contains_key(&key) {
            return false;
        }

        // Каждому запуску входа — следующий прокси-слот (разные IP при параллели).
        let slot = self.next_proxy_slot;
        self.next_proxy_slot = self.next_proxy_slot.wrapping_add(1);

        match commands::spawn_login(&email, &self.paths.accounts_dir, slot) {
            Ok(mut child) => {
                let cancel = Arc::new(AtomicBool::new(false));
                let thread_cancel = cancel.clone();
                self.login_notes.remove(&key);
                self.logins.insert(
                    key.clone(),
                    LoginState {
                        started: Instant::now(),
                        cancelling: false,
                        cancel,
                    },
                );
                self.auto_login_last_attempt
                    .insert(key.clone(), Instant::now());
                // Любой запуск (ручной или авто) откладывает следующий автовход.
                self.schedule_auto_login_pause();
                self.login_logs
                    .insert(key, commands::login_log_path(&email));
                if announce {
                    self.notify(format!("Вход выполняется: {email}"), false);
                }
                let tx = self.tx.clone();
                std::thread::spawn(move || {
                    let outcome = commands::wait_child(&mut child, LOGIN_TIMEOUT, &thread_cancel);
                    let _ = tx.send(BgMsg::LoginFinished {
                        email,
                        result: outcome.result,
                        cancelled: outcome.cancelled,
                    });
                });
                true
            }
            Err(err) => {
                self.notify(format!("Не удалось запустить вход: {err}"), true);
                false
            }
        }
    }

    // ---------- форма ----------

    fn handle_form(&mut self, ctx: &egui::Context) {
        if !self.form.is_open() {
            return;
        }
        match self.form.show(ctx) {
            FormAction::None => {}
            FormAction::Save {
                original_email,
                account,
            } => {
                let result = match &original_email {
                    Some(original) => {
                        storage::update_user_account(&self.paths.accounts, original, &account)
                    }
                    None => storage::save_user_account(&self.paths.accounts, &account).map(|_| ()),
                };
                match result {
                    Ok(()) => {
                        self.form.close();
                        self.reload_users();
                        self.notify(format!("Аккаунт сохранён: {}", account.email.trim()), false);
                    }
                    Err(err) => self.form.set_error(err),
                }
            }
            FormAction::SaveMany { accounts } => {
                match storage::save_user_accounts(&self.paths.accounts, &accounts) {
                    Ok((added, updated)) => {
                        self.form.close();
                        self.reload_users();
                        self.notify(
                            format!(
                                "Сохранено аккаунтов: {} (новых {}, обновлено {})",
                                added + updated,
                                added,
                                updated
                            ),
                            false,
                        );
                    }
                    Err(err) => {
                        // Файл не тронут (атомарная запись), форма остаётся
                        // открытой; входы не запускаем.
                        self.form
                            .set_error(format!("Не удалось сохранить аккаунты: {err}"));
                    }
                }
            }
            FormAction::Delete { email } => {
                let removed = self
                    .users
                    .iter()
                    .find(|u| storage::normalize_email(&u.email) == storage::normalize_email(&email))
                    .cloned();
                match storage::delete_user_account(&self.paths.accounts, &email) {
                    Ok(_) => {
                        self.form.close();
                        self.reload_users();
                        self.notify_action(
                            format!("Аккаунт удалён: {email}"),
                            false,
                            removed.map(ToastAction::Undo),
                        );
                    }
                    Err(err) => self.form.set_error(err),
                }
            }
            FormAction::Close => self.form.close(),
        }
    }

    // ---------- отрисовка ----------

    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        self.poll_background();

        let now_secs = util::now_secs();
        let now_ms = util::now_millis();

        if self.last_tick != Some(now_secs) {
            self.last_tick = Some(now_secs);
        }

        let files_due = self
            .last_files_refresh
            .map(|t| t.elapsed() >= FILES_REFRESH_EVERY)
            .unwrap_or(true);
        if files_due {
            self.reload_files();
        }

        if !self.limits_in_flight {
            let limits_due = self
                .last_limits_start
                .map(|t| t.elapsed() >= LIMITS_MIN_INTERVAL)
                .unwrap_or(true);
            if limits_due {
                self.request_limits(false);
            }
        }

        // Автопроверка состояния раз в 30 секунд (и не чаще).
        if !self.health_in_flight
            && self
                .last_health_start
                .map_or(true, |t| t.elapsed() >= HEALTH_EVERY)
        {
            self.request_health();
        }

        // Фоновая проверка TCP-доступности VM-бэкендов раз в 5 секунд.
        if !self.vm_status_in_flight
            && self
                .last_vm_status_start
                .map_or(true, |t| t.elapsed() >= VM_STATUS_REFRESH_EVERY)
        {
            self.request_vm_status();
        }
        if self
            .vm_refresh_due_at
            .map_or(false, |at| Instant::now() >= at)
        {
            self.vm_refresh_due_at = None;
            self.request_vm_status();
        }

        let rows = self.build_rows(now_secs);
        if self.last_row_count != Some(rows.len()) {
            self.last_row_count = Some(rows.len());
            ctx.send_viewport_cmd(egui::ViewportCommand::InnerSize(compact_window_size(
                rows.len(),
            )));
        }

        self.top_panel(ctx, &rows);
        self.bottom_panel(ctx);
        self.central_panel(ctx, &rows, now_secs, now_ms);
        self.health_details_window(ctx);
        self.backups_window(ctx);
        self.mcp_window(ctx);
        self.handle_form(ctx);
        self.delete_confirm_window(ctx);
        if self.log_view.is_open() {
            self.log_view.show(ctx);
        }
        self.draw_toasts(ctx);

        // Пока висят тосты, идёт вход или проверка — обновляемся чаще.
        let busy = !self.toasts.is_empty()
            || !self.logins.is_empty()
            || self.health_in_flight
            || self.repair_in_flight
            || self.version_switching
            || self.backup_list_in_flight
            || self.backup_create_in_flight
            || self.backup_restore_in_flight
            || self.diagnostics_in_flight
            || self.mcp_action_in_flight;
        let repaint = if busy {
            Duration::from_millis(250)
        } else {
            Duration::from_secs(1)
        };
        ctx.request_repaint_after(repaint);
    }

    fn top_panel(&mut self, ctx: &egui::Context, rows: &[RowData]) {
        let now_ms = util::now_millis();
        let health = self.health.clone();
        let health_error = self.health_error.clone();
        let health_in_flight = self.health_in_flight;
        let repair_in_flight = self.repair_in_flight;
        let details_open = self.health_details_open;
        let version = self.version.clone();
        let version_error = self.version_error.clone();
        let version_switching = self.version_switching;
        let diagnostics_in_flight = self.diagnostics_in_flight;
        let vm_configured = self.vm_config.is_enabled();
        let vm_resume_in_flight = self.vm_resume_in_flight;
        let mcp_count = self.mcp_registry.len();
        let expired_total = rows
            .iter()
            .filter(|row| row.login_expired && !row.login_blocked)
            .count();
        let expired_not_running = rows
            .iter()
            .filter(|row| {
                row.login_expired
                    && !row.login_blocked
                    && !self.logins.contains_key(&row.key)
            })
            .count();

        let mut refresh_clicked = false;
        let mut repair_clicked = false;
        let mut details_clicked = false;
        let mut version_clicked = false;
        let mut backups_clicked = false;
        let mut diagnostics_clicked = false;
        let mut login_expired_all_clicked = false;
        let mut vm_resume_clicked = false;
        let mut mcp_clicked = false;

        egui::TopBottomPanel::top("top_panel")
            .frame(
                egui::Frame::default()
                    .inner_margin(egui::Margin { left: 16, right: 12, top: 12, bottom: 10 })
                    .fill(theme::BG),
            )
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new("Аккаунты")
                            .font(theme::bold(26.0))
                            .extra_letter_spacing(-0.4)
                            .color(theme::TEXT),
                    );
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if theme::icon_button(ui, theme::Icon::Plus, "Добавить аккаунт").clicked() {
                            self.form.open_add();
                        }
                        if theme::icon_button(ui, theme::Icon::Log, "Журнал входа").clicked() {
                            let selected_email = self.selected.as_ref().and_then(|key| {
                                rows.iter()
                                    .find(|row| &row.key == key)
                                    .map(|row| row.email.clone())
                            });
                            self.open_login_log(selected_email.as_deref());
                        }
                        if self.pinned_index().is_some()
                            && theme::icon_button(ui, theme::Icon::Unpin, "Снять закрепление").clicked()
                        {
                            self.unpin();
                        }
                        if theme::icon_button(ui, theme::Icon::Refresh, "Обновить всё").clicked() {
                            refresh_clicked = true;
                        }
                        // Переключатель версий Codex: показывает активную, по клику меняет
                        // на другую доступную (даже если текущая недоступна).
                        if let Some(info) = &version {
                            let active = info.active_version();
                            let current_ok = info.current_available();
                            let text = if version_switching {
                                "Codex: переключение…".to_string()
                            } else if active.is_empty() {
                                "Codex".to_string()
                            } else if current_ok {
                                format!("Codex: {active}")
                            } else {
                                format!("Codex: {active} (нет файла)")
                            };
                            let target = info.switch_target().cloned();
                            let enabled = !version_switching && target.is_some();
                            let button = egui::Button::new(
                                RichText::new(text)
                                    .size(11.0)
                                    .color(if enabled {
                                        theme::TEXT
                                    } else if !current_ok {
                                        theme::NOT_IN_POOL
                                    } else {
                                        theme::TEXT_MUTED
                                    }),
                            )
                            .small();
                            let response = ui.add_enabled(enabled, button);
                            let tip = if version_switching {
                                "Переключение версии…".to_string()
                            } else if let Some(other) = &target {
                                if !current_ok {
                                    format!(
                                        "Текущая версия недоступна. Переключить на {} ({})",
                                        other.label, other.version
                                    )
                                } else {
                                    format!("Переключить на {} ({})", other.label, other.version)
                                }
                            } else if !current_ok {
                                "Текущая версия недоступна, другой доступной версии нет".to_string()
                            } else {
                                "Другая версия Codex недоступна".to_string()
                            };
                            if response.on_hover_text(tip).clicked() {
                                version_clicked = true;
                            }
                        } else if let Some(err) = &version_error {
                            let response = ui.add_enabled(
                                false,
                                egui::Button::new(
                                    RichText::new("Codex: ошибка")
                                        .size(11.0)
                                        .color(theme::ERROR),
                                )
                                .small(),
                            );
                            response.on_hover_text(format!("version-switch.py: {err}"));
                        }
                    });
                });

                ui.add_space(0.0);

                // Общий расход недельного лимита + счётчик потраченных токенов.
                // Справа — «Починить» и раскрытие подробностей статуса.
                let weekly_total = self.weekly_spent_total();
                let usage = self.usage.clone();
                ui.horizontal(|ui| {
                    ui.spacing_mut().item_spacing.x = 6.0;
                    ui.label(
                        RichText::new("Общий расход лимита")
                            .size(12.0)
                            .color(theme::TEXT_MUTED),
                    )
                    .on_hover_text(
                        "Сумма расхода недельных лимитов по всем аккаунтам (100% = один полный недельный лимит)",
                    );
                    ui.label(
                        RichText::new(
                            weekly_total
                                .map(util::fmt_percent)
                                .unwrap_or_else(|| "…".to_string()),
                        )
                        .font(theme::bold(12.0))
                        .color(theme::TEXT),
                    )
                    .on_hover_text(
                        "Сумма расхода недельных лимитов по всем аккаунтам (100% = один полный недельный лимит)",
                    );
                    match &usage {
                        Some(summary) => {
                            ui.label(
                                RichText::new(format!(
                                    "Токенов: {}",
                                    util::fmt_tokens_short(summary.total_tokens)
                                ))
                                .size(11.5)
                                .color(theme::TEXT_MUTED),
                            )
                            .on_hover_text(format!(
                                "Потрачено токенов: {} (вход {}, выход {}, из кэша {}, рассуждения {}, запросов {})",
                                util::fmt_thousands(summary.total_tokens),
                                util::fmt_thousands(summary.input_tokens),
                                util::fmt_thousands(summary.output_tokens),
                                util::fmt_thousands(summary.cached_input_tokens),
                                util::fmt_thousands(summary.reasoning_tokens),
                                util::fmt_thousands(summary.requests),
                            ));
                        }
                        None => {
                            ui.label(
                                RichText::new("Токенов: …")
                                    .size(11.5)
                                    .color(theme::OFF),
                            )
                            .on_hover_text(
                                "Журнал usage-ledger.jsonl не найден или ещё не прочитан",
                            );
                        }
                    }
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        ui.spacing_mut().item_spacing.x = 6.0;
                        ui.spacing_mut().item_spacing.x = 6.0;
                        let details_label = if details_open { "Скрыть" } else { "Подробнее" };
                        if ui
                            .add(
                                egui::Button::new(
                                    RichText::new(details_label).size(11.0).color(theme::TEXT_MUTED),
                                )
                                .small(),
                            )
                            .on_hover_text("Все пункты проверки и итог последней починки")
                            .clicked()
                        {
                            details_clicked = true;
                        }
                        let repair_label = if repair_in_flight {
                            "Починка…"
                        } else {
                            "Починить"
                        };
                        let repair = ui.add_enabled(
                            !repair_in_flight,
                            egui::Button::new(
                                RichText::new(repair_label)
                                    .font(theme::bold(11.0))
                                    .color(if repair_in_flight {
                                        theme::TEXT_MUTED
                                    } else {
                                        theme::TEXT
                                    }),
                            )
                            .small(),
                        );
                        if repair
                            .on_hover_text(
                                "Проверить прокси, роутер, приложение, лимиты и попробовать починить найденное",
                            )
                            .clicked()
                        {
                            repair_clicked = true;
                        }
                    });
                });

                // Строка компактных цветных индикаторов состояния системы.
                // При проблемах служб/данных/версии добавляются отдельные чипы;
                // если не влезают в ширину — переносятся на следующую строку.
                ui.horizontal_wrapped(|ui| {
                    ui.spacing_mut().item_spacing = egui::vec2(6.0, 4.0);
                    let mut shown = false;
                    if let Some(status) = &health {
                        for chip in build_status_chips(status, now_ms) {
                            paint_status_chip(ui, &chip.label, chip.color, &chip.tip);
                            shown = true;
                        }
                    }
                    let health_has_version_problem = health
                        .as_ref()
                        .and_then(|status| status.item("version"))
                        .map_or(false, |item| item.level != Level::Ok || !item.ok);
                    if let Some(err) = &version_error {
                        if !health_has_version_problem {
                            let tip = format!("version-switch.py: {err}");
                            paint_status_chip(ui, "Версия: ошибка", theme::ERROR, &tip);
                            shown = true;
                        }
                    }
                    if health_error.is_some() {
                        let tip = format!(
                            "Не удалось проверить состояние: {}",
                            health_error.as_deref().unwrap_or("")
                        );
                        if shown {
                            paint_status_chip(ui, "Проверка: ошибка", theme::OFF, &tip);
                        } else {
                            paint_status_chip(ui, "Статус: ошибка", theme::OFF, &tip);
                        }
                        shown = true;
                    }
                    if !shown && health_in_flight {
                        paint_status_chip(
                            ui,
                            "Статус: проверка…",
                            theme::OFF,
                            "Идёт проверка состояния системы",
                        );
                    }
                    if health_in_flight {
                        ui.add(egui::Spinner::new().size(11.0));
                        ui.label(
                            RichText::new("проверка…")
                                .size(10.0)
                                .color(theme::TEXT_MUTED),
                        );
                    }
                    // Массовая повторная активация истёкших входов.
                    if expired_total > 0 {
                        let can_start = expired_not_running > 0;
                        let btn = ui.add_enabled(
                            can_start,
                            egui::Button::new(
                                RichText::new(format!("Войти во все истёкшие ({expired_total})"))
                                    .font(theme::bold(10.5))
                                    .color(if can_start {
                                        theme::TEXT
                                    } else {
                                        theme::TEXT_MUTED
                                    }),
                            )
                            .small(),
                        );
                        let tip = if can_start {
                            "Запустить вход для всех аккаунтов с истёкшим входом"
                        } else {
                            "Входы уже выполняются для всех истёкших аккаунтов"
                        };
                        if btn.on_hover_text(tip).clicked() {
                            login_expired_all_clicked = true;
                        }
                    }
                    // Компактные служебные действия рядом со статусом.
                    let report_label = if diagnostics_in_flight {
                        "Отчёт…"
                    } else {
                        "Отчёт"
                    };
                    let report = ui.add_enabled(
                        !diagnostics_in_flight,
                        egui::Button::new(
                            RichText::new(report_label)
                                .size(11.0)
                                .color(if diagnostics_in_flight {
                                    theme::TEXT_MUTED
                                } else {
                                    theme::TEXT
                                }),
                        )
                        .small(),
                    );
                    if report
                        .on_hover_text("Сохранить отчёт для диагностики")
                        .clicked()
                    {
                        diagnostics_clicked = true;
                    }
                    if ui
                        .add(
                            egui::Button::new(
                                RichText::new("Копии").size(11.0).color(theme::TEXT),
                            )
                            .small(),
                        )
                        .on_hover_text("Резервные копии: создать, посмотреть или восстановить")
                        .clicked()
                    {
                        backups_clicked = true;
                    }
                    let mcp_label = if mcp_count > 0 {
                        format!("MCP ({mcp_count})")
                    } else {
                        "MCP".to_string()
                    };
                    if ui
                        .add(
                            egui::Button::new(
                                RichText::new(mcp_label)
                                    .size(11.0)
                                    .color(theme::TEXT),
                            )
                            .small(),
                        )
                        .on_hover_text("MCP-серверы: добавить, проверить или удалить")
                        .clicked()
                    {
                        mcp_clicked = true;
                    }
                    if vm_configured {
                        let vm_label = if vm_resume_in_flight {
                            "Включение VM…"
                        } else {
                            "Включить VM"
                        };
                        let vm_button = ui.add_enabled(
                            !vm_resume_in_flight,
                            egui::Button::new(
                                RichText::new(vm_label)
                                    .font(theme::bold(10.5))
                                    .color(if vm_resume_in_flight {
                                        theme::TEXT_MUTED
                                    } else {
                                        theme::TEXT
                                    }),
                            )
                            .small(),
                        );
                        if vm_button
                            .on_hover_text("Снять паузу с виртуальных машин (vm-control.py --resume)")
                            .clicked()
                        {
                            vm_resume_clicked = true;
                        }
                    }
                });

                // Баннер: все аккаунты выжжены по 5-часовому лимиту.
                if let Some((email, reset_secs)) = self.all_burned_out() {
                    ui.add_space(6.0);
                    let mut banner = String::from("Все аккаунты выжжены по 5-часовому лимиту");
                    if let Some(secs) = reset_secs {
                        let when = util::duration_ru(secs.max(0) as u64);
                        if email.is_empty() {
                            banner.push_str(&format!(" · ближайший сброс через {when}"));
                        } else {
                            banner.push_str(&format!(" · ближайший сброс: {email} через {when}"));
                        }
                    }
                    egui::Frame::default()
                        .fill(egui::Color32::from_rgb(0x3A, 0x2E, 0x1A))
                        .corner_radius(8.0)
                        .inner_margin(egui::Margin::symmetric(10, 6))
                        .show(ui, |ui| {
                            ui.add(
                                egui::Label::new(
                                    RichText::new(banner)
                                        .size(12.0)
                                        .color(egui::Color32::from_rgb(0xFF, 0xB0, 0x3A))
                                        .strong(),
                                )
                                .wrap(),
                            );
                        });
                }

                ui.horizontal(|ui| {
                    let pool_count = self
                        .pool
                        .as_ref()
                        .map(|p| p.accounts.len())
                        .unwrap_or(0);
                    let enabled = self
                        .pool
                        .as_ref()
                        .map(|p| p.accounts.iter().filter(|a| a.enabled).count())
                        .unwrap_or(0);
                    // Ответ на главный вопрос — какой аккаунт работает сейчас — первым в строке.
                    if let Some(active) = rows.iter().find(|r| r.active) {
                        ui.label(RichText::new("Сейчас").size(12.0).color(theme::TEXT_MUTED));
                        ui.add(
                            egui::Label::new(
                                RichText::new(&active.email).font(theme::bold(12.0)).color(theme::ACTIVE),
                            )
                            .truncate(),
                        );
                    }
                    ui.label(
                        RichText::new(format!(
                            "{} · в пуле {} · включено {}",
                            accounts_word(rows.len()),
                            pool_count,
                            enabled
                        ))
                        .size(12.0)
                        .color(theme::TEXT_MUTED),
                    );

                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if self.limits_in_flight {
                            ui.spinner();
                            ui.label(
                                RichText::new("лимиты…").size(10.0).color(theme::TEXT_MUTED),
                            );
                        }
                        if let Some((text, stale)) = self.limits_freshness(now_ms) {
                            let color = if stale {
                                theme::ERROR
                            } else {
                                theme::TEXT_MUTED
                            };
                            ui.add(
                                egui::Label::new(RichText::new(text).size(10.0).color(color))
                                    .truncate(),
                            );
                        }
                    });
                });

                ui.add_space(10.0);

                let search = theme::search_field(ui, &mut self.search, "Поиск по email");
                if search.has_focus() && ui.input(|i| i.key_pressed(egui::Key::Escape)) {
                    self.search.clear();
                }
            });

        if refresh_clicked {
            self.reload_files();
            self.request_limits(true);
            self.request_health();
        }
        if repair_clicked {
            self.request_repair();
        }
        if details_clicked {
            self.health_details_open = !self.health_details_open;
        }
        if version_clicked {
            self.switch_version();
        }
        if backups_clicked {
            self.backups_open = true;
            self.request_backup_list();
        }
        if diagnostics_clicked {
            self.request_diagnostics();
        }
        if login_expired_all_clicked {
            self.start_logins_for_expired(rows);
        }
        if vm_resume_clicked {
            self.request_vm_resume();
        }
        if mcp_clicked {
            self.mcp_window_open = true;
            if !self.mcp_action_in_flight {
                self.mcp_registry = mcp::load_registry(&self.mcp_registry_path);
            }
        }
    }

    fn mcp_window(&mut self, ctx: &egui::Context) {
        if !self.mcp_window_open {
            return;
        }
        let mut open = self.mcp_window_open;
        let helper_ok = mcp::helper_script_path(&self.paths.accounts_dir).is_file();
        let entries = self.mcp_registry.entries().to_vec();
        let statuses = self.mcp_statuses.clone();
        let action_in_flight = self.mcp_action_in_flight;
        let action_label = self.mcp_action_label.clone();
        let pending_name = self.mcp_pending_name.clone();
        let registry_path = self.mcp_registry_path.clone();
        let accounts_dir = self.paths.accounts_dir.clone();
        let can_act = helper_ok && !action_in_flight;
        let mut test_request: Option<String> = None;
        let mut delete_request: Option<String> = None;
        let mut toggle_request: Option<(String, bool)> = None;
        let mut add_clicked = false;
        let form = &mut self.mcp_form;

        egui::Window::new("MCP серверы")
            .open(&mut open)
            .resizable(true)
            .default_width(520.0)
            .show(ctx, |ui| {
                if !helper_ok {
                    egui::Frame::default()
                        .fill(theme::CARD_FILL)
                        .corner_radius(8.0)
                        .inner_margin(egui::Margin::symmetric(10, 6))
                        .show(ui, |ui| {
                            ui.add(
                                egui::Label::new(
                                    RichText::new(format!(
                                        "Не найден mcp-manage.py в {}. Добавление, проверка и применение пока недоступны.",
                                        accounts_dir.display()
                                    ))
                                    .size(11.0)
                                    .color(theme::ERROR),
                                )
                                .wrap(),
                            );
                        });
                    ui.add_space(6.0);
                }
                if action_in_flight {
                    ui.horizontal(|ui| {
                        ui.add(egui::Spinner::new().size(12.0));
                        ui.label(
                            RichText::new(if action_label.trim().is_empty() {
                                "Выполняется…"
                            } else {
                                action_label.as_str()
                            })
                            .size(10.5)
                            .color(theme::TEXT_MUTED),
                        );
                    });
                }
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new(format!("Серверы: {}", entries.len()))
                            .font(theme::bold(12.0))
                            .color(theme::TEXT),
                    );
                });
                ui.add_space(4.0);
                egui::ScrollArea::vertical()
                    .id_salt("mcp_servers_scroll")
                    .max_height(250.0)
                    .show(ui, |ui| {
                        if entries.is_empty() {
                            ui.label(
                                RichText::new("MCP-серверы не настроены")
                                    .size(11.0)
                                    .color(theme::TEXT_MUTED),
                            );
                            return;
                        }
                        for entry in &entries {
                            let name = mcp::entry_name(entry).to_string();
                            let desc = mcp::describe_entry(entry);
                            let enabled = mcp::entry_enabled(entry);
                            let status = statuses.get(&name);
                            let row = egui::Frame::default()
                                .fill(theme::CARD_FILL)
                                .corner_radius(egui::CornerRadius::same(10))
                                .inner_margin(egui::Margin::symmetric(10, 8))
                                .show(ui, |ui| {
                                    ui.set_width(ui.available_width());
                                    ui.horizontal(|ui| {
                                        let mut checked = enabled;
                                        let checkbox = ui.add_enabled(
                                            can_act,
                                            egui::Checkbox::new(&mut checked, "вкл"),
                                        );
                                        if checkbox
                                            .on_hover_text("Включить или выключить сервер")
                                            .changed()
                                        {
                                            toggle_request = Some((name.clone(), checked));
                                        }
                                        ui.vertical(|ui| {
                                            ui.label(
                                                RichText::new(&name)
                                                    .font(theme::bold(11.5))
                                                    .color(theme::TEXT),
                                            );
                                            ui.add(
                                                egui::Label::new(
                                                    RichText::new(&desc)
                                                        .size(10.5)
                                                        .color(theme::TEXT_MUTED),
                                                )
                                                .truncate(),
                                            );
                                            if pending_name.as_deref() == Some(name.as_str()) {
                                                ui.horizontal(|ui| {
                                                    ui.add(egui::Spinner::new().size(10.0));
                                                    ui.label(
                                                        RichText::new(if action_label.is_empty() {
                                                            "выполняется…"
                                                        } else {
                                                            action_label.as_str()
                                                        })
                                                        .size(10.5)
                                                        .color(theme::TEXT_MUTED),
                                                    );
                                                });
                                            } else if let Some(status) = status {
                                                let label = ui.add(
                                                    egui::Label::new(
                                                        RichText::new(&status.text)
                                                            .size(10.5)
                                                            .color(if status.ok {
                                                                theme::ACTIVE
                                                            } else {
                                                                theme::ERROR
                                                            }),
                                                    )
                                                    .wrap(),
                                                );
                                                if !status.tools.is_empty() {
                                                    label.on_hover_text(format!(
                                                        "Инструменты: {}",
                                                        status.tools.join(", ")
                                                    ));
                                                }
                                            } else {
                                                ui.label(
                                                    RichText::new("Не проверялся")
                                                        .size(10.5)
                                                        .color(theme::TEXT_MUTED),
                                                );
                                            }
                                        });
                                        ui.with_layout(
                                            egui::Layout::right_to_left(egui::Align::Center),
                                            |ui| {
                                                if ui
                                                    .add_enabled(
                                                        can_act,
                                                        egui::Button::new(
                                                            RichText::new("Удалить")
                                                                .size(10.5)
                                                                .color(if can_act {
                                                                    theme::ERROR
                                                                } else {
                                                                    theme::TEXT_MUTED
                                                                }),
                                                        )
                                                        .small(),
                                                    )
                                                    .on_hover_text("Удалить сервер и применить настройки")
                                                    .clicked()
                                                {
                                                    delete_request = Some(name.clone());
                                                }
                                                if ui
                                                    .add_enabled(
                                                        can_act,
                                                        egui::Button::new(
                                                            RichText::new("Проверить")
                                                                .size(10.5)
                                                                .color(if can_act {
                                                                    theme::TEXT
                                                                } else {
                                                                    theme::TEXT_MUTED
                                                                }),
                                                        )
                                                        .small(),
                                                    )
                                                    .on_hover_text("Проверить подключение через mcp-manage.py test")
                                                    .clicked()
                                                {
                                                    test_request = Some(name.clone());
                                                }
                                            },
                                        );
                                    });
                                });
                            let _ = row.response.on_hover_text(format!("MCP: {name}"));
                            ui.add_space(6.0);
                        }
                    });
                ui.separator();
                ui.label(
                    RichText::new("Добавить сервер")
                        .font(theme::bold(12.0))
                        .color(theme::TEXT),
                );
                ui.horizontal(|ui| {
                    let mut kind = form.kind;
                    ui.selectable_value(&mut kind, McpFormKind::Gmail, "Gmail");
                    ui.selectable_value(&mut kind, McpFormKind::Stdio, "Команда (stdio)");
                    ui.selectable_value(&mut kind, McpFormKind::Http, "HTTP / URL");
                    if kind != form.kind {
                        form.kind = kind;
                        if kind == McpFormKind::Gmail && form.name.trim().is_empty() {
                            form.name = "gmail".to_string();
                        }
                        form.error = None;
                    }
                });
                ui.add_space(4.0);
                ui.add_enabled_ui(!action_in_flight, |ui| {
                match form.kind {
                    McpFormKind::Gmail => {
                        mcp_caption(ui, "Имя");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.name)
                                .hint_text("gmail")
                                .desired_width(ui.available_width()),
                        );
                        mcp_caption(ui, "Email Gmail");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.gmail_email)
                                .hint_text("user@gmail.com")
                                .desired_width(ui.available_width()),
                        );
                        mcp_caption(ui, "Пароль приложения Google");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.gmail_password)
                                .password(true)
                                .hint_text("пароль приложения")
                                .desired_width(ui.available_width()),
                        );
                        ui.add(
                            egui::Label::new(
                                RichText::new(
                                    "Нужен пароль приложения Google (в аккаунте должна быть включена 2FA): myaccount.google.com/apppasswords. Обычный пароль от аккаунта не подходит.",
                                )
                                .size(10.0)
                                .color(theme::TEXT_MUTED),
                            )
                            .wrap(),
                        );
                        mcp_caption(ui, "Прокси (необязательно)");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.gmail_proxy)
                                .hint_text("http://127.0.0.1:17890")
                                .desired_width(ui.available_width()),
                        );
                    }
                    McpFormKind::Stdio => {
                        mcp_caption(ui, "Имя");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.name)
                                .hint_text("например files")
                                .desired_width(ui.available_width()),
                        );
                        mcp_caption(ui, "Команда");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.stdio_command)
                                .hint_text("npx или путь к программе")
                                .desired_width(ui.available_width()),
                        );
                        mcp_caption(ui, "Аргументы (по одному в строке)");
                        ui.add(
                            egui::TextEdit::multiline(&mut form.stdio_args)
                                .hint_text("-y
@modelcontextprotocol/server-filesystem
/path")
                                .desired_rows(3)
                                .desired_width(ui.available_width()),
                        );
                        mcp_caption(ui, "Переменные окружения KEY=VALUE (по одной в строке)");
                        ui.add(
                            egui::TextEdit::multiline(&mut form.stdio_env)
                                .hint_text("KEY=VALUE")
                                .desired_rows(2)
                                .desired_width(ui.available_width()),
                        );
                        mcp_caption(ui, "Рабочая папка (необязательно)");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.stdio_cwd)
                                .hint_text("/path/to/workdir")
                                .desired_width(ui.available_width()),
                        );
                    }
                    McpFormKind::Http => {
                        mcp_caption(ui, "Имя");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.name)
                                .hint_text("например docs")
                                .desired_width(ui.available_width()),
                        );
                        mcp_caption(ui, "URL");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.http_url)
                                .hint_text("https://example.com/mcp")
                                .desired_width(ui.available_width()),
                        );
                        mcp_caption(ui, "Токен (необязательно)");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.http_token)
                                .password(true)
                                .hint_text("Bearer-токен")
                                .desired_width(ui.available_width()),
                        );
                        mcp_caption(ui, "Переменная окружения токена (необязательно)");
                        ui.add(
                            egui::TextEdit::singleline(&mut form.http_token_env)
                                .hint_text("MCP_TOKEN")
                                .desired_width(ui.available_width()),
                        );
                    }
                }
                });
                if let Some(error) = &form.error {
                    ui.add_space(4.0);
                    ui.add(
                        egui::Label::new(
                            RichText::new(error)
                                .size(11.0)
                                .color(theme::ERROR),
                        )
                        .wrap(),
                    );
                }
                ui.add_space(8.0);
                let save_label = if action_in_flight {
                    if action_label.trim().is_empty() {
                        "Сохранение…".to_string()
                    } else {
                        action_label.clone()
                    }
                } else {
                    "Сохранить и подключить".to_string()
                };
                let save = ui.add_enabled(
                    can_act,
                    egui::Button::new(
                        RichText::new(save_label)
                            .font(theme::bold(11.0))
                            .color(if can_act {
                                theme::TEXT
                            } else {
                                theme::TEXT_MUTED
                            }),
                    ),
                );
                if save
                    .on_hover_text("Записать сервер в реестр, применить и проверить подключение")
                    .clicked()
                {
                    add_clicked = true;
                }
                ui.add_space(8.0);
                ui.separator();
                ui.add(
                    egui::Label::new(
                        RichText::new(
                            "Серверы подключаются к Codex; при смене аккаунта служба mcp-sync сама переподключит их.",
                        )
                        .size(10.5)
                        .color(theme::TEXT_MUTED),
                    )
                    .wrap(),
                );
                ui.label(
                    RichText::new(format!("Реестр: {}", registry_path.display()))
                        .size(10.0)
                        .color(theme::TEXT_MUTED),
                );
            });

        self.mcp_window_open = open;
        if let Some((name, enabled)) = toggle_request {
            self.mcp_set_enabled(&name, enabled);
        }
        if let Some(name) = delete_request {
            self.mcp_delete(&name);
        }
        if let Some(name) = test_request {
            self.mcp_test(&name);
        }
        if add_clicked {
            self.submit_mcp_form();
        }
    }

    fn health_details_window(&mut self, ctx: &egui::Context) {
        if !self.health_details_open {
            return;
        }
        let mut open = self.health_details_open;
        let health = self.health.clone();
        let health_error = self.health_error.clone();
        let last_repair = self.last_repair.clone();
        let version = self.version.clone();
        let version_error = self.version_error.clone();
        let diagnostics_in_flight = self.diagnostics_in_flight;
        let now_ms = util::now_millis();
        let mut diagnostics_clicked = false;
        egui::Window::new("Состояние системы")
            .open(&mut open)
            .resizable(true)
            .default_width(430.0)
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    let label = if diagnostics_in_flight {
                        "Сохранение отчёта…"
                    } else {
                        "Сохранить отчёт"
                    };
                    let button = ui.add_enabled(
                        !diagnostics_in_flight,
                        egui::Button::new(
                            RichText::new(label).size(11.0).color(if diagnostics_in_flight {
                                theme::TEXT_MUTED
                            } else {
                                theme::TEXT
                            }),
                        )
                        .small(),
                    );
                    if button
                        .on_hover_text("Сохранить архив диагностики для разбора проблем")
                        .clicked()
                    {
                        diagnostics_clicked = true;
                    }
                });
                ui.separator();
                egui::ScrollArea::vertical()
                    .max_height(390.0)
                    .show(ui, |ui| {
                        if let Some(err) = &health_error {
                            ui.add(
                                egui::Label::new(
                                    RichText::new(format!("Ошибка проверки: {err}"))
                                        .size(11.5)
                                        .color(theme::ERROR),
                                )
                                .wrap(),
                            );
                            ui.add_space(4.0);
                        }
                        if let Some(status) = &health {
                            if !status.summary.trim().is_empty() {
                                ui.label(
                                    RichText::new(&status.summary)
                                        .size(12.0)
                                        .color(theme::TEXT),
                                );
                            }
                            ui.label(
                                RichText::new(if status.ok {
                                    "Общий итог: всё в порядке"
                                } else {
                                    "Общий итог: есть проблемы"
                                })
                                .size(11.0)
                                .color(if status.ok { theme::ACTIVE } else { theme::ERROR }),
                            );
                            if status.checked_at_ms > 0 {
                                ui.label(
                                    RichText::new(format!(
                                        "Проверено {}",
                                        util::relative_time(status.checked_at_ms as f64, now_ms)
                                    ))
                                    .size(10.5)
                                    .color(theme::TEXT_MUTED),
                                );
                            }
                            if !status.summary.trim().is_empty() || status.checked_at_ms > 0 {
                                ui.add_space(4.0);
                            }
                            for item in &status.items {
                                ui.horizontal_top(|ui| {
                                    let (rect, _) = ui.allocate_exact_size(
                                        egui::vec2(10.0, 16.0),
                                        egui::Sense::hover(),
                                    );
                                    ui.painter().circle_filled(
                                        rect.center(),
                                        3.5,
                                        item.level.color(),
                                    );
                                    ui.vertical(|ui| {
                                        ui.spacing_mut().item_spacing.y = 1.0;
                                        ui.label(
                                            RichText::new(&item.title)
                                                .font(theme::bold(11.5))
                                                .color(theme::TEXT),
                                        );
                                        if !item.detail.trim().is_empty() {
                                            ui.add(
                                                egui::Label::new(
                                                    RichText::new(&item.detail)
                                                        .size(11.0)
                                                        .color(theme::TEXT_MUTED),
                                                )
                                                .wrap(),
                                            );
                                        }
                                    });
                                });
                                ui.add_space(3.0);
                            }
                            if let Some(quota) = &status.quota {
                                let mut parts = Vec::new();
                                if quota.stale {
                                    parts.push("данные устарели".to_string());
                                }
                                if quota.all_exhausted {
                                    parts.push("все аккаунты выжжены".to_string());
                                }
                                parts.push(format!("аккаунтов: {}", quota.accounts));
                                ui.label(
                                    RichText::new(format!("Лимиты: {}", parts.join(" · ")))
                                        .size(11.0)
                                        .color(theme::TEXT_MUTED),
                                );
                            }
                        } else if health_error.is_none() {
                            ui.label(
                                RichText::new("Проверка ещё выполняется…")
                                    .size(11.5)
                                    .color(theme::TEXT_MUTED),
                            );
                        }
                        if let Some(info) = &version {
                            let active = info.active_version();
                            if let Some(other) = info.other_available() {
                                ui.label(
                                    RichText::new(format!(
                                        "Codex: {active} · доступна также {} ({})",
                                        other.label, other.version
                                    ))
                                    .size(11.0)
                                    .color(theme::TEXT_MUTED),
                                );
                            } else if !active.is_empty() {
                                ui.label(
                                    RichText::new(format!("Codex: {active}"))
                                        .size(11.0)
                                        .color(theme::TEXT_MUTED),
                                );
                            }
                        }
                        if let Some(err) = &version_error {
                            ui.add(
                                egui::Label::new(
                                    RichText::new(format!("Версия Codex: {err}"))
                                        .size(11.0)
                                        .color(theme::ERROR),
                                )
                                .wrap(),
                            );
                        }
                        if let Some(repaired) = &last_repair {
                            ui.separator();
                            ui.label(
                                RichText::new("Последняя починка")
                                    .font(theme::bold(12.0))
                                    .color(theme::TEXT),
                            );
                            if !repaired.message.trim().is_empty() {
                                ui.add(
                                    egui::Label::new(
                                        RichText::new(&repaired.message)
                                            .size(11.0)
                                            .color(theme::TEXT_MUTED),
                                    )
                                    .wrap(),
                                );
                            }
                            for step in &repaired.steps {
                                let prefix = if step.ok {
                                    "Готово: "
                                } else {
                                    "Не вышло: "
                                };
                                ui.add(
                                    egui::Label::new(
                                        RichText::new(format!("{prefix}{}", step.text))
                                            .size(11.0)
                                            .color(if step.ok {
                                                theme::TEXT_MUTED
                                            } else {
                                                theme::ERROR
                                            }),
                                    )
                                    .wrap(),
                                );
                            }
                        }
                    });
            });
        self.health_details_open = open;
        if diagnostics_clicked {
            self.request_diagnostics();
        }
    }

    fn backups_window(&mut self, ctx: &egui::Context) {
        if !self.backups_open {
            return;
        }
        let mut open = self.backups_open;
        let list = self.backup_list.clone();
        let list_error = self.backup_list_error.clone();
        let list_in_flight = self.backup_list_in_flight;
        let create_in_flight = self.backup_create_in_flight;
        let restore_in_flight = self.backup_restore_in_flight;
        let restoring_path = self.backup_restoring_path.clone();
        let confirm_path = self.backup_restore_confirm.clone();
        let now_ms = util::now_millis();

        let mut refresh_clicked = false;
        let mut create_clicked = false;
        let mut new_confirm: Option<Option<String>> = None;
        let mut restore_path: Option<String> = None;

        egui::Window::new("Резервные копии")
            .open(&mut open)
            .resizable(true)
            .default_width(450.0)
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    let create_label = if create_in_flight {
                        "Создание копии…"
                    } else {
                        "Сделать копию"
                    };
                    let create = ui.add_enabled(
                        !create_in_flight && !restore_in_flight,
                        egui::Button::new(
                            RichText::new(create_label)
                                .font(theme::bold(11.0))
                                .color(if create_in_flight || restore_in_flight {
                                    theme::TEXT_MUTED
                                } else {
                                    theme::TEXT
                                }),
                        )
                        .small(),
                    );
                    if create
                        .on_hover_text("Создать резервную копию данных Codex")
                        .clicked()
                    {
                        create_clicked = true;
                    }
                    if list_in_flight {
                        ui.add(egui::Spinner::new().size(12.0));
                        ui.label(
                            RichText::new("загрузка списка…")
                                .size(10.5)
                                .color(theme::TEXT_MUTED),
                        );
                    } else if ui
                        .add(
                            egui::Button::new(
                                RichText::new("Обновить").size(11.0).color(theme::TEXT_MUTED),
                            )
                            .small(),
                        )
                        .on_hover_text("Перечитать список резервных копий")
                        .clicked()
                    {
                        refresh_clicked = true;
                    }
                });
                ui.label(
                    RichText::new(
                        "Восстановление заменит текущие данные Codex; перед этим создаётся страховочная копия.",
                    )
                    .size(10.5)
                    .color(theme::TEXT_MUTED),
                );
                ui.separator();

                egui::ScrollArea::vertical()
                    .max_height(340.0)
                    .show(ui, |ui| {
                        if let Some(err) = &list_error {
                            ui.add(
                                egui::Label::new(
                                    RichText::new(format!("Не удалось получить список копий: {err}"))
                                        .size(11.0)
                                        .color(theme::ERROR),
                                )
                                .wrap(),
                            );
                            ui.add_space(4.0);
                        }
                        let entries = list.as_ref().map(|l| l.backups.as_slice()).unwrap_or(&[]);
                        if let Some(l) = &list {
                            if !l.ok && l.backups.is_empty() {
                                let text = if l.message.trim().is_empty() {
                                    "Список копий недоступен".to_string()
                                } else {
                                    l.message.clone()
                                };
                                ui.label(
                                    RichText::new(text).size(11.0).color(theme::ERROR),
                                );
                            }
                        }
                        if entries.is_empty() {
                            if list_error.is_none()
                                && list
                                    .as_ref()
                                    .map_or(true, |l| l.ok || !l.backups.is_empty())
                            {
                                let text = if list_in_flight {
                                    "Загрузка списка резервных копий…"
                                } else {
                                    "Резервных копий пока нет"
                                };
                                ui.label(
                                    RichText::new(text).size(11.0).color(theme::TEXT_MUTED),
                                );
                            }
                            return;
                        }

                        for entry in entries {
                            let is_confirming = confirm_path.as_deref() == Some(entry.path.as_str());
                            let row = egui::Frame::default()
                                .fill(theme::CARD_FILL)
                                .corner_radius(egui::CornerRadius::same(10))
                                .inner_margin(egui::Margin::symmetric(10, 8))
                                .show(ui, |ui| {
                                    ui.set_width(ui.available_width());
                                    ui.horizontal(|ui| {
                                        ui.vertical(|ui| {
                                            let title = if !entry.label.trim().is_empty() {
                                                entry.label.trim().to_string()
                                            } else if !entry.name.trim().is_empty() {
                                                entry.name.trim().to_string()
                                            } else {
                                                entry.path.clone()
                                            };
                                            ui.label(
                                                RichText::new(&title)
                                                    .font(theme::bold(11.5))
                                                    .color(theme::TEXT),
                                            );
                                            let mut meta = Vec::new();
                                            if !entry.name.trim().is_empty()
                                                && entry.name.trim() != title
                                            {
                                                meta.push(entry.name.trim().to_string());
                                            }
                                            meta.push(fmt_size(entry.size));
                                            ui.label(
                                                RichText::new(meta.join(" · "))
                                                    .size(10.5)
                                                    .color(theme::TEXT_MUTED),
                                            );
                                        });
                                        ui.with_layout(
                                            egui::Layout::right_to_left(egui::Align::Center),
                                            |ui| {
                                                if restore_in_flight || create_in_flight {
                                                    if restoring_path.as_deref()
                                                        == Some(entry.path.as_str())
                                                    {
                                                        ui.add(egui::Spinner::new().size(12.0));
                                                        ui.label(
                                                            RichText::new("Восстановление…")
                                                                .size(10.5)
                                                                .color(theme::TEXT_MUTED),
                                                        );
                                                    }
                                                } else if !is_confirming {
                                                    if ui
                                                        .add(
                                                            egui::Button::new(
                                                                RichText::new("Восстановить")
                                                                    .size(10.5)
                                                                    .color(theme::TEXT),
                                                            )
                                                            .small(),
                                                        )
                                                        .on_hover_text(
                                                            "Восстановить данные из этой копии",
                                                        )
                                                        .clicked()
                                                    {
                                                        new_confirm =
                                                            Some(Some(entry.path.clone()));
                                                    }
                                                }
                                            },
                                        );
                                    });
                                    if is_confirming && !restore_in_flight && !create_in_flight {
                                        ui.add_space(4.0);
                                        ui.horizontal_wrapped(|ui| {
                                            ui.label(
                                                RichText::new("Точно восстановить?")
                                                    .font(theme::bold(11.0))
                                                    .color(theme::NOT_IN_POOL),
                                            );
                                            if ui
                                                .add(
                                                    egui::Button::new(
                                                        RichText::new("Да")
                                                            .font(theme::bold(10.5))
                                                            .color(theme::TEXT),
                                                    )
                                                    .small(),
                                                )
                                                .on_hover_text("Подтвердить восстановление")
                                                .clicked()
                                            {
                                                restore_path = Some(entry.path.clone());
                                            }
                                            if ui
                                                .add(
                                                    egui::Button::new(
                                                        RichText::new("Отмена")
                                                            .size(10.5)
                                                            .color(theme::TEXT_MUTED),
                                                    )
                                                    .small(),
                                                )
                                                .clicked()
                                            {
                                                new_confirm = Some(None);
                                            }
                                        });
                                    }
                                });
                            let mut tip = format!("Файл: {}", entry.path);
                            if entry.created_ms > 0 {
                                tip.push_str(&format!(
                                    "\nСоздана: {}",
                                    util::relative_time(entry.created_ms as f64, now_ms)
                                ));
                            }
                            if entry.mtime_ms > 0 {
                                tip.push_str(&format!(
                                    "\nИзменена: {}",
                                    util::relative_time(entry.mtime_ms as f64, now_ms)
                                ));
                            }
                            let _ = row.response.on_hover_text(tip);
                            ui.add_space(6.0);
                        }
                    });
            });

        self.backups_open = open;
        if let Some(confirm) = new_confirm {
            self.backup_restore_confirm = confirm;
        }
        if refresh_clicked {
            self.request_backup_list();
        }
        if create_clicked {
            self.request_backup_create();
        }
        if let Some(path) = restore_path {
            self.request_restore(&path);
        }
    }

    fn bottom_panel(&mut self, ctx: &egui::Context) {
        let mut problems = Vec::new();
        if let Some(err) = &self.pool_error {
            problems.push(format!("Хранилище пула: {err}"));
        }
        if let Some(err) = &self.users_error {
            problems.push(format!("Файл аккаунтов: {err}"));
        }
        if let Some(err) = &self.limits_error {
            problems.push(format!("Лимиты: {err}"));
        }
        if problems.is_empty() {
            return;
        }

        egui::TopBottomPanel::bottom("bottom_panel")
            .frame(
                egui::Frame::default()
                    .inner_margin(egui::Margin::symmetric(16, 8))
                    .fill(theme::PANEL),
            )
            .show(ctx, |ui| {
                ui.spacing_mut().item_spacing.y = 2.0;
                for problem in &problems {
                    ui.add(
                        egui::Label::new(RichText::new(problem).size(12.0).color(theme::ERROR))
                            .wrap(),
                    );
                }
            });
    }

    fn central_panel(&mut self, ctx: &egui::Context, rows: &[RowData], now_secs: u64, now_ms: u64) {
        let query = self.search.trim().to_lowercase();
        let visible: Vec<&RowData> = if query.is_empty() {
            rows.iter().collect()
        } else {
            rows.iter()
                .filter(|row| row.email.to_lowercase().contains(&query))
                .collect()
        };

        let mut hovered = HashSet::new();
        let mut add_requested = false;

        egui::CentralPanel::default()
            .frame(
                egui::Frame::default()
                    .inner_margin(egui::Margin::symmetric(12, 8))
                    .fill(theme::BG),
            )
            .show(ctx, |ui| {
                egui::ScrollArea::vertical()
                    .auto_shrink([false, false])
                    .show(ui, |ui| {
                        if visible.is_empty() {
                            ui.add_space(24.0);
                            ui.vertical_centered(|ui| {
                                if rows.is_empty() {
                                    ui.label(
                                        RichText::new("Аккаунтов пока нет")
                                            .size(13.0)
                                            .color(theme::TEXT_MUTED),
                                    );
                                    ui.add_space(8.0);
                                    add_requested = ui.button("Добавить аккаунт").clicked();
                                } else {
                                    ui.label(
                                        RichText::new("Ничего не найдено")
                                            .size(13.0)
                                            .color(theme::TEXT_MUTED),
                                    );
                                }
                            });
                            return;
                        }
                        for row in &visible {
                            if self.draw_row(ui, row, now_secs, now_ms) {
                                hovered.insert(row.key.clone());
                            }
                        }
                    });
            });

        self.hovered_rows = hovered;
        if add_requested {
            self.form.open_add();
        }
    }

    fn draw_row(&mut self, ui: &mut egui::Ui, row: &RowData, now_secs: u64, now_ms: u64) -> bool {
        let user = self.user_for(&row.key).cloned();
        let limits_account = row
            .pool_index
            .and_then(|index| self.limits_account(index))
            .cloned();
        let quota = limits_account.as_ref().and_then(|a| a.quota.as_ref());
        let limits_label = limits_account
            .as_ref()
            .map(|account| {
                if account.current {
                    format!("{} · текущий по лимитам", account.label)
                } else {
                    account.label.clone()
                }
            })
            .unwrap_or_default();
        let login_state = self.logins.get(&row.key);
        let login_running = login_state.is_some();
        let login_cancelling = login_state.map_or(false, |s| s.cancelling);
        let login_elapsed = login_state.map_or(0, |s| s.started.elapsed().as_secs());
        let login_note = self.login_notes.get(&row.key).cloned();
        let selected = self.selected.as_deref() == Some(row.key.as_str());
        let hovered = self.hovered_rows.contains(&row.key);
        let limits_loaded = self.limits.is_some();

        let mut select_requested = false;
        let mut pin_requested = false;
        let mut login_requested = false;
        let mut cancel_requested = false;
        let mut edit_requested = false;
        let mut email_copy_requested = false;
        let mut delete_requested = false;

        let mut hover = limits_label;
        if let Some(quota) = quota {
            if !quota.extras.is_empty() {
                hover.push_str(&format!("\n{}", quota.extras.join(" · ")));
            }
        }

        let hover_t = ui.ctx().animate_bool_with_time(
            egui::Id::new(("card_hover", &row.key)),
            hovered,
            0.10,
        );
        let card = theme::card_frame_t(selected, hover_t).show(ui, |ui| {
            ui.set_width(ui.available_width());

            // Строка 1: аватар, email с мета-строкой и бейджами, справа код и действия.
            ui.horizontal_top(|ui| {
                ui.spacing_mut().item_spacing.x = 8.0;

                let avatar = theme::avatar(ui, &row.email, 36.0);
                if row.active || row.next_up {
                    theme::paint_status_badge(ui.painter(), avatar.rect, theme::ACTIVE);
                }
                if avatar.clicked() {
                    select_requested = true;
                }

                let reserve = if login_running {
                    224.0
                } else if row.login_expired && !row.login_blocked {
                    240.0
                } else if row.login_blocked {
                    150.0
                } else {
                    96.0
                };
                ui.vertical(|ui| {
                    ui.spacing_mut().item_spacing.y = 3.0;
                    ui.set_width((ui.available_width() - reserve).max(80.0));
                    ui.horizontal(|ui| {
                        ui.spacing_mut().item_spacing.x = 6.0;
                        let email_response = ui.add(
                            egui::Label::new(
                                RichText::new(&row.email).font(theme::bold(14.0)).color(theme::TEXT),
                            )
                            .sense(egui::Sense::click())
                            .truncate(),
                        );
                        if email_response.clicked() {
                            select_requested = true;
                        }
                    });
                    let last_used = row
                        .last_used_ms
                        .map(|ms| util::relative_time(ms, now_ms))
                        .unwrap_or_else(|| "не использовался".to_string());
                    ui.horizontal(|ui| {
                        ui.spacing_mut().item_spacing.x = 5.0;
                        ui.label(
                            RichText::new(last_used)
                                .size(11.0)
                                .color(theme::TEXT_MUTED),
                        );
                        if let Some(vm_status) = row.vm_status {
                            let color = match vm_status {
                                vm::VmStatus::Online => theme::ACTIVE,
                                vm::VmStatus::Offline => theme::ERROR,
                                vm::VmStatus::NoVm => theme::OFF,
                            };
                            theme::badge(ui, vm_status.label(), color);
                        }
                        if row.login_blocked {
                            let badge = egui::Frame::default()
                                .fill(theme::OFF.gamma_multiply(0.16))
                                .corner_radius(egui::CornerRadius::same(255))
                                .inner_margin(egui::Margin::symmetric(8, 1))
                                .show(ui, |ui| {
                                    ui.label(
                                        RichText::new("Заблокирован OpenAI")
                                            .font(theme::bold(11.0))
                                            .color(theme::OFF),
                                    );
                                });
                            badge.response.on_hover_text(
                                "Аккаунт удалён или деактивирован OpenAI — вход невозможен",
                            );
                        } else if row.login_expired && !login_running {
                            let badge = egui::Frame::default()
                                .fill(theme::ERROR.gamma_multiply(0.16))
                                .corner_radius(egui::CornerRadius::same(255))
                                .inner_margin(egui::Margin::symmetric(8, 1))
                                .show(ui, |ui| {
                                    ui.label(
                                        RichText::new("Вход истёк")
                                            .font(theme::bold(11.0))
                                            .color(theme::ERROR),
                                    );
                                });
                            badge
                                .response
                                .on_hover_text("Нужно войти заново: срок действия входа истёк");
                        }
                        if row.active && !row.login_expired && !row.next_up {
                            theme::badge(ui, "Активный", theme::ACTIVE);
                        }
                        if row.next_up {
                            theme::badge(ui, "Следующий", theme::ACTIVE);
                        }
                        if row.pinned {
                            theme::badge(ui, "Закреплён", theme::PINNED);
                        }
                        if !row.in_pool {
                            theme::badge(ui, "Нет в пуле", theme::NOT_IN_POOL);
                        }
                        if row.in_pool && !row.enabled {
                            theme::badge(ui, "Выключен", theme::OFF);
                        }
                        if !login_running {
                            if let Some(note) = &login_note {
                                theme::badge(
                                    ui,
                                    &note.text,
                                    if note.ok { theme::ACTIVE } else { theme::ERROR },
                                );
                            }
                        }
                    });
                });

                let right_rect = egui::Rect::from_min_size(egui::pos2(ui.max_rect().right() - reserve, ui.max_rect().top()), egui::vec2(reserve, 28.0)); ui.allocate_new_ui(egui::UiBuilder::new().max_rect(right_rect), |ui| { ui.vertical(|ui| {
                    ui.set_width(reserve);
                    if row.banned {
                        // У забаненного аккаунта единственное действие —
                        // удалить из пула (кнопка рисуется поверх затемнения).
                        return;
                    }
                    ui.allocate_ui_with_layout(egui::vec2(reserve, 28.0), egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        ui.spacing_mut().item_spacing.x = 4.0;
                        if theme::icon_button(ui, theme::Icon::Copy, "Копировать email").clicked() {
                            email_copy_requested = true;
                        }
                        if user.is_some()
                            && theme::icon_button(ui, theme::Icon::Edit, "Изменить").clicked()
                        {
                            edit_requested = true;
                        }
                        if login_running {
                            // right_to_left: кнопка отмены — правее всех, затем статус и спиннер.
                            if !login_cancelling {
                                let cancel_button = ui.add(
                                    egui::Button::new(
                                        RichText::new("Отменить")
                                            .font(theme::bold(10.5))
                                            .color(theme::TEXT),
                                    )
                                    .small(),
                                );
                                if cancel_button.on_hover_text("Отменить вход").clicked() {
                                    cancel_requested = true;
                                }
                            }
                            let status_text = if login_cancelling {
                                "Отмена…".to_string()
                            } else {
                                format!("Вход… {}", fmt_clock(login_elapsed))
                            };
                            ui.label(
                                RichText::new(status_text)
                                    .size(10.5)
                                    .color(if login_cancelling {
                                        theme::NOT_IN_POOL
                                    } else {
                                        theme::TEXT_MUTED
                                    }),
                            );
                            ui.spinner();
                        } else if row.login_blocked {
                            // Вход невозможен: аккаунт удалён/деактивирован OpenAI —
                            // предлагаем полностью удалить его и освободить прокси.
                            let delete_button = ui.add(
                                egui::Button::new(
                                    RichText::new("Удалить")
                                        .font(theme::bold(10.5))
                                        .color(theme::ERROR),
                                )
                                .small(),
                            );
                            if delete_button
                                .on_hover_text("Удалить аккаунт из системы и освободить прокси")
                                .clicked()
                            {
                                delete_requested = true;
                            }
                        } else if row.login_expired {
                            // Повторная активация входа — в том числе для аккаунтов из пула.
                            let activate = ui.add(
                                egui::Button::new(
                                    RichText::new("Активировать вход")
                                        .font(theme::bold(10.5))
                                        .color(theme::TEXT),
                                )
                                .small(),
                            );
                            if activate
                                .on_hover_text("Войти заново: срок действия входа истёк")
                                .clicked()
                            {
                                login_requested = true;
                            }
                            if row.in_pool
                                && !row.pinned
                                && theme::icon_button(ui, theme::Icon::Pin, "Закрепить").clicked()
                            {
                                pin_requested = true;
                            }
                        } else if row.in_pool {
                            if !row.pinned
                                && theme::icon_button(ui, theme::Icon::Pin, "Закрепить").clicked()
                            {
                                pin_requested = true;
                            }
                        } else if theme::icon_button(ui, theme::Icon::Key, "Войти").clicked() {
                            login_requested = true;
                        }
                    });
                }); });
            });

            ui.add_space(8.0);

            // Лимиты шкалами.
            let has_windows = quota
                .map(|q| q.five_hour.is_some() || q.week.is_some())
                .unwrap_or(false);
            let snapshot_secs = self.limits_snapshot_secs();
            if let Some(quota) = quota.filter(|_| has_windows) {
                ui.push_id(&row.key, |ui| { theme::limit_bar(ui, "5 часов", quota.five_hour.as_ref(), now_secs, snapshot_secs, row.highlight_reset);
                theme::limit_bar(ui, "Неделя", quota.week.as_ref(), now_secs, snapshot_secs, false); });
            } else {
                let text = if !limits_loaded {
                    "лимиты загружаются…"
                } else if limits_account.is_none() {
                    "нет записи о лимитах"
                } else {
                    "лимиты появятся после первого запроса"
                };
                theme::empty_limits(ui, text);
            }
        });


        if row.banned {
            // Забаненный аккаунт: затемняем карточку и оставляем одну кнопку.
            ui.painter().rect_filled(
                card.response.rect,
                egui::CornerRadius::same(14),
                egui::Color32::from_black_alpha(150),
            );
            let btn_rect =
                egui::Rect::from_center_size(card.response.rect.center(), egui::vec2(170.0, 30.0));
            if ui
                .put(
                    btn_rect,
                    egui::Button::new(RichText::new("Удалить из пула").strong()),
                )
                .clicked()
            {
                match storage::remove_pool_account(&self.paths.pool, &row.email) {
                    Ok(Some(removed)) => {
                        let email = row.email.clone();
                        self.reload_pool();
                        self.notify_action(
                            format!("Удалено из пула: {email}"),
                            false,
                            Some(ToastAction::RestorePool {
                                email,
                                account: removed,
                            }),
                        );
                    }
                    Ok(None) => {
                        self.notify(format!("Не найдено в пуле: {}", row.email), true);
                    }
                    Err(err) => self.notify(format!("Не удалось удалить: {err}"), true),
                }
            }
        }

        if (row.active || row.next_up) && !selected && !row.banned {
            ui.painter().rect_stroke(
                card.response.rect,
                egui::CornerRadius::same(14),
                egui::Stroke::new(1.5_f32, theme::ACTIVE.gamma_multiply(0.55)),
                egui::StrokeKind::Inside,
            );
        }

        let row_hovered = card.response.hovered();
        if !hover.is_empty() {
            card.response.on_hover_text(hover);
        }

        ui.add_space(6.0);

        if select_requested {
            self.selected = Some(row.key.clone());
        }
        if email_copy_requested {
            ui.ctx().copy_text(row.email.clone());
            self.notify("Email скопирован", false);
        }
        if edit_requested {
            if let Some(user) = &user {
                self.form.open_edit(user);
            }
        }
        if pin_requested {
            if let Some(index) = row.pool_index {
                self.pin_account(index);
            }
        }
        if login_requested {
            let email = user
                .as_ref()
                .map(|u| u.email.clone())
                .unwrap_or_else(|| row.email.clone());
            self.start_login(&email);
        }
        if cancel_requested {
            self.cancel_login(&row.key);
        }
        if delete_requested {
            self.pending_delete = Some(row.email.clone());
        }
        row_hovered
    }

    fn delete_confirm_window(&mut self, ctx: &egui::Context) {
        let Some(email) = self.pending_delete.clone() else {
            return;
        };
        let mut close = false;
        let mut confirm = false;
        egui::Window::new("Удалить аккаунт?")
            .collapsible(false)
            .resizable(false)
            .order(egui::Order::Foreground)
            .anchor(egui::Align2::CENTER_CENTER, egui::vec2(0.0, 0.0))
            .show(ctx, |ui| {
                ui.set_max_width(360.0);
                ui.label(
                    RichText::new(format!("Удалить {email}?"))
                        .font(theme::bold(15.0))
                        .color(theme::TEXT),
                );
                ui.add_space(6.0);
                ui.label(
                    RichText::new(
                        "Аккаунт заблокирован OpenAI. Он будет удалён из списка вместе с сохранёнными данными для входа, а его прокси освободится. Вернуть аккаунт будет нельзя.",
                    )
                    .size(12.5)
                    .color(theme::TEXT_MUTED),
                );
                ui.add_space(12.0);
                ui.horizontal(|ui| {
                    if ui.button(RichText::new("Отмена").size(12.5)).clicked() {
                        close = true;
                    }
                    if ui
                        .add(
                            egui::Button::new(
                                RichText::new("Удалить")
                                    .font(theme::bold(12.5))
                                    .color(theme::ERROR),
                            ),
                        )
                        .clicked()
                    {
                        confirm = true;
                    }
                });
            });
        if confirm {
            self.pending_delete = None;
            self.perform_delete_account(&email);
        } else if close {
            self.pending_delete = None;
        }
    }

    fn account_proxies_path(&self) -> PathBuf {
        if let Some(path) = std::env::var_os("AUTO_LOGIN_ACCOUNT_PROXIES") {
            if !path.is_empty() {
                return PathBuf::from(path);
            }
        }
        if let Some(dir) = std::env::var_os("CODEX_MULTI_AUTH_DIR") {
            if !dir.is_empty() {
                return PathBuf::from(dir).join("account-proxies.json");
            }
        }
        self.paths
            .pool
            .parent()
            .map(|dir| dir.join("account-proxies.json"))
            .unwrap_or_else(|| PathBuf::from("account-proxies.json"))
    }

    fn perform_delete_account(&mut self, email: &str) {
        let email = email.to_string();
        {
            let mut errors: Vec<String> = Vec::new();
            match storage::remove_pool_account(&self.paths.pool, &email) {
                Ok(Some(_)) | Ok(None) => {}
                Err(err) => errors.push(format!("пул: {err}")),
            }
            match storage::delete_user_account(&self.paths.accounts, &email) {
                Ok(_) => {}
                Err(err) => errors.push(format!("accounts.txt: {err}")),
            }
            let proxies_path = self.account_proxies_path();
            if let Err(err) = storage::remove_account_proxy_binding(&proxies_path, &email) {
                errors.push(format!("прокси: {err}"));
            }
            if let Err(err) = storage::delete_deactivated_marker(&email) {
                errors.push(format!("метка deactivated: {err}"));
            }
            self.reload_pool();
            self.invalidate_limits();
            self.reload_users();
            if errors.is_empty() {
                self.notify(format!("Аккаунт удалён: {email}"), false);
            } else {
                self.notify(
                    format!("Аккаунт удалён не полностью ({email}): {}", errors.join("; ")),
                    true,
                );
            }
        }
    }
}

impl eframe::App for App {
    fn update(&mut self, ctx: &egui::Context, frame: &mut eframe::Frame) {
        App::update(self, ctx, frame);
    }
}

/// Сумма использованных процентов недельных лимитов по аккаунтам с данными.
/// None — ни у одного аккаунта нет недельных данных.
fn weekly_spent_total_from(limits: &LimitsData) -> Option<f64> {
    let mut total = 0.0;
    let mut count = 0usize;
    for account in &limits.accounts {
        if let Some(percent) = account
            .quota
            .as_ref()
            .and_then(|q| q.week.as_ref())
            .and_then(|w| w.used_percent_value())
        {
            total += percent;
            count += 1;
        }
    }
    if count > 0 {
        Some(total)
    } else {
        None
    }
}

/// Таймер входа вида «0:42».
fn fmt_clock(secs: u64) -> String {
    format!("{}:{:02}", secs / 60, secs % 60)
}

/// Размер файла по-русски: «512 Б», «12,5 КБ», «3,4 МБ».
fn fmt_size(bytes: u64) -> String {
    let value = bytes as f64;
    if value < 1024.0 {
        format!("{bytes} Б")
    } else if value < 1024.0 * 1024.0 {
        format!("{} КБ", util::fmt_number(value / 1024.0))
    } else if value < 1024.0 * 1024.0 * 1024.0 {
        format!("{} МБ", util::fmt_number(value / (1024.0 * 1024.0)))
    } else {
        format!(
            "{} ГБ",
            util::fmt_number(value / (1024.0 * 1024.0 * 1024.0))
        )
    }
}

/// Компактный индикатор статуса: цветной кружок + подпись, подсказка при наведении.
fn paint_status_chip(
    ui: &mut egui::Ui,
    label: &str,
    color: egui::Color32,
    tip: &str,
) -> egui::Response {
    let font = egui::FontId::proportional(11.0);
    let galley = ui
        .painter()
        .layout_no_wrap(label.to_string(), font, theme::TEXT_MUTED);
    let dot = 7.0_f32;
    let gap = 4.0_f32;
    let size = egui::vec2(dot + gap + galley.size().x, 18.0);
    let (rect, response) = ui.allocate_exact_size(size, egui::Sense::hover());
    let painter = ui.painter();
    painter.circle_filled(egui::pos2(rect.left() + dot / 2.0, rect.center().y), 3.5, color);
    painter.galley(
        egui::pos2(
            rect.left() + dot + gap,
            rect.center().y - galley.size().y / 2.0,
        ),
        galley,
        theme::TEXT_MUTED,
    );
    if tip.is_empty() {
        response
    } else {
        response.on_hover_text(tip)
    }
}

fn item_tip(item: &HealthItem) -> String {
    let detail = if item.detail.trim().is_empty() {
        if item.ok {
            "в порядке".to_string()
        } else {
            "есть проблема".to_string()
        }
    } else {
        item.detail.trim().to_string()
    };
    format!("{}: {}", item.title, detail)
}

fn item_chip(status: &HealthStatus, id: &str, label: &str) -> StatusChip {
    match status.item(id) {
        Some(item) => StatusChip {
            label: label.to_string(),
            color: item.level.color(),
            tip: item_tip(item),
        },
        None => StatusChip {
            label: label.to_string(),
            color: theme::OFF,
            tip: format!("{label}: нет данных проверки"),
        },
    }
}

/// Ключевые индикаторы шапки: Прокси (relay+internet), Роутер, Приложение, Лимиты, Диск.
fn build_status_chips(status: &HealthStatus, now_ms: u64) -> Vec<StatusChip> {
    let mut chips = Vec::new();

    let proxy_items: Vec<&HealthItem> = ["relay", "internet"]
        .iter()
        .filter_map(|id| status.item(id))
        .collect();
    if proxy_items.is_empty() {
        chips.push(StatusChip {
            label: "Прокси".to_string(),
            color: theme::OFF,
            tip: "Прокси: нет данных проверки".to_string(),
        });
    } else {
        let level = proxy_items
            .iter()
            .map(|item| item.level)
            .reduce(|a, b| a.worst(b))
            .unwrap_or(Level::Ok);
        let tip = proxy_items
            .iter()
            .map(|item| item_tip(item))
            .collect::<Vec<_>>()
            .join("\n");
        chips.push(StatusChip {
            label: "Прокси".to_string(),
            color: level.color(),
            tip,
        });
    }

    chips.push(item_chip(status, "router", "Роутер"));
    chips.push(item_chip(status, "app", "Приложение"));

    let mut limits = item_chip(status, "limits", "Лимиты");
    if let Some(quota) = &status.quota {
        let ago = if let Some(ms) = quota.updated_at_ms {
            Some(util::relative_time(ms as f64, now_ms))
        } else if let Some(min) = quota.age_min {
            if min.is_finite() {
                let secs = (min.max(0.0) * 60.0).round() as u64;
                Some(if secs < 10 {
                    "только что".to_string()
                } else {
                    format!("{} назад", util::duration_ru(secs))
                })
            } else {
                None
            }
        } else {
            None
        };
        if let Some(ago) = ago {
            limits.label = format!("Лимиты: {ago}");
        }
        let mut extras = Vec::new();
        if quota.stale {
            extras.push("данные устарели".to_string());
            if limits.color == theme::ACTIVE || limits.color == theme::OFF {
                limits.color = theme::NOT_IN_POOL;
            }
        }
        if quota.all_exhausted {
            extras.push("все аккаунты выжжены".to_string());
            if limits.color == theme::ACTIVE {
                limits.color = theme::NOT_IN_POOL;
            }
        }
        extras.push(format!("аккаунтов: {}", quota.accounts));
        limits.tip = format!("{}\n{}", limits.tip, extras.join(" · "));
    }
    chips.push(limits);

    chips.push(item_chip(status, "disk", "Диск"));

    // Проблемные пункты, которых нет в основной строке: службы, данные, версия.
    for (id, label) in [
        ("services", "Службы"),
        ("storage", "Данные"),
        ("version", "Версия"),
    ] {
        if let Some(item) = status.item(id) {
            if item.level != Level::Ok || !item.ok {
                chips.push(StatusChip {
                    label: label.to_string(),
                    color: item.level.color(),
                    tip: item_tip(item),
                });
            }
        }
    }

    // Страховка: если общий итог плохой, а всё показанное зелёное — не прячем проблему.
    if !status.ok
        && !chips
            .iter()
            .any(|chip| chip.color == theme::ERROR || chip.color == theme::NOT_IN_POOL)
    {
        chips.push(StatusChip {
            label: "Есть проблемы".to_string(),
            color: theme::ERROR,
            tip: if status.summary.trim().is_empty() {
                "Проверьте подробности".to_string()
            } else {
                status.summary.clone()
            },
        });
    }
    chips
}

/// «1 аккаунт», «3 аккаунта», «5 аккаунтов».
fn accounts_word(n: usize) -> String {
    let word = match (n % 10, n % 100) {
        (1, r) if r != 11 => "аккаунт",
        (2..=4, r) if !(12..=14).contains(&r) => "аккаунта",
        _ => "аккаунтов",
    };
    format!("{n} {word}")
}

#[cfg(test)]
mod sort_tests {
    use super::row_sort_key;

    /// Короткий конструктор ключа: (top, pinned, banned, five, week).
    fn key(
        top: bool,
        pinned: bool,
        banned: bool,
        five: Option<(bool, Option<i64>, f64)>,
        week: Option<(bool, Option<i64>)>,
    ) -> (u8, i64, u8) {
        row_sort_key(top, pinned, banned, false, false, five, week)
    }

    #[test]
    fn weekly_total_sums_percents_without_average_or_cap() {
        use crate::limits::{LimitsAccount, LimitsData, QuotaView, WindowView};
        let limit = |percent: f64| LimitsAccount {
            index: None,
            label: String::new(),
            current: false,
            quota: Some(QuotaView {
                week: Some(WindowView {
                    used_percent: Some(percent),
                    ..Default::default()
                }),
                ..Default::default()
            }),
        };
        let data = LimitsData {
            accounts: vec![limit(50.0), limit(80.0), LimitsAccount::default()],
            ..Default::default()
        };
        assert_eq!(crate::weekly_spent_total_from(&data), Some(130.0));

        let many: Vec<LimitsAccount> = (0..11).map(|_| limit(100.0)).collect();
        let capped = LimitsData {
            accounts: many,
            ..Default::default()
        };
        assert_eq!(crate::weekly_spent_total_from(&capped), Some(1100.0));
        assert_eq!(
            crate::weekly_spent_total_from(&LimitsData::default()),
            None
        );
    }

    #[test]
    fn login_expired_goes_below_everything() {
        // Истёкший вход — в самом низу, даже ниже бана, «следующего» и закреплённых.
        let expired = row_sort_key(
            true,
            true,
            false,
            true,
            false,
            Some((false, None, 100.0)),
            None,
        );
        let banned = key(true, false, true, Some((false, None, 100.0)), None);
        let top = key(true, false, false, Some((false, None, 100.0)), None);
        assert!(top < banned);
        assert!(banned < expired);
        assert_eq!(expired.0, 6);
        assert_eq!(banned.0, 5);
    }

    #[test]
    fn login_blocked_without_expired_goes_to_group_7() {
        let blocked = row_sort_key(
            true,
            false,
            false,
            false,
            true,
            Some((false, None, 100.0)),
            None,
        );
        assert_eq!(blocked.0, 7);
        let healthy = key(false, false, false, Some((false, None, 100.0)), None);
        assert!(healthy < blocked);
    }

    #[test]
    fn login_blocked_goes_below_expired() {
        let expired = row_sort_key(
            true,
            false,
            false,
            true,
            false,
            Some((false, None, 100.0)),
            None,
        );
        let blocked = row_sort_key(
            true,
            true,
            false,
            true,
            true,
            Some((false, None, 100.0)),
            None,
        );
        assert!(expired < blocked);
        assert_eq!(blocked.0, 7);
    }

    #[test]
    fn top_is_always_first() {
        let top = key(true, false, false, None, None);
        let healthy = key(false, false, false, Some((false, None, 90.0)), None);
        let burned = key(false, false, false, Some((true, Some(60), 0.0)), None);
        assert!(top < healthy);
        assert!(top < burned);
    }

    #[test]
    fn available_sorted_by_remaining_desc() {
        // Больше остаток — выше: этот пойдёт работать раньше.
        let more = key(false, false, false, Some((false, None, 70.0)), None);
        let less = key(false, false, false, Some((false, None, 10.0)), None);
        assert!(more < less);
        // Доступные — выше выжженных по 5h.
        let burned = key(false, false, false, Some((true, None, 0.0)), None);
        assert!(less < burned);
    }

    #[test]
    fn burned_sorted_by_reset_time() {
        let soon = key(false, false, false, Some((true, Some(60), 0.0)), None);
        let later = key(false, false, false, Some((true, Some(3600), 0.0)), None);
        assert!(soon < later);
        // Без времени сброса — ниже тех, у которого время известно.
        let unknown = key(false, false, false, Some((true, None, 0.0)), None);
        assert!(later < unknown);
    }

    #[test]
    fn week_burned_below_five_hour_group() {
        let five = key(false, false, false, Some((true, Some(60), 0.0)), None);
        let week = key(
            false,
            false,
            false,
            Some((true, Some(60), 0.0)),
            Some((true, Some(7200))),
        );
        assert!(five < week);
        // Внутри недельной группы — раньше сбросится недели, выше.
        let week_later = key(false, false, false, None, Some((true, Some(99999))));
        assert!(week < week_later);
    }

    #[test]
    fn no_data_above_banned() {
        let week = key(false, false, false, None, Some((true, Some(100))));
        let none = key(false, false, false, None, None);
        let banned = key(false, false, true, Some((true, Some(60), 0.0)), None);
        assert!(week < none);
        assert!(none < banned);
    }

    #[test]
    fn banned_is_below_top_too() {
        let top = key(true, false, false, None, None);
        let banned = key(true, false, true, None, None);
        assert!(top < banned);
    }

    #[test]
    fn pinned_rises_within_group() {
        let pinned = key(false, true, false, Some((false, None, 50.0)), None);
        let unpinned = key(false, false, false, Some((false, None, 50.0)), None);
        assert!(pinned < unpinned);
    }
}

#[cfg(test)]
mod auto_login_tests {
    use super::{auto_login_allowed, auto_login_pause_secs, pick_auto_login_target};
    use std::time::{Duration, Instant};

    #[test]
    fn does_not_start_while_any_login_active() {
        let now = Instant::now();
        let eligible = vec!["a@example.com", "b@example.com"];
        assert_eq!(
            pick_auto_login_target(true, None, now, eligible.clone()),
            None
        );
        // Даже если пауза уже прошла, при активном входе автовход не стартует.
        let past = Some(now - Duration::from_secs(1));
        assert_eq!(pick_auto_login_target(true, past, now, eligible), None);
    }

    #[test]
    fn does_not_start_during_pause() {
        let now = Instant::now();
        let next_at = Some(now + Duration::from_secs(90));
        let eligible = vec!["a@example.com", "b@example.com"];
        assert!(!auto_login_allowed(false, next_at, now));
        assert_eq!(pick_auto_login_target(false, next_at, now, eligible), None);
    }

    #[test]
    fn after_pause_starts_exactly_one_first_target() {
        let now = Instant::now();
        let next_at = Some(now - Duration::from_secs(1));
        let eligible = vec!["a@example.com", "b@example.com"];
        assert!(auto_login_allowed(false, next_at, now));
        assert_eq!(
            pick_auto_login_target(false, next_at, now, eligible),
            Some("a@example.com")
        );
        assert_eq!(pick_auto_login_target::<&str>(false, None, now, vec![]), None);
    }

    #[test]
    fn pause_is_between_90_and_180_seconds() {
        assert_eq!(auto_login_pause_secs(0), 90);
        assert_eq!(auto_login_pause_secs(90), 180);
        assert_eq!(auto_login_pause_secs(91), 90);
        assert_eq!(auto_login_pause_secs(u64::MAX), 90 + u64::MAX % 91);
        for seed in 0..1000u64 {
            let secs = auto_login_pause_secs(seed);
            assert!((90..=180).contains(&secs), "seed {seed}: {secs}");
        }
    }
}
