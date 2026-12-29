-- Naysayer selection (T-verimend-simple-llm-patrol, §2 rev 9, msg-1151 / msg-1152).
-- naysayer_batch: one row per selection call. state 'sent_pending' is written and
-- committed BEFORE the request goes out; it is resolved in the same transaction
-- that stores the outcome (ok / call_failed / halted).
-- naysayer_halt: the single source of the halt state. A row with cleared_at NULL
-- means calls stay off; only a person clears it.
CREATE TABLE IF NOT EXISTS naysayer_batch (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id      TEXT NOT NULL UNIQUE,
    repo          TEXT NOT NULL,
    candidate_ids TEXT NOT NULL,
    state         TEXT NOT NULL,
    outcome       TEXT,
    halt_reason   TEXT,
    http_status   INTEGER,
    lexora_reason TEXT,
    elapsed_s     REAL,
    status_json   TEXT,
    sent_at       TEXT NOT NULL,
    finished_at   TEXT
);

CREATE TABLE IF NOT EXISTS naysayer_halt (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    reason     TEXT NOT NULL,
    halted_at  TEXT NOT NULL,
    batch_id   TEXT,
    detail     TEXT,
    cleared_at TEXT,
    cleared_by TEXT
);
