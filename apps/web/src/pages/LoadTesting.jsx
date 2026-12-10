import React, { useEffect, useMemo, useState } from "react";
import { api } from "../api/client.js";

const formatSeconds = (value) => value === null || value === undefined ? "-" : `${(value * 1000).toFixed(0)} ms`;
const formatRate = (value) => value === null || value === undefined ? "-" : `${value.toFixed(2)} tok/s`;
const BYTES_PER_GB = 1024 ** 3; // the same GB as MAX_MEMORY
const formatGigabytes = (value) => value === null || value === undefined ? "N/A" : `${(value / BYTES_PER_GB).toFixed(2)} GB`;
const formatPercent = (value) => value === null || value === undefined ? "N/A" : `${value.toFixed(value < 10 ? 1 : 0)}%`;
const shorten = (value) => value && value.length > 15 ? `${value.slice(0, 5)}...${value.slice(-10)}` : (value || "Not available");
const formatMetadata = (value, prefix = "") => {
  if (value === null || value === undefined || value === "") return "";
  if (typeof value !== "object") return `${prefix}${value}`;
  return Object.entries(value).flatMap(([key, item]) =>
    formatMetadata(item, `${prefix}${key}: `).split("\n")
  ).join("\n");
};

// What each concurrency level shows about the server's consumption. The first column
// of a group is always visible; the "+" next to it reveals the others.
const bytesGroup = (prefix, label) => ({
  head: { key: `${prefix}_mean_bytes`, label: `${label} avg` },
  more: [["peak", "peak"], ["p95", "p95"], ["delta", "delta"]].map(([stat, text]) => ({ key: `${prefix}_${stat}_bytes`, label: `${label} ${text}` })),
});
const percentGroup = (prefix, label) => ({
  head: { key: `${prefix}_mean_percent`, label: `${label} avg` },
  more: [["peak", "peak"], ["p95", "p95"]].map(([stat, text]) => ({ key: `${prefix}_${stat}_percent`, label: `${label} ${text}` })),
});

// RAM and VRAM in GB. A unified-memory machine has one pool that the GPU shares, so its
// column is headed "RAM" over "GPU"; the VRAM columns only exist when some result has
// dedicated GPU memory.
function resourceGroups({ unified, hasVram }) {
  return [
    { group: "memory", name: unified ? "RAM and GPU memory" : "RAM", format: formatGigabytes, source: "memory_source", ...bytesGroup("memory", unified ? "RAM GPU" : "RAM") },
    ...(hasVram ? [{ group: "gpu", name: "VRAM", format: formatGigabytes, source: "memory_source", ...bytesGroup("gpu_memory", "VRAM") }] : []),
    { group: "cpu", name: "CPU", format: formatPercent, source: "cpu_source", ...percentGroup("cpu", "CPU") },
    { group: "gpuload", name: "GPU load", format: formatPercent, source: "gpu_utilization_source", ...percentGroup("gpu_utilization", "GPU load") },
  ];
}

function memoryLayout(results) {
  const measured = results.map((result) => result.metrics).filter((metrics) => metrics?.memory_mean_bytes != null);
  const unified = measured.length > 0 && measured.every((metrics) => metrics.memory_type === "Unified");
  return {
    unified,
    mixed: !unified && measured.some((metrics) => metrics.memory_type === "Unified"),
    hasVram: results.some((result) => result.metrics?.gpu_memory_mean_bytes != null),
  };
}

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
      <dt>RAM (RAM GPU) avg / peak / p95 / delta</dt><dd>Memory in GB (2<sup>30</sup> bytes, the same GB as <code>MAX_MEMORY</code>) attributed to the model server's processes: mean, maximum and p95 sampled during the test, and final minus initial usage. Docker templates sum the container's process RSS; native servers sum the launched process tree (macOS process footprint, Linux RSS). On a unified-memory machine (Apple silicon, or a provider with <code>memory_type: unified</code>) the GPU uses that same memory, so the column is headed <strong>RAM GPU</strong> and there is no separate VRAM figure.</dd>
      <dt>VRAM avg / peak / p95 / delta</dt><dd>Dedicated GPU memory in GB held by those processes (NVIDIA, read per process). The columns only appear when at least one result has it, so they are absent for unified-memory machines and CPU-only runs.</dd>
      <dt>CPU avg / peak / p95</dt><dd>CPU used by the model server's own processes (the launched process tree or the container's processes), as a percentage of one core: 100% is one core fully busy and 400% is four. The average is the CPU time used divided by the time that passed during that level; peak and p95 are taken over windows of at least one second, and longer for Docker, whose process list only counts whole seconds. Processes that exit mid-test are not counted.</dd>
      <dt>GPU load avg / peak / p95</dt><dd>How busy the GPU was, in percent, read for the whole device (Apple <code>ioreg</code>, NVIDIA <code>nvidia-smi</code>); neither attributes load to a process, so other programs using the GPU are counted too. It is N/A unless the server can be using the GPU: it is measured always for native servers on a Mac, elsewhere only with NVIDIA memory held by the server, and never for Docker on a Mac, where the container cannot reach the GPU.</dd>
      <dt>memory_limit</dt><dd>Cap applied to the server (<code>MAX_MEMORY</code> or the <code>memory_limit</code> option) in GB or as a share of the device, so providers can be compared on the same budget. <em>not configurable: reason (ignored)</em> means the runtime cannot be capped and ran without a limit, so its row is not comparable with capped ones; "none" means no limit was asked for.</dd>
      <dt>max_concurrent_users</dt><dd>Requests the server was configured to decode at once (<code>MAX_CONCURRENT_USERS</code>). When it is below the row's concurrent users, the extra requests queued and the result measures that queueing; "provider default" means the runtime's own limit was used; "not configurable" means the server has no flag for it (Magnitude, Ollama, remote endpoints), so it may have queued users.</dd>
      <dt>max_context_length</dt><dd>Tokens (prompt plus output) each user could use (<code>MAX_CONTEXT_LENGTH</code>). "provider default" means the launcher passed no context flag, so the runtime sized its own and users may have been served in batches if they did not all fit (the llama.cpp launchers default to 4096 tokens per user and show that number); "not configurable" means the runtime has no safe context flag.</dd>
      <dt>prefix_cache</dt><dd>Whether the server could reuse the cached prompt prefix. All users send the same prompt, so an enabled cache makes prefill, and therefore TTFT, optimistic. Load tests always run with it disabled (<code>ENABLE_PREFIX_CACHE</code> is refused for experiments with load testing); <em>minimized</em> (mlx-lm) means its prompt cache could not be turned off and was cut to one entry, so prefill may still be optimistic; <em>not configurable</em> means the server has no switch for it (Ollama, Magnitude, FreeToken-metal, remote endpoints), so its numbers may be cache-assisted.</dd>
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

  const { concurrentUsers, layout, rows: unsortedRows } = useMemo(() => {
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
    return {
      concurrentUsers: levels,
      layout: memoryLayout(results),
      rows: [...grouped.values()].sort((a, b) => a.model.localeCompare(b.model) || a.provider.localeCompare(b.provider)),
    };
  }, [data]);
  const groups = resourceGroups(layout);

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
    const { head, more } = groups.find((item) => item.group === group);
    if (isExpanded && more.some(({ key }) => sort.key === `${level}:${key}`)) {
      setSort({ key: `${level}:${head.key}`, direction: "asc" });
    }
  };
  const memoryColumns = (level) => groups.flatMap(({ group, format, source, head, more }) => [
    { ...head, group, format, source },
    ...(expanded[level]?.[group] ? more.map((column) => ({ ...column, format, source })) : []),
  ]);
  // With unified and dedicated-memory machines in one table, a unified value says what it covers.
  const cellText = (group, format, key, metrics) => {
    const text = format(metrics?.[key]);
    return group === "memory" && layout.mixed && metrics?.memory_type === "Unified" && metrics?.[key] != null ? `${text} (RAM+GPU)` : text;
  };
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
            <tr>{concurrentUsers.flatMap((level) => [<th key={`${level}-ttft-reasoning`} className="sortable-header metric-group-start" onClick={() => toggleSort(`${level}:ttft_reasoning_p50_seconds`)}>TTFT (reasoning) p50 {indicator(`${level}:ttft_reasoning_p50_seconds`)}</th>, <th key={`${level}-ttft`} className="sortable-header" onClick={() => toggleSort(`${level}:ttft_p50_seconds`)}>TTFT (perceived) p50 {indicator(`${level}:ttft_p50_seconds`)}</th>, <th key={`${level}-latency`} className="sortable-header" onClick={() => toggleSort(`${level}:latency_p95_seconds`)}>Latency p95 {indicator(`${level}:latency_p95_seconds`)}</th>, <th key={`${level}-perceived`} className="sortable-header" onClick={() => toggleSort(`${level}:perceived_tokens_per_second_mean`)}>Perceived tok/s {indicator(`${level}:perceived_tokens_per_second_mean`)}</th>, <th key={`${level}-rate`} className="sortable-header" onClick={() => toggleSort(`${level}:output_tokens_per_second`)}>Total output tok/s {indicator(`${level}:output_tokens_per_second`)}</th>, ...memoryColumns(level).map(({ key, label, group }) => <th key={`${level}-${key}`} className="sortable-header" onClick={() => toggleSort(`${level}:${key}`)}><span className="memory-header"><span className="memory-label">{label.split(" ").map((word, index, words) => <span key={word}>{word}{index === words.length - 1 && <> {indicator(`${level}:${key}`)}</>}</span>)}</span>{group && <button type="button" className="metric-expander" aria-expanded={!!expanded[level]?.[group]} aria-label={`${expanded[level]?.[group] ? "Hide" : "Show"} ${groups.find((item) => item.group === group).name} details for ${level} concurrent users`} title={`${expanded[level]?.[group] ? "Hide" : "Show"} details`} onClick={(event) => { event.stopPropagation(); toggleMemory(level, group); }}>{expanded[level]?.[group] ? "−" : "+"}</button>}</span></th>), <th key={`${level}-errors`} className="sortable-header" onClick={() => toggleSort(`${level}:error_rate`)}>Errors {indicator(`${level}:error_rate`)}</th>])}</tr>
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
                    ...memoryColumns(level).map(({ key, group, format, source }) => <td key={`${level}-${key}`} title={metrics?.[source] || ""}>{result?.status === "Incompatible" ? "—" : result ? cellText(group, format, key, metrics) : "-"}</td>),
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
