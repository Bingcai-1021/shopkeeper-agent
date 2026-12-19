import type { TrendChartSpec } from "../types/agent";

const colors = ["#287052", "#aa6c28"];
const formatValue = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
type Row = Record<string, unknown>;

function asNumber(value: unknown) {
  return typeof value === "number" || (typeof value === "string" && value !== "")
    ? Number(value)
    : NaN;
}

export function TrendChart({ data, spec }: { data: unknown; spec: TrendChartSpec }) {
  if (!Array.isArray(data)) return null;
  const rows: Row[] = data
    .filter((row): row is Row => Boolean(row) && typeof row === "object"
      && row[spec.x] != null);
  if (!rows.length) return null;
  const bar = spec.type === "bar";
  if (!bar) rows.sort((a, b) => String(a[spec.x]).localeCompare(String(b[spec.x])));
  const slot = 408 / rows.length;
  const x = (index: number) => bar ? 72 + (index + 0.5) * slot
    : rows.length > 1 ? 72 + index * 408 / (rows.length - 1) : 276;
  const tickSpacing = Math.ceil(rows.length / 5);

  const units = new Map<string, TrendChartSpec["series"]>();
  for (const series of spec.series) {
    const metric = series.key.replace(/_previous$/, "");
    units.set(metric, [...(units.get(metric) ?? []), series]);
  }

  return (
    <div className="mt-4 grid gap-3">
      {Array.from(units.entries(), ([metric, entries]) => {
        const values = rows.flatMap((row) => entries.map(({ key }) => asNumber(row[key]))).filter(Number.isFinite);
        if (!values.length) return null;
        const highest = Math.max(1, ...values);
        const lowest = Math.min(0, ...values);
        const y = (value: number) => 147 - (value - lowest) / (highest - lowest) * 119;
        const width = Math.min(18, slot * 0.8 / entries.length);
        return (
          <figure key={metric} className="rounded border border-ink/10 bg-white/65 px-3 py-2">
            <figcaption className="flex flex-wrap gap-3 px-1 py-1 text-xs">
              {entries.map((entry, index) => (
                <span key={entry.key} className="inline-flex items-center gap-1.5">
                  <span className="h-2 w-2 rounded-full" style={{ backgroundColor: colors[index % colors.length] }} />
                  {entry.label}
                </span>
              ))}
            </figcaption>
            <svg role="img" aria-label={`${entries[0].label}${bar ? "柱状图" : "趋势图"}`} viewBox="0 0 506 178" className="w-full">
              {[lowest, (lowest + highest) / 2, highest].map((tick) => (
                <g key={tick}>
                  <line x1="70" x2="480" y1={y(tick)} y2={y(tick)} stroke="#dcd5ca" />
                  <text x="65" y={y(tick) + 3} textAnchor="end" fontSize="9" fill="#5e574d">{formatValue.format(tick)}</text>
                </g>
              ))}
              {rows.map((row, index) => (index % tickSpacing === 0 || index === rows.length - 1) && (
                <text key={index} x={x(index)} y="168" textAnchor="middle" fontSize="9" fill="#5e574d">
                  {String(row[spec.x])}
                </text>
              ))}
              {entries.map((entry, index) => {
                const color = colors[index % colors.length];
                const points = rows.map((row, index) => ({
                  date: String(row[spec.x]), value: asNumber(row[entry.key]), x: x(index),
                })).filter((point) => Number.isFinite(point.value));
                if (bar) return (
                  <g key={entry.key}>
                    {points.map((point) => (
                      <rect key={point.date} x={point.x + (index - entries.length / 2) * width}
                        y={Math.min(y(0), y(point.value))} width={Math.max(0.5, width - 1)}
                        height={Math.abs(y(point.value) - y(0))} fill={color}>
                        <title>{point.date} {entry.label} {formatValue.format(point.value)}</title>
                      </rect>
                    ))}
                  </g>
                );
                return (
                  <g key={entry.key}>
                    <polyline
                      points={points.map((point) => `${point.x},${y(point.value)}`).join(" ")}
                      fill="none" stroke={color} strokeWidth="2"
                    />
                    {points.map((point) => (
                      <circle key={point.date} cx={point.x} cy={y(point.value)} r="3" fill={color}>
                        <title>{point.date} {entry.label} {formatValue.format(point.value)}</title>
                      </circle>
                    ))}
                  </g>
                );
              })}
            </svg>
          </figure>
        );
      })}
    </div>
  );
}
