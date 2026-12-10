/**
 * 前端应用主组件
 * 负责聊天会话状态、SSE 事件消费和整体页面布局
 */
import {
  Activity,
  BarChart3,
  Eraser,
  History,
  Leaf,
  MessageSquarePlus,
  Server,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Composer } from "./components/Composer";
import { EmptyState } from "./components/EmptyState";
import { MessageBubble } from "./components/MessageBubble";
import { AgentHttpError, createConversation, getConversation, streamQuery, streamTurn } from "./lib/agentApi";
import { cn, summarizeResult } from "./lib/format";
import type { AgentEvent, ChatMessage, Conversation, StepState, TurnOutcome } from "./types/agent";

const singleExamples = [
  "2018 年上半年，巴西圣保罗州已送达订单的商品销售额最高的五个品类是什么？",
  "2018 年上半年，各州已送达订单的送达超期率是多少？只看至少 100 笔可比较订单的州",
  "2017 年首次下单并送达的买家，有多少在首次下单后的 90 天内复购？",
  "统计 2018 年上半年已送达订单的商品销售额、运费和实付金额",
];

const conversationExamples = [
  "查 2018 年上半年每月的商品销售额",
  "查 2018 年上半年各州的订单数",
];
const ConversationStorageKey = "shopkeeper.activeConversation";
const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || "Vite /api proxy";

function makeId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

function upsertStep(steps: StepState[] = [], event: Extract<AgentEvent, { type: "progress" }>) {
  const next = steps.filter((item) => item.step !== event.step);
  next.push({
    step: event.step,
    status: event.status,
    updatedAt: Date.now(),
  });
  return next;
}

function outcomeMessage(message: ChatMessage, outcome: TurnOutcome): ChatMessage {
  const showContext = outcome.status === "ok" || outcome.status === "empty" || outcome.status === "clarification";
  return {
    ...message,
    status: outcome.status === "error" || outcome.status === "interrupted" ? "error" : "done",
    content: outcome.message,
    context: showContext ? outcome.context : undefined,
    changed: showContext ? outcome.changed : undefined,
    contextPending: outcome.status === "clarification",
    result: outcome.data,
    resultId: outcome.result_id,
  };
}

function historyMessages(conversation: Conversation): ChatMessage[] {
  return conversation.turns.flatMap((turn) => {
    const createdAt = Date.parse(turn.created_at);
    return [
      { id: `${turn.id}-user`, role: "user", content: turn.query, createdAt },
      outcomeMessage(
        { id: `${turn.id}-assistant`, role: "assistant", content: "", createdAt },
        turn.outcome,
      ),
    ];
  });
}

export default function App() {
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [draft, setDraft] = useState("");
  const [activeController, setActiveController] = useState<AbortController | null>(null);
  const [mode, setMode] = useState<"conversation" | "single">("conversation");
  const [isRestoring, setIsRestoring] = useState(() => Boolean(localStorage.getItem(ConversationStorageKey)));
  const [historyError, setHistoryError] = useState("");
  const conversationRef = useRef<Conversation | null>(null);
  const inFlight = useRef<AbortController | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);

  const isStreaming = Boolean(activeController);
  const busy = isStreaming || isRestoring;
  const examples = mode === "conversation" ? conversationExamples : singleExamples;
  const canSubmit = draft.trim().length > 0 && !busy;

  useEffect(() => {
    if (mode !== "conversation") return;
    const id = localStorage.getItem(ConversationStorageKey);
    if (!id) return;

    const controller = new AbortController();
    setIsRestoring(true);
    getConversation(id, controller.signal)
      .then((conversation) => {
        if (controller.signal.aborted) return;
        conversationRef.current = conversation;
        setMessages(historyMessages(conversation));
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        if (error instanceof AgentHttpError && error.status === 404) {
          localStorage.removeItem(ConversationStorageKey);
          conversationRef.current = null;
        } else {
          setHistoryError("会话历史加载失败，请刷新页面重试。");
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setIsRestoring(false);
      });
    return () => controller.abort();
  }, [mode]);

  const completedCount = useMemo(
    () => messages.filter((message) => message.role === "assistant" && message.status === "done").length,
    [messages],
  );

  useEffect(() => {
    scrollRef.current?.scrollTo({
      top: scrollRef.current.scrollHeight,
      behavior: "smooth",
    });
  }, [messages]);

  const startQuery = async (rawQuery = draft) => {
    const query = rawQuery.trim();
    if (!query || isRestoring || inFlight.current) return;

    const userMessage: ChatMessage = {
      id: makeId(),
      role: "user",
      content: query,
      createdAt: Date.now(),
    };

    const assistantId = makeId();
    const assistantMessage: ChatMessage = {
      id: assistantId,
      role: "assistant",
      content: "正在连接问数智能体...",
      createdAt: Date.now(),
      status: "streaming",
      steps: [],
    };

    const controller = new AbortController();
    inFlight.current = controller;
    setActiveController(controller);
    setDraft("");
    setMessages((current) => [...current, userMessage, assistantMessage]);

    const onEvent = (event: AgentEvent) => {
      if (event.type === "turn_result" && conversationRef.current) {
        conversationRef.current = { ...conversationRef.current, revision: event.revision };
      }
      setMessages((current) =>
        current.map((message) => {
          if (message.id !== assistantId) return message;

          if (event.type === "progress") {
            return {
              ...message,
              content: event.status === "running" ? `正在执行：${event.step}` : message.content,
              steps: upsertStep(message.steps, event),
            };
          }

          if (event.type === "result") {
            return {
              ...message,
              status: "done",
              content: summarizeResult(event.data),
              result: event.data,
            };
          }

          if (event.type === "turn_result") {
            return outcomeMessage(message, event.outcome);
          }

          return {
            ...message,
            status: "error",
            content: "这次查询没有成功。",
            error: event.message,
          };
        }),
      );
    };

    try {
      const options = { signal: controller.signal, onEvent };
      if (mode === "conversation") {
        let conversation = conversationRef.current;
        const savedId = localStorage.getItem(ConversationStorageKey);
        if (!conversation && savedId) conversation = await getConversation(savedId, controller.signal);
        if (!conversation) conversation = await createConversation(controller.signal);
        conversationRef.current = conversation;
        localStorage.setItem(ConversationStorageKey, conversation.id);
        setHistoryError("");
        await streamTurn(conversation, query, assistantId, options);
      } else {
        await streamQuery(query, options);
      }
      setMessages((current) =>
        current.map((message) =>
          message.id === assistantId && message.status === "streaming"
            ? { ...message, status: "error", content: "查询结束前没有收到结果。" }
            : message,
        ),
      );
    } catch (error) {
      const isAbort = error instanceof DOMException && error.name === "AbortError";
      setDraft((current) => current || query);
      if (mode === "conversation" && error instanceof AgentHttpError) {
        const id = conversationRef.current?.id;
        if (error.status === 409 && id) {
          try {
            const refreshed = await getConversation(id, controller.signal);
            conversationRef.current = refreshed;
            setMessages(historyMessages(refreshed));
            setHistoryError(error.message);
            return;
          } catch {
            // Preserve the current messages if the history refresh also fails.
          }
        }
        if (error.status === 404) {
          conversationRef.current = null;
          localStorage.removeItem(ConversationStorageKey);
        }
      }
      setMessages((current) =>
        current.map((message) =>
          message.id === assistantId
            ? {
                ...message,
                status: isAbort ? "done" : "error",
                content: isAbort ? "已停止本次查询。" : "本轮请求未完成。",
                error: isAbort ? undefined : error instanceof Error ? error.message : String(error),
              }
            : message,
        ),
      );
    } finally {
      inFlight.current = null;
      setActiveController(null);
    }
  };

  const stopQuery = () => {
    activeController?.abort();
  };

  const clearConversation = () => {
    if (busy) return;
    if (mode === "conversation") {
      conversationRef.current = null;
      localStorage.removeItem(ConversationStorageKey);
    }
    setMessages([]);
    setDraft("");
    setHistoryError("");
  };

  return (
    <div className="h-dvh overflow-hidden bg-parchment text-ink">
      <div className="pointer-events-none fixed inset-0 bg-[linear-gradient(90deg,rgba(32,32,29,0.045)_1px,transparent_1px),linear-gradient(rgba(32,32,29,0.035)_1px,transparent_1px)] bg-[size:48px_48px]" />
      <div className="pointer-events-none fixed inset-0 grain" />

      <div className="relative grid h-full min-h-0 overflow-hidden lg:grid-cols-[300px_minmax(0,1fr)]">
        <aside className="hidden min-h-0 border-r border-ink/10 bg-[#efe6d8]/85 backdrop-blur lg:flex lg:flex-col">
          <div className="border-b border-ink/10 px-5 py-5">
            <div className="flex items-center gap-3">
              <div className="grid h-10 w-10 place-items-center bg-ink text-parchment">
                <BarChart3 className="h-5 w-5" aria-hidden="true" />
              </div>
              <div>
                <div className="text-base font-semibold tracking-[0.02em]">电商问数</div>
                <div className="text-xs text-ink/50">shopkeeper-agent</div>
              </div>
            </div>
          </div>

          <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-4 py-4">
            <button
              type="button"
              onClick={clearConversation}
              disabled={busy}
              className="flex h-11 w-full items-center justify-center gap-2 bg-ink text-sm font-semibold text-parchment transition hover:bg-soot disabled:cursor-not-allowed disabled:bg-ink/35"
            >
              <MessageSquarePlus className="h-4 w-4" aria-hidden="true" />
              新会话
            </button>

            <section>
              <div className="mb-2 flex items-center gap-2 px-1 text-xs font-semibold uppercase tracking-[0.16em] text-ink/45">
                <History className="h-3.5 w-3.5" aria-hidden="true" />
                样例
              </div>
              <div className="space-y-2">
                {examples.map((example) => (
                  <button
                    key={example}
                    type="button"
                    disabled={busy}
                    onClick={() => startQuery(example)}
                    className="w-full border border-ink/10 bg-white/42 px-3 py-3 text-left text-sm leading-5 text-ink/75 transition hover:border-moss/35 hover:bg-white/75 disabled:cursor-not-allowed disabled:opacity-55"
                  >
                    {example}
                  </button>
                ))}
              </div>
            </section>
          </div>

          <div className="border-t border-ink/10 p-4">
            <div className="grid gap-2 text-xs text-ink/55">
              <div className="flex items-center justify-between gap-3">
                <span className="inline-flex items-center gap-2">
                  <Server className="h-3.5 w-3.5" aria-hidden="true" />
                  API
                </span>
                <span className="truncate font-mono">{API_BASE_URL}</span>
              </div>
              <div className="flex items-center justify-between">
                <span className="inline-flex items-center gap-2">
                  <Activity className="h-3.5 w-3.5" aria-hidden="true" />
                  完成
                </span>
                <span>{completedCount}</span>
              </div>
            </div>
          </div>
        </aside>

        <main className="flex min-h-0 min-w-0 flex-col overflow-hidden">
          <header className="flex h-16 shrink-0 items-center justify-between border-b border-ink/10 bg-parchment/88 px-4 backdrop-blur lg:px-6">
            <div className="flex min-w-0 items-center gap-3">
              <div className="grid h-9 w-9 shrink-0 place-items-center bg-moss text-white lg:hidden">
                <BarChart3 className="h-4 w-4" aria-hidden="true" />
              </div>
              <div className="min-w-0">
                <div className="truncate text-sm font-semibold text-ink">智能数据分析 Agent</div>
                <div className="truncate text-xs text-ink/45">FastAPI SSE / LangGraph</div>
              </div>
            </div>
            <select
              aria-label="问数模式"
              className="ml-auto mr-3 rounded border border-ink/15 bg-white/50 px-2 py-1 text-sm text-ink"
              value={mode}
              disabled={busy}
              onChange={(event) => {
                setMessages([]);
                setDraft("");
                setHistoryError("");
                setMode(event.target.value as "conversation" | "single");
              }}
            >
              <option value="conversation">多轮问数</option>
              <option value="single">单轮问数</option>
            </select>
            <button
              type="button"
              onClick={clearConversation}
              disabled={messages.length === 0 || busy}
              className={cn(
                "grid h-9 w-9 place-items-center rounded-full text-ink/55 transition hover:bg-ink/5 hover:text-ink disabled:cursor-not-allowed disabled:opacity-35",
              )}
              title="新会话"
              aria-label="新会话"
            >
              <Eraser className="h-4 w-4" aria-hidden="true" />
            </button>
          </header>

          {historyError && (
            <p role="status" className="mx-4 mt-3 rounded border border-tomato/30 px-3 py-2 text-sm text-tomato">
              {historyError}
            </p>
          )}
          <div ref={scrollRef} className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
            {messages.length === 0 ? (
              <EmptyState examples={examples} onUseExample={(example) => setDraft(example)} />
            ) : (
              <div className="mx-auto flex max-w-6xl flex-col gap-6 px-4 py-6 lg:px-8">
                {messages.map((message) => (
                  <MessageBubble key={message.id} message={message} />
                ))}
              </div>
            )}
          </div>

          <div className="border-t border-ink/10 bg-[#efe6d8]/45 px-4 py-2 text-center text-xs text-ink/45">
            <span className="inline-flex items-center gap-2">
              <Leaf className="h-3.5 w-3.5 text-moss" aria-hidden="true" />
              {isStreaming ? "运行中" : isRestoring ? "恢复会话中" : "就绪"}
            </span>
          </div>
          <Composer
            value={draft}
            disabled={!canSubmit}
            isStreaming={isStreaming}
            onChange={setDraft}
            onSubmit={() => startQuery()}
            onStop={stopQuery}
          />
        </main>
      </div>
    </div>
  );
}
