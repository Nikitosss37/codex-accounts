// Окно «Журнал входа»: хвост лога auto-login.py.

use std::path::PathBuf;
use std::time::{Duration, Instant};

use eframe::egui;

const MAX_LINES: usize = 400;

#[derive(Default)]
pub struct LoginLogWindow {
    open: bool,
    lines: Vec<String>,
    last_read: Option<Instant>,
    /// Выбранный аккаунт и его фиксированный путь лога. Если None — показываем
    /// самый свежий лог (запасной вариант).
    target_email: Option<String>,
    target_path: Option<PathBuf>,
}

impl LoginLogWindow {
    /// Открыть общий журнал (самый свежий лог) и сразу перечитать файл.
    pub fn open(&mut self) {
        self.target_email = None;
        self.target_path = None;
        self.open = true;
        self.reload();
    }

    /// Открыть журнал конкретного аккаунта по его пути.
    pub fn open_path(&mut self, email: Option<&str>, path: PathBuf) {
        self.target_email = email.map(|e| e.trim().to_string());
        self.target_path = Some(path);
        self.open = true;
        self.reload();
    }

    pub fn is_open(&self) -> bool {
        self.open
    }

    fn current_path(&self) -> Option<PathBuf> {
        if let Some(path) = &self.target_path {
            return Some(path.clone());
        }
        crate::commands::latest_login_log()
    }

    pub fn show(&mut self, ctx: &egui::Context) {
        if !self.open {
            return;
        }
        ctx.request_repaint_after(Duration::from_secs(1));
        if self.last_read.map_or(true, |t| t.elapsed() >= Duration::from_secs(1)) {
            self.reload();
        }

        let mut open = self.open;
        egui::Window::new("Журнал входа")
            .open(&mut open)
            .resizable(true)
            .default_size([560.0, 380.0])
            .show(ctx, |ui| self.body(ui));
        self.open = open;
    }

    fn reload(&mut self) {
        self.last_read = Some(Instant::now());
        let path = match self.current_path() {
            Some(path) => path,
            None => {
                self.lines.clear();
                return;
            }
        };
        let bytes = match std::fs::read(path) {
            Ok(bytes) => bytes,
            Err(_) => {
                self.lines.clear();
                return;
            }
        };
        let text = String::from_utf8_lossy(&bytes);
        let mut lines: Vec<String> = text.lines().map(str::to_string).collect();
        if lines.len() > MAX_LINES {
            lines.drain(..lines.len() - MAX_LINES);
        }
        self.lines = lines;
    }

    fn body(&mut self, ui: &mut egui::Ui) {
        let path_text = self
            .current_path()
            .filter(|_| self.target_path.is_some() || self.open)
            .map(|p| p.display().to_string())
            .unwrap_or_else(|| "лог входа не найден".to_string());
        ui.horizontal(|ui| {
            if let Some(email) = &self.target_email {
                ui.add(
                    egui::Label::new(
                        egui::RichText::new(email)
                            .font(crate::theme::bold(11.0))
                            .color(crate::theme::TEXT),
                    )
                    .truncate(),
                );
            }
            ui.add(
                egui::Label::new(egui::RichText::new(path_text).small().weak()),
            );
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                if ui.button("Обновить").clicked() {
                    self.reload();
                }
                if ui.button("Копировать").clicked() {
                    ui.ctx().copy_text(self.lines.join("\n"));
                }
            });
        });
        ui.separator();

        if self.lines.is_empty() {
            ui.add(
                egui::Label::new(
                    egui::RichText::new("Журнал пуст: вход ещё не запускался").weak(),
                ),
            );
            return;
        }

        let lines = &self.lines;
        egui::ScrollArea::vertical()
            .stick_to_bottom(true)
            .auto_shrink([false, false])
            .show(ui, |ui| {
                for line in lines {
                    let mut text = egui::RichText::new(line).monospace().size(11.0);
                    if let Some(color) = line_color(line) {
                        text = text.color(color);
                    }
                    ui.add(egui::Label::new(text).selectable(true).wrap());
                }
            });
    }
}

fn line_color(line: &str) -> Option<egui::Color32> {
    if line.contains("УСПЕХ") {
        return Some(egui::Color32::from_rgb(0x5c, 0xc9, 0x7a));
    }
    let lower = line.to_lowercase();
    if ["ошибк", "проблем", "traceback", "error"]
        .iter()
        .any(|mark| lower.contains(mark))
    {
        return Some(egui::Color32::from_rgb(0xf0, 0x6a, 0x6a));
    }
    None
}

#[cfg(test)]
mod tests {
    use super::line_color;

    #[test]
    fn подсветка_строк() {
        assert!(line_color("УСПЕХ: токен сохранён").is_some());
        assert!(line_color("Traceback (most recent call last)").is_some());
        assert!(line_color("ERROR: неверный код").is_some());
        assert!(line_color("Ошибка сети").is_some());
        assert!(line_color("обычная строка").is_none());
    }
}
