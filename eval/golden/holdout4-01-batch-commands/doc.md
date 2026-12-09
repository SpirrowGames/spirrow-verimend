# Thornwick batch jobs

The compaction job runs `/opt/thornwick/env/bin/python -m thornwick.batch.compact_shards --all`.
The export job runs `/opt/thornwick/env/bin/python -m thornwick.batch.export_csv --nightly`.
The vacuum job runs `/opt/thornwick/env/bin/python -m thornwick.batch.vacuum --analyze`.
The audit job runs `/opt/thornwick/env/bin/python -m thornwick.batch.audit_trail --since 7d`.
