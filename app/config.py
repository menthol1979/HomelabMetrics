"""
Static configuration for the Homelab Metrics Dashboard.

Polling is split across two independent tiers to avoid duplicating the
HomeLab-Pi5 project's own 3s Glances polling of Argos/Alcyone/Selene
(see that repo's config.example.h - CFG_*_GLANCES_POLL_INTERVAL_SEC):

  - FAST tier (MIRROR_POLL_INTERVAL): one HTTP call to HomeLab-Pi5's own
    "web mirror" at MIRROR_URL, which already dumps its live-polled
    cpu_temp/ssd_temp for Alcyone/Argos/Selene in one response. No
    duplicate Glances traffic at all for these two fields on those
    three hosts. Penelope isn't covered by that mirror (it predates the
    HA pair), so for Penelope specifically cpu_temp/nvme_composite_temp
    instead fall back to its own slow-tier Glances reading - see
    glances_client.py's cpu_temp_slow/nvme_composite_temp_slow and
    poller.py's run_fast_loop for the fallback. Same safety net covers
    the other three hosts too if the mirror itself is ever down.
  - SLOW tier (SLOW_POLL_INTERVAL): a direct, low-frequency call per
    host to Glances' own /sensors and /smart, for the handful of fields
    the web mirror doesn't carry (NVMe Sensor 1/2, fan RPM, per-host
    warn/crit thresholds, critical_warning, media_errors,
    percentage_used). These change slowly, so 60s is plenty and this
    tier's load is negligible next to HomeLab-Pi5's continuous 3s poll.

Backup detection is push-based, not polled: each host's backup job
calls POST /api/backup-events/{start,finish} (see main.py) - Argos's
raspibackup.service via ExecStartPre/ExecStopPost, Alcyone's ReaR cron
job via /usr/local/bin/rear-backup-wrapper.sh - so a backup window is
ground truth from the job itself rather than inferred. An earlier version of this guessed by
grepping Glances' processlist for "raspiBackup"/"pigz"/"gzip" in any
process's cmdline - that both false-positived on unrelated commands
that merely mention the unit name (e.g. `systemctl status
raspibackup.service`) and could silently miss the real thing, since a
timed-out Glances call under real backup I/O load just returned False.
Peak temps for a finished event are computed after the fact from the
metrics rows already recorded for that host in [start_ts, end_ts] -
see db.get_peak_temps_in_window() - rather than tracked live tick by
tick, so there's nothing to miss even if a tick is slow or dropped.
"""

import os

# IMPORTANT: Alcyone and Penelope are a Pacemaker/Corosync + DRBD
# active/passive HA pair. 192.168.1.10 is the pair's FLOATING IP - it
# always answers from whichever node is currently active, so it must
# NEVER be used as a per-node polling target here (it would silently
# show one node's metrics under the other node's name after a
# failover, exactly like the HomeLab-Pi5 physical dashboard once did).
# Each node's own fixed address is used instead: .13 for Alcyone, .14
# for Penelope. The floating IP is still correct for anything that
# should follow the active node (Home Assistant, ProtectPanel, etc.) -
# just not for per-node metrics like these.
#
# Dict order here drives the frontend's 2x2 host grid (top-left to
# bottom-right) and the chart host-tabs, both of which just render
# config.HOSTS in order - keep it as Argos/Selene on top, Alcyone/
# Penelope on the bottom if that's ever rearranged again.
HOSTS = {
    "argos": {
        "display_name": "Argos",
        "ip": "192.168.1.17",
        "port": 61208,
        "cpu_temp_label": "cpu_thermal 0",
        "is_backup_host": True,
        "has_fan": True,
    },
    "selene": {
        "display_name": "Selene",
        "ip": "192.168.1.16",
        "port": 61208,
        "cpu_temp_label": "cpu_thermal 0",
        "is_backup_host": False,
        "has_fan": True,
    },
    "alcyone": {
        "display_name": "Alcyone",
        "ip": "192.168.1.13",
        "port": 61208,
        "cpu_temp_label": "Package id 0",
        "is_backup_host": False,
        # Upgraded (Oct 2026) from the 8500T OptiPlex 3060 Micro (no
        # readable fan sensor - that box is Penelope now) to an i3-13100T
        # OptiPlex, whose dell_smm driver DOES expose one - confirmed
        # live via /api/5/sensors: label "CPU Fan", unit "R" (RPM),
        # type "fan_speed". Different label than Argos/Selene's Pi
        # Active-Cooler "pwmfan 0" (config.FAN_LABEL's default), so this
        # host overrides it - see GlancesClient._parse_sensors.
        "has_fan": True,
        "fan_label": "CPU Fan",
    },
    "penelope": {
        "display_name": "Penelope",
        "ip": "192.168.1.14",
        "port": 61208,
        "cpu_temp_label": "Package id 0",
        # The HA standby's own backup story isn't wired up yet (still
        # planning per the HA runbook) - flip this once it posts its
        # own /api/backup-events.
        "is_backup_host": False,
        # Dec 2026: Penelope was rebuilt on totally new hardware - same
        # dell_smm-driven i3-13100T OptiPlex family as Alcyone's current
        # box, confirmed via live /sensors (label "CPU Fan", unit "R",
        # same dell_smm 0 collision pattern as Alcyone - see
        # GlancesClient._coerce_fan_rpm). Overrides config.FAN_LABEL the
        # same way Alcyone does. This part of the hardware has stayed
        # stable across the drive changes below.
        "has_fan": True,
        "fan_label": "CPU Fan",
        # Penelope's drive has genuinely changed twice within days of
        # each other in Dec 2026 - each time confirmed via live
        # /sensors + /smart rather than assumed, since guessing wrong
        # here means either hiding real NVMe wear/health data or
        # showing permanently-blank NVMe rows (see "has_nvme" in
        # main.py's /api/hosts response and glances_client.py's
        # _parse_smart docstring for how this flag is used):
        #   1. Originally: system NVMe + a separate Crucial BX500 SATA
        #      SSD backing DRBD (has_nvme implied True, has_second_drive
        #      True).
        #   2. Briefly: a single Samsung 870 EVO SATA SSD, no NVMe at
        #      all (has_nvme False, has_second_drive True - its only
        #      drive routed through the "extra" ATA fields).
        #   3. Current (confirmed Dec 16 2026): a single Samsung 990
        #      PRO NVMe, no second drive at all - back to the same
        #      shape as Argos/Selene/Alcyone, so has_nvme/
        #      has_second_drive are left unset below and take their
        #      normal defaults (True/False) like every other host.
        # If this drive changes again, re-confirm via live curl first
        # rather than editing this blind - don't assume the next swap
        # goes back to one of the two shapes above.
    },
}

# HomeLab-Pi5's own live-state web mirror (src/web_state_json.cpp),
# already polling Argos/Alcyone/Selene's Glances every 3s for its
# physical dashboard. Its per-host JSON carries: cpu_temp_c,
# has_cpu_temp, ssd_temp_c (NVMe "Composite" reading only),
# has_ssd_temp, ssd_health_pct, has_ssd_health - see that repo's
# src/web_state_json.cpp::glances_json() for the authoritative shape.
MIRROR_URL = "http://192.168.1.17:8081/api/state"
MIRROR_POLL_INTERVAL = 3

# NVMe temperature sensor labels shared across all hosts (only used by
# the slow tier now - the fast tier's composite reading comes from the
# mirror instead).
NVME_SENSOR_LABELS = {
    "nvme_composite_temp": "Composite",
    "nvme_sensor1_temp": "Sensor 1",
    "nvme_sensor2_temp": "Sensor 2",
}

# Glances REST API versions to try per host, newest first -
# glances_client.py's GlancesClient._get() probes these in order and
# caches whichever one a host actually answers on. Needed because the
# fleet is mid-migration: Alcyone/Penelope (rebuilt more recently)
# speak only /api/5, Argos/Selene still only answer on /api/4 (confirmed
# live, Dec 2026). Add a new version here (newest first) rather than
# replacing "4" outright, until every host's Glances image is upgraded.
GLANCES_API_VERSIONS = ("5", "4")

# Default fan sensor label - the Raspberry Pi Active Coolers on Argos/
# Selene. Overridden per-host where it doesn't apply (Alcyone's "fan_label"
# above) - see GlancesClient._parse_sensors.
FAN_LABEL = "pwmfan 0"

# SMART attribute keys (Glances' `smart` plugin, pySMART-derived), looked
# up by the per-attribute "key" field rather than by numeric index, since
# the numeric keys aren't guaranteed stable across smartctl/pySMART
# versions.
SMART_KEYS = {
    "nvme_critical_warning": "criticalWarning",
    "nvme_percentage_used": "percentageUsed",
    # Glances/pySMART surfaces nvme-cli's "media_errors" (from
    # `nvme smart-log`) under the friendly name "Integrity errors".
    "nvme_media_errors": "integrityErrors",
}

# Shared secret the POST /api/backup-events/{start,finish} webhooks
# require as `Authorization: Bearer <token>` - set via the container's
# environment (docker-compose.yml), matching value goes in
# raspibackup.service's ExecStartPre/ExecStopPost curl calls. Unset
# means those endpoints are refused outright rather than left open.
BACKUP_EVENT_TOKEN = os.environ.get("BACKUP_EVENT_TOKEN")

SLOW_POLL_INTERVAL = 60

HTTP_TIMEOUT = 6

# Retention.
METRICS_RETENTION_DAYS = 30
BACKUP_EVENT_RETENTION_DAYS = 365  # summaries only; ~52 rows/year regardless
RETENTION_SWEEP_INTERVAL = 3600  # run the prune job hourly

DB_PATH = "data/homelab_metrics.db"
