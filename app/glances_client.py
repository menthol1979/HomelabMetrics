"""
Slow-tier async client for a single host's Glances REST API: NVMe
Sensor 1/2, fan RPM, per-host warn/crit thresholds (all from /sensors),
plus critical_warning/media_errors/percentage_used (from /smart).

The fleet is mid-migration across two Glances API versions at once,
not on a single shared version - confirmed Dec 2026 when Alcyone/
Penelope (rebuilt more recently during the HA cluster work) came up
speaking only /api/5, while Argos/Selene still 404 on /api/5 and only
answer on /api/4. /api/5 also restructured both endpoints' responses:
the list is now wrapped as {"data": [...]} instead of a bare list, and
each /smart drive entry's numbered attributes moved from flat dict
values keyed "1".."23" to a proper "attributes" list - see
_parse_smart()/_drive_attrs_and_label() below. The per-attribute "key"
vocabulary itself (criticalWarning, percentageUsed,
Temperature_Celsius, ...) is unchanged across both versions, so
config.SMART_KEYS still applies as-is to either shape.

_get() below probes config.GLANCES_API_VERSIONS (newest first) per
host and caches whichever version actually answers, so this keeps
working regardless of which hosts have been upgraded yet, and recovers
on its own (next poll) once a host's Glances image does get updated.

cpu_temp and the NVMe composite temperature are deliberately NOT
fetched here any more - those come from HomeLab-Pi5's web mirror at the
fast tier instead (see mirror_client.py and config.py's docstring), so
this client only needs to run at config.SLOW_POLL_INTERVAL.

This client no longer does any backup detection - see config.py's
module docstring for why that moved to a push-based webhook instead of
a Glances processlist check.
"""

import logging
import re
from typing import Any

import httpx

from . import config

logger = logging.getLogger("homelab_metrics.glances_client")


class GlancesClient:
    def __init__(self, host_key: str, host_cfg: dict[str, Any]):
        self.host_key = host_key
        self.cfg = host_cfg
        # Which API version last worked for this host, if any - None
        # until the first successful poll. One GlancesClient instance
        # lives for the whole run_slow_poller loop (see poller.py), so
        # this persists across polls instead of re-probing every tick.
        self._api_version: str | None = None

    async def _get(self, client: httpx.AsyncClient, path: str) -> Any:
        # Try the cached version first (if any) for a one-request happy
        # path, then whatever's left of config.GLANCES_API_VERSIONS -
        # this also means a host that gets upgraded (or rolled back)
        # between polls is picked up automatically on the very next
        # poll, since every version is still attempted in order.
        order = [self._api_version] if self._api_version else []
        order += [v for v in config.GLANCES_API_VERSIONS if v not in order]

        last_404: httpx.Response | None = None
        for version in order:
            url = f"http://{self.cfg['ip']}:{self.cfg['port']}/api/{version}/{path}"
            resp = await client.get(url, timeout=config.HTTP_TIMEOUT)
            if resp.status_code == 404:
                # This host doesn't speak this API version - not an
                # error, just try the next one.
                last_404 = resp
                continue
            resp.raise_for_status()
            self._api_version = version
            payload = resp.json()
            # /api/5 wraps list endpoints as {"data": [...], "time_since_update":
            # ..., ...} instead of the bare list /api/4 returns - unwrap
            # it here once so _parse_sensors/_parse_smart don't need to
            # know which version answered.
            if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                return payload["data"]
            return payload

        # Every known version 404'd for this host - surface the last
        # 404 as a normal HTTP error so poll_slow's except clause logs
        # "host unreachable" and keeps serving last-known-good values,
        # same as any other failure, instead of raising something that
        # slips past that catch.
        self._api_version = None
        last_404.raise_for_status()

    async def poll_slow(self, client: httpx.AsyncClient) -> dict[str, Any] | None:
        """Fetch /sensors + /smart for this host and normalize the
        slow-tier fields into one dict. Returns None (and logs) if the
        host is unreachable, rather than raising, so one down host
        never stops the others from polling."""
        try:
            sensors, smart = await self._get(client, "sensors"), await self._get(client, "smart")
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("slow poll failed for host=%s: %s", self.host_key, exc)
            return None

        return {
            "host": self.host_key,
            **self._parse_sensors(sensors),
            **self._parse_smart(smart),
        }

    def _parse_sensors(self, sensors: list[dict[str, Any]]) -> dict[str, Any]:
        by_label = {entry.get("label"): entry for entry in sensors if isinstance(entry, dict)}

        out: dict[str, Any] = {}

        cpu_entry = by_label.get(self.cfg["cpu_temp_label"])
        out["cpu_temp_warn"], out["cpu_temp_crit"] = self._sane_thresholds(cpu_entry)
        # Not a DB column, not broadcast - poller.py's run_fast_loop
        # consumes this as a fallback for hosts (e.g. Penelope) that
        # HomeLab-Pi5's mirror doesn't cover, or if the mirror is down.
        out["cpu_temp_slow"] = self._coerce_temp(cpu_entry)

        # Sensor 1/2 only - "Composite" is supplied by the mirror at the
        # fast tier instead (see module docstring).
        for field in ("nvme_sensor1_temp", "nvme_sensor2_temp"):
            entry = by_label.get(config.NVME_SENSOR_LABELS[field])
            out[field] = self._coerce_temp(entry)

        composite_entry = by_label.get(config.NVME_SENSOR_LABELS["nvme_composite_temp"])
        out["nvme_composite_warn"], out["nvme_composite_crit"] = self._sane_thresholds(composite_entry)
        out["nvme_composite_temp_slow"] = self._coerce_temp(composite_entry)

        # Per-host override (Alcyone's "CPU Fan" vs. the Pi Active
        # Coolers' "pwmfan 0" default) - see config.py's FAN_LABEL and
        # each host's "fan_label".
        fan_entry = by_label.get(self.cfg.get("fan_label", config.FAN_LABEL))
        out["fan_rpm"] = self._coerce_fan_rpm(fan_entry)

        return out

    @staticmethod
    def _coerce_fan_rpm(entry: dict | None) -> float | None:
        """Same spirit as _coerce_temp, inverted: a real collision seen
        on Alcyone's own sensors - Glances returned two different entries
        both labeled "dell_smm 0", one a 57C temperature and the other a
        1368 RPM fan speed, same label, different sensor category. Only
        trust a value whose unit says RPM (when Glances bothers to send
        one) and that falls in a plausible range for a case/CPU fan."""
        if not entry:
            return None
        value = entry.get("value")
        if not isinstance(value, (int, float)):
            return None
        unit = entry.get("unit")
        if unit not in (None, "R", "RPM"):
            return None
        if not (0 <= value <= 20000):
            return None
        return float(value)

    @staticmethod
    def _coerce_temp(entry: dict | None) -> float | None:
        """Defensive guard against a non-temperature sensor (most
        plausibly a fan) slipping into a temperature field through a
        label mix-up - this exact failure mode once showed a fan
        reading as 1357 degrees on the HomeLab-Pi5 dashboard. Only
        trust a value that looks like a Celsius reading per Glances'
        own unit field (when it bothers to send one) and that falls in
        a range physically possible for a CPU or NVMe drive - anything
        else is treated as missing rather than trusted."""
        if not entry:
            return None
        value = entry.get("value")
        if not isinstance(value, (int, float)):
            return None
        unit = entry.get("unit")
        if unit not in (None, "C", "°C"):
            return None
        if not (0 <= value <= 150):
            return None
        return float(value)

    @staticmethod
    def _sane_thresholds(entry: dict | None) -> tuple[float | None, float | None]:
        """Glances passes lm-sensors thresholds through verbatim,
        including a 65261 sentinel some drivers use for "unset". Treat
        anything absurdly high as not-configured so the frontend falls
        back to its own default band instead of drawing a useless line
        near 65000 degrees."""
        if not entry:
            return None, None
        warn, crit = entry.get("warning"), entry.get("critical")
        warn = warn if isinstance(warn, (int, float)) and warn < 200 else None
        crit = crit if isinstance(crit, (int, float)) and crit < 200 else None
        return warn, crit

    @staticmethod
    def _drive_attrs_and_label(drive: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """Normalizes one /smart drive entry to (attributes-by-key,
        device label) regardless of which Glances API version produced
        it, since the fleet currently has hosts on both at once (see
        this module's docstring): /api/5 nests numbered attributes in
        an "attributes" list and names the drive "name"; /api/4
        scattered them as flat dict values keyed "1".."23" and named
        the drive "DeviceName" instead. Look each attribute up by its
        own "key" field either way, rather than assuming a fixed
        numeric index (never guaranteed stable across versions or
        drive types)."""
        if isinstance(drive.get("attributes"), list):
            by_key = {
                attr.get("key"): attr
                for attr in drive["attributes"]
                if isinstance(attr, dict) and "key" in attr
            }
            return by_key, drive.get("name")
        by_key = {
            attr.get("key"): attr
            for attr in drive.values()
            if isinstance(attr, dict) and "key" in attr
        }
        return by_key, drive.get("DeviceName")

    # ATA SMART attribute names are vendor-assigned, not standardized -
    # different drives report conceptually-equivalent readings under
    # different names (and sometimes genuinely different attribute IDs
    # that just happen to track something similar). Confirmed across
    # two real drives so far: Penelope's old Crucial BX500 used
    # "Temperature_Celsius"/"Reallocated_Event_Count"; its replacement,
    # a Samsung 870 EVO (Dec 2026 hardware swap - single SATA SSD now,
    # no NVMe at all), uses "Airflow_Temperature_Cel"/
    # "Reallocated_Sector_Ct" instead. Each list below is tried in
    # order, first match wins - add to these rather than assuming
    # either vendor's spelling is universal.
    ATA_TEMP_KEYS = ("Temperature_Celsius", "Airflow_Temperature_Cel")
    ATA_REALLOCATED_KEYS = ("Reallocated_Event_Count", "Reallocated_Sector_Ct")
    # Wear/life-remaining is a separate, narrower list from the two
    # above - deliberately NOT including Crucial/Micron's
    # "Percent_Lifetime_Remain" (attribute 202), since its raw-value
    # polarity is genuinely ambiguous and model/firmware-dependent even
    # in vendor documentation (see the comment where this was first
    # investigated, below). "Wear_Leveling_Count" (attribute 177) is
    # safe to add here because Samsung's own SMART-attributes whitepaper
    # documents its normalized value explicitly as "percentage of
    # remaining P/E cycles" - unambiguous polarity, counting down from
    # ~100 as the drive wears. Confirmed against a real Samsung 870 EVO
    # (Penelope, Dec 2026). Add a vendor's key here only once its
    # documentation (not just a forum guess) confirms the same
    # unambiguous meaning - see _coerce_ata_wear_pct below for how it's
    # converted to a "percentage used" to match the NVMe wear row's
    # sense (higher = more worn).
    ATA_WEAR_KEYS = ("Wear_Leveling_Count",)

    @staticmethod
    def _first_attr(attrs: dict[str, Any], keys: tuple[str, ...]) -> dict | None:
        for key in keys:
            if key in attrs:
                return attrs[key]
        return None

    def _parse_smart(self, smart: list[dict[str, Any]]) -> dict[str, Any]:
        """Most hosts in this fleet have an NVMe drive, whose /smart
        entry uses NVMe SMART-log keys - criticalWarning,
        percentageUsed, integrityErrors, etc, matching config.SMART_KEYS
        - so rather than assume smart[0] is always "the" drive, find
        whichever entry actually matches config.SMART_KEYS and treat
        that as primary. Any other drive found (classic ATA SMART
        attributes, a completely different key vocabulary - see
        ATA_TEMP_KEYS/ATA_REALLOCATED_KEYS above) is surfaced separately
        via the extra_drive_* fields instead of being forced into the
        NVMe-shaped fields it doesn't have.

        Penelope (see config.py's "has_nvme": False) has no NVMe drive
        at all as of its Dec 2026 hardware swap - just one SATA SSD -
        so for that host primary_attrs never matches anything and the
        sole drive naturally ends up as the "extra" one below; the
        frontend hides the now-permanently-empty NVMe rows for any host
        with has_nvme false instead of showing them as blank."""
        out: dict[str, Any] = {field: None for field in config.SMART_KEYS}
        out["extra_drive_label"] = None
        out["extra_drive_temp"] = None
        out["extra_drive_reallocated_sectors"] = None
        out["extra_drive_wear_pct"] = None
        if not smart:
            return out

        primary_attrs: dict[str, Any] | None = None
        extra_drive: dict[str, Any] | None = None

        for drive in smart:
            by_attr_key, device_label = self._drive_attrs_and_label(drive)
            if primary_attrs is None and any(k in by_attr_key for k in config.SMART_KEYS.values()):
                primary_attrs = {k: v.get("value") for k, v in by_attr_key.items()}
                continue
            if extra_drive is None:
                extra_drive = {"device": device_label, "attrs": by_attr_key}

        if primary_attrs:
            for field, attr_key in config.SMART_KEYS.items():
                out[field] = primary_attrs.get(attr_key)

        if extra_drive:
            out["extra_drive_label"] = extra_drive["device"]
            out["extra_drive_temp"] = self._coerce_ata_temp(
                self._first_attr(extra_drive["attrs"], self.ATA_TEMP_KEYS)
            )
            out["extra_drive_reallocated_sectors"] = self._coerce_ata_count(
                self._first_attr(extra_drive["attrs"], self.ATA_REALLOCATED_KEYS)
            )
            out["extra_drive_wear_pct"] = self._coerce_ata_wear_pct(
                self._first_attr(extra_drive["attrs"], self.ATA_WEAR_KEYS)
            )

        return out

    @staticmethod
    def _coerce_ata_temp(attr: dict | None) -> float | None:
        """ATA SMART temperature attributes (e.g. Temperature_Celsius)
        report their raw value as a string like "45 (Min/Max 21/57)" -
        take the leading number as the current reading, same 0-150C
        plausibility guard as _coerce_temp."""
        if not attr:
            return None
        raw = attr.get("raw")
        if isinstance(raw, (int, float)):
            value = raw
        elif isinstance(raw, str):
            match = re.match(r"-?\d+", raw.strip())
            if not match:
                return None
            value = int(match.group())
        else:
            return None
        if not (0 <= value <= 150):
            return None
        return float(value)

    @staticmethod
    def _coerce_ata_count(attr: dict | None) -> int | None:
        """ATA SMART attributes like Reallocated_Event_Count report their
        raw value as a numeric string - 0 is healthy, any nonzero is
        worth seeing regardless of the drive vendor."""
        if not attr:
            return None
        raw = attr.get("raw")
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _coerce_ata_wear_pct(attr: dict | None) -> int | None:
        """Samsung's Wear_Leveling_Count (see ATA_WEAR_KEYS above) uses
        its NORMALIZED "value" field, not "raw" - a 0-100-ish scale
        starting near 100 (fresh) and counting down as the drive wears,
        per Samsung's own documentation. Converted here to a used
        percentage (100 - value) so it reads the same direction as the
        NVMe wear row (higher = more worn), and range-checked the same
        way as every other coerced field - a value outside 0-100 is
        treated as missing rather than trusted."""
        if not attr:
            return None
        value = attr.get("value")
        try:
            value = int(value)
        except (TypeError, ValueError):
            return None
        if not (0 <= value <= 100):
            return None
        return 100 - value
