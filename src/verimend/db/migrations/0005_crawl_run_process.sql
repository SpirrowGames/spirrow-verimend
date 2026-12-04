-- The process that registered a crawl_run (M4, liveness of a `running` run).
--
-- One row per crawl_run, written in the same transaction as the crawl_run
-- INSERT (verimend.collector.run.start_run). The three values identify a
-- process across PID reuse and host reboots:
--   boot_id        /proc/sys/kernel/random/boot_id at registration
--   pid            the registering process
--   pid_starttime  field 22 of /proc/<pid>/stat (clock ticks since boot)
-- A value that could not be read is NULL. A crawl_run registered before this
-- migration has no row at all; both read as "identity missing", which the
-- status API reports as liveness `unknown`, never `dead`
-- (verimend.ops.liveness).
--
-- A separate table rather than ALTER TABLE ADD COLUMN, so the script stays
-- re-runnable (migrations/README.md) and existing crawl_run rows are untouched.

CREATE TABLE IF NOT EXISTS crawl_run_process (
    run_id        INTEGER PRIMARY KEY REFERENCES crawl_run (id) ON DELETE CASCADE,
    boot_id       TEXT,
    pid           INTEGER,
    pid_starttime INTEGER
);
