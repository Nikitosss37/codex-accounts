// Окно добавления и правки аккаунта.

use eframe::egui::{self, Align2, RichText};
use std::time::{SystemTime, UNIX_EPOCH};

use crate::storage::{self, UserAccount};
use crate::totp;

const WIDTH: f32 = 380.0;
// Место справа от поля TOTP под живой код или текст ошибки.
const TOTP_PREVIEW_WIDTH: f32 = 110.0;

pub enum FormAction {
    None,
    Save {
        original_email: Option<String>,
        account: UserAccount,
    },
    /// Массовое добавление: несколько аккаунтов, вычлененных из произвольного текста.
    SaveMany {
        accounts: Vec<UserAccount>,
    },
    Delete {
        email: String,
    },
    Close,
}

#[derive(Default)]
pub struct AccountForm {
    open: bool,
    original_email: Option<String>,
    email: String,
    password: String,
    secret: String,
    phone: String,
    reveal_password: bool,
    confirm_delete: bool,
    error: Option<String>,
    bulk_mode: bool,
    bulk_text: String,
}

impl AccountForm {
    pub fn open_add(&mut self) {
        self.reset();
        self.open = true;
    }

    /// Диагностика/демо: открыть форму сразу в массовом режиме с заданным текстом.
    pub fn open_bulk(&mut self, text: &str) {
        self.reset();
        self.bulk_mode = true;
        self.bulk_text = text.to_string();
        self.open = true;
    }

    pub fn open_edit(&mut self, account: &UserAccount) {
        self.reset();
        self.original_email = Some(account.email.clone());
        self.email = account.email.clone();
        self.password = account.password.clone();
        self.secret = account.secret.clone();
        self.phone = account.phone.clone();
        self.open = true;
    }

    pub fn is_open(&self) -> bool {
        self.open
    }

    pub fn close(&mut self) {
        self.reset();
        self.open = false;
    }

    pub fn set_error(&mut self, message: String) {
        self.error = Some(message);
    }

    fn reset(&mut self) {
        *self = Self::default();
    }

    fn title(&self) -> &'static str {
        if self.original_email.is_some() {
            "Аккаунт"
        } else if self.bulk_mode {
            "Новые аккаунты"
        } else {
            "Новый аккаунт"
        }
    }

    fn validate(&self, now_secs: u64) -> Result<UserAccount, String> {
        validate_account(
            UserAccount {
                email: self.email.trim().to_string(),
                password: self.password.trim().to_string(),
                secret: self.secret.trim().to_string(),
                phone: self.phone.trim().to_string(),
            },
            now_secs,
        )
    }

    pub fn show(&mut self, ctx: &egui::Context) -> FormAction {
        if !self.open {
            return FormAction::None;
        }

        let now_secs = now_secs();
        let mut window_open = true;
        let mut save = false;
        let mut cancel = false;
        let mut delete = false;

        egui::Window::new(self.title())
            .open(&mut window_open)
            .resizable(false)
            .collapsible(false)
            .anchor(Align2::CENTER_CENTER, [0.0, 0.0])
            .show(ctx, |ui| {
                ui.set_width(WIDTH);
                let mut enter = false;
                let bulk = self.original_email.is_none() && self.bulk_mode;

                if self.original_email.is_none() {
                    ui.horizontal(|ui| {
                        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                            let label = if self.bulk_mode { "по одному" } else { "массово" };
                            if ui
                                .small_button(label)
                                .on_hover_text("Добавить сразу несколько аккаунтов из любого текста")
                                .clicked()
                            {
                                self.bulk_mode = !self.bulk_mode;
                                self.error = None;
                            }
                        });
                    });
                }

                if bulk {
                    ui.label(
                        RichText::new("Вставьте текст любого вида — аккаунты вычленятся сами")
                            .size(10.0)
                            .color(ui.visuals().weak_text_color()),
                    );
                    let edit = egui::TextEdit::multiline(&mut self.bulk_text)
                        .hint_text(
                            "[1/3] Ваша покупка:\n\n\
                             user@example.com | пароль | TOTP-секрет\n\n\
                             [2/3] Ваша покупка:\n\n\
                             second@example.com | пароль | TOTP-секрет",
                        )
                        .desired_width(ui.available_width())
                        .desired_rows(7);
                    let resp = ui.add(edit);
                    // Многострочное поле при Enter не теряет фокус (вставляет перенос),
                    // поэтому условие именно has_focus: Ctrl+Enter = сохранить.
                    if resp.has_focus()
                        && ui.input(|i| {
                            i.key_pressed(egui::Key::Enter)
                                && (i.modifiers.ctrl || i.modifiers.command)
                        })
                    {
                        enter = true;
                    }
                    let found = storage::parse_accounts_text(&self.bulk_text);
                    ui.label(
                        RichText::new(format!(
                            "Распознано аккаунтов: {} · Ctrl+Enter — сохранить",
                            found.len()
                        ))
                        .color(if found.is_empty() {
                            ui.visuals().weak_text_color()
                        } else {
                            ui.visuals().selection.stroke.color
                        }),
                    );
                } else {
                    caption(ui, "Email");
                    let email = ui.add(
                        egui::TextEdit::singleline(&mut self.email)
                            .hint_text("user@example.com")
                            .desired_width(ui.available_width()),
                    );
                    enter |= submitted(ui, &email);

                    caption(ui, "Пароль");
                    let password = ui.horizontal(|ui| {
                        let width = ui.available_width()
                            - ui.spacing().interact_size.x
                            - ui.spacing().item_spacing.x;
                        let field = ui.add(
                            egui::TextEdit::singleline(&mut self.password)
                                .password(!self.reveal_password)
                                .desired_width(width.max(80.0)),
                        );
                        let hint = if self.reveal_password {
                            "скрыть"
                        } else {
                            "показать"
                        };
                        if ui.button("👁").on_hover_text(hint).clicked() {
                            self.reveal_password = !self.reveal_password;
                        }
                        submitted(ui, &field)
                    });
                    enter |= password.inner;

                    caption(ui, "TOTP-секрет");
                    let preview = totp_preview(&self.secret, now_secs);
                    let secret = ui.horizontal(|ui| {
                        let reserved = match &preview {
                            Some(_) => TOTP_PREVIEW_WIDTH + ui.spacing().item_spacing.x,
                            None => 0.0,
                        };
                        let field = ui.add(
                            egui::TextEdit::singleline(&mut self.secret)
                                .hint_text("base32, например JBSWY3DPEHPK3PXP")
                                .desired_width((ui.available_width() - reserved).max(80.0)),
                        );
                        if let Some((text, ok)) = &preview {
                            let text = RichText::new(text).monospace();
                            if *ok {
                                ui.label(text);
                            } else {
                                ui.label(text.color(ui.visuals().error_fg_color));
                            }
                        }
                        submitted(ui, &field)
                    });
                    enter |= secret.inner;

                    caption(ui, "Телефон (необязательно)");
                    let phone = ui.add(
                        egui::TextEdit::singleline(&mut self.phone)
                            .hint_text("необязательно")
                            .desired_width(ui.available_width()),
                    );
                    enter |= submitted(ui, &phone);
                }

                if let Some(error) = &self.error {
                    ui.add_space(6.0);
                    ui.label(RichText::new(error).color(ui.visuals().error_fg_color));
                }

                ui.add_space(10.0);
                ui.horizontal(|ui| {
                    if self.original_email.is_some() {
                        if self.confirm_delete {
                            let button = egui::Button::new(
                                RichText::new("Точно удалить?")
                                    .color(ui.visuals().extreme_bg_color),
                            )
                            .fill(ui.visuals().error_fg_color);
                            if ui.add(button).clicked() {
                                delete = true;
                            }
                        } else if ui.button("Удалить").clicked() {
                            self.confirm_delete = true;
                        }
                    }
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if ui.button("Отмена").clicked() {
                            cancel = true;
                        }
                        let button = egui::Button::new(
                            RichText::new("Сохранить")
                                .color(ui.visuals().selection.stroke.color),
                        )
                        .fill(ui.visuals().selection.bg_fill);
                        if ui.add(button).clicked() {
                            save = true;
                        }
                    });
                });

                if enter {
                    save = true;
                }
            });

        if save {
            let bulk_save = self.bulk_mode && self.original_email.is_none();
            if bulk_save {
                let found = storage::parse_accounts_text(&self.bulk_text);
                if found.is_empty() {
                    self.error = Some(
                        "Не нашлось ни одного аккаунта — нужна строка вида: email | пароль | TOTP-секрет"
                            .to_string(),
                    );
                } else {
                    let valid: Vec<UserAccount> = found
                        .into_iter()
                        .filter_map(|a| validate_account(a, now_secs).ok())
                        .collect();
                    if valid.is_empty() {
                        self.error =
                            Some("Найденные аккаунты не прошли проверку (email/секрет)".to_string());
                    } else {
                        self.error = None;
                        return FormAction::SaveMany { accounts: valid };
                    }
                }
            } else {
                match self.validate(now_secs) {
                    Ok(account) => {
                        self.error = None;
                        return FormAction::Save {
                            original_email: self.original_email.clone(),
                            account,
                        };
                    }
                    Err(message) => self.error = Some(message),
                }
            }
        } else if delete {
            if let Some(email) = &self.original_email {
                self.confirm_delete = false;
                return FormAction::Delete {
                    email: email.clone(),
                };
            }
        }

        if cancel || !window_open {
            self.close();
            return FormAction::Close;
        }

        FormAction::None
    }
}

fn validate_account(account: UserAccount, now_secs: u64) -> Result<UserAccount, String> {
    if account.email.is_empty() || !account.email.contains('@') {
        return Err("Укажите корректный email".to_string());
    }
    if [&account.email, &account.password, &account.secret, &account.phone]
        .iter()
        .any(|value| value.contains('|'))
    {
        return Err("Поля не должны содержать символ |".to_string());
    }
    if !account.secret.is_empty() && totp::code_at(&account.secret, now_secs).is_err() {
        return Err("Неверный TOTP-секрет".to_string());
    }
    Ok(account)
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|elapsed| elapsed.as_secs())
        .unwrap_or(0)
}

fn caption(ui: &mut egui::Ui, text: &str) {
    ui.label(
        RichText::new(text)
            .size(10.0)
            .color(ui.visuals().weak_text_color()),
    );
}

// Enter в поле ввода = «Сохранить».
fn submitted(ui: &egui::Ui, response: &egui::Response) -> bool {
    response.lost_focus() && ui.input(|i| i.key_pressed(egui::Key::Enter))
}

fn totp_preview(secret: &str, now_secs: u64) -> Option<(String, bool)> {
    let secret = secret.trim();
    if secret.is_empty() {
        return None;
    }
    Some(match totp::code_at(secret, now_secs) {
        Ok(code) => (code, true),
        Err(_) => ("неверный секрет".to_string(), false),
    })
}
