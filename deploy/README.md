# Deploying Verimend (M4)

Host: **{{HOST_SERVICES}}** ([[platform:infra-registry]]), under systemd, like the other Spirrow services.
Nothing here enables the nightly timer, publishes a real pull request, or
turns on the Lexora decide calls: each of those stays a human decision.

**Not yet verified on the real host.** The unit files and the procedures below
are written from the design, not from a run on {{HOST_SERVICES}}. The timeout,
grandchild cleanup, and lock-release behaviour are checked there once, after
the deploy (see "After the first deploy").

## Layout

| What | Where | Owner / mode |
|---|---|---|
| code + venv | `/opt/spirrow-verimend` (`.venv/`, `config/targets.yaml`) | root, read-only to `verimend` |
| environment | `/etc/spirrow-verimend/verimend.env` (from `systemd/verimend.env.example`) | `root:verimend` 0640 |
| state (DB, run lock, mend artefacts) | `/var/lib/spirrow-verimend/` (prepared by `install_state.py`, not `StateDirectory=`) | `verimend:verimend-lock` 0710 |
| database (+ `-wal`, `-shm`) | `/var/lib/spirrow-verimend/verimend.sqlite3` | `verimend` 0600 (`UMask=0077` in both units) |
| run lock | `/var/lib/spirrow-verimend/verimend.lock` (derived from the DB path, never configured) | `verimend:verimend-lock` 0640 |

One system user, `verimend`, runs both units and every manual command. This is
a requirement, not a convenience:

- the run lock is per database and the run creates and takes it as `verimend`;
- the status API decides that a `running` run is `dead` when its
  `/proc/<pid>/stat` is gone (ENOENT). With `/proc` mounted `hidepid=`, another
  user's process is invisible and would look dead. The API and the run share
  the user, so they always see each other.

### The deploy runner and `verimend-lock`

The Magickit deploy runner's user is the only member of group `verimend-lock`
(human ruling, msg-431 on T-verimend-m4-nightly-operation). It may pass
through the state directory (0710: no listing) and open `verimend.lock` (0640)
to take the same exclusive `flock` a run takes, for the whole of one deploy.
While it holds it, a run started by the timer or by hand exits 3 and that
night is skipped. It cannot read the database (0600, group unchanged).

`deploy/install_state.py` sets this up. It is the only procedure that changes
the owner or mode of the state directory, the lock or the DB, and it never
replaces the lock file: re-running it while a run holds the lock keeps the
inode, so the exclusion holds. It walks down from `/` to the state directory
one component at a time without following any symlink (every ancestor must be
root-owned and not writable by others unless sticky like `/tmp`; the parent
not writable by others at all), opens every file the same way,
and changes attributes through those descriptors only; any check failure
(symlink, hard link, FIFO, directory in place of a file) exits 1 without
changing an existing inode's owner or mode. If it created the lock before
failing, that lock stays (root-owned 0600, so the runner's open fails and the
deploy stops); fix the cause and run it again. Run it from the root-owned
checkout, never from a copy `verimend` can write.

If the step is forgotten, the run creates the lock itself as
`verimend:verimend` 0600 (`UMask=0077`); the runner gets EACCES and the deploy
stops before switching a release. It fails closed, never silently unlocked.

## Units

- `spirrow-verimend-api.service` -- `verimend serve` on 127.0.0.1:8118, always
  on. Routes: `/health` (service_health polls it), `/runs/latest`, `/runs/{id}`.
  It is read-only (opens the DB `mode=ro`) and has no route that starts a run.
- `spirrow-verimend.service` -- oneshot `verimend run`, `TimeoutStartSec=3h`.
  Exit 3 (another run holds the lock) counts as success of the unit.
- `spirrow-verimend.timer` -- nightly at 02:30. **Installed, not enabled.**

Logs go to journald: `journalctl -u spirrow-verimend -u spirrow-verimend-api`.

## Install

```sh
sudo useradd --system --home-dir /var/lib/spirrow-verimend --no-create-home --shell /usr/sbin/nologin verimend
sudo groupadd --system verimend-lock
sudo usermod -aG verimend-lock <deploy-runner-user>   # the Magickit deploy runner's user, and nobody else
sudo git clone https://github.com/SpirrowGames/spirrow-verimend.git /opt/spirrow-verimend
cd /opt/spirrow-verimend && sudo uv sync --no-dev
sudo /usr/bin/python3 -I deploy/install_state.py   # /var/lib/spirrow-verimend verimend verimend-lock
sudo install -d -m 0750 -o root -g verimend /etc/spirrow-verimend
sudo install -m 0640 -o root -g verimend deploy/systemd/verimend.env.example /etc/spirrow-verimend/verimend.env
sudoedit /etc/spirrow-verimend/verimend.env      # set the upstream URLs
sudo install -m 0644 deploy/systemd/spirrow-verimend-api.service deploy/systemd/spirrow-verimend.service \
    deploy/systemd/spirrow-verimend.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now spirrow-verimend-api.service
# Do NOT enable spirrow-verimend.timer here (see below).
```

On a host that already has `/var/lib/spirrow-verimend` (installed with the
earlier `StateDirectory=` units), apply the same step: install the new unit
files, `daemon-reload`, then run `deploy/install_state.py` as above. It may
run while a run is in progress.

## Starting a run by hand

The only two manual procedures:

1. A full run: `sudo systemctl start spirrow-verimend.service` (blocks until it
   ends; add `--no-block` to return at once). Follow it with
   `journalctl -fu spirrow-verimend` and `curl -s 127.0.0.1:8118/runs/latest`.
2. Publishing an existing run again, as `verimend` with the same environment:

   ```sh
   sudo -u verimend bash -c 'set -a; . /etc/spirrow-verimend/verimend.env; set +a;
     cd /opt/spirrow-verimend && exec .venv/bin/verimend publish --run <ID>'
   ```

Both take the run lock; while another run holds it they exit 3 and write nothing.

## Reading the status

`GET /runs/latest` and `GET /runs/{id}` return `status` (as stored),
`liveness`, `abandoned`, the times, the recorded process identity and a short
`stats_summary`. `liveness` is `n/a` for a finished run; for a `running` one it
is `alive`, `dead` or `unknown` (`src/verimend/ops/liveness.py` has the
table). `abandoned` is true only for `running` + `dead` -- a run killed by the
timeout or a reboot. `unknown` (a run recorded before migration 0005, or
`/proc` unreadable) is never reported as abandoned.

`escalation` is the run's escalation record (`{needed, reasons, path, error}`),
or `null` when `VERIMEND_ESCALATE=off` (the default). With
`VERIMEND_ESCALATE=file` a run that ended `failed`/`partial`, has findings_only
drafts, or has more PR drafts than `VERIMEND_ESCALATE_MAX_PRS` (3) gets a summary
at `<VERIMEND_MEND_ARTEFACT_DIR>/run-<id>/run-<id>__escalation.md`. Nothing is
posted anywhere (human decision msg-491 on T-verimend-m4-nightly-operation).

`attention` (`{needed, reasons}`) is the reasons this one run is positive for;
a run still in progress is not judged yet.

`GET /attention?closed_since=<ISO 8601 with offset>` is what Magickit's board
reads (M4 (c2), `src/verimend/ops/attention.py`). It judges every run in the
database for `run_status`, `abandoned`, `findings_only`, `too_many_prs`,
`escalation_error` and `escalation_missing`, each run `positive` / `negative` /
`unknown`, and returns the episodes: every open one, and the closed ones with
`closed_at >= closed_since`. Only a confirmed `negative` closes an episode. A
run records `escalation_mode` / `escalation_max_prs` when it starts; a run from
before that is `unrecorded` and is never judged by today's settings.

It also returns two notices, never episodes:

- `stuck`: `running` runs whose liveness is `unknown` now and that started more
  than `VERIMEND_STATUS_STUCK_AFTER_H` (6) hours ago, with `hours_since_start`.
  How long a run has been `unknown` is not recorded.
- `stale`: the newest start of any run, and whether it is older than
  `VERIMEND_STATUS_STALE_AFTER_H`. Unset (the default) disables it. While it is
  disabled, a failure before a crawl_run exists (migration, settings, targets)
  is seen only by systemd: `systemctl status spirrow-verimend.service` and
  `journalctl -u spirrow-verimend.service`. service_health's `/health` is the
  resident API and does not see the oneshot run. Set it when the timer is
  enabled.

## Human decisions this deploy does not make

1. Enabling the timer (`systemctl enable --now spirrow-verimend.timer`):
   requires stale precision >= 90% (docs/design.md section 8).
2. `VERIMEND_MEND_PUBLISH=github` (the first real pull request).
3. The deploy itself (deploy approval).

## After the first deploy

Not done yet. With a temporary drop-in `TimeoutStartSec=2min` on
`spirrow-verimend.service`, start a run and check that: the unit is killed at
the timeout; no `git` or other child of it survives; the lock is free (a new
`systemctl start` takes it); and `/runs/{id}` of the killed run reports
`abandoned: true`. Remove the drop-in afterwards.
