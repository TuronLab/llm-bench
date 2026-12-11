// TTFT of the first generated token of any kind, or null when it equals the TTFT of the first
// visible token: then no reasoning tokens came before the answer, so there is nothing to show.
export function reasoningTtftSeconds(metrics) {
  const reasoning = metrics?.ttft_reasoning_p50_seconds;
  return reasoning == null || reasoning === metrics.ttft_p50_seconds ? null : reasoning;
}
