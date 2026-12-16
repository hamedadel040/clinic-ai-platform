// Single-clinic dashboard: no module catalog, no packages, no adapters.
// The old multi-clinic platform had a module/package marketplace
// (MODULES, PACKAGES, ADAPTERS, packageModules, missingCapabilities) —
// deleted 2026-12-05 when the dashboard was specialized for one clinic:
// every feature is simply on. What remains here are the display labels
// the appointments/reports/overview pages use.

export const STATUS_LABELS = {
  requested: "طلب جديد",
  confirmed: "مؤكد",
  cancelled: "ملغي",
  completed: "تمت الزيارة",
  no_show: "لم يحضر",
};

export const APPOINTMENT_SOURCES = { bot: "الايجنت الذكي", staff: "موظف", form: "نموذج" };

export const APPOINTMENT_SOURCES_EN = { bot: "AI agent", staff: "Staff", form: "Form" };

export const STATUS_LABELS_EN = {
  requested: "Requested",
  confirmed: "Confirmed",
  cancelled: "Cancelled",
  completed: "Completed",
  no_show: "No-show",
};
