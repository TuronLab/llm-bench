# Technical design exercise: a resilient recommendation platform

Design a content recommendation platform for millions of users. It combines
personalised and popular content, returns quickly, and remains useful while
some dependencies are degraded. The catalogue contains video, articles, and
podcasts. Every item has language, categories, publication date, duration,
regional restrictions, and editorial-quality signals.

Interaction events include impressions, plays, searches, positive and negative
ratings, and abandonment. Events arrive on a distributed log and must remain
available for replay. A streaming pipeline computes recent signals while batch
jobs refresh embeddings and ranking models several times per day. Campaigns may
promote selected content, but never override safety, age, consent, region, or
availability rules.

Write a concrete technical proposal with these sections:

1. Components and their responsibilities.
2. The online request flow from ingress to response.
3. Offline and nearline pipelines, storage, and versioning.
4. Candidate generation and ranking.
5. Freshness, exploration, diversity, and safety constraints.
6. Caches and controlled degradation during failures.
7. Logs, traces, metrics, and decision auditing.
8. Offline evaluation and online A/B experiments.
9. Risks that require a prototype or a load test.

Compare two feature-store designs, explain when each is appropriate, and give a
small JSON example of an endpoint response. Do not invent performance results:
describe what should be measured and how to design the measurement.
