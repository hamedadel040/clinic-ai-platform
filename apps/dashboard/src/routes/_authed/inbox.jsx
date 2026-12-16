import { createFileRoute, useSearch } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { useClinic } from "@/components/app/ClinicContext";
import ConversationList from "@/components/app/inbox/ConversationList";
import ChatThread from "@/components/app/inbox/ChatThread";
import { getThread, listConversations, sendStaffReply, setBotPaused } from "@/lib/api";
import { useLang } from "@/lib/i18n";

export const Route = createFileRoute("/_authed/inbox")({
  component: InboxPage,
});

const MIN_W = 240;
const MAX_W = 440;
const DEFAULT_W = 300;

function InboxPage() {
  const { clinic } = useClinic();
  const { t } = useLang();
  // Deep link from the handovers page: /inbox?conversation=<id> opens
  // that thread instead of the first one. Any other entry to the inbox
  // has no such param and behaves exactly as before.
  const routeSearch = useSearch({ from: "/_authed/inbox" });
  const requestedId =
    typeof routeSearch?.conversation === "string" && routeSearch.conversation
      ? routeSearch.conversation
      : null;
  const fetchList = listConversations;
  const fetchThread = getThread;
  const reply = sendStaffReply;
  const toggle = setBotPaused;
  const qc = useQueryClient();

  const [activeId, setActiveId] = useState(null);
  const [text, setText] = useState("");
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const [listOpen, setListOpen] = useState(true);
  const [listWidth, setListWidth] = useState(DEFAULT_W);

  useEffect(() => {
    const saved = Number(window.localStorage.getItem("inbox_list_w"));
    if (saved >= MIN_W && saved <= MAX_W) setListWidth(saved);
  }, []);

  useEffect(() => {
    window.localStorage.setItem("inbox_list_w", String(listWidth));
  }, [listWidth]);

  const list = useQuery({
    queryKey: ["conversations", clinic?.id],
    queryFn: () => fetchList({ data: { clinicId: clinic.id } }),
    enabled: !!clinic?.id,
    refetchInterval: 15000,
  });

  const conversations = list.data?.conversations || [];
  const active = conversations.find((c) => c.id === activeId) || null;

  useEffect(() => {
    if (!activeId && conversations.length) {
      const requested =
        requestedId && conversations.some((c) => c.id === requestedId) ? requestedId : null;
      setActiveId(requested || conversations[0].id);
    }
  }, [conversations, activeId, requestedId]);

  // The open thread re-fetches on its own clock (every 5 s) — the
  // conversation list already polls every 15 s, but the open thread
  // had no refresh at all, so a patient's new message only appeared
  // after switching conversations. 5 s keeps the thread live without
  // hammering the server; sending a reply invalidates immediately.
  const thread = useQuery({
    queryKey: ["thread", activeId],
    queryFn: () => fetchThread({ data: { clinicId: clinic.id, conversationId: activeId } }),
    enabled: !!clinic?.id && !!activeId,
    refetchInterval: 5000,
  });

  const sendMutation = useMutation({
    mutationFn: () => reply({ data: { clinicId: clinic.id, conversationId: activeId, body: text } }),
    onSuccess: () => {
      setText("");
      qc.invalidateQueries({ queryKey: ["thread", activeId] });
      qc.invalidateQueries({ queryKey: ["conversations", clinic.id] });
      toast.success(t("toast.reply_sent"));
    },
    onError: (e) => toast.error(e?.message || t("toast.send_failed")),
  });

  const toggleMutation = useMutation({
    mutationFn: (paused) => toggle({ data: { clinicId: clinic.id, conversationId: activeId, paused } }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["conversations", clinic.id] });
      toast.success(t("toast.bot_status_updated"));
    },
  });

  // تحجيم قايمة المحادثات بالسحب — القايمة على اليسار فيزيائيًا في كل
  // اللغات (زي واتساب ويب)، فالسحب لليمين يكبّرها دائمًا.
  const startResize = (e) => {
    e.preventDefault();
    const startX = e.clientX;
    const startWidth = listWidth;
    const move = (ev) => {
      const delta = ev.clientX - startX;
      setListWidth(Math.min(MAX_W, Math.max(MIN_W, startWidth + delta)));
    };
    const stop = () => {
      window.removeEventListener("mousemove", move);
      window.removeEventListener("mouseup", stop);
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
    };
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", stop);
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
  };

  const search = query.trim().toLowerCase();
  const filtered = conversations.filter((c) => {
    const matchesQuery =
      !search ||
      [c.patient_name, c.patient_phone, c.last_preview]
        .filter(Boolean)
        .some((v) => String(v).toLowerCase().includes(search));
    const matchesFilter =
      filter === "all"
        ? true
        : filter === "paused"
          ? !!c.bot_paused
          : filter === "closed"
            ? c.state === "closed"
            : c.state !== "closed" && !c.bot_paused;
    return matchesQuery && matchesFilter;
  });

  const messages = thread.data?.messages || [];

  return (
    // WhatsApp Web layout: the conversation list sits on the PHYSICAL
    // LEFT in both languages (first flex child in LTR, row-reversed in
    // RTL), the thread fills the rest. `wa-scope` scopes the WhatsApp
    // palette + filter pills (see index.css).
    <div
      className="wa-scope flex flex-col overflow-hidden rounded-[20px] border border-[var(--wa-divider)] bg-[var(--wa-bg-panel)] shadow-[0_24px_48px_-28px_hsl(174_45%_12%/0.35)] lg:h-[calc(100vh-3.5rem)]"
      style={{ "--lw": `${listWidth}px` }}
    >
      <div className="flex min-h-0 flex-1 flex-col lg:flex-row lg:rtl:flex-row-reverse">
        {listOpen && (
          <div className="relative flex max-h-[42vh] min-h-0 w-full shrink-0 flex-col border-b border-[var(--wa-divider)] lg:max-h-none lg:w-[var(--lw)] lg:border-b-0 lg:border-r">
            <ConversationList
              conversations={filtered}
              activeId={activeId}
              onSelect={setActiveId}
              query={query}
              onQuery={setQuery}
              filter={filter}
              onFilter={setFilter}
              onCollapse={() => setListOpen(false)}
            />
            <div
              onMouseDown={startResize}
              onDoubleClick={() => setListWidth(DEFAULT_W)}
              title={t("common.drag_resize")}
              className="absolute inset-y-0 right-0 hidden w-1.5 cursor-col-resize transition-colors hover:bg-[var(--wa-green)]/30 lg:block"
            />
          </div>
        )}

        <ChatThread
          active={active}
          messages={messages}
          loading={thread.isLoading}
          text={text}
          onText={setText}
          onSend={() => text.trim() && sendMutation.mutate()}
          sending={sendMutation.isPending}
          onToggleBot={() => toggleMutation.mutate(!active.bot_paused)}
          onExpand={listOpen ? null : () => setListOpen(true)}
        />
      </div>
    </div>
  );
}