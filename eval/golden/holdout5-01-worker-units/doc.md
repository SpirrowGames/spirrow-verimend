# Pellmoor worker jobs

The rollup job runs `/opt/pellmoor/env/bin/python -m pellmoor.jobs.rollup_daily`.
The purge job runs `/opt/pellmoor/env/bin/python -m pellmoor.jobs.purge_expired --dry-run`.
The mirror job runs `/opt/pellmoor/env/bin/python -m pellmoor.sync.mirror`.
The thumbnail job runs `/opt/pellmoor/env/bin/python -m pellmoor.jobs.thumbnails --size 256`.
The reminder job runs `/opt/pellmoor/env/bin/python -m pellmoor.notify.send_reminders`.
