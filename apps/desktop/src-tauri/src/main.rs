// Clinic Agent desktop shell — Tauri 2 app whose frontend is the dashboard
// SPA production build (apps/dashboard/dist). The binary itself only owns
// the offline store + sync engine; the UI is the dashboard, untouched.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use clinic_agent_desktop::commands::*;
use clinic_agent_desktop::store::open_db;
use std::sync::Mutex;
use tauri::Manager;

fn main() {
    tauri::Builder::default()
        // Process plugin: `relaunch()` after an update installs.
        // Updater plugin (registered in setup below): in-app updates.
        // Both are scaffolding only until a signing key + update server
        // exist — see apps/desktop/README.md "Packaging / Auto-update".
        .plugin(tauri_plugin_process::init())
        .setup(|app| {
            // Auto-update scaffolding: registered but inert until
            // tauri.conf.json `plugins.updater` gets a real endpoint and
            // the public key from `tauri signer generate`. The placeholder
            // pubkey is only parsed when an update is actually checked,
            // so it cannot break startup. Nothing calls `check()` yet.
            #[cfg(desktop)]
            app.handle().plugin(tauri_plugin_updater::Builder::new().build())?;
            // SQLite lives in the OS app-data dir, e.g.
            // %APPDATA%\com.clinicagent.desktop\clinic.db on Windows.
            // A missing dir (tests, first run) falls back to a local file.
            let dir = app.path().app_data_dir().unwrap_or_else(|_| {
                std::env::current_dir()
                    .unwrap_or_default()
                    .join(".clinic-agent")
            });
            let db_path = dir.join("clinic.db");
            let conn = open_db(&db_path).expect("offline store opens");
            app.manage(AppState {
                db: Mutex::new(conn),
            });
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            desktop_status,
            desktop_sync_now,
            desktop_get_conflicts,
            desktop_ack_conflict,
            desktop_get_appointments,
            desktop_list_patients,
            desktop_list_conversations,
            desktop_get_messages,
            desktop_list_services,
            desktop_get_clinic,
            desktop_get_session,
            desktop_get_agent_config,
            desktop_get_reports,
            desktop_create_appointment,
            desktop_update_appointment,
            desktop_reschedule_appointment,
            desktop_create_patient,
            desktop_update_patient_note,
            desktop_send_staff_reply,
            desktop_set_bot_paused,
            desktop_update_clinic,
            desktop_update_agent_config,
        ])
        .run(tauri::generate_context!())
        .expect("error while running Clinic Agent");
}
