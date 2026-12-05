import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useServerFn } from "@tanstack/react-start";
import { toast } from "sonner";
import { useClinic } from "@/components/app/ClinicContext";
import ConversationList from "@/components/app/inbox/ConversationList";
import ChatThread from "@/components/app/inbox/ChatThread";
import { getThread, listConversations, sendStaffReply, setBotPaused } from "@/lib/server/inbox";

export const Route = createFileRoute("/_authed/inbox")({
  component: InboxPage,
});

const MIN_W = 240;
const MAX_W = 440;
const DEFAULT_W = 300;

function InboxPage() {
  const { clinic } = useClinic();
  const fetchList = useServerFn(listConversations);
  const fetchThread = useServerFn(getThread);
  const reply = useServerFn(sendStaffReply);
  const toggle = useServerFn(setBotPaused);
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
    if (!activeId && conversations.length) setActiveId(conversations[0].id);
  }, [conversations, activeId]);

  const thread = useQuery({
    queryKey: ["thread", activeId],
    queryFn: () => fetchThread({ data: { clinicId: clinic.id, conversationId: activeId } }),
    enabled: !!clinic?.id && !!activeId,
  });

  const sendMutation = useMutation({
    mutationFn: () => reply({ data: { clinicId: clinic.id, conversationId: activeId, body: text } }),
    onSuccess: () => {
      setText("");
      qc.invalidateQueries({ queryKey: ["thread", activeId] });
      qc.invalidateQueries({ queryKey: ["conversations", clinic.id] });
      toast.success("اتبعتت — البوت وقف على المحادثة دي");
    },
    onError: (e) => toast.error(e?.message || "تعذّر الإرسال"),
  });

  const toggleMutation = useMutation({
    mutationFn: (paused) => toggle({ data: { clinicId: clinic.id, conversationId: activeId, paused } }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["conversations", clinic.id] });
      toast.success("تم تحديث حالة البوت");
    },
  });

  const startResize = (e) => {
    e.preventDefault();
    const rtl = document.documentElement.dir === "rtl";
    const startX = e.clientX;
    const startWidth = listWidth;
    const move = (ev) => {
      const delta = rtl ? startX - ev.clientX : ev.clientX - startX;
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
    <div
      className="flex flex-col overflow-hidden rounded-2xl border border-black/5 bg-white shadow-lift lg:h-[calc(100vh-2rem)]"
      style={{ "--lw": `${listWidth}px` }}
    >
      <div className="flex min-h-0 flex-1 flex-col lg:flex-row">
        {listOpen && (
          <div className="relative flex max-h-[42vh] min-h-0 w-full shrink-0 flex-col border-b border-black/5 lg:max-h-none lg:w-[var(--lw)] lg:border-b-0 lg:border-e">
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
              title="اسحب لتغيير العرض"
              className="absolute inset-y-0 end-0 hidden w-1.5 cursor-col-resize transition-colors hover:bg-brand/25 lg:block"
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