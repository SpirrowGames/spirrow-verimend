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
| live code + venv | `/opt/spirrow-verimend`: a symlink to the live release slot | root |
| release slots | `/var/lib/spirrow-verimend-releases/{a,b}` (each a git checkout with `.venv/`, `config/targets.yaml`) | root 0755, read-only to `verimend` and to the deploy runner |
| switch record, stage mark | `/var/lib/spirrow-verimend-releases/switch.json`, `staged.json` | root 0644 |
| applier | `/usr/local/libexec/spirrow-verimend/apply` (a copy of `deploy/apply.py`) | root 0755 |
| base of the per-build cache and home | `/var/cache/spirrow-verimend-build` (each build gets a fresh `build-<random>/` here, removed after it) | root 0755 |
| DB snapshots | `/var/lib/spirrow-verimend/snapshots/` (written by `apply snapshot` as `verimend`) | `verimend` 0700 |
| environment | `/etc/spirrow-verimend/verimend.env` (from `systemd/verimend.env.example`) | `root:verimend` 0640 |
| state (DB, run lock, mend artefacts) | `/var/lib/spirrow-verimend/` (prepared by `install_state.py`, not `StateDirectory=`) | `verimend:verimend-lock` 0710 |
| database (+ `-wal`, `-shm`) | `/var/lib/spirrow-verimend/verimend.sqlite3` | `verimend` 0600 (`UMask=0077` in both units) |
| run lock | `/var/lib/spirrow-verimend/verimend.lock` (derived from the DB path, never configured) | `verimend:verimend-lock` 0640 |

One system user, `verimend`, runs both units and every manual command
(`verimend-build`, below, only builds a release; that build can run code from
the release's build backends, which is why it is a separate user in a transient
unit, but it never runs the deployed application). This is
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

## Two release slots and the applier (M4 (b2-t-v))

Design: spirrow-magickit/T-verimend-m4-b2t-deploy-target msg-2964..2981 and
spirrow-verimend/T-verimend-m4-b2tv-applier msg-871..886. The Magickit deploy
runner deploys Verimend by calling one fixed program as root,
`/usr/local/libexec/spirrow-verimend/apply`, a copy of `deploy/apply.py` that
a person installs. Nothing a deploy brings in is run as root: the runner
never runs code from a release slot, and the build runs as `verimend-build`.
The applier prints one JSON object (`"ok": true` and exit 0, or `"ok": false`
with `error` / `detail` and exit 1); every decision stays with the runner.

| Command | What it does |
|---|---|
| `check_config` | Both units: `FragmentPath` is `/etc/systemd/system/<unit>` and its bytes equal the live slot's `deploy/systemd/<unit>`; `DropInPaths`, `UnsetEnvironment`, `PassEnvironment` empty; no `VERIMEND_*` in `Environment`; `EnvironmentFiles`, `ExecStart`, `WorkingDirectory`, `User` the fixed values. The env file uses a restricted grammar (ASCII only, LF the only line break, no control character but TAB, so CR / CRLF / VT / FF are refused; no backslash anywhere; every line blank, a comment starting at column 0, or a plain `KEY=VALUE` with no quote, no `export` and no leading whitespace) and has exactly one `VERIMEND_DB_PATH=/var/lib/spirrow-verimend/verimend.sqlite3`, and the lock derived from it is `/var/lib/spirrow-verimend/verimend.lock`. Needs no running process. |
| `check_running --phase settled\|switched` | The record is in that phase; its `to_slot`, the symlink and the API's MainPID cwd are the same slot, that slot's `.git/HEAD` is `to_sha`, and the API's `VERIMEND_DB_PATH` is the fixed path. The runner passes `--phase settled` at its step 4 (before the snapshot) and `--phase switched` at step 12 (after the restart). |
| `snapshot` | SQLite `.backup` of the DB, run as `verimend` through `runuser`. |
| `stage --deploy\|--rollback <sha>` | Only from a `settled` record the symlink agrees with. Removes the stage mark, deletes and re-clones the standby slot, checks `<sha>` (`--deploy`: `origin/main`'s HEAD; `--rollback`: an ancestor of it), checks out detached, builds, copies the venv, writes the mark. |
| `inspect [--live]` | For the slot the symlink points to (`--live`) or the other one (the standby), chosen from the symlink, not the record: `applied` (the DB's `schema_migration`, read by a fixed query run as `verimend`; root never opens the DB), `known` (the migration file names, read statically through no-follow directory descriptors; every `*.sql` entry must be a regular file), `check_ok`, `units_match` (the slot's units equal the installed ones), `head`, `staged_sha`. |
| `switch <sha> --request-id <id>` | Only when the stage mark, the standby's HEAD and `<sha>` agree. Writes `switching`, repoints the symlink and fsyncs its directory, writes `switched`. |
| `settle <sha> --request-id <id>` | Matches `switched`, the request id, `to_sha` and the symlink, and writes `settled`. No restart, no check. |
| `init` | Once, by a person (below). |
| `recover --to-live\|--revert` | By a person (below). |

`check_ok` is true only when the migration directory exists, holds at least
one `.sql`, every name matches `^\d{4}_[a-z0-9_]+\.sql$`, no version (or
4-digit number) repeats, `.git/HEAD` is a detached sha, and `schema_migration`
is not empty. The runner allows a switch only when `check_ok`,
`applied == known` and `units_match` all hold.

### The switch record

`switch.json` is `{phase, from_slot, from_sha, to_slot, to_sha, request_id, by}`
(`by`: `runner`, `recover` or `init`), written root 0644 to a tmp file and
renamed. What `to_slot` / `to_sha` mean depends on the phase:

| phase | `to_slot` and `to_sha` | written |
|---|---|---|
| `switching` | the slot about to be switched to; the symlink may or may not point there yet | by `switch` and a fresh `recover --revert`, before the symlink is touched |
| `switched` | where the symlink points; the API on it is not verified yet | by `switch` and `recover`, only after the symlink's directory is fsynced |
| `settled` | the verified slot and sha the API runs | by `settle`, `init`, and `recover` after its checks pass |

`stage` and the runner's first `check_running` accept only `settled`. Anything
else means a deploy stopped part-way: the next deploy is refused until a
person runs `recover`.

### The build

`stage` builds as the system user `verimend-build` (its own primary group
only, no supplementary group such as `verimend` or `verimend-lock`, no home,
no access to the DB or the env file), in a transient unit:

```sh
systemd-run --wait --collect --unit=verimend-build-<random>.service --slice=system.slice \
  -p User=verimend-build -p NoNewPrivileges=yes -p ProtectSystem=strict -p ProtectHome=yes \
  -p PrivateTmp=yes -p "ReadWritePaths=<slot>/.venv <scratch>" \
  -E UV_LINK_MODE=copy -E UV_PYTHON_DOWNLOADS=never -E UV_CACHE_DIR=<scratch>/cache -E HOME=<scratch> \
  -- uv sync --locked --no-dev --python <INTERP>
```

- `<scratch>` is `/var/cache/spirrow-verimend-build/build-<random>`, created
  by root (0700, owned by `verimend-build`) for this build only and removed
  after it, whether it passed or not. Nothing a build writes outside `.venv`
  reaches the next build, a rollback included; there is no persistent uv
  cache. `stage` refuses when the base directory is not a real directory
  owned by root and not writable by group or others.

- The source tree is written by root (`git clone` and `checkout`) and is
  read-only to the build. A write the build tries there is refused by
  `ProtectSystem=strict`. The stage fails when the build exits non-zero, or
  when the check after it fails: `git --no-optional-locks status --porcelain
  --untracked-files=all --ignored` shows anything but `.venv/`, an owner or
  mode in the work tree (without `.git` and `.venv`) differs from right after
  the checkout, or anything under `.git` is not root-owned or is writable by
  group or others.
- The build has ended only when `systemd-run --wait` exits 0, the unit's
  cgroup directory `/sys/fs/cgroup/system.slice/<unit>` is gone, and no
  process has the build uid in `/proc/*/status`. **Supported hosts: cgroup v2,
  unified hierarchy, mounted at `/sys/fs/cgroup`** (`stage` refuses otherwise).
- Root then renames `.venv` to `.venv.build` and copies it into a new `.venv`
  that only root wrote: directories 0755, regular files with mode `& 0755`
  (no setuid / setgid, no group or other write), FIFOs, sockets and devices
  refused. A descriptor the build kept open points at the old inodes only.
- Symlinks are collected, classified by their text, created, then checked:
  - an absolute link equal to `INTERP` is kept; no other absolute link may
    point outside the venv;
  - an absolute link of the form `<slot>/.venv/<link's directory>/<one name>`
    becomes the relative link `<name>`; any other absolute link into the
    venv is refused;
  - a relative link may not contain `..`;
  - every link is then followed one component at a time (no `realpath`, at
    most 40 links) and must stay inside the venv and end on a file or a
    directory, or end on `INTERP`.
  Any refusal or error removes the new `.venv` and writes no stage mark.

### Install the applier

Do this on the first install and on every change to `deploy/apply.py`.
`INTERP` (`deploy/apply.py`) is the interpreter the build uses. Set it to this
host's real interpreter file: a regular file, not a symlink, whose every
ancestor is a real directory; all of them root-owned and not writable by group
or others. Check with `namei -l <path>`; on Debian/Ubuntu `/usr/bin/python3` is
a symlink, so name its target (e.g. `/usr/bin/python3.12`). `stage` checks
this before every build. Also confirm `UV` (`/usr/local/bin/uv`).

The applier is copied from its own root-owned checkout,
`/root/spirrow-verimend-applier`, never from a release slot (`/opt/spirrow-verimend`
or `/var/lib/spirrow-verimend-releases/*`): a deploy writes those. `<SHA>` is a
commit on `main` whose `deploy/apply.py` a person has reviewed (for example the
merge commit of the PR that last changed it); check it on GitHub before using it.

```sh
SRC=/root/spirrow-verimend-applier
sudo test -d "$SRC" || sudo git clone https://github.com/SpirrowGames/spirrow-verimend.git "$SRC"
sudo git -C "$SRC" fetch origin
sudo git -C "$SRC" checkout --detach <SHA>
sudo git -C "$SRC" merge-base --is-ancestor <SHA> origin/main && echo on-main   # must print on-main
sudo git -C "$SRC" status --porcelain                                         # must print nothing
sudo useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin verimend-build
sudo install -d -m 0755 -o root -g root /var/cache/spirrow-verimend-build
sudo install -d -m 0755 -o root -g root /usr/local/libexec/spirrow-verimend /var/lib/spirrow-verimend-releases
sudo install -m 0755 -o root -g root "$SRC/deploy/apply.py" /usr/local/libexec/spirrow-verimend/apply
```

(`useradd` is needed only the first time.) The runner calls it as
`sudo -n /usr/bin/python3 -I /usr/local/libexec/spirrow-verimend/apply <command>`.

### What the runner cannot deploy

- A release with a pending migration (`applied != known`). There is no
  procedure for it yet; it is designed in its own thread when one is needed.
- A release that changes a unit file (`units_match` false). **This is not
  supported yet**, by the runner or by hand: `check_config` requires the
  installed units to equal the live slot's, and `inspect` requires them to
  equal the candidate's, so no order of "install the units" and "deploy"
  satisfies both. A procedure for it is designed in its own thread when one
  is needed.

### Moving to two slots

Once, by a person, ending with `init`, in a maintenance window: from step 2
until `init` has passed, no run may start and none may be running. `init` takes
the run lock only for itself, so it does not cover the replacement in step 2.

1. Clone the live code into slot `a` as root (nothing stops yet):
   `sudo git clone https://github.com/SpirrowGames/spirrow-verimend.git /var/lib/spirrow-verimend-releases/a`,
   `sudo git -C /var/lib/spirrow-verimend-releases/a checkout --detach <the sha /opt/spirrow-verimend runs>`,
   `cd /var/lib/spirrow-verimend-releases/a && sudo uv sync --no-dev` (the same trust as today's install).
2. Quiesce runs, then replace `/opt/spirrow-verimend` with the symlink. Let
   `F=/root/verimend-timer-before-move`, the timer's state before the move.

   **2a. Record the timer's state. Once, before anything is stopped; a retry
   never comes back here.**
   - `sudo test ! -e "$F"` must succeed. If `$F` exists, an earlier attempt
     already did 2a: go to 2b and keep `$F`.
   - `systemctl is-active spirrow-verimend.timer | sudo tee "$F"`
   - `S=$(sudo cat "$F") && case "$S" in active|inactive) echo record-ok;; esac`
     must print `record-ok`. If it does not, nothing has been stopped yet, so
     the timer still has its original state: fix the cause, `sudo rm "$F"`, and
     do 2a again.

   **2b. Every attempt, a retry included.**
   - Check `$F` with the same command; it must print `record-ok`. Keep the read
     and the content apart: if `sudo cat` itself fails, keep `$F`, fix that and
     check again. If `$F` reads but does not hold exactly `active` or
     `inactive`, stop: do not delete it and do not record again, because an
     earlier attempt may have stopped the timer. Find the original state
     another way (`journalctl -u spirrow-verimend.timer` shows whether and when
     it was stopped), write it into `$F` by hand, and check again.
   - Only then stop it: `sudo systemctl stop spirrow-verimend.timer`. Start no
     run by hand until step 3 has passed.
   - Wait until `systemctl is-active spirrow-verimend.service` prints
     `inactive` or `failed` (a run in progress ends on its own; do not kill it).
   - `/opt/spirrow-verimend.old` must not exist: `sudo test ! -e /opt/spirrow-verimend.old`.
     If it does, an earlier move is unfinished; resolve that first.
   - `sudo mv /opt/spirrow-verimend /opt/spirrow-verimend.old && sudo ln -s /var/lib/spirrow-verimend-releases/a /opt/spirrow-verimend`,
     then `sudo systemctl restart spirrow-verimend-api.service`.
   - If `mv` succeeded but `ln` failed, `/opt/spirrow-verimend` is gone and
     there is no `switch.json` yet, so `recover` cannot help. Put the old tree
     back with `sudo mv /opt/spirrow-verimend.old /opt/spirrow-verimend`, restart
     the API, fix the cause, and start again at 2b, not 2a (the timer stays
     stopped, and `$F` is kept).
3. `sudo /usr/bin/python3 -I /usr/local/libexec/spirrow-verimend/apply init`.
   Under the run lock, it refuses unless there is no `switch.json` yet,
   `check_config` passes, the symlink points to a slot whose `.git/HEAD` is a
   detached sha, the API runs in that slot with the fixed DB path, `/health`
   answers, and `applied == known`. Then it writes the first `settled` record
   (`by: init`, `from_*` and `request_id` null). `init` does not build
   anything and does not look at the venv: a passing `init` says nothing about
   whether a real build passes the link rules.

   **`init` cannot tell a first move from a lost record.** If `switch.json`
   disappears in operation, that is a fault to investigate; do not run `init`
   to recreate it.

   Once `init` has passed, restore the timer from `$F` with one command, which
   reads it once and acts on that same value:
   `S=$(sudo cat "$F") && case "$S" in active) sudo systemctl start spirrow-verimend.timer && echo restored;; inactive) echo restored;; esac`.
   It must print `restored`. If it prints nothing, apply the 2b rules (a failed
   read: keep `$F`, fix it, run the command again; a bad content: find the
   original state another way) and never treat it as `inactive`. If the read
   was fine and `$F` says `active` but `systemctl start` failed, keep `$F`,
   find out why the start failed, and run the command again.
4. Recommended, not required: run `apply stage --deploy <origin/main's HEAD>`
   and then `apply inspect` once by hand. They touch only the standby slot (the
   DB is read as `verimend`; the symlink and `switch.json` are not changed), and
   this `stage` is the first real check that the uv build, the venv copy, the
   link rules and the source-tree check pass on this host. Until a real `stage`
   succeeds, that is unverified. If it fails, read `error` before deciding
   anything: only `venv_link_refused` means the venv's links need work.
   `not_main_head` (`origin/main` moved), `build_failed` (e.g. a dependency or
   the network in `uv sync`), `source_tree_changed` (the build wrote into the
   source tree) and the others are separate causes. Also confirm the deploy
   runner's user can read `/opt/spirrow-verimend/.git/HEAD` in both slots.
5. Remove `/opt/spirrow-verimend.old` and `/root/verimend-timer-before-move` once satisfied.

### Recover

By a person, under the run lock.

When a deploy stops part-way the record is `switching` or `switched` and every
later deploy is refused. Recovering changes the live service: it is a
production operation a person performs, under the same approval as a deploy
(ADR-2026-10-22-24). Both modes run `check_config` before changing anything;
after the change they restart the API and write `settled` only when `/health`,
the slot's HEAD, `check_running` and the schema (`applied` unchanged and
`== known`) all pass. Where a failure leaves the record depends on the mode
and on which record write it comes before:

- Both modes: a failure in the checks before any change (the lock,
  `check_config`, the preconditions below) leaves the record and the symlink
  as they were, whatever the phase.
- `--to-live` writes no new `switching` record. Started from `switching`, a
  failure before `switched` is written leaves `switching`; writing `switched`
  needs the symlink's directory fsynced first. Started from `switched`, a
  failure in the restart or the checks after it leaves `switched`.
- A fresh `--revert` (from a `by: runner` record, `switching` or `switched`)
  first writes a new `switching` record (`by: recover`, aimed at the old slot),
  before it touches the symlink. A failure before `switched` is written leaves
  that `switching` record, so a `switched` record can go back to `switching`
  this way.
- A resumed `--revert` (from a `by: recover` record) has the same boundary at
  the `switched` write. When the symlink already points at the target it is
  not moved, but its directory is still fsynced.
- On every path, a failure after `switched` is written leaves `switched`.
  The next deploy stays refused until a recover succeeds.

- `apply recover --to-live` -- keep what the symlink points at. Only when the
  symlink points at `to_slot` and its HEAD is `to_sha`; a `switching` record
  becomes `switched` with every other field (`by`, `request_id`) kept.
  Otherwise it refuses and says to use `--revert`.
- `apply recover --revert` -- go back. For a `by: runner` record the target is
  `from_slot`; the record is rewritten with the from/to pairs swapped,
  `request_id: null`, `by: recover`. For a `by: recover` record (a revert that
  stopped part-way) the target is `to_slot` and the record is not rewritten,
  so running it again never turns back to the release that failed. Before
  changing anything it checks the target's HEAD, `applied == known` and that
  its units equal the installed ones. It works with the API stopped.

A `settled` record is refused by both modes: there is nothing to recover.

## Units

- `spirrow-verimend-api.service` -- `verimend serve` on 127.0.0.1:8118, always
  on. Routes: `/health` (service_health polls it), `/runs/latest`, `/runs/{id}`.
  It is read-only (opens the DB `mode=ro`) and has no route that starts a run.
- `spirrow-verimend.service` -- oneshot `verimend run --precision-gate`,
  `TimeoutStartSec=7h` (see "Run duration" below). Exit 3 (another run holds the lock) counts as success
  of the unit. The precision gate is described below.
- `spirrow-verimend.timer` -- nightly at 02:30. **Installed, not enabled.**

Logs go to journald: `journalctl -u spirrow-verimend -u spirrow-verimend-api`.

## Install

```sh
sudo useradd --system --home-dir /var/lib/spirrow-verimend --no-create-home --shell /usr/sbin/nologin verimend
sudo groupadd --system verimend-lock
sudo usermod -aG verimend-lock <deploy-runner-user>   # the Magickit deploy runner's user, and nobody else
sudo install -d -m 0755 -o root -g root /var/lib/spirrow-verimend-releases
sudo git clone https://github.com/SpirrowGames/spirrow-verimend.git /var/lib/spirrow-verimend-releases/a
sudo git -C /var/lib/spirrow-verimend-releases/a checkout --detach origin/main
cd /var/lib/spirrow-verimend-releases/a && sudo uv sync --no-dev
sudo ln -s /var/lib/spirrow-verimend-releases/a /opt/spirrow-verimend
cd /opt/spirrow-verimend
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

Then install the applier from its own checkout ("Install the applier" above;
not from `/opt/spirrow-verimend`, where this block leaves you) and run `init`. A host installed before the two slots moves with "Moving to two
slots".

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
`escalation_error`, `escalation_missing` and `precision_gate`, each run `positive` / `negative` /
`unknown`, and returns the episodes: every open one, and the closed ones with
`closed_at >= closed_since`. Only a confirmed `negative` closes an episode. A
run records `escalation_mode` / `escalation_max_prs` when it starts; a run from
before that is `unrecorded` and is never judged by today's settings.

It also returns two notices, never episodes:

- `stuck`: `running` runs whose liveness is `unknown` now and that started more
  than `VERIMEND_STATUS_STUCK_AFTER_H` (8) hours ago, with `hours_since_start`.
  How long a run has been `unknown` is not recorded. `unknown` does not mean
  dead: a live run is `unknown` too when its `/proc` entries cannot be read
  (tests/test_liveness.py::test_row4_unreadable_boot_id_is_unknown,
  ::test_row7_stat_read_error_other_than_enoent_is_unknown), and every run on a
  non-Linux host is
  (::test_row3_not_linux_is_unknown_before_any_proc_read).
- `stale`: the newest start of any run, and whether it is older than
  `VERIMEND_STATUS_STALE_AFTER_H`. Unset (the default) disables it. While it is
  disabled, a failure before a crawl_run exists (migration, settings, targets)
  is seen only by systemd: `systemctl status spirrow-verimend.service` and
  `journalctl -u spirrow-verimend.service`. service_health's `/health` is the
  resident API and does not see the oneshot run. Set it when the timer is
  enabled.

## Precision gate (M4 (g))

Every start of `spirrow-verimend.service` -- the timer, `systemctl start` --
runs `verimend run --precision-gate`. Inside the run lock, before collect, it
measures the whole golden set (`eval/golden`, dev and holdout) once through
Lexora on the run's tier and scores final-layer stale precision
(`src/verimend/ops/precision_gate.py`). The record is the run's
`stats.precision_gate`:
`{outcome, precision, tp, fp, fn, cases_expected, cases_scored, failed_chunks, tier, models, expected_model, reasons, error}`.

- `inconclusive`: the measurement is not valid -- `VERIMEND_GATE_EXPECTED_MODEL`
  unset, the extractor and judge tiers differ, a case not scored, a chunk
  failed, the Lexora check failed, a model other than the expected one
  answered, `tp + fp = 0`, or the measurement raised.
- `below` / `pass`: a valid measurement with `10*tp >= 9*(tp+fp)` false / true.

Anything but `pass` makes the run `failed` before collect: nothing is mended or
published. `GET /attention` opens a `precision_gate` episode on `below` /
`inconclusive` and closes it only on `pass`. A `verimend run` typed by hand
(no `--precision-gate`) has no `precision_gate` key and neither opens nor
closes the episode. The gate has no cache: every gated run measures.

Before the first gated run on a host (thread msg-794 / msg-800 and Einstein's
go): confirm the *effective* configuration of the Lexora instance
`VERIMEND_LEXORA_URL` points at -- the loaded config file and any
`LEXORA_ROUTING__TIERS__*` environment override -- so that tiers `light` and
`heavy` resolve to the self-hosted vLLM backend and model
(`VERIMEND_GATE_EXPECTED_MODEL`) with no paid fallback. Until that is
confirmed, do not start the unit. If a paid route is reachable, the cost
exemption of 2026-12-14 does not apply: report it to a person.

## Run duration

Measured once, on 2026-12-18 (UTC), with a hand-started
`verimend run --precision-gate` at commit `2afebd5`:

- host: {{HOST_LOOP}} (Windows), not the production Linux host;
- targets: both of `config/targets.yaml` (spirrow-magickit, spirrow-voxelworld);
- `VERIMEND_MEND_PUBLISH=dry_run`, `VERIMEND_DECIDE_MODE=off`, Lexora light
  tier with `VERIMEND_GATE_EXPECTED_MODEL=Qwen3.8-27B`;
- the gate: at most 5 min 18 s (launch 10:19:09 to the first collect request
  10:24:27), `pass` at 0.908;
- the whole run: 251 min (10:19:09 to 14:30:24), `succeeded`, 123 documents,
  12472 claims. Earlier ungated runs took 67-110 min.

`TimeoutStartSec` = `ceil(1.5 * max(whole run, 110 min + gate) / 60 min)` hours
= `ceil(1.5 * 251 / 60)` = 7h. The 1.5 is a margin for operation; how long a run
takes on the production host is checked on its first gated run.

`VERIMEND_STATUS_STUCK_AFTER_H` lists records whose liveness is `unknown`; it
does not look for long live runs. Below a `TimeoutStartSec` of 6h it stays 6;
from 6h it is `TimeoutStartSec` + 1h, so 8. "STUCK after the unit's timeout" is
a target, not a guarantee: systemd may take time to stop a run, and a run
typed by hand has no timeout.

Upgrading: an `EnvironmentFile` copied from an earlier `verimend.env.example`
carries `VERIMEND_STATUS_STUCK_AFTER_H=6`, and that explicit line overrides the
new default of 8. With the 7h `TimeoutStartSec` it would list a live run whose
liveness is `unknown` before the unit's timeout. When you install the new unit,
change that line to 8 (or delete it to take the default). Either way, the
running `spirrow-verimend-api.service` (the `verimend serve` that answers
`/attention`) keeps the environment it started with, so restart it after
editing the `EnvironmentFile`:
`sudo systemctl restart spirrow-verimend-api.service`.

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
