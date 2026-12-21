# Architecture Decision Records (ADRs)

Durable engineering and operational decisions for `luxpower-optimizer` live here so
future contributors and coding agents understand *why* a constraint exists before
changing it.

- Name files `NNNN-short-kebab-title.md` (starting at `0001`).
- Keep each ADR concise (Context, Decision, Consequences, Alternatives).
- Never rewrite history: supersede an old ADR with a new one and update its status.
- Use [0000-template.md](0000-template.md) for new entries.

## Index

| ID | Title | Status | Date |
| :--- | :--- | :--- | :--- |
| `0000` | [ADR Template](0000-template.md) | Template | — |
| `0001` | [Standalone Single-Container Architecture](0001-standalone-container-architecture.md) | Accepted | 2026-12-08 |
| `0002` | [Fail-Closed East/West Forecast Group Fallback](0002-fail-closed-ew-forecast-fallback.md) | Accepted | 2026-11-18 |
| `0003` | [Cross-Process Locked JSONL Run Log as Diagnostic Mirror](0003-flock-rotated-jsonl-run-log.md) | Accepted | 2026-11-11 |
| `0004` | [External Env Credentials & Rotation Over Git History Rewriting](0004-external-env-credentials-and-rotation.md) | Accepted | 2026-11-12 |
| `0005` | [Option A Full Operating-Day Bill-Delta Cash Metric & Grading Cohorts](0005-option-a-bill-delta-and-grading-cohorts.md) | Accepted | 2026-12-20 |
