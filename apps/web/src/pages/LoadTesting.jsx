import React, { useEffect, useMemo, useState } from "react";
import { api } from "../api/client.js";

const formatSeconds = (value) => value === null || value === undefined ? "-" : `${(value * 1000).toFixed(0)} ms`;
const formatRate = (value) => value === null || value === undefined ? "-" : `${value.toFixed(2)} tok/s`;
const formatMemory = (value) => value === null || value === undefined ? "N/A" : `${(value / 1024 ** 3).toFixed(2)} GiB`;
const shorten = (value) => value && value.length > 15 ? `${value.slice(0, 5)}...${value.slice(-10)}` : (value || "Not available");
const formatMetadata = (value, prefix = "") => {
  if (value === null || value === undefined || value === "") return "";
  if (typeof value !== "object") return `${prefix}${value}`;
  return Object.entries(value).flatMap(([key, item]) =>
    formatMetadata(item, `${prefix}${key}: `).split("\n")
  ).join("\n");
};

function Metadata({ value, indent = 0 }) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value !== "object") return <span>{String(value)}</span>;
  return Object.entries(value).map(([key, item]) => (
    <div key={`${indent}-${key}`} style={{ paddingLeft: `${indent * 2}ch` }}>
      <strong>{key}:</strong>{typeof item === "object" && item !== null ? <Metadata value={item} indent={indent + 1} /> : ` ${item}`}
    </div>
  ));
}

function MetricHelp() {
  return <details className="panel metric-help">
    <summary>What does each metric mean?</summary>
    <dl>
      <dt>TTFT (reasoning) p50</dt><dd>Median time until the first generated token of any kind arrives, including reasoning tokens that the server streams separately from the answer (<code>reasoning_content</code> or <code>reasoning</code>). It measures how fast the server starts generating. Older results do not have it ("-").</dd>
      <dt>TTFT (perceived) p50</dt><dd>Median time until the first visible answer token (<code>content</code>) arrives, which is when the user starts seeing text. For models that reason, it includes the thinking time when the server separates it, so it is larger than the reasoning TTFT; when reasoning is not separated (or the model does not reason) both are equal.</dd>
      <dt>Latency p95</dt><dd>Total time until the response is complete at the 95th percentile. It helps identify slow requests under load.</dd>
      <dt>Total output tok/s</dt><dd>Total output tokens per second across all requests at that concurrency level. It measures the effective serving capacity under load.</dd>
      <dt>Perceived tok/s</dt><dd>Average tokens per second for each individual response, measured from the first generated token (reasoning included) to the last. Reasoning tokens count as output.</dd>
      <dt>Errors</dt><dd>Failed requests relative to the total, displayed as failed/total.</dd>
      <dt>Memory avg / peak / p95 / delta</dt><dd>Memory attributed to the model server's processes: mean, maximum and p95 sampled during the test, and final minus initial usage. Docker uses summed process RSS; macOS uses process footprint.</dd>
      <dt>GPU avg / peak / p95 / delta</dt><dd>GPU memory attributed to those processes when available. Shared-memory figures can overlap and must not be added.</dd>
      <dt>max_concurrent_users</dt><dd>Requests the server was configured to decode at once (<code>MAX_CONCURRENT_USERS</code>). When it is below the row's concurrent users, the extra requests queued and the result measures that queueing; "provider default" means the runtime's own limit was used.</dd>
      <dt>max_context_length</dt><dd>Tokens (prompt plus output) each user could use (<code>MAX_CONTEXT_LENGTH</code>). "provider default" means the runtime sized its own context, so users may have been served in batches if they did not all fit; "not configurable" means the runtime has no safe context flag.</dd>
      <dt>prefix_cache</dt><dd>Whether the server could reuse the cached prompt prefix (<code>ENABLE_PREFIX_CACHE</code>). All users send the same prompt, so an enabled cache makes prefill, and therefore TTFT, optimistic.</dd>
      <dt>concurrent_users</dt><dd>Number of requests kept active simultaneously at that load level.</dd>
    </dl>
    <p className="metric-note">(*) indicates an estimated token count. Memory shows N/A when attribution is unavailable; sampling can miss short peaks.</p>
  </details>;
}

export default function LoadTesting() {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [sort, setSort] = useState({ key: "model", direction: "asc" });
  const [expanded, setExpanded] = useState({});

  useEffect(() => {
    api.getLoadTestingResults().then(setData).catch((e) => setError(e.message));
  }, []);

  const { concurrentUsers, rows: unsortedRows } = useMemo(() => {
    const results = data?.results || [];
    const levels = [...new Set(results.map((result) => result.concurrent_users))].sort((a, b) => a - b);
    const grouped = new Map();
    results.forEach((result) => {
      const signature = JSON.stringify(result.metadata || {});
      const mode = result.mode || "load";
      const key = `${result.model}\u0000${result.provider}\u0000${mode}\u0000${signature}`;
      if (!grouped.has(key)) grouped.set(key, { model: result.model, provider: result.provider, mode, metadata: result.metadata || {}, values: {} });
      grouped.get(key).values[result.concurrent_users] = result;
    });
    return { concurrentUsers: levels, rows: [...grouped.values()].sort((a, b) => a.model.localeCompare(b.model) || a.provider.localeCompare(b.provider)) };
  }, [data]);

  const toggleSort = (key) => setSort((current) => ({
    key,
    direction: current.key === key && current.direction === "asc" ? "desc" : "asc",
  }));
  const toggleMemory = (level, group) => {
    const isExpanded = !!expanded[level]?.[group];
    setExpanded((current) => ({
      ...current,
      [level]: { ...current[level], [group]: !isExpanded },
    }));
    const prefix = group === "memory" ? "memory" : "gpu_memory";
    if (isExpanded && ["peak", "p95", "delta"].some((metric) => sort.key === `${level}:${prefix}_${metric}_bytes`)) {
      setSort({ key: `${level}:${prefix}_mean_bytes`, direction: "asc" });
    }
  };
  const memoryColumns = (level) => [
    { key: "memory_mean_bytes", label: "Memory avg", group: "memory" },
    ...(expanded[level]?.memory ? [
      { key: "memory_peak_bytes", label: "Memory peak" },
      { key: "memory_p95_bytes", label: "Memory p95" },
      { key: "memory_delta_bytes", label: "Memory delta" },
    ] : []),
    { key: "gpu_memory_mean_bytes", label: "GPU avg", group: "gpu" },
    ...(expanded[level]?.gpu ? [
      { key: "gpu_memory_peak_bytes", label: "GPU peak" },
      { key: "gpu_memory_p95_bytes", label: "GPU p95" },
      { key: "gpu_memory_delta_bytes", label: "GPU delta" },
    ] : []),
  ];
  const indicator = (key) => sort.key === key ? (sort.direction === "asc" ? "▲" : "▼") : "";
  const metricValue = (row, key) => {
    if (key === "model") return row.model;
    if (key === "provider") return row.provider;
    const [level, metric] = key.split(":");
    return row.values[level]?.metrics?.[metric] ?? null;
  };
  const rows = [...unsortedRows].sort((a, b) => {
    const left = metricValue(a, sort.key);
    const right = metricValue(b, sort.key);
    if (left === right) return a.model.localeCompare(b.model) || a.provider.localeCompare(b.provider);
    if (left === null || left === undefined) return 1;
    if (right === null || right === undefined) return -1;
    const comparison = typeof left === "number" && typeof right === "number"
      ? left - right
      : String(left).localeCompare(String(right), undefined, { numeric: true, sensitivity: "base" });
    return sort.direction === "asc" ? comparison : -comparison;
  });

  if (error) return <div className="panel error-text">Failed to load load_testing results: {error}</div>;
  if (!data) return <div className="panel">Loading load_testing results...</div>;
  if (!rows.length) return <div><h1>Load testing</h1><p className="subtitle">Concurrent streaming performance by model and provider.</p><MetricHelp /><div className="panel">No load_testing tests yet. Add a <code>load_testing</code> section to an experiment YAML and run it.</div></div>;

  // Keep model groups together when rows are sorted by a provider metric.
  const groupedRows = [...new Set(rows.map((row) => row.model))].flatMap((model) => rows.filter((row) => row.model === model));
  let previousModel = null;
  const modelCounts = groupedRows.reduce((counts, row) => ({ ...counts, [row.model]: (counts[row.model] || 0) + 1 }), {});
  return (
    <div>
      <h1>Load testing</h1>
      <p className="subtitle">Streaming performance under concurrent load. TTFT is time to first token; output throughput may be estimated when the provider does not report token usage.</p>
      <MetricHelp />
      <div className="panel" style={{ overflowX: "auto" }}>
        <table className="load_testing-table">
          <thead>
            <tr><th rowSpan="2" className="sortable-header" onClick={() => toggleSort("model")}>Model {indicator("model")}</th><th rowSpan="2">Provider</th><th rowSpan="2">Metadata</th>{concurrentUsers.map((level) => <th key={level} colSpan={6 + memoryColumns(level).length} className="group-header">{level} concurrent users</th>)}</tr>
            <tr>{concurrentUsers.flatMap((level) => [<th key={`${level}-ttft-reasoning`} className="sortable-header metric-group-start" onClick={() => toggleSort(`${level}:ttft_reasoning_p50_seconds`)}>TTFT (reasoning) p50 {indicator(`${level}:ttft_reasoning_p50_seconds`)}</th>, <th key={`${level}-ttft`} className="sortable-header" onClick={() => toggleSort(`${level}:ttft_p50_seconds`)}>TTFT (perceived) p50 {indicator(`${level}:ttft_p50_seconds`)}</th>, <th key={`${level}-latency`} className="sortable-header" onClick={() => toggleSort(`${level}:latency_p95_seconds`)}>Latency p95 {indicator(`${level}:latency_p95_seconds`)}</th>, <th key={`${level}-perceived`} className="sortable-header" onClick={() => toggleSort(`${level}:perceived_tokens_per_second_mean`)}>Perceived tok/s {indicator(`${level}:perceived_tokens_per_second_mean`)}</th>, <th key={`${level}-rate`} className="sortable-header" onClick={() => toggleSort(`${level}:output_tokens_per_second`)}>Total output tok/s {indicator(`${level}:output_tokens_per_second`)}</th>, ...memoryColumns(level).map(({ key, label, group }) => <th key={`${level}-${key}`} className="sortable-header" onClick={() => toggleSort(`${level}:${key}`)}><span className="memory-header"><span className="memory-label">{label.split(" ").map((word, index) => <span key={word}>{word}{index === 1 && <> {indicator(`${level}:${key}`)}</>}</span>)}</span>{group && <button type="button" className="metric-expander" aria-expanded={!!expanded[level]?.[group]} aria-label={`${expanded[level]?.[group] ? "Hide" : "Show"} ${group === "gpu" ? "GPU" : "memory"} details for ${level} concurrent users`} title={`${expanded[level]?.[group] ? "Hide" : "Show"} details`} onClick={(event) => { event.stopPropagation(); toggleMemory(level, group); }}>{expanded[level]?.[group] ? "−" : "+"}</button>}</span></th>), <th key={`${level}-errors`} className="sortable-header" onClick={() => toggleSort(`${level}:error_rate`)}>Errors {indicator(`${level}:error_rate`)}</th>])}</tr>
          </thead>
          <tbody>
            {groupedRows.map((row) => {
              const showModel = row.model !== previousModel;
              previousModel = row.model;
              const incompatibleLevels = Object.entries(row.values).filter(([, result]) => result.status === "Incompatible");
              return <tr key={`${row.model}-${row.provider}-${row.mode}-${JSON.stringify(row.metadata)}`}>
                {showModel && <td rowSpan={modelCounts[row.model]}><a href={`/model/${encodeURIComponent(row.model)}?from=load_testing`}>{row.model}</a></td>}
                <td>{row.provider}</td><td title={formatMetadata(row.metadata)} style={{ textAlign: "left" }}><Metadata value={{ ...(row.metadata.common || {}), ...(row.metadata.extra_conf || {}), ...(row.metadata.resources || {}), mode: row.mode, input: shorten(Object.values(row.values)[0]?.input_filename || Object.values(row.values)[0]?.input || "") }} />{incompatibleLevels.length > 0 && <div className="incompatible-status" title={incompatibleLevels.map(([level, result]) => `${level}: ${result.metadata?.common?.vision_compatibility || result.metrics?.errors?.join(", ") || "Incompatible"}`).join("\n")}><strong>Incompatible Test Conf</strong></div>}</td>
                {concurrentUsers.flatMap((level) => {
                  const result = row.values[level];
                  const metrics = result?.metrics;
                  return [
                    <td key={`${level}-ttft-reasoning`} className="metric-group-start">{result?.status === "Incompatible" ? "—" : formatSeconds(metrics?.ttft_reasoning_p50_seconds)}</td>,
                    <td key={`${level}-ttft`}>{result?.status === "Incompatible" ? "—" : formatSeconds(metrics?.ttft_p50_seconds)}</td>,
                    <td key={`${level}-latency`}>{result?.status === "Incompatible" ? "—" : formatSeconds(metrics?.latency_p95_seconds)}</td>,
                    <td key={`${level}-perceived`}>{result?.status === "Incompatible" ? "—" : <>{formatRate(metrics?.perceived_tokens_per_second_mean)}{metrics?.tokens_estimated ? "*" : ""}</>}</td>,
                    <td key={`${level}-rate`}>{result?.status === "Incompatible" ? "—" : <>{formatRate(metrics?.output_tokens_per_second)}{metrics?.tokens_estimated ? "*" : ""}</>}</td>,
                    ...memoryColumns(level).map(({ key }) => <td key={`${level}-${key}`} title={metrics?.memory_source || ""}>{result?.status === "Incompatible" ? "—" : result ? formatMemory(metrics?.[key]) : "-"}</td>),
                    <td key={`${level}-errors`}>{result?.status === "Incompatible" ? "—" : metrics ? `${metrics.failed_requests}/${metrics.requests}` : "-"}</td>,
                  ];
                })}
              </tr>;
            })}
          </tbody>
        </table>
      </div>
      <p className="subtitle">* Token count estimated from generated text because the provider did not return completion-token usage.</p>
    </div>
  );
}
