// أدوات الوقت — الرياض UTC+3 بدون توقيت صيفي.
import { tStatic } from "@/lib/i18n";
export const TZ = "Asia/Riyadh";
export const TZ_OFFSET = "+03:00";
const SHIFT = 3 * 3600 * 1000;

export const DAY_NAMES = ["الأحد", "الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت"];

// Same JS index order as DAY_NAMES (Sunday = 0).
export const DAY_NAMES_EN = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

export function dateStr(d = new Date()) {
  return new Date(d.getTime() + SHIFT).toISOString().slice(0, 10);
}

export function nowLabel(d = new Date()) {
  const s = new Date(d.getTime() + SHIFT);
  return `${s.toISOString().slice(0, 10)} ${s.toISOString().slice(11, 16)}`;
}

export function weekdayOf(date) {
  return new Date(`${date}T12:00:00Z`).getUTCDay();
}

export function isoAt(date, time) {
  return `${date}T${time.length === 5 ? `${time}:00` : time}${TZ_OFFSET}`;
}

// Split an ISO instant into the clinic-local [date, time] ("YYYY-MM-DD",
// "HH:MM"). The backend serializes datetimes UTC-aware, so a raw slice
// would read as UTC — three hours behind clinic time.
export function localDateTime(iso) {
  if (!iso) return ["", ""];
  const s = new Date(new Date(iso).getTime() + SHIFT).toISOString();
  return [s.slice(0, 10), s.slice(11, 16)];
}

// Shift an ISO instant by `minutes` and return it in clinic-local form
// ("YYYY-MM-DDTHH:MM:SS+03:00").
export function shiftIsoMinutes(iso, minutes) {
  const ms = new Date(iso).getTime() + minutes * 60 * 1000;
  return new Date(ms + SHIFT).toISOString().slice(0, 19) + TZ_OFFSET;
}

export function toMinutes(t) {
  const [h, m] = String(t || "00:00").split(":").map(Number);
  return h * 60 + (m || 0);
}

export function fromMinutes(m) {
  return `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
}

export function isPast(date, time, now = new Date()) {
  const today = dateStr(now);
  if (date > today) return false;
  if (date < today) return true;
  const nowMin = toMinutes(new Date(now.getTime() + SHIFT).toISOString().slice(11, 16));
  return toMinutes(time) <= nowMin;
}

export function timeLabel(iso) {
  if (!iso) return tStatic("time.no_time");
  return String(iso).slice(11, 16);
}

export function dateLabel(iso) {
  if (!iso) return "";
  return String(iso).slice(0, 10);
}

export function addDays(date, n) {
  const d = new Date(`${date}T12:00:00Z`);
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}