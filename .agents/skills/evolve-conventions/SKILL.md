---
name: evolve-conventions
description: >-
  Captures repeated agent mistakes, code-review lessons, or architectural
  decisions into the smallest durable artifact (a test, a glob-scoped rule,
  AGENTS.md, or a docs/adr/ entry). Use after a tricky bug fix, post-mortem, or
  review finding so the same failure cannot recur.
---

# Evolve Repository Conventions

Turn hard-won lessons into durable, low-token guardrails without bloating always-on context.

## 1. Decide Where the Lesson Belongs (Prefer Strongest Enforcement)

Pick the **highest** row in this table that fits:

| Mechanism | Use When | Where It Lives |
| :--- | :--- | :--- |
| **Automated test or lint rule** | The invariant can be checked deterministically (imports, checksums, schema, resource leaks, boundary). | `tests/test_*.py` or `pyproject.toml` (`[tool.ruff]`) |
| **Lifecycle hook** | A dangerous tool call must be blocked or gated before execution. | `.agents/hooks/guard_pretool.py` + `tests/test_agent_hooks.py` |
| **Glob-scoped rule** | A convention applies only when touching specific directories or file types. | `.agents/rules/<topic>.md` (`trigger: glob`, leading `**/`) |
| **Skill / reference update** | A multi-step procedure or pre-mortem check needs a new step. | `.agents/skills/<skill>/SKILL.md` or `references/` |
| **Architecture Decision Record** | A lasting design trade-off needs rationale so future agents don't reverse it. | `docs/adr/NNNN-<slug>.md` (and link in `docs/adr/README.md`) |
| **`AGENTS.md` (last resort)** | A constraint affects *every* session across the whole repo and was missed more than once. | `AGENTS.md` (1–2 imperative lines, never a long paragraph) |

## 2. Keep Context Lean (Anti-Bloat Rules)
- **Add only when it actually broke** (or recurred across reviews) — avoid speculative rules.
- **No duplication:** Put each invariant in one place and link to it from elsewhere.
- **Prune dead weight:** When adding a rule, check whether an older line in `AGENTS.md` or `.agents/rules/` is now enforced by a test/linter or superseded, and remove it.
- **No dated snapshots or file lists** in `AGENTS.md` — they rot immediately.

## 3. Verify Before Handing Off
- Confirm any new `.agents/rules/*.md` uses snake_case `trigger:` (`glob`, `always_on`, `model_decision`, or `manual`) and leading `**/` directory globs.
- If a `.py` file was added or modified (e.g., hook or test), classify it in `tests/repo_boundary_allowlist.json` and run all sandbox gates from `AGENTS.md`.
