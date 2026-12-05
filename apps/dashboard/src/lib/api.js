// REST client for our own backend (Railway FastAPI + Supabase).
// Replaces the old platform's SDK client and every
// TanStack Start server function (src/lib/server/*).
//
// Base URL: import.meta.env.VITE_API_URL, defaulting to the live Railway
// backend. The URL is public config, not a secret. Auth: a Bearer token
// stored in localStorage under `clinic_auth_token` (set on login/register,
// cleared on logout). No secret is ever read or displayed client-side —
// the WhatsApp token lives only as a Railway env var on the backend.
//
// Endpoints are reconciled against services/backend/API-CONTRACT.md
// (Phase 2, 2026-12-05). Every former server function is exported here
// with the same name and the same `({ data })` call shape, so page code
// only changed at the import lines. The backend speaks snake_case;
// this file maps the pages' camelCase `data` fields onto it.

export const API_URL = (import.meta.env.VITE_API_URL || "https://backend-production-b97c4a17.up.railway.app").replace(
  /\/$/,
  "",
);

const TOKEN_KEY = "clinic_auth_token";

export const getToken = () => {
  try {
    return window.localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
};

export const setToken = (token) => {
  try {
    if (token) window.localStorage.setItem(TOKEN_KEY, token);
  } catch {
    // Storage unavailable (private mode) — the session just won't persist.
  }
};

export const clearToken = () => {
  try {
    window.localStorage.removeItem(TOKEN_KEY);
  } catch {
    // Nothing to do.
  }
};

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

// Small fetch wrapper: Bearer token when present, JSON in/out, JSON error
// bodies surfaced as an Error carrying `.status` (401/403 = signed out).
export async function apiFetch(path, { method = "GET", body, auth = true } = {}) {
  const headers = { "Content-Type": "application/json" };
  if (auth) {
    const token = getToken();
    if (token) headers.Authorization = `Bearer ${token}`;
  }
  let response;
  try {
    response = await fetch(`${API_URL}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (err) {
    throw new ApiError(err?.message || "تعذّر الاتصال بالسيرفر", 0);
  }
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message =
      result?.detail || result?.message || result?.error?.message || result?.error || `Request failed (${response.status})`;
    throw new ApiError(typeof message === "string" ? message : `Request failed (${response.status})`, response.status);
  }
  return result;
}

// --- Auth (backend: POST /api/auth/*, GET /api/auth/me) --------------------
// The backend answers `{access_token, token_type, user, tenant_id, ...}` —
// note `access_token`, not `token`.
export const authApi = {
  async login(email, password) {
    const result = await apiFetch("/api/auth/login", { method: "POST", body: { email, password }, auth: false });
    if (result?.access_token) setToken(result.access_token);
    return result;
  },
  async register(email, password, extra = {}) {
    const result = await apiFetch("/api/auth/register", {
      method: "POST",
      body: { email, password, full_name: extra.fullName, clinic_name: extra.clinicName },
      auth: false,
    });
    if (result?.access_token) setToken(result.access_token);
    return result;
  },
  me() {
    return apiFetch("/api/auth/me");
  },
  // Best-effort server-side logout (bumps auth_version, revoking all of
  // the user's tokens). The local token is cleared by the caller either way.
  async logout() {
    try {
      await apiFetch("/api/auth/logout", { method: "POST" });
    } catch {
      // Logged out locally regardless.
    }
  },
  forgotPassword(email) {
    return apiFetch("/api/auth/forgot-password", { method: "POST", body: { email }, auth: false });
  },
  resetPassword({ token, newPassword }) {
    // Contract field is `new_password`, not `newPassword`.
    return apiFetch("/api/auth/reset-password", { method: "POST", body: { token, new_password: newPassword }, auth: false });
  },
};

// --- Session / clinics ------------------------------------------------------
// GET /api/session -> {user, isAdmin, canManage, clinics: [<Clinic>...]}
export const getSessionContext = () => apiFetch("/api/session");

// PATCH /api/clinics/{id} with the patch wrapped: {patch: {...}}.
// The patch is the field allow-list from the old updateClinic server fn
// (never includes any token — the backend rejects `whatsapp_token` with 422).
export const updateClinic = ({ data }) =>
  apiFetch(`/api/clinics/${data.clinicId}`, { method: "PATCH", body: { patch: data.patch } });

// POST /api/clinics/{id}/modules {modules, storage_adapter?, plan?}.
// Success: {ok: true, clinic}; refused: {ok: false, refused: [...]}.
export const saveModules = ({ data }) =>
  apiFetch(`/api/clinics/${data.clinicId}/modules`, {
    method: "POST",
    body: { plan: data.plan, modules: data.modules, storage_adapter: data.storageAdapter },
  });

// POST /api/clinics (admin) {name, specialty?, timezone?, currency?}.
// Creates the tenant + clinic seeded with the specialty's services/doctor.
// size / plan / group_name are NOT settable here — set them afterwards
// with updateClinic (size, group_name) and saveModules (plan); see
// src/routes/_authed/platform.jsx.
export const createClinic = ({ data }) =>
  apiFetch("/api/clinics", {
    method: "POST",
    body: { name: data.name, specialty: data.specialty, timezone: data.timezone, currency: data.currency },
  });

// POST /api/staff (admin) {email, clinic_id, staff_role} -> {ok: true}.
// The user must already be registered; unknown email is 404.
export const assignStaff = ({ data }) =>
  apiFetch("/api/staff", {
    method: "POST",
    body: { email: data.email, clinic_id: data.clinicId, staff_role: data.staffRole },
  });

// GET /api/staff?clinic_id= -> bare array of <Staff> (no envelope).
export const listStaff = ({ data } = {}) =>
  apiFetch(`/api/staff${data?.clinicId ? `?clinic_id=${encodeURIComponent(data.clinicId)}` : ""}`);

// --- Reports ----------------------------------------------------------------
// GET /api/reports?date=&clinic_id= -> {clinic, date, totals, byStatus,
// bySource, bookingsByDay, jobs, modules}.
export const getReports = ({ data }) =>
  apiFetch(`/api/reports?clinic_id=${encodeURIComponent(data.clinicId)}${data.date ? `&date=${encodeURIComponent(data.date)}` : ""}`);

// GET /api/reports/platform (admin) -> {clinics, totals, auditLogs, webhookEvents}.
export const getPlatformStats = () => apiFetch("/api/reports/platform");

// GET /api/audit-logs?limit=&clinic_id= -> {logs: [...]}.
export const listAuditLogs = ({ data }) =>
  apiFetch(`/api/audit-logs?clinic_id=${encodeURIComponent(data.clinicId)}`);

// --- Appointments -----------------------------------------------------------
// GET /api/appointments?date=&clinic_id= -> {date, appointments, requests}
// (with `date`); without `date` -> {appointments}.
export const listAppointments = ({ data }) =>
  apiFetch(
    `/api/appointments?clinic_id=${encodeURIComponent(data.clinicId)}${data.date ? `&date=${encodeURIComponent(data.date)}` : ""}`,
  );

// PATCH /api/appointments/{id} {status} (manager+). `cancelled` offers the
// freed slot to the waitlist; `no_show` enqueues the follow-up.
export const setAppointmentStatus = ({ data }) =>
  apiFetch(`/api/appointments/${data.id}`, { method: "PATCH", body: { status: data.status } });

// POST /api/appointments (staff booking) — the dashboard has no staff
// booking form yet; exposed for the pages when one is added.
export const createAppointment = ({ data }) => apiFetch("/api/appointments", { method: "POST", body: data });

// --- Inbox ------------------------------------------------------------------
// GET /api/conversations?clinic_id= -> {conversations: [...]}.
// Note: the contract has no `last_preview` — the list shows "—" until the
// backend adds a preview field (see the removal doc §9 gaps).
export const listConversations = ({ data }) =>
  apiFetch(`/api/conversations?clinic_id=${encodeURIComponent(data.clinicId)}`);

// GET /api/conversations/{id}/messages?limit=100 -> {messages: [...]}.
// Last 100, oldest first.
export const getThread = ({ data }) => apiFetch(`/api/conversations/${data.conversationId}/messages`);

// POST /api/conversations/{id}/messages {body} -> {message}. Staff reply:
// pauses the bot on the thread. Outside the 24 h window a plain-text
// reply is refused with 403 (template required) instead of never arriving.
export const sendStaffReply = ({ data }) =>
  apiFetch(`/api/conversations/${data.conversationId}/messages`, { method: "POST", body: { body: data.body } });

// POST /api/conversations/{id}/bot-paused {paused} -> {id, bot_paused, status}.
export const setBotPaused = ({ data }) =>
  apiFetch(`/api/conversations/${data.conversationId}/bot-paused`, { method: "POST", body: { paused: data.paused } });

// --- Agent / jobs ------------------------------------------------------------
// POST /api/agent/simulate {phone?, name?, text, clinic_id?} ->
// {paused, conversationId, reply, handoff, handoff_reason, grounding,
//  toolCalls: [{name, status}], tokens_in, tokens_out, messages}.
// No LLM configured -> 503 (never a fake reply).
export const simulateMessage = ({ data }) =>
  apiFetch("/api/agent/simulate", {
    method: "POST",
    body: { phone: data.phone, text: data.text, name: data.name, clinic_id: data.clinicId },
  });

// POST /api/jobs/run-now?clinic_id= -> {total, done, failed, skipped, retried}.
// (The cron endpoint POST /api/jobs/run takes a shared secret, not a
// Bearer token, so the dashboard never calls it.)
export const runDueJobs = ({ data }) =>
  apiFetch(`/api/jobs/run-now?clinic_id=${encodeURIComponent(data.clinicId)}`, { method: "POST" });

// GET /api/jobs?clinic_id= -> {jobs: [...]}.
export const listJobs = ({ data }) =>
  apiFetch(`/api/jobs?clinic_id=${encodeURIComponent(data.clinicId)}`);

// seedDemoConversation is NOT ported: demo seeding has no place in the
// production API (see API-CONTRACT.md). There is no dashboard call for it.
