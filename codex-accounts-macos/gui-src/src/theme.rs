// Оформление приложения: палитра, шрифты, стили и мелкие элементы интерфейса.

use std::sync::{Arc, OnceLock};

use eframe::egui::{self, Color32, CornerRadius, RichText, Stroke};

use crate::limits::WindowView;
use crate::util;

// Палитра — системные цвета тёмной темы Apple: фон окна, сгруппированные карточки, один синий акцент.
pub const BG: Color32 = Color32::from_rgb(0x1C, 0x1C, 0x1E); // windowBackground
pub const PANEL: Color32 = Color32::from_rgb(0x2C, 0x2C, 0x2E); // всплывающие окна
pub const CARD_FILL: Color32 = Color32::from_rgb(0x2C, 0x2C, 0x2E); // secondarySystemGroupedBackground
pub const CARD_HOVER: Color32 = Color32::from_rgb(0x33, 0x33, 0x36);
pub const CARD_STROKE: Color32 = Color32::from_rgb(0x3A, 0x3A, 0x3C); // separator
pub const TEXT: Color32 = Color32::from_rgb(0xF5, 0xF5, 0xF7); // label
// Светлее системного secondaryLabel: ≥4.5:1 и на карточке под курсором (CARD_HOVER).
pub const TEXT_MUTED: Color32 = Color32::from_rgb(0xA1, 0xA1, 0xA8);
pub const ACCENT: Color32 = Color32::from_rgb(0x0A, 0x84, 0xFF); // systemBlue

pub const ACTIVE: Color32 = Color32::from_rgb(0x30, 0xD1, 0x58); // systemGreen
pub const PINNED: Color32 = Color32::from_rgb(0x64, 0xD2, 0xFF); // systemTeal
pub const OFF: Color32 = Color32::from_rgb(0x98, 0x98, 0x9F);
pub const NOT_IN_POOL: Color32 = Color32::from_rgb(0xFF, 0x9F, 0x0A); // systemOrange
// systemRed в варианте повышенного контраста: мелкий красный текст на карточке ≥4.5:1.
pub const ERROR: Color32 = Color32::from_rgb(0xFF, 0x69, 0x61);
pub const BAR_TRACK: Color32 = Color32::from_rgb(0x3A, 0x3A, 0x3C);

const BAR_GREEN: Color32 = ACTIVE;
const BAR_YELLOW: Color32 = NOT_IN_POOL;

const EXTREME_BG: Color32 = Color32::from_rgb(0x16, 0x16, 0x18);
const WIDGET_HOVER: Color32 = Color32::from_rgb(0x3A, 0x3A, 0x3C);
const WIDGET_ACTIVE: Color32 = Color32::from_rgb(0x48, 0x48, 0x4A);
const SEARCH_FILL: Color32 = Color32::from_rgb(0x2E, 0x2E, 0x32); // tertiarySystemFill поверх фона окна

/// Плавное замедление к концу (cubic-out), t зажат в 0..1.
pub fn ease_out(t: f32) -> f32 {
    let t = t.clamp(0.0, 1.0);
    1.0 - (1.0 - t).powi(3)
}

/// Уменьшение движения: CODEX_GUI_REDUCED_MOTION=1 убирает смещение тостов.
pub fn reduced_motion() -> bool {
    static REDUCED: OnceLock<bool> = OnceLock::new();
    *REDUCED.get_or_init(|| {
        std::env::var("CODEX_GUI_REDUCED_MOTION")
            .map(|value| value == "1")
            .unwrap_or(false)
    })
}

// Системные цвета Apple для аватаров (рисуются мягким градиентом сверху вниз).
const AVATAR_COLORS: [Color32; 8] = [
    Color32::from_rgb(0x0A, 0x84, 0xFF), // blue
    Color32::from_rgb(0xFF, 0xD6, 0x0A), // yellow
    Color32::from_rgb(0xBF, 0x5A, 0xF2), // purple
    Color32::from_rgb(0xFF, 0x37, 0x5F), // pink
    Color32::from_rgb(0xFF, 0x9F, 0x0A), // orange
    Color32::from_rgb(0x30, 0xD1, 0x58), // green
    Color32::from_rgb(0x40, 0xC8, 0xE0), // teal
    Color32::from_rgb(0x66, 0xD4, 0xCF), // mint
];

/// Segoe UI и Consolas вместо стандартных шрифтов; эмодзи из egui остаются запасными.
/// Заодно создаёт семейство "bold" (см. [`bold`]) — вызывать до первой отрисовки текста.
pub fn install_fonts(ctx: &egui::Context) {
    let mut fonts = egui::FontDefinitions::default();
    let segoe = std::fs::read(r"C:\Windows\Fonts\segoeui.ttf").ok();
    let segoe_semibold = std::fs::read(r"C:\Windows\Fonts\seguisb.ttf").ok();
    let segoe_bold = std::fs::read(r"C:\Windows\Fonts\segoeuib.ttf").ok();
    let consolas = std::fs::read(r"C:\Windows\Fonts\consola.ttf").ok();

    let has_segoe = if let Some(bytes) = segoe {
        fonts.font_data.insert(
            "segoe".to_owned(),
            Arc::new(egui::FontData::from_owned(bytes)),
        );
        fonts
            .families
            .entry(egui::FontFamily::Proportional)
            .or_default()
            .insert(0, "segoe".to_owned());
        true
    } else {
        false
    };

    if let Some(bytes) = consolas {
        fonts.font_data.insert(
            "consolas".to_owned(),
            Arc::new(egui::FontData::from_owned(bytes)),
        );
        fonts
            .families
            .entry(egui::FontFamily::Monospace)
            .or_default()
            .insert(0, "consolas".to_owned());
    }

    let fallbacks = fonts
        .families
        .get(&egui::FontFamily::Proportional)
        .cloned()
        .unwrap_or_default();

    let bold_name = if let Some(bytes) = segoe_semibold.or(segoe_bold) {
        fonts.font_data.insert(
            "segoe_bold".to_owned(),
            Arc::new(egui::FontData::from_owned(bytes)),
        );
        "segoe_bold".to_owned()
    } else if has_segoe {
        "segoe".to_owned()
    } else {
        fallbacks
            .first()
            .cloned()
            .unwrap_or_else(|| "Ubuntu-Light".to_owned())
    };

    let mut bold_family = vec![bold_name.clone()];
    bold_family.extend(fallbacks.into_iter().filter(|name| *name != bold_name));
    fonts
        .families
        .insert(egui::FontFamily::Name("bold".into()), bold_family);

    ctx.set_fonts(fonts);
}

/// Шрифт семейства "bold" (требует [`install_fonts`]).
pub fn bold(size: f32) -> egui::FontId {
    egui::FontId::new(size, egui::FontFamily::Name("bold".into()))
}

pub fn configure_style(ctx: &egui::Context) {
    let mut visuals = egui::Visuals::dark();
    visuals.panel_fill = BG;
    visuals.window_fill = PANEL;
    visuals.extreme_bg_color = EXTREME_BG;
    visuals.faint_bg_color = CARD_FILL;
    visuals.selection.bg_fill = ACCENT.gamma_multiply(0.35);
    visuals.selection.stroke = Stroke::new(1.5_f32, ACCENT);
    visuals.hyperlink_color = ACCENT;
    visuals.warn_fg_color = NOT_IN_POOL;
    visuals.error_fg_color = ERROR;
    visuals.window_corner_radius = CornerRadius::same(14);
    visuals.menu_corner_radius = CornerRadius::same(12);
    visuals.window_stroke = Stroke::new(1.0_f32, CARD_STROKE);
    // Окна поверх — «толще» карточек: глубокая мягкая тень.
    visuals.window_shadow = egui::Shadow {
        offset: [0, 18],
        blur: 44,
        spread: 0,
        color: Color32::from_black_alpha(140),
    };
    visuals.popup_shadow = egui::Shadow {
        offset: [0, 6],
        blur: 18,
        spread: 0,
        color: Color32::from_black_alpha(80),
    };
    visuals.text_cursor.stroke = Stroke::new(1.5_f32, ACCENT);

    visuals.widgets.noninteractive.bg_fill = CARD_FILL;
    visuals.widgets.noninteractive.bg_stroke = Stroke::new(1.0_f32, CARD_STROKE);
    visuals.widgets.noninteractive.fg_stroke = Stroke::new(1.0_f32, TEXT);
    visuals.widgets.noninteractive.corner_radius = CornerRadius::same(10);

    visuals.widgets.inactive.bg_fill = CARD_HOVER;
    visuals.widgets.inactive.weak_bg_fill = CARD_HOVER;
    visuals.widgets.inactive.bg_stroke = Stroke::new(1.0_f32, CARD_STROKE);
    visuals.widgets.inactive.fg_stroke = Stroke::new(1.0_f32, TEXT);
    visuals.widgets.inactive.corner_radius = CornerRadius::same(8);

    visuals.widgets.hovered.bg_fill = WIDGET_HOVER;
    visuals.widgets.hovered.weak_bg_fill = WIDGET_HOVER;
    visuals.widgets.hovered.bg_stroke = Stroke::new(1.0_f32, CARD_STROKE);
    visuals.widgets.hovered.fg_stroke = Stroke::new(1.0_f32, Color32::WHITE);
    visuals.widgets.hovered.corner_radius = CornerRadius::same(8);

    visuals.widgets.active.bg_fill = WIDGET_ACTIVE;
    visuals.widgets.active.weak_bg_fill = WIDGET_ACTIVE;
    visuals.widgets.active.bg_stroke = Stroke::new(1.0_f32, ACCENT.gamma_multiply(0.5));
    visuals.widgets.active.fg_stroke = Stroke::new(1.0_f32, Color32::WHITE);
    visuals.widgets.active.corner_radius = CornerRadius::same(8);

    ctx.set_visuals(visuals);

    let mut style = (*ctx.style()).clone();
    style.interaction.tooltip_delay = 0.4;
    style.interaction.show_tooltips_only_when_still = true;
    style.spacing.item_spacing = egui::vec2(10.0, 6.0);
    style.spacing.button_padding = egui::vec2(10.0, 6.0);
    style.spacing.interact_size.y = 28.0;
    style.spacing.window_margin = egui::Margin::same(14);
    style.spacing.menu_margin = egui::Margin::same(10);

    style
        .text_styles
        .insert(egui::TextStyle::Body, egui::FontId::proportional(13.0));
    style
        .text_styles
        .insert(egui::TextStyle::Button, egui::FontId::proportional(13.0));
    style
        .text_styles
        .insert(egui::TextStyle::Small, egui::FontId::proportional(11.0));
    style
        .text_styles
        .insert(egui::TextStyle::Heading, egui::FontId::proportional(18.0));
    style
        .text_styles
        .insert(egui::TextStyle::Monospace, egui::FontId::monospace(13.0));
    ctx.set_style(style);
}

pub fn usage_color(percent: f64) -> Color32 {
    if percent > 85.0 {
        ERROR
    } else if percent >= 60.0 {
        BAR_YELLOW
    } else {
        BAR_GREEN
    }
}

#[allow(dead_code)]
pub fn card_frame(selected: bool, hovered: bool) -> egui::Frame {
    card_frame_t(selected, if hovered { 1.0 } else { 0.0 })
}

/// Карточка в духе сгруппированных списков Apple: без рамки, глубина — только ступенью фона.
/// Выбранная — синее кольцо выделения.
pub fn card_frame_t(selected: bool, hover_t: f32) -> egui::Frame {
    let fill = CARD_FILL.lerp_to_gamma(CARD_HOVER, hover_t.clamp(0.0, 1.0));
    let stroke = if selected {
        Stroke::new(2.0_f32, ACCENT)
    } else {
        Stroke::NONE
    };
    egui::Frame::default()
        .fill(fill)
        .stroke(stroke)
        .corner_radius(CornerRadius::same(14))
        .inner_margin(egui::Margin::symmetric(14, 12))
}

/// Капсула-метка: цвет статуса на полупрозрачной подложке того же цвета.
pub fn badge(ui: &mut egui::Ui, text: &str, color: Color32) {
    egui::Frame::default()
        .fill(color.gamma_multiply(0.16))
        .corner_radius(CornerRadius::same(255))
        .inner_margin(egui::Margin::symmetric(8, 1))
        .show(ui, |ui| {
            ui.label(RichText::new(text).font(bold(11.0)).color(color));
        });
}

/// Значок статуса на правом нижнем углу аватара (как «в сети» в iOS): кружок с кольцом цвета карточки.
pub fn paint_status_badge(painter: &egui::Painter, avatar_rect: egui::Rect, color: Color32) {
    let center = avatar_rect.right_bottom() - egui::vec2(5.0, 5.0);
    painter.circle_filled(center, 6.5, CARD_FILL);
    painter.circle_filled(center, 4.5, color);
}

const AVATAR_INK: Color32 = Color32::from_rgb(0x11, 0x11, 0x13);

/// Вертикальный градиент внутри круга (веер треугольников с цветом по высоте вершины).
fn gradient_circle(painter: &egui::Painter, center: egui::Pos2, radius: f32, top: Color32, bottom: Color32) {
    let mut mesh = egui::Mesh::default();
    let color_at = |y: f32| {
        let t = ((y - (center.y - radius)) / (2.0 * radius)).clamp(0.0, 1.0);
        top.lerp_to_gamma(bottom, t)
    };
    mesh.colored_vertex(center, color_at(center.y));
    let steps = 48;
    for i in 0..=steps {
        let angle = std::f32::consts::TAU * i as f32 / steps as f32;
        let p = center + egui::vec2(angle.cos(), angle.sin()) * radius;
        mesh.colored_vertex(p, color_at(p.y));
    }
    for i in 1..=steps as u32 {
        mesh.add_triangle(0, i, i + 1);
    }
    painter.add(egui::Shape::mesh(mesh));
}

pub fn avatar(ui: &mut egui::Ui, email: &str, size: f32) -> egui::Response {
    let (rect, response) = ui.allocate_exact_size(egui::vec2(size, size), egui::Sense::click());
    let painter = ui.painter();

    let hash = {
        use std::hash::{Hash, Hasher};
        let mut hasher = std::collections::hash_map::DefaultHasher::new();
        email.hash(&mut hasher);
        hasher.finish()
    };
    let color = AVATAR_COLORS[(hash % AVATAR_COLORS.len() as u64) as usize];

    // Как монограммы в «Контактах»: светлее сверху, насыщеннее снизу.
    let top = color.lerp_to_gamma(Color32::WHITE, 0.12);
    let bottom = color;
    gradient_circle(painter, rect.center(), size / 2.0, top, bottom);
    let letter = email.chars().next().unwrap_or('?').to_uppercase().to_string();
    // Тёмная буква: на всех восьми цветах ≥5:1 в любой точке градиента (белая давала 1.7–4.0:1).
    let ink = AVATAR_INK;
    painter.text(
        rect.center() + egui::vec2(0.0, 0.5),
        egui::Align2::CENTER_CENTER,
        letter,
        bold((size * 0.45).round()),
        ink,
    );
    if response.has_focus() {
        painter.circle_stroke(
            rect.center(),
            size / 2.0 + 2.0,
            Stroke::new(1.5_f32, ACCENT),
        );
    }
    response
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Icon {
    Refresh,
    Pin,
    Unpin,
    Edit,
    Copy,
    Log,
    Plus,
    Key,
    Search,
    Check,
}

pub fn paint_icon(painter: &egui::Painter, rect: egui::Rect, icon: Icon, color: Color32) {
    let size = rect.width().min(rect.height()) * 0.7;
    let center = rect.center();
    let p = |x: f32, y: f32| {
        center + egui::vec2((x - 0.5) * size, (y - 0.5) * size)
    };
    let stroke = Stroke::new(1.5_f32, color);
    let line = |a: egui::Pos2, b: egui::Pos2| {
        painter.line_segment([a, b], stroke);
        // Круглые концы: у Stroke в egui их нет.
        painter.circle_filled(a, stroke.width / 2.0, color);
        painter.circle_filled(b, stroke.width / 2.0, color);
    };

    match icon {
        Icon::Refresh => {
            let start = -std::f32::consts::FRAC_PI_3;
            let sweep = 5.0 * std::f32::consts::PI / 3.0;
            let radius = 0.38 * size;
            let steps = 32;
            let points: Vec<egui::Pos2> = (0..=steps)
                .map(|i| {
                    let angle = start + sweep * i as f32 / steps as f32;
                    center + egui::vec2(angle.cos(), angle.sin()) * radius
                })
                .collect();
            painter.line(points.clone(), stroke);
            painter.circle_filled(points[0], stroke.width / 2.0, color);
            painter.circle_filled(*points.last().unwrap(), stroke.width / 2.0, color);

            let end_angle = start + sweep;
            let tip = center + egui::vec2(end_angle.cos(), end_angle.sin()) * radius;
            let tangent = end_angle + std::f32::consts::FRAC_PI_2;
            let dir = egui::vec2(tangent.cos(), tangent.sin());
            let back = -dir;
            let len = 0.2 * size;
            let wing = |sign: f32| {
                let angle = sign * 0.6;
                let rotated = egui::vec2(
                    back.x * angle.cos() - back.y * angle.sin(),
                    back.x * angle.sin() + back.y * angle.cos(),
                );
                tip + rotated * len
            };
            line(tip, wing(1.0));
            line(tip, wing(-1.0));
        }
        Icon::Pin | Icon::Unpin => {
            let head = p(0.5, 0.22);
            let head_radius = 0.15 * size;
            painter.circle_stroke(head, head_radius, stroke);
            line(p(0.38, 0.37), p(0.26, 0.58));
            line(p(0.62, 0.37), p(0.74, 0.58));
            line(p(0.26, 0.58), p(0.74, 0.58));
            line(p(0.5, 0.58), p(0.5, 0.93));
            if icon == Icon::Unpin {
                line(p(0.12, 0.12), p(0.88, 0.88));
            }
        }
        Icon::Edit => {
            let origin = p(0.17, 0.83);
            let along = egui::vec2(std::f32::consts::FRAC_1_SQRT_2, -std::f32::consts::FRAC_1_SQRT_2) * size;
            let across = egui::vec2(std::f32::consts::FRAC_1_SQRT_2, std::f32::consts::FRAC_1_SQRT_2) * size;
            let at = |t: f32, s: f32| origin + along * t + across * s;
            let shoulder_a = at(0.20, -0.13);
            let shoulder_b = at(0.20, 0.13);
            let end_a = at(0.72, -0.13);
            let end_b = at(0.72, 0.13);
            line(origin, shoulder_a);
            line(shoulder_a, end_a);
            line(end_a, end_b);
            line(end_b, shoulder_b);
            line(shoulder_b, origin);
            line(shoulder_a, shoulder_b);
        }
        Icon::Copy => {
            painter.rect_stroke(
                egui::Rect::from_min_max(p(0.34, 0.12), p(0.86, 0.64)),
                CornerRadius::same(2),
                stroke,
                egui::StrokeKind::Middle,
            );
            painter.rect_stroke(
                egui::Rect::from_min_max(p(0.14, 0.36), p(0.66, 0.88)),
                CornerRadius::same(2),
                stroke,
                egui::StrokeKind::Middle,
            );
        }
        Icon::Log => {
            painter.rect_stroke(
                egui::Rect::from_min_max(p(0.22, 0.1), p(0.78, 0.9)),
                CornerRadius::same(2),
                stroke,
                egui::StrokeKind::Middle,
            );
            line(p(0.38, 0.38), p(0.62, 0.38));
            line(p(0.38, 0.62), p(0.62, 0.62));
        }
        Icon::Plus => {
            line(p(0.18, 0.5), p(0.82, 0.5));
            line(p(0.5, 0.18), p(0.5, 0.82));
        }
        Icon::Key => {
            painter.circle_stroke(p(0.32, 0.5), 0.19 * size, stroke);
            line(p(0.51, 0.5), p(0.88, 0.5));
            line(p(0.68, 0.5), p(0.68, 0.68));
            line(p(0.84, 0.5), p(0.84, 0.64));
        }
        Icon::Search => {
            let lens = p(0.43, 0.43);
            let radius = 0.27 * size;
            painter.circle_stroke(lens, radius, stroke);
            let end = lens + egui::vec2(radius, radius) * std::f32::consts::FRAC_1_SQRT_2;
            line(end, p(0.86, 0.86));
        }
        Icon::Check => {
            let a = p(0.14, 0.54);
            let b = p(0.4, 0.8);
            let c = p(0.86, 0.24);
            line(a, b);
            line(b, c);
        }
    }
}


pub fn icon_button(ui: &mut egui::Ui, icon: Icon, tooltip: &str) -> egui::Response {
    let (rect, response) = ui.allocate_exact_size(egui::vec2(28.0, 28.0), egui::Sense::click());
    let t = ui
        .ctx()
        .animate_bool_with_time(response.id, response.hovered(), 0.12);

    // Отклик на нажатие — сразу, на опускании кнопки мыши, а не на отпускании.
    let pressed = response.is_pointer_button_down_on();
    if t > 0.0 || pressed {
        let base = if pressed { WIDGET_ACTIVE } else { WIDGET_HOVER };
        let alpha = if pressed { 1.0 } else { t };
        ui.painter().rect_filled(
            rect,
            CornerRadius::same(8),
            base.gamma_multiply(alpha),
        );
    }
    if response.has_focus() {
        ui.painter().rect_stroke(
            rect,
            CornerRadius::same(8),
            Stroke::new(1.5_f32, ACCENT),
            egui::StrokeKind::Outside,
        );
    }
    let color = TEXT_MUTED.lerp_to_gamma(TEXT, t);
    let icon_rect = egui::Rect::from_center_size(rect.center(), egui::vec2(16.0, 16.0));
    paint_icon(ui.painter(), icon_rect, icon, color);
    response.on_hover_text(tooltip)
}

pub fn search_field(ui: &mut egui::Ui, text: &mut String, hint: &str) -> egui::Response {
    let width = ui.available_width().max(80.0);
    let (rect, _) = ui.allocate_exact_size(egui::vec2(width, 32.0), egui::Sense::hover());
    let painter = ui.painter().clone();
    painter.rect_filled(rect, CornerRadius::same(10), SEARCH_FILL);

    let icon_rect = egui::Rect::from_center_size(
        egui::pos2(rect.left() + 10.0 + 7.0, rect.center().y),
        egui::vec2(14.0, 14.0),
    );
    paint_icon(&painter, icon_rect, Icon::Search, TEXT_MUTED);

    let edit_rect = egui::Rect::from_min_max(
        egui::pos2(icon_rect.right() + 6.0, rect.top()),
        egui::pos2(rect.right() - 10.0, rect.bottom()),
    );
    let response = ui.put(
        edit_rect,
        egui::TextEdit::singleline(text)
            .frame(false)
            .margin(egui::Margin::symmetric(0, 7))
            .hint_text(RichText::new(hint).color(TEXT_MUTED))
            .desired_width(edit_rect.width()),
    );
    // Без рамки в покое; в фокусе — кольцо фокуса снаружи, как у полей macOS.
    if response.has_focus() {
        painter.rect_stroke(
            rect,
            CornerRadius::same(10),
            Stroke::new(2.0_f32, ACCENT),
            egui::StrokeKind::Outside,
        );
    }
    response
}

pub fn limit_bar(
    ui: &mut egui::Ui,
    name: &str,
    window: Option<&WindowView>,
    now_secs: u64,
    snapshot_secs: Option<u64>,
    highlight_reset: bool,
) {
    let height = 18.0;
    let (rect, _) = ui.allocate_exact_size(
        egui::vec2(ui.available_width().max(80.0), height),
        egui::Sense::hover(),
    );
    let painter = ui.painter();
    let name_font = egui::FontId::proportional(11.0);
    let small_font = egui::FontId::proportional(10.0);

    // Подпись и правый блок фиксированной ширины — полосы везде одной длины.
    let label_rect = egui::Rect::from_min_max(
        rect.min,
        egui::pos2(rect.left() + 56.0, rect.bottom()),
    );
    painter.with_clip_rect(label_rect).text(
        rect.left_center(),
        egui::Align2::LEFT_CENTER,
        name,
        name_font,
        TEXT_MUTED,
    );

    let percent = window.and_then(|view| view.used_percent_value());
    let reset = crate::limits::reset_display_at(window, now_secs, snapshot_secs);

    let percent_text = percent
        .map(util::fmt_percent)
        .unwrap_or_else(|| "нет данных".to_owned());
    // Цвет несёт только полоска; число — обычным цветом текста, красным лишь у почти исчерпанного лимита.
    let percent_color = match percent {
        Some(p) if p > 85.0 => ERROR,
        Some(_) => TEXT,
        None => TEXT_MUTED,
    };
    painter.text(
        rect.right_center(),
        egui::Align2::RIGHT_CENTER,
        &percent_text,
        bold(11.0),
        percent_color,
    );

    if let Some(reset) = reset {
        // Время до сброса подсвечено только у аккаунта, чей сброс ближе всего
        // (решает build_rows): жирный зелёный — «скоро снова можно пользоваться».
        let (reset_font, reset_color) = if highlight_reset {
            (bold(10.0), ACTIVE)
        } else {
            (small_font, TEXT_MUTED)
        };
        painter.text(
            egui::pos2(rect.right() - 40.0, rect.center().y),
            egui::Align2::RIGHT_CENTER,
            reset,
            reset_font,
            reset_color,
        );
    }

    let bar_left = rect.left() + 56.0 + 10.0;
    let bar_right = rect.right() - 150.0 - 10.0;
    if bar_right > bar_left + 20.0 {
        let center_y = rect.center().y;
        let track = egui::Rect::from_min_max(
            egui::pos2(bar_left, center_y - 3.0),
            egui::pos2(bar_right, center_y + 3.0),
        );
        painter.rect_filled(track, CornerRadius::same(3), BAR_TRACK);
        if let Some(percent) = percent {
            let target = (percent / 100.0).clamp(0.0, 1.0) as f32;
            let fraction = ui
                .ctx()
                .animate_value_with_time(ui.id().with(("limit_bar", name)), target, 0.3);
            let filled = track.width() * fraction;
            if filled > 0.5 {
                painter.rect_filled(
                    egui::Rect::from_min_size(track.min, egui::vec2(filled, track.height())),
                    CornerRadius::same(3),
                    usage_color(percent),
                );
            }
        }
    }
}

pub fn empty_limits(ui: &mut egui::Ui, text: &str) {
    let (rect, _) = ui.allocate_exact_size(
        egui::vec2(ui.available_width().max(80.0), 18.0),
        egui::Sense::hover(),
    );
    ui.put(
        rect,
        egui::Label::new(RichText::new(text).size(11.0).color(TEXT_MUTED)),
    );
}


#[cfg(test)]
mod tests {
    use super::ease_out;

    #[test]
    fn ease_out_clamps_and_reaches_ends() {
        assert_eq!(ease_out(0.0), 0.0);
        assert_eq!(ease_out(1.0), 1.0);
        assert_eq!(ease_out(-1.0), 0.0);
        assert_eq!(ease_out(2.0), 1.0);
        assert!(ease_out(0.5) > 0.5);
    }
}
