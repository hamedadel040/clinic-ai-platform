// POST /api/jobs/run — نقطة تشغيل المهام المجدولة (تذكيرات، قائمة انتظار،
// مراجعات، متابعة خطط علاج، استرجاع). P0-3: قبل هذا الملف ما كان فيه أي runner،
// والمهام كانت تشتغل بس لما موظف يضغط زر "تشغيل المهام" في لوحة التحكم.
//
// الأمان: النقطة موقّعة بسر مشترك — الهيدر x-jobs-secret لازم يساوي سر Base44
// المسمى JOBS_RUN_SECRET (يُضبط من لوحة Base44 أو بـ `base44 secrets set
// JOBS_RUN_SECRET <secret>`)، والمقارنة ثابتة الزمن. من غير السر ترجع 503،
// وبسر غلط ترجع 401. لا يوجد أي cron مدمج موثّق في Base44 نعتمد عليه، فالجدولة
// خارجية — مثال كل 5 دقائق من أي cron خارجي:
//
//   curl -X POST https://<app-domain>/api/jobs/run \
//     -H "x-jobs-secret: $JOBS_RUN_SECRET"
//
// يشغّل المهام المستحقة لكل العيادات (حد 100 عيادة لكل استدعاء)؛ اختياريًا
// ممكن تمرير {"clinic_id": "..."} في جسم JSON لتشغيل عيادة واحدة بس.
// فشل مهمة واحدة لا يوقف باقي العيادات، وإعادة المحاولة/backoff في
// src/lib/server/jobs.server.js.
import { createFileRoute } from "@tanstack/react-router";
import { secrets } from "base44:runtime";
import { createClientFromRequest } from "@base44/sdk";
import { asArray } from "@/lib/core/adapters.server";
import { runDueJobsForClinic } from "@/lib/server/jobs.server";

function secretsEqual(a, b) {
  if (!a || !b || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export const Route = createFileRoute("/api/jobs/run")({
  server: {
    handlers: {
      POST: async ({ request }) => {
        const expected = secrets.get("JOBS_RUN_SECRET");
        if (!expected) {
          return Response.json({ error: "JOBS_RUN_SECRET غير مضبوط في الأسرار" }, { status: 503 });
        }
        if (!secretsEqual(request.headers.get("x-jobs-secret"), expected)) {
          return Response.json({ error: "unauthorized" }, { status: 401 });
        }

        let onlyClinicId = null;
        try {
          const body = await request.json();
          onlyClinicId = body?.clinic_id || null;
        } catch {
          // جسم فاضي أو مش JSON — شغّل كل العيادات
        }

        const base44 = createClientFromRequest(request);
        const sr = base44.asServiceRole;
        const clinics = onlyClinicId
          ? [await sr.entities.Clinic.get(onlyClinicId).catch(() => null)].filter(Boolean)
          : asArray(await sr.entities.Clinic.list({ sort: "-created_date", limit: 100 }));

        const results = [];
        for (const clinic of clinics) {
          try {
            const summary = await runDueJobsForClinic({ base44, clinic });
            results.push({ clinic_id: clinic.id, ...summary });
          } catch (error) {
            results.push({
              clinic_id: clinic.id,
              error: String(error?.message || error).slice(0, 200),
            });
          }
        }

        return Response.json({ ok: true, clinics: results.length, results });
      },
    },
  },
});
