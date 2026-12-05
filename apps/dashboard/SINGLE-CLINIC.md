# Single-clinic dashboard (2026-12-05)

Branch: `dashboard-single-clinic` (from main `f50e97bf`).

The dashboard used to be a multi-clinic platform: clinic switcher, a
modules/packages marketplace, a platform console for creating clinics,
a data-source (adapter) picker, and admin-only gates everywhere. Hamed
asked to specialize it for ONE clinic only and to remove everything a
clinic doesn't use, and to polish the whole thing — especially settings.

## What was removed (and why)

| Removed | Reason |
| --- | --- |
| `src/routes/_authed/modules.jsx` — Modules & package page | Module marketplace / package tiers are a platform-sales concept. A single clinic has everything on. |
| `src/routes/_authed/platform.jsx` — Platform console | Creating clinics, platform stats, audit log, webhook events. No second clinic will ever be created from this dashboard. |
| `src/routes/_authed/settings/data.jsx` — Data source page | Storage-adapter picker (embedded vs Google Sheets). The backend only has the embedded database; Sheets was already dead. The legacy `google_sheets` warning on this page is gone with it — a clinic still stored as `google_sheets` simply stays inert on the backend. |
| `src/lib/catalog.js` — module/package/adapter catalog | Replaced by display labels only (appointment statuses + sources). `MODULES`, `PACKAGES`, `PACKAGE_MAP`, `ADAPTERS`, `packageModules`, `missingCapabilities`, `topologicalOrder`, `FLOW_STEPS`, `DEFAULT_CLINIC` all deleted. |
| `src/components/app/ModuleGate.jsx`, `src/components/ModuleIcon.jsx` | Only existed to serve the modules page. |
| `src/components/ui/*` — 47 unused shadcn components | Dead weight from the old template. Only `button`, `input`, `label`, `sonner` are imported by the app and remain. |
| Clinic switcher (AppShell select + mobile select) | One clinic per dashboard — the session's first clinic is always the clinic. `ClinicContext` no longer exposes `clinics` / `setClinicId`. |
| Plan badge + modules count in the sidebar | Billing/marketplace concepts, meaningless for one clinic. |
| "المجموعة / الفرع" field + "مجموعة بفروع" size option (general settings) | Multi-branch concept. |
| "الفروع" editor (booking settings) | Multi-branch concept. Stored `branches` data on the backend is untouched — only the editor is gone. |
| "أطباء متعددين يحتاج موديول" note (booking settings) | Module-gating copy. Multiple doctors just work now. |
| `saveModules`, `createClinic`, `getPlatformStats`, `listAuditLogs`, `listJobs`, `createAppointment` in `src/lib/api.js` | Endpoints only the deleted pages (or nothing) called. The backend endpoints still exist; the dashboard just doesn't call them. |
| i18n keys `nav.modules`, `nav.platform`, `nav.platform_short`, `modules_count`, `dash.modules`, `dash.manage`, `dash.no_modules`, `dash.modules_note`, `no_clinic_admin` | Only the deleted pages used them. |

## What stayed (the clinic's daily work)

Overview dashboard, inbox, appointments, simulator, reports, settings.
Reports kept: bookings, no-show rate, bot share, LLM spend, scheduled
jobs — genuinely useful for one clinic.

## Settings rework

- Settings is now a **full-screen overlay** (`fixed inset-0`, z-50) with
  its **own sidebar on the physical LEFT side** of the screen. The outer
  shell is `dir="ltr"` so the first flex child lands on the left; all
  text inside stays RTL. On mobile the sidebar becomes a top strip with
  a horizontal section list.
- A **back button** ("رجوع للوحة") at the top of the settings sidebar
  returns to `/dashboard`.
- Sections: عام، الخدمات والمواعيد، البوت والأسئلة، واتساب، الفريق.
- Shared primitives in `src/components/app/settings/fields.jsx`
  (`SectionCard`, `SettingsHead`, `inputClass`) were restyled once —
  white cards, roomier padding, focus rings — so all five pages match.

## Bugs fixed along the way

- Overview showed the literal string `bot_paused` as the handoffs
  card hint — removed.
- Reports had a dead `Bar` component whose width math called
  `pct(total, value)` with swapped arguments — deleted (the page uses
  inline bars with the correct call).

## To bring something back

Everything removed is listed above with its reason. The backend still
has the modules/platform endpoints, so a removed page can be restored
from git history (`git log --all -- <path>`) without backend work.
