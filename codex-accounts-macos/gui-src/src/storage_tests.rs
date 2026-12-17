use super::*;

/// Свой временный файл на каждый тест: имя теста + pid.
fn temp_file(name: &str) -> PathBuf {
    let path = std::env::temp_dir().join(format!(
        "codex_accounts_test_{name}_{}.txt",
        std::process::id()
    ));
    let _ = fs::remove_file(&path);
    path
}

fn acc(email: &str, password: &str, secret: &str, phone: &str) -> UserAccount {
    UserAccount {
        email: email.to_string(),
        password: password.to_string(),
        secret: secret.to_string(),
        phone: phone.to_string(),
    }
}

/// Содержимое файла без BOM, чтобы сравнивать ровно записанные строки.
fn read_text(path: &Path) -> String {
    String::from_utf8(strip_bom(&fs::read(path).unwrap()).to_vec()).unwrap()
}

#[test]
fn save_adds_account_to_missing_file() {
    let path = temp_file("save_missing");
    let replaced = save_user_account(&path, &acc("User@Example.com", "pass", "secret", "")).unwrap();

    assert!(!replaced, "нового аккаунта не было - замены нет");
    let bytes = fs::read(&path).unwrap();
    assert!(
        bytes.starts_with(&[0xEF, 0xBB, 0xBF]),
        "файл должен начинаться с BOM"
    );
    // Телефон пустой - четвёртого поля нет.
    assert_eq!(read_text(&path), "User@Example.com | pass | secret\r\n");

    let loaded = load_user_accounts(&path).unwrap();
    assert_eq!(loaded.len(), 1);
    assert_eq!(loaded[0].email, "User@Example.com");
    assert_eq!(loaded[0].phone, "");

    fs::remove_file(&path).unwrap();
}

#[test]
fn save_adds_account_to_empty_file() {
    let path = temp_file("save_empty");
    fs::write(&path, "").unwrap();

    let replaced = save_user_account(&path, &acc("a@x.ru", "p", "s", "")).unwrap();

    assert!(!replaced);
    assert_eq!(read_text(&path), "a@x.ru | p | s\r\n");
    assert_eq!(load_user_accounts(&path).unwrap().len(), 1);

    fs::remove_file(&path).unwrap();
}

#[test]
fn save_replaces_email_case_insensitive_with_phone() {
    let path = temp_file("save_replace");
    save_user_account(&path, &acc("a@x.ru", "old", "s1", "")).unwrap();

    let replaced = save_user_account(&path, &acc("A@X.RU", "new", "s2", "123")).unwrap();

    assert!(replaced, "аккаунт с тем же email (без учёта регистра) заменяется");
    // Непустой телефон пишется четвёртым полем.
    assert_eq!(read_text(&path), "A@X.RU | new | s2 | 123\r\n");
    let loaded = load_user_accounts(&path).unwrap();
    assert_eq!(loaded.len(), 1);
    assert_eq!(loaded[0].password, "new");
    assert_eq!(loaded[0].phone, "123");

    fs::remove_file(&path).unwrap();
}

#[test]
fn update_replaces_line_in_place_keeping_order_and_comments() {
    let path = temp_file("update_in_place");
    fs::write(
        &path,
        "# первый комментарий\r\nfirst@x.ru | p1 | s1\r\n# второй\r\nsecond@x.ru | p2 | s2\r\n",
    )
    .unwrap();

    update_user_account(&path, "first@x.ru", &acc("first@x.ru", "np", "ns", "555")).unwrap();

    assert_eq!(
        read_text(&path),
        "# первый комментарий\r\nfirst@x.ru | np | ns | 555\r\n# второй\r\nsecond@x.ru | p2 | s2\r\n"
    );

    fs::remove_file(&path).unwrap();
}

#[test]
fn update_renames_email() {
    let path = temp_file("update_rename");
    fs::write(&path, "a@x.ru | p1 | s1\r\nb@x.ru | p2 | s2\r\n").unwrap();

    update_user_account(&path, "a@x.ru", &acc("new@x.ru", "p1", "s1", "")).unwrap();

    assert_eq!(read_text(&path), "new@x.ru | p1 | s1\r\nb@x.ru | p2 | s2\r\n");
    let emails: Vec<String> = load_user_accounts(&path)
        .unwrap()
        .into_iter()
        .map(|a| a.email)
        .collect();
    assert_eq!(emails, vec!["new@x.ru", "b@x.ru"]);

    fs::remove_file(&path).unwrap();
}

#[test]
fn update_rename_to_existing_email_is_error() {
    let path = temp_file("update_rename_conflict");
    let original = "a@x.ru | p1 | s1\r\nb@x.ru | p2 | s2\r\n";
    fs::write(&path, original).unwrap();

    let result = update_user_account(&path, "a@x.ru", &acc("B@X.RU", "p1", "s1", ""));

    assert!(result.is_err(), "переименование в занятый email - ошибка");
    assert_eq!(fs::read(&path).unwrap(), original.as_bytes(), "файл не меняется");

    fs::remove_file(&path).unwrap();
}

#[test]
fn update_appends_when_original_missing() {
    let path = temp_file("update_append");
    fs::write(&path, "a@x.ru | p1 | s1\r\n").unwrap();

    update_user_account(&path, "ghost@x.ru", &acc("ghost@x.ru", "p9", "s9", "777")).unwrap();

    assert_eq!(
        read_text(&path),
        "a@x.ru | p1 | s1\r\nghost@x.ru | p9 | s9 | 777\r\n"
    );

    fs::remove_file(&path).unwrap();
}

#[test]
fn delete_removes_matching_line() {
    let path = temp_file("delete_found");
    fs::write(&path, "# шапка\r\na@x.ru | p1 | s1\r\nB@X.RU | p2 | s2\r\n").unwrap();

    assert!(delete_user_account(&path, "b@x.ru").unwrap());

    assert_eq!(read_text(&path), "# шапка\r\na@x.ru | p1 | s1\r\n");

    fs::remove_file(&path).unwrap();
}

#[test]
fn delete_missing_email_returns_false_and_keeps_file() {
    let path = temp_file("delete_missing");
    let original = "# шапка\r\na@x.ru | p1 | s1\r\n";
    fs::write(&path, original).unwrap();

    assert!(!delete_user_account(&path, "nobody@x.ru").unwrap());

    assert_eq!(fs::read(&path).unwrap(), original.as_bytes(), "файл не меняется");

    fs::remove_file(&path).unwrap();
}

fn pool_file(name: &str) -> PathBuf {
    let path = temp_file(name);
    fs::write(
        &path,
        "{\"version\":1,\"accounts\":[\
            {\"email\":\"a@x.ru\",\"accountLabel\":\"A\",\"refreshToken\":\"r1\"},\
            {\"email\":\"B@X.ru\",\"accountLabel\":\"B\",\"refreshToken\":\"r2\"}],\
            \"activeIndex\":1}",
    )
    .unwrap();
    path
}

#[test]
fn remove_pool_account_deletes_by_email_and_keeps_fields() {
    let path = pool_file("pool_remove");

    let removed = remove_pool_account(&path, "b@x.ru").unwrap();

    let entry = removed.expect("запись должна вернуться для «Вернуть»");
    assert_eq!(entry.get("refreshToken").and_then(|v| v.as_str()), Some("r2"));

    let pool = load_pool(&path).unwrap();
    assert_eq!(pool.accounts.len(), 1);
    assert_eq!(pool.accounts[0].email, "a@x.ru");
    // Остальные поля файла сохранены.
    let text = read_text(&path);
    assert!(text.contains("\"version\":1") || text.contains("\"version\": 1"));
    assert!(text.contains("r1"));
    // activeIndex сдвинут: указал на удалённый -> на предыдущий.
    assert_eq!(pool.active_index, Some(0));

    fs::remove_file(&path).unwrap();
}

#[test]
fn read_router_active_checked_distinguishes_missing_and_empty() {
    let path = temp_file("router_status_checked");
    assert!(read_router_active_account_id_checked(&path).is_err());

    fs::write(&path, "{broken").unwrap();
    assert!(read_router_active_account_id_checked(&path).is_err());

    // Валидный JSON без активного аккаунта — Ok(None), а не ошибка.
    fs::write(&path, r#"{"state":"running","lastAccountId":null}"#).unwrap();
    assert_eq!(read_router_active_account_id_checked(&path), Ok(None));

    fs::write(&path, r#"{"state":"running"}"#).unwrap();
    assert_eq!(read_router_active_account_id_checked(&path), Ok(None));

    fs::write(&path, r#"{"lastAccountId":"  "}"#).unwrap();
    assert_eq!(read_router_active_account_id_checked(&path), Ok(None));

    fs::write(&path, r#"{"lastAccountId":"abc-123"}"#).unwrap();
    assert_eq!(
        read_router_active_account_id_checked(&path),
        Ok(Some("abc-123".to_string()))
    );

    fs::remove_file(&path).unwrap();
}

#[test]
fn load_usage_summary_sums_jsonl_and_skips_broken_lines() {
    let path = temp_file("usage_ledger");
    fs::write(
        &path,
        concat!(
            r#"{"createdAt":1,"outcome":"success","tokens":{"inputTokens":100,"outputTokens":20,"cachedInputTokens":30,"reasoningTokens":5,"totalTokens":120}}"#,
            "\n",
            "{broken json line\n",
            "\n",
            r#"{"createdAt":2,"outcome":"failure","tokens":{"inputTokens":1,"outputTokens":2}}"#,
            "\n",
            r#"{"createdAt":3,"outcome":"success","tokens":{"totalTokens":50,"inputTokens":40,"outputTokens":10,"cachedInputTokens":0,"reasoningTokens":0}}"#,
            "\n",
            r#"{"createdAt":4,"outcome":"success","noTokensHere":true}"#,
            "\n"
        ),
    )
    .unwrap();

    let usage = load_usage_summary(&path).expect("файл существует");
    assert_eq!(usage.total_tokens, 170);
    assert_eq!(usage.input_tokens, 141);
    assert_eq!(usage.output_tokens, 32);
    assert_eq!(usage.cached_input_tokens, 30);
    assert_eq!(usage.reasoning_tokens, 5);
    assert_eq!(usage.requests, 3);

    fs::remove_file(&path).unwrap();
    assert_eq!(load_usage_summary(&path), None, "нет файла — None");
}

#[test]
fn safe_account_name_matches_marker_contract() {
    assert_eq!(safe_account_name("User.Name+tag@Example.com"), "User.Name_tag");
    assert_eq!(safe_account_name("a  b@x.ru"), "a_b", "подряд идущие заменяются одним _");
    assert_eq!(safe_account_name("no-at-sign"), "no-at-sign");
    assert_eq!(safe_account_name(""), "account");
    assert_eq!(safe_account_name("@x.ru"), "account");
    let long = format!("{}@x.ru", "a".repeat(80));
    assert_eq!(safe_account_name(&long).len(), 60);
}

#[test]
fn deactivated_marker_path_and_detection() {
    assert_eq!(
        deactivated_marker("user@x.ru"),
        Some(state_dir().join("deactivated-user.json"))
    );
    assert_eq!(deactivated_marker("  "), None);
    assert!(!is_account_deactivated("   "));

    let dir = temp_file("deactivated_dir");
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    let marker = deactivated_marker_in(&dir, "a+b@x.ru");
    assert_eq!(marker, dir.join("deactivated-a_b.json"));
    assert!(!is_account_deactivated_in(&dir, "a+b@x.ru"));

    fs::write(
        &marker,
        r#"{"email":"a+b@x.ru","detected_at_ms":1,"reason":"deleted_or_deactivated"}"#,
    )
    .unwrap();
    assert!(marker.is_file());
    assert!(is_account_deactivated_in(&dir, "a+b@x.ru"));
    assert!(!is_account_deactivated_in(&dir, "other@x.ru"));

    fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn delete_deactivated_marker_removes_existing_and_reports_missing() {
    let dir = temp_file("deactivated_remove_dir");
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();

    let marker = deactivated_marker_in(&dir, "User+tag@x.ru");
    assert!(!delete_deactivated_marker_in(&dir, "User+tag@x.ru").unwrap());
    fs::write(&marker, r#"{"email":"User+tag@x.ru"}"#).unwrap();
    assert!(is_account_deactivated_in(&dir, "User+tag@x.ru"));
    assert!(delete_deactivated_marker_in(&dir, " User+tag@x.ru ").unwrap());
    assert!(!marker.exists());
    assert!(!is_account_deactivated_in(&dir, "User+tag@x.ru"));
    assert!(!delete_deactivated_marker_in(&dir, "User+tag@x.ru").unwrap());
    assert!(!delete_deactivated_marker_in(&dir, "  ").unwrap());

    fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn remove_account_proxy_binding_deletes_matching_key_case_insensitive() {
    let path = temp_file("proxy_binding_remove");
    fs::write(
        &path,
        r#"{
  "_comment": "email -> proxy",
  "Blocked@Example.com": "http://user:pass@1.2.3.4:8080",
  "other@x.ru": "http://5.6.7.8:3128"
}"#,
    )
    .unwrap();

    assert!(remove_account_proxy_binding(&path, " blocked@example.com ").unwrap());
    let value: serde_json::Value =
        serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert_eq!(value["_comment"], serde_json::json!("email -> proxy"));
    assert_eq!(
        value["other@x.ru"],
        serde_json::json!("http://5.6.7.8:3128")
    );
    assert_eq!(value.as_object().unwrap().len(), 2);
    assert!(value.get("Blocked@Example.com").is_none());

    // Повторно ключа нет — false, файл не трогаем.
    let before = fs::read(&path).unwrap();
    assert!(!remove_account_proxy_binding(&path, "blocked@example.com").unwrap());
    assert_eq!(fs::read(&path).unwrap(), before);

    fs::remove_file(&path).unwrap();
}

#[test]
fn remove_account_proxy_binding_handles_missing_file_and_bad_json() {
    let missing = temp_file("proxy_binding_missing");
    assert!(!remove_account_proxy_binding(&missing, "a@x.ru").unwrap());

    let bad = temp_file("proxy_binding_bad");
    fs::write(&bad, "{not json").unwrap();
    assert!(remove_account_proxy_binding(&bad, "a@x.ru").is_err());
    assert_eq!(fs::read_to_string(&bad).unwrap(), "{not json");
    fs::remove_file(&bad).unwrap();
}

#[test]
fn load_pool_detects_expired_login_markers() {
    let path = temp_file("pool_login_expired");
    fs::write(
        &path,
        r#"{"version":3,"accounts":[
            {"email":"expired@x.ru","authInvalidatedAt":1797405638142,"authInvalidationErrorCode":"token_revoked","cooldownReason":"auth-failure","coolingDownUntil":1797405938142},
            {"email":"normal@x.ru"},
            {"email":"nulls@x.ru","authInvalidatedAt":null,"authInvalidationErrorCode":null,"cooldownReason":null,"coolingDownUntil":null},
            {"email":"code@x.ru","authInvalidationErrorCode":"token-invalid"},
            {"email":"cool@x.ru","cooldownReason":"auth-failure"},
            {"email":"zero@x.ru","authInvalidatedAt":0}
        ]}"#,
    )
    .unwrap();

    let pool = load_pool(&path).unwrap();
    assert_eq!(pool.accounts.len(), 6);

    let expired = &pool.accounts[0];
    assert!(expired.is_login_expired());
    assert_eq!(expired.auth_invalidated_at, Some(1797405638142.0));
    assert_eq!(
        expired.auth_invalidation_error_code.as_deref(),
        Some("token_revoked")
    );
    assert_eq!(expired.cooldown_reason.as_deref(), Some("auth-failure"));
    assert_eq!(expired.cooling_down_until, Some(1797405938142.0));

    assert!(!pool.accounts[1].is_login_expired());
    assert!(!pool.accounts[2].is_login_expired(), "null-поля — не истёкший вход");
    assert!(pool.accounts[3].is_login_expired(), "код ошибки инвалидации");
    assert!(pool.accounts[4].is_login_expired(), "auth-failure в кулдауне");
    assert!(!pool.accounts[5].is_login_expired(), "нулевая отметка — не истёк");

    fs::remove_file(&path).unwrap();
}

#[test]
fn remove_pool_account_keeps_active_index_pointing_to_next_and_shifts_family() {
    let path = temp_file("pool_remove_index");
    fs::write(
        &path,
        r#"{"version":3,"accounts":[
            {"email":"a@x.ru","accountLabel":"A"},
            {"email":"b@x.ru","accountLabel":"B"},
            {"email":"c@x.ru","accountLabel":"C"}
        ],"activeIndex":1,"activeIndexByFamily":{"codex":2,"gpt-5":1,"gpt-5.2":0}}"#,
    )
    .unwrap();

    // Удаляем активный (позиция 1): индекс остаётся 1 — на его место встал c@x.ru.
    remove_pool_account(&path, "b@x.ru").unwrap();
    let value: serde_json::Value =
        serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert_eq!(value["activeIndex"], serde_json::json!(1));
    assert_eq!(value["activeIndexByFamily"]["codex"], serde_json::json!(1));
    assert_eq!(value["activeIndexByFamily"]["gpt-5"], serde_json::json!(1));
    assert_eq!(value["activeIndexByFamily"]["gpt-5.2"], serde_json::json!(0));

    // Удаляем последний оставшийся элемент, на который указывал индекс: clamp до 0.
    remove_pool_account(&path, "c@x.ru").unwrap();
    let value: serde_json::Value =
        serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    assert_eq!(value["activeIndex"], serde_json::json!(0));
    assert_eq!(value["activeIndexByFamily"]["codex"], serde_json::json!(0));
    assert_eq!(value["activeIndexByFamily"]["gpt-5"], serde_json::json!(0));

    fs::remove_file(&path).unwrap();
}

#[test]
fn remove_pool_account_missing_email_returns_none() {
    let path = pool_file("pool_remove_missing");

    assert!(remove_pool_account(&path, "nobody@x.ru").unwrap().is_none());
    assert_eq!(load_pool(&path).unwrap().accounts.len(), 2);

    fs::remove_file(&path).unwrap();
}

#[test]
fn restore_pool_account_appends_entry_back() {
    let path = pool_file("pool_restore");
    remove_pool_account(&path, "b@x.ru").unwrap();

    let entry = serde_json::json!({"email":"b@x.ru","accountLabel":"B","refreshToken":"r2"});
    restore_pool_account(&path, &entry).unwrap();

    let pool = load_pool(&path).unwrap();
    assert_eq!(pool.accounts.len(), 2);
    assert!(pool.accounts.iter().any(|a| a.email == "b@x.ru"));

    fs::remove_file(&path).unwrap();
}

#[test]
fn load_reads_saved_accounts() {
    let path = temp_file("round_trip");
    save_user_account(&path, &acc("one@x.ru", "p1", "s1", "")).unwrap();
    save_user_account(&path, &acc("two@x.ru", "p2", "s2", "+7 999 000-00-00")).unwrap();

    let loaded = load_user_accounts(&path).unwrap();

    assert_eq!(loaded.len(), 2);
    assert_eq!(loaded[0].email, "one@x.ru");
    assert_eq!(loaded[0].password, "p1");
    assert_eq!(loaded[0].secret, "s1");
    assert_eq!(loaded[0].phone, "");
    assert_eq!(loaded[1].email, "two@x.ru");
    assert_eq!(loaded[1].password, "p2");
    assert_eq!(loaded[1].secret, "s2");
    assert_eq!(loaded[1].phone, "+7 999 000-00-00");

    fs::remove_file(&path).unwrap();
}

#[test]
fn parse_extracts_accounts_from_purchase_text() {
    // Ровно тот вид, который присылает продавец: заголовки, пустые строки, разделитель '|'.
    let text = "[1/3] Ваша покупка:\n\n\
        demo-user-1@example.com | demo-password-1 | demo-totp-secret-1\n\n\
        [2/3] Ваша покупка:\n\n\
        demo-user-2@example.com | demo-password-2 | demo-totp-secret-2\n\n\
        [3/3] Ваша покупка:\n\n\
        demo-user-3@example.com | demo-password-3 | demo-totp-secret-3\n";
    let accounts = parse_accounts_text(text);

    assert_eq!(accounts.len(), 3);
    assert_eq!(accounts[0].email, "demo-user-1@example.com");
    assert_eq!(accounts[0].password, "demo-password-1");
    assert_eq!(accounts[0].secret, "demo-totp-secret-1");
    assert_eq!(accounts[0].phone, "");
    assert_eq!(accounts[1].email, "demo-user-2@example.com");
    assert_eq!(accounts[1].password, "demo-password-2");
    assert_eq!(accounts[2].email, "demo-user-3@example.com");
    assert_eq!(accounts[2].password, "demo-password-3");
}

#[test]
fn parse_strips_junk_around_pipe_account() {
    let text = "Покупка: user@example.com | pass123 | JBSWY3DPEHPK3PXP | +1234567\n";
    let accounts = parse_accounts_text(text);

    assert_eq!(accounts.len(), 1);
    assert_eq!(accounts[0].email, "user@example.com");
    assert_eq!(accounts[0].password, "pass123");
    assert_eq!(accounts[0].secret, "JBSWY3DPEHPK3PXP");
    assert_eq!(accounts[0].phone, "+1234567");
}

#[test]
fn parse_line_without_separator() {
    let accounts = parse_accounts_text("аккаунт готов: john@x.com пароль1 secretkey123\n");

    assert_eq!(accounts.len(), 1);
    assert_eq!(accounts[0].email, "john@x.com");
    assert_eq!(accounts[0].password, "пароль1");
    assert_eq!(accounts[0].secret, "secretkey123");
}

#[test]
fn parse_skips_garbage_and_dedupes() {
    let text = "# комментарий\n\
        просто текст без почты\n\
        a@x.ru | p1 | s1\n\
        A@X.RU | p2 | s2\n\
        another@x.co | q | w\n";
    let accounts = parse_accounts_text(text);

    assert_eq!(accounts.len(), 2, "дубликат email схлопывается, мусор пропускается");
    assert_eq!(accounts[0].email, "a@x.ru");
    assert_eq!(accounts[0].password, "p1", "первое вхождение побеждает");
    assert_eq!(accounts[1].email, "another@x.co");
}

#[test]
fn parse_email_without_tld_or_domain_rejected() {
    assert!(parse_accounts_text("user@localhost | p | s\n").is_empty());
    assert!(parse_accounts_text("не @ вообще | p | s\n").is_empty());
    assert_eq!(parse_accounts_text("ok@example.com | p | s\n").len(), 1);
}

#[test]
fn parsed_accounts_round_trip_through_storage() {
    let path = temp_file("parse_round_trip");
    let accounts = parse_accounts_text(
        "[1/2] Ваша покупка:\n\nnew@x.ru | pass | JBSWY3DPEHPK3PXP\n\n[2/2]\n\nsecond@x.ru | p2 | s2\n",
    );
    for account in &accounts {
        save_user_account(&path, account).unwrap();
    }
    let loaded = load_user_accounts(&path).unwrap();

    assert_eq!(loaded.len(), 2);
    assert_eq!(loaded[0].email, "new@x.ru");
    assert_eq!(loaded[1].email, "second@x.ru");

    fs::remove_file(&path).unwrap();
}

#[test]
fn save_multiple_accounts_atomically_in_one_write() {
    let path = temp_file("save_many");
    fs::write(&path, "# шапка\r\na@x.ru | old | s1\r\n").unwrap();

    let (added, updated) = save_user_accounts(
        &path,
        &[
            acc("a@x.ru", "new", "s1", ""),
            acc("b@x.ru", "p2", "s2", "123"),
            acc("c@x.ru", "p3", "s3", ""),
        ],
    )
    .unwrap();

    assert_eq!((added, updated), (2, 1));
    assert_eq!(
        read_text(&path),
        "# шапка\r\na@x.ru | new | s1\r\nb@x.ru | p2 | s2 | 123\r\nc@x.ru | p3 | s3\r\n"
    );

    fs::remove_file(&path).unwrap();
}

#[test]
fn atomic_write_replaces_file_and_leaves_no_temp() {
    let path = temp_file("atomic_ok");
    fs::write(&path, "old").unwrap();

    write_atomic(&path, b"new content").unwrap();

    assert_eq!(fs::read_to_string(&path).unwrap(), "new content");
    let prefix = format!(
        ".{}.",
        path.file_name().unwrap().to_string_lossy()
    );
    let leftovers: Vec<_> = fs::read_dir(std::env::temp_dir())
        .unwrap()
        .flatten()
        .filter(|e| e.file_name().to_string_lossy().starts_with(&prefix))
        .collect();
    assert!(leftovers.is_empty(), "временные файлы должны быть удалены");

    fs::remove_file(&path).unwrap();
}

#[test]
fn atomic_write_failure_keeps_old_target_and_removes_temp() {
    let path = temp_file("atomic_fail");
    fs::create_dir_all(&path).unwrap();
    let sentinel = path.join("sentinel.txt");
    fs::write(&sentinel, "keep").unwrap();

    let result = write_atomic(&path, b"new");

    assert!(result.is_err(), "запись поверх каталога должна упасть");
    assert_eq!(fs::read_to_string(&sentinel).unwrap(), "keep");
    let prefix = format!(
        ".{}.",
        path.file_name().unwrap().to_string_lossy()
    );
    let leftovers: Vec<_> = fs::read_dir(std::env::temp_dir())
        .unwrap()
        .flatten()
        .filter(|e| e.file_name().to_string_lossy().starts_with(&prefix))
        .collect();
    assert!(leftovers.is_empty(), "временный файл должен быть удалён при ошибке");

    fs::remove_dir_all(&path).unwrap();
}
