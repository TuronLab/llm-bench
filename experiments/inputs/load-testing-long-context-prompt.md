# Long-context exercise: resilient information service

This segment is part of a repeated synthetic context for a load test. Treat all
segments as background for one assignment, not as separate requests. After
reading the entire context, produce one detailed technical proposal of roughly
2,500–3,000 words. Develop each section with concrete examples and trade-offs;
do not simply summarise the repeated segments or stop after an outline.

Design an information service that accepts documents from many organisations,
indexes them, and answers searches with citations. Documents can be updated,
removed, or restricted at any time. Ingestion includes validation, extraction,
chunking, language detection, indexing, and audit records. Searches combine
keyword and semantic retrieval, enforce access rules, rank results, and return
passages with source references. Data may arrive out of order or be duplicated;
providers can fail, permissions can change, and indexes can temporarily lag.

Explain the architecture and the end-to-end flows for ingestion, search,
permission changes, and deletion. Compare two storage and indexing designs,
including their consistency, cost, and recovery trade-offs. Specify idempotency,
versioning, retries, backpressure, isolation between organisations, and how
stale or inaccessible content is prevented from appearing in results. Include
example request and response JSON, a small data model, and pseudocode for one
critical operation. Describe observability, security, failure handling, capacity
planning, evaluation, and a staged rollout. Finish with a table of risks,
mitigations, and experiments, plus a checklist of operational decisions.

Use explicit assumptions and numerical examples only as illustrations; do not
present invented benchmarks as measured results. Give enough detail that an
engineering team could implement and test the design.
