// أدوات الوقت — كل الأوقات المعروضة بتوقيت العيادة (من إعداداتها،
// والافتراضي الرياض). الباك إند يرسل كل التواريخ UTC-aware، فأي
// slice مباشر على النص كان يعرض توقيت UTC — متأخر 3 ساعات عن الرياض.
// كل الدوال هنا تأخذ `tz` اختيارياً (اسم IANA مثل Asia/Riyadh) وتحوّل
// عبر Intl.DateTimeFormat، فيتعامل صح مع المناطق المختلفة والتوقيت
// الصيفي (مثل Africa/Cairo) بدل إزاحة ثابتة.
import { tStatic } from "@/lib/i18n";
export const TZ = "Asia/Riyadh";
export const TZ_OFFSET = "+03:00";

// أجزاء التاريخ/الوقت لِلحظة ما في منطقة `tz` (سنة/شهر/يوم/ساعة/دقيقة).
// أي اسم منطقة غير صالح يرجع للافتراضي بدل أن يرمي استثناءً.
function tzParts(date, tz = TZ) {
  let zone = tz || TZ;
  try {
    new Intl.DateTimeFormat("en", { timeZone: zone });
  } catch {
    zone = TZ;
  }
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: zone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(date);
  const get = (type) => parts.find((p) => p.type === type)?.value;
  let hour = Number(get("hour"));
  if (hour === 24) hour = 0; // بعض المحركات تعرض منتصف الليل 24 مع h23
  return {
    year: get("year"),
    month: get("month"),
    day: get("day"),
    hour: String(hour).padStart(2, "0"),
    minute: get("minute"),
  };
}

// إزاحة المنطقة `tz` عند اللحظة `instant` (مللي ثانية) بالدقائق،
// مثلاً +180 للرياض و+240 لدبي.
function tzOffsetMinutes(instant, tz = TZ) {
  const p = tzParts(new Date(instant), tz);
  const asUTC = Date.UTC(Number(p.year), Number(p.month) - 1, Number(p.day), Number(p.hour), Number(p.minute));
  return Math.round((asUTC - instant) / 60000);
}

function offsetStr(instant, tz = TZ) {
  const off = tzOffsetMinutes(instant, tz);
  const sign = off >= 0 ? "+" : "-";
  const abs = Math.abs(off);
  return `${sign}${String(Math.floor(abs / 60)).padStart(2, "0")}:${String(abs % 60).padStart(2, "0")}`;
}

export const DAY_NAMES = ["الأحد", "الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت"];

// Same JS index order as DAY_NAMES (Sunday = 0).
export const DAY_NAMES_EN = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

// تاريخ اليوم بتوقيت العيادة ("YYYY-MM-DD").
export function dateStr(d = new Date(), tz = TZ) {
  const p = tzParts(new Date(d), tz);
  return `${p.year}-${p.month}-${p.day}`;
}

export function nowLabel(d = new Date(), tz = TZ) {
  const p = tzParts(new Date(d), tz);
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`;
}

export function weekdayOf(date) {
  return new Date(`${date}T12:00:00Z`).getUTCDay();
}

// وقت جدار محلي (تاريخ + "HH:MM") إلى ISO مع إزاحة المنطقة الصحيحة
// عند ذلك التاريخ (تمريرة تصحيح واحدة لتغطية التوقيت الصيفي).
export function isoAt(date, time, tz = TZ) {
  const t = time.length === 5 ? `${time}:00` : time;
  const wallAsUTC = Date.parse(`${date}T${t}Z`);
  let instant = wallAsUTC - tzOffsetMinutes(wallAsUTC, tz) * 60000;
  instant = wallAsUTC - tzOffsetMinutes(instant, tz) * 60000;
  return `${date}T${t}${offsetStr(instant, tz)}`;
}

// Split an ISO instant into the clinic-local [date, time] ("YYYY-MM-DD",
// "HH:MM"). The backend serializes datetimes UTC-aware, so a raw slice
// would read as UTC — three hours behind clinic time.
export function localDateTime(iso, tz = TZ) {
  if (!iso) return ["", ""];
  const p = tzParts(new Date(iso), tz);
  return [`${p.year}-${p.month}-${p.day}`, `${p.hour}:${p.minute}`];
}

// Shift an ISO instant by `minutes` and return it in clinic-local form
// ("YYYY-MM-DDTHH:MM:SS+03:00").
export function shiftIsoMinutes(iso, minutes, tz = TZ) {
  const ms = new Date(iso).getTime() + minutes * 60 * 1000;
  const p = tzParts(new Date(ms), tz);
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}:00${offsetStr(ms, tz)}`;
}

export function toMinutes(t) {
  const [h, m] = String(t || "00:00").split(":").map(Number);
  return h * 60 + (m || 0);
}

export function fromMinutes(m) {
  return `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
}

export function isPast(date, time, now = new Date(), tz = TZ) {
  const today = dateStr(now, tz);
  if (date > today) return false;
  if (date < today) return true;
  const p = tzParts(new Date(now), tz);
  const nowMin = toMinutes(`${p.hour}:${p.minute}`);
  return toMinutes(time) <= nowMin;
}

// وقت العرض بتوقيت العيادة ("HH:MM") — لا slice خام على نص UTC.
export function timeLabel(iso, tz = TZ) {
  if (!iso) return tStatic("time.no_time");
  return localDateTime(iso, tz)[1];
}

// تاريخ العرض بتوقيت العيادة ("YYYY-MM-DD").
export function dateLabel(iso, tz = TZ) {
  if (!iso) return "";
  return localDateTime(iso, tz)[0];
}

export function addDays(date, n) {
  const d = new Date(`${date}T12:00:00Z`);
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}
