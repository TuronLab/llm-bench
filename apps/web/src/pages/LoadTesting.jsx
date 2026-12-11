import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { api } from "../api/client.js";
import { exportLoadTestingXlsx } from "../lib/loadTestingExport.js";
import { reasoningTtftSeconds } from "../lib/ttft.js";

const formatSeconds = (value) => value === null || value === undefined ? "-" : `${(value * 1000).toFixed(0)} ms`;
const formatRate = (value) => value === null || value === undefined ? "-" : `${value.toFixed(2)} tok/s`;
const BYTES_PER_GB = 1024 ** 3; // the same GB as MAX_MEMORY
const formatGigabytes = (value) => value === null || value === undefined ? "N/A" : `${(value / BYTES_PER_GB).toFixed(2)} GB`;
const shorten = (value) => value && value.length > 15 ? `${value.slice(0, 5)}...${value.slice(-10)}` : (value || "Not available");
const formatMetadata = (value, prefix = "") => {
  if (value === null || value === undefined || value === "") return "";
  if (typeof value !== "object") return `${prefix}${value}`;
  return Object.entries(value).flatMap(([key, item]) =>
    formatMetadata(item, `${prefix}${key}: `).split("\n")
  ).join("\n");
};

// Memory consumed by the server, in GB. Only the average is always visible; the "+" next to
// them reveals peak and p95.
const bytesGroup = (prefix, label) => ({
  heads: [["mean", "avg"]].map(([stat, text]) => ({ key: `${prefix}_${stat}_bytes`, label: `${label} ${text}` })),
  more: [["peak", "peak"], ["p95", "p95"]].map(([stat, text]) => ({ key: `${prefix}_${stat}_bytes`, label: `${label} ${text}` })),
});

// How the spreadsheet export writes each group: unit in the header, raw value scaled to it.
const MEMORY_UNITS = { unit: "GB", scale: 1 / BYTES_PER_GB, numFmt: "0.00" };
const hasMemory = (metrics) => metrics?.memory_mean_bytes != null;
const isUnifiedMemory = (metrics) => hasMemory(metrics) && metrics.memory_type === "Unified";
const isSeparateRam = (metrics) => hasMemory(metrics) && metrics.memory_type !== "Unified";
const hasVramFigures = (metrics) => metrics?.gpu_memory_mean_bytes != null;

// A unified-memory machine (any Mac, an NVIDIA Spark) has one pool that the GPU shares, so it
// gets a single column headed "RAM" over "GPU". A machine with a dedicated GPU gets a RAM
// column and a VRAM column. Each group only exists when some result needs it, and a row only
// fills the groups that describe its machine.
function resourceGroups({ hasUnified, hasSeparateRam, hasVram }) {
  const base = { format: formatGigabytes, source: "memory_source", ...MEMORY_UNITS };
  return [
    ...(hasUnified ? [{ ...base, group: "unified", name: "RAM and GPU memory", applies: isUnifiedMemory, ...bytesGroup("memory", "RAM GPU") }] : []),
    ...(hasSeparateRam ? [{ ...base, group: "memory", name: "RAM", applies: isSeparateRam, ...bytesGroup("memory", "RAM") }] : []),
    ...(hasVram ? [{ ...base, group: "gpu", name: "VRAM", applies: hasVramFigures, ...bytesGroup("gpu_memory", "VRAM") }] : []),
  ];
}

function memoryLayout(results) {
  const metrics = results.map((result) => result.metrics);
  return {
    hasUnified: metrics.some(isUnifiedMemory),
    hasSeparateRam: metrics.some(isSeparateRam),
    hasVram: metrics.some(hasVramFigures),
  };
}

const rateCell = (key) => (metrics) => <>{formatRate(metrics?.[key])}{metrics?.tokens_estimated ? "*" : ""}</>;
// Columns before and after the memory ones. A column whose values are all empty is not shown.
const LEADING_COLUMNS = [
  { key: "ttft_reasoning_p50_seconds", label: "TTFT (reasoning) p50", value: reasoningTtftSeconds, cell: (metrics) => formatSeconds(reasoningTtftSeconds(metrics)) },
  { key: "ttft_p50_seconds", label: "TTFT (perceived) p50", cell: (metrics) => formatSeconds(metrics?.ttft_p50_seconds) },
  { key: "latency_p95_seconds", label: "Latency p95", cell: (metrics) => formatSeconds(metrics?.latency_p95_seconds) },
  { key: "perceived_tokens_per_second_mean", label: "Perceived tok/s", cell: rateCell("perceived_tokens_per_second_mean") },
  { key: "output_tokens_per_second", label: "Total output tok/s", cell: rateCell("output_tokens_per_second") },
];
const ERRORS_COLUMN = { key: "error_rate", valueKey: "requests", label: "Errors", cell: (metrics) => metrics ? `${metrics.failed_requests}/${metrics.requests}` : "-" };
const measured = (results) => results.filter((result) => result.status !== "Incompatible");

function Metadata({ value, indent = 0 }) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value !== "object") return <span>{String(value)}</span>;
  return Object.entries(value).map(([key, item]) => (
    <div key={`${indent}-${key}`} style={{ paddingLeft: `${indent * 2}ch` }}>
      <strong>{key}:</strong>{typeof item === "object" && item !== null ? <Metadata value={item} indent={indent + 1} /> : ` ${item}`}
    </div>
  ));
}

// The statistics of a memory group; peak and p95 are behind the "+" of the table header.
function MemoryStats({ showMore }) {
  return <ul className="metric-stats">
    <li><strong>avg</strong>: mean of the samples taken during the level.</li>
    {showMore && <li><strong>peak</strong> (+): highest sample.</li>}
    {showMore && <li><strong>p95</strong> (+): 95th percentile, less sensitive than the peak to one spike.</li>}
  </ul>;
}

// `visible` lists the metrics that have data (null shows them all); the others are left out.
function MetricHelp({ visible = null }) {
  const show = (id) => !visible || visible.has(id);
  return <details className="panel metric-help">
    <summary>What does each metric mean?</summary>
    <dl>
      {show("ttft_reasoning_p50_seconds") && <><dt>TTFT (reasoning) p50</dt><dd>Median time until the first generated token of any kind arrives, including reasoning tokens that the server streams separately from the answer (<code>reasoning_content</code> or <code>reasoning</code>). It measures how fast the server starts generating. It is left empty ("-") when it equals the perceived TTFT, which means the model did not reason (or the server does not separate its reasoning), and the column disappears if that happens everywhere.</dd></>}
      {show("ttft_p50_seconds") && <><dt>TTFT (perceived) p50</dt><dd>Median time until the first visible answer token (<code>content</code>) arrives, which is when the user starts seeing text. For models that reason, it includes the thinking time when the server separates it, so it is larger than the reasoning TTFT; when reasoning is not separated (or the model does not reason) both are equal.</dd></>}
      {show("latency_p95_seconds") && <><dt>Latency p95</dt><dd>Total time until the response is complete at the 95th percentile. It helps identify slow requests under load.</dd></>}
      {show("output_tokens_per_second") && <><dt>Total output tok/s</dt><dd>Server throughput: all tokens generated by all users, divided by the time the whole level took (from the first request sent to the last response finished). It grows with more users until the server saturates; with short answers, waiting and prompt processing take most of that time, so it can be below what one user perceives.</dd></>}
      {show("perceived_tokens_per_second_mean") && <><dt>Perceived tok/s</dt><dd>Speed one user sees while text streams: the average, over the requests, of its tokens divided by the time between its first and last token (waiting before the first token is excluded; reasoning tokens count). It usually drops as users are added, because the server shares its capacity.</dd></>}
      {show("error_rate") && <><dt>Errors</dt><dd>Failed requests relative to the total, displayed as failed/total.</dd></>}
      {show("unified") && <><dt>RAM GPU</dt><dd>Server memory in GB (2<sup>30</sup> bytes) on unified-memory machines (any Mac, NVIDIA Spark), where the GPU shares the RAM.<MemoryStats showMore={show("more")} /></dd></>}
      {show("memory") && <><dt>RAM</dt><dd>System RAM used by the server on machines with a dedicated GPU, and by Docker servers on a Mac. A row only fills the columns of its own machine; the others show "-".<MemoryStats showMore={show("more")} /></dd></>}
      {show("gpu") && <><dt>VRAM</dt><dd>Dedicated GPU memory held by the server (NVIDIA).<MemoryStats showMore={show("more")} /></dd></>}
      <dt>memory_limit</dt><dd>Cap applied to the server (<code>MAX_MEMORY</code> or the <code>memory_limit</code> option) in GB or as a share of the device, so providers can be compared on the same budget. <em>not configurable: reason (ignored)</em> means the runtime cannot be capped and ran without a limit, so its row is not comparable with capped ones; "none" means no limit was asked for.</dd>
      <dt>max_concurrent_users</dt><dd>Requests the server was configured to decode at once (<code>MAX_CONCURRENT_USERS</code>). When it is below the row's concurrent users, the extra requests queued and the result measures that queueing; "provider default" means the runtime's own limit was used; "not configurable" means the server has no flag for it (Magnitude, Ollama, remote endpoints), so it may have queued users.</dd>
      <dt>max_context_length</dt><dd>Tokens (prompt plus output) each user could use (<code>MAX_CONTEXT_LENGTH</code>). "provider default" means the launcher passed no context flag, so the runtime sized its own and users may have been served in batches if they did not all fit (the llama.cpp launchers default to 4096 tokens per user and show that number); "not configurable" means the runtime has no safe context flag.</dd>
      <dt>prefix_cache</dt><dd>Whether the server could reuse the cached prompt prefix. All users send the same prompt, so an enabled cache makes prefill, and therefore TTFT, optimistic. Load tests always run with it disabled (<code>ENABLE_PREFIX_CACHE</code> is refused for experiments with load testing); <em>minimized</em> (mlx-lm) means its prompt cache could not be turned off and was cut to one entry, so prefill may still be optimistic; <em>not configurable</em> means the server has no switch for it (Ollama, Magnitude, FreeToken-metal, remote endpoints), so its numbers may be cache-assisted.</dd>
      <dt>concurrent_users</dt><dd>Number of requests kept active simultaneously at that load level.</dd>
    </dl>
    <p className="metric-note">(*) indicates an estimated token count. Memory shows N/A when attribution is unavailable; sampling can miss short peaks.</p>
  </details>;
}

const TABLE_VIEWPORT_MARGIN = 12; // px kept free around the table
const MIN_TABLE_HEIGHT = 240;
const UNSORTED_KEYS = ["model", "provider"];
const compareValues = (left, right, direction) => {
  if (left === right) return 0;
  if (left === null || left === undefined) return 1;
  if (right === null || right === undefined) return -1;
  const comparison = typeof left === "number" && typeof right === "number"
    ? left - right
    : String(left).localeCompare(String(right), undefined, { numeric: true, sensitivity: "base" });
  return direction === "asc" ? comparison : -comparison;
};

// One config = one provider run (same model, provider, mode and metadata); it has one result per
// concurrent-users level, which the table shows as one row each.
function groupConfigs(results) {
  const grouped = new Map();
  results.forEach((result) => {
    const mode = result.mode || "load";
    const key = `${result.model}\u0000${result.provider}\u0000${mode}\u0000${JSON.stringify(result.metadata || {})}`;
    if (!grouped.has(key)) grouped.set(key, { key, model: result.model, provider: result.provider, mode, metadata: result.metadata || {}, rows: [] });
    grouped.get(key).rows.push(result);
  });
  return [...grouped.values()];
}

// Models stay together; within a model the providers are ordered, and within a provider the rows.
function orderConfigs(configs, sort) {
  const modelOrder = [...new Set(configs.map((config) => config.model))]
    .sort((a, b) => compareValues(a, b, sort.key === "model" ? sort.direction : "asc"));
  const rowKey = UNSORTED_KEYS.includes(sort.key) ? "concurrent_users" : sort.key.split(".").pop(); // "group.metric" ids -> metric
  const rowValue = (result) => rowKey === "concurrent_users" ? result.concurrent_users : result.metrics?.[rowKey] ?? null;
  const rowDirection = UNSORTED_KEYS.includes(sort.key) ? "asc" : sort.direction;
  return modelOrder.flatMap((model) => configs
    .filter((config) => config.model === model)
    .sort((a, b) => compareValues(a.provider, b.provider, sort.key === "provider" ? sort.direction : "asc"))
    .map((config) => ({ ...config, rows: [...config.rows].sort((a, b) => compareValues(rowValue(a), rowValue(b), rowDirection) || a.concurrent_users - b.concurrent_users) })));
}

export default function LoadTesting() {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [sort, setSort] = useState({ key: "model", direction: "asc" });
  const [expanded, setExpanded] = useState({});

  useEffect(() => {
    api.getLoadTestingResults().then(setData).catch((e) => setError(e.message));
  }, []);

  const { layout, configs: unorderedConfigs } = useMemo(() => {
    const results = data?.results || [];
    return { layout: memoryLayout(results), configs: groupConfigs(results) };
  }, [data]);
  const groups = resourceGroups(layout);
  const configs = useMemo(() => orderConfigs(unorderedConfigs, sort), [unorderedConfigs, sort]);

  // The metadata cell spans every row of its config and is usually the tallest thing in the
  // group, so each row gets an equal share of its height instead of letting the browser
  // distribute the surplus unevenly.
  const metadataRefs = useRef({});
  const [rowHeights, setRowHeights] = useState({});
  const measureRowHeights = useCallback(() => {
    const next = {};
    configs.forEach((config) => {
      const content = metadataRefs.current[config.key];
      if (!content) return;
      const cellStyle = getComputedStyle(content.parentElement);
      const padding = parseFloat(cellStyle.paddingTop) + parseFloat(cellStyle.paddingBottom);
      next[config.key] = Math.ceil((content.getBoundingClientRect().height + padding) / config.rows.length);
    });
    setRowHeights((current) => {
      const same = Object.keys(next).length === Object.keys(current).length && Object.entries(next).every(([key, value]) => current[key] === value);
      return same ? current : next;
    });
  }, [configs]);
  useLayoutEffect(measureRowHeights, [measureRowHeights, expanded, data]);
  useEffect(() => {
    window.addEventListener("resize", measureRowHeights);
    return () => window.removeEventListener("resize", measureRowHeights);
  }, [measureRowHeights]);

  const results = useMemo(() => measured(data?.results || []), [data]);
  const leadingColumns = LEADING_COLUMNS.filter(({ key, value }) => results.some((result) => (value ? value(result.metrics) : result.metrics?.[key]) != null));
  const showErrors = results.some((result) => result.metrics?.requests != null);
  const hasMemoryValue = (memoryGroup, key) => results.some((result) => memoryGroup.applies(result.metrics) && result.metrics[key] != null);
  const visibleHelp = useMemo(() => new Set([
    ...leadingColumns.map(({ key }) => key),
    ...(showErrors ? ["error_rate"] : []),
    ...groups.filter((memoryGroup) => hasMemoryValue(memoryGroup, memoryGroup.heads[0].key)).map(({ group }) => group),
    ...(groups.some((memoryGroup) => memoryGroup.more.some(({ key }) => hasMemoryValue(memoryGroup, key))) ? ["more"] : []),
  ]), [results, groups]); // eslint-disable-line react-hooks/exhaustive-deps

  // The table scrolls inside the viewport: its height is whatever fits between its top edge and
  // the bottom of the window, so the horizontal scrollbar is always in view while the table is.
  const tableRef = useRef(null);
  const [tableMaxHeight, setTableMaxHeight] = useState(null);
  const fitTable = useCallback(() => {
    if (!tableRef.current) return;
    const top = Math.max(tableRef.current.getBoundingClientRect().top, TABLE_VIEWPORT_MARGIN);
    setTableMaxHeight(Math.max(MIN_TABLE_HEIGHT, Math.floor(window.innerHeight - top - TABLE_VIEWPORT_MARGIN)));
  }, []);
  useLayoutEffect(fitTable, [fitTable, data]);
  useEffect(() => {
    window.addEventListener("scroll", fitTable, { passive: true });
    window.addEventListener("resize", fitTable);
    return () => { window.removeEventListener("scroll", fitTable); window.removeEventListener("resize", fitTable); };
  }, [fitTable]);

  const toggleSort = (key) => setSort((current) => ({
    key,
    direction: current.key === key && current.direction === "asc" ? "desc" : "asc",
  }));
  const toggleMemory = (group) => {
    const isExpanded = !!expanded[group];
    setExpanded((current) => ({ ...current, [group]: !isExpanded }));
    const { heads, more } = groups.find((item) => item.group === group);
    if (isExpanded && more.some(({ key }) => sort.key === `${group}.${key}`)) setSort({ key: `${group}.${heads[0].key}`, direction: "asc" });
  };
  const memoryColumns = groups.flatMap((memoryGroup) => {
    const withId = (column) => ({ ...column, id: `${memoryGroup.group}.${column.key}`, memoryGroup });
    const heads = memoryGroup.heads.filter(({ key }) => hasMemoryValue(memoryGroup, key)).map(withId);
    const more = expanded[memoryGroup.group] ? memoryGroup.more.filter(({ key }) => hasMemoryValue(memoryGroup, key)).map(withId) : [];
    // The "+" sits on the last always-visible column and only exists when there is more to show.
    const hasMore = memoryGroup.more.some(({ key }) => hasMemoryValue(memoryGroup, key));
    return [...heads.map((column, index) => ({ ...column, expander: hasMore && index === heads.length - 1 })), ...more];
  });
  const indicator = (key) => sort.key === key ? (sort.direction === "asc" ? "▲" : "▼") : "";
  const sortableHeader = (key, label, className = "") => <th key={key} className={`sortable-header ${className}`} onClick={() => toggleSort(key)}>{label} {indicator(key)}</th>;

  if (error) return <div className="panel error-text">Failed to load load_testing results: {error}</div>;
  if (!data) return <div className="panel">Loading load_testing results...</div>;
  if (!configs.length) return <div><h1>Load testing</h1><p className="subtitle">Concurrent streaming performance by model and provider.</p><MetricHelp /><div className="panel">No load_testing tests yet. Add a <code>load_testing</code> section to an experiment YAML and run it.</div></div>;

  const modelCounts = configs.reduce((counts, config) => ({ ...counts, [config.model]: (counts[config.model] || 0) + config.rows.length }), {});
  let previousModel = null;
  return (
    <div>
      <div className="page-header">
        <h1>Load testing</h1>
        <button type="button" className="secondary" onClick={() => exportLoadTestingXlsx(configs, groups)}>Export to Excel</button>
      </div>
      <p className="subtitle">Streaming performance under concurrent load, one row per concurrent-users level. TTFT is time to first token; output throughput may be estimated when the provider does not report token usage.</p>
      <MetricHelp visible={visibleHelp} />
      <div className="panel table-scroll" ref={tableRef} style={tableMaxHeight ? { maxHeight: tableMaxHeight } : undefined}>
        <table className="load_testing-table">
          <thead>
            <tr>
              {sortableHeader("model", "Model")}
              <th onClick={() => toggleSort("provider")} className="sortable-header">Provider {indicator("provider")}</th>
              <th>Metadata</th>
              {sortableHeader("concurrent_users", "Concurrent users", "metric-group-start")}
              {leadingColumns.map(({ key, label }) => sortableHeader(key, label))}
              {memoryColumns.map(({ id, label, memoryGroup, expander }) => <th key={id} className="sortable-header" onClick={() => toggleSort(id)}><span className="memory-header"><span className="memory-label">{label.split(" ").map((word, index, words) => <span key={word}>{word}{index === words.length - 1 && <> {indicator(id)}</>}</span>)}</span>{expander && <button type="button" className="metric-expander" aria-expanded={!!expanded[memoryGroup.group]} aria-label={`${expanded[memoryGroup.group] ? "Hide" : "Show"} ${memoryGroup.name} details`} title={`${expanded[memoryGroup.group] ? "Hide" : "Show"} peak and p95`} onClick={(event) => { event.stopPropagation(); toggleMemory(memoryGroup.group); }}>{expanded[memoryGroup.group] ? "−" : "+"}</button>}</span></th>)}
              {showErrors && sortableHeader(ERRORS_COLUMN.key, ERRORS_COLUMN.label)}
            </tr>
          </thead>
          <tbody>
            {configs.flatMap((config) => {
              const incompatible = config.rows.filter((result) => result.status === "Incompatible");
              const first = config.rows[0];
              return config.rows.map((result, index) => {
                const startsModel = index === 0 && config.model !== previousModel;
                if (index === 0) previousModel = config.model;
                const metrics = result.metrics;
                const skipped = result.status === "Incompatible";
                const className = [startsModel ? "model-start" : "", index === 0 ? "config-start" : ""].join(" ");
                return <tr key={`${config.key}-${result.concurrent_users}`} className={className} style={rowHeights[config.key] ? { height: rowHeights[config.key] } : undefined}>
                  {startsModel && <td rowSpan={modelCounts[config.model]}><a href={`/model/${encodeURIComponent(config.model)}?from=load_testing`}>{config.model}</a></td>}
                  {index === 0 && <td rowSpan={config.rows.length}>{config.provider}</td>}
                  {index === 0 && <td rowSpan={config.rows.length} title={formatMetadata(config.metadata)} style={{ textAlign: "left" }}><div ref={(node) => { metadataRefs.current[config.key] = node; }}><Metadata value={{ ...(config.metadata.common || {}), ...(config.metadata.extra_conf || {}), ...(config.metadata.resources || {}), mode: config.mode, input: shorten(first?.input_filename || first?.input || "") }} />{incompatible.length > 0 && <div className="incompatible-status" title={incompatible.map((item) => `${item.concurrent_users}: ${item.metadata?.common?.vision_compatibility || item.metrics?.errors?.join(", ") || "Incompatible"}`).join("\n")}><strong>Incompatible Test Conf</strong></div>}</div></td>}
                  <td className="metric-group-start">{result.concurrent_users}</td>
                  {leadingColumns.map(({ key, cell }) => <td key={key}>{skipped ? "—" : cell(metrics)}</td>)}
                  {memoryColumns.map(({ id, key, memoryGroup }) => <td key={id} className="memory-cell" title={metrics?.[memoryGroup.source] || ""}>{skipped ? "—" : memoryGroup.applies(metrics) ? memoryGroup.format(metrics[key]) : "-"}</td>)}
                  {showErrors && <td>{skipped ? "—" : ERRORS_COLUMN.cell(metrics)}</td>}
                </tr>;
              });
            })}
          </tbody>
        </table>
      </div>
      <p className="subtitle">* Token count estimated from generated text because the provider did not return completion-token usage.</p>
    </div>
  );
}
