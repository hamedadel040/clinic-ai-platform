import { createFileRoute } from "@tanstack/react-router";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Check, Copy, Loader2, MailPlus, Send, Trash2, UserPlus, Users, X } from "lucide-react";
import { useClinic } from "@/components/app/ClinicContext";
import {
  assignStaff,
  createInvitation,
  listInvitations,
  listStaff,
  removeStaff,
  resendInvitation,
  revokeInvitation,
  updateStaffRole,
} from "@/lib/api";
import { Field, SectionCard, SettingsHead, inputClass } from "@/components/app/settings/fields";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/settings/team")({
  component: TeamSettings,
});

function TeamSettings() {
  const { isAdmin, clinic, user } = useClinic();
  const { t } = useLang();
  const qc = useQueryClient();

  // Team management is the clinic OWNER's job (or the platform
  // admin's) — managers and reception staff only see the note below.
  // The backend enforces the same rule; this is display-only.
  const canManageTeam = isAdmin || user?.role === "owner";

  const [staff, setStaff] = useState({ email: "", staffRole: "manager" });
  const [invite, setInvite] = useState({ email: "", staffRole: "reception" });
  // The last invite response, when the email did NOT go out: its
  // `invite_url` is shown so the owner can share the link by hand.
  const [inviteResult, setInviteResult] = useState(null);
  const [copied, setCopied] = useState(false);

  const staffList = useQuery({
    queryKey: ["staff", clinic?.id],
    queryFn: () => listStaff({ data: { clinicId: clinic.id } }),
    enabled: canManageTeam && !!clinic?.id,
  });

  const invitationList = useQuery({
    queryKey: ["invitations", clinic?.id],
    queryFn: () => listInvitations({ data: { clinicId: clinic.id } }),
    enabled: canManageTeam && !!clinic?.id,
  });

  const linkMutation = useMutation({
    mutationFn: () => assignStaff({ data: { ...staff, clinicId: clinic.id } }),
    onSuccess: (res) => {
      if (res.ok === false) return toast.error(res.message);
      toast.success(t("toast.staff_linked"));
      setStaff({ email: "", staffRole: "manager" });
      qc.invalidateQueries({ queryKey: ["staff", clinic.id] });
    },
    onError: (e) => toast.error(e?.message || t("toast.link_failed")),
  });

  const roleMutation = useMutation({
    mutationFn: ({ userId, staffRole }) =>
      updateStaffRole({ data: { userId, staffRole, clinicId: clinic.id } }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["staff", clinic.id] });
      toast.success(t("toast.staff_role_updated"));
    },
    onError: (e) => toast.error(e?.message || t("toast.staff_role_failed")),
  });

  const removeMutation = useMutation({
    mutationFn: (userId) => removeStaff({ data: { userId, clinicId: clinic.id } }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["staff", clinic.id] });
      toast.success(t("toast.staff_removed"));
    },
    onError: (e) => toast.error(e?.message || t("toast.staff_remove_failed")),
  });

  const inviteMutation = useMutation({
    mutationFn: () => createInvitation({ data: { ...invite, clinicId: clinic.id } }),
    onSuccess: (res) => {
      setInviteResult(res);
      setCopied(false);
      if (res.email_sent) {
        toast.success(t("toast.invite_sent"));
        setInvite({ email: "", staffRole: "reception" });
      } else {
        toast.success(t("toast.invite_created_no_mail"));
      }
      qc.invalidateQueries({ queryKey: ["invitations", clinic.id] });
    },
    onError: (e) => toast.error(e?.message || t("toast.invite_failed")),
  });

  const resendMutation = useMutation({
    mutationFn: (invitationId) => resendInvitation({ data: { invitationId } }),
    onSuccess: (res) => {
      setInviteResult(res);
      setCopied(false);
      toast.success(res.email_sent ? t("toast.invite_sent") : t("toast.invite_created_no_mail"));
      qc.invalidateQueries({ queryKey: ["invitations", clinic.id] });
    },
    onError: (e) => toast.error(e?.message || t("toast.invite_failed")),
  });

  const revokeMutation = useMutation({
    mutationFn: (invitationId) => revokeInvitation({ data: { invitationId } }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["invitations", clinic.id] });
      toast.success(t("toast.invite_revoked"));
    },
    onError: (e) => toast.error(e?.message || t("toast.invite_revoke_failed")),
  });

  const copyInviteLink = async () => {
    const link = inviteResult?.invite_url;
    if (!link) return;
    try {
      await window.navigator.clipboard.writeText(link);
      setCopied(true);
    } catch {
      toast.error(t("toast.invite_copy_failed"));
    }
  };

  if (!canManageTeam) {
    return (
      <div>
        <SettingsHead title={t("set.nav_team")} subtitle={t("set.team_subtitle")} canManage={false} />
        <SectionCard>
          <div className="flex items-center gap-2 py-6 text-[13px] text-muted-foreground">
            <Users className="h-4 w-4" />
            {t("set.team_not_allowed")}
          </div>
        </SectionCard>
      </div>
    );
  }

  const members = staffList.data || [];
  const invitations = invitationList.data?.invitations || [];

  return (
    <div>
      <SettingsHead
        title={t("set.nav_team")}
        subtitle={t("set.team_subtitle_owner", { name: clinic?.name || "" })}
      />

      <div className="grid gap-3 lg:grid-cols-2">
        <SectionCard title={t("set.team_link_title")}>
          <div className="space-y-3">
            <Field label={t("set.team_email")}>
              <input
                className={inputClass}
                dir="ltr"
                placeholder="name@clinic.com"
                value={staff.email}
                onChange={(e) => setStaff({ ...staff, email: e.target.value })}
              />
            </Field>
            <Field label={t("set.team_role")}>
              <select
                className={inputClass}
                value={staff.staffRole}
                onChange={(e) => setStaff({ ...staff, staffRole: e.target.value })}
              >
                <option value="manager">{t("set.role_manager")}</option>
                <option value="reception">{t("set.role_reception")}</option>
              </select>
            </Field>
            <p className="text-[13px] leading-6 text-muted-foreground">{t("set.team_link_hint")}</p>
            <button
              onClick={() => staff.email.trim() && linkMutation.mutate()}
              disabled={linkMutation.isPending || !staff.email.trim()}
              className="inline-flex items-center gap-2 rounded-full bg-brand px-4 py-2 text-[15px] text-primary-foreground disabled:opacity-50"
            >
              {linkMutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <UserPlus className="h-3.5 w-3.5" />}
              {t("set.team_link_btn")}
            </button>
          </div>
        </SectionCard>

        <SectionCard title={t("set.team_linked_title")}>
          <ul className="space-y-1.5">
            {members.map((s) => {
              const isSelf = user?.id === s.user_id;
              const isOwner = s.staff_role === "owner";
              const locked = isSelf || isOwner;
              return (
                <li
                  key={s.id}
                  className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-1.5 text-[15px] last:border-0"
                >
                  <span className="min-w-0">
                    <span className="block truncate font-mono text-[13px]" dir="ltr">
                      {s.email}
                    </span>
                    <span className="block text-[13px] text-muted-foreground">
                      {s.name || ""}
                      {isSelf ? ` · ${t("set.team_you")}` : ""}
                    </span>
                  </span>
                  <span className="flex shrink-0 items-center gap-1.5">
                    {locked ? (
                      <span className="text-muted-foreground">
                        {isOwner ? t("set.role_owner") : s.staff_role === "manager" ? t("set.role_manager") : t("set.role_reception")}
                      </span>
                    ) : (
                      <>
                        <select
                          className="rounded-lg border border-border bg-card px-2 py-1.5 text-[13px]"
                          value={s.staff_role}
                          disabled={roleMutation.isPending || removeMutation.isPending}
                          onChange={(e) =>
                            roleMutation.mutate({ userId: s.user_id, staffRole: e.target.value })
                          }
                        >
                          <option value="manager">{t("set.role_manager")}</option>
                          <option value="reception">{t("set.role_reception")}</option>
                        </select>
                        <button
                          onClick={() => removeMutation.mutate(s.user_id)}
                          disabled={roleMutation.isPending || removeMutation.isPending}
                          title={t("set.team_remove")}
                          aria-label={t("set.team_remove")}
                          className="grid h-8 w-8 place-items-center rounded-lg text-muted-foreground hover:bg-red-50 hover:text-red-600 disabled:opacity-50"
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      </>
                    )}
                  </span>
                </li>
              );
            })}
            {members.length === 0 && (
              <li className="py-4 text-center text-[15px] text-muted-foreground">{t("set.team_empty")}</li>
            )}
          </ul>
        </SectionCard>
      </div>

      <div className="mt-3 grid gap-3 lg:grid-cols-2">
        <SectionCard title={t("set.invite_title")} description={t("set.invite_hint")}>
          <div className="space-y-3">
            <Field label={t("set.team_email")}>
              <input
                className={inputClass}
                dir="ltr"
                placeholder="name@clinic.com"
                value={invite.email}
                onChange={(e) => setInvite({ ...invite, email: e.target.value })}
              />
            </Field>
            <Field label={t("set.team_role")}>
              <select
                className={inputClass}
                value={invite.staffRole}
                onChange={(e) => setInvite({ ...invite, staffRole: e.target.value })}
              >
                <option value="manager">{t("set.role_manager")}</option>
                <option value="reception">{t("set.role_reception")}</option>
              </select>
            </Field>
            <button
              onClick={() => invite.email.trim() && inviteMutation.mutate()}
              disabled={inviteMutation.isPending || !invite.email.trim()}
              className="inline-flex items-center gap-2 rounded-full bg-brand px-4 py-2 text-[15px] text-primary-foreground disabled:opacity-50"
            >
              {inviteMutation.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <MailPlus className="h-3.5 w-3.5" />}
              {t("set.invite_btn")}
            </button>
            {inviteResult && !inviteResult.email_sent && inviteResult.invite_url && (
              <div className="rounded-xl bg-gold-soft p-3">
                <p className="text-[13px] leading-6 text-gold-ink">{t("set.invite_no_mail")}</p>
                <div className="mt-2 flex items-center gap-2">
                  <input className={inputClass} dir="ltr" readOnly value={inviteResult.invite_url} onFocus={(e) => e.target.select()} />
                  <button
                    onClick={copyInviteLink}
                    title={t("set.invite_copy")}
                    aria-label={t("set.invite_copy")}
                    className="grid h-9 w-9 shrink-0 place-items-center rounded-full border border-border bg-card text-foreground/70 hover:bg-accent"
                  >
                    {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
                  </button>
                </div>
              </div>
            )}
            {inviteResult && inviteResult.email_sent && (
              <p className="text-[13px] leading-6 text-muted-foreground">{t("set.invite_sent_note")}</p>
            )}
          </div>
        </SectionCard>

        <SectionCard title={t("set.invite_list_title")}>
          <ul className="space-y-1.5">
            {invitations.map((inv) => (
              <li
                key={inv.id}
                className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-1.5 text-[15px] last:border-0"
              >
                <span className="min-w-0">
                  <span className="block truncate font-mono text-[13px]" dir="ltr">
                    {inv.email}
                  </span>
                  <span className="block text-[13px] text-muted-foreground">
                    {inv.staff_role === "manager" ? t("set.role_manager") : t("set.role_reception")}
                    {" · "}
                    {inv.status === "accepted"
                      ? t("set.invite_accepted")
                      : inv.status === "expired"
                        ? t("set.invite_expired")
                        : t("set.invite_pending")}
                  </span>
                </span>
                <span className="flex shrink-0 items-center gap-1">
                  {inv.status === "pending" && (
                    <button
                      onClick={() => resendMutation.mutate(inv.id)}
                      disabled={resendMutation.isPending}
                      title={t("set.invite_resend")}
                      aria-label={t("set.invite_resend")}
                      className="grid h-8 w-8 place-items-center rounded-lg text-muted-foreground hover:bg-accent hover:text-foreground disabled:opacity-50"
                    >
                      <Send className="h-4 w-4" />
                    </button>
                  )}
                  <button
                    onClick={() => revokeMutation.mutate(inv.id)}
                    disabled={revokeMutation.isPending}
                    title={t("set.invite_revoke")}
                    aria-label={t("set.invite_revoke")}
                    className="grid h-8 w-8 place-items-center rounded-lg text-muted-foreground hover:bg-red-50 hover:text-red-600 disabled:opacity-50"
                  >
                    <X className="h-4 w-4" />
                  </button>
                </span>
              </li>
            ))}
            {invitations.length === 0 && (
              <li className="py-4 text-center text-[15px] text-muted-foreground">{t("set.invite_empty")}</li>
            )}
          </ul>
        </SectionCard>
      </div>
    </div>
  );
}
