/**
 * 智能体接口客户端
 * 封装多轮会话的列表、历史与 SSE 接口
 */
import type { AgentEvent, Conversation, ConversationSummary } from "../types/agent";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL?.replace(/\/$/, "") ?? "";

export function exportDownloadUrl(path: string) {
  return `${API_BASE_URL}${path}`;
}

type QueryOptions = {
  signal?: AbortSignal;
  onEvent: (event: AgentEvent) => void;
};

export class AgentHttpError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message);
  }
}

async function request(path: string, init: RequestInit): Promise<Response> {
  const response = await fetch(`${API_BASE_URL}${path}`, {
    credentials: path.startsWith("/api/conversations") ? "include" : "same-origin",
    ...init,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new AgentHttpError(
      response.status,
      typeof body?.detail === "string" ? body.detail : `接口请求失败（HTTP ${response.status}）`,
    );
  }
  return response;
}

export async function listConversations(signal?: AbortSignal): Promise<ConversationSummary[]> {
  const response = await request("/api/conversations", { signal });
  return response.json();
}

export async function createConversation(signal?: AbortSignal): Promise<Conversation> {
  const response = await request("/api/conversations", { method: "POST", signal });
  return response.json();
}

export async function getConversation(id: string, signal?: AbortSignal): Promise<Conversation> {
  const response = await request(`/api/conversations/${encodeURIComponent(id)}`, { signal });
  return response.json();
}

export async function submitFeedback(
  conversationId: string,
  turnId: string,
  payload: {
    verdict: "correct" | "incorrect" | "unsure";
    reasons: string[];
    comment: string;
    client_request_id: string;
  },
) {
  const response = await request(
    `/api/conversations/${encodeURIComponent(conversationId)}/turns/${encodeURIComponent(turnId)}/feedback`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  return response.json();
}

export function streamTurn(conversation: Pick<Conversation, "id" | "revision">, query: string, requestId: string, options: QueryOptions) {
  return streamEvents(`/api/conversations/${encodeURIComponent(conversation.id)}/turns`, {
    query,
    client_request_id: requestId,
    expected_revision: conversation.revision,
  }, options);
}

async function streamEvents(path: string, payload: object, options: QueryOptions) {
  const response = await request(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
    },
    body: JSON.stringify(payload),
    signal: options.signal,
  });

  if (!response.body) {
    throw new Error("浏览器未返回可读取的流式响应。");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;

    buffer += decoder.decode(value, { stream: true });
    const chunks = buffer.split(/\n\n/);
    buffer = chunks.pop() ?? "";

    for (const chunk of chunks) {
      const event = parseSseChunk(chunk);
      if (event) {
        options.onEvent(event);
      }
    }
  }

  buffer += decoder.decode();
  const tail = parseSseChunk(buffer);
  if (tail) {
    options.onEvent(tail);
  }
}

function parseSseChunk(chunk: string): AgentEvent | null {
  const payload = chunk
    .split("\n")
    .filter((line) => line.startsWith("data:"))
    .map((line) => line.replace(/^data:\s?/, ""))
    .join("\n")
    .trim();

  if (!payload) return null;

  try {
    return JSON.parse(payload) as AgentEvent;
  } catch {
    return {
      type: "error",
      message: `无法解析后端事件：${payload}`,
    };
  }
}
