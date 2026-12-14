"""The NASA FIRMS Wildfire Monitor integration."""
from __future__ import annotations

import logging

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_validation import config_entry_only_config_schema
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_loaded_integration

from .api import (
    SATELLITES,
    CelesTrakClient,
    CroplandGrid,
    FirmsClient,
    KeyRefusals,
    MetNoClient,
    PlaceIndex,
    supported_satellites,
)
from .const import (
    CONF_MAP_KEY,
    CONF_REGION,
    CONF_SATELLITES,
    DATA_CROPLAND,
    DATA_PLACES,
    DEFAULT_SATELLITES,
    DOMAIN,
    SOURCES_STORAGE_KEY,
    SOURCES_STORAGE_VERSION,
    USER_AGENT,
)
from .coordinator import FirmsCoordinator, NasaFirmsConfigEntry
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.GEO_LOCATION, Platform.SENSOR]

CONFIG_SCHEMA = config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the domain's actions.

    Done here rather than in async_setup_entry so the action exists exactly
    once, whatever the number of entries — it resolves the entry from the
    fire entity it is called with.
    """
    async_setup_services(hass)
    return True


@callback
def _async_repair_region(hass: HomeAssistant, entry: NasaFirmsConfigEntry) -> None:
    """Rewrite the one stored region name that never worked.

    `Russia_and_Asia` was offered in the setup dropdown from the first release
    but is not a FIRMS region — the service is called `Russia_Asia`, and the
    wrong name is an HTTP 400 on every single fetch. Anyone who picked it
    cannot repair it themselves any more either, because the dropdown is gone
    and the region follows from the coordinates now.

    Only this one value is touched. A region that is merely an odd choice for
    a location still works, and rewriting those would undo a deliberate pick
    in one of the overlaps.
    """
    if entry.data.get(CONF_REGION) != "Russia_and_Asia":
        return
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_REGION: "Russia_Asia"}
    )


@callback
def _async_retire_satellites(hass: HomeAssistant, entry: NasaFirmsConfigEntry) -> None:
    """Take satellites that no longer deliver out of a stored selection.

    Suomi NPP ended on 2026-11-02 and is gone from the selector, but it was a
    default, so nearly every existing entry still has it stored. Left there it
    is more than a wasted request per cycle: the options form would prefill a
    value it no longer offers, and Home Assistant refuses to save a form that
    still holds one ("Schema validation failed at 'satellites'").

    An entry watching Suomi NPP alone moves to the defaults. Those are the two
    satellites carrying the same instrument, which is the switch NASA itself
    recommends — and the alternative is an entry that sees nothing.

    Data and options are cleaned separately, because options override data as
    a whole: either can be the one in effect.
    """
    changes: dict[str, dict] = {}
    for name, stored in (("data", entry.data), ("options", entry.options)):
        selected = stored.get(CONF_SATELLITES)
        if selected is None or all(sat in SATELLITES for sat in selected):
            continue
        kept = supported_satellites(selected, DEFAULT_SATELLITES)
        changes[name] = {**stored, CONF_SATELLITES: kept}
        # A warning only where the entry now watches something the user never
        # picked. Losing a satellite that delivered nothing changes nothing.
        replaced = not any(sat in SATELLITES for sat in selected)
        _LOGGER.log(
            logging.WARNING if replaced else logging.INFO,
            "%s: FIRMS no longer delivers data for %s, so it was taken out of "
            "this entry's satellites. It %s %s",
            entry.title,
            ", ".join(sat for sat in selected if sat not in SATELLITES),
            "had no other satellite and now watches" if replaced else "keeps",
            ", ".join(kept),
        )
    if changes:
        hass.config_entries.async_update_entry(entry, **changes)


@callback
def _async_orbit_client(hass: HomeAssistant, session) -> CelesTrakClient:
    """One CelesTrak client/cache shared by all FIRMS config entries."""
    return hass.data.setdefault(DOMAIN, {}).setdefault(
        "orbit_client", CelesTrakClient(session)
    )


@callback
def _async_key_refusals(hass: HomeAssistant) -> KeyRefusals:
    """How long FIRMS has been refusing each entry's key, kept across setups.

    Here and not on the coordinator: an entry that cannot be set up gets a new
    coordinator on every retry, and each one would see its first refusal.
    """
    return hass.data.setdefault(DOMAIN, {}).setdefault("key_refusals", KeyRefusals())


@callback
def _async_place_index(hass: HomeAssistant) -> PlaceIndex:
    """The place-name index, created once and shared by every entry.

    The table is the largest thing this integration holds in memory, and it is
    the same table whatever an entry is watching — one per Home Assistant, not
    one per entry. Nothing is read from disk here; the index loads itself on
    first use, inside an executor.
    """
    return hass.data.setdefault(DOMAIN, {}).setdefault(DATA_PLACES, PlaceIndex())


@callback
def _async_cropland_grid(hass: HomeAssistant) -> CroplandGrid:
    """The cropland grid, created once and shared by every entry.

    Like the place index: nothing is read here, the grid loads itself on first
    use, inside an executor.
    """
    return hass.data.setdefault(DOMAIN, {}).setdefault(DATA_CROPLAND, CroplandGrid())


async def async_setup_entry(hass: HomeAssistant, entry: NasaFirmsConfigEntry) -> bool:
    """Set up NASA FIRMS from a config entry."""
    _async_repair_region(hass, entry)
    _async_retire_satellites(hass, entry)
    session = async_get_clientsession(hass)
    # The region from setup is where the client starts. An entry that follows
    # someone re-derives it every cycle; see FirmsCoordinator._async_follow.
    client = FirmsClient(session, entry.data[CONF_MAP_KEY], entry.data[CONF_REGION])
    weather = MetNoClient(
        session,
        USER_AGENT.format(version=async_get_loaded_integration(hass, DOMAIN).version),
    )
    coordinator = FirmsCoordinator(
        hass,
        entry,
        client,
        weather,
        _async_place_index(hass),
        _async_orbit_client(hass, session),
        _async_key_refusals(hass),
        _async_cropland_grid(hass),
    )
    # Before the first refresh, not after: that refresh already filters, and
    # without the learned history it would republish every known factory for
    # one cycle. A burst of fires that are not fires, right after a restart,
    # is precisely the thing someone opens an issue about.
    await coordinator.async_load_sources()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    if coordinator.follow_entity:
        # Not what moves the search centre -- that happens on the regular
        # cycle. This only catches the first position after a start that ran
        # ahead of the followed entity; see the method it calls.
        entry.async_on_unload(
            async_track_state_change_event(
                hass,
                [coordinator.follow_entity],
                coordinator.async_followed_entity_changed,
            )
        )
        # It may have turned up while the platforms were loading.
        coordinator.async_followed_entity_changed()
    return True


async def _async_options_updated(
    hass: HomeAssistant, entry: NasaFirmsConfigEntry
) -> None:
    """Reload on options change so the coordinator picks up new filters."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: NasaFirmsConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: NasaFirmsConfigEntry) -> None:
    """Delete the learned source history along with the entry.

    The store is keyed per entry and nothing else references it, so removing
    the entry without this would leave a file in .storage that no code ever
    opens again — and it holds the coordinates of everything the entry has
    ever seen burn.
    """
    await Store(
        hass, SOURCES_STORAGE_VERSION, f"{SOURCES_STORAGE_KEY}.{entry.entry_id}"
    ).async_remove()
