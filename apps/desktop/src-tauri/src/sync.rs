//! Sync engine: push the outbox in order, then pull server changes.
//!
//! One place, one order: **push first, then pull**. Pushing first means a
//! local change that the server accepts never looks like a conflict when
//! the pull runs. Pulling applies the conflict rule: **if the server
//! changed a row we also changed offline, the server version wins** — the
//! local change is dropped and a `conflicts` row is recorded so the user
//! is told in the UI (never silently overwritten).
//!
//! Watermark: `last_sync_at` / per-resource `wm:<resource>` in `meta`,
//! storing the newest `updated_at` seen. The pull first tries the delta
//! endpoint `GET /api/sync/delta?since=`; when the server answers 404/405
//! (the endpoint does not exist yet — see README "missing server
//! endpoints") it falls back to full-list pulls of the existing endpoints
//! and upserts only rows newer than the local copy. Full-list pulls cannot
//! see server-side deletions; that gap is listed in the README.
//!
//! The engine is transport-agnostic (`Transport` trait) so tests run it
//! against a fake in-memory server — see `tests/sync_engine.rs`.

use reqwest::blocking::Client;
use rusqlite::Connection;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::store::*;

// --- transport --------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct HttpResponse {
    pub status: u16,
    pub body: Value,
}

#[derive(Debug, Clone)]
pub enum SyncError {
    /// No route to the server at all (DNS, connect, timeout).
    Network(String),
    /// The server answered with an error status.
    Http(u16, String),
}

impl std::fmt::Display for SyncError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            SyncError::Network(e) => write!(f, "network: {e}"),
            SyncError::Http(s, e) => write!(f, "http {s}: {e}"),
        }
    }
}

pub trait Transport {
    fn request(
        &self,
        method: &str,
        path: &str,
        body: Option<&Value>,
    ) -> Result<HttpResponse, SyncError>;
}

/// The real transport: blocking reqwest against the Railway backend.
/// The Bearer <redacted> is passed in per call and never written to disk.
pub struct RealTransport {
    base_url: String,
    token: String,
    client: Client,
}

impl RealTransport {
    pub fn new(base_url: &str, token: &str) -> Self {
        let client = Client::builder()
            .timeout(std::time::Duration::from_secs(30))
            .build()
            .expect("reqwest client builds");
        Self {
            base_url: base_url.trim_end_matches('/').to_string(),
            token: token.to_string(),
            client,
        }
    }
}

impl Transport for RealTransport {
    fn request(
        &self,
        method: &str,
        path: &str,
        body: Option<&Value>,
    ) -> Result<HttpResponse, SyncError> {
        let url = format!("{}{}", self.base_url, path);
        let mut req = self.client.request(
            method
                .parse()
                .map_err(|e| SyncError::Network(format!("bad method: {e}")))?,
            &url,
        );
        if !self.token.is_empty() {
            req = req.bearer_auth(&self.token);
        }
        if let Some(b) = body {
            req = req.json(b);
        }
        let resp = req.send().map_err(|e| {
            if e.is_connect() || e.is_timeout() || e.is_request() {
                SyncError::Network(e.to_string())
            } else {
                SyncError::Network(e.to_string())
            }
        })?;
        let status = resp.status().as_u16();
        let body: Value = resp.json().unwrap_or(Value::Null);
        Ok(HttpResponse { status, body })
    }
}

// --- report -----------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SyncReport {
    pub online: bool,
    pub pushed: usize,
    pub pulled: usize,
    pub failed: usize,
    pub conflicts: usize,
    pub pending_count: i64,
    pub last_sync_at: Option<String>,
    pub error: Option<String>,
}

// --- helpers ----------------------------------------------------------------

fn is_newer(server_updated: Option<&str>, local_updated: Option<&str>) -> bool {
    match (server_updated, local_updated) {
        (Some(s), Some(l)) => s > l,
        (Some(_), None) => true,
        _ => false,
    }
}

/// Does a GET that must succeed for the pull to count? A network failure
/// aborts the pull (we are offline); an HTTP error on a secondary list
/// (reports) is skipped, not fatal.
fn transport_get(t: &dyn Transport, path: &str) -> Result<Value, SyncError> {
    let r = t.request("GET", path, None)?;
    if (200..300).contains(&r.status) {
        Ok(r.body)
    } else {
        Err(SyncError::Http(r.status, r.body.to_string()))
    }
}

// --- entry point ------------------------------------------------------------

/// Full sync: resolve the clinic from the session, push the outbox in
/// order, then pull. Never throws on "offline" — that is a normal report
/// (`online: false`), not an error. Auth/permission failures *are* errors.
pub fn sync_now(conn: &Connection, transport: &dyn Transport) -> Result<SyncReport, String> {
    let mut report = SyncReport {
        online: true,
        pushed: 0,
        pulled: 0,
        failed: 0,
        conflicts: 0,
        pending_count: pending_count(conn),
        last_sync_at: last_sync_at(conn),
        error: None,
    };

    // 1. Who are we, and are we online at all?
    let session = match transport.request("GET", "/api/session", None) {
        Ok(r) if (200..300).contains(&r.status) => r.body,
        Ok(r) => {
            report.online = false;
            report.error = Some(format!("session failed: HTTP {}", r.status));
            meta_set(conn, "last_online", "false").ok();
            report.pending_count = pending_count(conn);
            return Ok(report);
        }
        Err(SyncError::Network(_)) => {
            report.online = false;
            meta_set(conn, "last_online", "false").ok();
            report.pending_count = pending_count(conn);
            return Ok(report);
        }
        Err(SyncError::Http(s, e)) => {
            return Err(format!("session failed: HTTP {s}: {e}"));
        }
    };
    meta_set(conn, "last_online", "true").ok();

    let clinic = session
        .get("clinics")
        .and_then(|c| c.as_array())
        .and_then(|c| c.first())
        .cloned();
    let Some(clinic) = clinic else {
        return Err("no clinic on this account — nothing to sync".to_string());
    };
    let clinic_id = s(&clinic, "id").unwrap_or_default();
    meta_set(conn, "clinic_id", &clinic_id).ok();
    meta_set(conn, "cached_session", &session.to_string()).ok();
    if let Err(e) = upsert_clinic(conn, &clinic) {
        return Err(format!("local store error: {e}"));
    }

    // 2. Push first, in outbox order.
    let (pushed, failed, conflicts_push, offline) = push_outbox(conn, transport);
    report.pushed = pushed;
    report.failed = failed;
    report.conflicts += conflicts_push;
    if offline {
        report.online = false;
        report.pending_count = pending_count(conn);
        return Ok(report);
    }

    // 3. Then pull server changes since the watermark.
    match pull(conn, transport, &clinic_id) {
        Ok((pulled, conflicts_pull)) => {
            report.pulled = pulled;
            report.conflicts += conflicts_pull;
            let now = now_iso();
            meta_set(conn, "last_sync_at", &now).ok();
            report.last_sync_at = Some(now);
        }
        Err(SyncError::Network(_)) => {
            report.online = false;
        }
        Err(SyncError::Http(s, e)) => {
            report.error = Some(format!("pull failed: HTTP {s}: {e}"));
        }
    }
    report.pending_count = pending_count(conn);
    Ok(report)
}

// --- push -------------------------------------------------------------------

/// Push pending outbox rows oldest-first. Returns
/// (pushed, failed, conflicts_created, went_offline).
/// Stops at the first network error — the remaining rows stay pending,
/// in order, for the next run.
fn push_outbox(conn: &Connection, t: &dyn Transport) -> (usize, usize, usize, bool) {
    let Ok(rows) = outbox_pending(conn) else {
        return (0, 0, 0, false);
    };
    let mut pushed = 0;
    let mut failed = 0;
    let mut conflicts = 0;
    for row in rows {
        let mut body = row.payload.clone();
        // Every mutating push carries its key so a retried request is a
        // no-op server-side (the contract honours `idempotency_key` on
        // create + reschedule; plain PATCHes are idempotent by nature).
        if body.get("idempotency_key").is_none() {
            body["idempotency_key"] = json!(row.idempotency_key);
        }
        let resp = match t.request(&row.method, &row.path, Some(&body)) {
            Ok(r) => r,
            Err(SyncError::Network(e)) => {
                outbox_bump_attempt(conn, row.id, &format!("network: {e}")).ok();
                return (pushed, failed, conflicts, true);
            }
            Err(SyncError::Http(s, e)) => {
                outbox_mark_failed(conn, row.id, &format!("HTTP {s}: {e}")).ok();
                failed += 1;
                continue;
            }
        };
        match resp.status {
            200..=299 => {
                // Adopt the server row. A create comes back with the
                // SERVER's id, so the local client-UUID row is replaced
                // and later outbox rows are remapped to the server id.
                let server_row = resp
                    .body
                    .get("message")
                    .or_else(|| resp.body.get("appointment"))
                    .or_else(|| resp.body.get("patient"))
                    .unwrap_or(&resp.body)
                    .clone();
                let server_id = s(&server_row, "id");
                if row.kind == "create_appointment" || row.kind == "create_patient" {
                    if let (Some(old), Some(new)) = (row.resource_id.clone(), server_id.clone()) {
                        if old != new {
                            if row.kind == "create_appointment" {
                                delete_appointment(conn, &old).ok();
                            }
                            outbox_remap_resource(conn, &old, &new).ok();
                        }
                    }
                }
                if row.kind == "staff_reply" {
                    // The local temp message (client UUID) is replaced by
                    // the server's message row.
                    if let Some(old) = row.resource_id.clone() {
                        delete_message(conn, &old).ok();
                    }
                    if let Some(conv) = s(&server_row, "conversation_id") {
                        let _ = get_messages(conn, &conv);
                    }
                }
                adopt_server_row(conn, &row.kind, &server_row);
                outbox_mark_done(conn, row.id).ok();
                pushed += 1;
            }
            409 => {
                // Slot taken / duplicate: the server state stands.
                // Record a conflict so the user is told, and stop
                // retrying this row.
                let summary = match row.kind.as_str() {
                    "create_appointment" | "reschedule_appointment" => {
                        "تعذّرت المزامنة: الموعد المطلوب محجوز أو خارج أوقات العمل على الخادم. بقيت نسخة الخادم كما هي."
                    }
                    _ => "تعذّرت المزامنة: تعارض مع بيانات الخادم. بقيت نسخة الخادم كما هي.",
                };
                record_conflict(
                    conn,
                    &row.kind,
                    row.resource_id.as_deref(),
                    summary,
                    Some(&resp.body),
                    None,
                )
                .ok();
                outbox_mark_failed(conn, row.id, "conflict (409): server version kept").ok();
                failed += 1;
                conflicts += 1;
            }
            s => {
                // 422 validation, 403, 404 (e.g. an endpoint that does
                // not exist): a retry will not help — park it as failed
                // with the reason.
                let detail = resp
                    .body
                    .get("detail")
                    .and_then(|d| d.as_str())
                    .unwrap_or("request refused");
                outbox_mark_failed(conn, row.id, &format!("HTTP {s}: {detail}")).ok();
                failed += 1;
            }
        }
    }
    (pushed, failed, conflicts, false)
}

fn adopt_server_row(conn: &Connection, kind: &str, row: &Value) {
    // A push that answers without a row id (e.g. a bare `{ok: true}` or
    // an echo of the request body) has nothing to adopt — never write a
    // row with an empty id into the store.
    if s(row, "id").map(|id| id.is_empty()).unwrap_or(true) {
        return;
    }
    match kind {
        "create_appointment" | "update_appointment" | "reschedule_appointment" => {
            let _ = upsert_appointment(conn, row);
        }
        "create_patient" | "update_patient" => {
            let _ = upsert_patient(conn, row);
        }
        "staff_reply" => {
            let _ = upsert_message(conn, row);
        }
        "set_bot_paused" | "update_clinic" | "update_agent_config" => {
            // Nothing to adopt locally beyond what the pull refreshes;
            // the local flag was already applied when queued.
        }
        _ => {}
    }
}

// --- pull -------------------------------------------------------------------

/// Returns (rows_pulled, conflicts_created).
fn pull(
    conn: &Connection,
    t: &dyn Transport,
    clinic_id: &str,
) -> Result<(usize, usize), SyncError> {
    let since = last_sync_at(conn).unwrap_or_else(|| "1970-01-01T00:00:00Z".to_string());

    // Preferred: one delta call — changed rows + deleted ids since `since`.
    match t.request("GET", &format!("/api/sync/delta?since={since}"), None) {
        Ok(r) if r.status == 200 => {
            return apply_delta(conn, &r.body);
        }
        Ok(_) => { /* 404/405: no delta endpoint yet — fall through to full pull */ }
        Err(SyncError::Network(e)) => return Err(SyncError::Network(e)),
        Err(SyncError::Http(_, _)) => { /* fall through */ }
    }

    // Fallback: full-list pulls of the endpoints that exist today.
    let mut pulled = 0;
    let mut conflicts = 0;

    // Clinic carries services + doctors. A pending local clinic edit
    // (outbox) is not overwritten by the pull — same rule as the other
    // resources: the push already ran, so a still-pending edit means the
    // push failed, and the local change must survive until it succeeds.
    let clinic = transport_get(t, &format!("/api/clinics/{clinic_id}"))?;
    let pending_clinic_edit = outbox_pending(conn)
        .map(|rows| rows.iter().any(|r| r.kind == "update_clinic"))
        .unwrap_or(false);
    if !pending_clinic_edit {
        upsert_clinic(conn, &clinic).map_err(|e| SyncError::Http(500, e.to_string()))?;
    }
    pulled += 1;

    // Appointments: a window around today (past month + next 3 months).
    let today = chrono::Utc::now().date_naive();
    let from = today - chrono::Duration::days(30);
    let to = today + chrono::Duration::days(90);
    let appts = transport_get(
        t,
        &format!("/api/appointments?clinic_id={clinic_id}&from_date={from}&to_date={to}&limit=500"),
    )?;
    if let Some(list) = appts.get("appointments").and_then(|v| v.as_array()) {
        for a in list {
            let (n, c) = apply_server_appointment(conn, a);
            pulled += n;
            conflicts += c;
        }
    }

    // Conversations, newest first; refresh messages for threads that
    // changed since the watermark (plus the 10 most recent on first sync).
    let convs = transport_get(
        t,
        &format!("/api/conversations?clinic_id={clinic_id}&limit=100"),
    )?;
    if let Some(list) = convs.get("conversations").and_then(|v| v.as_array()) {
        for (i, c) in list.iter().enumerate() {
            let (n, cf) = apply_server_conversation(conn, c);
            pulled += n;
            conflicts += cf;
            let changed = is_newer(s(c, "updated_at").as_deref(), Some(since.as_str()))
                || i < 10 && last_sync_at(conn).is_none();
            if changed {
                if let Some(cid) = s(c, "id") {
                    if let Ok(msgs) =
                        transport_get(t, &format!("/api/conversations/{cid}/messages?limit=100"))
                    {
                        if let Some(mlist) = msgs.get("messages").and_then(|v| v.as_array()) {
                            for m in mlist {
                                upsert_message(conn, m).ok();
                                pulled += 1;
                            }
                        }
                    }
                }
            }
        }
    }

    // Patients.
    let patients = transport_get(t, &format!("/api/patients?clinic_id={clinic_id}&limit=100"))?;
    if let Some(list) = patients.get("patients").and_then(|v| v.as_array()) {
        for p in list {
            let (n, c) = apply_server_patient(conn, p);
            pulled += n;
            conflicts += c;
        }
    }

    // Agent config + reports are cached blobs (best effort — a failure
    // here must not fail the whole pull). A pending local agent-config
    // edit is kept, like the clinic edit above.
    let pending_cfg_edit = outbox_pending(conn)
        .map(|rows| rows.iter().any(|r| r.kind == "update_agent_config"))
        .unwrap_or(false);
    if !pending_cfg_edit {
        if let Ok(cfg) = transport_get(t, &format!("/api/agent/config?clinic_id={clinic_id}")) {
            meta_set(conn, "cached_agent_config", &cfg.to_string()).ok();
            pulled += 1;
        }
    }
    if let Ok(rep) = transport_get(t, &format!("/api/reports?clinic_id={clinic_id}")) {
        meta_set(conn, "cached_reports", &rep.to_string()).ok();
        pulled += 1;
    }

    // Watermarks: the pull ran clean, so "now" is the new floor.
    let now = now_iso();
    for resource in ["appointments", "conversations", "patients", "clinic"] {
        meta_set(conn, &format!("wm:{resource}"), &now).ok();
    }
    Ok((pulled, conflicts))
}

/// Apply one delta payload: `{changes: {appointments: [...], ...},
/// deleted: {appointments: [ids], ...}}`.
fn apply_delta(conn: &Connection, body: &Value) -> Result<(usize, usize), SyncError> {
    let mut pulled = 0;
    let mut conflicts = 0;
    if let Some(changes) = body.get("changes").and_then(|v| v.as_object()) {
        for (resource, rows) in changes {
            let Some(list) = rows.as_array() else {
                continue;
            };
            for row in list {
                let (n, c) = match resource.as_str() {
                    "appointments" => apply_server_appointment(conn, row),
                    "patients" => apply_server_patient(conn, row),
                    "conversations" => apply_server_conversation(conn, row),
                    "messages" => {
                        upsert_message(conn, row).ok();
                        (1, 0)
                    }
                    "clinics" => {
                        upsert_clinic(conn, row).ok();
                        (1, 0)
                    }
                    _ => (0, 0),
                };
                pulled += n;
                conflicts += c;
            }
        }
    }
    if let Some(deleted) = body.get("deleted").and_then(|v| v.as_object()) {
        for (resource, ids) in deleted {
            let Some(list) = ids.as_array() else { continue };
            for id in list {
                let Some(id) = id.as_str() else { continue };
                match resource.as_str() {
                    "appointments" => {
                        if !appointment_pending(conn, id) {
                            delete_appointment(conn, id).ok();
                            pulled += 1;
                        }
                    }
                    "messages" => {
                        delete_message(conn, id).ok();
                        pulled += 1;
                    }
                    _ => {}
                }
            }
        }
    }
    Ok((pulled, conflicts))
}

/// Server row for an appointment: apply it unless we hold an unsynced
/// local change — then the server only wins when it is newer, and the
/// loss is recorded as a conflict the user can see.
fn apply_server_appointment(conn: &Connection, a: &Value) -> (usize, usize) {
    let Some(id) = s(a, "id") else { return (0, 0) };
    if appointment_pending(conn, &id) {
        let server_newer = is_newer(
            s(a, "updated_at").as_deref(),
            appointment_updated_at(conn, &id).as_deref(),
        );
        if !server_newer {
            return (0, 0); // keep the local change; the push already ran.
        }
        let local = get_appointment(conn, &id).ok().flatten();
        upsert_appointment(conn, a).ok();
        outbox_supersede_resource(
            conn,
            &id,
            "server changed this appointment while offline; server version kept",
        )
        .ok();
        record_conflict(
            conn,
            "appointment",
            Some(&id),
            "تغيّر هذا الموعد على الخادم أثناء عدم الاتصال، فاعتُمدت نسخة الخادم بدل التعديل المحلي.",
            Some(a),
            local.as_ref(),
        )
        .ok();
        return (1, 1);
    }
    upsert_appointment(conn, a).ok();
    (1, 0)
}

fn apply_server_patient(conn: &Connection, p: &Value) -> (usize, usize) {
    let Some(id) = s(p, "id") else { return (0, 0) };
    if patient_pending(conn, &id) {
        let server_newer = is_newer(
            s(p, "updated_at").as_deref(),
            patient_updated_at(conn, &id).as_deref(),
        );
        if !server_newer {
            return (0, 0);
        }
        let local = get_patient(conn, &id).ok().flatten();
        upsert_patient(conn, p).ok();
        outbox_supersede_resource(
            conn,
            &id,
            "server changed this patient while offline; server version kept",
        )
        .ok();
        record_conflict(
            conn,
            "patient",
            Some(&id),
            "تغيّرت بيانات هذا المريض على الخادم أثناء عدم الاتصال، فاعتُمدت نسخة الخادم بدل التعديل المحلي.",
            Some(p),
            local.as_ref(),
        )
        .ok();
        return (1, 1);
    }
    upsert_patient(conn, p).ok();
    (1, 0)
}

fn apply_server_conversation(conn: &Connection, c: &Value) -> (usize, usize) {
    let Some(id) = s(c, "id") else { return (0, 0) };
    if conversation_pending(conn, &id) {
        let server_newer = is_newer(
            s(c, "updated_at").as_deref(),
            conversation_updated_at(conn, &id).as_deref(),
        );
        if !server_newer {
            return (0, 0);
        }
        let local = get_conversation(conn, &id).ok().flatten();
        upsert_conversation(conn, c).ok();
        outbox_supersede_resource(
            conn,
            &id,
            "server changed this conversation while offline; server version kept",
        )
        .ok();
        record_conflict(
            conn,
            "conversation",
            Some(&id),
            "تغيّرت هذه المحادثة على الخادم أثناء عدم الاتصال، فاعتُمدت نسخة الخادم بدل التعديل المحلي.",
            Some(c),
            local.as_ref(),
        )
        .ok();
        return (1, 1);
    }
    upsert_conversation(conn, c).ok();
    (1, 0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    /// Fake server: scripted GETs + a log of every mutating call.
    pub struct FakeServer {
        pub calls: RefCell<Vec<(String, String, Value)>>,
        pub appointments: RefCell<Vec<Value>>,
        pub session: Value,
    }

    impl FakeServer {
        pub fn new(session: Value) -> Self {
            Self {
                calls: RefCell::new(Vec::new()),
                appointments: RefCell::new(Vec::new()),
                session,
            }
        }
    }

    impl Transport for FakeServer {
        fn request(
            &self,
            method: &str,
            path: &str,
            body: Option<&Value>,
        ) -> Result<HttpResponse, SyncError> {
            if method == "GET" {
                if path == "/api/session" {
                    return Ok(HttpResponse {
                        status: 200,
                        body: self.session.clone(),
                    });
                }
                if path.starts_with("/api/sync/delta") {
                    return Ok(HttpResponse {
                        status: 404,
                        body: json!({ "detail": "not found" }),
                    });
                }
                if path.starts_with("/api/clinics/") {
                    return Ok(HttpResponse {
                        status: 200,
                        body: json!({ "id": "clinic-1", "name": "عيادة النور", "services": [], "doctors": [] }),
                    });
                }
                if path.starts_with("/api/appointments") {
                    return Ok(HttpResponse {
                        status: 200,
                        body: json!({ "appointments": self.appointments.borrow().clone() }),
                    });
                }
                if path.starts_with("/api/conversations") {
                    return Ok(HttpResponse {
                        status: 200,
                        body: json!({ "conversations": [] }),
                    });
                }
                if path.starts_with("/api/patients") {
                    return Ok(HttpResponse {
                        status: 200,
                        body: json!({ "patients": [] }),
                    });
                }
                if path.starts_with("/api/agent/config") {
                    return Ok(HttpResponse {
                        status: 200,
                        body: json!({ "clinic_id": "clinic-1" }),
                    });
                }
                if path.starts_with("/api/reports") {
                    return Ok(HttpResponse {
                        status: 200,
                        body: json!({ "totals": {} }),
                    });
                }
                return Ok(HttpResponse {
                    status: 404,
                    body: json!({ "detail": "not found" }),
                });
            }
            // Mutating call: log it, then answer like the real API.
            let b = body.cloned().unwrap_or(Value::Null);
            self.calls
                .borrow_mut()
                .push((method.to_string(), path.to_string(), b.clone()));
            if method == "POST" && path == "/api/appointments" {
                // Idempotent replay: same key -> same server row, 200.
                let key = b
                    .get("idempotency_key")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                for existing in self.appointments.borrow().iter() {
                    if existing.get("idempotency_key").and_then(|v| v.as_str()) == Some(key) {
                        return Ok(HttpResponse {
                            status: 200,
                            body: existing.clone(),
                        });
                    }
                }
                let mut row = b.clone();
                row["id"] = json!("server-appt-1");
                self.appointments.borrow_mut().push(row.clone());
                return Ok(HttpResponse {
                    status: 201,
                    body: row,
                });
            }
            Ok(HttpResponse {
                status: 200,
                body: b,
            })
        }
    }

    fn session() -> Value {
        json!({ "user": { "id": "u1", "email": "a@b.c" }, "clinics": [{ "id": "clinic-1", "name": "عيادة النور" }] })
    }

    #[test]
    fn push_then_pull_replaces_local_id_with_server_id() {
        let conn = open_memory().unwrap();
        let local = insert_local_appointment(
            &conn,
            "clinic-1",
            &json!({ "patient_phone": "+966500000001", "starts_at": "2026-12-06T10:00:00+03:00" }),
        )
        .unwrap();
        outbox_enqueue(
            &conn,
            "create_appointment",
            Some(local["id"].as_str().unwrap()),
            "POST",
            "/api/appointments",
            &local,
        )
        .unwrap();
        let server = FakeServer::new(session());
        let report = sync_now(&conn, &server).unwrap();
        assert!(report.online);
        assert_eq!(report.pushed, 1);
        assert_eq!(pending_count(&conn), 0);
        // Local client-UUID row is gone; the server row stands.
        assert!(get_appointment(&conn, local["id"].as_str().unwrap())
            .unwrap()
            .is_none());
        assert!(get_appointment(&conn, "server-appt-1").unwrap().is_some());
    }

    #[test]
    fn idempotent_replay_creates_one_server_row() {
        let conn = open_memory().unwrap();
        let local = insert_local_appointment(
            &conn,
            "clinic-1",
            &json!({ "patient_phone": "+966500000001", "starts_at": "2026-12-06T10:00:00+03:00" }),
        )
        .unwrap();
        // Same row enqueued twice (e.g. the app crashed mid-push): the
        // server must still end up with exactly one appointment.
        for _ in 0..2 {
            outbox_enqueue(
                &conn,
                "create_appointment",
                Some(local["id"].as_str().unwrap()),
                "POST",
                "/api/appointments",
                &local,
            )
            .unwrap();
        }
        let server = FakeServer::new(session());
        let report = sync_now(&conn, &server).unwrap();
        assert_eq!(report.pushed, 2);
        assert_eq!(server.appointments.borrow().len(), 1);
        assert_eq!(server.calls.borrow().len(), 2, "both pushes were attempted");
        // ...but both carried the same idempotency key.
        let keys: Vec<_> = server
            .calls
            .borrow()
            .iter()
            .map(|(_, _, b)| b["idempotency_key"].as_str().unwrap().to_string())
            .collect();
        assert_eq!(keys[0], keys[1]);
    }

    #[test]
    fn conflict_server_wins_and_user_is_told() {
        let conn = open_memory().unwrap();
        // Timestamps relative to now: the local patch below stamps
        // updated_at with the wall clock (now_iso), so fixed dates make
        // this a time bomb — once real time passed the server's fixed
        // updated_at (2026-12-06T10:30Z) the local edit looked newer,
        // no conflict was recorded, and desktop-build CI went red.
        let fmt =
            |t: chrono::DateTime<chrono::Utc>| t.to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
        let server_before = fmt(chrono::Utc::now() - chrono::Duration::hours(2));
        let server_after = fmt(chrono::Utc::now() + chrono::Duration::hours(1));
        // Server already has this appointment at 10:00.
        let server_row = json!({
            "id": "appt-1", "clinic_id": "clinic-1", "patient_phone": "+966500000001",
            "starts_at": "2026-12-06T10:00:00+03:00", "status": "confirmed",
            "updated_at": server_before
        });
        upsert_appointment(&conn, &server_row).unwrap();
        // Offline, staff moves it to 11:00 locally (pending).
        apply_local_appointment_patch(
            &conn,
            "appt-1",
            &json!({ "starts_at": "2026-12-06T11:00:00+03:00" }),
        )
        .unwrap();
        // Meanwhile the server moved it to 12:00 (newer updated_at).
        let server = FakeServer::new(session());
        server.appointments.borrow_mut().push(json!({
            "id": "appt-1", "clinic_id": "clinic-1", "patient_phone": "+966500000001",
            "starts_at": "2026-12-06T12:00:00+03:00", "status": "confirmed",
            "updated_at": server_after
        }));
        let report = sync_now(&conn, &server).unwrap();
        assert_eq!(report.conflicts, 1);
        // Server version stands locally.
        let kept = get_appointment(&conn, "appt-1").unwrap().unwrap();
        assert_eq!(kept["starts_at"], "2026-12-06T12:00:00+03:00");
        assert!(!appointment_pending(&conn, "appt-1"));
        // And the user is told: an unacknowledged conflict row exists.
        let conflicts = list_conflicts(&conn, true).unwrap();
        assert_eq!(conflicts.len(), 1);
        assert!(conflicts[0].summary.contains("الخادم"));
    }

    #[test]
    fn offline_is_a_report_not_an_error() {
        struct Dead;
        impl Transport for Dead {
            fn request(
                &self,
                _m: &str,
                _p: &str,
                _b: Option<&Value>,
            ) -> Result<HttpResponse, SyncError> {
                Err(SyncError::Network("connection refused".into()))
            }
        }
        let conn = open_memory().unwrap();
        let report = sync_now(&conn, &Dead).unwrap();
        assert!(!report.online);
        assert_eq!(report.pushed, 0);
        assert_eq!(report.pulled, 0);
    }
}
