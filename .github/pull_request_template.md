## Summary

## Checklist

- [ ] If this PR changes `src/verimend/extractor/` or `src/verimend/reconciler/` (their `prompt.md` included): the per-claim dev-set tp diff is in this PR body, against the `eval/runs/dev-*.json.gz` whose `.meta.json` has the latest `finished_at` (design §8). Any lost tp is named, with why it is accepted. If Lexora was unreachable, write "dev diff: not run (Lexora unreachable)" and keep the PR a draft until the diff is posted. The PR gate is not guaranteed to check this.
