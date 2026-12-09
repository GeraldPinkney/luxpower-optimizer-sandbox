"""Modular SQLite store package for luxpower-optimizer (#12).

Submodules:
  - ``connection``: path resolution, read-write/read-only connections, pragmas, online backup
  - ``migrations``: schema version inspection and idempotent v2 -> v6 migrations
  - ``writers``: coercion helpers, table upserts, mirror/write, and job_runs ledger writers
  - ``queries``: read-only query helpers used by monitors, trial log, post-analysis, and preflight
  - ``legacy_import``: isolated CSV/flat-file import and parity helpers
"""

from __future__ import annotations

from luxpower.store import connection, legacy_import, migrations, queries, writers

__all__ = [
    "connection",
    "legacy_import",
    "migrations",
    "queries",
    "writers",
]
