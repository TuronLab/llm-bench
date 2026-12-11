import { reasoningTtftSeconds } from "./ttft.js";

// The metric columns of the load testing table, in order. A group is one or more columns that
// share a meaning: its `heads` are always shown and its `more` appear behind the "+" of the last
// head. `value(metrics, key)` gives the number (null when the row has none), `format` writes it
// for the table, and `unit`/`scale`/`numFmt` say how the Excel export writes it.
const BYTES_PER_GB = 1024 ** 3; // the same GB as MAX_MEMORY

const formatSeconds = (value) => `${(value * 1000).toFixed(0)} ms`;
const formatGigabytes = (value) => `${(value / BYTES_PER_GB).toFixed(2)} GB`;
const formatRate = (value, metrics) => `${value.toFixed(2)} tok/s${metrics?.tokens_estimated ? "*" : ""}`;
const plainValue = (metrics, key) => metrics?.[key] ?? null;
const column = (key, label) => ({ key, label });

const SECONDS = { format: formatSeconds, value: plainValue, unit: "ms", scale: 1000, numFmt: "0" };
const RATE = { format: formatRate, value: plainValue, unit: "tok/s", scale: 1, numFmt: "0.00" };
const MEMORY = { format: formatGigabytes, unit: "GB", scale: 1 / BYTES_PER_GB, numFmt: "0.00", source: "memory_source" };

const hasMemory = (metrics) => metrics?.memory_mean_bytes != null;
const isUnifiedMemory = (metrics) => hasMemory(metrics) && metrics.memory_type === "Unified";
const isSeparateRam = (metrics) => hasMemory(metrics) && metrics.memory_type !== "Unified";
const hasVramFigures = (metrics) => metrics?.gpu_memory_mean_bytes != null;

const FIXED_GROUPS = [
  { ...SECONDS, group: "ttft_reasoning", name: "TTFT (reasoning)", heads: [column("ttft_reasoning_p50_seconds", "TTFT (reasoning) p50")], more: [], value: (metrics) => reasoningTtftSeconds(metrics) },
  { ...SECONDS, group: "ttft", name: "TTFT (perceived)", heads: [column("ttft_p50_seconds", "TTFT (perceived) p50")], more: [] },
  { ...RATE, group: "perceived", name: "Perceived tok/s", heads: [column("perceived_tokens_per_second_mean", "Perceived tok/s")], more: [column("perceived_tokens_per_second_aggregate", "Aggregated perceived tok/s")] },
  { ...RATE, group: "total", name: "E2E tok/s", heads: [column("output_tokens_per_second", "E2E tok/s")], more: [] },
  { ...SECONDS, group: "latency", name: "Latency", heads: [column("latency_mean_seconds", "Latency avg")], more: [column("latency_p95_seconds", "Latency p95")] },
];

const bytesColumns = (prefix, label) => ({
  heads: [column(`${prefix}_mean_bytes`, `${label} avg`)],
  more: [column(`${prefix}_peak_bytes`, `${label} peak`), column(`${prefix}_p95_bytes`, `${label} p95`)],
});
const memoryGroup = (group, name, applies, prefix, label) => ({
  ...MEMORY, group, name, ...bytesColumns(prefix, label),
  value: (metrics, key) => (applies(metrics) ? metrics[key] ?? null : null),
});

export function memoryLayout(results) {
  const metrics = results.map((result) => result.metrics);
  return {
    hasUnified: metrics.some(isUnifiedMemory),
    hasSeparateRam: metrics.some(isSeparateRam),
    hasVram: metrics.some(hasVramFigures),
  };
}

// A unified-memory machine (any Mac, an NVIDIA Spark) has one pool that the GPU shares, so it
// gets a single group headed "RAM" over "GPU". A machine with a dedicated GPU gets a RAM group
// and a VRAM group. Each only exists when some result needs it, and a row only fills the groups
// that describe its machine.
export function columnGroups({ hasUnified, hasSeparateRam, hasVram }) {
  return [
    ...FIXED_GROUPS,
    ...(hasUnified ? [memoryGroup("unified", "RAM and GPU memory", isUnifiedMemory, "memory", "RAM GPU")] : []),
    ...(hasSeparateRam ? [memoryGroup("memory", "RAM", isSeparateRam, "memory", "RAM")] : []),
    ...(hasVram ? [memoryGroup("gpu", "VRAM", hasVramFigures, "gpu_memory", "VRAM")] : []),
  ];
}

export const columnId = (group, key) => `${group.group}.${key}`;
