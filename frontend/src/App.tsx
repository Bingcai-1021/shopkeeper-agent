import { BarChart3, History, Leaf, Menu, MessageSquare, MessageSquarePlus } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Composer } from "./components/Composer";
import { EmptyState } from "./components/EmptyState";
import { MessageBubble } from "./components/MessageBubble";
import { cn } from "./lib/format";
import { useConversationWorkspace } from "./lib/useConversationWorkspace";

const examples = [
  "查 2018 年上半年每月的商品销售额",
  "查 2018 年上半年各州的订单数",
];

const activityDate = new Intl.DateTimeFormat("zh-CN", {
  month: "numeric", day: "numeric",
});

export default function App() {
  const workspace = useConversationWorkspace();
  const {
    activeId, conversations, view, isCreating, isRestoring, listStatus,
    newConversation, selectConversation, submit, setDraft, stop, isRunning,
    retryHistory, retryList,
  } = workspace;
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const title = conversations.find((conversation) => conversation.id === activeId)?.title;
  const canSubmit = Boolean(view.draft.trim()) && !view.isStreaming
    && (activeId ? view.revision !== null : !isCreating);

  useEffect(() => {
    const container = scrollRef.current;
    if (container) container.scrollTop = container.scrollHeight;
  }, [activeId, view.messages]);

  return (
    <div className="h-dvh overflow-hidden bg-parchment text-ink">
      <div className="pointer-events-none fixed inset-0 bg-[linear-gradient(90deg,rgba(32,32,29,0.045)_1px,transparent_1px),linear-gradient(rgba(32,32,29,0.035)_1px,transparent_1px)] bg-[size:48px_48px]" />
      <div className="pointer-events-none fixed inset-0 grain" />

      <div className="relative grid h-full min-h-0 overflow-hidden lg:grid-cols-[300px_minmax(0,1fr)]">
        {sidebarOpen && (
          <button
            type="button"
            className="absolute inset-0 z-10 bg-ink/25 lg:hidden"
            aria-label="关闭会话列表"
            onClick={() => setSidebarOpen(false)}
          />
        )}
        <aside
          id="conversation-sidebar"
          aria-label="会话列表"
          className={cn(
            "absolute inset-y-0 left-0 z-20 min-h-0 w-[min(85vw,300px)] flex-col border-r border-ink/10 bg-[#efe6d8] lg:static lg:z-auto lg:flex lg:w-auto lg:bg-[#efe6d8]/85 lg:backdrop-blur",
            sidebarOpen ? "flex" : "hidden",
          )}
          onKeyDown={(event) => { if (event.key === "Escape") setSidebarOpen(false); }}
        >
          <div className="flex items-center gap-3 border-b border-ink/10 px-5 py-5">
            <div className="grid h-10 w-10 shrink-0 place-items-center bg-ink text-parchment">
              <BarChart3 className="h-5 w-5" aria-hidden="true" />
            </div>
            <div className="text-base font-semibold">电商问数</div>
          </div>

          <div className="px-4 pb-4 pt-5">
            <button
              type="button"
              disabled={isCreating}
              onClick={() => { newConversation(); setSidebarOpen(false); }}
              className="flex h-11 w-full items-center justify-center gap-2 bg-ink text-sm font-semibold text-parchment transition hover:bg-soot disabled:opacity-45"
            >
              <MessageSquarePlus className="h-4 w-4" aria-hidden="true" />
              新会话
            </button>
          </div>

          <nav aria-label="已保存会话" className="min-h-0 flex-1 overflow-y-auto px-3 pb-4">
            <h2 className="mb-2 flex items-center gap-2 px-2 text-xs font-semibold text-ink/55">
              <History className="h-3.5 w-3.5" aria-hidden="true" />
              会话
            </h2>
            {listStatus === "loading" && conversations.length === 0 && (
              <p role="status" className="px-2 py-3 text-sm text-ink/55">正在加载会话…</p>
            )}
            {listStatus === "ready" && conversations.length === 0 && (
              <p className="px-2 py-3 text-sm text-ink/55">还没有已保存的会话</p>
            )}
            {listStatus === "error" && (
              <p className="px-2 py-2 text-sm text-tomato">
                会话列表加载失败
                <button type="button" onClick={retryList} className="ml-2 underline">重试</button>
              </p>
            )}
            <ul className="space-y-1">
              {conversations.map((conversation) => {
                const isActive = conversation.id === activeId;
                const running = isRunning(conversation.id);
                const label = conversation.title || "新会话";
                return (
                  <li key={conversation.id}>
                    <button
                      type="button"
                      aria-current={isActive ? "page" : undefined}
                      title={label}
                      onClick={() => {
                        if (isActive && view.revision === null && view.error) retryHistory();
                        selectConversation(conversation.id);
                        setSidebarOpen(false);
                      }}
                      className={cn(
                        "flex w-full items-center gap-2.5 rounded border border-transparent px-2.5 py-2 text-left text-sm outline-none transition focus-visible:ring-2 focus-visible:ring-moss/45",
                        isActive ? "border-moss/25 bg-moss/10 font-medium text-moss" : "text-ink/75 hover:bg-white/60",
                      )}
                    >
                      <MessageSquare className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                      <span className="min-w-0 flex-1 truncate">{label}</span>
                      {running ? (
                        <span className="shrink-0 text-[11px] text-moss">查询中</span>
                      ) : conversation.updated_at && (
                        <span className="shrink-0 text-[11px] text-ink/55">
                          {activityDate.format(new Date(conversation.updated_at))}
                        </span>
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
          </nav>
        </aside>

        <main className="flex min-h-0 min-w-0 flex-col overflow-hidden">
          <header className="flex h-16 shrink-0 items-center gap-3 border-b border-ink/10 bg-parchment/88 px-4 backdrop-blur lg:px-6">
            <button
              type="button"
              aria-label="打开会话列表"
              aria-controls="conversation-sidebar"
              aria-expanded={sidebarOpen}
              className="grid h-9 w-9 shrink-0 place-items-center rounded text-ink/65 hover:bg-ink/5 lg:hidden"
              onClick={() => setSidebarOpen(!sidebarOpen)}
            >
              <Menu className="h-5 w-5" aria-hidden="true" />
            </button>
            <p className="min-w-0 truncate text-sm font-semibold">{title || "新会话"}</p>
          </header>

          {view.error && (
            <div role="status" className="mx-4 mt-3 rounded border border-tomato/30 px-3 py-2 text-sm text-tomato">
              {view.error}
              {activeId && view.revision === null && (
                <button type="button" onClick={retryHistory} className="ml-2 underline">重试</button>
              )}
            </div>
          )}
          <div ref={scrollRef} className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
            {isRestoring ? (
              <p role="status" className="mx-auto max-w-6xl px-4 py-6 text-sm text-ink/55">正在恢复会话…</p>
            ) : view.messages.length === 0 ? (
              <EmptyState examples={examples} onUseExample={setDraft} />
            ) : (
              <div className="mx-auto flex max-w-6xl flex-col gap-6 px-4 py-6 lg:px-8">
                {view.messages.map((message) => (
                  <MessageBubble key={message.id} message={message} conversationId={activeId} />
                ))}
              </div>
            )}
          </div>

          <div className="border-t border-ink/10 bg-[#efe6d8]/45 px-4 py-2 text-center text-xs text-ink/55">
            <span className="inline-flex items-center gap-2">
              <Leaf className="h-3.5 w-3.5 text-moss" aria-hidden="true" />
              {view.isStreaming ? "运行中" : isRestoring ? "恢复会话中" : isCreating ? "正在新建会话" : "就绪"}
            </span>
          </div>
          <Composer
            value={view.draft}
            disabled={!canSubmit}
            isStreaming={view.isStreaming}
            onChange={setDraft}
            onSubmit={() => void submit()}
            onStop={stop}
          />
        </main>
      </div>
    </div>
  );
}
