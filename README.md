# PR Review Agent

Evidence-first, event-driven GitHub App for reviewing pull requests. Combines deterministic Python analysis, bounded LLM review, source-level verification, and a policy-controlled GitHub review.

## Quick start: GitHub Action (recommended)

Run reviews in your own repository using **your own OpenAI or Anthropic API key**.
No developer-hosted backend, App install, or maintainer credentials required.

1. Add an Actions repository secret named `PR_REVIEW_LLM_KEY`.
2. Copy [the example workflow](examples/pr-review.yml) into
   `.github/workflows/pr-review.yml` on your default branch; choose your model.
3. Open or update a non-draft, same-repository PR.

See the [BYOK GitHub Action guide](docs/github-action.md) for setup, cost and
security limits. The Action never checks out or runs PR code.

**Existing GitHub App:** Self-hosting is optional and requires an explicit
repository-ID allowlist. Public installations should use the BYOK Action instead.
The [App page](https://github.com/apps/pr-review-agent-007) does not supply a
hosted BYOK service.

## Use as an agent skill

The standalone [PR Review Agent skill](skills/pr-review-agent/SKILL.md) brings
read-only, evidence-first PR review to compatible coding agents without the
GitHub App server or separate model credentials. It supports local Git snapshots,
Python static analysis when trusted analyzers are installed, diff-only review,
and optional consent-based public advisory lookup via Agensi.

Build the portable marketplace ZIP with:

```bash
python scripts/package_agent_skill.py
```

See [agent skill setup and Agensi submission](docs/agent-skill.md) for instructions,
limitations and the submission checklist.

## Architecture

```mermaid
flowchart TD
    GH[GitHub webhook] --> API[FastAPI: HMAC, validation, deduplication]
    API --> DB[(SQLite WAL queue and review records)]
    DB --> W[Separate bounded review worker]
    W --> D[Commit-pinned diff and source]
    D --> A[Ruff / Bandit / Radon + JSON diagnostics cache]
    D --> C[AST symbol and import context + risk signals]
    A --> M[Budgeted LLM review / targeted refinement]
    C --> M
    M --> V[Changed-line evidence checks + deterministic policy]
    V --> DB
    V --> P[Commit-anchored GitHub review and inline comments]
    P --> R[Reconcile ambiguous writes using persisted marker]
    DB -. optional archive .-> S[S3]
```

### Implemented

- Signed webhooks, bounded payloads, event validation, draft filtering, delivery and revision idempotency.
- Durable job state, per-installation queue limits, leases, crash recovery, bounded attempts and deadlines.
- Repository-scoped GitHub App tokens; asynchronous pooled HTTP clients, read retries and write reconciliation.
- GitHub PR metadata and file patches; explicit limits and exact new-side line mapping. Immutable head/base content; stale PR checks before analysis and publication.
- Ruff, Bandit, Radon complexity and maintainability analysis on Python source; baseline comparison and review of introduced diagnostics. No PR code is imported or executed.
- Per-repository, content/config-keyed analyzer cache with bounded size and TTL.
- AST symbol/context retrieval and lightweight risk heuristics; targeted imported-module context during refinement.
- One Pydantic model-output contract, input-byte and persisted per-job inference budgets, optional routine-model routing, bounded refinement; invalid and ungrounded findings are suppressed.
- Risk and evidence coverage score calculated separately; only deterministic policy can request changes or approve. Model findings alone are advisory.
- Diff-anchored inline comments plus a summary. Publication intent persisted before POST and reconciled with a unique marker; ambiguous writes are not blindly retried.
- Persistent review results, optional encrypted S3 archive, aggregate operational metrics, readiness/liveness, and tests with real static analyzers and mocked external APIs.

### Safety defaults and limitations

- **Hosted review is disabled by default.** Self-host operators must explicitly allowlist repository IDs. Use the BYOK Action or Agensi skill for public distribution.
- **Human review is the default.** `AUTO_APPROVE=false`. Even if enabled, incomplete, low-confidence or unsupported analysis cannot approve. High-severity, high-confidence new Bandit diagnostics may request changes; these are reproducible scanner signals, not proof of exploitability.
- Evidence matching verifies location and source excerpts, not semantic correctness. The evidence coverage score is a heuristic, not calibrated probability.
- Private repositories are excluded by default. Enable them only after obtaining repository-owner consent and reviewing the model provider's retention/security policy. Redaction is best-effort, not a complete DLP boundary. Use an isolated service/account for private repositories.
- Python is the only deterministic analyzer language in this release. Unsupported, generated, binary, deleted, truncated or missing-source changes are disclosed and cannot receive automatic approval. Patches can be unavailable for large or fork PRs; the system degrades safely.
- The worker only scans temporary source files, uses fixed analyzer arguments, strips inherited credentials from child environments and enforces timeouts. Compose applies non-root, read-only filesystem and resource limits; **this is not a dedicated network-isolated analyzer sandbox**.
- SQLite WAL is appropriate on one host with a persistent local volume. Do not share this database over network filesystems or use independent replica disks. For multi-host scaling, migrate the job store to PostgreSQL and/or an external durable queue.
- New revisions supersede old work when the worker verifies the live head/base. A push can still race the final API request; all reviews are explicitly anchored to the reviewed SHA.
- If the HTTP response to a review POST is lost, the worker searches the PR for the persisted marker. An unconfirmed write ends in `publish_unknown`; investigate manually before replaying. Completed delivery records are retained to preserve idempotency. Set your own database retention and backups.
- Base snapshots that cannot be matched to removed lines are treated as incomplete. Semantic repository-wide call-graph indexing, incremental LLM review across commits, automated trusted CI coverage-artifact ingestion, cross-language analyzers and calibrated confidence remain follow-up work. The standalone coverage parser is retained for future integration.
- Metrics are aggregates, not a quality benchmark. LLM precision/recall and latency/cost improvements require evaluations on labeled real PRs.

## Self-host the GitHub App

Python 3.11+ (CI uses 3.12):

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Configure your own GitHub App, model credentials, and repository ID allowlist.
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Run the worker in another terminal with the same environment and database path:

```bash
python -m app.worker
```

For optional S3 archiving: `pip install -r requirements-s3.txt`. Configure `S3_ENABLED=true`, a private bucket, and an IAM role or scoped credentials. Keep the SQLite database as the authoritative record.

### GitHub App setup

1. Set GitHub App repository permissions: **Contents: read**, **Pull requests: read/write**, **Metadata: read**.
2. Subscribe to pull request events and set the HTTPS webhook URL to `/webhooks/github` on your gateway.
3. Set a strong shared webhook secret and install the app on the intended repositories.
4. Populate `GITHUB_APP_ID`, `GITHUB_PRIVATE_KEY` (PEM, literal \\n supported), `GITHUB_WEBHOOK_SECRET`, provider and model credentials. Set `SELF_HOSTED_REPOSITORY_IDS=[123456789]` to the numeric IDs of repositories you agree to fund; the default empty list disables hosted reviews.
5. Optional configuration check: `python -m scripts.bootstrap_github_app`.

Do not commit .env, PEM files or provider credentials. Revoke and rotate any secrets that have previously appeared in console output.

### Docker

```bash
docker compose up --build -d
docker compose logs -f worker
curl http://localhost:8000/health/ready
```

Compose binds the gateway to loopback. Put your own HTTPS reverse proxy in front of it, forwarding only the webhook route publicly; keep health/metrics internal. The persistent named volume is mounted by both gateway and worker. Remove the old Redis/Nginx services from earlier deployments if unused. Never run `docker compose down -v` unless you intend to erase review history.

### Endpoints

| Endpoint | Purpose |
|---|---|
| POST /webhooks/github | HMAC-verified GitHub event; returns 202 after durable queue insertion |
| GET /health/live | Process liveness |
| GET /health/ready | HTTP 503 unless configuration, database and worker heartbeat are ready |
| GET /health/metrics | Aggregate job counts, completed-review wall-time percentiles, provider-reported token use and reserved inference calls |

## Development and verification

```bash
pip install -r requirements-dev.txt
python -m pytest -q --cov=app --cov-report=term-missing
bash scripts/run_static_checks.sh
pip-audit -r requirements-s3.txt
```

The regression suite covers webhook replay, queue persistence and leasing, inference budgets across crash recovery, exact line anchoring, invalid LLM JSON, real Python analyzers, stale revisions, policy and ambiguous publication. It does not require live GitHub or paid model credentials.

CI validates formatting, lint, Bandit, dependency audit, regression tests, and a Docker image smoke test. No dummy successful test jobs or suppressed gate failures.

## Evaluation roadmap

Use a labeled collection of historical PRs (with permission) and evaluate four variants: analyzer-only, LLM-only, hybrid, and hybrid with verification/refinement. Track finding-level precision/recall/F1, false approvals, unsupported evidence, p50/p95/p99 latency, token/cost per review, event-to-review success rate, and accepted suggestions. No benchmark improvement is claimed until measured against the same labeled dataset and model configuration.

## License

MIT — Harshit Singh

### Previous implementation demo

![Prior GitHub review demo](docs/images/pr-review.png)

The screenshot illustrates the earlier version; the new review format is verified by regression tests rather than live deployment.
