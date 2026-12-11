import { reasoningTtftSeconds } from "./ttft.js";
import { buildXlsx, downloadBlob } from "./xlsx.js";

const FROZEN_COLUMNS = 4; // model, provider, metadata, users stay visible while scrolling
const METADATA_COLUMN_WIDTH = 60;
const MIN_ROW_HEIGHT = 15; // points
const LINE_HEIGHT = 13; // points per line of 10 pt Arial
const metadataHeight = (text) => text.split("\n").reduce((sum, line) => sum + Math.max(1, Math.ceil(line.length / (METADATA_COLUMN_WIDTH - 4))), 0) * LINE_HEIGHT + 4;

// Timings are shown in ms and rates in tok/s, like the page; memory columns come from the
// page's resource groups (all of their statistics, expanded or not).
const BASE_METRICS = [
  { key: "ttft_reasoning_p50_seconds", header: "TTFT (reasoning) p50 (ms)", scale: 1000, format: "0", value: reasoningTtftSeconds },
  { key: "ttft_p50_seconds", header: "TTFT (perceived) p50 (ms)", scale: 1000, format: "0" },
  { key: "latency_p95_seconds", header: "Latency p95 (ms)", scale: 1000, format: "0" },
  { key: "perceived_tokens_per_second_mean", header: "Perceived tok/s", scale: 1, format: "0.00" },
  { key: "output_tokens_per_second", header: "Total output tok/s", scale: 1, format: "0.00" },
];

const flatten = (value, prefix = "") => {
  if (value === null || value === undefined || value === "") return [];
  if (typeof value !== "object") return [`${prefix}${value}`];
  return Object.entries(value).flatMap(([key, item]) => flatten(item, `${prefix}${key}: `));
};

const metadataText = (config) => {
  const { common, extra_conf: extra, resources } = config.metadata;
  const first = config.rows[0];
  return flatten({ ...(common || {}), ...(extra || {}), ...(resources || {}), mode: config.mode, input: first?.input_filename || first?.input || "" }).join("\n");
};

export function metricColumns(resourceGroups) {
  const memory = resourceGroups.flatMap(({ heads, more, unit, scale, numFmt, applies }) =>
    [...heads, ...more].map(({ key, label }) => ({ key, header: `${label} (${unit})`, scale, format: numFmt, applies })));
  return [...BASE_METRICS, ...memory];
}

// configs: [{ model, provider, mode, metadata, rows: [result, ...] }] in display order.
export function buildLoadTestingWorkbook(configs, resourceGroups) {
  // A column whose values are all empty is left out, as in the page.
  const cellValue = ({ key, applies, value }, m) => (value ? value(m) : !applies || applies(m) ? m?.[key] : null);
  const filled = (column) => configs.some((config) => config.rows.some((result) => result.status !== "Incompatible" && cellValue(column, result.metrics) != null));
  const metrics = metricColumns(resourceGroups).filter(filled);
  const columns = [
    { header: "Model", width: 28, center: true, wrap: true },
    { header: "Provider", width: 18, center: true, wrap: true },
    { header: "Metadata", width: METADATA_COLUMN_WIDTH, wrap: true, center: true },
    { header: "Concurrent users", width: 11, format: "0" },
    { header: "Status", width: 14 },
    ...metrics.map(({ header, format }) => ({ header, width: 13, format })),
    { header: "Requests", width: 10, format: "0" },
    { header: "Failed", width: 9, format: "0" },
    { header: "Tokens estimated", width: 11 },
    { header: "Memory type", width: 12 },
  ];
  const flat = configs.flatMap((config) => config.rows.map((result) => ({ config, result })));
  const modelSize = (model) => flat.filter((entry) => entry.config.model === model).length;
  const merges = [];
  const rows = flat.map((entry, index) => {
    const { config, result } = entry;
    const previous = flat[index - 1];
    const next = flat[index + 1];
    const startsModel = !previous || previous.config.model !== config.model;
    const startsConfig = !previous || previous.config !== config;
    // A double line where the model changes, a thick one where only the provider/config does.
    const edgeWith = (other) => (!other || other.config.model !== config.model ? "double" : other.config !== config ? "medium" : "grid");
    const metadata = metadataText(config);
    const m = result.status === "Incompatible" ? null : result.metrics;
    const sheetRow = index + 2; // the header is row 1
    // Like the page: model, provider and metadata are written once per group and merged down.
    if (startsModel && modelSize(config.model) > 1) merges.push(`A${sheetRow}:A${sheetRow + modelSize(config.model) - 1}`);
    if (startsConfig && config.rows.length > 1) merges.push(`B${sheetRow}:B${sheetRow + config.rows.length - 1}`, `C${sheetRow}:C${sheetRow + config.rows.length - 1}`);
    return {
      top: edgeWith(previous),
      bottom: edgeWith(next),
      // The merged metadata cell does not auto-fit, so the rows share the height its text needs.
      height: Math.max(MIN_ROW_HEIGHT, Math.ceil(metadataHeight(metadata) / config.rows.length)),
      cells: [
        startsModel ? config.model : null, startsConfig ? config.provider : null, startsConfig ? metadata : null,
        result.concurrent_users, result.status || "", ...metrics.map((column) => { const v = cellValue(column, m); return typeof v === "number" ? v * column.scale : null; }),
        m?.requests ?? null, m?.failed_requests ?? null, m ? (m.tokens_estimated ? "yes" : "no") : "", m?.memory_type || "",
      ],
    };
  });
  return buildXlsx({ sheetName: "Load testing", columns, rows, frozenColumns: FROZEN_COLUMNS, merges });
}

export function exportLoadTestingXlsx(configs, resourceGroups) {
  downloadBlob(buildLoadTestingWorkbook(configs, resourceGroups), "load_testing_results.xlsx");
}
