-- Patrol progress per section (T-verimend-simple-llm-patrol rev 12, msg-1214).
-- A section is (repo, doc_path, ordinal): its position among the parsed sections of the
-- document (Obj-30-2). heading_path is for display only. last_checked_at is kept when a
-- document changes; needs_recheck marks the section eligible again (Einstein round 31
-- advisory 1), so the rotation derived from the latest completion never moves backwards.
-- examined_paths: JSON list of the files a completed check examined, also when it found
-- nothing to fix (advisory 10).
CREATE TABLE IF NOT EXISTS patrol_section (
    repo            TEXT NOT NULL,
    doc_path        TEXT NOT NULL,
    ordinal         INTEGER NOT NULL,
    heading_path    TEXT NOT NULL,
    last_commit     TEXT NOT NULL,
    last_checked_at TEXT NOT NULL,
    examined_paths  TEXT NOT NULL,
    needs_recheck   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, doc_path, ordinal)
);
