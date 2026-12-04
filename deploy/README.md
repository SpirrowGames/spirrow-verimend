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
| state (DB, run lock, mend artefacts) | `/var/lib/spirrow-verimend/` (`StateDirectory=`) | `verimend` 0750 |
| database | `/var/lib/spirrow-verimend/verimend.sqlite3` | |
| run lock | `/var/lib/spirrow-verimend/verimend.lock` (derived from the DB path, never configured) | |

One system user, `verimend`, runs both units and every manual command. This is
a requirement, not a convenience:

- the run lock is per database; a process under another user could not open it;
- the status API decides that a `running` run is `dead` when its
  `/proc/<pid>/stat` is gone (ENOENT). With `/proc` mounted `hidepid=`, another
  user's process is invisible and would look dead. The API and the run share
  the user, so they always see each other.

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
sudo useradd --system --home-dir /var/lib/spirrow-verimend --shell /usr/sbin/nologin verimend
sudo git clone https://github.com/SpirrowGames/spirrow-verimend.git /opt/spirrow-verimend
cd /opt/spirrow-verimend && sudo uv sync --no-dev
sudo install -d -m 0750 -o root -g verimend /etc/spirrow-verimend
sudo install -m 0640 -o root -g verimend deploy/systemd/verimend.env.example /etc/spirrow-verimend/verimend.env
sudoedit /etc/spirrow-verimend/verimend.env      # set the upstream URLs
sudo install -m 0644 deploy/systemd/spirrow-verimend-api.service deploy/systemd/spirrow-verimend.service \
    deploy/systemd/spirrow-verimend.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now spirrow-verimend-api.service
# Do NOT enable spirrow-verimend.timer here (see below).
```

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
