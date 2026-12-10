---
trigger: glob
globs: "**/Dockerfile, **/.dockerignore, **/deploy/**, **/.github/workflows/**"
description: "Container build, Compose hardening, secret hygiene, and GitHub Actions workflow invariants."
---

# Docker, Compose & CI Invariants

## Dockerfile & BuildKit
- **Never shadow BuildKit args:** Do not declare `ARG TARGETARCH` or `ARG TARGETOS` before the first `FROM` — BuildKit predefines them automatically, and a global `ARG` without a default overrides them with `""`.
- **Checksum-pinned BuildKit downloads:** Fetch third-party binaries (e.g., `supercronic`) with BuildKit `ADD --checksum=sha256:... --chmod=0755` rather than `curl`/`urllib` inside `RUN` so builds verify integrity and work behind TLS-intercepting proxies.
- **Slim runtime completeness:** Keep `ca-certificates` (for HTTPS outbound calls), `tzdata` (`TZ=Europe/London`), `openssh-client` with `UpdateHostKeys no` + `/secrets/known_hosts`, `PYTHONDONTWRITEBYTECODE=1`, `UV_PYTHON_DOWNLOADS=never`, and a non-root `USER` in the runtime stage.
- **Intentional bytecode pre-compilation:** Because the runtime container is `read_only: true`, the image intentionally pre-compiles current-version `.pyc` files (`UV_COMPILE_BYTECODE=1` + `compileall`). Bytecode smoke checks must reject only *foreign-version* `.pyc` files, never `*.pyc` globally.
- **Dependabot-compatible image pinning:** Pin multi-arch manifest-list digests using `FROM image:tag@sha256:<digest>` (not tag comments), and promote external `COPY --from=<image>` references into named `FROM ... AS <stage>` stages so Dependabot's `docker` ecosystem tracks them.

## `.dockerignore` & Secret Hygiene
- Always use recursive `**/` globs (e.g., `**/.env`, `**/*.env`, `**/__pycache__`, `**/*.py[cod]`) so nested bytecode or secret files never enter the build context.
- Keep `deploy/.env` gitignored (with `!deploy/.env.example` tracked) and never embed secrets or `--execute` in `Dockerfile`, `deploy/docker-compose.yml`, or workflows.

## Compose & Release Hardening
- Keep `deploy/docker-compose.yml` locked down: `read_only: true`, `tmpfs: [/tmp]`, `cap_drop: [ALL]`, `no-new-privileges`, `init: true`, `stop_grace_period`, pinned `IMAGE_TAG` (never `:latest`), internal monitoring network with no host `ports:`, and no `docker.sock`.

## GitHub Actions Workflow YAML
- Inside `run: |` / `run: >` block scalars, indent every line of inline scripts and heredocs (including the closing delimiter, e.g. `PY`) deeper than the `run:` key — never at column 0.
- Pass every required environment variable explicitly into `docker run -e VAR ...` smoke-test commands (a step-level `env:` does not propagate into containers automatically).
