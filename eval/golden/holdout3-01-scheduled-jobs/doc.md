# Quillhaven scheduled jobs

The reindex job runs `/opt/quillhaven/venv/bin/python -m quillhaven.jobs.reindex_all --full`.
The digest job runs `/opt/quillhaven/venv/bin/python -m quillhaven.jobs.send_digest --daily`.
The prune job runs `/opt/quillhaven/venv/bin/python -m quillhaven.jobs.prune --older-than 30d`.
