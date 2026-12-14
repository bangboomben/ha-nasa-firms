# NASA FIRMS Wildfire Monitor for Home Assistant

[![Support this project on Ko-fi](https://img.shields.io/badge/Ko--fi-support_this_project-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/mrbenedict)

Near-real-time satellite wildfire detection from [NASA FIRMS](https://firms.modaps.eosdis.nasa.gov/)
(VIIRS + MODIS) as native Home Assistant entities: fires on the map card,
aggregate sensors, and everything you need for proximity alerts.

This grew out of a [zero-custom-code setup using `geo_json_events`](https://community.home-assistant.io/t/wildfire-monitoring-with-nasa-firms-live-fire-map-proximity-alerts-zero-custom-components/1016485)
and fixes what that approach structurally can't:

| | `geo_json_events` | this integration |
|---|---|---|
| FIRMS attributes (confidence, FRP, brightness, time, satellite) | dropped | preserved per fire |
| Multiple satellites | duplicate markers | deduplicated into one fire per ~1 km cluster |
| Filtering (min confidence / min FRP) | impossible | config option |
| Known heat sources (factories, flares) | always alarm | ignore zones, plus learned sources |
| Area definition | hand-computed BBOX (`cos(radians(lat))` footgun) | pick location + radius on a map |
| MAP_KEY | visible in the entry title | stored in config data, never displayed |
| Polling | every 5 min | every 15 min, matching NASA's refresh cadence |
| Count / nearest-distance sensors | template DIY | built in, plus max FRP |
| Wind at the fire | not available | fetched at each fire's own coordinates, with the smoke-drift angle per fire |

![Deduplicated FIRMS fire detections, coloured by intensity, on the standard Home Assistant map card](assets/map-live-fires.png)

*Live screenshot (dark theme, standard map card with `cluster: false`): seven
fires inside one monitored area in southern France, 30 July 2026. Each marker is
one logical fire — merged from every satellite that saw it — coloured by its fire
radiative power, yellow for low and orange for moderate. The circle is the
configured radius around the watched location.*

## Installation

**HACS** (recommended): search for **NASA FIRMS Wildfire Monitor** in HACS →
install → restart.

**Manual**: copy `custom_components/nasa_firms` into your `config/custom_components/` and restart.

Requires Home Assistant **2025.6** or newer — that is where the map card gained
the `cluster` option the recommended card below depends on.

## Setup

1. Get a free MAP_KEY at <https://firms.modaps.eosdis.nasa.gov/api/map_key/>
   (limit: 5 000 transactions per 10 minutes — this integration uses a handful
   per 15 minutes; [what happens if the limit runs out](#honest-limitations)).
2. Settings → Devices & Services → Add Integration → **NASA FIRMS Wildfire Monitor**.
3. Enter the key, drag the location pin onto the spot you want to watch, set
   the radius, choose satellites and filters. FIRMS splits the world into a
   dozen regional services, but which one covers your pin follows from the pin
   — there is nothing to pick, and nothing to get wrong.
4. Add a map card. The sensors appear on their own, but the fires are
   `geo_location` entities and Home Assistant does not build a dashboard out of
   them — until a card names the source, they have nowhere to show up:

   ```yaml
   type: map
   geo_location_sources:
     - nasa_firms
   entities:
     - zone.home
   default_zoom: 8
   cluster: false
   theme_mode: auto
   ```

   **`cluster: false` is the one line that is not the default**, and it matters:
   left on, the card merges markers that sit close together into a single disc
   with a count — so several fires become one blue bubble and their colours go
   with them, exactly when there is something to see.
   [What that costs and what the alternative looks like](docs/dashboard.md#the-map).

   A card with nothing on it but your home is the normal state, not a fault:
   it means nothing is burning inside your radius. `sensor.<name>_hotspots`
   says the same thing as a number.

5. To be told when a fire comes close, import the proximity-alert blueprint —
   pick the *Nearest hotspot* sensor, set a distance, choose the notification.
   [What it does and does not catch](docs/templates.md#proximity-alert).

   [![Open your Home Assistant instance and show the blueprint import dialog with a specific blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fbangboomben%2Fha-nasa-firms%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fnasa_firms%2Ffire_within_distance.yaml)

Satellites, detection window (24 h / 7 days — [what FIRMS means by
that](#honest-limitations)), minimum confidence, minimum fire
radiative power, [ignore zones](#ignore-zones) and
[learned heat sources](#learned-heat-sources) can all be changed later via the
entry's *Configure* dialog.

The satellites on offer are NOAA-20 and NOAA-21 (both VIIRS) and Aqua (MODIS).
Two others have stopped, and neither needs anything from you:

- **Suomi NPP** was a third VIIRS source until its
  [fire data ended on 2026-11-02](https://www.earthdata.nasa.gov/data/alerts-outages/reminder-new-suomi-npp-observations-cease-november-2-2026).
  An entry that still had it selected drops it by itself, and one that watched
  nothing else switches to NOAA-20 and NOAA-21 — the same instrument on the two
  satellites that still deliver.
- **Terra** shared the MODIS source with Aqua until its
  [observations ended on 2026-12-01](https://www.earthdata.nasa.gov/data/alerts-outages/new-terra-observations-cease-december-1-2026).
  An entry with MODIS selected keeps it and gets Aqua's detections. Terra was
  the only one of these that passed in the morning; Aqua flies in the same
  afternoon orbit as the two NOAA satellites.

**The radius tops out at 500 km.** FIRMS returns at most 1000 detections per
satellite per request, and a large enough area hits that ceiling — at which
point every count is too low with nothing about it looking wrong. If it is ever
reached anyway, a notice appears under Settings → System → **Repairs** saying so,
and the hotspot sensor carries the same fact as its `truncated` attribute.

## Following a person or device

An entry normally watches the fixed point from its setup. It can instead follow
a `person` or a `device_tracker` with a GPS position, so the fires, distances
and directions are about where that person is: *Configure* → **Follow a person
or device**, pick the entity, save. Empty the field again to go back to the
fixed point.

- **The circle moves on the regular 15-minute refresh, not in between.** NASA
  publishes new data every 15 minutes at best, so asking again because someone
  moved would return the same detections for a shifted box. The cost is that
  distances trail a moving person by up to one refresh — around 30 km on a
  motorway, next to nothing on foot. A following entry makes exactly as many
  requests as a fixed one.
- **What NASA receives.** Every request carries a search box, and for a
  following entry that box is built around the position rounded to about
  10 km. The exact position is used only inside Home Assistant, to measure
  distances. NASA can still tell which area someone is in, and the request
  carries your MAP_KEY — follow people who are fine with that.
- **When the position goes missing** — phone off, tracker gone, or a place no
  FIRMS region covers — the circle stays at the last position it had. The
  hotspot sensor says which it is in its `position_source` attribute:
  `configured` (the fixed point), `entity` (following) or `last_known`. Use it
  in a condition if an automation should only fire on a live position.
- **Learned heat sources need 60 days in one place.** While travelling, a
  factory next to the road is a fire like any other. Ignore zones work
  everywhere, since they are tied to the map and not to you.
- **The entry keeps its name and its `origin`.** Both still show the fixed
  point from the setup. That is deliberate: `origin` is what dashboard filters
  match on, and it must not change as someone moves.
- **One entry follows one entity.** For a second person, add a second entry —
  with its pin somewhere else, because two entries cannot share the same fixed
  point.

Zones are not offered: a zone does not move, and a fixed point is what the map
pin already sets.

## Ignore zones

FIRMS reports heat, not wildfires. A steel works, a flare stack or a smouldering
landfill is detected every single day, and nothing in the data distinguishes it
from a real fire — same pixel, same brightness, often the same confidence. The
person who lives there is the only one who knows.

So mark it: *Configure* → **Ignore zones** → **Add a zone**, drag the pin onto
the source, size the circle, save. Detections inside a zone are dropped before
anything else touches them, and the count shows up as `ignored_detections` on
the hotspot sensor so you can see a zone doing its job.

**A zone is a blind spot, and it does not know what it is hiding.** A real fire
starting next to your factory is invisible while it burns inside that circle.
Keep zones tight — they are capped at 20 km for exactly this reason.

## Learned heat sources

Marking every factory by hand only works for the ones you know about. Since
v0.7.0 the integration can also learn them, under *Configure* → **Satellites and
filters** → **Hide learned persistent heat sources**. It is **off by default**.

It watches which 1 km spots keep radiating and hides their routine detections.
Two conditions, and both matter:

- **A spot must appear across 60 calendar days** before it counts as a source.
  Not "many days running" — *spread over two months*. That distinction is the
  whole feature: a fire front burning for a week, or a peat fire reflaring over
  a month, never reaches it. A cement works does.
- **A detection much brighter than that spot's own normal is always shown.**
  The threshold is relative to the spot's own history, not a fixed number of
  megawatts, so it works the same next to a steel works and next to a gas
  flare. Near Bordeaux a weak source ran at 5–16 MW for three months and a real
  fire broke out in the very same 1 km cell at 292 MW — that fire shows.

The count appears as `auto_ignored_detections` on the hotspot sensor, and a
diagnostics download lists every learned source with its span and its baseline,
so nothing is hidden without a way to see it.

**It does nothing for the first 60 days.** The history starts building the
moment the integration is installed — whether or not the switch is on — but
until a spot has two months behind it, there is nothing to act on. Turning this
on the day you install it and expecting a change is the one way to be
disappointed by it.

The thresholds are not guesses: they were calibrated against 39,397 real
detections across seven regions — southern France, the UK moors, the Permian
Basin, Andalusia, Greece, Bordeaux and Etna — with known industrial sites as
ground truth. Not one detection at or above 50 MW was suppressed anywhere in
that sample. Three simpler rules were tried first and all three failed on that
data; the reasons are recorded in `api.py` so they are not tried again.

A source that shuts down fades out by itself: it stops refreshing its days, its
span eventually falls back under the threshold, and it is a normal detection
again.

## Field fires

In farming country most of what the satellites report between autumn and
spring is not a wildfire. It is a farmer burning stubble or prunings: real
fire, lit on purpose, out by evening. Two things help with that.

**Every fire says whether it lies on cropland.** The attribute `on_cropland`
is `true` or `false` on each fire, looked up in a land-cover grid that ships
with the integration. Nothing is fetched. It is a fact about the ground, not a
verdict on the fire: a wildfire can start in a field.

**One switch hides the typical field fire.** *Configure* → **Satellites and
filters** → **Hide field fires**. It is **off by default**, and there is
nothing to tune. A fire is hidden only while all of this is true:

- it lies on cropland,
- every detection of it was made during the day,
- no satellite pass saw more than three detections of it, counting the
  detections right next to it as well, so a line of fire is never hidden
  piece by piece,
- every detection was weaker than 15 MW,
- it is more than 10 km away from the point you are watching.

The moment one of them stops being true, the fire is back: it grew, it got
stronger, or it was still burning at night. It returns as the same entity it
would have been. Anything within 10 km is always shown, whatever it looks
like. If the entry follows a person or device, the 10 km are measured from
where they are now. How many fires are hidden right now is on the hotspot sensor as
`hidden_field_fires`.

What you give up, so you can decide:

- **A fire that starts in a field shows up one satellite pass later** than it
  otherwise would, which can mean half a day. That is the price of the switch,
  and the reason for the 10 km rule.
- **"Cropland" means annual crops**: cereals, maize, rice, vegetables. Olive
  groves, orchards and vineyards count as trees or shrubs in the source data,
  so prunings burnt there are *not* hidden.
- **It was checked in southern Europe only**, in four regions, on data from
  2023 to 2026. Elsewhere it is untested.

  | Region | Detections the rule marks | Mapped burn scars marked at first sighting |
  |---|---|---|
  | Lowland northern Greece (where the thresholds were set) | 66 % | 1 of 87 (50 ha) |
  | Rest of Greece | 41 % | 4 of 439 (largest 137 ha) |
  | Southern France | 9 % | 0 of 368 |
  | Portugal | 5 % | 0 of 1,380 |

  Against Portugal's national fire register the rule marked 4 of 1,480
  wildfires at their first sighting, the largest of them 18 ha, and none of
  the 164 that reached 100 ha.
- **Some marked places do grow.** In Greece 0.4 % of them turned into
  something large within three days. Whether those were big stubble burns or
  wildfires is not known.
- **How much it removes depends on the land**, as the table shows: a lot on an
  arable plain, very little in hill and forest country.
- **The check and the integration are not the same code.** The figures come
  from NASA's archive, grouped one satellite pass at a time. The integration
  groups detections its own way, and that grouping was not replayed against
  the archive. Where the two differ, the integration was built to hide less.

The grid is ESA WorldCover 2021 reduced to "at least half cropland, yes or no"
in cells of about 2 km. It adds 0.8 MB to the download.

## Entities

Per config entry:

| Entity | Meaning |
|---|---|
| `sensor.<name>_hotspots` | Number of deduplicated fires in the radius (attributes: raw detections, per-satellite counts, fetch errors, `truncated`, `ignored_detections`, `auto_ignored_detections`, `hidden_field_fires`, `position_source`) |
| `sensor.<name>_nearest_hotspot` | Distance to the closest fire (`unknown` when there is none). Attributes: `nearest_entity_id`, `bearing`, `direction`, `wind_bearing`, `wind_direction`, `wind_speed`, `smoke_offset` — `wind_speed` is the raw value in **m/s**, for calculating with |
| `sensor.<name>_wind_at_nearest_hotspot` | The same wind speed as an entity, so it carries its unit and follows your unit system (km/h on a metric instance, mph on a US one). Put this one on a dashboard |
| `sensor.<name>_max_fire_radiative_power` | Strongest fire in MW, with `strongest_entity_id` pointing at the fire it comes from |
| `sensor.<name>_next_satellite_observation` | When one of your satellites next passes over, with the satellite, the window, how close it comes and the sub-satellite point as attributes — plus `previous_observation` and `previous_satellite` for the pass just gone ([see below](#satellite-observation-times)) |
| `geo_location.*` (source `nasa_firms`) | One entity per fire, with `bearing`, `direction`, `frp_mw`, `intensity`, `confidence`, `satellites`, `detections`, `brightness_k`, `acquired`, `origin`, `place_name`, `place_distance_km` ([see below](#place-names)), `on_cropland` ([see above](#field-fires)) — plus `wind_bearing`, `wind_direction`, `wind_speed` and `smoke_offset` on the nearest fires ([see below](#wind-and-smoke-drift)) |

**The distance is not always in kilometres, and the fires always are.** The
nearest-hotspot sensor is a distance sensor, so Home Assistant shows it in your
instance's unit system — kilometres on a metric instance, **miles on a US one** —
and Settings → Entities lets you override that per entity. The fire entities
cannot follow: `geo_location` has no unit conversion, so their state is in
kilometres on every instance. Anything that prints the sensor's number should
take the unit from the entity rather than assume one — and ask for the
*displayed* value, because after a unit conversion the raw state is the full
float (`35.41474612803779 mi`):

```jinja
{% set s = 'sensor.firms_43_60_3_90_nearest_hotspot' %}
{{ states(s, rounded=True) }} {{ state_attr(s, 'unit_of_measurement') }}
```

**The sensor ids follow your Home Assistant language.** Home Assistant builds an
entity id from the entity's *translated* name, so the ids above are what an
English instance gets; a German one ends up with `sensor.<name>_nachster_hotspot`.
Every example in this repository uses the English form — check
Developer tools → States before copying one. The fire entities are unaffected:
their names are not translated, so they are
`geo_location.wildfire_hotspot_<lat>_<lon>` everywhere.

**A fire keeps its entity while it drifts.** Its id comes from the centroid of
the merged detections, which moves a little every refresh as satellites add and
drop pixels. Each cycle is matched against the previous one so an existing fire
hands its id down and stays the same entity, history included. Fires close
together keep their own ids — candidates are paired nearest-first and no id is
ever handed out twice. The matching starts over whenever the entry reloads
(a Home Assistant restart, or saving the options), but a fire that has not
drifted in the meantime gets the same id back from its coordinates anyway.

## Satellite observation times

The **Next satellite observation** sensor answers one narrow question: **when was
the last look, and when is the next one due?** Its state is the next time one of
the satellites configured on that entry passes over you. Its attributes carry
which satellite, the window, how close it comes to your location and the
sub-satellite point — and, for the pass just gone, `previous_observation` and
`previous_satellite`.

**A look is not a delivery.** The timestamp says when a satellite passed over,
not when its data reaches you — FIRMS NRT arrives up to ~3 h after the
observation (see [Honest limitations](#honest-limitations)). The hours right
after a pass are therefore the *least* informative moment on a dashboard:
"no fires, last look eight minutes ago" is not yet a statement about that look
at all, because nothing from it has arrived. The [card](docs/dashboard.md#the-map-plus-everything-the-integration-knows)
and the [automation](docs/templates.md#when-did-a-satellite-last-look) below
build that wait in rather than hide it.

**Not every pass is a good look.** `closest_ground_track_km` says how far your
location sat from the satellite's ground track. VIIRS scans about 1520 km to
either side, and a point near that edge is seen at a much coarser pixel and a
far flatter angle than one passed overhead. A grazing pass counts as an
opportunity here; it is not the same observation.

**And a pass with no detection is not an all-clear.** Cloud, scan geometry, fire
size and processing latency all decide what FIRMS reports. The integration
publishes orbital facts and interprets nothing.

Orbital elements come from [CelesTrak](https://celestrak.org/), cached for at
least two hours and shared by every entry; the prediction stays inside a
24-hour window either side of now. The source is supplementary — if CelesTrak
is unreachable, fire data updates exactly as before.

**A short CelesTrak outage does not show.** The last elements stay in use until
they are three days old. Measured against real element sets, that costs a few
seconds for NOAA-20 and NOAA-21, which are held in a fixed orbit, and up to two
and a half minutes for a satellite that has just changed its own, as Terra did
in December 2026. Only without usable elements — after a restart in the middle
of an outage, or once it has lasted for days — does the sensor go to `unknown`.

A failed request is never retried on the update cycle, because their usage
policy asks clients to stop rather than hammer. How long it waits before a fresh
attempt depends on what went wrong: about an hour when their service was merely
busy or did not answer at all, a full day when the request was refused outright,
and whatever a `Retry-After` header asks for in between. If CelesTrak refuses
and there is nothing left to predict from, Repairs says so — one notice for the
whole integration, since the elements are shared by every entry.

## Place names

Every fire carries the nearest town: `place_name` and `place_distance_km`
(from the fire to that town — not to you). So a notification can say
"fire 8 km from Yulara" instead of reading out coordinates.

**Both sit on the fire, not on the sensors.** Each fire is its own
`geo_location` entity, and that is where the two attributes are — the sensors
deliberately do not repeat them, because with several fires in range there is
no single correct value to put on one. This catches people out, since the
sensors are what you meet first in the entity list. The nearest-hotspot sensor
points at the right entity: read its `nearest_entity_id`, then read the place
from there. [The recipes](docs/templates.md#name-the-place-a-fire-is-near) make
that hop, and the
[proximity blueprint](blueprints/automation/nasa_firms/fire_within_distance.yaml)
prints the name for you without any templating at all.

**No geocoding service is involved.** The integration ships GeoNames'
`cities1000` extract — 170,607 populated places in 246 countries, about 2 MB —
and resolves each fire against it locally. There is no API key, no rate limit
and no account, and it keeps working when a fire has taken your internet
connection down, which is the moment this matters most.

The trade-off is granularity: you get the nearest **listed town**, never a
street address. Where people live, that town is usually a few kilometres away;
in the Australian outback or the boreal north it can honestly be a hundred, and
the attribute says so rather than hiding it.

`place_distance_km` is always kilometres, even on a miles instance: Home
Assistant converts sensor *states* to your unit system but never attributes, so
the unit is in the name instead of silently changing meaning. Miles are one
multiplication away — [the recipe](docs/templates.md#name-the-place-a-fire-is-near)
has both.

## Wind and smoke drift

The wind is fetched **at each fire's own coordinates** — not at your house,
which can sit in different weather entirely. The **three nearest fires** get a
reading each cycle (configurable up to five in the *Configure* dialog), and
each of them carries four attributes: `wind_bearing`, `wind_direction`,
`wind_speed`, and **`smoke_offset`** — the angle between where the wind pushes
the smoke and the line from that fire to you. `0°` means the smoke is being
pushed straight at you, `180°` straight away. With it, an automation can say
"fire within 20 km **and** drifting my way" instead of alerting on distance
alone — [the recipe](docs/templates.md#wind-at-the-fire).

Fires beyond that count simply lack the attributes. For any single one of
them, the `nasa_firms.get_wind` action returns the same values on demand:

```yaml
action: nasa_firms.get_wind
data:
  entity_id: geo_location.wildfire_hotspot_43_61_3_93
response_variable: wind
```

The count is a budget, not a tuning knob: every reading is one request to MET
Norway per refresh, and all installations of this integration share one
identity with their service. Five per cycle is where a thousand installations
still sit comfortably inside met.no's stated limits.

**This is geometry, not danger.** `smoke_offset` says where the air at the
fire is moving right now — not where the smoke ends up, and not whether you
are safe. Wind turns, slope and fuel matter as much, and a fire drifting away
is not a fire that is safe.
[The caveats in full](docs/templates.md#upwind-or-downwind-work-it-out-yourself).

## Recipes

The examples live next to the code rather than on this page, so they stay in
step with the version you installed:

- **[Dashboard](docs/dashboard.md)** — the map card, what the marker colours
  mean, showing two locations apart, and a complete card that explains every
  number it prints.
- **[Templates and automations](docs/templates.md)** — reading the nearest
  fire's attributes, the wind and smoke drift at any fire, a proximity alert,
  a watchdog for the data feed, and how to tell when your data is incomplete.

## Honest limitations

- **Not a real-time alarm.** Each VIIRS satellite passes about twice a day,
  and a second satellite does not halve the wait: the looks of NOAA-20 and
  NOAA-21 fall into the same two bunches a day, each two to three hours wide,
  with roughly 9 to 12 hours between them (measured at 43.6° N over four days
  in December 2026). The
  [Next satellite observation](#satellite-observation-times) sensor shows the
  real times for your location. On top comes up to ~3 h processing
  latency. This reliably answers *"where is it burning and how far from me"* —
  a freshly ignited fire can be invisible for hours. Pair it with your
  country's official warning channel (in Europe: the `meteoalarm` integration).
  **GDACS will not fill that gap** — the obvious neighbour covers drought,
  earthquake, flood, tropical cyclone, tsunami and volcano, and has no fire
  category at all. Someone in the community thread had been relying on it for
  exactly this. Regional feeds such as `nsw_rural_fire_service_feed` and
  `qld_bushfire_feed` do cover fire, but only their own corner of the world.
- **A used-up MAP_KEY limit and a wrong MAP_KEY look the same.** FIRMS
  allows a key 5 000 transactions in any ten minutes and answers `HTTP 403
  Exceeding allowed transaction limit.` once they are gone — and gives the very
  same answer, word for word, for a key it has never heard of (checked against
  the live service on 2026-12-14). One answer cannot tell the two apart, so the
  integration goes by how long it lasts. A refused cycle leaves the entities
  `unavailable` and the next cycle simply asks again. Only when FIRMS has
  refused the key for a full hour does Home Assistant ask you for a new one,
  and the polling goes on while it asks; if the stored key starts working
  again, the request withdraws itself. A longer stretch in which FIRMS cannot
  be reached at all does not count towards that hour; it starts over. The
  integration on its own stays far below the limit. What uses a key up is
  something else sharing it — bulk downloads from the FIRMS archive in
  particular — so give those a key of their own.
- **The "24 h" window is yesterday and today in UTC, not the last 24 hours.**
  FIRMS fills its `24hrs` layer by calendar day, so right after midnight UTC
  it holds roughly a day of detections and just before the next midnight
  close to two. A fire can therefore stay on the map for up to ~48 hours
  after the satellite saw it, long after it was put out — verified against
  the live service on 2026-10-25, when a detection from 01:07 UTC the
  previous day was still being served at 17:07 UTC. NASA's documentation
  does not define the window either way. Every fire carries its
  acquisition time in the `acquired` attribute; read that, not the clock.
  The "7 days" window is cut the same way: today plus the seven calendar
  days before it, so up to eight days of detections.
- FIRMS detects **thermal anomalies**, not wildfires. Factories, flares and
  landfills show up too. The confidence and FRP filters thin them out,
  [ignore zones](#ignore-zones) remove the ones you know about by name, and
  [learned sources](#learned-heat-sources) find the rest after two months.
- **Sun glint is already handled by NASA, if you let it.** Reflections off
  solar farms, glasshouses and metal roofs are a daytime-only artefact, and
  NASA marks those pixels `low` confidence — in Europe nothing at night is ever
  marked `low`. Setting minimum confidence to *Nominal or higher* is therefore
  the reflection filter; the default of *Any* keeps them.
- A hotspot is the center of a 375 m satellite pixel; expect a few hundred
  meters of positional tolerance.
- **A place name is the nearest listed town, not an address.** The bundled
  dataset holds populated places from about a thousand inhabitants upwards, so
  in empty country the nearest one is genuinely far — `place_distance_km` tells
  you how far, and a large number there means "remote", not "wrong".
- **The wind is a forecast, not a verdict.** It is looked up for the fire's grid
  cell, it turns, and terrain beats it. The integration reports observations and
  never scores your risk — `smoke_offset` is an angle, not a threat level —
  [the caveats are spelled out in full](docs/templates.md#upwind-or-downwind-work-it-out-yourself).

## Roadmap

- Protocol layer (`api.py`, intentionally free of HA imports) extracted to a
  PyPI package, then a Home Assistant Core submission alongside the existing
  geo-feed family (`nsw_rural_fire_service_feed`, `qld_bushfire_feed`, …)

## Questions, ideas and bugs

- **A question or an idea → the
  [community thread](https://community.home-assistant.io/t/wildfire-monitoring-with-nasa-firms-live-fire-map-proximity-alerts-zero-custom-components/1016485).**
  Nearly everything this integration does was decided there — the ignore zones,
  the wind at the fire and the intensity colours each started as somebody
  describing a problem. Other people read along and answer, which an issue
  cannot do, and no GitHub account is needed.
- **Something is broken →
  [open an issue](https://github.com/bangboomben/ha-nasa-firms/issues/new/choose).**
  The bug form asks for the diagnostics download, which is usually the whole
  difference between "it doesn't work" and a fix.
- **A feature request works on GitHub too** — there is a form for it and nobody
  gets sent away. A request is just a conversation before it is a task, so the
  thread tends to get there faster.

Whatever comes out of it lands in the release notes and in the candidate list
for the next version (`docs/`), including what was turned down and why.

## Support

This integration is free and always will be. If it earns a place on your
dashboard, you can [buy me a coffee](https://ko-fi.com/mrbenedict) ☕ — much
appreciated, never required.

**If you want to help those affected by wildfires:** the best place for your
money is not my coffee fund — it's the people fighting and recovering from
these fires. Consider the [IFRC](https://www.ifrc.org/) or your country's
Red Cross / civil protection. This project stays free either way.

## Credits & disclaimer

This integration was developed with the supporting help of AI tooling
(Claude Code). All changes are reviewed, tested against a live Home Assistant
instance, and maintained by a human.

Fire data courtesy of NASA FIRMS. This project is not affiliated with or
endorsed by NASA. We acknowledge the use of data and imagery from NASA's Fire
Information for Resource Management System (FIRMS), part of NASA's Earth
Science Data and Information System (ESDIS).

Wind data from [MET Norway](https://api.met.no/) (Norwegian Meteorological
Institute), used under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)
and reduced to three values. This project is not affiliated with or endorsed by
MET Norway.

Place names from [GeoNames](https://www.geonames.org/), used under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The bundled dataset
is their `cities1000` export trimmed to name, coordinates and country code; it
is shipped with the integration and never queried over the network. This
project is not affiliated with or endorsed by GeoNames.

Land cover © ESA WorldCover project 2021 / contains modified Copernicus
Sentinel data (2021) processed by the ESA WorldCover consortium, used under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The bundled grid is
derived from its cropland class and reduced to one yes-or-no value per cell of
about 2 km; it is shipped with the integration and never queried over the
network. This project is not affiliated with or endorsed by ESA.

License: [MIT](LICENSE)
