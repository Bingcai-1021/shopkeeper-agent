/**
 * 智能体类型定义
 * 定义问数智能体前端使用的 SSE 事件、流程步骤和聊天消息类型
 */
export type ProgressStatus = "running" | "success" | "error";

export type ProgressEvent = {
  type: "progress";
  step: string;
  status: ProgressStatus;
};

export type ResultEvent = {
  type: "result";
  data: unknown;
};

export type ErrorEvent = {
  type: "error";
  message: string;
};

export type QueryContext = {
  metrics: ("gmv" | "order_count")[];
  period: { start: string; end: string } | null;
  group_by: ("month" | "customer_state")[];
  customer_states: string[];
};

export type TurnOutcome = {
  status: "ok" | "empty" | "clarification" | "outside_coverage" | "unsupported" | "error" | "interrupted";
  message: string;
  context?: QueryContext;
  changed?: (keyof QueryContext)[];
  data?: unknown;
  result_id?: string;
};

export type Conversation = {
  id: string;
  revision: number;
  turns: { id: string; query: string; created_at: string; outcome: TurnOutcome }[];
};

export type AgentEvent = ProgressEvent | ResultEvent | ErrorEvent | {
  type: "turn_result";
  turn_id: string;
  revision: number;
  outcome: TurnOutcome;
};

export type StepState = {
  step: string;
  status: ProgressStatus;
  updatedAt: number;
};

export type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  createdAt: number;
  status?: "streaming" | "done" | "error";
  steps?: StepState[];
  result?: unknown;
  error?: string;
  context?: QueryContext;
  changed?: (keyof QueryContext)[];
  contextPending?: boolean;
  resultId?: string;
};
