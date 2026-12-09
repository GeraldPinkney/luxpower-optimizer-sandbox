# 0004 — External Env Credentials & Rotation Over Git History Rewriting

- **Status:** Accepted
- **Date:** 2026-11-12
- **Related Issue / PR:** #29 (captures TASK-36)

## Context

Early scripts embedded portal credentials directly in source files. Keeping secrets in
versioned code risks accidental exposure across clones, worktrees, and CI logs, while
silently defaulting missing credentials to empty strings causes confusing upstream
authentication failures.

Once literals were removed from tracked files, the team had to decide whether to
force-push a rewritten git history or rely on external credential files and rotation.

## Decision

1. Store all runtime credentials exclusively in external, gitignored `mode 600` env
   files outside the repository tree (`/opt/data/.luxpower.env`,
   `/opt/data/.homeassistant.env`, `/opt/data/.nextcloud_dav.env`, or `/secrets/*.env`
   mounted read-only in standalone Docker).
2. Read credentials through shared helpers (`luxpower.clients.portal.load_portal_env`,
   `luxpower.ha.load_ha_env`) that fail loud with one clear error naming the file
   whenever a required key is missing — never logging in with an empty password or
   printing credential values.
3. Retire historical literals via **credential rotation**, not by rewriting shared git
   history.

## Consequences

- **Positive:** Tracked source, tests, and container images carry zero credentials;
  missing or misconfigured env files fail fast and visibly; commit SHAs referenced by
  `code_version`, runbooks, and audit logs remain intact.
- **Negative / Trade-offs:** Historical pre-TASK-36 commits remain in git history until
  rotated; operators must provision the external env files before running live jobs
  (documented in `deploy/README.md` and `deploy/.env.example`).
- **Rollback / Reversal:** If a future repository split or public-release scrub is
  ever required, rotate all credentials first and run an audited filter-repo rewrite
  on a new repository clone.

## Alternatives Considered

- **Rewriting git history (`git filter-repo` + force-push):** Rejected by owner
  decision — invalidates recorded `code_version` SHAs in `luxpower.db` and historical
  audit trails without substituting for actual credential rotation.
- **Storing encrypted secrets in the repository:** Rejected — adds key-management
  complexity unnecessary for a single-host / single-container deployment with
  host-mounted `mode 600` secret files.
