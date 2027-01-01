# Verimend

> Verify reality, mend the docs.

Verimend crawls the Spirrow products, detects drift between reality (code, config, running services) and their documentation, and proposes fixes as pull requests.

[日本語版 README](README.ja.md)

## Name

**verify + mend.** By running verification and mending every night, the documentation spirals ever closer to reality.

## How it works

The old nightly pipeline's (collector, extractor, reconciler, mender, decide) execution path was removed in G3, and the packages still left go in G3's later PRs; the resident patrol in [`src/verimend/patrol/`](src/verimend/patrol/) replaces it (thread `T-verimend-simple-llm-patrol`).

## Design principles

- **Route by verifiability**: only fixes backed by deterministic checks may be auto-applied; anything involving LLM judgment stops at a PR (humans merge)
- **Don't rely on long context**: the patrol checks one document section at a time, against only the code the LLM named for that section and the program fetched from the repository
- **Delegate the periphery to the existing platform**: LLM inference = Lexora / document retrieval = Prismind / GitHub operations = Magickit / escalation = Conclair chatroom

## Status

The resident patrol (`uv run verimend patrol`) is in [`src/verimend/patrol/`](src/verimend/patrol/); its switches are off and it is not yet deployed. [deploy/README.md](deploy/README.md) still describes the old `verimend run --precision-gate` unit: a revision after G3 cannot be deployed until activation replaces that unit and `deploy/apply.py`.
