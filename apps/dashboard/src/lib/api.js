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

import { tStatic } from "@/lib/i18n";
// Desktop shell (Tauri): offline fallback for the local SQLite store.
// Web builds never load a Tauri runtime, so `isDesktop()` is false there
// and this import is inert — see src/lib/desktop.jsx.
import { isDesktop, tryDesktopFallback } from "@/lib/desktop";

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
    // Network failure (not an HTTP error): in the desktop app, answer
    // from the offline store / outbox when the store can answer it.
    // Anything it cannot answer rethrows the original error — and the
    // agent/assistant are never faked (desktop.js throws a clear
    // offline error for them instead of a reply).
    if (isDesktop()) {
      const fallback = await tryDesktopFallback(method, path, body);
      if (fallback !== undefined) return fallback;
    }
    throw new ApiError(err?.message || tStatic("err.no_connection"), 0);
  }
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message =
      result?.detail || result?.message || result?.error?.message || result?.error || tStatic("err.request_failed", { status: response.status });
    throw new ApiError(typeof message === "string" ? message : tStatic("err.request_failed", { status: response.status }), response.status);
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

// GET /api/clinics/{id}/whatsapp/status -> {connected, reason,
// phone_number_id, saved_phone_number_id, credential_phone_number_id,
// token_source, number_source, display_name}. The SAME answer the
// delivery worker uses (review-2 item 6): `connected` is true only
// when the saved number and the access token both exist and agree.
// No token value is ever returned — only which source holds it.
export const getWhatsappStatus = ({ data }) =>
  apiFetch(`/api/clinics/${data.clinicId}/whatsapp/status`);

// PATCH /api/clinics/{id} with the patch wrapped: {patch: {...}}.
// The patch is the field allow-list from the old updateClinic server fn
// (never includes any token — the backend rejects `whatsapp_token` with 422).
export const updateClinic = ({ data }) =>
  apiFetch(`/api/clinics/${data.clinicId}`, { method: "PATCH", body: { patch: data.patch } });

// POST /api/clinics/{id}/modules — removed with the modules page
// (single-clinic dashboard, 2026-12-05). The backend endpoint still
// exists; the dashboard simply never calls it.

// POST /api/clinics (admin) — removed with the platform console. Clinic
// creation happens once, outside this dashboard.

// POST /api/staff (owner or platform admin) {email, clinic_id,
// staff_role} -> {ok: true}. The user must already be registered;
// unknown email is 404. An owner may only link to their own clinic
// and only to manager/reception.
export const assignStaff = ({ data }) =>
  apiFetch("/api/staff", {
    method: "POST",
    body: { email: data.email, clinic_id: data.clinicId, staff_role: data.staffRole },
  });

// PATCH /api/staff/{user_id}?clinic_id= {staff_role} -> {ok, user_id,
// staff_role}. Owner or platform admin; an owner cannot change another
// owner's role or their own.
export const updateStaffRole = ({ data }) =>
  apiFetch(`/api/staff/${data.userId}${data.clinicId ? `?clinic_id=${encodeURIComponent(data.clinicId)}` : ""}`, {
    method: "PATCH",
    body: { staff_role: data.staffRole },
  });

// DELETE /api/staff/{user_id}?clinic_id= -> {ok: true}. Owner or
// platform admin; removes the membership, the account stays.
export const removeStaff = ({ data }) =>
  apiFetch(`/api/staff/${data.userId}?clinic_id=${encodeURIComponent(data.clinicId)}`, {
    method: "DELETE",
  });

// --- Staff invitations ------------------------------------------------------
// POST /api/invitations {email, staff_role, clinic_id?} -> the
// invitation + {email_sent, mailer_configured, invite_url?}. Owner or
// platform admin. When the mailer is not configured no email goes out
// and `invite_url` carries the link to share by hand instead.
// GET /api/invitations?clinic_id= -> {invitations: [...]} (status:
// pending | accepted | expired).
// POST /api/invitations/{id}/resend -> the refreshed invitation.
// DELETE /api/invitations/{id} -> {ok: true} (revoke).
// GET /api/invitations/lookup?token= -> {email, clinic_name,
// staff_role, expires_at} (public; the token is the secret).
// POST /api/invitations/accept {token, password, full_name?} ->
// {access_token, user, tenant_id} (public; signs the invitee in).
export const listInvitations = ({ data } = {}) =>
  apiFetch(`/api/invitations${data?.clinicId ? `?clinic_id=${encodeURIComponent(data.clinicId)}` : ""}`);

export const createInvitation = ({ data }) =>
  apiFetch("/api/invitations", {
    method: "POST",
    body: { email: data.email, staff_role: data.staffRole, clinic_id: data.clinicId },
  });

export const resendInvitation = ({ data }) =>
  apiFetch(`/api/invitations/${data.invitationId}/resend`, { method: "POST" });

export const revokeInvitation = ({ data }) =>
  apiFetch(`/api/invitations/${data.invitationId}`, { method: "DELETE" });

export const lookupInvitation = (token) =>
  apiFetch(`/api/invitations/lookup?token=${encodeURIComponent(token)}`, { auth: false });

export const acceptInvitation = async ({ data }) => {
  const result = await apiFetch("/api/invitations/accept", {
    method: "POST",
    body: { token: data.token, password: data.password, full_name: data.fullName },
    auth: false,
  });
  if (result?.access_token) setToken(result.access_token);
  return result;
};

// GET /api/staff?clinic_id= -> bare array of <Staff> (no envelope).
export const listStaff = ({ data } = {}) =>
  apiFetch(`/api/staff${data?.clinicId ? `?clinic_id=${encodeURIComponent(data.clinicId)}` : ""}`);

// --- Patients ---------------------------------------------------------------
// GET /api/patients?q=&limit=50&clinic_id= -> {patients: [...]} (contract
// §Patients). The dashboard has no standalone patient page yet; this
// export exists so the desktop shell's offline patient list has a typed
// call site (served from the local store when offline, via apiFetch's
// desktop fallback), and so a future page can use it as-is.
export const listPatients = ({ data } = {}) => {
  const params = new URLSearchParams();
  if (data?.clinicId) params.set("clinic_id", data.clinicId);
  if (data?.q) params.set("q", data.q);
  const qs = params.toString();
  return apiFetch(`/api/patients${qs ? `?${qs}` : ""}`);
};

// --- Reports ----------------------------------------------------------------
// GET /api/reports?date=&clinic_id= -> {clinic, date, totals, byStatus,
// bySource, bookingsByDay, jobs, modules}.
export const getReports = ({ data }) =>
  apiFetch(`/api/reports?clinic_id=${encodeURIComponent(data.clinicId)}${data.date ? `&date=${encodeURIComponent(data.date)}` : ""}`);

// --- Appointments -----------------------------------------------------------
// GET /api/appointments?date=&clinic_id= -> {date, appointments, requests}
// (with `date`); without `date` -> {appointments} for the filtered list
// (`from_date`/`to_date` range, `limit` clamped to 500 server-side).
export const listAppointments = ({ data }) => {
  const params = new URLSearchParams({ clinic_id: data.clinicId });
  if (data.date) params.set("date", data.date);
  if (data.fromDate) params.set("from_date", data.fromDate);
  if (data.toDate) params.set("to_date", data.toDate);
  if (data.limit) params.set("limit", String(data.limit));
  return apiFetch(`/api/appointments?${params.toString()}`);
};

// PATCH /api/appointments/{id} {status} (manager+). `cancelled` offers the
// freed slot to the waitlist; `no_show` enqueues the follow-up.
// Slot fields are FORBIDDEN here (review-2 P1-4): starts_at / ends_at /
// doctor_id / service_id in a PATCH body is 422 — slot moves go through
// `rescheduleAppointment` below, never through this call.
export const setAppointmentStatus = ({ data }) =>
  apiFetch(`/api/appointments/${data.id}`, { method: "PATCH", body: { status: data.status } });

// POST /api/appointments {patient_phone, patient_name?, doctor_id?,
// service_id?, starts_at?, ends_at?, status?, notes?} -> <Appointment>
// (any staff). No `starts_at` means a `requested` booking request; a
// confirmed slot overlapping another confirmed appointment for the
// same doctor is 409. When `ends_at` is omitted the server derives it
// from the service's `duration_minutes` (30 by default) — the manual
// booking form passes the same `starts_at` the reschedule form builds,
// so both paths share the one booking endpoint and its validation.
export const createAppointment = ({ data }) =>
  apiFetch("/api/appointments", {
    method: "POST",
    body: {
      patient_phone: data.patientPhone,
      patient_name: data.patientName,
      doctor_id: data.doctorId,
      doctor_name: data.doctorName,
      service_id: data.serviceId,
      service_name: data.serviceName,
      price: data.price,
      starts_at: data.startsAt,
      ends_at: data.endsAt,
      status: data.status,
      source: data.source || "staff",
      notes: data.notes,
    },
  });

// POST /api/appointments/{id}/reschedule {starts_at, ends_at?, doctor_id?,
// service_id?, idempotency_key?, notes?} -> <Appointment> (manager+).
// Validates the new slot like the booking path: a past slot is 422, a
// slot outside working hours or already taken is 409, an unknown
// appointment is 404. A retry carrying the same idempotency_key returns
// the already-moved row (200, no second move).
export const rescheduleAppointment = ({ data }) =>
  apiFetch(`/api/appointments/${data.id}/reschedule`, {
    method: "POST",
    body: {
      starts_at: data.startsAt,
      ends_at: data.endsAt,
      doctor_id: data.doctorId,
      service_id: data.serviceId,
      idempotency_key: data.idempotencyKey,
      notes: data.notes,
    },
  });

// --- Inbox ------------------------------------------------------------------
// GET /api/handovers/unaccepted -> {sla_minutes, handovers: [...]}
// (P1-8). Open handover rows nobody has accepted yet, oldest first.
// Each row: {id, conversation_id, reason, note, status, created_at,
// overdue}. Tenant-scoped by the Bearer <redacted> — no clinic_id query
// param. The endpoint carries NO patient or channel fields, so the page
// joins each row to its conversation from listConversations (same
// ["conversations", clinicId] cache key the inbox uses) for the patient
// name/phone, channel and last message. There is NO accept endpoint on
// the backend yet (accept_handover exists only as a server-side helper),
// so the dashboard does not invent one: staff act by opening the
// conversation in the inbox.
export const listUnacceptedHandovers = () => apiFetch("/api/handovers/unaccepted");

// GET /api/conversations?clinic_id= -> {conversations: [...]}.
// Each conversation carries `last_preview` — the latest message body
// (truncated), so the list shows a real preview instead of "—".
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
// GET /api/agent/config?clinic_id= -> {clinic_id, agent_persona,
// persona_prompt, greeting, dialect, response_language, show_prices,
// handoff_enabled, limits, spend_today_usd, faq}. The LLM key itself is
// NOT in this response — it is set/read through the dedicated key
// endpoints below (contract §Settings — LLM key).
export const getAgentConfig = ({ data }) =>
  apiFetch(`/api/agent/config?clinic_id=${encodeURIComponent(data.clinicId)}`);

// PATCH /api/agent/config?clinic_id= {agent_persona?, greeting?,
// response_language?, show_prices?, handoff_enabled?, limits?, faq?} ->
// the updated config. Manager+; `faq` replaces the FAQ knowledge items.
// The dialect is NOT set here — it follows the clinic's country
// (PATCH /clinics/{id} with `country`).
export const updateAgentConfig = ({ data }) =>
  apiFetch(`/api/agent/config?clinic_id=${encodeURIComponent(data.clinicId)}`, {
    method: "PATCH",
    body: data.patch,
  });

// POST /api/assistant/chat {text, history?, clinic_id?} ->
// {reply, blocked_reason, toolCalls: [{name, status}], tokens_in,
// tokens_out}. The staff-facing Clinic Assistant (read-only, answers
// from the clinic's own records). History is client-held: the page
// sends the last ≤8 turns. No LLM configured -> 503 (never a fake
// reply); a failed turn answers reply: null with a blocked_reason
// (model_error | grounding_failed | medical_refusal | no_llm).
export const assistantChat = ({ data }) =>
  apiFetch("/api/assistant/chat", {
    method: "POST",
    body: { text: data.text, history: data.history, clinic_id: data.clinicId },
  });

// POST /api/agent/simulate {phone, name, text, clinic_id} -> {paused,
// conversationId, reply, handoff, handoff_reason, grounding,
// toolCalls: [{name, status}], tokens_in, tokens_out, messages}. Runs a
// real patient-agent turn on the simulator channel (persisted: bookings
// land in Appointments, the thread in the Inbox) without any WhatsApp
// number. No LLM configured -> 503, never a fake reply.
export const simulateMessage = ({ data }) =>
  apiFetch("/api/agent/simulate", {
    method: "POST",
    body: { phone: data.phone, name: data.name, text: data.text, clinic_id: data.clinicId },
  });

// --- Agent traces (thinking viewer) -----------------------------------------
// GET /api/agent/traces?clinic_id=&limit=&offset=&conversation_id=&outcome=
// -> {traces, total, limit, offset}. Staff-only; the list masks the
// patient phone (last 4 digits) and carries no transcript.
// GET /api/agent/traces/{id}?clinic_id= -> {trace} with the full
// transcript, tool calls, decisions and timings.
export const listAgentTraces = ({ data }) => {
  const params = new URLSearchParams({ clinic_id: data.clinicId });
  if (data.limit) params.set("limit", String(data.limit));
  if (data.offset) params.set("offset", String(data.offset));
  if (data.conversationId) params.set("conversation_id", data.conversationId);
  if (data.outcome) params.set("outcome", data.outcome);
  return apiFetch(`/api/agent/traces?${params.toString()}`);
};

export const getAgentTrace = ({ data }) =>
  apiFetch(`/api/agent/traces/${data.traceId}?clinic_id=${encodeURIComponent(data.clinicId)}`);

// --- Settings — LLM key (contract §Settings — LLM key) ----------------------
// PUT /api/settings/llm-key {api_key, clinic_id?} -> {clinic_id,
// configured: true, source: "clinic", hint: "••••" + last 4 chars,
// updated_at}. The key is stored encrypted on the server; the full key
// is never returned, never logged, never displayed — only the masked
// hint ever comes back.
// GET /api/settings/llm-key/status?clinic_id= -> {clinic_id, configured,
// source: "clinic" | "environment" | "none", hint, updated_at}. `hint`
// is the masked last 4 of the STORED key only (null when the effective
// key comes from the environment — env secrets are never exposed).
// DELETE /api/settings/llm-key?clinic_id= -> {ok: true, configured:
// false}. Clears the stored key; the agent falls back to the env key.
export const getLlmKeyStatus = ({ data }) =>
  apiFetch(`/api/settings/llm-key/status${data?.clinicId ? `?clinic_id=${encodeURIComponent(data.clinicId)}` : ""}`);

export const setLlmKey = ({ data }) =>
  apiFetch("/api/settings/llm-key", {
    method: "PUT",
    body: { api_key: data.apiKey, clinic_id: data.clinicId },
  });

export const clearLlmKey = ({ data }) =>
  apiFetch(`/api/settings/llm-key${data?.clinicId ? `?clinic_id=${encodeURIComponent(data.clinicId)}` : ""}`, {
    method: "DELETE",
  });

// POST /api/jobs/run-now?clinic_id= -> {total, done, failed, skipped, retried}.
// (The cron endpoint POST /api/jobs/run takes a shared secret, not a
// Bearer token, so the dashboard never calls it.)
export const runDueJobs = ({ data }) =>
  apiFetch(`/api/jobs/run-now?clinic_id=${encodeURIComponent(data.clinicId)}`, { method: "POST" });

// seedDemoConversation is NOT ported: demo seeding has no place in the
// production API (see API-CONTRACT.md). There is no dashboard call for it.
