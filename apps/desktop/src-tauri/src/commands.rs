//! Tauri commands: the only surface the dashboard JS talks to.
//!
//! Every command is synchronous (the store is SQLite, the sync transport
//! is blocking reqwest) and returns `Result<..., String>` so failures
//! surface to JS as a rejected promise with a readable message. The auth
//! token is accepted per sync call and never persisted — the local DB
//! holds clinic data, never credentials.

use rusqlite::Connection;
use serde::Serialize;
use serde_json::{json, Value};
use std::sync::Mutex;
use tauri::State;

use crate::store::*;
use crate::sync::{sync_now, RealTransport, SyncReport};

pub struct AppState {
    pub db: Mutex<Connection>,
}

fn lock<'a>(
    state: &'a State<'_, AppState>,
) -> Result<std::sync::MutexGuard<'a, Connection>, String> {
    state
        .db
        .lock()
        .map_err(|e| format!("local store locked: {e}"))
}

// --- status ---------------------------------------------------------------

#[derive(Debug, Clone, Serialize)]
pub struct DesktopStatus {
    pub online: Option<bool>,
    pub pending_count: i64,
    pub failed_count: i64,
    pub last_sync_at: Option<String>,
    pub clinic_name: Option<String>,
    pub conflicts: Vec<Conflict>,
}

#[tauri::command]
pub fn desktop_status(state: State<AppState>) -> Result<DesktopStatus, String> {
    let conn = lock(&state)?;
    let online = meta_get(&conn, "last_online")
        .ok()
        .flatten()
        .map(|v| v == "true");
    let clinic_name = get_any_clinic(&conn)
        .ok()
        .flatten()
        .and_then(|c| s(&c, "name"));
    Ok(DesktopStatus {
        online,
        pending_count: pending_count(&conn),
        failed_count: failed_count(&conn),
        last_sync_at: last_sync_at(&conn),
        clinic_name,
        conflicts: list_conflicts(&conn, true).map_err(|e| e.to_string())?,
    })
}

#[tauri::command]
pub fn desktop_sync_now(
    api_url: String,
    token: String,
    state: State<AppState>,
) -> Result<SyncReport, String> {
    let conn = lock(&state)?;
    let transport = RealTransport::new(&api_url, &token);
    sync_now(&conn, &transport)
}

#[tauri::command]
pub fn desktop_get_conflicts(state: State<AppState>) -> Result<Vec<Conflict>, String> {
    let conn = lock(&state)?;
    list_conflicts(&conn, false).map_err(|e| e.to_string())
}

#[tauri::command]
pub fn desktop_ack_conflict(id: i64, state: State<AppState>) -> Result<Value, String> {
    let conn = lock(&state)?;
    ack_conflict(&conn, id).map_err(|e| e.to_string())?;
    Ok(json!({ "ok": true }))
}

// --- offline reads (what the dashboard renders with no connection) --------

#[tauri::command]
pub fn desktop_get_appointments(
    date: String,
    clinic_id: String,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    appointments_for_date(&conn, &clinic_id, &date).map_err(|e| e.to_string())
}

#[tauri::command]
pub fn desktop_list_patients(
    clinic_id: String,
    q: Option<String>,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    let patients = list_patients(&conn, &clinic_id, q.as_deref()).map_err(|e| e.to_string())?;
    Ok(json!({ "patients": patients }))
}

#[tauri::command]
pub fn desktop_list_conversations(
    clinic_id: String,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    let conversations = list_conversations(&conn, &clinic_id).map_err(|e| e.to_string())?;
    Ok(json!({ "conversations": conversations }))
}

#[tauri::command]
pub fn desktop_get_messages(
    conversation_id: String,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    let messages = get_messages(&conn, &conversation_id).map_err(|e| e.to_string())?;
    Ok(json!({ "messages": messages }))
}

#[tauri::command]
pub fn desktop_list_services(clinic_id: String, state: State<AppState>) -> Result<Value, String> {
    let conn = lock(&state)?;
    let services = list_services(&conn, &clinic_id).map_err(|e| e.to_string())?;
    Ok(json!({ "services": services }))
}

#[tauri::command]
pub fn desktop_get_clinic(clinic_id: String, state: State<AppState>) -> Result<Value, String> {
    let conn = lock(&state)?;
    get_clinic(&conn, &clinic_id)
        .map_err(|e| e.to_string())?
        .ok_or_else(|| "clinic not synced yet — connect once to download it".to_string())
}

#[tauri::command]
pub fn desktop_get_session(state: State<AppState>) -> Result<Value, String> {
    let conn = lock(&state)?;
    let cached = meta_get(&conn, "cached_session").map_err(|e| e.to_string())?;
    match cached {
        Some(text) => serde_json::from_str(&text).map_err(|e| e.to_string()),
        None => Err("no session cached yet — connect once to download it".to_string()),
    }
}

#[tauri::command]
pub fn desktop_get_agent_config(state: State<AppState>) -> Result<Value, String> {
    let conn = lock(&state)?;
    let cached = meta_get(&conn, "cached_agent_config").map_err(|e| e.to_string())?;
    match cached {
        Some(text) => serde_json::from_str(&text).map_err(|e| e.to_string()),
        None => Err("agent config not synced yet — connect once to download it".to_string()),
    }
}

#[tauri::command]
pub fn desktop_get_reports(state: State<AppState>) -> Result<Value, String> {
    let conn = lock(&state)?;
    let cached = meta_get(&conn, "cached_reports").map_err(|e| e.to_string())?;
    match cached {
        Some(text) => serde_json::from_str(&text).map_err(|e| e.to_string()),
        None => Err("reports not synced yet — connect once to download them".to_string()),
    }
}

// --- offline writes (local row now, outbox row for the push) ---------------

fn clinic_of(clinic_id: &str) -> Result<(), String> {
    if clinic_id.is_empty() {
        return Err("clinic_id is required".to_string());
    }
    Ok(())
}

#[tauri::command]
pub fn desktop_create_appointment(
    clinic_id: String,
    body: Value,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    clinic_of(&clinic_id)?;
    let row = insert_local_appointment(&conn, &clinic_id, &body).map_err(|e| e.to_string())?;
    outbox_enqueue(
        &conn,
        "create_appointment",
        Some(row["id"].as_str().unwrap_or("")),
        "POST",
        "/api/appointments",
        &row,
    )
    .map_err(|e| e.to_string())?;
    Ok(row)
}

#[tauri::command]
pub fn desktop_update_appointment(
    id: String,
    patch: Value,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    let row = apply_local_appointment_patch(&conn, &id, &patch)
        .map_err(|e| e.to_string())?
        .ok_or_else(|| "appointment not found locally".to_string())?;
    // PATCH is idempotent by nature (same status twice = same result),
    // so the row's own key is enough; the server needs no idempotency key.
    outbox_enqueue(
        &conn,
        "update_appointment",
        Some(&id),
        "PATCH",
        &format!("/api/appointments/{id}"),
        &patch,
    )
    .map_err(|e| e.to_string())?;
    Ok(row)
}

#[tauri::command]
pub fn desktop_reschedule_appointment(
    id: String,
    body: Value,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    let mut patch = body.clone();
    patch["status"] = json!("confirmed");
    let row = apply_local_appointment_patch(&conn, &id, &patch)
        .map_err(|e| e.to_string())?
        .ok_or_else(|| "appointment not found locally".to_string())?;
    let mut payload = body.clone();
    payload["idempotency_key"] = json!(new_id());
    outbox_enqueue(
        &conn,
        "reschedule_appointment",
        Some(&id),
        "POST",
        &format!("/api/appointments/{id}/reschedule"),
        &payload,
    )
    .map_err(|e| e.to_string())?;
    Ok(row)
}

#[tauri::command]
pub fn desktop_create_patient(
    clinic_id: String,
    body: Value,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    clinic_of(&clinic_id)?;
    let row = insert_local_patient(&conn, &clinic_id, &body).map_err(|e| e.to_string())?;
    outbox_enqueue(
        &conn,
        "create_patient",
        Some(row["id"].as_str().unwrap_or("")),
        "POST",
        "/api/patients",
        &row,
    )
    .map_err(|e| e.to_string())?;
    Ok(row)
}

#[tauri::command]
pub fn desktop_update_patient_note(
    id: String,
    notes: String,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    let row = apply_local_patient_patch(&conn, &id, &json!({ "notes": notes }))
        .map_err(|e| e.to_string())?
        .ok_or_else(|| "patient not found locally".to_string())?;
    // NOTE: there is no PATCH /api/patients/{id} on the server yet (see
    // README "missing server endpoints"). The row is still enqueued so it
    // syncs the moment the endpoint exists; until then the push marks it
    // failed with the reason instead of retrying forever.
    outbox_enqueue(
        &conn,
        "update_patient",
        Some(&id),
        "PATCH",
        &format!("/api/patients/{id}"),
        &json!({ "notes": notes }),
    )
    .map_err(|e| e.to_string())?;
    Ok(row)
}

#[tauri::command]
pub fn desktop_send_staff_reply(
    conversation_id: String,
    body: String,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    let msg = insert_local_message(&conn, &conversation_id, &body).map_err(|e| e.to_string())?;
    outbox_enqueue(
        &conn,
        "staff_reply",
        Some(msg["id"].as_str().unwrap_or("")),
        "POST",
        &format!("/api/conversations/{conversation_id}/messages"),
        &json!({ "body": body }),
    )
    .map_err(|e| e.to_string())?;
    Ok(json!({ "message": msg }))
}

#[tauri::command]
pub fn desktop_set_bot_paused(
    conversation_id: String,
    paused: bool,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    if let Some(mut c) = get_conversation(&conn, &conversation_id).map_err(|e| e.to_string())? {
        c["bot_paused"] = json!(paused);
        c["status"] = json!(if paused { "waiting_human" } else { "open" });
        upsert_conversation(&conn, &c).map_err(|e| e.to_string())?;
        // Keep the pending flag: this local change is not on the server yet.
        conn.execute(
            "UPDATE conversations SET pending = 1 WHERE id = ?1",
            rusqlite::params![conversation_id],
        )
        .map_err(|e| e.to_string())?;
    }
    outbox_enqueue(
        &conn,
        "set_bot_paused",
        Some(&conversation_id),
        "POST",
        &format!("/api/conversations/{conversation_id}/bot-paused"),
        &json!({ "paused": paused }),
    )
    .map_err(|e| e.to_string())?;
    Ok(
        json!({ "id": conversation_id, "bot_paused": paused, "status": if paused { "waiting_human" } else { "open" } }),
    )
}

#[tauri::command]
pub fn desktop_update_clinic(
    clinic_id: String,
    patch: Value,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    let mut clinic = get_clinic(&conn, &clinic_id)
        .map_err(|e| e.to_string())?
        .ok_or_else(|| "clinic not synced yet — connect once to download it".to_string())?;
    if let Some(obj) = patch.as_object() {
        for (k, v) in obj {
            clinic[k] = v.clone();
        }
    }
    upsert_clinic(&conn, &clinic).map_err(|e| e.to_string())?;
    outbox_enqueue(
        &conn,
        "update_clinic",
        Some(&clinic_id),
        "PATCH",
        &format!("/api/clinics/{clinic_id}"),
        &json!({ "patch": patch }),
    )
    .map_err(|e| e.to_string())?;
    Ok(clinic)
}

#[tauri::command]
pub fn desktop_update_agent_config(
    clinic_id: String,
    patch: Value,
    state: State<AppState>,
) -> Result<Value, String> {
    let conn = lock(&state)?;
    let cached = meta_get(&conn, "cached_agent_config").map_err(|e| e.to_string())?;
    let mut cfg: Value = cached
        .and_then(|t| serde_json::from_str(&t).ok())
        .unwrap_or(json!({ "clinic_id": clinic_id }));
    if let Some(obj) = patch.as_object() {
        for (k, v) in obj {
            cfg[k] = v.clone();
        }
    }
    meta_set(&conn, "cached_agent_config", &cfg.to_string()).map_err(|e| e.to_string())?;
    outbox_enqueue(
        &conn,
        "update_agent_config",
        Some(&clinic_id),
        "PATCH",
        &format!("/api/agent/config?clinic_id={clinic_id}"),
        &patch,
    )
    .map_err(|e| e.to_string())?;
    Ok(cfg)
}
