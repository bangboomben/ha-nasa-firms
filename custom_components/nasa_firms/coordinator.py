"""Update coordinator: fetch all satellites, filter, deduplicate."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import (
    ATTR_LATITUDE,
    ATTR_LONGITUDE,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_RADIUS,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    CONFIDENCE_RANK,
    WINDOW_24H,
    CelesTrakClient,
    CroplandDataError,
    CroplandGrid,
    FirmsClient,
    FirmsCluster,
    FirmsRefusedError,
    KeyRefusals,
    MetNoClient,
    ObservationSchedule,
    OrbitError,
    OrbitHTTPError,
    PersistentSources,
    PlaceDataError,
    PlaceIndex,
    PlaceMatch,
    SatelliteObservation,
    SearchCentre,
    WeatherError,
    WindObservation,
    cluster_hotspots,
    haversine_km,
    in_ignored_zone,
    split_field_fires,
    supported_satellites,
)
from .const import (
    CLUSTER_RADIUS_KM,
    CONF_AUTO_IGNORE,
    CONF_HIDE_FIELD_FIRES,
    CONF_FOLLOW_ENTITY,
    CONF_IGNORE_ZONES,
    CONF_MIN_CONFIDENCE,
    CONF_MIN_FRP,
    CONF_REGION,
    CONF_SATELLITES,
    CONF_WIND_FIRES,
    CONF_WINDOW,
    DEFAULT_AUTO_IGNORE,
    DEFAULT_HIDE_FIELD_FIRES,
    DEFAULT_MIN_CONFIDENCE,
    DEFAULT_MIN_FRP,
    DEFAULT_RADIUS_M,
    DEFAULT_SATELLITES,
    DEFAULT_WIND_FIRES,
    DOMAIN,
    FETCH_COUNT,
    MAX_WIND_FIRES,
    ORBIT_ISSUE_ID,
    SOURCES_STORAGE_KEY,
    SOURCES_STORAGE_VERSION,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

type NasaFirmsConfigEntry = ConfigEntry[FirmsCoordinator]


@dataclass
class FirmsData:
    """Result of one update cycle."""

    clusters: list[FirmsCluster] = field(default_factory=list)
    clusters_by_id: dict[str, FirmsCluster] = field(default_factory=dict)
    raw_detections: int = 0
    per_satellite: dict[str, int] = field(default_factory=dict)
    satellite_errors: dict[str, str] = field(default_factory=dict)
    # At least one satellite came back at the FETCH_COUNT ceiling, so the feed
    # was cut off and fires are missing. A log warning is not enough for this:
    # every number the integration shows is then too low, and nothing about a
    # too-low fire count looks wrong.
    truncated: bool = False
    # Detections dropped by the user's ignore zones. Surfaced so a zone can be
    # seen working — a silent filter on fire data would be worse than none.
    ignored_detections: int = 0
    # Detections dropped because they sat on a learned persistent source and
    # looked like its usual output. Counted separately from the manual zones
    # for the same reason those are counted at all: this one decides on its
    # own, so it has to be even easier to see doing it.
    auto_ignored_detections: int = 0
    # Fires (not detections: the rule looks at a whole fire) hidden as field
    # burns. Zero while the option is off. Counted for the same reason as the
    # two above, and it is the only trace a hidden fire leaves.
    hidden_field_fires: int = 0
    # Whether each fire lies on cropland, keyed by cluster id. Known for every
    # fire whatever the option says; empty means the grid could not be read.
    on_cropland: dict[str, bool] = field(default_factory=dict)
    # Wind at each fire's own coordinates, keyed by cluster id, for the N
    # nearest fires only. A fire ranked beyond that budget is simply absent —
    # not None — and so is any fire whose lookup failed.
    wind: dict[str, WindObservation] = field(default_factory=dict)
    # Nearest populated place per fire, keyed by cluster id. Every fire gets
    # one — the lookup is local and costs nothing per fire after the first —
    # so absence here means the dataset could not be read, nothing else.
    places: dict[str, PlaceMatch] = field(default_factory=dict)
    # Immediately previous/next configured satellite observation opportunity.
    # Supplemental only: prediction failures never invalidate FIRMS fire data.
    observation_schedule: ObservationSchedule = field(default_factory=ObservationSchedule)

    @property
    def nearest_wind(self) -> WindObservation | None:
        """Wind at the closest fire — the shape every consumer grew up with."""
        if not self.clusters:
            return None
        return self.wind.get(self.clusters[0].id)

    @property
    def nearest_km(self) -> float | None:
        """Distance to the closest fire, or None when there is none."""
        return self.clusters[0].distance_km if self.clusters else None

    @property
    def max_frp(self) -> float | None:
        """Strongest fire radiative power across all clusters."""
        frps = [c.frp for c in self.clusters if c.frp is not None]
        return max(frps) if frps else None

    @property
    def next_observation(self) -> SatelliteObservation | None:
        """Next configured satellite observation opportunity."""
        return self.observation_schedule.next

    @property
    def previous_observation(self) -> SatelliteObservation | None:
        """Most recent configured satellite observation opportunity."""
        return self.observation_schedule.previous



class FirmsCoordinator(DataUpdateCoordinator[FirmsData]):
    """Poll FIRMS for all configured satellites and merge the result."""

    config_entry: NasaFirmsConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NasaFirmsConfigEntry,
        client: FirmsClient,
        weather: MetNoClient,
        places: PlaceIndex,
        orbits: CelesTrakClient,
        refusals: KeyRefusals,
        cropland: CroplandGrid,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.weather = weather
        # Shared across entries — see const.DATA_PLACES.
        self.places = places
        # Shared across entries as well - see const.DATA_CROPLAND.
        self.cropland = cropland
        # Never clears, for the reason given at _places_failing below.
        self._cropland_failing = False
        self.orbits = orbits
        # Shared and handed in rather than owned: a setup that fails is
        # retried with a fresh coordinator, and the clock must not restart.
        self.refusals = refusals
        self._orbits_failing = False
        self._orbit_http_status: int | None = None
        self._orbit_issue_reported: bool | None = None
        # Latched so a weather outage is reported once, not every 15 minutes.
        self._weather_failing = False
        # Same latch for the place dataset — but this one never clears. The
        # dataset can only fail by being missing or corrupt, which is a broken
        # install rather than a passing outage, and the index itself gives up
        # permanently after the first failure. Reinstalling and restarting is
        # the fix, and the restart is what resets this.
        self._places_failing = False
        # None rather than False, so the first cycle after a restart always
        # syncs the repair issue — otherwise one raised before the restart
        # would outlive the condition that raised it.
        self._truncation_reported: bool | None = None
        cfg = {**entry.data, **entry.options}
        # Optional person or device_tracker the search centre follows. Read
        # from the options only: it is never part of the initial setup.
        self.follow_entity: str | None = entry.options.get(CONF_FOLLOW_ENTITY) or None
        # Where this entry searches. For a fixed entry that is the configured
        # point for good; for a following one it is re-read from the entity at
        # the top of every cycle, and the configured point is only what it
        # starts from. All the rules are in api.SearchCentre.
        self.centre = SearchCentre(
            cfg[CONF_LATITUDE],
            cfg[CONF_LONGITUDE],
            entry.data[CONF_REGION],
            following=self.follow_entity is not None,
        )
        # Latched, so a phone that is off for a day is one log line, not 96.
        self._follow_failing = False
        self.radius_km: float = cfg.get(CONF_RADIUS, DEFAULT_RADIUS_M) / 1000
        # Filtered here as well as in the stored entry (see __init__.py): this
        # list is what gets fetched and what the pass prediction is built on,
        # so it must hold whatever state the entry is in.
        self.satellites: list[str] = supported_satellites(
            cfg.get(CONF_SATELLITES, DEFAULT_SATELLITES), DEFAULT_SATELLITES
        )
        self.window: str = cfg.get(CONF_WINDOW, WINDOW_24H)
        self.min_confidence: str = cfg.get(CONF_MIN_CONFIDENCE, DEFAULT_MIN_CONFIDENCE)
        self.min_frp: float = cfg.get(CONF_MIN_FRP, DEFAULT_MIN_FRP)
        # int() because the number selector hands back a float, and a float
        # cannot slice a list. Clamped against the cap rather than trusted:
        # the budget promise in the docs must hold even for a hand-edited
        # entry, since every installation shares one met.no User-Agent.
        self.wind_fires: int = min(
            int(cfg.get(CONF_WIND_FIRES, DEFAULT_WIND_FIRES)), MAX_WIND_FIRES
        )
        self.auto_ignore: bool = cfg.get(CONF_AUTO_IGNORE, DEFAULT_AUTO_IGNORE)
        self.hide_field_fires: bool = cfg.get(
            CONF_HIDE_FIELD_FIRES, DEFAULT_HIDE_FIELD_FIRES
        )
        # The per-cell history behind the automatic ignores. Recorded on every
        # cycle whatever `auto_ignore` says, and only *consulted* when it is
        # on: a source needs 60 days to be recognised, so building the history
        # only after the switch is flipped would mean two months of nothing
        # happening. This way the feature works the day it is enabled.
        self._sources = PersistentSources()
        self._sources_store: Store = Store(
            hass, SOURCES_STORAGE_VERSION, f"{SOURCES_STORAGE_KEY}.{entry.entry_id}"
        )
        # Identifies which entry a fire belongs to. Every entry publishes its
        # fires under the same `nasa_firms` geo_location source, so a map card
        # fed by `geo_location_sources` mixes them — and since each fire's state
        # is its distance from *its own* entry's origin, a foreign fire shows a
        # believable but wrong number. Same form as the entry title.
        #
        # Always the configured point, also for an entry that follows someone.
        # It names the entry: a card filter written against it must not break
        # every time a person moves, and a moving value here would put that
        # person's whereabouts on every single fire entity.
        self.origin = f"{cfg[CONF_LATITUDE]:.2f}/{cfg[CONF_LONGITUDE]:.2f}"
        # cluster id -> entity_id, filled in by the geo_location entities once
        # Home Assistant has assigned them. Lets the aggregate sensors point at
        # the actual fire entity instead of guessing its slug.
        self.entity_ids: dict[str, str] = {}
        # Last cycle's clusters, so a fire keeps its id — and with it its
        # entity and its history — while its centroid drifts. Memory only:
        # after a restart the entities are rebuilt anyway, and every fire that
        # has not drifted since gets the same id from its coordinates.
        self._previous_clusters: list[FirmsCluster] = []

    @property
    def latitude(self) -> float:
        """Latitude of the current search centre."""
        return self.centre.latitude

    @property
    def longitude(self) -> float:
        """Longitude of the current search centre."""
        return self.centre.longitude

    @property
    def position_source(self) -> str:
        """Which position the centre is: configured, entity or last_known."""
        return self.centre.source

    @callback
    def _async_follow(self) -> None:
        """Move the search centre to the followed entity, once per cycle.

        Only here, at the top of a regular cycle, and never on the entity's
        own state changes: NASA publishes new data every 15 minutes at best,
        so fetching again because someone moved returns the same detections
        for a shifted box. On a motorway that would be some fifteen requests
        per cycle instead of two, with the wind lookups multiplied behind
        them. The price is that distances trail a moving person by up to one
        cycle.

        Nothing here logs a coordinate or the entity id. A log is pasted into
        bug reports as freely as a diagnostics file is.
        """
        if self.follow_entity is None:
            return
        state = self.hass.states.get(self.follow_entity)
        attributes = state.attributes if state is not None else {}
        applied = self.centre.update(
            attributes.get(ATTR_LATITUDE), attributes.get(ATTR_LONGITUDE)
        )
        # The region travels with the centre. Set unconditionally: when the
        # position was not usable the centre kept its old region, so this is
        # then a no-op.
        self.client.set_region(self.centre.region)
        if applied:
            if self._follow_failing:
                _LOGGER.info("The followed entity reports a position again")
            self._follow_failing = False
        elif not self._follow_failing:
            self._follow_failing = True
            _LOGGER.warning(
                "The followed entity has no usable position (missing, without "
                "coordinates, or outside every FIRMS region); searching around "
                "the %s position until it does",
                "last known"
                if self.centre.source != "configured"
                else "configured",
            )

    @callback
    def async_followed_entity_changed(
        self, event: Event[EventStateChangedData] | None = None
    ) -> None:
        """Refresh once when the followed entity first has a position.

        The only thing its state changes are used for. After a restart the
        first cycle can run before the entity exists, and without this the
        entry would sit on the configured point for a full 15 minutes while
        looking perfectly healthy. Once a position is held this returns at
        the first line, so ordinary movement never reaches the network.

        `accepts()` rather than a bare "has coordinates": a tracker reporting
        from somewhere no FIRMS region covers would otherwise ask for a
        refresh on every single update, each one ending where it started.

        Carries @callback because it is an async_track_* target -- see the
        note on the nudge in geo_location.py.
        """
        if self.follow_entity is None or self.centre.source == "entity":
            return
        state = self.hass.states.get(self.follow_entity)
        if state is None or not self.centre.accepts(
            state.attributes.get(ATTR_LATITUDE), state.attributes.get(ATTR_LONGITUDE)
        ):
            return
        self.hass.async_create_task(self.async_request_refresh())

    async def async_load_sources(self) -> None:
        """Restore the learned source history before the first refresh.

        Called from async_setup_entry rather than lazily: the very first cycle
        after a restart already filters, and without the history it would show
        every factory again for one cycle — a burst of fires that are not
        fires, right after a restart, is exactly the failure people report.
        """
        self._sources = PersistentSources.from_dict(
            await self._sources_store.async_load()
        )

    async def _async_update_data(self) -> FirmsData:
        self._async_follow()
        # Built per cycle rather than once: for a following entry it moves
        # with the centre, and for a fixed one this is the same box every
        # time.
        bbox = self.centre.bbox(self.radius_km)
        results = await asyncio.gather(
            *(
                self.client.fetch(sat, self.window, bbox, FETCH_COUNT)
                for sat in self.satellites
            ),
            return_exceptions=True,
        )
        data = FirmsData()
        hotspots = []
        refused = False
        for sat, result in zip(self.satellites, results):
            if isinstance(result, BaseException):
                # A refusal is one more failure here, not a reason to stop:
                # see _async_key_refused.
                refused = refused or isinstance(result, FirmsRefusedError)
                data.satellite_errors[sat] = str(result)
                _LOGGER.warning("FIRMS fetch failed for %s: %s", sat, result)
                continue
            if len(result) >= FETCH_COUNT:
                data.truncated = True
                _LOGGER.warning(
                    "FIRMS returned the maximum of %s features for %s — "
                    "results may be truncated",
                    FETCH_COUNT,
                    sat,
                )
            data.per_satellite[sat] = len(result)
            hotspots.extend(result)
        if not data.per_satellite and data.satellite_errors:
            if refused:
                self._async_key_refused()
            raise UpdateFailed(f"All FIRMS fetches failed: {data.satellite_errors}")
        # FIRMS served the key at least once this cycle, so the key is fine
        # whatever the other satellites drew.
        self._async_key_accepted()
        self._async_sync_truncation_issue(data.truncated)

        # Client-side filtering: exact radius (the bbox is a superset),
        # ignore zones, minimum confidence, minimum fire radiative power.
        # Read per cycle rather than cached in __init__: an options edit does
        # reload the entry (see __init__.py), but reading them here means this
        # holds regardless of how the zones got there.
        zones = self.config_entry.options.get(CONF_IGNORE_ZONES) or []
        in_radius: list = []
        for h in hotspots:
            dist = haversine_km(self.latitude, self.longitude, h.latitude, h.longitude)
            if dist <= self.radius_km:
                in_radius.append((h, dist))

        # Learn from everything inside the radius, before any filter runs. A
        # baseline computed from an already-filtered sample would sit too high
        # and suppress more than it should, which is the one direction this
        # must not fail in. Outside the radius is skipped: those detections can
        # never be shown, so their history would be dead weight in the store.
        self._sources.record(
            [
                (h.latitude, h.longitude, h.frp, (h.acq_datetime or "")[:10])
                for h, _ in in_radius
            ],
            dt_util.utcnow().date(),
        )
        self._sources_store.async_delay_save(self._sources.as_dict, 60)

        within: list = []
        ignored = 0
        auto_ignored = 0
        for h, dist in in_radius:
            if in_ignored_zone(h.latitude, h.longitude, zones):
                ignored += 1
                continue
            if self.auto_ignore and self._sources.is_suppressed(
                h.latitude, h.longitude, h.frp
            ):
                auto_ignored += 1
                continue
            if (
                self.min_confidence != "any"
                and CONFIDENCE_RANK.get(h.confidence or "nominal", 1)
                < CONFIDENCE_RANK[self.min_confidence]
            ):
                continue
            if self.min_frp and (h.frp or 0.0) < self.min_frp:
                continue
            within.append((h, dist))

        data.raw_detections = len(within)
        data.ignored_detections = ignored
        data.auto_ignored_detections = auto_ignored
        clusters = cluster_hotspots(
            within,
            CLUSTER_RADIUS_KM,
            (self.latitude, self.longitude),
            self._previous_clusters,
        )
        # Only reached when the fetch succeeded — a failed cycle raises above
        # and leaves the previous set intact, so a single outage does not
        # renumber every fire.
        #
        # Everything is remembered, including what the field-fire filter is
        # about to hide: a hidden fire that grows has to come back under the
        # id it had, not as a new entity.
        self._previous_clusters = clusters
        data.on_cropland = await self._async_cropland(clusters)
        data.clusters = clusters
        if self.hide_field_fires:
            data.clusters, hidden = split_field_fires(clusters, data.on_cropland)
            data.hidden_field_fires = len(hidden)
        data.clusters_by_id = {c.id: c for c in data.clusters}
        if data.clusters:
            data.places = await self._async_places(data.clusters)
            data.wind = await self._async_wind(data.clusters)
        data.observation_schedule = await self._async_observation_schedule()
        return data

    async def _async_observation_schedule(self) -> ObservationSchedule:
        """Predict previous/next configured coverage without blocking fire data."""
        try:
            schedule = await self.orbits.schedule(
                self.latitude, self.longitude, self.satellites
            )
        except OrbitHTTPError as err:
            self._orbit_http_status = err.status
            self._async_sync_orbit_issue(err.status)
            if not self._orbits_failing:
                self._orbits_failing = True
                _LOGGER.warning(
                    "Satellite observation times unavailable, continuing without them: %s",
                    err,
                )
            return ObservationSchedule()
        except OrbitError as err:
            self._orbit_http_status = None
            if not self._orbits_failing:
                self._orbits_failing = True
                _LOGGER.warning(
                    "Satellite observation times unavailable, continuing without them: %s",
                    err,
                )
            return ObservationSchedule()
        self._orbit_http_status = None
        self._async_sync_orbit_issue(None)
        if self._orbits_failing:
            _LOGGER.info("Satellite observation-time prediction recovered")
        self._orbits_failing = False
        return schedule

    @property
    def orbits_failing(self) -> bool:
        """Whether VIIRS observation prediction failed this cycle."""
        return self._orbits_failing

    @property
    def weather_failing(self) -> bool:
        """Whether the wind lookup is currently backed off. For diagnostics."""
        return self._weather_failing

    @property
    def places_failing(self) -> bool:
        """Whether the place dataset could not be read. For diagnostics."""
        return self._places_failing

    @property
    def sources(self) -> PersistentSources:
        """The learned persistent-source history. For diagnostics.

        No manual reset is offered, because the history expires on its own: a
        source that stops radiating stops refreshing its days, and once the
        retention window has carried enough of them away its span drops back
        under the threshold and it is simply no longer a known source. A plant
        that shuts down therefore fades out by itself, and in the meantime it
        has nothing left to suppress anyway.
        """
        return self._sources

    @callback
    def _async_key_refused(self) -> None:
        """Keep polling through a refusal, and ask for a key if it lasts.

        Never ConfigEntryAuthFailed. That stops the polling for good, and a
        refusal is the one answer FIRMS gives both for a bad key and for a
        transaction limit that is used up for ten minutes (see
        FirmsRefusedError). On 2026-12-14 that left a healthy entry
        unavailable until someone reloaded it by hand.

        So the cycle simply fails and the next one asks again. Only a refusal
        that has outlasted the grace period opens the prompt for a new key,
        and it opens it next to the polling instead of in place of it.
        Home Assistant ignores the call while a prompt is already open.
        """
        if self.refusals.refused(self.config_entry.entry_id, dt_util.utcnow()):
            self.config_entry.async_start_reauth(self.hass)

    @callback
    def _async_key_accepted(self) -> None:
        """Withdraw the question once the stored key works again."""
        if not self.refusals.accepted(self.config_entry.entry_id):
            return
        for flow in list(
            self.config_entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})
        ):
            self.hass.config_entries.flow.async_abort(flow["flow_id"])

    @callback
    def _async_sync_orbit_issue(self, status: int | None) -> None:
        """Surface CelesTrak HTTP failures once, without retrying them.

        The notice is deliberately not per-entry: the client, its cache and
        its cooldown are shared, so this outage is the same outage for every
        configured location. Every coordinator writes the same issue id, and
        both operations are idempotent -- the second entry to notice raises a
        notice that is already there, and the second to recover deletes one
        that is already gone.
        """
        active = status is not None
        if active == self._orbit_issue_reported:
            return
        self._orbit_issue_reported = active
        if not active:
            ir.async_delete_issue(self.hass, DOMAIN, ORBIT_ISSUE_ID)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ORBIT_ISSUE_ID,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="orbit_http",
            translation_placeholders={"status": str(status)},
        )

    @callback
    def _async_sync_truncation_issue(self, truncated: bool) -> None:
        """Put the truncation flag somewhere a person will actually see it.

        `truncated` means FIRMS cut the response off at its cap, so every
        number this entry produces is too low — the fire count, the distance to
        the nearest one, the strongest FRP. Nothing about a too-low fire count
        looks wrong, and an attribute plus a log line is not where anyone
        looks. The repairs dashboard is.
        """
        if truncated == self._truncation_reported:
            return
        self._truncation_reported = truncated
        issue_id = f"truncated_{self.config_entry.entry_id}"
        if not truncated:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="truncated",
            translation_placeholders={
                "name": self.config_entry.title,
                "cap": str(FETCH_COUNT),
            },
        )

    async def _async_cropland(self, clusters: list[FirmsCluster]) -> dict[str, bool]:
        """Whether each fire lies on cropland, off the event loop.

        Never raises. A missing or corrupt grid costs the `on_cropland`
        attribute and switches the field-fire filter off in effect - with no
        answer nothing is hidden - and leaves the fire data untouched.
        """
        if not clusters:
            return {}
        try:
            return await self.hass.async_add_executor_job(
                self._lookup_cropland, clusters
            )
        except CroplandDataError as err:
            if not self._cropland_failing:
                self._cropland_failing = True
                _LOGGER.warning(
                    "Cropland grid unavailable, continuing without it"
                    " (no field fires are hidden): %s",
                    err,
                )
            return {}

    def _lookup_cropland(self, clusters: list[FirmsCluster]) -> dict[str, bool]:
        """Blocking half of _async_cropland. Runs in an executor thread."""
        self.cropland.load()
        found: dict[str, bool] = {}
        for cluster in clusters:
            answer = self.cropland.is_cropland(cluster.latitude, cluster.longitude)
            if answer is not None:
                found[cluster.id] = answer
        return found

    @property
    def cropland_failing(self) -> bool:
        """Whether the cropland grid could not be read. For diagnostics."""
        return self._cropland_failing

    async def _async_places(
        self, clusters: list[FirmsCluster]
    ) -> dict[str, PlaceMatch]:
        """Nearest populated place for every fire, off the event loop.

        One executor hop for the whole cycle rather than one per fire: the
        first call also parses ~170k rows out of the bundled dataset, and
        every later one is a dict hit for a fire that has not moved.

        Never raises. A missing or corrupt dataset costs the place names and
        leaves the fire data untouched, exactly as a weather outage does.
        """
        try:
            return await self.hass.async_add_executor_job(self._lookup_places, clusters)
        except PlaceDataError as err:
            if not self._places_failing:
                self._places_failing = True
                _LOGGER.warning(
                    "Place names unavailable, continuing without them: %s", err
                )
            return {}

    def _lookup_places(self, clusters: list[FirmsCluster]) -> dict[str, PlaceMatch]:
        """Blocking half of _async_places. Runs in an executor thread.

        Pure: the flag lives on the event loop side, because the index reports
        an unreadable file exactly once and answers None quietly ever after —
        clearing the flag on a later empty cycle would report a broken install
        as healthy.
        """
        found: dict[str, PlaceMatch] = {}
        for cluster in clusters:
            match = self.places.nearest(cluster.latitude, cluster.longitude)
            if match is not None:
                found[cluster.id] = match
        return found

    async def _async_wind(
        self, clusters: list[FirmsCluster]
    ) -> dict[str, WindObservation]:
        """Wind at the N nearest fires — a busy box holds hundreds of them.

        Sequential on purpose: nothing here is latency-critical, and a burst
        of parallel requests is exactly what a rate limit is for. The first
        failure ends the cycle's lookups — on a throttle the client is backed
        off anyway, and a met.no that just failed does not need four more
        tries in the same second. Readings collected before the failure are
        kept.

        Never raises: the fire data is the product, so a weather outage costs
        wind attributes and nothing else.
        """
        winds: dict[str, WindObservation] = {}
        for cluster in clusters[: self.wind_fires]:
            try:
                wind = await self.weather.wind_at(cluster.latitude, cluster.longitude)
            except WeatherError as err:
                if not self._weather_failing:
                    self._weather_failing = True
                    _LOGGER.warning(
                        "Wind lookup failed, continuing without wind attributes: %s",
                        err,
                    )
                else:
                    _LOGGER.debug("Wind lookup still failing: %s", err)
                return winds
            if wind is not None:
                winds[cluster.id] = wind
        self._weather_failing = False
        return winds
