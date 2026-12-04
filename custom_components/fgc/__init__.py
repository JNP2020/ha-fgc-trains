"""The FGC Trains integration."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .alerts_coordinator import AlertsCoordinator
from .api import FgcApiClient, FgcApiError, FgcAuthError
from .const import (
    ATTR_DESTINATION,
    ATTR_LIMIT,
    ATTR_STATION,
    CARD_JS_FILENAME,
    CONF_API_KEY,
    CONF_ENABLE_AIR_QUALITY,
    CONF_ENABLE_ALERTS,
    CONF_ENABLE_CARBON_FOOTPRINT,
    CONF_ENABLE_MAP,
    CONF_ENABLE_SKI,
    CONF_ENABLE_SKI_PARKING,
    CONF_ENABLE_WEBCAMS,
    CONF_NO_BOARD_CAMERA,
    CONF_STATIONS,
    DOMAIN,
    FRONTEND_URL_BASE,
)
from .coordinator import FgcCoordinator
from .extra_coordinators import (
    AirQualityCoordinator,
    CarbonFootprintCoordinator,
    SkiParkingCoordinator,
    WebcamCoordinator,
)
from .ski_coordinator import SkiCoordinator
from .util import slugify
from .vehicle_coordinator import FgcVehicleCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.DEVICE_TRACKER,
    Platform.CAMERA,
]

# What `entry.runtime_data` holds: "coordinator", "client", "stations" plus
# one key per optional feature (see _OPTIONAL_FEATURES), None when disabled.
type FgcConfigEntry = ConfigEntry[dict[str, Any]]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_GET_DEPARTURES = "get_departures"
SERVICE_GET_DEPARTURES_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_STATION): cv.string,
        vol.Optional(ATTR_DESTINATION): cv.string,
        vol.Optional(ATTR_LIMIT, default=5): vol.All(vol.Coerce(int), vol.Range(min=1, max=20)),
    }
)


@dataclass(frozen=True)
class _OptionalFeature:
    """One secondary, independently-toggleable data source.

    Declaring these in a table instead of as separate near-identical
    if/else blocks keeps `async_setup_entry` and `_remove_stale_entities`
    from growing another near-copy-paste branch every time a new optional
    feature is added — adding one is now a single new entry here.

    `data_key` is the key this feature's coordinator is stored under in
    `entry.runtime_data` (also used as its log name, with
    underscores turned to spaces).
    """

    data_key: str
    option_flag: str
    default_enabled: bool
    factory: Callable[[HomeAssistant, FgcApiClient, FgcCoordinator], DataUpdateCoordinator]
    empty_default: Any


_OPTIONAL_FEATURES: tuple[_OptionalFeature, ...] = (
    _OptionalFeature(
        "vehicle_coordinator",
        CONF_ENABLE_MAP,
        True,
        lambda hass, client, coordinator: FgcVehicleCoordinator(hass, client, coordinator),
        {},
    ),
    _OptionalFeature(
        "ski_coordinator",
        CONF_ENABLE_SKI,
        True,
        lambda hass, client, _coordinator: SkiCoordinator(hass, client),
        {},
    ),
    _OptionalFeature(
        "alerts_coordinator",
        CONF_ENABLE_ALERTS,
        True,
        lambda hass, client, _coordinator: AlertsCoordinator(hass, client),
        [],
    ),
    # Off by default: niche/low-demand data sources added after the core
    # feature set, kept opt-in so most users don't pay their (small) API
    # cost for entities they'll never look at.
    _OptionalFeature(
        "air_quality_coordinator",
        CONF_ENABLE_AIR_QUALITY,
        False,
        lambda hass, client, _coordinator: AirQualityCoordinator(hass, client),
        {},
    ),
    _OptionalFeature(
        "ski_parking_coordinator",
        CONF_ENABLE_SKI_PARKING,
        False,
        lambda hass, client, _coordinator: SkiParkingCoordinator(hass, client),
        {},
    ),
    _OptionalFeature(
        "webcam_coordinator",
        CONF_ENABLE_WEBCAMS,
        False,
        lambda hass, client, _coordinator: WebcamCoordinator(hass, client),
        {},
    ),
    _OptionalFeature(
        "carbon_footprint_coordinator",
        CONF_ENABLE_CARBON_FOOTPRINT,
        False,
        lambda hass, client, _coordinator: CarbonFootprintCoordinator(hass, client),
        None,
    ),
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration-level `fgc.get_departures` action."""

    async def _handle_get_departures(call: ServiceCall) -> dict[str, Any]:
        return _get_departures(hass, call.data)

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_DEPARTURES,
        _handle_get_departures,
        schema=SERVICE_GET_DEPARTURES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    return True


def _get_departures(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, Any]:
    """Answer `fgc.get_departures` from the coordinators' already-fetched data.

    No extra API calls: this reads the same cached, realtime-corrected list
    the departure sensors use, merged across destinations. `station` may be
    a station code ("PC") or its name, `destination` is a case-insensitive
    substring of the destination name.
    """
    wanted = data[ATTR_STATION].strip().casefold()
    destination_filter = (data.get(ATTR_DESTINATION) or "").strip().casefold()
    limit = data[ATTR_LIMIT]
    now = dt_util.now()

    known: list[str] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        coordinator: FgcCoordinator = entry.runtime_data["coordinator"]
        stations = entry.runtime_data["stations"]
        for code in coordinator.station_codes:
            name = stations.get(code, {}).get("name", code)
            known.append(f"{name} ({code})")
            if wanted not in (code.casefold(), name.casefold()):
                continue
            departures = [
                dep
                for dep in coordinator.get_board(code)
                if destination_filter in dep["destination"].casefold()
            ][:limit]
            return {
                "station": name,
                "station_code": code,
                "departures": [
                    {
                        "line": dep["line"],
                        "destination": dep["destination"],
                        "platform": dep["platform"],
                        "departure": dep["datetime"].isoformat(),
                        "minutes": max(0, int((dep["datetime"] - now).total_seconds() // 60)),
                        "realtime": dep["realtime"],
                    }
                    for dep in departures
                ],
            }

    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="station_not_configured",
        translation_placeholders={
            "station": data[ATTR_STATION],
            "configured": ", ".join(sorted(known)) or "-",
        },
    )


async def async_setup_entry(hass: HomeAssistant, entry: FgcConfigEntry) -> bool:
    """Set up FGC Trains from a config entry."""
    await _async_register_frontend_resources(hass)

    session = async_get_clientsession(hass)
    client = FgcApiClient(session, entry.data.get(CONF_API_KEY))
    _wire_low_quota_repair_issue(hass, entry, client)

    try:
        stations = await client.async_get_stations()
    except FgcAuthError as err:
        raise ConfigEntryAuthFailed("Invalid FGC API key") from err
    except FgcApiError as err:
        raise ConfigEntryNotReady(f"Could not reach the FGC API: {err}") from err

    station_codes = entry.options.get(CONF_STATIONS, [])
    coordinator = FgcCoordinator(hass, client, stations, station_codes)
    await coordinator.async_config_entry_first_refresh()

    optional_coordinators: dict[str, DataUpdateCoordinator | None] = {
        feature.data_key: (
            feature.factory(hass, client, coordinator)
            if entry.options.get(feature.option_flag, feature.default_enabled)
            else None
        )
        for feature in _OPTIONAL_FEATURES
    }

    # These are all secondary to the core departure-tracking feature, so a
    # hiccup fetching any one of them shouldn't stop the whole integration
    # (including the departure sensors) from loading — each just retries on
    # its own normal schedule instead. Refreshed concurrently since they're
    # independent of each other and of varying speed (e.g. the ski bundle
    # makes four separate API calls).
    await asyncio.gather(
        *(
            _first_refresh_non_blocking(
                feature.data_key.removesuffix("_coordinator").replace("_", " "),
                optional_coordinators[feature.data_key],
                feature.empty_default,
            )
            for feature in _OPTIONAL_FEATURES
            if optional_coordinators[feature.data_key] is not None
        )
    )

    entry.runtime_data = {
        "coordinator": coordinator,
        "client": client,
        "stations": stations,
        **optional_coordinators,
    }

    _remove_stale_entities(hass, entry, coordinator, optional_coordinators)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def _wire_low_quota_repair_issue(
    hass: HomeAssistant, entry: ConfigEntry, client: FgcApiClient
) -> None:
    """Surface the FgcApiClient's low-quota warning as an HA repair issue.

    The client already logs a warning once the daily API quota drops below
    the threshold, but most users never check the core log, so a transient
    rate-limit issue just looks like "sensors stopped updating" with no
    obvious cause. A repair issue shows up front-and-center in Settings ->
    System -> Repairs instead, and clears itself once the quota recovers
    (e.g. after the next daily reset).
    """
    issue_id = f"{entry.entry_id}_low_api_quota"

    def _on_low_quota(remaining: int, limit: int) -> None:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="low_api_quota",
            translation_placeholders={"remaining": str(remaining), "limit": str(limit)},
        )

    def _on_quota_recovered() -> None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)

    client.on_low_quota = _on_low_quota
    client.on_quota_recovered = _on_quota_recovered


async def _first_refresh_non_blocking(
    name: str, coordinator: DataUpdateCoordinator, empty_default
) -> None:
    """Do an optional coordinator's first refresh without letting a failure
    block the rest of setup (including the core departure sensors) — it'll
    just retry on its own schedule instead.

    `DataUpdateCoordinator.async_config_entry_first_refresh` raises
    `ConfigEntryNotReady` on failure, which is right for the primary data
    source but wrong for these secondary features. If it fails before ever
    succeeding, `coordinator.data` is left as `None`; the platform setup
    code that iterates it (sensor.py/camera.py/device_tracker.py) expects
    an empty-but-iterable value instead, hence `empty_default`.
    """
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        _LOGGER.warning(
            "Initial refresh of %s failed; it will keep retrying on its own "
            "schedule instead of blocking the rest of the integration from "
            "loading.",
            name,
        )
        if coordinator.data is None:
            coordinator.data = empty_default


async def _async_register_frontend_resources(hass: HomeAssistant) -> None:
    """Serve custom_components/fgc/www/ at FRONTEND_URL_BASE and register the
    timetable card as a Lovelace resource automatically, once per run.

    This lets the fgc-timetable-card.js Lovelace card be added from any
    dashboard without a HACS "plugin" repo (the integration serves its own
    static file directly) and without the user having to add it by hand
    under Settings -> Dashboards -> Resources.
    """
    if hass.data.get(DOMAIN, {}).get("_frontend_registered"):
        return
    www_dir = str(Path(__file__).parent / "www")
    try:
        try:
            # Modern, non-deprecated API (HA 2024.7+).
            from homeassistant.components.http import StaticPathConfig

            await hass.http.async_register_static_paths(
                [StaticPathConfig(FRONTEND_URL_BASE, www_dir, False)]
            )
        except ImportError:
            hass.http.register_static_path(FRONTEND_URL_BASE, www_dir, False)
        # Cache-bust with the integration's own version: without this, the
        # card is always registered at the exact same URL, so browsers (and
        # the frontend's own module cache) keep serving whatever copy of
        # fgc-timetable-card.js they first loaded, even after this
        # integration is updated and Home Assistant restarted. Bumping
        # manifest.json's version on every release that touches the card
        # (already our convention) now also forces every dashboard to fetch
        # the new file instead of a stale cached one.
        integration = await async_get_integration(hass, DOMAIN)
        card_url = f"{FRONTEND_URL_BASE}/{CARD_JS_FILENAME}?v={integration.version}"
        add_extra_js_url(hass, card_url)
        hass.data.setdefault(DOMAIN, {})["_frontend_registered"] = True
    except Exception:  # noqa: BLE001 - never let a card-serving hiccup break setup
        _LOGGER.warning(
            "Could not register the fgc-timetable-card frontend resource; "
            "the sensors/map will still work, but the Lovelace card won't "
            "be available until this succeeds on a future reload.",
            exc_info=True,
        )


def _remove_stale_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: FgcCoordinator,
    optional_coordinators: dict[str, DataUpdateCoordinator | None],
) -> None:
    """Drop entities no longer relevant to the current configuration.

    Each optional feature's sensors have their own unique_id scheme, keyed
    off whichever of their coordinators is currently non-None (i.e. that
    feature is enabled) — an entity whose id doesn't show up in any of
    these is either for a removed station/destination or a feature that's
    now turned off, either way no longer wanted.

    Ski and ski-parking sensors are additionally keyed off their
    coordinator's *data* (one sensor per resort actually reported), which
    is only trustworthy after a successful fetch — a coordinator whose
    first refresh failed and is sitting on the empty-dict fallback (see
    `_first_refresh_non_blocking`) would otherwise look identical to "this
    feature has no resorts", and wipe out every real sensor from a previous
    successful run over what's just a transient hiccup. So those two are
    skipped from this sweep entirely whenever their last update failed,
    leaving existing entities alone until a real refresh succeeds.

    Device trackers (live train positions) and webcam cameras have their
    own unrelated unique_id scheme and dynamic lifecycle — while enabled
    they go unavailable rather than get removed when a unit/webcam drops
    out of its feed, so each is only swept here as a whole when its
    feature is turned off. Board-image cameras, by contrast, are static
    (one per configured station, like the departure sensors), so they get
    the same "wanted set" treatment as sensors rather than an on/off sweep.
    """
    ski_coordinator: SkiCoordinator | None = optional_coordinators["ski_coordinator"]
    alerts_enabled = optional_coordinators["alerts_coordinator"] is not None
    air_quality_coordinator: AirQualityCoordinator | None = optional_coordinators[
        "air_quality_coordinator"
    ]
    ski_parking_coordinator: SkiParkingCoordinator | None = optional_coordinators[
        "ski_parking_coordinator"
    ]
    carbon_footprint_coordinator: CarbonFootprintCoordinator | None = optional_coordinators[
        "carbon_footprint_coordinator"
    ]
    map_enabled = optional_coordinators["vehicle_coordinator"] is not None
    webcams_enabled = optional_coordinators["webcam_coordinator"] is not None

    registry = er.async_get(hass)
    station_codes = entry.options.get(CONF_STATIONS, [])
    # Departure sensors are kept for as long as their *station* is
    # configured, whatever today's timetable happens to contain: a
    # destination that's only served on weekdays (or during a works
    # diversion) is absent from the weekend schedule, and deleting its
    # sensor then would lose its history and break dashboards/automations
    # that reference it. Only removing the station removes its sensors.
    departure_prefixes = tuple(f"{entry.entry_id}_{code}_" for code in station_codes)
    wanted_sensor_ids: set[str] = set()
    ski_prefix = f"{entry.entry_id}_ski_"
    ski_data_trustworthy = ski_coordinator is not None and ski_coordinator.last_update_success
    if ski_data_trustworthy:
        wanted_sensor_ids |= {
            f"{entry.entry_id}_ski_{slugify(name)}" for name in ski_coordinator.data
        }
    if alerts_enabled:
        wanted_sensor_ids.add(f"{entry.entry_id}_service_alerts")
    if air_quality_coordinator is not None:
        wanted_sensor_ids |= {
            f"{entry.entry_id}_airquality_{code}" for code in station_codes
        }
    ski_parking_prefix = f"{entry.entry_id}_skiparking_"
    ski_parking_data_trustworthy = (
        ski_parking_coordinator is not None and ski_parking_coordinator.last_update_success
    )
    if ski_parking_data_trustworthy:
        wanted_sensor_ids |= {
            f"{entry.entry_id}_skiparking_{slugify(name)}"
            for name in ski_parking_coordinator.data
        }
    if carbon_footprint_coordinator is not None:
        wanted_sensor_ids.add(f"{entry.entry_id}_carbon_footprint")

    board_prefix = f"{entry.entry_id}_board_"
    webcam_prefix = f"{entry.entry_id}_webcam_"
    no_board = set(entry.options.get(CONF_NO_BOARD_CAMERA, []))
    wanted_board_ids = {
        f"{board_prefix}{code}" for code in station_codes if code not in no_board
    }

    for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        unique_id = entity_entry.unique_id or ""
        if entity_entry.domain == "sensor":
            if unique_id.startswith(ski_prefix) and not ski_data_trustworthy:
                continue
            if unique_id.startswith(ski_parking_prefix) and not ski_parking_data_trustworthy:
                continue
            if unique_id.startswith(departure_prefixes):
                continue
            if unique_id not in wanted_sensor_ids:
                registry.async_remove(entity_entry.entity_id)
        elif entity_entry.domain == "binary_sensor" and not alerts_enabled or entity_entry.domain == "device_tracker" and not map_enabled:
            registry.async_remove(entity_entry.entity_id)
        elif entity_entry.domain == "camera":
            if unique_id.startswith(board_prefix):
                if unique_id not in wanted_board_ids:
                    registry.async_remove(entity_entry.entity_id)
            elif unique_id.startswith(webcam_prefix) and not webcams_enabled:
                registry.async_remove(entity_entry.entity_id)


async def _async_update_listener(hass: HomeAssistant, entry: FgcConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: FgcConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        ir.async_delete_issue(hass, DOMAIN, f"{entry.entry_id}_low_api_quota")
    return unload_ok
