// Desktop bridge — Clinic Agent (Tauri 2) integration.
//
// ONE integration file for the desktop shell. Everything in here is gated
// behind `isDesktop()`: on the web it returns null / no-ops, so web users
// see zero change. The bridge talks to the Rust side (apps/desktop) through
// `window.__TAURI__` — no new npm dependency.
//
// What it provides:
// - `isDesktop()` / `useDesktopOnline()` — Tauri detection + online state.
// - `DesktopStatusPill` — online/offline, pending count, last sync,
//   conflicts (with acknowledge) and a "sync now" button. Rendered in
//   AppShell; renders null on the web.
// - `DesktopOfflineNotice` — the honest offline boundary for the agent
//   ("offline — the agent answers when you're back online", Arabic MSA)
//   and for the assistant, which needs a connection.
// - `tryDesktopFallback(method, path, body)` — used by apiFetch's
//   network-error path only: reads come from the local SQLite store,
//   supported writes are applied locally + queued in the outbox.
//   Anything the store cannot answer returns `undefined` and the
//   original error is rethrown. The AI agent / assistant is NEVER faked:
//   it throws a clear offline error instead.

import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { getToken, API_URL } from "@/lib/api";

// --- Tauri detection + invoke (no @tauri-apps/api dependency) -------------

export function isDesktop() {
  if (typeof window === "undefined") return false;
  return Boolean(window.__TAURI__?.core?.invoke || window.__TAURI_INTERNALS__?.invoke);
}

function tauriInvoke(cmd, args) {
  const core = window.__TAURI__?.core;
  if (core?.invoke) return core.invoke(cmd, args);
  const internals = window.__TAURI_INTERNALS__;
  if (internals?.invoke) return internals.invoke(cmd, args);
  return Promise.reject(new Error("not running in the desktop app"));
}

export function desktopInvoke(cmd, args) {
  if (!isDesktop()) return Promise.reject(new Error("not running in the desktop app"));
  return tauriInvoke(cmd, args);
}

// --- strings (Arabic MSA first; English when the page is English) ---------
// Kept here, not in i18n.jsx, so the desktop integration stays one file.

function isEnglish() {
  try {
    return document.documentElement.lang === "en";
  } catch {
    return false;
  }
}

const STR = {
  online: { ar: "متصل", en: "Online" },
  offline: { ar: "غير متصل", en: "Offline" },
  pending: { ar: "عنصر بانتظار المزامنة", en: "item pending sync" },
  pendingPlural: { ar: "عناصر بانتظار المزامنة", en: "items pending sync" },
  lastSync: { ar: "آخر مزامنة", en: "Last sync" },
  never: { ar: "لم تتم مزامنة بعد", en: "Never synced" },
  syncNow: { ar: "مزامنة الآن", en: "Sync now" },
  syncing: { ar: "جارٍ المزامنة…", en: "Syncing…" },
  conflictsTitle: { ar: "تعارضات تحتاج انتباهك", en: "Conflicts need your attention" },
  ack: { ar: "تمت المعالجة", en: "Acknowledged" },
  agentOffline: {
    ar: "أنت غير متصل بالإنترنت — الايجنت الذكي يجيب عند عودة الاتصال، ولا يرسل أي رد الآن.",
    en: "You're offline — the AI agent answers when you're back online, and sends no reply now.",
  },
  assistantOffline: {
    ar: "المساعد يحتاج إلى اتصال بالإنترنت — لا يعمل دون اتصال، ولا يُرسَل أي رد وهمي.",
    en: "The assistant needs an internet connection — it doesn't work offline, and no fake reply is sent.",
  },
  offlineError: {
    ar: "لا يوجد اتصال بالإنترنت — أُنجز العمل محليًا وسيُزامَن عند عودة الاتصال.",
    en: "No internet connection — the work was saved locally and will sync when you're back online.",
  },
};

function s(key) {
  const entry = STR[key];
  return entry ? entry[isEnglish() ? "en" : "ar"] : key;
}

function fmtTime(iso) {
  if (!iso) return s("never");
  try {
    return new Date(iso).toLocaleTimeString(isEnglish() ? "en-GB" : "ar", {
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return s("never");
  }
}

// --- online state + sync ----------------------------------------------------

export function useDesktopOnline() {
  const [online, setOnline] = useState(() =>
    typeof navigator === "undefined" ? true : navigator.onLine,
  );
  const [status, setStatus] = useState(null);
  const qc = useQueryClient();
  const syncingRef = useRef(false);

  const refreshStatus = useCallback(() => {
    if (!isDesktop()) return Promise.resolve(null);
    return tauriInvoke("desktop_status", {})
      .then((st) => {
        setStatus(st);
        return st;
      })
      .catch(() => null);
  }, []);

  const syncNow = useCallback(async () => {
    if (!isDesktop() || syncingRef.current) return null;
    const token = getToken();
    if (!token) return null; // never sync without a session
    syncingRef.current = true;
    try {
      const report = await tauriInvoke("desktop_sync_now", { apiUrl: API_URL, token });
      await refreshStatus();
      if (report?.online) qc.invalidateQueries();
      return report;
    } catch {
      return null;
    } finally {
      syncingRef.current = false;
    }
  }, [qc, refreshStatus]);

  useEffect(() => {
    if (!isDesktop()) return undefined;
    const onOnline = () => {
      setOnline(true);
      syncNow();
    };
    const onOffline = () => setOnline(false);
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);
    refreshStatus();
    // One sync shortly after launch when online (cheap; keeps the local
    // store fresh). The status poll below keeps the pill honest.
    const boot = setTimeout(() => {
      if (navigator.onLine) syncNow();
    }, 2000);
    const poll = setInterval(refreshStatus, 15000);
    return () => {
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
      clearTimeout(boot);
      clearInterval(poll);
    };
  }, [refreshStatus, syncNow]);

  return { isDesktop: isDesktop(), online, status, syncNow, refreshStatus };
}

// --- status pill (AppShell) -------------------------------------------------

export function DesktopStatusPill({ collapsed }) {
  const { isDesktop: desktop, online, status, syncNow, refreshStatus } = useDesktopOnline();
  const [open, setOpen] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const qc = useQueryClient();
  if (!desktop) return null;

  const pending = status?.pending_count ?? 0;
  const conflicts = status?.conflicts ?? [];
  const showOnline = online && status?.online !== false;

  const runSync = async () => {
    setSyncing(true);
    await syncNow();
    qc.invalidateQueries();
    setSyncing(false);
  };

  const ack = async (id) => {
    await tauriInvoke("desktop_ack_conflict", { id }).catch(() => {});
    await refreshStatus();
  };

  return (
    <div className="mb-2 rounded-2xl border border-white/10 bg-white/[0.06] p-3">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2 text-start"
        title={s("lastSync") + ": " + fmtTime(status?.last_sync_at)}
      >
        <span
          className={`h-2 w-2 shrink-0 rounded-full ${showOnline ? "bg-brand" : "bg-destructive"}`}
        />
        {!collapsed && (
          <>
            <span className="min-w-0 flex-1 truncate text-[13px] font-medium">
              {showOnline ? s("online") : s("offline")}
              {pending > 0 ? ` · ${pending} ${pending === 1 ? s("pending") : s("pendingPlural")}` : ""}
            </span>
            {conflicts.length > 0 && (
              <span className="grid h-[18px] min-w-[18px] shrink-0 place-items-center rounded-full bg-gold px-1 text-[11px] font-bold text-[hsl(32_62%_20%)]">
                {conflicts.length}
              </span>
            )}
          </>
        )}
      </button>
      {open && !collapsed && (
        <div className="mt-2 space-y-2 border-t border-border pt-2 text-[13px] leading-6 text-muted-foreground">
          <div>
            {s("lastSync")}: {fmtTime(status?.last_sync_at)}
          </div>
          <button
            type="button"
            onClick={runSync}
            disabled={syncing || !online}
            className="w-full rounded-full border border-border px-3 py-1 text-[13px] text-foreground/80 disabled:opacity-40"
          >
            {syncing ? s("syncing") : s("syncNow")}
          </button>
          {conflicts.length > 0 && (
            <div>
              <div className="font-medium text-foreground">{s("conflictsTitle")}</div>
              <ul className="mt-1 space-y-2">
                {conflicts.map((c) => (
                  <li key={c.id} className="rounded-lg bg-muted/70 p-2">
                    <div className="text-foreground/90">{c.summary}</div>
                    <button
                      type="button"
                      onClick={() => ack(c.id)}
                      className="mt-1 rounded-full border border-border px-2 py-0.5 text-[12px] text-foreground/80"
                    >
                      {s("ack")}
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// --- offline boundary notice (agent page + assistant) -----------------------

export function DesktopOfflineNotice({ kind }) {
  const { isDesktop: desktop, online } = useDesktopOnline();
  if (!desktop || online) return null;
  return (
    <div className="rounded-2xl border border-gold/30 bg-gold-soft p-4 text-[15px] leading-7 text-gold-ink">
      {kind === "assistant" ? s("assistantOffline") : s("agentOffline")}
    </div>
  );
}

// --- offline fallback for apiFetch (network errors only) --------------------
//
// `undefined` = "the local store cannot answer this" — api.js rethrows
// the original error. Never returns fake agent/assistant output.

function parseQuery(path) {
  const idx = path.indexOf("?");
  return new URLSearchParams(idx === -1 ? "" : path.slice(idx + 1));
}

// The server derives the clinic from the auth token, so offline creates
// carry no clinic id in the body — resolve it from the cached session.
let cachedClinicId = null;
async function resolveClinicId() {
  if (cachedClinicId) return cachedClinicId;
  try {
    const session = await tauriInvoke("desktop_get_session", {});
    cachedClinicId = session?.clinics?.[0]?.id || null;
  } catch {
    cachedClinicId = null;
  }
  return cachedClinicId;
}

export async function tryDesktopFallback(method, path, body) {
  if (!isDesktop()) return undefined;
  const clean = path.split("?")[0];
  const q = parseQuery(path);

  // The agent / assistant need the internet (LLM). Never fake a reply:
  // surface a clear offline error instead.
  if (clean === "/api/assistant/chat") {
    const err = new Error(s("assistantOffline"));
    err.status = 0;
    throw err;
  }
  // Auth needs the server too.
  if (clean.startsWith("/api/auth/")) return undefined;

  try {
    if (method === "GET" && clean === "/api/session") {
      return await tauriInvoke("desktop_get_session", {});
    }
    if (method === "GET" && clean === "/api/appointments") {
      const clinicId = q.get("clinic_id") || "";
      const date = q.get("date");
      // The calendar always asks for one day. Range reads (no `date`)
      // have no honest local answer — let the original error surface
      // rather than returning the wrong days.
      if (!date) return undefined;
      return await tauriInvoke("desktop_get_appointments", { date, clinicId });
    }
    if (method === "GET" && clean === "/api/conversations") {
      return await tauriInvoke("desktop_list_conversations", { clinicId: q.get("clinic_id") || "" });
    }
    const thread = clean.match(/^\/api\/conversations\/([^/]+)\/messages$/);
    if (method === "GET" && thread) {
      return await tauriInvoke("desktop_get_messages", { conversationId: thread[1] });
    }
    if (method === "GET" && clean === "/api/patients") {
      return await tauriInvoke("desktop_list_patients", {
        clinicId: q.get("clinic_id") || "",
        q: q.get("q") || null,
      });
    }
    const services = clean.match(/^\/api\/clinics\/([^/]+)\/services$/);
    if (method === "GET" && services) {
      return await tauriInvoke("desktop_list_services", { clinicId: services[1] });
    }
    const clinic = clean.match(/^\/api\/clinics\/([^/]+)$/);
    if (method === "GET" && clinic) {
      return await tauriInvoke("desktop_get_clinic", { clinicId: clinic[1] });
    }
    if (method === "GET" && clean === "/api/agent/config") {
      return await tauriInvoke("desktop_get_agent_config", {});
    }
    if (method === "GET" && clean === "/api/reports") {
      return await tauriInvoke("desktop_get_reports", {});
    }

    // --- offline writes: applied locally now, queued for the push -------
    if (method === "POST" && clean === "/api/appointments") {
      const clinicId = (await resolveClinicId()) || "";
      return await tauriInvoke("desktop_create_appointment", {
        clinicId,
        body: body || {},
      });
    }
    const appt = clean.match(/^\/api\/appointments\/([^/]+)$/);
    if (method === "PATCH" && appt) {
      return await tauriInvoke("desktop_update_appointment", { id: appt[1], patch: body || {} });
    }
    const resched = clean.match(/^\/api\/appointments\/([^/]+)\/reschedule$/);
    if (method === "POST" && resched) {
      return await tauriInvoke("desktop_reschedule_appointment", { id: resched[1], body: body || {} });
    }
    if (method === "POST" && clean === "/api/patients") {
      const clinicId = (await resolveClinicId()) || "";
      return await tauriInvoke("desktop_create_patient", {
        clinicId,
        body: body || {},
      });
    }
    if (method === "POST" && thread) {
      const res = await tauriInvoke("desktop_send_staff_reply", {
        conversationId: thread[1],
        body: body?.body || "",
      });
      return res;
    }
    const paused = clean.match(/^\/api\/conversations\/([^/]+)\/bot-paused$/);
    if (method === "POST" && paused) {
      return await tauriInvoke("desktop_set_bot_paused", {
        conversationId: paused[1],
        paused: Boolean(body?.paused),
      });
    }
    if (method === "PATCH" && clinic) {
      return await tauriInvoke("desktop_update_clinic", {
        clinicId: clinic[1],
        patch: body?.patch || body || {},
      });
    }
    if (method === "PATCH" && clean === "/api/agent/config") {
      return await tauriInvoke("desktop_update_agent_config", {
        clinicId: q.get("clinic_id") || "",
        patch: body || {},
      });
    }
  } catch (e) {
    // A local-store miss (e.g. "not synced yet") is not an offline
    // success — let the original network error surface instead, except
    // for the agent error above, which must stay visible.
    if (e?.status === 0) throw e;
    return undefined;
  }
  return undefined;
}
