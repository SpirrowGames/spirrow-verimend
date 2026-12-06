# Verimend

> Verify reality, mend the docs.

Verimend crawls the Spirrow products, detects drift between reality (code, config, running services) and their documentation, and proposes fixes as pull requests.

[日本語版 README](README.ja.md)

## Name

**verify + mend.** By running verification and mending every night, the documentation spirals ever closer to reality.

## How it works

1. **Fact collection** — Repositories, MCP tool definitions, config, and service_health are gathered by deterministic scripts (no LLM involved)
2. **Claim extraction** — Documents are decomposed into atomic claims with source anchors (LLM: Qwen3.8-27B via Lexora)
3. **Reconciliation** — Each claim is matched against fact snippets and classified as `verified / stale / unverifiable`
4. **Mending** — Stale claims get draft patches, bundled into one PR per crawl. Unverifiable claims and large-scale drift are escalated to a chatroom thread for human judgment

## Design principles

- **Route by verifiability**: only fixes backed by deterministic checks may be auto-applied; anything involving LLM judgment stops at a PR (humans merge)
- **Don't rely on long context**: reconciliation runs on small, retrieval-narrowed units
- **Delegate the periphery to the existing platform**: LLM inference = Lexora / document retrieval = Prismind / GitHub operations = Magickit / escalation = Conclair chatroom

## Operation: Lexora decide judgements

`VERIMEND_DECIDE_MODE` defaults to `off`: Lexora's `/v1/decide` is not called and nothing changes.
Turning it on goes in this order (thread `T-decide-drift-score`, ruling of 2026-11-17):

1. `off` (the default shipped by the code).
2. `observe`: judgements are recorded in the `decision` table and change nothing. Enabling it needs
   no Tier-C `cost` decision: Takahito's ruling of 2026-12-04 (thread `T-verimend-decide-observe`)
   puts Verimend inside the approved Jev pay-per-use scope and allows sending the judgement state.
   ADR-24 D-6' -2 governs the production deploy of Magickit's services; adding this env var to a
   manual run is not covered by it. When Verimend becomes a deploy target (M4), confirm then that its
   production deploy happens only on Takahito's explicit instruction.
3. `enforce`: judgement 1 skips confident non-drifts, and judgement 2 labels PRs and keeps
   `findings_only` drafts out of them. Takahito decides this switch separately, after reading the
   `observe` records.

The PR labels `verimend:auto` and `verimend:review` must exist in each target repository before
`enforce` publishes in `github` mode; a missing label is recorded as `label_error` (run `partial`).

## Status

Implementation, milestone M1. In place: FastAPI on :8118 with `/health`, SQLite migrations for
`crawl_run` / `fact`, crawl targets declared in [config/targets.yaml](config/targets.yaml), and the
collector with its five fact extractors (`mcp_schema`, `config_keys`, `entrypoints`, `ports`, and
`service_health`, read from Magickit's MCP endpoint at `VERIMEND_MAGICKIT_URL`) -- run it with
`uv run verimend collect [--repo OWNER/NAME]`. The extractor, reconciler, and mender are not built yet. See [docs/design.md](docs/design.md) (Japanese).

M4 (operation): the systemd units, the run lock, and the read-only status API (`/runs/latest`,
`/runs/{id}`) are described in [deploy/README.md](deploy/README.md). Not yet verified on the server.
