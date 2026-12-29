-- Per-candidate selection verdicts (T-verimend-simple-llm-patrol msg-1192 / msg-1197,
-- Einstein round 27 advisory 2). Candidate ids c1..c3 repeat across batches, so a verdict
-- is keyed on (batch_id, candidate_id) and keeps the original candidate's reference.
-- Written in the same transaction that resolves the batch (guard.finish_batch). A round
-- where every candidate is 非採用 is stored like any other valid round (msg-1133 cond. 4).
CREATE TABLE IF NOT EXISTS naysayer_verdict (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id       TEXT NOT NULL,
    candidate_id   TEXT NOT NULL,
    candidate_ref  TEXT NOT NULL,
    verdict        TEXT NOT NULL,
    backend_checked INTEGER NOT NULL,
    UNIQUE (batch_id, candidate_id)
);
