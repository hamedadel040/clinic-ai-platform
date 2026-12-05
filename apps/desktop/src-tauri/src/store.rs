//! Offline SQLite store for the Clinic Agent desktop shell.
//!
//! One file, one `Connection`: every table mirrors a server shape from
//! `services/backend/API-CONTRACT.md`. Rows keep the full server JSON in a
//! `payload` column plus the few columns the offline reads filter on
//! (clinic, date, conversation). `pending = 1` means "changed locally and
//! not yet pushed to the server" — the sync engine (sync.rs) owns that flag.
//!
//! Nothing here talks to the network. The dashboard reads through the
//! Tauri commands in commands.rs, which call these helpers.

use chrono::Utc;
use rusqlite::{params, Connection, Result as SqlResult};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use uuid::Uuid;

pub const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clinics (
    id TEXT PRIMARY KEY,
    name TEXT,
    payload TEXT NOT NULL,
    updated_at TEXT,
    synced_at TEXT
);
CREATE TABLE IF NOT EXISTS appointments (
    id TEXT PRIMARY KEY,
    clinic_id TEXT,
    patient_phone TEXT,
    patient_name TEXT,
    doctor_id TEXT,
    doctor_name TEXT,
    service_id TEXT,
    service_name TEXT,
    price REAL,
    starts_at TEXT,
    ends_at TEXT,
    status TEXT,
    source TEXT,
    notes TEXT,
    conversation_id TEXT,
    preferred_time TEXT,
    created_at TEXT,
    updated_at TEXT,
    pending INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_appt_clinic_date ON appointments(clinic_id, starts_at);
CREATE TABLE IF NOT EXISTS patients (
    id TEXT PRIMARY KEY,
    clinic_id TEXT,
    phone TEXT,
    name TEXT,
    visits INTEGER,
    last_visit TEXT,
    notes TEXT,
    created_at TEXT,
    updated_at TEXT,
    pending INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_patient_clinic_phone ON patients(clinic_id, phone);
CREATE TABLE IF NOT EXISTS services (
    id TEXT PRIMARY KEY,
    clinic_id TEXT,
    name TEXT,
    description TEXT,
    price REAL,
    duration_minutes INTEGER,
    is_active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT,
    pending INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS doctors (
    id TEXT PRIMARY KEY,
    clinic_id TEXT,
    name TEXT,
    title TEXT,
    specialty TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT,
    pending INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    clinic_id TEXT,
    patient_phone TEXT,
    patient_name TEXT,
    channel TEXT,
    status TEXT,
    state TEXT,
    bot_paused INTEGER NOT NULL DEFAULT 0,
    unread_count INTEGER NOT NULL DEFAULT 0,
    last_message_at TEXT,
    last_preview TEXT,
    assignee_user_id TEXT,
    created_at TEXT,
    updated_at TEXT,
    pending INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conv_clinic ON conversations(clinic_id, last_message_at);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT,
    direction TEXT,
    sender TEXT,
    body TEXT,
    channel TEXT,
    status TEXT,
    content_type TEXT,
    media_url TEXT,
    wa_message_id TEXT,
    created_at TEXT,
    pending INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id, created_at);
-- Outbox: local writes waiting for a connection, in insertion order.
-- `id` IS the order (AUTOINCREMENT). `idempotency_key` is sent with the
-- request so a retried push can never create the same row twice server-side.
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    resource_id TEXT,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
);
-- Conflicts: the server changed a row we had also changed offline.
-- Server wins; the row is kept here so the user is told, never silently.
CREATE TABLE IF NOT EXISTS conflicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resource TEXT NOT NULL,
    resource_id TEXT,
    summary TEXT NOT NULL,
    server_payload TEXT,
    local_payload TEXT,
    created_at TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0
);
"#;

pub fn now_iso() -> String {
    Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}

pub fn new_id() -> String {
    Uuid::new_v4().to_string()
}

pub fn open_db(path: &std::path::Path) -> SqlResult<Connection> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).ok();
    }
    let conn = Connection::open(path)?;
    conn.execute_batch("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;")?;
    conn.execute_batch(SCHEMA)?;
    Ok(conn)
}

/// In-memory DB, for tests.
pub fn open_memory() -> SqlResult<Connection> {
    let conn = Connection::open_in_memory()?;
    conn.execute_batch(SCHEMA)?;
    Ok(conn)
}

// --- small JSON helpers -----------------------------------------------------

pub fn s(v: &Value, k: &str) -> Option<String> {
    v.get(k).and_then(|x| x.as_str()).map(|x| x.to_string())
}

pub fn fnum(v: &Value, k: &str) -> Option<f64> {
    v.get(k).and_then(|x| x.as_f64())
}

pub fn inum(v: &Value, k: &str) -> Option<i64> {
    v.get(k).and_then(|x| x.as_i64())
}

pub fn boolean(v: &Value, k: &str) -> bool {
    v.get(k).and_then(|x| x.as_bool()).unwrap_or(false)
}

fn row_payload(row: &rusqlite::Row, idx: usize) -> SqlResult<Value> {
    let text: String = row.get(idx)?;
    Ok(serde_json::from_str(&text).unwrap_or(Value::Null))
}

// --- meta (sync state, cached blobs) ----------------------------------------

pub fn meta_get(conn: &Connection, key: &str) -> SqlResult<Option<String>> {
    let mut stmt = conn.prepare("SELECT value FROM meta WHERE key = ?1")?;
    let mut rows = stmt.query(params![key])?;
    if let Some(row) = rows.next()? {
        Ok(Some(row.get(0)?))
    } else {
        Ok(None)
    }
}

pub fn meta_set(conn: &Connection, key: &str, value: &str) -> SqlResult<()> {
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?1, ?2) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        params![key, value],
    )?;
    Ok(())
}

pub fn last_sync_at(conn: &Connection) -> Option<String> {
    meta_get(conn, "last_sync_at").ok().flatten()
}

pub fn pending_count(conn: &Connection) -> i64 {
    conn.query_row(
        "SELECT COUNT(*) FROM outbox WHERE status = 'pending'",
        [],
        |r| r.get(0),
    )
    .unwrap_or(0)
}

pub fn failed_count(conn: &Connection) -> i64 {
    conn.query_row(
        "SELECT COUNT(*) FROM outbox WHERE status = 'failed'",
        [],
        |r| r.get(0),
    )
    .unwrap_or(0)
}

// --- clinics / services / doctors (server-driven, embedded on Clinic) ------

pub fn upsert_clinic(conn: &Connection, clinic: &Value) -> SqlResult<()> {
    let id = s(clinic, "id").unwrap_or_default();
    let name = s(clinic, "name");
    let updated_at = s(clinic, "updated_at");
    let now = now_iso();
    conn.execute(
        "INSERT INTO clinics(id, name, payload, updated_at, synced_at) VALUES (?1, ?2, ?3, ?4, ?5)
         ON CONFLICT(id) DO UPDATE SET name = excluded.name, payload = excluded.payload,
         updated_at = excluded.updated_at, synced_at = excluded.synced_at",
        params![id, name, clinic.to_string(), updated_at, now],
    )?;
    // Services & doctors ride on the Clinic payload; keep their tables in step.
    if let Some(services) = clinic.get("services").and_then(|x| x.as_array()) {
        for svc in services {
            upsert_service(conn, &id, svc)?;
        }
        let ids: Vec<String> = services.iter().filter_map(|x| s(x, "id")).collect();
        prune_missing(conn, "services", &id, &ids)?;
    }
    if let Some(doctors) = clinic.get("doctors").and_then(|x| x.as_array()) {
        for doc in doctors {
            upsert_doctor(conn, &id, doc)?;
        }
        let ids: Vec<String> = doctors.iter().filter_map(|x| s(x, "id")).collect();
        prune_missing(conn, "doctors", &id, &ids)?;
    }
    Ok(())
}

/// Delete local rows of a clinic that the server no longer lists — but
/// never delete a row with an unsynced local change.
fn prune_missing(
    conn: &Connection,
    table: &str,
    clinic_id: &str,
    keep: &[String],
) -> SqlResult<()> {
    if keep.is_empty() {
        conn.execute(
            &format!("DELETE FROM {table} WHERE clinic_id = ?1 AND pending = 0"),
            params![clinic_id],
        )?;
        return Ok(());
    }
    let placeholders = keep.iter().map(|_| "?").collect::<Vec<_>>().join(",");
    let sql = format!(
        "DELETE FROM {table} WHERE clinic_id = ?1 AND pending = 0 AND id NOT IN ({placeholders})"
    );
    let mut p: Vec<&dyn rusqlite::types::ToSql> = vec![&clinic_id];
    let refs: Vec<&String> = keep.iter().collect();
    for r in refs {
        p.push(r);
    }
    conn.execute(&sql, &p[..])?;
    Ok(())
}

pub fn upsert_service(conn: &Connection, clinic_id: &str, svc: &Value) -> SqlResult<()> {
    conn.execute(
        "INSERT INTO services(id, clinic_id, name, description, price, duration_minutes, is_active, updated_at, pending, payload)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, 0, ?9)
         ON CONFLICT(id) DO UPDATE SET clinic_id = excluded.clinic_id, name = excluded.name,
         description = excluded.description, price = excluded.price,
         duration_minutes = excluded.duration_minutes, is_active = excluded.is_active,
         updated_at = excluded.updated_at, pending = 0, payload = excluded.payload",
        params![
            s(svc, "id").unwrap_or_default(),
            clinic_id,
            s(svc, "name"),
            s(svc, "description"),
            fnum(svc, "price"),
            inum(svc, "duration_minutes"),
            if boolean(svc, "is_active") || svc.get("is_active").is_none() { 1 } else { 0 },
            s(svc, "updated_at"),
            svc.to_string(),
        ],
    )?;
    Ok(())
}

pub fn upsert_doctor(conn: &Connection, clinic_id: &str, doc: &Value) -> SqlResult<()> {
    conn.execute(
        "INSERT INTO doctors(id, clinic_id, name, title, specialty, is_active, updated_at, pending, payload)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, 0, ?8)
         ON CONFLICT(id) DO UPDATE SET clinic_id = excluded.clinic_id, name = excluded.name,
         title = excluded.title, specialty = excluded.specialty, is_active = excluded.is_active,
         updated_at = excluded.updated_at, pending = 0, payload = excluded.payload",
        params![
            s(doc, "id").unwrap_or_default(),
            clinic_id,
            s(doc, "name"),
            s(doc, "title"),
            s(doc, "specialty"),
            if boolean(doc, "is_active") || doc.get("is_active").is_none() { 1 } else { 0 },
            s(doc, "updated_at"),
            doc.to_string(),
        ],
    )?;
    Ok(())
}

pub fn get_clinic(conn: &Connection, clinic_id: &str) -> SqlResult<Option<Value>> {
    let mut stmt = conn.prepare("SELECT payload FROM clinics WHERE id = ?1")?;
    let mut rows = stmt.query(params![clinic_id])?;
    if let Some(row) = rows.next()? {
        Ok(Some(row_payload(row, 0)?))
    } else {
        Ok(None)
    }
}

pub fn get_any_clinic(conn: &Connection) -> SqlResult<Option<Value>> {
    let mut stmt = conn.prepare("SELECT payload FROM clinics ORDER BY synced_at DESC LIMIT 1")?;
    let mut rows = stmt.query([])?;
    if let Some(row) = rows.next()? {
        Ok(Some(row_payload(row, 0)?))
    } else {
        Ok(None)
    }
}

pub fn list_services(conn: &Connection, clinic_id: &str) -> SqlResult<Vec<Value>> {
    let mut stmt = conn.prepare(
        "SELECT payload FROM services WHERE clinic_id = ?1 AND (is_active = 1 OR is_active IS NULL) ORDER BY name",
    )?;
    let rows = stmt.query_map(params![clinic_id], |r| row_payload(r, 0))?;
    rows.collect()
}

// --- appointments -----------------------------------------------------------

pub fn upsert_appointment(conn: &Connection, a: &Value) -> SqlResult<()> {
    conn.execute(
        "INSERT INTO appointments(id, clinic_id, patient_phone, patient_name, doctor_id, doctor_name,
         service_id, service_name, price, starts_at, ends_at, status, source, notes, conversation_id,
         preferred_time, created_at, updated_at, pending, payload)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, 0, ?19)
         ON CONFLICT(id) DO UPDATE SET clinic_id = excluded.clinic_id, patient_phone = excluded.patient_phone,
         patient_name = excluded.patient_name, doctor_id = excluded.doctor_id, doctor_name = excluded.doctor_name,
         service_id = excluded.service_id, service_name = excluded.service_name, price = excluded.price,
         starts_at = excluded.starts_at, ends_at = excluded.ends_at, status = excluded.status,
         source = excluded.source, notes = excluded.notes, conversation_id = excluded.conversation_id,
         preferred_time = excluded.preferred_time, created_at = excluded.created_at,
         updated_at = excluded.updated_at, pending = 0, payload = excluded.payload",
        params![
            s(a, "id").unwrap_or_default(),
            s(a, "clinic_id"),
            s(a, "patient_phone"),
            s(a, "patient_name"),
            s(a, "doctor_id"),
            s(a, "doctor_name"),
            s(a, "service_id"),
            s(a, "service_name"),
            fnum(a, "price"),
            s(a, "starts_at"),
            s(a, "ends_at"),
            s(a, "status"),
            s(a, "source"),
            s(a, "notes"),
            s(a, "conversation_id"),
            s(a, "preferred_time"),
            s(a, "created_at"),
            s(a, "updated_at"),
            a.to_string(),
        ],
    )?;
    Ok(())
}

pub fn get_appointment(conn: &Connection, id: &str) -> SqlResult<Option<Value>> {
    let mut stmt = conn.prepare("SELECT payload, pending FROM appointments WHERE id = ?1")?;
    let mut rows = stmt.query(params![id])?;
    if let Some(row) = rows.next()? {
        let mut v: Value = row_payload(row, 0)?;
        let pending: i64 = row.get(1)?;
        if pending == 1 {
            v["_pending_sync"] = json!(true);
        }
        Ok(Some(v))
    } else {
        Ok(None)
    }
}

pub fn appointment_pending(conn: &Connection, id: &str) -> bool {
    conn.query_row(
        "SELECT pending FROM appointments WHERE id = ?1",
        params![id],
        |r| r.get::<_, i64>(0),
    )
    .map(|v| v == 1)
    .unwrap_or(false)
}

pub fn appointment_updated_at(conn: &Connection, id: &str) -> Option<String> {
    conn.query_row(
        "SELECT updated_at FROM appointments WHERE id = ?1",
        params![id],
        |r| r.get::<_, Option<String>>(0),
    )
    .ok()
    .flatten()
}

pub fn delete_appointment(conn: &Connection, id: &str) -> SqlResult<()> {
    conn.execute("DELETE FROM appointments WHERE id = ?1", params![id])?;
    Ok(())
}

/// Appointments for one clinic day, in the `{date, appointments, requests}`
/// shape `GET /api/appointments?date=` returns, so the calendar page
/// renders local data unchanged. `requests` = status=requested, no slot.
pub fn appointments_for_date(conn: &Connection, clinic_id: &str, date: &str) -> SqlResult<Value> {
    let start = format!("{date}T00:00:00");
    let end = format!("{date}T23:59:59");
    let mut stmt = conn.prepare(
        "SELECT payload, pending FROM appointments WHERE clinic_id = ?1
         AND starts_at >= ?2 AND starts_at <= ?3 ORDER BY starts_at",
    )?;
    let day_rows = stmt.query_map(params![clinic_id, start, end], |r| {
        let mut v: Value = row_payload(r, 0)?;
        let pending: i64 = r.get(1)?;
        if pending == 1 {
            v["_pending_sync"] = json!(true);
        }
        Ok(v)
    })?;
    let mut appointments = Vec::new();
    for row in day_rows {
        appointments.push(row?);
    }
    let mut stmt2 = conn.prepare(
        "SELECT payload, pending FROM appointments WHERE clinic_id = ?1
         AND status = 'requested' AND (starts_at IS NULL OR starts_at = '') ORDER BY created_at DESC LIMIT 20",
    )?;
    let req_rows = stmt2.query_map(params![clinic_id], |r| {
        let mut v: Value = row_payload(r, 0)?;
        let pending: i64 = r.get(1)?;
        if pending == 1 {
            v["_pending_sync"] = json!(true);
        }
        Ok(v)
    })?;
    let mut requests = Vec::new();
    for row in req_rows {
        requests.push(row?);
    }
    Ok(json!({ "date": date, "appointments": appointments, "requests": requests }))
}

/// A local booking made offline: a real row immediately (so the calendar
/// shows it), flagged pending, plus its idempotency key for the push.
pub fn insert_local_appointment(
    conn: &Connection,
    clinic_id: &str,
    body: &Value,
) -> SqlResult<Value> {
    let id = new_id();
    let key = new_id();
    let now = now_iso();
    let mut a = body.clone();
    a["id"] = json!(id);
    a["clinic_id"] = json!(clinic_id);
    a["idempotency_key"] = json!(key);
    if a.get("status").is_none() {
        a["status"] = json!(if a.get("starts_at").is_none() {
            "requested"
        } else {
            "confirmed"
        });
    }
    if a.get("source").is_none() {
        a["source"] = json!("staff");
    }
    a["created_at"] = json!(now);
    a["updated_at"] = json!(now);
    a["_pending_sync"] = json!(true);
    conn.execute(
        "INSERT INTO appointments(id, clinic_id, patient_phone, patient_name, doctor_id, doctor_name,
         service_id, service_name, price, starts_at, ends_at, status, source, notes, conversation_id,
         preferred_time, created_at, updated_at, pending, payload)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, 1, ?19)",
        params![
            id,
            clinic_id,
            s(&a, "patient_phone"),
            s(&a, "patient_name"),
            s(&a, "doctor_id"),
            s(&a, "doctor_name"),
            s(&a, "service_id"),
            s(&a, "service_name"),
            fnum(&a, "price"),
            s(&a, "starts_at"),
            s(&a, "ends_at"),
            s(&a, "status"),
            s(&a, "source"),
            s(&a, "notes"),
            s(&a, "conversation_id"),
            s(&a, "preferred_time"),
            now,
            now,
            a.to_string(),
        ],
    )?;
    Ok(a)
}

/// Apply a local edit (status change / reschedule) to a local row and mark
/// it pending. Returns the updated row, or None when the row is unknown.
pub fn apply_local_appointment_patch(
    conn: &Connection,
    id: &str,
    patch: &Value,
) -> SqlResult<Option<Value>> {
    let Some(mut cur) = get_appointment(conn, id)? else {
        return Ok(None);
    };
    if let Some(obj) = patch.as_object() {
        for (k, v) in obj {
            cur[k] = v.clone();
        }
    }
    let now = now_iso();
    cur["updated_at"] = json!(now);
    cur["_pending_sync"] = json!(true);
    conn.execute(
        "UPDATE appointments SET patient_phone = ?2, patient_name = ?3, doctor_id = ?4, doctor_name = ?5,
         service_id = ?6, service_name = ?7, price = ?8, starts_at = ?9, ends_at = ?10, status = ?11,
         notes = ?12, updated_at = ?13, pending = 1, payload = ?14 WHERE id = ?1",
        params![
            id,
            s(&cur, "patient_phone"),
            s(&cur, "patient_name"),
            s(&cur, "doctor_id"),
            s(&cur, "doctor_name"),
            s(&cur, "service_id"),
            s(&cur, "service_name"),
            fnum(&cur, "price"),
            s(&cur, "starts_at"),
            s(&cur, "ends_at"),
            s(&cur, "status"),
            s(&cur, "notes"),
            now,
            cur.to_string(),
        ],
    )?;
    Ok(Some(cur))
}

// --- patients ---------------------------------------------------------------

pub fn upsert_patient(conn: &Connection, p: &Value) -> SqlResult<()> {
    conn.execute(
        "INSERT INTO patients(id, clinic_id, phone, name, visits, last_visit, notes, created_at, updated_at, pending, payload)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, 0, ?10)
         ON CONFLICT(id) DO UPDATE SET clinic_id = excluded.clinic_id, phone = excluded.phone,
         name = excluded.name, visits = excluded.visits, last_visit = excluded.last_visit,
         notes = excluded.notes, created_at = excluded.created_at, updated_at = excluded.updated_at,
         pending = 0, payload = excluded.payload",
        params![
            s(p, "id").unwrap_or_default(),
            s(p, "clinic_id"),
            s(p, "phone"),
            s(p, "name"),
            inum(p, "visits"),
            s(p, "last_visit"),
            s(p, "notes"),
            s(p, "created_at"),
            s(p, "updated_at"),
            p.to_string(),
        ],
    )?;
    Ok(())
}

pub fn get_patient(conn: &Connection, id: &str) -> SqlResult<Option<Value>> {
    let mut stmt = conn.prepare("SELECT payload, pending FROM patients WHERE id = ?1")?;
    let mut rows = stmt.query(params![id])?;
    if let Some(row) = rows.next()? {
        let mut v: Value = row_payload(row, 0)?;
        let pending: i64 = row.get(1)?;
        if pending == 1 {
            v["_pending_sync"] = json!(true);
        }
        Ok(Some(v))
    } else {
        Ok(None)
    }
}

pub fn patient_pending(conn: &Connection, id: &str) -> bool {
    conn.query_row(
        "SELECT pending FROM patients WHERE id = ?1",
        params![id],
        |r| r.get::<_, i64>(0),
    )
    .map(|v| v == 1)
    .unwrap_or(false)
}

pub fn patient_updated_at(conn: &Connection, id: &str) -> Option<String> {
    conn.query_row(
        "SELECT updated_at FROM patients WHERE id = ?1",
        params![id],
        |r| r.get::<_, Option<String>>(0),
    )
    .ok()
    .flatten()
}

pub fn list_patients(conn: &Connection, clinic_id: &str, q: Option<&str>) -> SqlResult<Vec<Value>> {
    let mut stmt = conn.prepare(
        "SELECT payload, pending FROM patients WHERE clinic_id = ?1
         AND (?2 IS NULL OR ?2 = '' OR phone LIKE '%' || ?2 || '%' OR name LIKE '%' || ?2 || '%')
         ORDER BY last_visit DESC, name LIMIT 100",
    )?;
    let rows = stmt.query_map(params![clinic_id, q.unwrap_or("")], |r| {
        let mut v: Value = row_payload(r, 0)?;
        let pending: i64 = r.get(1)?;
        if pending == 1 {
            v["_pending_sync"] = json!(true);
        }
        Ok(v)
    })?;
    rows.collect()
}

pub fn insert_local_patient(conn: &Connection, clinic_id: &str, body: &Value) -> SqlResult<Value> {
    let id = new_id();
    let key = new_id();
    let now = now_iso();
    let mut p = body.clone();
    p["id"] = json!(id);
    p["clinic_id"] = json!(clinic_id);
    p["idempotency_key"] = json!(key);
    p["created_at"] = json!(now);
    p["updated_at"] = json!(now);
    p["_pending_sync"] = json!(true);
    conn.execute(
        "INSERT INTO patients(id, clinic_id, phone, name, visits, last_visit, notes, created_at, updated_at, pending, payload)
         VALUES (?1, ?2, ?3, ?4, 0, NULL, ?5, ?6, ?7, 1, ?8)",
        params![id, clinic_id, s(&p, "phone"), s(&p, "name"), s(&p, "notes"), now, now, p.to_string()],
    )?;
    Ok(p)
}

pub fn apply_local_patient_patch(
    conn: &Connection,
    id: &str,
    patch: &Value,
) -> SqlResult<Option<Value>> {
    let Some(mut cur) = get_patient(conn, id)? else {
        return Ok(None);
    };
    if let Some(obj) = patch.as_object() {
        for (k, v) in obj {
            cur[k] = v.clone();
        }
    }
    let now = now_iso();
    cur["updated_at"] = json!(now);
    cur["_pending_sync"] = json!(true);
    conn.execute(
        "UPDATE patients SET phone = ?2, name = ?3, notes = ?4, updated_at = ?5, pending = 1, payload = ?6 WHERE id = ?1",
        params![id, s(&cur, "phone"), s(&cur, "name"), s(&cur, "notes"), now, cur.to_string()],
    )?;
    Ok(Some(cur))
}

// --- conversations & messages ----------------------------------------------

pub fn upsert_conversation(conn: &Connection, c: &Value) -> SqlResult<()> {
    conn.execute(
        "INSERT INTO conversations(id, clinic_id, patient_phone, patient_name, channel, status, state,
         bot_paused, unread_count, last_message_at, last_preview, assignee_user_id, created_at, updated_at, pending, payload)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, 0, ?15)
         ON CONFLICT(id) DO UPDATE SET clinic_id = excluded.clinic_id, patient_phone = excluded.patient_phone,
         patient_name = excluded.patient_name, channel = excluded.channel, status = excluded.status,
         state = excluded.state, bot_paused = excluded.bot_paused, unread_count = excluded.unread_count,
         last_message_at = excluded.last_message_at, last_preview = excluded.last_preview,
         assignee_user_id = excluded.assignee_user_id, created_at = excluded.created_at,
         updated_at = excluded.updated_at, pending = 0, payload = excluded.payload",
        params![
            s(c, "id").unwrap_or_default(),
            s(c, "clinic_id"),
            s(c, "patient_phone"),
            s(c, "patient_name"),
            s(c, "channel"),
            s(c, "status"),
            s(c, "state"),
            if boolean(c, "bot_paused") { 1 } else { 0 },
            inum(c, "unread_count").unwrap_or(0),
            s(c, "last_message_at"),
            s(c, "last_preview"),
            s(c, "assignee_user_id"),
            s(c, "created_at"),
            s(c, "updated_at"),
            c.to_string(),
        ],
    )?;
    Ok(())
}

pub fn get_conversation(conn: &Connection, id: &str) -> SqlResult<Option<Value>> {
    let mut stmt = conn.prepare("SELECT payload, pending FROM conversations WHERE id = ?1")?;
    let mut rows = stmt.query(params![id])?;
    if let Some(row) = rows.next()? {
        let mut v: Value = row_payload(row, 0)?;
        let pending: i64 = row.get(1)?;
        if pending == 1 {
            v["_pending_sync"] = json!(true);
        }
        Ok(Some(v))
    } else {
        Ok(None)
    }
}

pub fn conversation_pending(conn: &Connection, id: &str) -> bool {
    conn.query_row(
        "SELECT pending FROM conversations WHERE id = ?1",
        params![id],
        |r| r.get::<_, i64>(0),
    )
    .map(|v| v == 1)
    .unwrap_or(false)
}

pub fn conversation_updated_at(conn: &Connection, id: &str) -> Option<String> {
    conn.query_row(
        "SELECT updated_at FROM conversations WHERE id = ?1",
        params![id],
        |r| r.get::<_, Option<String>>(0),
    )
    .ok()
    .flatten()
}

pub fn list_conversations(conn: &Connection, clinic_id: &str) -> SqlResult<Vec<Value>> {
    let mut stmt = conn.prepare(
        "SELECT payload, pending FROM conversations WHERE clinic_id = ?1
         ORDER BY last_message_at DESC, created_at DESC LIMIT 100",
    )?;
    let rows = stmt.query_map(params![clinic_id], |r| {
        let mut v: Value = row_payload(r, 0)?;
        let pending: i64 = r.get(1)?;
        if pending == 1 {
            v["_pending_sync"] = json!(true);
        }
        Ok(v)
    })?;
    rows.collect()
}

pub fn upsert_message(conn: &Connection, m: &Value) -> SqlResult<()> {
    conn.execute(
        "INSERT INTO messages(id, conversation_id, direction, sender, body, channel, status,
         content_type, media_url, wa_message_id, created_at, pending, payload)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, 0, ?12)
         ON CONFLICT(id) DO UPDATE SET conversation_id = excluded.conversation_id,
         direction = excluded.direction, sender = excluded.sender, body = excluded.body,
         channel = excluded.channel, status = excluded.status, content_type = excluded.content_type,
         media_url = excluded.media_url, wa_message_id = excluded.wa_message_id,
         created_at = excluded.created_at, pending = 0, payload = excluded.payload",
        params![
            s(m, "id").unwrap_or_default(),
            s(m, "conversation_id"),
            s(m, "direction"),
            s(m, "sender"),
            s(m, "body"),
            s(m, "channel"),
            s(m, "status"),
            s(m, "content_type"),
            s(m, "media_url"),
            s(m, "wa_message_id"),
            s(m, "created_at"),
            m.to_string(),
        ],
    )?;
    Ok(())
}

pub fn get_messages(conn: &Connection, conversation_id: &str) -> SqlResult<Vec<Value>> {
    let mut stmt = conn.prepare(
        "SELECT payload, pending FROM messages WHERE conversation_id = ?1 ORDER BY created_at ASC LIMIT 200",
    )?;
    let rows = stmt.query_map(params![conversation_id], |r| {
        let mut v: Value = row_payload(r, 0)?;
        let pending: i64 = r.get(1)?;
        if pending == 1 {
            v["_pending_sync"] = json!(true);
        }
        Ok(v)
    })?;
    rows.collect()
}

pub fn insert_local_message(
    conn: &Connection,
    conversation_id: &str,
    body: &str,
) -> SqlResult<Value> {
    let id = new_id();
    let now = now_iso();
    let mut m = json!({
        "id": id,
        "conversation_id": conversation_id,
        "direction": "out",
        "sender": "staff",
        "body": body,
        "status": "pending",
        "created_at": now,
        "_pending_sync": true,
    });
    conn.execute(
        "INSERT INTO messages(id, conversation_id, direction, sender, body, channel, status,
         content_type, media_url, wa_message_id, created_at, pending, payload)
         VALUES (?1, ?2, 'out', 'staff', ?3, NULL, 'pending', NULL, NULL, NULL, ?4, 1, ?5)",
        params![id, conversation_id, body, now, m.to_string()],
    )?;
    // The thread preview follows the newest message.
    conn.execute(
        "UPDATE conversations SET last_preview = ?2, last_message_at = ?3, updated_at = ?3 WHERE id = ?1",
        params![conversation_id, body, now],
    )?;
    // Keep the conversation payload in step too.
    if let Some(mut c) = get_conversation(conn, conversation_id)? {
        c["last_preview"] = json!(body);
        c["last_message_at"] = json!(now);
        c["updated_at"] = json!(now);
        conn.execute(
            "UPDATE conversations SET payload = ?2 WHERE id = ?1",
            params![conversation_id, c.to_string()],
        )?;
    }
    m["conversation_id"] = json!(conversation_id);
    Ok(m)
}

pub fn delete_message(conn: &Connection, id: &str) -> SqlResult<()> {
    conn.execute("DELETE FROM messages WHERE id = ?1", params![id])?;
    Ok(())
}

// --- outbox -----------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OutboxRow {
    pub id: i64,
    pub idempotency_key: String,
    pub kind: String,
    pub resource_id: Option<String>,
    pub method: String,
    pub path: String,
    pub payload: Value,
    pub created_at: String,
    pub attempts: i64,
    pub last_error: Option<String>,
    pub status: String,
}

pub fn outbox_enqueue(
    conn: &Connection,
    kind: &str,
    resource_id: Option<&str>,
    method: &str,
    path: &str,
    payload: &Value,
) -> SqlResult<String> {
    let key = new_id();
    let now = now_iso();
    conn.execute(
        "INSERT INTO outbox(idempotency_key, kind, resource_id, method, path, payload, created_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
        params![
            key,
            kind,
            resource_id,
            method,
            path,
            payload.to_string(),
            now
        ],
    )?;
    Ok(key)
}

pub fn outbox_pending(conn: &Connection) -> SqlResult<Vec<OutboxRow>> {
    let mut stmt = conn.prepare(
        "SELECT id, idempotency_key, kind, resource_id, method, path, payload, created_at, attempts, last_error, status
         FROM outbox WHERE status = 'pending' ORDER BY id ASC",
    )?;
    let rows = stmt.query_map([], |r| {
        let payload_text: String = r.get(6)?;
        Ok(OutboxRow {
            id: r.get(0)?,
            idempotency_key: r.get(1)?,
            kind: r.get(2)?,
            resource_id: r.get(3)?,
            method: r.get(4)?,
            path: r.get(5)?,
            payload: serde_json::from_str(&payload_text).unwrap_or(Value::Null),
            created_at: r.get(7)?,
            attempts: r.get(8)?,
            last_error: r.get(9)?,
            status: r.get(10)?,
        })
    })?;
    rows.collect()
}

pub fn outbox_mark_done(conn: &Connection, id: i64) -> SqlResult<()> {
    conn.execute(
        "UPDATE outbox SET status = 'done' WHERE id = ?1",
        params![id],
    )?;
    Ok(())
}

pub fn outbox_mark_failed(conn: &Connection, id: i64, err: &str) -> SqlResult<()> {
    conn.execute(
        "UPDATE outbox SET status = 'failed', last_error = ?2, attempts = attempts + 1 WHERE id = ?1",
        params![id, err],
    )?;
    Ok(())
}

pub fn outbox_bump_attempt(conn: &Connection, id: i64, err: &str) -> SqlResult<()> {
    conn.execute(
        "UPDATE outbox SET attempts = attempts + 1, last_error = ?2 WHERE id = ?1",
        params![id, err],
    )?;
    Ok(())
}

/// A local id (client UUID) was replaced by the server's id: rewrite every
/// still-pending outbox row that references the old id, so the ordered
/// replay does not 404 on a row the server already owns under a new id.
pub fn outbox_remap_resource(conn: &Connection, old_id: &str, new_id: &str) -> SqlResult<()> {
    let rows = outbox_pending(conn)?;
    for row in rows {
        if row.resource_id.as_deref() == Some(old_id) || row.path.contains(old_id) {
            let new_path = row.path.replace(old_id, new_id);
            let mut payload = row.payload.clone();
            if payload.get("id").and_then(|v| v.as_str()) == Some(old_id) {
                payload["id"] = json!(new_id);
            }
            conn.execute(
                "UPDATE outbox SET resource_id = ?2, path = ?3, payload = ?4 WHERE id = ?1",
                params![row.id, new_id, new_path, payload.to_string()],
            )?;
        }
    }
    Ok(())
}

/// Drop (supersede) pending outbox rows for a resource the server has
/// overwritten — the local change lost, the user is told via `conflicts`.
pub fn outbox_supersede_resource(
    conn: &Connection,
    resource_id: &str,
    reason: &str,
) -> SqlResult<()> {
    conn.execute(
        "UPDATE outbox SET status = 'failed', last_error = ?2 WHERE resource_id = ?1 AND status = 'pending'",
        params![resource_id, reason],
    )?;
    Ok(())
}

// --- conflicts --------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Conflict {
    pub id: i64,
    pub resource: String,
    pub resource_id: Option<String>,
    pub summary: String,
    pub created_at: String,
}

pub fn record_conflict(
    conn: &Connection,
    resource: &str,
    resource_id: Option<&str>,
    summary: &str,
    server_payload: Option<&Value>,
    local_payload: Option<&Value>,
) -> SqlResult<()> {
    conn.execute(
        "INSERT INTO conflicts(resource, resource_id, summary, server_payload, local_payload, created_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
        params![
            resource,
            resource_id,
            summary,
            server_payload.map(|v| v.to_string()),
            local_payload.map(|v| v.to_string()),
            now_iso(),
        ],
    )?;
    Ok(())
}

pub fn list_conflicts(conn: &Connection, unacknowledged_only: bool) -> SqlResult<Vec<Conflict>> {
    let sql = if unacknowledged_only {
        "SELECT id, resource, resource_id, summary, created_at FROM conflicts WHERE acknowledged = 0 ORDER BY created_at DESC"
    } else {
        "SELECT id, resource, resource_id, summary, created_at FROM conflicts ORDER BY created_at DESC LIMIT 50"
    };
    let mut stmt = conn.prepare(sql)?;
    let rows = stmt.query_map([], |r| {
        Ok(Conflict {
            id: r.get(0)?,
            resource: r.get(1)?,
            resource_id: r.get(2)?,
            summary: r.get(3)?,
            created_at: r.get(4)?,
        })
    })?;
    rows.collect()
}

pub fn ack_conflict(conn: &Connection, id: i64) -> SqlResult<()> {
    conn.execute(
        "UPDATE conflicts SET acknowledged = 1 WHERE id = ?1",
        params![id],
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn outbox_keeps_insertion_order() {
        let conn = open_memory().unwrap();
        for i in 0..3 {
            outbox_enqueue(
                &conn,
                "create_appointment",
                Some(&format!("local-{i}")),
                "POST",
                "/api/appointments",
                &json!({ "n": i }),
            )
            .unwrap();
        }
        let rows = outbox_pending(&conn).unwrap();
        assert_eq!(rows.len(), 3);
        assert_eq!(rows[0].payload["n"], 0);
        assert_eq!(rows[1].payload["n"], 1);
        assert_eq!(rows[2].payload["n"], 2);
        // Distinct idempotency keys, so a replay can never double-create.
        assert_ne!(rows[0].idempotency_key, rows[1].idempotency_key);
        outbox_mark_done(&conn, rows[0].id).unwrap();
        assert_eq!(pending_count(&conn), 2);
    }

    #[test]
    fn appointment_crud_round_trip() {
        let conn = open_memory().unwrap();
        let created = insert_local_appointment(
            &conn,
            "clinic-1",
            &json!({ "patient_phone": "+966500000001", "patient_name": "سارة", "starts_at": "2026-12-06T10:00:00+03:00" }),
        )
        .unwrap();
        assert_eq!(created["_pending_sync"], true);
        let day = appointments_for_date(&conn, "clinic-1", "2026-12-06").unwrap();
        assert_eq!(day["appointments"].as_array().unwrap().len(), 1);
        let edited = apply_local_appointment_patch(
            &conn,
            created["id"].as_str().unwrap(),
            &json!({ "status": "cancelled" }),
        )
        .unwrap()
        .unwrap();
        assert_eq!(edited["status"], "cancelled");
        // Server upsert clears the pending flag.
        let mut server = edited.clone();
        server["_pending_sync"] = Value::Null;
        upsert_appointment(&conn, &server).unwrap();
        assert!(!appointment_pending(&conn, created["id"].as_str().unwrap()));
    }

    #[test]
    fn local_message_updates_thread_preview() {
        let conn = open_memory().unwrap();
        upsert_conversation(
            &conn,
            &json!({ "id": "conv-1", "clinic_id": "clinic-1", "patient_phone": "+966500000001",
                     "status": "open", "created_at": "2026-12-05T10:00:00Z" }),
        )
        .unwrap();
        let m = insert_local_message(&conn, "conv-1", "أهلًا بك").unwrap();
        assert_eq!(m["sender"], "staff");
        let conv = get_conversation(&conn, "conv-1").unwrap().unwrap();
        assert_eq!(conv["last_preview"], "أهلًا بك");
        assert_eq!(get_messages(&conn, "conv-1").unwrap().len(), 1);
    }
}
