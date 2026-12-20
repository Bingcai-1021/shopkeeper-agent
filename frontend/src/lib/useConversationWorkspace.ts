import { useCallback, useEffect, useRef, useState } from "react";
import {
  AgentHttpError,
  createConversation,
  getConversation,
  listConversations,
  streamTurn,
} from "./agentApi";
import type { AgentEvent, ChatMessage, Conversation, ConversationSummary, TurnOutcome } from "../types/agent";

const ACTIVE_CONVERSATION = "shopkeeper.activeConversation";
const NEW_CONVERSATION = "unsaved";

type ConversationView = {
  revision: number | null;
  messages: ChatMessage[];
  draft: string;
  isStreaming: boolean;
  error: string;
};

const emptyView: ConversationView = {
  revision: null, messages: [], draft: "", isStreaming: false, error: "",
};

function makeId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

function showOutcome(message: ChatMessage, outcome: TurnOutcome, turnId?: string): ChatMessage {
  const showExecutedRanges = outcome.status === "ok" || outcome.status === "empty"
    || (outcome.status === "notice" && Boolean(outcome.chart));
  const showContext = showExecutedRanges || outcome.status === "clarification";
  return {
    ...message,
    turnId: turnId ?? message.turnId,
    status: outcome.status === "error" || outcome.status === "interrupted" ? "error" : "done",
    content: outcome.message,
    context: showContext ? outcome.context : undefined,
    changed: showContext ? outcome.changed : undefined,
    contextPending: outcome.status === "clarification",
    result: outcome.data,
    resultId: outcome.result_id,
    comparisonPeriod: showExecutedRanges ? outcome.comparison_period : undefined,
    timeCoverage: showExecutedRanges ? outcome.time_coverage : undefined,
    comparisonCoverage: showExecutedRanges ? outcome.comparison_coverage : undefined,
    chart: outcome.chart,
    export: outcome.export,
  };
}

function historyMessages(conversation: Conversation): ChatMessage[] {
  return conversation.turns.flatMap((turn) => {
    const createdAt = Date.parse(turn.created_at);
    return [
      { id: `${turn.id}-user`, role: "user", content: turn.query, createdAt },
      showOutcome(
        { id: `${turn.id}-assistant`, role: "assistant", content: "", createdAt, turnId: turn.id },
        turn.outcome,
        turn.id,
      ),
    ];
  });
}

function applyEvent(view: ConversationView, messageId: string, event: AgentEvent): ConversationView {
  return {
    ...view,
    revision: event.type === "turn_result" ? event.revision : view.revision,
    messages: view.messages.map((message) => {
      if (message.id !== messageId) return message;
      if (event.type === "turn_result") return showOutcome(message, event.outcome, event.turn_id);
      if (event.type === "error") return { ...message, status: "error", content: event.message };
      return {
        ...message,
        content: event.status === "running" ? `正在执行 ${event.step}` : message.content,
        steps: [
          ...(message.steps ?? []).filter((step) => step.step !== event.step),
          { step: event.step, status: event.status, updatedAt: Date.now() },
        ],
      };
    }),
  };
}

export function useConversationWorkspace() {
  const [activeId, setActiveId] = useState(() => localStorage.getItem(ACTIVE_CONVERSATION));
  const [views, setViews] = useState<Record<string, ConversationView>>({});
  const [summaries, setSummaries] = useState<ConversationSummary[]>([]);
  const [listStatus, setListStatus] = useState<"loading" | "ready" | "error">("loading");
  const [isCreating, setIsCreating] = useState(false);
  const selected = useRef(activeId);
  const creating = useRef(false);
  const streams = useRef(new Map<string, AbortController>());
  const view = views[activeId ?? NEW_CONVERSATION] ?? emptyView;
  const isRestoring = activeId !== null && view.revision === null && !view.error;

  const updateView = useCallback((id: string, update: (current: ConversationView) => ConversationView) => {
    setViews((current) => ({ ...current, [id]: update(current[id] ?? emptyView) }));
  }, []);

  const selectConversation = useCallback((id: string | null) => {
    selected.current = id;
    setActiveId(id);
    if (id === null) localStorage.removeItem(ACTIVE_CONVERSATION);
    else localStorage.setItem(ACTIVE_CONVERSATION, id);
  }, []);

  const restoreList = useCallback(async (signal?: AbortSignal) => {
    setListStatus("loading");
    try {
      const stored = await listConversations(signal);
      if (signal?.aborted) return;
      setSummaries((current) => {
        const byId = new Map(stored.map((item) => [item.id, item]));
        for (const item of current) {
          const saved = byId.get(item.id);
          if (!saved || (item.updated_at ?? "") > (saved.updated_at ?? "")) byId.set(item.id, item);
        }
        return Array.from(byId.values());
      });
      setListStatus("ready");
    } catch {
      if (!signal?.aborted) setListStatus("error");
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void restoreList(controller.signal);
    return () => controller.abort();
  }, [restoreList]);

  const restoreHistory = useCallback(async (id: string, signal?: AbortSignal) => {
    updateView(id, (current) => ({ ...current, error: "" }));
    try {
      const conversation = await getConversation(id, signal);
      if (signal?.aborted) return;
      updateView(id, (current) => ({
        ...current,
        revision: conversation.revision,
        messages: historyMessages(conversation),
      }));
    } catch (error) {
      if (signal?.aborted) return;
      if (error instanceof AgentHttpError && error.status === 404) {
        setSummaries((current) => current.filter((item) => item.id !== id));
        if (selected.current === id) selectConversation(null);
        return;
      }
      updateView(id, (current) => ({ ...current, error: "会话历史加载失败。" }));
    }
  }, [selectConversation, updateView]);

  const revision = view.revision;
  useEffect(() => {
    if (!activeId || revision !== null) return;
    const controller = new AbortController();
    void restoreHistory(activeId, controller.signal);
    return () => controller.abort();
  }, [activeId, revision, restoreHistory]);

  function newConversation() {
    if (creating.current) return;
    updateView(NEW_CONVERSATION, () => emptyView);
    selectConversation(null);
  }

  async function submit(rawQuery = view.draft) {
    const query = rawQuery.trim();
    if (!query || (activeId && revision === null)) return;

    let id = activeId;
    let expectedRevision = revision ?? 0;
    if (!id) {
      if (creating.current) return;
      creating.current = true;
      setIsCreating(true);
      try {
        const created = await createConversation();
        id = created.id;
        expectedRevision = created.revision;
        updateView(id, (current) => ({ ...current, revision: expectedRevision }));
        setSummaries((current) => current.some((item) => item.id === created.id)
          ? current
          : [...current, { id: created.id, title: null, updated_at: null }]);
        updateView(NEW_CONVERSATION, () => emptyView);
        if (selected.current === null) selectConversation(id);
      } catch (error) {
        updateView(NEW_CONVERSATION, (current) => ({
          ...current, error: error instanceof Error ? error.message : "创建会话失败。",
        }));
        return;
      } finally {
        creating.current = false;
        setIsCreating(false);
      }
    }

    // Capture the ID once. A tab switch must never redirect a running stream.
    const conversationId = id;
    if (streams.current.has(conversationId)) return;
    const controller = new AbortController();
    streams.current.set(conversationId, controller);
    const messageId = makeId();
    const now = Date.now();
    updateView(conversationId, (current) => ({
      ...current, isStreaming: true, error: "", draft: "",
      messages: [
        ...current.messages,
        { id: `${messageId}-user`, role: "user", content: query, createdAt: now },
        { id: messageId, role: "assistant", content: "正在连接问数智能体...", createdAt: now, status: "streaming" },
      ],
    }));

    try {
      let terminal = false;
      let recorded = false;
      await streamTurn({ id: conversationId, revision: expectedRevision }, query, messageId, {
        signal: controller.signal,
        onEvent: (event) => {
          updateView(conversationId, (current) => applyEvent(current, messageId, event));
          if (!recorded && event.type !== "error") {
            recorded = true;
            setSummaries((current) => current.map((item) => item.id === conversationId
              ? { ...item, title: item.title ?? query.replace(/\s+/g, " ").slice(0, 80), updated_at: new Date(now).toISOString() }
              : item));
          }
          terminal ||= event.type !== "progress";
        },
      });
      if (!terminal) throw new Error("查询结束前没有收到结果。");
    } catch (error) {
      const stopped = controller.signal.aborted;
      updateView(conversationId, (current) => ({
        ...current,
        draft: current.draft || query,
        messages: current.messages.map((message) => message.id === messageId
          ? { ...message, status: stopped ? "done" : "error", content: stopped ? "已停止本次查询。" : "本轮请求未完成。" }
          : message),
        error: stopped ? "" : error instanceof Error ? error.message : "本轮请求未完成。",
      }));
      if (error instanceof AgentHttpError && error.status === 409) {
        await restoreHistory(conversationId, controller.signal);
      }
    } finally {
      streams.current.delete(conversationId);
      updateView(conversationId, (current) => ({ ...current, isStreaming: false }));
    }
  }

  const conversations = [...summaries].sort((a, b) => (b.updated_at ?? "").localeCompare(a.updated_at ?? ""));
  return {
    activeId, conversations, view, isCreating, isRestoring, listStatus,
    newConversation, selectConversation, submit,
    isRunning: (id: string) => Boolean(views[id]?.isStreaming),
    setDraft: (draft: string) => updateView(activeId ?? NEW_CONVERSATION, (current) => ({ ...current, draft })),
    stop: () => { if (activeId) streams.current.get(activeId)?.abort(); },
    retryList: () => void restoreList(),
    retryHistory: () => { if (activeId) void restoreHistory(activeId); },
  };
}
