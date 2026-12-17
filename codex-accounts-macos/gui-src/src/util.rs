// Форматирование времени и чисел для интерфейса.

use std::time::{SystemTime, UNIX_EPOCH};

pub fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub fn now_millis() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

/// Человекочитаемая продолжительность: «42 с», «5 мин», «2 ч 10 мин», «3 дн».
pub fn duration_ru(total_secs: u64) -> String {
    let secs = total_secs;
    if secs < 60 {
        return format!("{secs} с");
    }
    let mins = secs / 60;
    if mins < 60 {
        return format!("{mins} мин");
    }
    let hours = mins / 60;
    if hours < 24 {
        let rem = mins % 60;
        return if rem == 0 {
            format!("{hours} ч")
        } else {
            format!("{hours} ч {rem} мин")
        };
    }
    let days = hours / 24;
    if days < 365 {
        format!("{days} дн")
    } else {
        format!("{} г", days / 365)
    }
}

/// Время из прошлого (метка в миллисекундах Unix) как «5 мин назад».
pub fn relative_time(from_ms: f64, now_ms: u64) -> String {
    if !from_ms.is_finite() || from_ms <= 0.0 {
        return "никогда".to_string();
    }
    let from = from_ms as u64;
    if from > now_ms {
        // Метка из будущего (рассинхрон часов) — не пугаем пользователя.
        return "только что".to_string();
    }
    let secs = (now_ms - from) / 1000;
    if secs < 10 {
        "только что".to_string()
    } else {
        format!("{} назад", duration_ru(secs))
    }
}

/// Число с одним знаком после запятой и русской десятичной запятой.
pub fn fmt_number(value: f64) -> String {
    if !value.is_finite() {
        return "?".to_string();
    }
    let rounded = (value * 10.0).round() / 10.0;
    let text = if (rounded.fract()).abs() < 0.05 {
        format!("{:.0}", rounded)
    } else {
        format!("{:.1}", rounded)
    };
    text.replace('.', ",")
}

pub fn fmt_percent(value: f64) -> String {
    format!("{} %", fmt_number(value))
}

/// Первая непустая строка текста, обрезанная до `limit` символов.
pub fn first_line(text: &str, limit: usize) -> String {
    let line = text
        .lines()
        .map(str::trim)
        .find(|l| !l.is_empty())
        .unwrap_or("")
        .to_string();
    truncate(&line, limit)
}

pub fn truncate(text: &str, limit: usize) -> String {
    let mut out: String = text.chars().take(limit).collect();
    if text.chars().count() > limit {
        out.push('…');
    }
    out
}

/// Число с пробелами между разрядами: «175 306 020».
pub fn fmt_thousands(value: u64) -> String {
    let digits = value.to_string();
    let mut out = String::with_capacity(digits.len() + digits.len() / 3);
    for (i, ch) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i) % 3 == 0 {
            out.push(' ');
        }
        out.push(ch);
    }
    out
}

fn fmt_scaled(value: f64, decimals: usize) -> String {
    if !value.is_finite() {
        return "?".to_string();
    }
    let factor = 10f64.powi(decimals as i32);
    let rounded = (value * factor).round() / factor;
    let mut text = format!("{:.*}", decimals, rounded);
    if text.contains('.') {
        while text.ends_with('0') {
            text.pop();
        }
        if text.ends_with('.') {
            text.pop();
        }
    }
    text.replace('.', ",")
}

/// Компактная запись больших чисел по-русски:
/// «1,23 млрд», «175,3 млн», «12,3 тыс», иначе просто число.
pub fn fmt_tokens_short(tokens: u64) -> String {
    if tokens >= 1_000_000_000 {
        format!("{} млрд", fmt_scaled(tokens as f64 / 1_000_000_000.0, 2))
    } else if tokens >= 1_000_000 {
        format!("{} млн", fmt_scaled(tokens as f64 / 1_000_000.0, 1))
    } else if tokens >= 1_000 {
        format!("{} тыс", fmt_scaled(tokens as f64 / 1_000.0, 1))
    } else {
        tokens.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn token_counters_are_russian_and_compact() {
        assert_eq!(fmt_tokens_short(0), "0");
        assert_eq!(fmt_tokens_short(999), "999");
        assert_eq!(fmt_tokens_short(12_300), "12,3 тыс");
        assert_eq!(fmt_tokens_short(175_306_020), "175,3 млн");
        assert_eq!(fmt_tokens_short(1_230_000_000), "1,23 млрд");
        assert_eq!(fmt_tokens_short(2_000_000), "2 млн");
        assert_eq!(fmt_thousands(175_306_020), "175 306 020");
        assert_eq!(fmt_thousands(999), "999");
    }
}
