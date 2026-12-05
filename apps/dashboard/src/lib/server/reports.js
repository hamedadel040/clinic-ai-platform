import { createServerFn } from "@tanstack/react-start";
import { requireUser } from "@/lib/auth-middleware";
import { MODULE_MAP } from "@/lib/catalog";
import { asArray, isAdmin, requireClinic } from "@/lib/server/util.server";
import { dateStr } from "@/lib/core/time";

export const getReports = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const clinic = await requireClinic(base44, context.user, data.clinicId);
    const sr = base44.asServiceRole;

    const appointments = asArray(
      await sr.entities.Appointment.filter({ clinic_id: clinic.id }, { sort: "-created_date", limit: 500 }),
    );
    const total = appointments.length;
    const count = (status) => appointments.filter((a) => a.status === status).length;
    const fromBot = appointments.filter((a) => a.source === "bot").length;

    const conversations = await sr.entities.Conversation.count({ clinic_id: clinic.id });
    const messages = await sr.entities.Message.count({ clinic_id: clinic.id });
    const handoffs = await sr.entities.Conversation.count({ clinic_id: clinic.id, state: "handoff" });

    const usage = asArray(
      await sr.entities.LlmUsage.filter({ clinic_id: clinic.id, date: dateStr() }, { limit: 200 }),
    );
    const spend = usage.reduce((sum, u) => sum + (Number(u.cost_usd) || 0), 0);

    const jobs = asArray(
      await sr.entities.Job.filter({ clinic_id: clinic.id }, { sort: "-created_date", limit: 25 }),
    );

    return {
      clinic: { name: clinic.name, modules: clinic.modules || [] },
      totals: {
        appointments: total,
        confirmed: count("confirmed"),
        requested: count("requested"),
        cancelled: count("cancelled"),
        completed: count("completed"),
        noShow: count("no_show"),
        fromBot,
        noShowRate: total ? Math.round((count("no_show") / total) * 100) : 0,
        botShare: total ? Math.round((fromBot / total) * 100) : 0,
        conversations,
        messages,
        handoffs,
        spendToday: Number(spend.toFixed(4)),
        budget: Number(clinic.limits?.llm_daily_budget_usd ?? 3),
      },
      byStatus: ["requested", "confirmed", "completed", "cancelled", "no_show"].map((status) => ({
        status,
        value: count(status),
      })),
      bySource: ["bot", "staff", "form"].map((source) => ({
        source,
        value: appointments.filter((a) => a.source === source).length,
      })),
      jobs,
      modules: (clinic.modules || []).map((id) => MODULE_MAP[id]?.label || id),
    };
  });

export const getPlatformStats = createServerFn({ method: "GET" })
  .middleware([requireUser])
  .handler(async ({ context }) => {
    const base44 = context.getBase44();
    const user = context.user;
    if (!isAdmin(user)) throw new Error("لوحة المنصة لمدير المنصة فقط.");
    const sr = base44.asServiceRole;

    const clinics = asArray(await sr.entities.Clinic.list({ sort: "-created_date", limit: 50 }));
    const usage = asArray(
      await sr.entities.LlmUsage.filter({ date: dateStr() }, { sort: "-created_date", limit: 500 }),
    );
    const spend = usage.reduce((sum, u) => sum + (Number(u.cost_usd) || 0), 0);
    const auditLogs = asArray(
      await sr.entities.AuditLog.list({ sort: "-created_date", limit: 25 }),
    );
    const webhookEvents = asArray(
      await sr.entities.WebhookEvent.list({ sort: "-created_date", limit: 20 }),
    );
    const pendingJobs = await sr.entities.Job.count({ status: "pending" });

    const perClinic = [];
    for (const clinic of clinics.slice(0, 12)) {
      perClinic.push({
        id: clinic.id,
        name: clinic.name,
        plan: clinic.plan,
        modules: (clinic.modules || []).length,
        conversations: await sr.entities.Conversation.count({ clinic_id: clinic.id }),
        appointments: await sr.entities.Appointment.count({ clinic_id: clinic.id }),
        adapter: clinic.storage_adapter,
        status: clinic.status,
        size: clinic.size,
        specialty: clinic.specialty,
      });
    }

    return {
      clinics: perClinic,
      totals: {
        clinics: clinics.length,
        spendToday: Number(spend.toFixed(4)),
        pendingJobs,
        conversations: perClinic.reduce((s, c) => s + c.conversations, 0),
        appointments: perClinic.reduce((s, c) => s + c.appointments, 0),
      },
      auditLogs,
      webhookEvents,
    };
  });

export const listAuditLogs = createServerFn({ method: "POST" })
  .middleware([requireUser])
  .handler(async ({ data, context }) => {
    const base44 = context.getBase44();
    const clinic = await requireClinic(base44, context.user, data.clinicId);
    const logs = asArray(
      await base44.asServiceRole.entities.AuditLog.filter(
        { clinic_id: clinic.id },
        { sort: "-created_date", limit: 40 },
      ),
    );
    return { logs };
  });