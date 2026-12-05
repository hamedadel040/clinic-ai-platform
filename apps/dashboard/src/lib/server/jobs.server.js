// تشغيل المهام المستحقة لعيادة واحدة — منطق مشترك بين:
//  - زر "تشغيل المهام" اليدوي في لوحة التحكم (runDueJobs في src/lib/server/agent.js)
//  - نقطة الـ cron الموقّعة src/routes/api/jobs/run.js (P0-3)
//
// إعادة المحاولة: مهمة فشلت لا تُعلَّم failed نهائيًا من أول مرة — تُعاد جدولتها
// بـ backoff (5 دقائق، ثم 30 دقيقة، ثم ساعتين) وتُعلَّم failed بس بعد 3 محاولات.
import { makeStorage, asArray } from "@/lib/core/adapters.server";
import { buildRegistry } from "@/lib/core/registry.server";
import { makeSender } from "@/lib/core/channel.server";

const MAX_ATTEMPTS = 3;
const RETRY_DELAYS_MIN = [5, 30, 120];

function retryRunAt(attempts) {
  const minutes =
    RETRY_DELAYS_MIN[Math.min(Math.max(attempts, 1) - 1, RETRY_DELAYS_MIN.length - 1)] || 120;
  return new Date(Date.now() + minutes * 60 * 1000).toISOString();
}

export async function runDueJobsForClinic({ base44, clinic }) {
  const sr = base44.asServiceRole;

  const jobs = asArray(
    await sr.entities.Job.filter(
      { clinic_id: clinic.id, status: "pending", run_at: { $lte: new Date().toISOString() } },
      { sort: "run_at", limit: 25 },
    ),
  );

  const storage = await makeStorage({ base44, clinic });
  const send = makeSender({ base44, clinic });
  const registry = buildRegistry({ base44, clinic, storage, send, turn: {} });

  let done = 0;
  let failed = 0;
  let skipped = 0;
  let retried = 0;
  for (const job of jobs) {
    const handler = registry.jobHandlers[job.type];
    if (!handler) {
      await sr.entities.Job.update(job.id, { status: "cancelled", last_error: "module_disabled" });
      skipped += 1;
      continue;
    }
    const attempts = (job.attempts || 0) + 1;
    try {
      await handler(job);
      await sr.entities.Job.update(job.id, { status: "done", attempts });
      done += 1;
    } catch (error) {
      const last_error = String(error?.message || error).slice(0, 200);
      if (attempts < MAX_ATTEMPTS) {
        await sr.entities.Job.update(job.id, {
          status: "pending",
          attempts,
          last_error,
          run_at: retryRunAt(attempts),
        });
        retried += 1;
      } else {
        await sr.entities.Job.update(job.id, { status: "failed", attempts, last_error });
        failed += 1;
      }
    }
  }

  return { total: jobs.length, done, failed, skipped, retried };
}
