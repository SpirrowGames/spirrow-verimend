# Quill storage

Quill keeps its working files in a few directories.

## Defaults

The `upload_dir` setting defaults to `var/quill/uploads`.
The `cache_path` setting defaults to `var/quill/cache-old`.
QUILL_BACKUP_DIR=var/quill/backup

## Archive

The following configuration key defaults to this value:

```
ARCHIVE_ROOT=var/quill/old-archive
```

## Index

The following configuration key defaults to this value, shown in shell form:

```
export INDEX_ROOT=var/quill/old-index
```

## Tools and output

The `quill-pack` tool's `--output-dir` flag defaults to `var/quill/packs`.
The `quill-index` MCP tool's `output_dir` parameter defaults to `var/quill/index-out`.
Crash reports are written to `var/quill/crash`.
