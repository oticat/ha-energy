"""Fetches battery plans from the Oticat Energy service and works out what applies now.

The site's battery, solar and grid settings live in the service, tied to the token. This
side sends only where the house is, its SOC and its recent hourly consumption.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial
import logging
import re
from typing import Any

import aiohttp

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .const import (
    CONF_GRID_ENTITY,
    CONF_GRID_EXPORT_ENTITY,
    CONF_HEATER_CONSUMING_STATE,
    CONF_HEATER_FLOW_ENTITY,
    CONF_HEATER_GRID_ENTITY,
    CONF_INVERTER,
    CONF_INVERTER_PREFIX,
    CONF_LOAD_ENTITY,
    CONF_APPROVED,
    CONF_APPROVED_ENTITIES,
    CONF_APPROVED_INVERTERS,
    CONF_PROGRAM_POWER,
    CONF_SOLAR_ENTITY,
    CONF_SOC_ENTITY,
    CONF_TOKEN,
    CONF_URL,
    CONF_ZONE,
    DEFAULT_URL,
    DEFAULT_ZONE,
    DOMAIN,
    HEATER_DEVICE_DOMAINS,
    HEATER_SENSOR_DOMAINS,
    HISTORY_DAYS,
    INVERTER_DEYE,
    INVERTER_NONE,
    MAX_HEATERS,
    PLAN_PATH,
    heater_key,
)
from .catalogue import build_catalogue
from .inverter import DeyeWriter
from .heater import HeaterController, subentry_heaters

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(minutes=15)
HISTORY_REFRESH = timedelta(hours=1)
FALLBACK_MIN_SOC = 10
FALLBACK_SEGMENTS = 6
# Bumped only if the shape of the stored configuration changes.
APPLIED_STORE_VERSION = 1

# The subentry keys that hold an entity id, so a rename in Home Assistant is caught before it is
# written and a device that does not exist never replaces one that does. What each one may point at
# is checked separately: a device is driven through a switch, an input_boolean or a climate, while
# the two the controller reads are sensors.
HEATER_DEVICE_KEYS = frozenset({heater_key(i, "entity") for i in range(1, MAX_HEATERS + 1)})
HEATER_SENSOR_KEYS = frozenset({CONF_HEATER_GRID_ENTITY, CONF_HEATER_FLOW_ENTITY})
HEATER_ENTITY_KEYS = HEATER_DEVICE_KEYS | HEATER_SENSOR_KEYS

# The site's four meters, which are energy sensors and are read as such.
SENSOR_KEYS = frozenset({CONF_LOAD_ENTITY, CONF_GRID_ENTITY, CONF_GRID_EXPORT_ENTITY, CONF_SOLAR_ENTITY})


class PlanRequestError(Exception):
    """The service refused the request or could not be reached."""

    def __init__(self, message: str, unauthorized: bool = False) -> None:
        super().__init__(message)
        self.unauthorized = unauthorized


def read_soc(hass: HomeAssistant, entity_id: str) -> float | None:
    """Current SOC in percent, or None when the entity has no usable value."""
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        return float(state.state)
    except ValueError:
        return None


def location(hass: HomeAssistant, zone: str | None = None) -> dict[str, Any]:
    """Where the inverter is: the chosen zone, by default the home zone.

    A zone that no longer exists falls back to Home Assistant's own location, without a
    zone name, and the coordinator reports it.
    """
    state = hass.states.get(zone or DEFAULT_ZONE)
    lat = state.attributes.get("latitude") if state else None
    lon = state.attributes.get("longitude") if state else None
    if lat is None or lon is None:
        return {"latitude": hass.config.latitude, "longitude": hass.config.longitude, "timezone": hass.config.time_zone}
    return {"latitude": lat, "longitude": lon, "timezone": hass.config.time_zone, "zone": state.name}


def entities(conf: dict[str, Any], approved: set[str] | None = None) -> dict[str, Any]:
    """This inverter's local entity choices, sent with each plan.

    dom.oti.cat can't read a subentry's settings, so it echoes them back on the site's card and
    uses them to preselect the fields in Change setup. An entity the user has unapproved is left
    out: the echo must describe what this side really runs.
    """

    def allowed(value: Any) -> Any:
        if approved is None or value is None:
            return value
        return value if value in approved else None

    return {
        "soc": allowed(conf.get(CONF_SOC_ENTITY)),
        "load": allowed(conf.get(CONF_LOAD_ENTITY)),
        "grid": allowed(conf.get(CONF_GRID_ENTITY)),
        "grid_export": allowed(conf.get(CONF_GRID_EXPORT_ENTITY)),
        "solar": allowed(conf.get(CONF_SOLAR_ENTITY)),
        "zone": allowed(conf.get(CONF_ZONE)),
        "inverter": conf.get(CONF_INVERTER),
        "inverter_prefix": conf.get(CONF_INVERTER_PREFIX),
        "program_power": conf.get(CONF_PROGRAM_POWER),
    }


async def request_plan(hass: HomeAssistant, conf: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    """POST one plan request. Used by the coordinator and by the config flow's token check."""
    url = conf.get(CONF_URL, DEFAULT_URL).rstrip("/") + PLAN_PATH
    session = async_get_clientsession(hass)
    try:
        async with session.post(
            url,
            json=body,
            headers={"Authorization": f"Bearer {conf[CONF_TOKEN]}"},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            if resp.status == 401:
                raise PlanRequestError("Token rejected", unauthorized=True)
            data = await resp.json(content_type=None)
            if resp.status != 200:
                raise PlanRequestError(f"HTTP {resp.status}: {data.get('error') if isinstance(data, dict) else data}")
            return data
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise PlanRequestError(f"{type(err).__name__}: {err}") from err


def fallback_segments(min_soc: int, count: int) -> list[dict[str, Any]]:
    """Plain self-consumption on every program, evenly spread over the day."""
    step = 24 * 60 // count
    return [
        {"start": f"{(k * step) // 60:02d}:{(k * step) % 60:02d}", "grid_charge": False, "soc": min_soc}
        for k in range(count)
    ]


class EnergyCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Keeps the latest plan, the view of it that applies right now, and drives the inverter."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {subentry.title}", update_interval=UPDATE_INTERVAL
        )
        self.subentry = subentry
        self.plan: dict[str, Any] | None = None
        self.error: str | None = None
        self._history: dict[str, tuple[datetime, list[dict[str, Any]]]] = {}
        self._states: dict[
            tuple[tuple[str, ...], str], tuple[datetime, dict[str, list[tuple[datetime, str]]]]
        ] = {}
        self._version: str | None = None
        # The configuration the service last sent, kept here and in a small store so it survives
        # a restart: dom is the source of truth, and a service that cannot be reached must not
        # change how the site already behaves.
        self._store = Store(hass, APPLIED_STORE_VERSION, f"{DOMAIN}.{subentry.subentry_id}")
        self.applied: dict[str, Any] | None = None
        self.apply_error: str | None = None
        # A high-consumption switch flip that has not reached the service yet, so the switch shows
        # what was asked for instead of snapping back until the next plan answers.
        self._heaters_switch: bool | None = None
        # Set when the service asks for the entities it can offer, and kept until it stops
        # asking, which is how the settings page fills its pickers on a private Home Assistant.
        self._send_catalogue = False
        # A catalogue send is due on the first request after setup, so a change of the approved
        # entities (which reloads the entry) reaches the service without it having to ask.
        self._catalogue_pending = True
        conf = self.conf
        self.writer: DeyeWriter | None = None
        if conf.get(CONF_INVERTER) == INVERTER_DEYE and self.approved_prefix:
            self.writer = DeyeWriter(hass, conf.get(CONF_INVERTER_PREFIX, "deye"), int(conf.get(CONF_PROGRAM_POWER, 5000)))
        # Water heaters run on the same plan. Real-time, so the controller listens to the grid
        # power itself instead of waiting for the 15-minute plan refresh.
        self.heater = HeaterController(hass, self)

    @property
    def conf(self) -> dict[str, Any]:
        """The inverter's settings plus the service URL from the parent entry."""
        return {CONF_URL: self.config_entry.data.get(CONF_URL, DEFAULT_URL), **self.subentry.data}

    @property
    def approval(self) -> dict[str, Any]:
        """What this Home Assistant allows the service to use, as stored in the entry's options."""
        approved = self.config_entry.options.get(CONF_APPROVED)
        return approved if isinstance(approved, dict) else {}

    @property
    def approved(self) -> set[str]:
        """The entity ids this site may read and drive. Everything else is refused."""
        return {e for e in (self.approval.get(CONF_APPROVED_ENTITIES) or []) if isinstance(e, str)}

    @property
    def approved_inverters(self) -> set[str]:
        """The inverter prefixes this Home Assistant lets the site write to."""
        return {p for p in (self.approval.get(CONF_APPROVED_INVERTERS) or []) if isinstance(p, str)}

    @property
    def approved_prefix(self) -> bool:
        return self.conf.get(CONF_INVERTER_PREFIX) in self.approved_inverters

    def allows(self, entity_id: Any) -> bool:
        """Whether that entity may be read, uploaded or switched."""
        return isinstance(entity_id, str) and entity_id in self.approved


    def applied_heaters(self) -> dict[str, Any] | None:
        """The device thresholds the service last sent, or None when it has not sent any."""
        heaters = (self.applied or {}).get("heaters")
        return heaters if isinstance(heaters, dict) else None

    @property
    def heaters_enabled(self) -> bool:
        """What the high-consumption switch shows: the site's setting, or one not yet confirmed."""
        if self._heaters_switch is not None:
            return self._heaters_switch
        return self.heater.enabled

    async def async_set_heaters_enabled(self, enabled: bool) -> None:
        """The high-consumption switch was flipped here.

        dom.oti.cat owns the setting, so the change travels with the next plan request, and the
        switch shows what was asked for until the answer comes back with it stored. It is the one
        setting that goes the other way; everything else the integration only reports.
        """
        self._heaters_switch = enabled
        self.async_update_listeners()
        await self.async_request_refresh()

    def applied_config(self) -> dict[str, Any]:
        """The part of the configuration this side is running, echoed with each plan.

        Only what the integration actually applies is echoed, so the service can tell what is in
        sync from what is still waiting; everything else in the service's configuration is none of
        our business.
        """
        applied = self.applied or {}
        out: dict[str, Any] = {}
        if isinstance(applied.get("heaters"), dict):
            out["heaters"] = applied["heaters"]
        if isinstance(applied.get("program_power"), (int, float)):
            out["program_power"] = applied["program_power"]
        if isinstance(applied.get("entities"), dict):
            out["entities"] = applied["entities"]
        return out

    def _entity_problem(self, changed: dict[str, Any]) -> str | None:
        """Which of the entities the service sent this Home Assistant cannot accept, or None.

        An entity that does not exist is almost always a rename here that the site has not caught
        up with, so the whole change is refused rather than half applied, and the error travels
        back in `applied` for the settings page to show.
        """
        for conf_key, value in changed.items():
            if value is None:
                continue   # a device slot the service no longer uses
            if conf_key == CONF_HEATER_CONSUMING_STATE:
                if not isinstance(value, str) or not value or len(value) > 40:
                    return f"{value} is not a state name"
            elif conf_key in HEATER_ENTITY_KEYS:
                if not isinstance(value, str) or self.hass.states.get(value) is None:
                    return f"{value} does not exist"
                # Existence is not enough: a value is only applied when it is something this
                # integration is meant to touch, so an answer (or a typo) can never make it
                # switch a light, open a cover or unlock a door.
                allowed = HEATER_DEVICE_DOMAINS if conf_key in HEATER_DEVICE_KEYS else HEATER_SENSOR_DOMAINS
                if value.split(".")[0] not in allowed:
                    return f"{value} is not a {' or '.join(allowed)} entity"
                if not self.allows(value):
                    return f"{value} is not allowed in Home Assistant"
            elif conf_key.startswith("heater_"):
                # A device's rated power and its HVAC mode are values, not entity ids: there is
                # nothing here to look up, and a wrong type is dropped when the device is built.
                continue
            elif conf_key == CONF_INVERTER:
                if value not in (INVERTER_DEYE, INVERTER_NONE):
                    return f"{value} is not an inverter control"
            elif conf_key == CONF_INVERTER_PREFIX:
                if not re.fullmatch(r"[a-z0-9_]{1,40}", str(value)):
                    return f"{value} is not an inverter prefix"
                if value not in self.approved_inverters:
                    return f"{value} is not allowed in Home Assistant"
            elif not isinstance(value, str):
                return f"{value} is not an entity id"
            elif conf_key == CONF_ZONE:
                if value.split(".")[0] != "zone" or self.hass.states.get(value) is None:
                    return f"{value} is not a zone"
                if not self.allows(value):
                    return f"{value} is not allowed in Home Assistant"
            elif conf_key == CONF_SOC_ENTITY:
                # A SOC may be a sensor, a number helper or an input_number, and nothing else.
                allowed = ("sensor", "number", "input_number")
                if value.split(".")[0] not in allowed or self.hass.states.get(value) is None:
                    return f"{value} is not a {' or '.join(allowed)} entity"
                if not self.allows(value):
                    return f"{value} is not allowed in Home Assistant"
            elif conf_key in SENSOR_KEYS:
                # The four meters are read as energy sensors; anything else would be read as zero.
                if value.split(".")[0] != "sensor" or self.hass.states.get(value) is None:
                    return f"{value} is not a sensor entity"
                if not self.allows(value):
                    return f"{value} is not allowed in Home Assistant"
            elif self.hass.states.get(value) is None:
                return f"{value} does not exist"
        # A Deye needs its programs to write to.
        inverter = (self.subentry.data or {}).get(CONF_INVERTER)
        inverter = changed.get(CONF_INVERTER, inverter)
        if inverter == INVERTER_DEYE:
            prefix = changed.get(CONF_INVERTER_PREFIX) or (self.subentry.data or {}).get(CONF_INVERTER_PREFIX)
            if not any(self.hass.states.get(f"{d}.{prefix}_program_1_soc") for d in ("number", "input_number")):
                return f"{prefix}_program_1_soc does not exist"
        return None

    def _apply_picks(self, config: Any) -> None:
        """Write the entities the service sent into the subentry, which is where HA keeps them.

        Everything else is applied in place; these cannot be, because the sensors, the writer and
        the heater controller are all built from them when the entry is set up. Updating the
        subentry reloads the entry, which rebuilds them from the new choices.

        Both the inverter's entities and what the high-consumption devices need are here, because
        they are the same kind of thing: a choice of this house's entities, made on the settings
        page, which only Home Assistant can hold.
        """
        if not isinstance(config, dict):
            return
        entities = config.get("entities") if isinstance(config.get("entities"), dict) else {}
        heaters = config.get("heaters") if isinstance(config.get("heaters"), dict) else {}
        wanted: dict[str, Any] = {}
        for conf_key, value in (
            (CONF_SOC_ENTITY, entities.get("soc")),
            (CONF_LOAD_ENTITY, entities.get("load")),
            (CONF_GRID_ENTITY, entities.get("grid")),
            (CONF_GRID_EXPORT_ENTITY, entities.get("grid_export")),
            (CONF_SOLAR_ENTITY, entities.get("solar")),
            (CONF_ZONE, entities.get("zone")),
            (CONF_INVERTER, entities.get("inverter")),
            (CONF_INVERTER_PREFIX, entities.get("inverter_prefix")),
            (CONF_HEATER_GRID_ENTITY, heaters.get("grid_entity")),
            (CONF_HEATER_FLOW_ENTITY, heaters.get("flow_entity")),
            (CONF_HEATER_CONSUMING_STATE, heaters.get("consuming_state")),
        ):
            if not isinstance(value, str) or not value:
                continue
            if conf_key == CONF_INVERTER_PREFIX:
                if value not in self.approved_inverters:
                    continue   # not allowed in Home Assistant
            elif conf_key not in (CONF_INVERTER, CONF_HEATER_CONSUMING_STATE):
                if not self.allows(value):
                    continue   # the user has not allowed it: leave the field as it is
            wanted[conf_key] = value
        # The devices, one slot each, in priority order. A slot the service does not fill is
        # cleared, so a device it drops stops being switched; None in the subentry is simply an
        # empty slot.
        sent = heaters.get("devices")
        if isinstance(sent, list):
            for i in range(1, MAX_HEATERS + 1):
                item = sent[i - 1] if i <= len(sent) else None
                item = item if isinstance(item, dict) else {}
                entity = item.get("entity")
                power = item.get("power_w")
                mode = item.get("hvac_mode")
                if isinstance(entity, str) and entity and not self.allows(entity):
                    entity = None   # not allowed in Home Assistant
                wanted[heater_key(i, "entity")] = entity if isinstance(entity, str) and entity else None
                wanted[heater_key(i, "power")] = float(power) if isinstance(power, (int, float)) else None
                wanted[heater_key(i, "hvac_mode")] = mode if isinstance(mode, str) and mode else None
        changed = {k: v for k, v in wanted.items() if self.subentry.data.get(k) != v}
        if not changed:
            return
        problem = self._entity_problem(changed)
        if problem:
            raise ValueError(problem)
        _LOGGER.warning("Applying the entities dom.oti.cat chose: %s", ", ".join(sorted(changed)))
        if self.hass.config_entries.async_update_subentry(
            self.config_entry, self.subentry, data={**self.subentry.data, **changed}, title=self.subentry.title
        ):
            # The sensors, the writer and the controller were all built from the old choices, so
            # the entry has to be set up again. Scheduled rather than awaited: this runs in the
            # middle of an update, and Home Assistant's own advice is not to await a reload from
            # inside the integration that asked for it.
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    @callback
    def _apply_config(self) -> None:
        """Hand the configuration the service sent to the parts that use it."""
        if self.writer:
            power = (self.applied or {}).get("program_power")
            if isinstance(power, (int, float)) and power > 0:
                self.writer.program_power = int(power)
        self.heater.refresh_config()

    def _prune_applied(self) -> None:
        """Take out of what this side runs anything the user no longer allows.

        The stored configuration is a copy of what the service last sent; revoking an entity in
        Home Assistant has to stop it being read or switched even while the copy still names it. The
        next plan from the service then differs from what is running, is refused whole, and the
        reason reaches the site's card.
        """
        if not isinstance(self.applied, dict):
            return
        applied: dict[str, Any] = self.applied
        dropped: list[str] = []
        entities = applied.get("entities")
        if isinstance(entities, dict):
            entities = dict(entities)
            for key in ("soc", "load", "grid", "grid_export", "solar", "zone"):
                value = entities.get(key)
                if isinstance(value, str) and not self.allows(value):
                    entities[key] = None
                    dropped.append(value)
            applied["entities"] = entities
        heaters = applied.get("heaters")
        if isinstance(heaters, dict):
            heaters = dict(heaters)
            for key in ("grid_entity", "flow_entity"):
                value = heaters.get(key)
                if isinstance(value, str) and not self.allows(value):
                    heaters[key] = None
                    dropped.append(value)
            devices = heaters.get("devices")
            if isinstance(devices, list):
                kept = []
                for device in devices:
                    entity = device.get("entity") if isinstance(device, dict) else None
                    if isinstance(entity, str) and not self.allows(entity):
                        dropped.append(entity)
                        continue
                    kept.append(device)
                heaters["devices"] = kept
            applied["heaters"] = heaters
        if dropped:
            self.apply_error = f"{', '.join(sorted(set(dropped)))} is not allowed in Home Assistant"
            _LOGGER.warning("Not using %s: not allowed in Home Assistant", ", ".join(sorted(set(dropped))))

    async def async_setup(self) -> None:
        """Recompute the current view at every hour change, between plan fetches."""
        # Reported with each plan so dom.oti.cat can show which version runs and offer updates.
        self._version = str((await async_get_integration(self.hass, DOMAIN)).version)
        stored = await self._store.async_load() or {}
        self.applied = stored.get("config") if isinstance(stored.get("config"), dict) else None
        # The last plan travels with it. The service may be unreachable for the whole restart — a
        # power cut that took the router with it — and the plan it produced is still the one the
        # inverter is running, so it is restored here instead of starting from a made-up fallback.
        plan = stored.get("plan")
        if (
            isinstance(plan, dict)
            and isinstance(plan.get("hours"), list)
            and isinstance(plan.get("segments"), list)
            and isinstance(plan.get("horizon_end"), str)
            and isinstance(plan.get("site"), dict)
        ):
            self.plan = plan
        self._prune_applied()
        self._apply_config()

        @callback
        def _hour_changed(_now: datetime) -> None:
            self.async_set_updated_data(self.view())

        self.config_entry.async_on_unload(
            async_track_time_change(self.hass, _hour_changed, minute=0, second=5)
        )
        if self.writer:
            self.config_entry.async_on_unload(self.async_add_listener(self._write_inverter))
        if self.heater.active:
            await self.heater.async_setup()
            self.config_entry.async_on_unload(self.heater.async_stop)

    # What the view and the sensors read from the plan, kept across a restart.
    _PLAN_STORE_KEYS = (
        "hours", "segments", "site", "horizon_end", "generated_at", "sources",
        "cost_eur", "baseline_eur", "savings_eur",
    )

    def _plan_for_store(self) -> dict[str, Any] | None:
        if not isinstance(self.plan, dict):
            return None
        return {key: self.plan.get(key) for key in self._PLAN_STORE_KEYS if key in self.plan}

    async def _persist(self) -> None:
        """Keep what this side is running, so a restart resumes where it was."""
        await self._store.async_save({"config": self.applied, "plan": self._plan_for_store()})

    @callback
    def _write_inverter(self) -> None:
        # Only a plan the service produced may be written. The fallback view is for the sensors
        # while there is no plan at all (a first start with the service unreachable), and writing
        # it would replace the programs the inverter is already running with values nobody chose.
        if self.writer and self.data and self.plan is not None:
            self.config_entry.async_create_background_task(
                self.hass, self.writer.async_apply(self.data["segments"]), f"oticat_energy_inverter_{self.subentry.subentry_id}"
            )

    async def entity_history(self, entity_id: str | None) -> list[dict[str, Any]]:
        """The last 14 days of hourly `change` for one energy sensor, refreshed hourly.

        The grid sensor may be signed (negative while exporting); `change` keeps the sign, so
        the service can turn each hour into a grid cost or a little export revenue.
        """
        if not entity_id or not self.allows(entity_id):
            return []
        now = dt_util.utcnow()
        cached = self._history.get(entity_id)
        if cached and now - cached[0] < HISTORY_REFRESH:
            return cached[1]
        start = now.replace(minute=0, second=0, microsecond=0) - timedelta(days=HISTORY_DAYS)
        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start,
            None,
            {entity_id},
            "hour",
            {"energy": "kWh"},
            {"change"},
        )
        rows = [
            {"start": dt_util.utc_from_timestamp(row["start"]).isoformat(), "kwh": round(row["change"], 4)}
            for row in stats.get(entity_id, [])
            if row.get("change") is not None
        ]
        self._history[entity_id] = (now, rows)
        return rows

    async def state_history(
        self, entities: list[str], start: datetime, end: datetime
    ) -> dict[str, list[tuple[datetime, str]]]:
        """The state changes of some entities between two instants, oldest first.

        The heaters' short-day count is measured from this: how long their devices actually ran.
        Energy statistics cannot answer it — a switch has no statistics at all — so this reads the
        raw states instead, with the state in force at `start` first, so a device that has been on
        since before the window counts from its beginning.
        """
        wanted = tuple(sorted(e for e in entities if e and self.allows(e)))
        if not wanted:
            return {}
        key = (wanted, start.isoformat())
        now = dt_util.utcnow()
        cached = self._states.get(key)
        if cached and now - cached[0] < HISTORY_REFRESH:
            return cached[1]
        raw = await get_instance(self.hass).async_add_executor_job(
            partial(
                get_significant_states,
                self.hass,
                start,
                end,
                entity_ids=list(wanted),
                include_start_time_state=True,
                significant_changes_only=True,
                no_attributes=True,
            )
        )
        out: dict[str, list[tuple[datetime, str]]] = {entity_id: [] for entity_id in wanted}
        for entity_id, rows in (raw or {}).items():
            series: list[tuple[datetime, str]] = []
            for row in rows:
                when = row.get("last_updated") if isinstance(row, dict) else getattr(row, "last_updated", None)
                state = row.get("state") if isinstance(row, dict) else getattr(row, "state", None)
                if when is not None and isinstance(state, str):
                    series.append((when, state))
            out[entity_id] = series
        self._states[key] = (now, out)
        return out

    async def _async_update_data(self) -> dict[str, Any]:
        conf = self.conf
        soc_entity = conf.get(CONF_SOC_ENTITY)
        # An entity this Home Assistant has not allowed is not read, let alone uploaded.
        soc = read_soc(self.hass, soc_entity) if self.allows(soc_entity) else None
        if soc is None:
            # No SOC means no plan, but not no request: the configuration and the catalogue are
            # still worth having. A fresh site has no sensors picked yet, and a battery sensor
            # that is down must not leave the site stuck on an old configuration.
            self.error = f"{soc_entity or 'the SOC entity'} has no value"
        # Each measured sensor becomes an hourly history: consumption, grid import, grid export
        # and solar production. A recorder problem keeps the last copy and must not stop planning.
        wanted = {
            "load_history": conf.get(CONF_LOAD_ENTITY),
            "grid_history": conf.get(CONF_GRID_ENTITY),
            "grid_export_history": conf.get(CONF_GRID_EXPORT_ENTITY),
            "solar_history": conf.get(CONF_SOLAR_ENTITY),
        }
        histories: dict[str, list[dict[str, Any]]] = {}
        try:
            for key, entity_id in wanted.items():
                histories[key] = await self.entity_history(entity_id)
        except Exception as err:  # noqa: BLE001 - a recorder problem must not stop planning
            _LOGGER.warning("Could not read history: %s", err)
            for key, entity_id in wanted.items():
                histories.setdefault(key, self._history.get(entity_id or "", (None, []))[1])
        # What the water heaters drew, hour by hour, for the day chart: a switch has no energy
        # statistics, so it comes from its state history. Empty for a site that drives none.
        histories["heat_history"] = await self.heater.heat_history()
        # The zone is an approved entity like any other; without it the plan still needs somewhere,
        # so Home Assistant's own location goes out without the zone's name.
        zone = conf.get(CONF_ZONE)
        if self.allows(zone):
            where = location(self.hass, zone)
        else:
            where = {
                "latitude": self.hass.config.latitude,
                "longitude": self.hass.config.longitude,
                "timezone": self.hass.config.time_zone,
            }
        body = {
            "location": where,
            # Without a SOC the service answers with the configuration only, which is what a site
            # needs before it has a sensor to read.
            "state": {} if soc is None else {"soc": soc},
            **histories,
            "entities": entities(conf, self.approved),
            # What this side is running, so the service can tell what is in sync from what is
            # still waiting and what failed.
            "applied": {
                "ok": self.apply_error is None,
                "error": self.apply_error,
                "config": self.applied_config(),
            },
            # `approved` tells the service whether this Home Assistant has allowed any entities at
            # all: until it has, the settings page has nothing to offer and says so, instead of
            # asking for a list that will never come. Older services ignore the extra field.
            "client": {
                "integration": self._version,
                "ha": HA_VERSION,
                "approved": bool(self.approved or self.approved_inverters),
            },
        }
        # What the subentry holds for the high-consumption devices, so the service can adopt what
        # the site has never expressed itself: the numbers (which it only takes until it has
        # applied a configuration, or a site that tuned them here would silently drop to its
        # defaults, which it did once) and the wiring, which it takes whenever the site has never
        # named it — otherwise a site that chose its devices here would stop driving them.
        if conf.get(CONF_HEATER_GRID_ENTITY):
            body["legacy"] = {"heaters": subentry_heaters(conf, self.approved)}
        # The high-consumption switch, when it has been flipped here and not yet confirmed. dom
        # owns the setting and stores it with the rest of the configuration, which then comes back
        # in `config`; the switch is on unless this says otherwise.
        if self._heaters_switch is not None:
            body["heaters_enabled"] = self._heaters_switch

        # The approved list is sent on the first request after setup (a change of approval reloads
        # the entry) and whenever the service asks for it. It is only ever what was approved.
        sent_catalogue = False
        if self._catalogue_pending or self._send_catalogue:
            body["catalogue"] = build_catalogue(self.hass, self.approved, self.approved_inverters)
            sent_catalogue = True
            self._catalogue_pending = False
        try:
            answer = await request_plan(self.hass, conf, body)
            # An answer with no hours is a configuration, not a plan: keep covering now with the
            # plan we already had.
            if answer.get("hours"):
                self.plan = answer
                self.error = None if "zone" in where else f"{conf.get(CONF_ZONE) or DEFAULT_ZONE} not found, using Home Assistant's location"
            await self._take_config(answer.get("config"))
            await self._persist()
            # The service asks until it has one; once it stops, the copy that just went out was
            # good enough and there is no reason to keep sending it.
            if answer.get("want_catalogue"):
                if not self._send_catalogue:
                    self._send_catalogue = True
                    # The catalogue rides on the next request. Asking is usually the settings page
                    # waiting for the list, so go again now instead of in fifteen minutes.
                    self.config_entry.async_create_background_task(
                        self.hass, self.async_request_refresh(), f"oticat_energy_catalogue_{self.subentry.subentry_id}"
                    )
            elif sent_catalogue:
                self._send_catalogue = False
        except PlanRequestError as err:
            # Keep the last plan: it covers until its horizon_end, usually the end of tomorrow.
            self.error = str(err)
            _LOGGER.warning("Plan request failed: %s", err)
        return self.view()

    async def _take_config(self, config: Any) -> None:
        """Apply the configuration the service sent, and keep it for a restart.

        dom is the source of truth, so a new configuration is applied as it arrives. A failure
        leaves the previous one in place and is reported back with the next plan.
        """
        # Any answer settles the switch: whatever it asked for is what the service holds now, so
        # from here the configuration's own value is what shows.
        self._heaters_switch = None
        if isinstance(config, dict) and config != self.applied:
            previous = self.applied
            try:
                self.applied = config
                self.apply_error = None
                self._apply_config()
                self._apply_picks(config)
            except Exception as err:  # noqa: BLE001 - a bad configuration must not stop planning
                self.applied = previous
                self.apply_error = str(err)
                _LOGGER.warning("Applying the site configuration failed: %s", err)
                return
            return
        # The entities are checked even when nothing has changed: reconfiguring the inverter in
        # Home Assistant, or a hand edit, can drop what we wrote into the subentry, and the site
        # would then read nothing while believing it is up to date.
        try:
            self._apply_picks(self.applied)
            self.apply_error = None
        except Exception as err:  # noqa: BLE001 - a bad entity must not stop planning
            self.apply_error = str(err)
            _LOGGER.warning("Applying the site entities failed: %s", err)

    def view(self) -> dict[str, Any]:
        """What applies now, from the last plan, or self-consumption once it has run out."""
        plan = self.plan
        site = (plan or {}).get("site", {})
        min_soc = int(site.get("min_soc", FALLBACK_MIN_SOC))
        count = int(site.get("max_segments", FALLBACK_SEGMENTS))
        now = dt_util.utcnow()
        current = None
        if plan and dt_util.parse_datetime(plan["horizon_end"]) > now:
            for hour in plan["hours"]:
                start = dt_util.parse_datetime(hour["start"])
                if start <= now < start + timedelta(hours=1):
                    current = hour
                    break
        if current is None:
            return {
                "status": "fallback",
                "error": self.error,
                "action": "self_consume",
                "grid_charge": False,
                "soc_target": min_soc,
                "preheat": False,
                "price": None,
                "segments": fallback_segments(min_soc, count),
                "plan": plan,
            }
        return {
            "status": "stale" if self.error else "ok",
            "error": self.error,
            "action": current["action"],
            "grid_charge": current["grid_charge"],
            "soc_target": current["soc_target"],
            # This hour's buy price is cheap enough to heat from the grid without surplus.
            "preheat": bool(current.get("preheat", False)),
            # This hour's PVPC buy price, for the water heater's cheap-hour decision.
            "price": current.get("price"),
            "segments": plan["segments"],
            "plan": plan,
        }
