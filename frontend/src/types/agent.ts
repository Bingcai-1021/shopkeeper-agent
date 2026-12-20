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

export type ErrorEvent = {
  type: "error";
  message: string;
};

export type DateRange = { start: string; end: string };

export type TimeCoverage = {
  status: "full" | "partial" | "none" | "unspecified";
  requested_period: DateRange | null;
  effective_period: DateRange | null;
};

export type QueryMetric =
  | "gmv"
  | "order_count"
  | "freight_amount"
  | "avg_delivery_days"
  | "avg_review_score"
  | "late_delivery_rate"
  | "paid_amount"
  | "payment_orders"
  | "units_sold"
  | "aov";

export type QueryDimension =
  | "day"
  | "week"
  | "month"
  | "quarter"
  | "customer_state"
  | "seller_state"
  | "product_category"
  | "payment_type";

export type QuerySort = {
  metric: QueryMetric;
  direction: "asc" | "desc";
  by: "value" | "change" | "pct";
};

export type QueryContext = {
  metrics: QueryMetric[];
  period: DateRange | null;
  group_by: QueryDimension[];
  customer_states: string[];
  state_mode?: "include" | "exclude" | null;
  state_role?: "customer" | "seller";
  product_categories?: string[];
  review_score_lt?: number | null;
  order_statuses?: string[];
  payment_types?: string[];
  comparison?: "previous_year" | "previous_period" | "custom" | null;
  custom_baseline?: DateRange | null;
  sort?: QuerySort | null;
  limit?: number | null;
  exploration?: string | null;
};

export type TrendChartSpec = {
  x: QueryDimension;
  type?: "line" | "bar";
  series: { key: string; label: string }[];
};

export type ExportSpec = {
  format: "csv" | "json";
  result_id: string;
  row_count: number;
  truncated: boolean;
  url?: string;
};

export type TurnOutcome = {
  status: "ok" | "empty" | "clarification" | "outside_coverage" | "unsupported" | "error" | "interrupted" | "notice";
  message: string;
  context?: QueryContext;
  changed?: (keyof QueryContext)[];
  data?: unknown;
  result_id?: string;
  comparison_period?: DateRange;
  time_coverage?: TimeCoverage;
  comparison_coverage?: TimeCoverage;
  chart?: TrendChartSpec;
  export?: ExportSpec;
};

export type Conversation = {
  id: string;
  revision: number;
  turns: { id: string; query: string; created_at: string; outcome: TurnOutcome }[];
};

export type ConversationSummary = {
  id: string;
  title: string | null;
  updated_at: string | null;
};

export type AgentEvent = ProgressEvent | ErrorEvent | {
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
  turnId?: string;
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
  comparisonPeriod?: DateRange;
  timeCoverage?: TimeCoverage;
  comparisonCoverage?: TimeCoverage;
  chart?: TrendChartSpec;
  export?: ExportSpec;
};
