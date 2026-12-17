// TOTP (RFC 6238): SHA-1, 30 секунд, 6 цифр, base32-секрет.

use hmac::{Hmac, Mac};
use sha1::Sha1;

type HmacSha1 = Hmac<Sha1>;

fn normalize_secret(secret: &str) -> String {
    secret
        .chars()
        .filter(|c| !c.is_whitespace() && *c != '=' && *c != '-' && *c != '_')
        .flat_map(char::to_uppercase)
        .collect()
}

fn decode_base32(secret: &str) -> Result<Vec<u8>, String> {
    let cleaned = normalize_secret(secret);
    if cleaned.is_empty() {
        return Err("TOTP-секрет пуст".to_string());
    }

    let mut out = Vec::with_capacity(cleaned.len() * 5 / 8);
    let mut buffer: u32 = 0;
    let mut bits: u32 = 0;
    for ch in cleaned.chars() {
        let value = match ch {
            'A'..='Z' => ch as u32 - 'A' as u32,
            '2'..='7' => ch as u32 - '2' as u32 + 26,
            other => return Err(format!("недопустимый символ base32: {other}")),
        };
        buffer = (buffer << 5) | value;
        bits += 5;
        if bits >= 8 {
            bits -= 8;
            out.push(((buffer >> bits) & 0xFF) as u8);
        }
    }

    if out.is_empty() {
        return Err("TOTP-секрет слишком короткий".to_string());
    }
    Ok(out)
}

/// Текущий 6-значный код на момент `unix_secs`.
pub fn code_at(secret: &str, unix_secs: u64) -> Result<String, String> {
    let key = decode_base32(secret)?;
    let counter = unix_secs / 30;

    let mut mac = HmacSha1::new_from_slice(&key).map_err(|e| format!("ошибка HMAC: {e}"))?;
    mac.update(&counter.to_be_bytes());
    let digest = mac.finalize().into_bytes();

    let offset = (digest[19] & 0x0F) as usize;
    let binary = ((digest[offset] as u32 & 0x7F) << 24)
        | ((digest[offset + 1] as u32) << 16)
        | ((digest[offset + 2] as u32) << 8)
        | (digest[offset + 3] as u32);

    Ok(format!("{:06}", binary % 1_000_000))
}
