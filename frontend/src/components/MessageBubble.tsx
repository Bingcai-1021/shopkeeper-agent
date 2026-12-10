/**
 * 聊天消息气泡组件
 * 组合展示用户问题、智能体回复、执行流程和结果表格
 */
import { Bot, Copy, UserRound } from "lucide-react";
import { ResultTable } from "./ResultTable";
import { StepRail } from "./StepRail";
import { TrendChart } from "./TrendChart";
import { cn, formatTime, toClipboardText } from "../lib/format";
import type { ChatMessage, QueryContext } from "../types/agent";

type DisplayedCondition = Exclude<keyof QueryContext, "state_mode">;

const fieldLabels: Record<DisplayedCondition, string> = {
  metrics: "指标",
  period: "下单时间",
  group_by: "分组",
  customer_states: "买家州",
  comparison: "对比",
  exploration: "分析目标",
};

const dimensionLabels: Record<QueryContext["group_by"][number], string> = {
  month: "月份",
  quarter: "季度",
  customer_state: "买家州",
};

function QueryConditions({ context, changed, pending }: {
  context: QueryContext;
  changed: ChatMessage["changed"];
  pending?: boolean;
}) {
  const conditions: Record<DisplayedCondition, string> = {
    metrics: context.metrics.map((metric) => metric === "gmv" ? "已送达商品销售额（BRL）" : "订单数（所有状态）").join(" · "),
    period: context.period ? `${context.period.start} 至 ${context.period.end}（不含结束日）` : "",
    group_by: context.group_by.map((dimension) => dimensionLabels[dimension]).join(" · ") || "汇总",
    customer_states: context.state_mode === "exclude"
      ? `排除 ${context.customer_states.join(" · ")}`
      : context.customer_states.join(" · ") || (context.state_mode === "include" ? "无匹配州" : "所有州"),
    comparison: context.comparison ? "去年同期" : changed?.includes("comparison") ? "仅本期" : "",
    exploration: context.exploration ?? "",
  };

  return (
    <dl className="mt-3 flex flex-wrap gap-2 border-t border-ink/10 pt-3 text-xs">
      {(Object.keys(conditions) as DisplayedCondition[]).filter((key) => conditions[key]).map((key) => (
        <div key={key} className={cn("rounded border border-ink/10 px-2 py-1.5", changed?.includes(key) && "border-moss/35 bg-moss/10")}>
          <dt className="inline text-ink/55">{fieldLabels[key]}</dt>
          <dd className="ml-2 inline font-medium">
            {conditions[key]}
            {changed?.includes(key) && <span className="ml-1 text-moss">{pending ? "待确认" : "已调整"}</span>}
          </dd>
        </div>
      ))}
    </dl>
  );
}

export function MessageBubble({ message }: { message: ChatMessage }) {
  const isUser = message.role === "user";

  const copy = async () => {
    const text = message.result ? toClipboardText(message.result) : message.content;
    await navigator.clipboard.writeText(text);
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
          {message.comparisonPeriod && (
            <p className="mt-2 text-xs text-ink/55">
              去年同期 {message.comparisonPeriod.start} 至 {message.comparisonPeriod.end}（不含结束日）
            </p>
          )}
          {message.chart && <TrendChart data={message.result} spec={message.chart} />}
          {!isUser && message.result !== undefined && <ResultTable data={message.result} />}
          {message.resultId && <p className="mt-2 break-all text-xs text-ink/55">结果编号 {message.resultId}</p>}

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
