//! End-to-end sync tests through the public crate API, against an
//! on-disk SQLite file (like the real app) and a fake in-memory server.
//! The unit tests in store.rs / sync.rs cover the same flows in isolation;
//! these prove the pieces compose: offline writes -> reconnect -> server
//! state, in order, with idempotent replay and server-wins conflicts.

use clinic_agent_desktop::store::*;
use clinic_agent_desktop::sync::*;
use serde_json::{json, Value};
use std::cell::RefCell;

struct FakeServer {
    calls: RefCell<Vec<(String, String, Value)>>,
    appointments: RefCell<Vec<Value>>,
}

impl FakeServer {
    fn new() -> Self {
        Self {
            calls: RefCell::new(Vec::new()),
            appointments: RefCell::new(Vec::new()),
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
            return Ok(match path {
                "/api/session" => HttpResponse {
                    status: 200,
                    body: json!({ "user": { "id": "u1" }, "clinics": [{ "id": "clinic-1", "name": "عيادة النور" }] }),
                },
                _ if path.starts_with("/api/sync/delta") => HttpResponse {
                    status: 404,
                    body: json!({ "detail": "not found" }),
                },
                _ if path.starts_with("/api/clinics/") => HttpResponse {
                    status: 200,
                    body: json!({ "id": "clinic-1", "name": "عيادة النور", "services": [], "doctors": [] }),
                },
                _ if path.starts_with("/api/appointments") => HttpResponse {
                    status: 200,
                    body: json!({ "appointments": self.appointments.borrow().clone() }),
                },
                _ if path.starts_with("/api/conversations") => HttpResponse {
                    status: 200,
                    body: json!({ "conversations": [] }),
                },
                _ if path.starts_with("/api/patients") => HttpResponse {
                    status: 200,
                    body: json!({ "patients": [] }),
                },
                _ => HttpResponse {
                    status: 200,
                    body: json!({}),
                },
            });
        }
        let b = body.cloned().unwrap_or(Value::Null);
        self.calls
            .borrow_mut()
            .push((method.to_string(), path.to_string(), b.clone()));
        if method == "POST" && path == "/api/appointments" {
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
            row["id"] = json!(format!("server-{}", self.appointments.borrow().len() + 1));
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

fn on_disk_db() -> (tempfile::TempDir, rusqlite::Connection) {
    let dir = tempfile::tempdir().unwrap();
    let conn = open_db(&dir.path().join("clinic.db")).unwrap();
    (dir, conn)
}

#[test]
fn offline_queue_reconnect_server_state_in_order() {
    let (_dir, conn) = on_disk_db();
    // Offline: two bookings + one staff reply, in that order.
    let a1 = insert_local_appointment(
        &conn,
        "clinic-1",
        &json!({ "patient_phone": "+966500000001", "starts_at": "2026-12-06T10:00:00+03:00" }),
    )
    .unwrap();
    let a2 = insert_local_appointment(
        &conn,
        "clinic-1",
        &json!({ "patient_phone": "+966500000002", "starts_at": "2026-12-06T11:00:00+03:00" }),
    )
    .unwrap();
    for a in [&a1, &a2] {
        outbox_enqueue(
            &conn,
            "create_appointment",
            Some(a["id"].as_str().unwrap()),
            "POST",
            "/api/appointments",
            a,
        )
        .unwrap();
    }
    upsert_conversation(
        &conn,
        &json!({ "id": "conv-1", "clinic_id": "clinic-1", "status": "open", "created_at": "2026-12-05T10:00:00Z" }),
    )
    .unwrap();
    let m = insert_local_message(&conn, "conv-1", "أهلًا بك").unwrap();
    outbox_enqueue(
        &conn,
        "staff_reply",
        Some(m["id"].as_str().unwrap()),
        "POST",
        "/api/conversations/conv-1/messages",
        &json!({ "body": "أهلًا بك" }),
    )
    .unwrap();
    assert_eq!(pending_count(&conn), 3);

    let server = FakeServer::new();
    let report = sync_now(&conn, &server).unwrap();
    assert!(report.online);
    assert_eq!(report.pushed, 3);
    assert_eq!(pending_count(&conn), 0);
    assert_eq!(server.appointments.borrow().len(), 2);
    // Order preserved: booking 1, booking 2, then the reply.
    let calls = server.calls.borrow();
    assert_eq!(calls.len(), 3);
    assert_eq!(calls[0].1, "/api/appointments");
    assert_eq!(calls[1].1, "/api/appointments");
    assert_eq!(calls[2].1, "/api/conversations/conv-1/messages");
    // Local rows now carry the server ids.
    assert!(get_appointment(&conn, "server-1").unwrap().is_some());
    assert!(get_appointment(&conn, "server-2").unwrap().is_some());
}

#[test]
fn replay_after_crash_does_not_double_create() {
    let (_dir, conn) = on_disk_db();
    let a = insert_local_appointment(
        &conn,
        "clinic-1",
        &json!({ "patient_phone": "+966500000001", "starts_at": "2026-12-06T10:00:00+03:00" }),
    )
    .unwrap();
    // The push crashed after the server created the row but before the
    // outbox row was marked done — so the same row is pushed again.
    outbox_enqueue(
        &conn,
        "create_appointment",
        Some(a["id"].as_str().unwrap()),
        "POST",
        "/api/appointments",
        &a,
    )
    .unwrap();
    let server = FakeServer::new();
    // First push creates it on the server...
    sync_now(&conn, &server).unwrap();
    assert_eq!(server.appointments.borrow().len(), 1);
    // ...then the outbox row is re-queued (simulating the crash) and
    // pushed again: the server answers with the existing row, no duplicate.
    outbox_enqueue(
        &conn,
        "create_appointment",
        Some(a["id"].as_str().unwrap()),
        "POST",
        "/api/appointments",
        &a,
    )
    .unwrap();
    sync_now(&conn, &server).unwrap();
    assert_eq!(server.appointments.borrow().len(), 1);
}

#[test]
fn server_wins_conflict_is_recorded_for_the_user() {
    let (_dir, conn) = on_disk_db();
    // Timestamps relative to now: the local patch stamps updated_at with
    // the wall clock (now_iso), so fixed dates make this a time bomb —
    // once real time passed the server's fixed updated_at
    // (2026-12-06T10:30Z) the local edit looked newer and no conflict
    // was recorded, breaking desktop-build CI.
    let fmt =
        |t: chrono::DateTime<chrono::Utc>| t.to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
    let server_before = fmt(chrono::Utc::now() - chrono::Duration::hours(2));
    let server_after = fmt(chrono::Utc::now() + chrono::Duration::hours(1));
    upsert_appointment(
        &conn,
        &json!({ "id": "appt-1", "clinic_id": "clinic-1", "status": "confirmed",
                 "starts_at": "2026-12-06T10:00:00+03:00", "updated_at": server_before }),
    )
    .unwrap();
    apply_local_appointment_patch(
        &conn,
        "appt-1",
        &json!({ "starts_at": "2026-12-06T11:00:00+03:00" }),
    )
    .unwrap();
    let server = FakeServer::new();
    server.appointments.borrow_mut().push(json!({
        "id": "appt-1", "clinic_id": "clinic-1", "status": "confirmed",
        "starts_at": "2026-12-06T12:00:00+03:00", "updated_at": server_after
    }));
    let report = sync_now(&conn, &server).unwrap();
    assert_eq!(report.conflicts, 1);
    assert_eq!(
        get_appointment(&conn, "appt-1").unwrap().unwrap()["starts_at"],
        "2026-12-06T12:00:00+03:00"
    );
    assert_eq!(list_conflicts(&conn, true).unwrap().len(), 1);
    ack_conflict(&conn, list_conflicts(&conn, true).unwrap()[0].id).unwrap();
    assert_eq!(list_conflicts(&conn, true).unwrap().len(), 0);
}
