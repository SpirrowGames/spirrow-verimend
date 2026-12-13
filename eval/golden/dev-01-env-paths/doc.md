# Quill storage

Quill keeps its working files in a few directories.

## Defaults

QUILL_SPOOL_DIR=var/quill/spool
QUILL_STATE_DIR=var/quill/state

The environment variable `QUILL_LOG_DIR` defaults to `var/quill/logs`.
The `upload_dir` setting defaults to `var/quill/uploads`.
The `cache_path` setting defaults to `var/quill/cache-old`.
QUILL_BACKUP_DIR=var/quill/backup

### QUILL_TEMP_DIR

The default directory is `var/quill/tmp`.

## Archive

Set the following configuration key:

```
ARCHIVE_ROOT=var/quill/old-archive
```

## Tools and output

The `quill-pack` tool's `--output-dir` flag defaults to `var/quill/packs`.
Crash reports are written to `var/quill/crash`.
