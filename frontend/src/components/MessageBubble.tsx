/**
 * 聊天消息气泡组件
 * 组合展示用户问题、智能体回复、执行流程和结果表格
 */
import { useState } from "react";
import { Bot, Copy, ThumbsDown, ThumbsUp, UserRound, X } from "lucide-react";
import { ResultTable, dimensionLabels, metricLabel } from "./ResultTable";
import { StepRail } from "./StepRail";
import { TrendChart } from "./TrendChart";
import { exportDownloadUrl, submitFeedback } from "../lib/agentApi";
import { cn, formatTime, toClipboardText } from "../lib/format";
import type { ChatMessage, DateRange, QueryContext, QuerySort } from "../types/agent";

type DisplayedCondition = Exclude<keyof QueryContext, "state_mode" | "state_role">;

const fieldLabels: Record<DisplayedCondition, string> = {
  metrics: "指标",
  period: "请求时间",
  group_by: "分组",
  customer_states: "买家州",
  product_categories: "商品品类筛选",
  review_score_lt: "评价筛选",
  order_statuses: "订单状态",
  payment_types: "支付方式筛选",
  comparison: "对比",
  custom_baseline: "请求对照期",
  sort: "排序",
  limit: "结果行数",
  exploration: "分析目标",
};

const orderStatusLabels: Record<string, string> = {
  approved: "已批准",
  canceled: "已取消",
  created: "已创建",
  delivered: "已送达",
  invoiced: "已开票",
  processing: "处理中",
  shipped: "已发货",
  unavailable: "缺货",
};

const paymentTypeLabels: Record<string, string> = {
  credit_card: "信用卡",
  debit_card: "借记卡",
  boleto: "巴西银行缴款单",
  voucher: "代金券",
  not_defined: "未定义",
};

const sortLabels: Record<QuerySort["by"], string> = {
  value: "数值",
  change: "变化量",
  pct: "变化率",
};

const feedbackCategories = [
  ["intent", "意图理解"],
  ["context", "上下文继承"],
  ["routing", "查询路径"],
  ["rag_retrieval", "资料检索"],
  ["sql_generation", "SQL 生成"],
  ["metric", "指标口径"],
  ["sql_execution", "执行错误"],
  ["presentation", "结果展示"],
  ["other", "其他"],
] as const;

function formatPeriod(period: DateRange) {
  return `${period.start} 至 ${period.end}（不含结束日）`;
}

function periodsDiffer(first: DateRange, second: DateRange) {
  return first.start !== second.start || first.end !== second.end;
}

function QueryConditions({ context, changed, pending }: {
  context: QueryContext;
  changed: ChatMessage["changed"];
  pending?: boolean;
}) {
  const { order_statuses: statuses, product_categories: categories, review_score_lt: scoreLimit, sort, limit } = context;
  const stateLabel = context.state_role === "seller" ? "卖家州" : fieldLabels.customer_states;
  const conditions: Record<DisplayedCondition, string> = {
    metrics: context.metrics.map((metric) => metric === "order_count" && !statuses?.length
      ? "订单数（所有状态）"
      : metricLabel(metric)).join(" · "),
    period: context.period ? formatPeriod(context.period) : "",
    group_by: context.group_by.map((dimension) => dimensionLabels[dimension]).join(" · ") || "汇总",
    customer_states: context.state_mode === "exclude"
      ? `排除 ${context.customer_states.join(" · ")}`
      : context.customer_states.join(" · ") || (context.state_mode === "include" ? "无匹配州" : "所有州"),
    product_categories: categories?.join(" · ") || (changed?.includes("product_categories") ? "所有品类" : ""),
    review_score_lt: scoreLimit == null
      ? changed?.includes("review_score_lt") ? "不限评分" : ""
      : `低于 ${scoreLimit} 分`,
    order_statuses: statuses?.length
      ? statuses.map((status) => orderStatusLabels[status] ?? status).join(" · ")
      : changed?.includes("order_statuses") ? "所有状态" : "",
    payment_types: context.payment_types?.length
      ? context.payment_types.map((type) => paymentTypeLabels[type] ?? type).join(" · ")
      : changed?.includes("payment_types") ? "不限支付方式" : "",
    comparison: context.comparison === "previous_period"
      ? "环比"
      : context.comparison === "previous_year" ? "同比" : context.comparison === "custom" ? "自定义对比" : changed?.includes("comparison") ? "仅本期" : "",
    custom_baseline: context.custom_baseline ? formatPeriod(context.custom_baseline) : "",
    sort: sort
      ? `${metricLabel(sort.metric, false)}${sortLabels[sort.by]}${sort.direction === "asc" ? "升序" : "降序"}`
      : changed?.includes("sort") ? "默认顺序" : "",
    limit: limit == null ? changed?.includes("limit") ? "未指定" : "" : `前 ${limit} 行`,
    exploration: context.exploration ?? "",
  };

  return (
    <dl className="mt-3 flex flex-wrap gap-2 border-t border-ink/10 pt-3 text-xs">
      {(Object.keys(conditions) as DisplayedCondition[]).filter((key) => conditions[key]).map((key) => {
        const adjusted = changed?.includes(key) || (
          key === "customer_states" && (changed?.includes("state_mode") || changed?.includes("state_role"))
        );
        return (
          <div key={key} className={cn("rounded border border-ink/10 px-2 py-1.5", adjusted && "border-moss/35 bg-moss/10")}>
            <dt className="inline text-ink/55">{key === "customer_states" ? stateLabel : fieldLabels[key]}</dt>
            <dd className="ml-2 inline font-medium">
              {conditions[key]}
              {adjusted && <span className="ml-1 text-moss">{pending ? "待确认" : "已调整"}</span>}
            </dd>
          </div>
        );
      })}
    </dl>
  );
}

export function MessageBubble({
  message,
  conversationId,
}: {
  message: ChatMessage;
  conversationId?: string | null;
}) {
  const isUser = message.role === "user";
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const [feedbackVerdict, setFeedbackVerdict] = useState<"correct" | "incorrect">("incorrect");
  const [feedbackReasons, setFeedbackReasons] = useState<string[]>([]);
  const [feedbackComment, setFeedbackComment] = useState("");
  const [feedbackStatus, setFeedbackStatus] = useState<"idle" | "sending" | "done" | "error">("idle");
  const [feedbackError, setFeedbackError] = useState("");
  const actualComparison = message.comparisonPeriod ?? message.comparisonCoverage?.effective_period;
  const requestedComparison = message.comparisonCoverage?.requested_period;
  const actualQuery = message.timeCoverage?.effective_period ?? (actualComparison && message.context?.period);
  const requestedQuery = message.timeCoverage?.requested_period;
  const showActualQuery = actualQuery && (
    actualComparison || (requestedQuery && periodsDiffer(requestedQuery, actualQuery))
  );

  const copy = async () => {
    const text = message.result ? toClipboardText(message.result) : message.content;
    await navigator.clipboard.writeText(text);
  };

  const openFeedback = (verdict: "correct" | "incorrect") => {
    setFeedbackVerdict(verdict);
    setFeedbackReasons([]);
    setFeedbackComment("");
    setFeedbackError("");
    setFeedbackStatus("idle");
    setFeedbackOpen(true);
  };

  const sendFeedback = async () => {
    if (!conversationId || !message.turnId) return;
    setFeedbackStatus("sending");
    setFeedbackError("");
    try {
      await submitFeedback(conversationId, message.turnId, {
        verdict: feedbackVerdict,
        reasons: feedbackVerdict === "incorrect" ? feedbackReasons : [],
        comment: feedbackComment.trim(),
        client_request_id: crypto.randomUUID(),
      });
      setFeedbackStatus("done");
      setFeedbackOpen(false);
    } catch (error) {
      setFeedbackStatus("error");
      setFeedbackError(error instanceof Error ? error.message : "反馈提交失败。");
    }
  };

  return (
    <article className={cn("group flex gap-3", isUser && "justify-end")}>
      {!isUser && (
        <div className="mt-1 grid h-9 w-9 shrink-0 place-items-center rounded-full bg-ink text-parchment">
          <Bot className="h-4 w-4" aria-hidden="true" />
        </div>
      )}

      <div className={cn("min-w-0 max-w-[920px] flex-1", isUser && "flex max-w-[760px] justify-end")}>
        <div
          className={cn(
            "relative border px-5 py-4 shadow-line",
            isUser
              ? "border-ink/80 bg-ink text-parchment"
              : "border-ink/10 bg-[#fffaf1]/78 text-ink backdrop-blur",
          )}
        >
          <div className="flex items-start justify-between gap-3">
            <p className="whitespace-pre-wrap text-[15px] leading-7">{message.content}</p>
            {!isUser && message.status !== "streaming" && (
              <button
                type="button"
                onClick={copy}
                className="shrink-0 rounded-full p-1.5 text-ink/45 opacity-0 outline-none transition hover:bg-ink/5 hover:text-ink focus:opacity-100 focus:ring-2 focus:ring-moss/40 group-hover:opacity-100"
                title="复制"
                aria-label="复制"
              >
                <Copy className="h-4 w-4" aria-hidden="true" />
              </button>
            )}
          </div>

          {message.error && (
            <div className="mt-3 border border-tomato/30 bg-tomato/10 px-3 py-2 text-sm text-tomato">
              {message.error}
            </div>
          )}

          {!isUser && message.steps?.some((step) => step.step === "识别对话意图") ? (
            <ul className="mt-3 flex flex-wrap gap-2 text-xs text-ink/55">
              {message.steps.map((step) => (
                <li key={step.step} className="rounded border border-ink/10 px-2 py-1">
                  {step.step} · {step.status === "success" ? "完成" : step.status === "error" ? "失败" : "进行中"}
                </li>
              ))}
            </ul>
          ) : !isUser && <StepRail steps={message.steps} />}
          {message.context && (
            <QueryConditions context={message.context} changed={message.changed} pending={message.contextPending} />
          )}
          {showActualQuery && (
            <p className="mt-2 text-xs text-ink/65">
              实际查询时间 {formatPeriod(actualQuery)}
            </p>
          )}
          {requestedComparison && actualComparison && periodsDiffer(requestedComparison, actualComparison) && (
            <p className="mt-2 text-xs text-ink/55">
              请求对照期 {formatPeriod(requestedComparison)}
            </p>
          )}
          {actualComparison && (
            <p className="mt-2 text-xs text-ink/65">
              实际对照期 {formatPeriod(actualComparison)}
            </p>
          )}
          {message.chart && <TrendChart data={message.result} spec={message.chart} />}
          {message.export?.url && (
            <a className="mt-3 inline-block rounded border border-moss/35 px-3 py-2 text-sm text-moss"
              href={exportDownloadUrl(message.export.url)} download>
              下载 {message.export.format.toUpperCase()}（{message.export.row_count} 行{message.export.truncated ? "，已截取" : ""}）
            </a>
          )}
          {!isUser && message.result !== undefined && <ResultTable data={message.result} />}
          {message.resultId && <p className="mt-2 break-all text-xs text-ink/55">结果编号 {message.resultId}</p>}

          {!isUser && conversationId && message.turnId && message.status !== "streaming" && (
            <div className="mt-3 border-t border-ink/10 pt-3">
              {feedbackStatus === "done" ? (
                <p className="text-xs text-moss">感谢反馈，我们会用独立查询核验这条结果。</p>
              ) : (
                <>
                  <div className="flex items-center gap-2 text-xs text-ink/55">
                    <span>这条结果是否符合预期？</span>
                    <button
                      type="button"
                      onClick={() => openFeedback("correct")}
                      className="inline-flex items-center gap-1 rounded border border-moss/30 px-2 py-1 text-moss transition hover:bg-moss/10"
                    >
                      <ThumbsUp className="h-3.5 w-3.5" aria-hidden="true" /> 正确
                    </button>
                    <button
                      type="button"
                      onClick={() => openFeedback("incorrect")}
                      className="inline-flex items-center gap-1 rounded border border-tomato/30 px-2 py-1 text-tomato transition hover:bg-tomato/10"
                    >
                      <ThumbsDown className="h-3.5 w-3.5" aria-hidden="true" /> 有误
                    </button>
                  </div>
                  {feedbackOpen && (
                    <div className="mt-3 rounded border border-ink/10 bg-parchment/70 p-3">
                      <div className="flex items-center justify-between gap-3">
                        <p className="text-sm font-medium">
                          {feedbackVerdict === "correct" ? "记录正确结果" : "说明问题"}
                        </p>
                        <button
                          type="button"
                          onClick={() => setFeedbackOpen(false)}
                          className="rounded p-1 text-ink/45 hover:bg-ink/5"
                          aria-label="关闭反馈"
                        >
                          <X className="h-4 w-4" aria-hidden="true" />
                        </button>
                      </div>
                      {feedbackVerdict === "incorrect" && (
                        <div className="mt-2 flex flex-wrap gap-1.5">
                          {feedbackCategories.map(([value, label]) => {
                            const selected = feedbackReasons.includes(value);
                            return (
                              <button
                                key={value}
                                type="button"
                                onClick={() => setFeedbackReasons((current) => selected
                                  ? current.filter((item) => item !== value)
                                  : [...current, value])}
                                className={cn(
                                  "rounded border px-2 py-1 text-xs transition",
                                  selected
                                    ? "border-ink bg-ink text-parchment"
                                    : "border-ink/15 text-ink/65 hover:border-ink/35",
                                )}
                              >
                                {label}
                              </button>
                            );
                          })}
                        </div>
                      )}
                      <textarea
                        value={feedbackComment}
                        onChange={(event) => setFeedbackComment(event.target.value)}
                        rows={2}
                        placeholder="可选：期望的查询条件、时间范围或正确结果摘要"
                        className="mt-2 w-full resize-y rounded border border-ink/15 bg-white/70 px-2.5 py-2 text-sm outline-none focus:border-moss/60"
                      />
                      {feedbackError && <p className="mt-2 text-xs text-tomato">{feedbackError}</p>}
                      <button
                        type="button"
                        disabled={
                          feedbackStatus === "sending"
                          || (feedbackVerdict === "incorrect"
                            && !feedbackReasons.length
                            && !feedbackComment.trim())
                        }
                        onClick={sendFeedback}
                        className="mt-2 rounded bg-ink px-3 py-1.5 text-xs font-semibold text-parchment transition hover:bg-soot disabled:opacity-40"
                      >
                        {feedbackStatus === "sending" ? "提交中..." : "提交反馈"}
                      </button>
                    </div>
                  )}
                </>
              )}
            </div>
          )}

          <div
            className={cn(
              "mt-3 text-xs",
              isUser ? "text-parchment/55" : "text-ink/45",
            )}
          >
            {formatTime(message.createdAt)}
          </div>
        </div>
      </div>

      {isUser && (
        <div className="mt-1 grid h-9 w-9 shrink-0 place-items-center rounded-full bg-moss text-white">
          <UserRound className="h-4 w-4" aria-hidden="true" />
        </div>
      )}
    </article>
  );
}
