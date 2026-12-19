/**
 * 查询结果表格组件
 * 将后端返回的结构化数据归一化为可滚动表格
 */
import { Database, FileJson } from "lucide-react";
import type { QueryDimension, QueryMetric } from "../types/agent";

export const dimensionLabels: Record<QueryDimension, string> = {
  day: "日期",
  week: "周",
  month: "月份",
  quarter: "季度",
  customer_state: "买家州",
  seller_state: "卖家州",
  product_category: "商品品类",
  payment_type: "支付方式",
};

const metricColumns: Record<QueryMetric, { key: string; label: string; unit?: string }> = {
  gmv: { key: "gmv_brl", label: "已送达商品销售额", unit: "BRL" },
  order_count: { key: "order_count", label: "订单数" },
  freight_amount: { key: "freight_brl", label: "运费", unit: "BRL" },
  avg_delivery_days: { key: "avg_delivery_days", label: "平均配送时长", unit: "天" },
  avg_review_score: { key: "avg_review_score", label: "平均订单评价", unit: "分" },
  late_delivery_rate: { key: "late_delivery_rate", label: "送达超期率", unit: "%" },
  paid_amount: { key: "paid_brl", label: "实付金额", unit: "BRL" },
  payment_orders: { key: "payment_orders", label: "支付订单数" },
  units_sold: { key: "units_sold", label: "商品件数" },
  aov: { key: "aov_brl", label: "客单价", unit: "BRL" },
};

function withUnit(label: string, unit?: string) {
  return unit ? `${label}（${unit}）` : label;
}

export function metricLabel(metric: QueryMetric, includeUnit = true) {
  const { label, unit } = metricColumns[metric];
  return withUnit(label, includeUnit ? unit : undefined);
}

const columnLabels = new Map(Object.entries(dimensionLabels));
for (const { key, label, unit } of Object.values(metricColumns)) {
  columnLabels.set(key, withUnit(label, unit));
  columnLabels.set(`${key}_previous`, withUnit(`对照期${label}`, unit));
  columnLabels.set(`${key}_change`, withUnit(`${label}变化`, unit === "%" ? "百分点" : unit));
  columnLabels.set(`${key}_yoy_pct`, `${label}同比（%）`);
  columnLabels.set(`${key}_pop_pct`, `${label}环比（%）`);
  columnLabels.set(`${key}_custom_pct`, `${label}时段变化率（%）`);
}

function normalizeRows(data: unknown): Array<Record<string, unknown>> {
  if (Array.isArray(data)) {
    return data.map((item, index) =>
      item && typeof item === "object" && !Array.isArray(item)
        ? (item as Record<string, unknown>)
        : { 序号: index + 1, 值: item },
    );
  }

  if (data && typeof data === "object") {
    return [data as Record<string, unknown>];
  }

  return [{ 值: data ?? "" }];
}

function formatCell(value: unknown) {
  if (value === null || value === undefined) return "-";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function ResultTable({ data }: { data: unknown }) {
  const rows = normalizeRows(data);
  const columns = Array.from(
    rows.reduce((keys, row) => {
      Object.keys(row).forEach((key) => keys.add(key));
      return keys;
    }, new Set<string>()),
  );

  if (columns.length === 0) {
    return null;
  }

  return (
    <section className="mt-4 overflow-hidden border border-ink/10 bg-white/70 shadow-line">
      <div className="flex items-center justify-between border-b border-ink/10 px-4 py-3">
        <div className="flex items-center gap-2 text-sm font-semibold text-ink">
          <Database className="h-4 w-4 text-moss" aria-hidden="true" />
          查询结果
        </div>
        <div className="flex items-center gap-2 text-xs text-ink/55">
          <FileJson className="h-3.5 w-3.5" aria-hidden="true" />
          {rows.length} 行
        </div>
      </div>
      <div className="max-h-[360px] overflow-auto">
        <table className="min-w-full border-separate border-spacing-0 text-left text-sm">
          <thead className="sticky top-0 z-10 bg-[#efe6d8]">
            <tr>
              {columns.map((column) => (
                <th
                  key={column}
                  scope="col"
                  className="border-b border-ink/10 px-4 py-3 font-semibold text-ink/70"
                >
                  {columnLabels.get(column) ?? column}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, rowIndex) => (
              <tr key={rowIndex} className="odd:bg-white/45 even:bg-white/20">
                {columns.map((column) => (
                  <td key={column} className="border-b border-ink/5 px-4 py-3 text-ink/80">
                    {formatCell(row[column])}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
