-- Recheck counter per section (T-verimend-simple-llm-patrol PR D rev 20, msg-1291).
-- Every request to check a section again advances its generation in the same transaction
-- that sets patrol_section.needs_recheck = 1; a 非採用 clear applies only while the
-- generation still equals the value its delivery read back, so a stale rejection cannot
-- clear a newer request. The generation only goes up and is never reset or reused:
-- deleting or recreating a row here or in patrol_section while a selection is outstanding
-- would break that protection. A section with no row here counts as generation 0.
-- A separate table rather than ALTER TABLE ADD COLUMN, so the script stays safe to re-run
-- (migrations/README.md; the 0005 precedent). Key columns mirror patrol_section.
CREATE TABLE IF NOT EXISTS patrol_section_generation (
    repo        TEXT NOT NULL,
    doc_path    TEXT NOT NULL,
    ordinal     INTEGER NOT NULL,
    generation  INTEGER NOT NULL,
    PRIMARY KEY (repo, doc_path, ordinal)
);
