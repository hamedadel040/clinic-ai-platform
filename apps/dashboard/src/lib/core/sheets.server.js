// Google Sheets API — شيت العيادة هو مرجع المواعيد (connector: googlesheets)
const BASE = "https://sheets.googleapis.com/v4/spreadsheets";
const TAB = "Appointments";

export const COLUMNS = [
  "id",
  "patient_name",
  "patient_phone",
  "doctor_id",
  "doctor_name",
  "service_id",
  "service_name",
  "price",
  "starts_at",
  "ends_at",
  "status",
  "source",
  "notes",
  "conversation_id",
];

const RANGE = `${TAB}!A1:N`;

export async function sheetsToken(base44) {
  try {
    const { accessToken } = await base44.asServiceRole.connectors.getConnection("googlesheets");
    return accessToken || null;
  } catch {
    return null; // حساب جوجل مش مربوط
  }
}

async function call(token, path, init, attempt = 0) {
  const res = await fetch(`${BASE}/${path}`, {
    ...init,
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      ...(init?.headers || {}),
    },
  });
  // حصة جوجل للقراءة محدودة بالدقيقة — محاولة تانية بعد انتظار قصير
  if (res.status === 429 && attempt < 1) {
    await new Promise((resolve) => setTimeout(resolve, 900));
    return call(token, path, init, attempt + 1);
  }
  if (!res.ok) throw new Error(`Sheets ${res.status}: ${(await res.text()).slice(0, 160)}`);
  return res.json();
}

// كاش قصير للمواعيد عشان ما نضربش حصة القراءة في كل رسالة
const TTL_MS = 20_000;
let cache = { sheetId: null, at: 0, rows: null };

export function invalidateSheetCache(sheetId) {
  if (!sheetId || cache.sheetId === sheetId) cache = { sheetId: null, at: 0, rows: null };
}

function toRow(appt) {
  return COLUMNS.map((c) => (appt[c] === undefined || appt[c] === null ? "" : String(appt[c])));
}

function fromRow(row, index) {
  const out = { _row: index + 2 };
  COLUMNS.forEach((c, i) => {
    out[c] = row[i] === undefined || row[i] === null ? "" : row[i];
  });
  out.price = out.price === "" ? null : Number(out.price);
  return out;
}

export async function ensureHeader(token, sheetId) {
  // لو الشيت جديد ومفيش تبويب Appointments بنعمله
  const meta = await call(token, sheetId);
  const titles = (meta.sheets || []).map((s) => s.properties?.title);
  if (!titles.includes(TAB)) {
    await call(token, `${sheetId}:batchUpdate`, {
      method: "POST",
      body: JSON.stringify({ requests: [{ addSheet: { properties: { title: TAB } } }] }),
    });
  }
  const range = encodeURIComponent(`${TAB}!A1:N1`);
  const head = await call(token, `${sheetId}/values/${range}`);
  if ((head.values || []).length) return;
  await call(token, `${sheetId}/values/${encodeURIComponent(RANGE)}:append?valueInputOption=RAW`, {
    method: "POST",
    body: JSON.stringify({ values: [COLUMNS] }),
  });
}

export async function readAppointments(token, sheetId) {
  if (cache.sheetId === sheetId && cache.rows && Date.now() - cache.at < TTL_MS) return cache.rows;
  const data = await call(token, `${sheetId}/values/${encodeURIComponent(RANGE)}`);
  // نتجاهل أي صف عناوين مكرر أو صف ناقص من غير ميعاد
  const rows = (data.values || []).slice(1).filter((r) => r[0] && r[0] !== "id" && r[8]).map(fromRow);
  cache = { sheetId, at: Date.now(), rows };
  return rows;
}

export async function appendAppointment(token, sheetId, appt) {
  invalidateSheetCache(sheetId);
  await call(
    token,
    `${sheetId}/values/${encodeURIComponent(RANGE)}:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS`,
    { method: "POST", body: JSON.stringify({ values: [toRow(appt)] }) },
  );
  return appt;
}

export async function updateAppointmentRow(token, sheetId, rowNumber, appt) {
  const range = encodeURIComponent(`${TAB}!A${rowNumber}:N${rowNumber}`);
  await call(token, `${sheetId}/values/${range}?valueInputOption=RAW`, {
    method: "PUT",
    body: JSON.stringify({ values: [toRow(appt)] }),
  });
  return appt;
}

// كتابة أي تعديل على الموعد في الشيت — بيرجع false لو الموعد مش موجود هناك
export async function patchSheetAppointment(token, sheetId, id, changes) {
  const rows = await readAppointments(token, sheetId);
  const row = rows.find((r) => String(r.id) === String(id));
  if (!row) return false;
  await updateAppointmentRow(token, sheetId, row._row, { ...row, ...changes });
  invalidateSheetCache(sheetId);
  return true;
}