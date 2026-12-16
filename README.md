# Homelab Metrics Dashboard

Always-on health logging for Alcyone, Argos, Selene, and Penelope:
continuous CPU/NVMe temperature, wear, and fan-speed tracking, plus a
record of every weekly backup (Argos's Friday 04:00 `raspiBackup`,
Alcyone's Wednesday 04:00 ReaR) so each one leaves a retrievable trace of
how long it took and how hot it actually got.

Built on the same stack as [OfficeAQI](https://github.com/menthol1979/OfficeAQI):
FastAPI + Uvicorn backend, SQLite storage, a WebSocket live feed, and a
single-page vanilla JS + Apache ECharts frontend (bundled locally, no
CDN dependency), packaged as one Docker container.

## How it works

No new agents run on any host, and this deliberately does **not** poll
Glances a second time for data the HomeLab-Pi5 project (the physical
Argos/Alcyone/Selene dashboard) is already polling every 3 seconds for
itself. Polling is split into three pieces instead:

- **Fast tier (every 3s, `MIRROR_POLL_INTERVAL`):** one HTTP call to
  HomeLab-Pi5's own live-state web mirror at
  `http://192.168.1.17:8081/api/state`, which already carries
  `cpu_temp`/`ssd_temp` (NVMe composite) for Argos, Alcyone, and Selene
  in a single response — that project's own 3s Glances poll, reused
  rather than duplicated. This tier drives the chart resolution and the
  backup-event peak-temperature tracking. Penelope predates that mirror
  and isn't in it, so its `cpu_temp`/`nvme_composite_temp` instead come
  from its own slow-tier Glances poll below (60s cadence instead of 3s)
  — see "Known limitation" further down for the same fallback kicking in
  for any host if the mirror itself goes down.
- **Slow tier (every 60s per host, `SLOW_POLL_INTERVAL`):** a direct,
  low-frequency call to each host's own Glances `/sensors` and `/smart`
  for the handful of fields the mirror doesn't carry: NVMe Sensor 1/2,
  fan RPM, each host's own warn/crit thresholds, and the NVMe
  `critical_warning`/`media_errors`/`percentage_used` fields. These
  change slowly, so 60s is plenty, and this tier's load is negligible
  next to HomeLab-Pi5's continuous 3s poll. The fleet is currently
  mid-migration across two Glances API versions at once — Alcyone/
  Penelope (rebuilt more recently) answer only on `/api/5`, Argos/
  Selene still only answer on `/api/4` — so `glances_client.py` probes
  `config.GLANCES_API_VERSIONS` per host and caches whichever version
  actually works, rather than assuming one version fleet-wide. Once
  every host's Glances image is upgraded, `/api/4` can be dropped from
  that list.
- **Backup events (push, not polled):** each host's backup job calls
  `POST /api/backup-events/start` before it runs and
  `POST /api/backup-events/finish` after, with a bearer token
  (`BACKUP_EVENT_TOKEN`). Peak CPU/NVMe temps are computed from the
  metric rows already stored for that host between start and finish.
  See "Backup event hooks" below for how each host is wired.
- **Live push:** every fast-tier tick is broadcast over `/ws` to any
  open browser tab, so the dashboard updates without polling itself.

Each stored metric row combines the latest fast-tier reading with
whatever the slow tier most recently cached for that host — so a row
is always "complete" even though its fields update at different rates
under the hood.

**Trade-off worth knowing:** `cpu_temp`/`nvme_composite_temp` for
Alcyone/Argos/Selene depend on HomeLab-Pi5's `home-dash.service` (and
its web-mirror thread) being up on Argos. If that service is down, or
Argos's own `glances` container is stopped for any reason (this bit us
once during Argos's own backup — see "Backup event hooks" below), those
two fields fall back to that host's own slow-tier Glances reading
(60s cadence) instead of going blank outright. The slow-tier fields
(wear, critical_warning, media_errors, fan, thresholds) are unaffected
either way, since they're polled independently. Backup events still
open and close, but their peak temps come out empty for a window where
even the slow-tier fallback had nothing (e.g. the host itself was
briefly unreachable, not just the mirror).

**HA pair gotcha — never poll the floating IP for a per-node metric:**
Alcyone and Penelope are a Pacemaker/Corosync + DRBD active/passive
pair. `192.168.1.10` is the pair's *floating* IP — it always answers
from whichever node is currently active, so a per-node metric (CPU/NVMe
temp, wear, uptime, Glances, smartctl, anything labelled "alcyone" or
"penelope") read through it will silently show the wrong node's data
after a failover. This already happened once to the HomeLab-Pi5 physical
dashboard. `app/config.py`'s `HOSTS` therefore points Alcyone and
Penelope at their own fixed addresses (`.13` and `.14`) rather than
`.10` — the floating IP stays correct only for things that *should*
follow the active node (Home Assistant, ProtectPanel, etc.), which this
project doesn't poll at all.

### Data sources, mapped

| Metric | Source |
| --- | --- |
| CPU temperature | HomeLab-Pi5 web mirror, `cpu_temp_c` (guarded by `has_cpu_temp`) for Alcyone/Argos/Selene; Penelope (not in that mirror) falls back to Glances `/sensors`, label `Package id 0` — slow tier |
| NVMe composite temp, Sensor 1 / Sensor 2, critical-warning flag, percentage-used (wear), media errors | NVMe-only (see `has_nvme` below) — HomeLab-Pi5 web mirror for composite temp on Alcyone/Argos/Selene; Glances `/sensors` labels `Composite`/`Sensor 1`/`Sensor 2`, and `/smart` attribute keys `criticalWarning`/`percentageUsed`/`integrityErrors`, for the rest — slow tier |
| Drive temperature, reallocated-sector count, estimated wear % (non-NVMe drive) | Glances `/smart`, whichever attribute key the drive's vendor actually uses (`Temperature_Celsius`/`Airflow_Temperature_Cel`, `Reallocated_Event_Count`/`Reallocated_Sector_Ct`, `Wear_Leveling_Count` - see `GlancesClient.ATA_TEMP_KEYS`/`ATA_REALLOCATED_KEYS`/`ATA_WEAR_KEYS`) — gated on `has_second_drive`; no host currently has one, but this stays ready for the next drive swap — slow tier |
| Fan RPM | Glances `/sensors`, label `pwmfan 0` on Argos/Selene's Active Coolers, `CPU Fan` on Alcyone/Penelope's dell_smm-driven OptiPlex Micros (`has_fan`/`fan_label` per host) — slow tier |
| Backup events | pushed by each host's backup job to `/api/backup-events/start` and `/finish` |

All "Glances `/sensors`"/"Glances `/smart`" rows above go through
whichever REST API version that host currently answers on
(`config.GLANCES_API_VERSIONS`, see "How it works" above) — Argos and
Selene are still on `/api/4`, Alcyone and Penelope on `/api/5`, as of
Dec 2026.

Penelope's drive has genuinely changed twice within days of each other
in Dec 2026, each confirmed via live `/sensors` + `/smart` rather than
assumed: originally a system NVMe plus a separate Crucial BX500 SATA
SSD backing DRBD, then briefly a single Samsung 870 EVO SATA SSD with
no NVMe at all (`has_nvme: False`, its one drive routed through the
`has_second_drive`-gated ATA fields), and as of Dec 16 2026 a single
Samsung 990 PRO NVMe with no second drive - the same shape as Argos,
Selene, and Alcyone. `config.HOSTS["penelope"]` now leaves `has_nvme`/
`has_second_drive` unset so it takes the same defaults (`True`/`False`)
as those three hosts, and its panel renders identically to Alcyone's -
same dell_smm/`CPU Fan` chassis, same single-NVMe drive shape, so the
same card sections in the same order. The `has_nvme`/`has_second_drive`
flags (and the ATA alias-key machinery in `GlancesClient`) stay in the
codebase for whenever a host's drive layout next diverges from that
shape, rather than being torn out - see `config.py`'s `HOSTS["penelope"]`
comment for the full history and the "don't assume the next swap"
warning.

All temperature readings (fast-tier mirror and slow-tier Glances alike)
are range-checked (0-150°C, and Celsius-unit-checked where Glances
supplies a unit) before being trusted — a fan-speed sensor matching a
temperature-field lookup once showed up as a 1357°C reading on the
HomeLab-Pi5 dashboard, and this guards against the same failure mode
here. See `GlancesClient._coerce_temp` / `mirror_client._plausible_temp`.

### Backup event hooks

Both hooks keep their curl calls in small root-only scripts (chmod 700,
they hold the token) rather than inline in a unit or crontab: systemd
strips `\"` escapes inside `ExecStopPost=/bin/bash -c '...'` before bash
sees them, which once sent invalid JSON to `/finish` and left the event
to be marked `interrupted`.

- **Argos** (`raspibackup.service`, Fridays 04:00):
  `ExecStartPre` posts `/start`;
  `ExecStopPost=/usr/local/bin/raspibackup-finish.sh` posts `/finish`
  with `completed`/`failed` from systemd's `$SERVICE_RESULT`.
  raspiBackup must **not** stop the Docker daemon, or this container
  goes down with it, records no temps, and marks the open event
  `interrupted` on restart. `/usr/local/etc/raspiBackup.conf` therefore
  uses `DEFAULT_STOPSERVICES="/usr/local/bin/raspibackup-stop-containers.sh"`
  and `DEFAULT_STARTSERVICES="/usr/local/bin/raspibackup-start-containers.sh"`,
  which stop and restart every container except `homelab-metrics`
  (the list of stopped ones is kept in
  `/var/lib/raspibackup-stopped-containers.list`).
- **Alcyone** (ReaR, Wednesdays 04:00): `/etc/cron.d/rear-backup` runs
  `/usr/local/bin/rear-backup-wrapper.sh`, which posts `/start`
  (host `alcyone`), runs `/usr/sbin/rear mkbackup`, then posts `/finish`
  with `completed`/`failed` from ReaR's exit code. Both curls use
  `--max-time 10` and never block the backup if Argos is unreachable.

Per-sensor `warning`/`critical` thresholds are pulled from Glances too
(each host's own lm-sensors config, slow tier) and used for
color-coding on the frontend, rather than one hardcoded threshold for
every host.

### Known limitation: no `throttled` (undervoltage/thermal) flag

The original spec asked for the Pi's undervoltage/throttling flag
(`vcgencmd get_throttled`). Glances' API does not expose this on any of
the three hosts — it isn't part of the `sensors`, `smart`, or any other
plugin surfaced at `/api/4/pluginslist`. This field is *not* currently
collected. If it matters later, the simplest fix without adding a new
agent would be a small custom Glances plugin, or a tiny sidecar script
on Argos/Selene that shells out to `vcgencmd` and exposes it on a local
port this app could poll too.

## Retention

- Routine metrics: 30 days, rolling (`METRICS_RETENTION_DAYS` in `app/config.py`).
- Backup-event summaries (start/end/duration/peak temps): 365 days,
  rolling (`BACKUP_EVENT_RETENTION_DAYS`) — kept longer than routine
  metrics since it's only ~52 rows/year and lets you spot backups
  getting hotter over months, which a 30-day window would hide.
- A retention sweep runs hourly in the background.

## Running locally (dev)

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Then open http://localhost:8000/. It will start polling the real
Alcyone/Argos/Selene Glances APIs immediately (LAN access required).

**Don't point `data/` at a NAS/SMB-mounted path when running locally.**
SQLite over this homelab's NAS mount throws `disk I/O error` on
`executescript` (same class of issue as the git-object-corruption gotcha
hit on the OfficeAQI NAS folder) — run it from local disk. This isn't a
concern for the Docker deployment below, since that uses a local Docker
named volume, not a NAS bind mount.

## Deployment (Portainer, on Argos)

Matches the OfficeAQI pattern: a Portainer-managed stack rather than a
manual `docker compose up`, so it can be updated from a git pull instead
of a manual redeploy.

1. Push this repo to GitHub (see below).
2. In Portainer on Argos → Stacks → Add stack → Repository, point it at
   this repo, and deploy `docker-compose.yml` as-is.
3. It exposes the dashboard on **port 8098** (`http://192.168.1.17:8098/`).
   This was free when checked (8080 Gatus, 8081 the HomeLab-Pi5 web
   mirror, 8090 in use, 3000 Homepage, 9443 Portainer) — worth a quick
   re-check before first deploy in case that's changed.
4. Metric data persists in the `homelab_metrics_data` Docker volume, so
   redeploys/updates don't lose history.

### Updating the stack after a code change

Portainer's "Pull and redeploy" for a git-sourced, `build:`-based stack
has two failure modes that have actually been hit here — don't assume
a green "success" toast in Portainer means the running container
matches the latest commit:

- **Never check "Re-pull image".** This stack has no registry image —
  Docker builds it locally from the Dockerfile. Checking that box makes
  Portainer try to `docker pull docker.io/library/homelab-metrics-homelab-metrics:latest`,
  which doesn't exist on Docker Hub, and it fails with "pull access
  denied". Leave it unchecked.
- **Even unchecked, "Pull and redeploy" can silently recreate the
  container from a stale checkout** — Portainer reports success but
  the app's still running old code.

**Recommended: skip Portainer and redeploy with one command on Argos.**
It finds the stack's folder from the running container's compose label,
syncs a fresh checkout of `main` into it, and rebuilds under the same
`homelab-metrics` project name so the data volume stays attached:

```
W=$(docker inspect homelab-metrics --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}'); sudo test -d "$W" || { echo "compose folder not found: $W"; false; } && rm -rf /tmp/hm-fresh && git clone -q --depth 1 https://github.com/menthol1979/HomelabMetrics.git /tmp/hm-fresh && sudo rsync -a --exclude .git /tmp/hm-fresh/ "$W/" && rm -rf /tmp/hm-fresh && sudo bash -c "cd '$W' && docker compose -p homelab-metrics up -d --build" && docker ps --filter name=homelab-metrics --format '{{.Names}}  {{.Status}}'
```

Notes on that command:

- The label currently holds Argos's real path
  (`/home/nickkal/docker/portainer/data/compose/7`). If Portainer
  redeploys the stack itself, the label may switch back to Portainer's
  internal path (`/data/compose/<N>`); the command then stops with
  "compose folder not found" instead of writing anywhere wrong. In that
  case, prefix the path with `/home/nickkal/docker/portainer`.
- The folder is root-only, which is why the existence check and the
  `cd` both run under sudo.
- The last line should print `homelab-metrics  Up ...`. The container
  is down for only a few seconds while it's recreated.

- **Always keep `-p homelab-metrics`.** A bare
  `docker compose up -d --build` from that folder derives the project
  name from the folder itself (e.g. `7`), which creates a parallel
  image/network/volume and looks exactly like the metric history got
  wiped — it didn't, it's just sitting unused under the wrong project
  name. `docker volume ls | grep homelab` shows both if this happens;
  the real one is `homelab-metrics_homelab_metrics_data`.
- **After any rebuild, hard-refresh the browser tab (Cmd+Shift+R).** A
  stale cached `app.js`/`index.html` pair can throw a JS error before
  the page ever opens its WebSocket, which looks exactly like being
  stuck on "connecting…" forever even though the backend is healthy.

## Repo notes

Don't run git directly against a NAS-mounted copy of this folder:
`git init`/`git commit` there throws `fatal: ... is not a valid object`,
the same network-mount corruption hit on the OfficeAQI NAS folder.
Work from a local-disk clone instead.

## Open items not decided yet

- **Alerting:** intentionally left as a passive dashboard for now (no
  ntfy/Gatus threshold notice) per your call - revisit once you've seen
  real data and know what threshold actually matters.
- **Additional hosts:** Pyravlos wasn't included in this first pass;
  adding it later is just one more entry in `app/config.py`'s `HOSTS`
  dict plus confirming its Glances `sensors`/`smart` plugins are enabled.
