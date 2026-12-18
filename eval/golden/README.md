# Golden set (T05)

Labelled documents for measuring the reconciler, as described in docs/design.md §8.
The loader, scorer and oracle are in `src/verimend/eval/golden.py`. The tests that
check this data are in `tests/test_golden_set.py`; the unit tests for the
loader and scorer are in `tests/test_golden.py`.

## Where the facts come from

Every fact whose `source_ref` names a commit was extracted by verimend's own M1
extractors (`mcp_schema`, `config_keys`, `entrypoints`, `ports`) from:

- **SpirrowGames/spirrow-magickit @ `2ad86bf830cd2b09ee590daf7ad5bd06ec045f23`**
  (committed 2026-10-21)

The facts are frozen. Re-extracting from a newer magickit would move the facts out
from under the labels, so a refresh has to update the labels in the same change.

A few facts were made up to set traps that the real snapshot has no example of. Their
`source_ref` reads `SpirrowGames/spirrow-magickit@golden-injected:...`:

- tools with `*args` / `**kwargs` (`run_workflow`, `notify`)
- a tool name defined twice (`search`)

Each `doc.md` was written for this set. The drift in it is deliberate.

## Layout

```
eval/golden/<case-id>/
  doc.md      the document; anchors are 1-based inclusive line ranges into it
  facts.json  [{key, source_kind, source_ref, content}]
  gold.json   {split?, claims, non_claims, injected_invalid}
```

`split` is `"dev"` (the default when the field is omitted) or `"holdout"`. Improvements are
tuned on the dev cases only. A holdout case is evaluated once, on a frozen implementation,
and is never used for tuning (thread `T-verimend-stale-precision-to-90`).

In the JSON files every fact, claim and other record sits on its own line, so a
change to one label shows up in a diff as a change to one line.

Each entry in `claims` has the following fields:

| field | meaning |
|---|---|
| `id` | unique within the case |
| `anchor` | `[start, end]` lines of `doc.md` |
| `claim_type` | one of the 8 values of `claim.claim_type` |
| `subject` | the subject an ideal extractor would emit, validated by `verimend.claims`. Required for `port` / `parameter` / `command`. `null` for every other type, because those have no subject model yet; the model arrives with its checker. |
| `final` | `verified` / `stale` / `unverifiable`: the true answer against the frozen facts. Used to score the whole pipeline (extractor included). |
| `deterministic` | `verified` / `stale` / `deferred`: what the M2a reconciler should answer when it is given the correct subject. Used to score oracle mode. It is `deferred` whenever no checker compares the claim (another type, or a non-`current` polarity). |
| `evidence_keys` | required when either label is `stale`. These are the `facts.json` keys that contradict the claim. |
| `alt_types` | optional, default `[]`. Other claim types a prediction may carry and still pair with this claim. Only for a claim the extractor prompt honestly lets be typed two ways; see "Claim types" below. |
| `note` | what was planted |

- `non_claims` is `[{anchor, reason}]`. It lists sentences that must not become claims: opinions, advice and plans.
- `injected_invalid` is `[{anchor, claim_type, raw_subject_json, note}]`. Each entry is a raw `subject_json` that is broken or violates its schema. Oracle mode is the only thing that reads these. Each one must come back `unverifiable` and be counted in `invalid_subject`.

Case ids begin with `ctl-` (no planted drift), `trap-` (traps the deterministic stage
must not call stale), `stale-` (planted drift), or `dev-` (a dev case that mixes these
to measure one extractor change).

- `dev-01-env-paths` (thread `T-verimend-extractor-path-env-typing` msg-774/776/783/786/788/796/798, PR #47 gate rounds 2-4)
  measures the `parameter` subject-naming rules for settings and tool parameters. Its
  labels and `alt_types` were fixed before any run, without any model, and its
  `settings_field` facts are what `config_keys` emits for the source in
  `tests/test_golden_set.py::test_dev_env_paths_settings_facts_are_what_the_collector_emits`.
  The case keeps its name; its four env-name claims (n1-n4) were removed with the
  exact-env-naming rule (msg-796) and move to `T-verimend-env-checker-value-blind`.
  Eight claims:
  - s1, s2, s3 `stale`: `setting` subjects. s1 is round 5's prose shape; s2 is an uppercase
    key introduced as a configuration key, whose `field` (`ARCHIVE_ROOT`) and `env`
    (`QUILL_ARCHIVE_ROOT`) differ, so only a `setting` subject keeps the stale through F1;
    s3 is the same with the key written in shell form (`export INDEX_ROOT=...`), where
    what the source calls the name wins over its syntax (PR #47 gate round 2). s2 and s3
    state their value as the key's default: an instruction to set a key only gives an
    override, which may differ from the default without being stale (PR #47 gate round 4).
  - xs1, x1 `unverifiable`: near names (`cache_path` against `cache_dir`,
    `QUILL_BACKUP_DIR` against `QUILL_BACKUP_PATH`) with stale-looking values.
  - t1 `unverifiable`: a tool flag, `{tool, param}` as written; t2 `unverifiable`: a named
    MCP tool's non-flag parameter, `{tool, param}` by rule 3a, never `{setting}` (PR #47
    gate round 3); u1 `unverifiable`: a path with no name tied to it, `path` with a null
    subject.
  Every saved repeat's subjects are checked against the gold subjects in
  `tests/test_eval_dev01_subjects.py`, independently of scoring.
- `dev-02-env-names` (thread `T-verimend-env-checker-value-blind` msg-853/856) holds the
  four env-name claims n1-n4 removed from `dev-01-env-paths`, taken from `7b2e5a7`
  (`git show 7b2e5a7:eval/golden/dev-01-env-paths/...`): the doc is that commit's lines
  1-10 and 14-17, so n4's anchor moves from 17 to 14; the claims, subjects, labels, notes
  and facts are otherwise unchanged. They measure exact env naming (prompt naming rule 2).
  Their gold subjects are the legacy shape (no `value_stated`), which reads as `none`.
  n2's note ("a swapped name would still verify") holds for that legacy name-only
  subject; a `single` subject with swapped names keeps the other variable's value, so
  its default no longer matches and the claim is deferred (PR #49 gate round 1).
- `dev-03-env-values` (thread `T-verimend-env-checker-value-blind` msg-856/858/860)
  measures the env subject's `value_stated` / `value` and the value-aware `_check_env`.
  Labels were fixed before any run; its `env_read` facts are what `config_keys` emits
  (`tests/test_golden_set.py::test_dev_env_value_cases_facts_are_what_the_collector_emits`).
  - v1 `single`, equal to the default: `verified` / `verified`.
  - v2 `single`, contradicting the default: `deferred` / `stale`.
  - v3 `single` on a required `os.environ[...]` read: `deferred` / `unverifiable`.
  - v4 `single`, two reads with different defaults: `deferred` / `unverifiable`.
  - v5 `none`, existence only: `verified` / `verified`.
  - v6 `other`, alternatives with a default outside them: `deferred` / `unverifiable`
    (a default outside the set does not show either listed value is rejected).

Holdout cases are grouped by round, one prefix per round:

- `holdout-` (round 1, H01-H07). Used: it was run once at `b0476d8` and scored a final
  stale precision of 75.0% (27/36). It is kept unchanged as that round's record and is
  not used to confirm anything again (thread `T-verimend-stale-precision-to-90`
  msg-597/600).
- `holdout2-` (round 2). Used: it was run once at `869a8a7` and scored a final stale
  precision of 84.6% (33/39). It is kept unchanged as that round's record, including
  its `ports` facts whose `via` the real collector would not emit (thread
  `T-verimend-stale-precision-to-90` msg-633/641).
- `holdout3-` (round 3). Used: it was run once at `e488fce` and observed a final stale
  precision of 90.0% (27/30 over 3 runs; 9/10 in each run, the same 10 predictions
  every time). That is not confirmable: 10 per run is below the per-run floor of 15
  (thread `T-verimend-stale-precision-to-90` msg-672/675). Its fp, `holdout3-02` c2
  (`tag_snapshot` judged stale on the lookalike tool `tag_snapshots`), is a known
  limitation that this thread does not fix. Its fn, `holdout3-03` c3 (port 7663 against
  the unit's `--port 7636`, judged `unverifiable`), is on the recall side. Its
  predictions are kept unchanged in `eval/runs/holdout3-e488fce.json.gz`, so a later
  round on the same frozen pipeline can be pooled with it by `--rescore` without
  re-running it (msg-677). Its claim types were checked against the extractor prompt
  after #38, its labels and `alt_types` were fixed before its run, and every `ports`
  fact in it is what `collector/extractors/ports.py` emits for its source line
  (`tests/test_golden_set.py::test_checked_rounds_ports_facts_are_what_the_collector_emits`).
- `holdout4-` (round 4). Used: it was run once on the frozen pipeline (tree of `6593b52`,
  measured in a worktree built from `e488fce` plus #41's `src/verimend/eval/` and #42's
  data) and observed a final stale precision of 83.3% (30/36 over 3 runs; 10/12 in each
  run, the same predictions every time), not confirmable alone (12 per run). Pooled with
  round 3 by `--rescore` (both pre-run checks on the frozen code and on round 3's saved
  scores passed), it is 86.4% (57/66; 19/22 in each run): confirmable on the per-run floor
  (22 per run) and below the 90% of §8 (thread `T-verimend-stale-precision-to-90`
  msg-699/701). Its fps are two of its three traps, judged stale on the lookalike in every
  run: `export_notes` on `notes_export` (the same words in the other order) and
  `ASHGROVE_SYNC_INTERVAL` on `ASHGROVE_NOTE_SYNC_INTERVAL` (a word inserted). The opposite
  operation (`archive_note` against `unarchive_note`) was judged `unverifiable`. Its fn,
  `holdout4-02` c4 (port 7866 against the webhook URL's 7877, judged `unverifiable`), is on
  the recall side. Its predictions are kept unchanged in `eval/runs/holdout4-2b62882.json.gz`.
  It was added because round 3 alone is below the
  per-run floor, and it was run once and pooled with round 3's saved predictions,
  on the same frozen pipeline (`src/verimend/` at `e488fce` plus the pooling change of
  #41), under the rule fixed before it was written (msg-675/677/687/689). Five cases,
  18 claims: 11 `stale`, 4 `verified`, 3 trap claims (`holdout4-05`, all `unverifiable`).
  The traps are lookalike names of shapes round 3 did not use: the opposite operation
  (`archive_note` against `unarchive_note`), the same words in the other order
  (`export_notes` against `notes_export`), and a word inserted in a setting's name
  (`ASHGROVE_SYNC_INTERVAL` against `ASHGROVE_NOTE_SYNC_INTERVAL`). Its labels and
  `alt_types` were fixed before any run, without any model, and its claim types were
  checked against the extractor prompt (none needed `alt_types`). Its `ports` facts are
  checked against the collector the same way as round 3's, and they use the `via` rules
  round 3 did not: `default`, `lookup`, `host_port`, plus `url`.
- `holdout5-` (round 5). Used: it was run once at `df8e10a` (main after F1), with `--repeat 3`,
  and scored a final stale precision of 94.4% (17/18) with tp 17 in every run, so every run
  passed (thread `T-verimend-stale-precision-to-90` msg-740). Its predictions are kept
  unchanged in `eval/runs/holdout5-df8e10a.json.gz`, and each downgrade is attributed to its
  claim in `eval/runs/holdout5-df8e10a.downgrades.json`. It measures the parameter subject-tie post-check
  (F1) and is judged alone: rounds 3 and 4 were measured on the pipeline before F1 and are
  not pooled in. It is to be run once, with `--repeat 3`, after the F1 PR, and it is used
  once whatever the result (thread `T-verimend-stale-precision-to-90` msg-708/710/713/715).
  This data is merged before any F1 code is written. Eight cases, 29 claims: 20
  `stale`, 4 `verified`, 5 trap claims (all `unverifiable`). A run that gets every
  `stale` right reaches the per-run floor of 15 on tp alone.
  - The `stale` claims cover port (4), parameter (6), command (4), behavior (3) and path (3).
    Six are renames, where the subject is kept and the declared name differs:
    - three parameter renames in `holdout5-03`, where the tool name is kept exactly
      (`email_address`/`email`, `limit_mb`/`max_megabytes`, `expires`/`valid_until`);
    - three command renames in `holdout5-01`, the same job's own unit running a renamed
      or moved module.
  - There are five traps:
    - three parameter lookalikes in `holdout5-07`, of shapes rounds 3 and 4 did not use:
      a synonym verb (`remove_member` against `delete_member`), an abbreviation
      (`describe_pipeline` against `desc_pipeline`), and a setting with a word missing
      (`ORROWFEN_MAX_UPLOAD_SIZE` against `ORROWFEN_UPLOAD_SIZE`);
    - two behavior lookalikes in `holdout5-08`, which F1 does not cover: a word added in
      front (`suspend_account` against `auto_suspend_account`) and a word added at the
      end (`restore_backup` against `restore_backup_preview`).
  - No label rests on "the module or script list doesn't include it". Each command
    `stale` is contradicted by the job's own unit.
  - Its labels and `alt_types` were fixed before any run, without any model.
  - The BM25 top 5 holds every `stale` claim's evidence and every trap's lookalike.
    Each case has at most five facts, so this only confirms the judge is shown each
    lure. It says nothing about ranking: round 5 tests the judgement against nearby
    subjects, not retrieval against competing facts.
  - Its `ports` facts are checked against the collector the same way as rounds 3 and 4.

The 20-30 cases in design §8 are a guide for the dev set, not a cap on the whole set
(human ruling, msg-600).

## Claim types

The scorer pairs on type, so a claim whose type the extractor could honestly choose
either way must say so **before** a run, in `alt_types`. Deciding it after seeing a
run would move the labels to the predictions (thread `T-verimend-stale-precision-to-90`
msg-597/599: the holdout H04 claims, settings whose default is a path, were typed
`path` while the extractor, following the prompt's rule "An environment variable
assigned a file or directory path stays `parameter`…", typed them `parameter`).

Check every claim's type against `src/verimend/extractor/prompt.md` when it is
written. The rules are cited here by their wording, not by line number, because
line numbers move whenever the prompt gains a rule. The prompt defines `port`,
`parameter` and `command` by its "Subject rules", and names the other five types
in its `claim_type` line without defining them. A claim gets an alternative type
when the prompt has no rule choosing between two types that both fit it:

- **a variable or setting stated with a path value** is the one exception to that
  rule, and it is a scoring tolerance, not an open choice. The prompt prescribes
  `parameter` ("An environment variable assigned a file or directory path stays
  `parameter`…; it is not `path`" and "A setting assigned a file or directory path
  likewise stays `parameter`…"), so `claim_type` is `parameter` and the subject is
  the `{env}` or `{setting}` the document writes. `alt_types: ["path"]` is still
  written on such a claim: the frozen holdout labels (H04, msg-597/599) carry it,
  and a new case carries it too so its type scoring stays comparable with theirs.
  It says what the scorer accepts, not what the extractor should emit. The rule
  "A variable assigned a port number … states which port is used" settles the case
  of a port value (`port`, no alternative) and of no value (`parameter`).
- **a literal that another type name denotes** carries the claim: a URL or a
  Markdown link (`link`), a file or directory path (`path`). For example a port
  claim stated as `http://localhost:8110` also fits `link`, and a Markdown link to a
  repository file also fits `path`.

A `parameter` subject has one of three shapes: `{tool, param}`, `{env}` or
`{setting}` (a settings field or configuration key as the document writes it, for
example `export_dir`). The prompt's "Naming the subject of a `parameter`" rules
choose it: for a setting or a tool parameter, "A written name comes first", the name
is "the one the source explicitly ties to this claim's value", copied "character for
character" (setting, tool and, since `T-verimend-env-checker-value-blind`, environment
variable names), and the shape is
chosen in the order "A flag or parameter of a named tool or command", then a name the
source calls a setting, configuration key or settings field (whatever its syntax, a shell
form included) (`{setting}`). A name the source does not call anything gets no shape
from the naming rules: PR #47 gate round 6 removed the fallback that made a tied name not
written all in uppercase a `{setting}`, because on a bare lowercase assignment
(`export_dir=...`) the light-tier extractor gave `path` with a null subject in all 3 runs,
so the rule was not followed. The naming rules never prescribe `{env}`: when a name is an environment
variable is decided by the subject rules, as on `main`, and env names are not asked to be
copied exactly. PR #47 gate round 5 removed the env classification rules rounds 2-4 had
added (shell form and all-uppercase names to `{env}`), because an `{env}` subject reaches
`_check_env`, which never compares values. When no name is tied to the value, "never
invent one": a path value is then `path` with a null subject. A `{setting}` subject
has no deterministic checker; F1 ties it only to a `settings_field` fact whose
`field` is exactly that name.

A rule in the prompt that picks one type leaves no alternative: `MAGICKIT_MCP_PORT=8118`
is `port` only, and a variable named without a value is `parameter` only.

The loader rejects an `alt_types` entry equal to the claim's own type, a repeated
entry, and two claims with overlapping anchors whose allowed types (`claim_type`
plus `alt_types`) intersect, because one prediction could then pair with either.

## Scoring

`score(case, predictions, layer)` takes a layer, `"deterministic"` or `"final"`, and
compares the predictions with that layer's labels.

- **Matching.** A prediction can pair with a gold claim only when the prediction's
  `claim_type` is the gold `claim_type` or one of its `alt_types`, and their anchors
  overlap. The pair is counted under the gold `claim_type`. Pairs are taken greedily, largest overlap
  first, and each side is used at most once. A prediction left without a partner
  counts as an extra extraction. If it also overlaps a `non_claims` anchor, it counts
  as a non-claim hit too.
- **Stale precision / recall.** These are the primary metrics (§8 sets the bar at 90%).
  A predicted `stale` counts as correct only when it names at least one of the gold
  `evidence_keys`. Stale with the wrong evidence counts as a false positive.
- **Missing verdicts.** A prediction without a verdict counts as `deferred`.

`run_oracle(case)` loads the facts and the gold subjects into an in-memory database,
along with the `injected_invalid` claims. It then runs `reconcile()` and scores the
result on the deterministic layer.

## Running the evaluation

`python -m verimend.eval` (needs `VERIMEND_LEXORA_URL`) runs every case through the
extractor, the checkers and the LLM judge, and scores the `deterministic` and `final`
layers.

| flag | effect |
|---|---|
| `--split dev\|holdout\|all` | which cases (default `all`). With `all`, the totals are also given per split. |
| `--repeat N` | N runs. Each run is reported, then all of them pooled. |
| `--json PATH` | writes the predictions of every run (anchor, type, result, evidence keys, `claim_id`, `method`) and the scores, including every stale fp / fn item. |
| `--rescore PATH` | scores the predictions saved by `--json` against the current labels, without calling Lexora. Repeatable: the runs of several files are matched by index (run r holds run r of every file); files with different numbers of runs, or that share a case, are refused. With `--json`, a pooled rescore saves each source file's Lexora observation under `rescored_from`; rescoring or pooling that file again keeps them, nested as saved. Every selected case must be in every saved run, under the split it has now. Every saved verdict must name its `method`, and a prediction without a verdict must name none; any other file is refused. |

Every precision and recall is printed with tp / fp / fn and its denominator, for example
`P=86.4% (19/22)`. A zero denominator prints `n/a`. When holdout cases are selected, the report
also says whether the pooled final-layer holdout precision is confirmable. The floor of 15
stale predictions (tp+fp) applies to each run: for each run, tp and fp are added over every
selected holdout case (from every `--rescore` file), and every run must reach 15, whatever
the ratio. Runs are never added to each other, because repeating a run adds no independent
prediction: three runs of 10 are not confirmable. The precision is still the pooled
tp/(tp+fp) over all runs (thread `T-verimend-stale-precision-to-90` msg-675/677).

Each stale false positive and false negative is listed with a `kind`:

- false positive: `extra` (paired with no gold claim), `wrong_label` (the gold label is not
  stale), `wrong_evidence` (gold stale too, but no evidence key shared)
- false negative: `missed` (no prediction paired), `wrong_label` (the prediction is not
  stale), `wrong_evidence`

Each item also has a `source`, which is the prediction's `verdict.method` (`deterministic` or
`llm`), or `none` when the claim has no verdict. Any other `method` stops the measurement with
an error. The report ends with a per-claim table showing, over the runs, how often each claim
was predicted stale and how many of those were tp and fp. Repeated runs of one case are not
independent examples.

