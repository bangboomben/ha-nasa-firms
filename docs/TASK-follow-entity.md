# Design: let an entry follow a person or device

Requested in issue #9. Status: built as designed below and live-tested on
the maintainer's instance on 2026-12-14; see "Live test" at the end for what
that did and did not show.

## Intent

An entry watches a fixed point. Someone who travels wants the fire list, the
distances and the bearings to be about where they are. An entry can therefore
optionally take its search centre from a `person` or `device_tracker` entity.

## Goals

- Optional, off by default. An entry without a followed entity behaves exactly
  as it does today, byte for byte in what it requests.
- A followed entry costs exactly what a fixed one costs: the same number of
  FIRMS, met.no and CelesTrak requests per 15-minute cycle.
- The exact position of a person never leaves Home Assistant and is never
  copied into another entity, a log line or the diagnostics file.
- A fallback is never silent: the entry says which position it is using.

## Non-goals

- No refresh triggered by movement. Distances lag the person by up to one
  cycle (15 minutes, roughly 30 km on a motorway).
- No `zone` support. A zone does not move, and a fixed point is already what
  the map pin sets. One line to add later if a real use turns up.
- No separate entry type, no change to unique id or entry title.
- No change to what fixed entries send to NASA.

## Anti-goals

- A sensor that reads "0 hotspots" because the data is for the wrong place.
- A second place where a person's coordinates are stored or displayed.

## Approaches considered

1. **Follow on the regular cycle (chosen).** Each 15-minute update reads the
   entity's position first and re-centres. No extra requests, one consistent
   picture per cycle, the smallest change to the update path. Home Assistant's
   own `waze_travel_time` resolves entity locations the same way, at poll
   time.
2. **Refetch on movement** (the patch attached to the issue: refresh after
   5 km). Rejected: NASA publishes new data every 15 minutes at best, so an
   early fetch returns the same detections for a shifted box. On a motorway
   it is about 15 FIRMS requests per 15 minutes instead of 2, it multiplies
   the met.no lookups whose cap is budget arithmetic per cycle, and a GPS fix
   that jumps between two towers triggers it too.
3. **Fetch on the cycle, recompute locally on movement.** Live distances at
   no request cost, but it splits the update path into fetch and derive and
   needs a guard so a long move between fetches cannot produce a false empty
   result. Kept as the possible second step if the lag turns out to matter in
   practice. Not before someone reports that it does.

## Behaviour

**Option.** A third item in the options menu, "Follow a person or device",
with one entity picker (`person`, `device_tracker`). Empty means fixed
location. Saving reloads the entry, as every options change does. The step
description states in plain words that the position is sent to NASA as a
search box rounded to about 10 km. On save, an entity that has no `latitude`
/`longitude` right now is rejected with an error (a router-based tracker never
has any).

**Each cycle.** Before fetching, the coordinator reads the followed entity's
`latitude`/`longitude` attributes:

- Usable position inside a FIRMS region: it becomes the centre. The region is
  re-derived with `region_for` and handed to the client, since a moving centre
  can cross into another regional service.
- No coordinates, entity missing, unparseable values, or a point no FIRMS
  region covers: keep the previous centre. Before any position has been seen
  in this run, that is the configured point.

**What NASA sees.** For a followed entry only, the request box is built around
the centre snapped to a 0.1° grid and padded by half a cell on every side, so
the full radius around the exact position is always inside it. (The
longitude half-width has to be taken at the cell's poleward edge, not at the
snapped centre, or the guarantee fails by a sliver at high latitude.) Distance,
bearing and the radius filter use the exact position, locally.

**After a restart.** If the followed entity has no position when the entry
sets up, the first cycle runs on the configured point. A state listener then
requests one refresh as soon as the entity first reports coordinates. That is
the only use of the listener: once a position is held, state changes are
ignored until the next regular cycle. `after_dependencies: ["person"]` in the
manifest so restored person entities exist before the first refresh
(confirmed in the live test).

**Visible state.** One new attribute on the hotspot-count sensor,
`position_source`: `configured` (fixed entry, or following but no position
seen yet), `entity`, or `last_known`. Present on every entry. No coordinates,
no entity id.

**Unchanged on purpose.**

- `origin` stays the configured point. It identifies the entry in card
  filters and must not change as someone moves, and it must not carry a
  person's position onto every fire entity.
- Entry title, unique id, device name.
- Cluster ids, ignore zones and learned heat sources are all keyed on absolute
  coordinates and need no change. Learning needs 60 days in one place, so a
  traveller sees factories as fires; that goes in the docs.

**Diagnostics.** The followed entity id is redacted. `setup.region` reports
the region currently in use. A new `following` block carries `enabled` and
`position_source` only.

**Logging.** Never a coordinate and never the entity id. One warning, latched,
when a followed entity yields no position; one info line when it recovers.

## Where the code goes

- `api.py` (no Home Assistant imports, covered by `tests/smoke_test.py`):
  - `coarse_bbox_around(lat, lon, radius_km, grid_deg=0.1)`
  - `SearchCentre`: holds the configured point, the current centre, the
    region and `position_source`; `update(latitude, longitude)` applies the
    rules above and reports whether a position was adopted; `accepts()` asks
    the same question without changing anything. Takes raw attribute values and
    does its own validation, so a bad value cannot take a cycle down.
  - `FirmsClient.set_region(region)`
- `coordinator.py`: owns a `SearchCentre`, calls it at the top of
  `_async_update_data`, picks the box function by whether it is following.
  `latitude`/`longitude` become the current centre.
- `__init__.py`: the first-fix listener. Its target carries `@callback`.
- `config_flow.py`, `const.py`, `sensor.py`, `diagnostics.py`,
  `strings.json`, `translations/en.json`, `translations/de.json`,
  `manifest.json` (`after_dependencies` only, no version bump here).
- `README.md` and `docs/dashboard.md`: the option, the 15-minute lag, what
  NASA receives, `origin` staying put, learned sources while travelling, and
  that a second followed person needs a second entry with its own pin.

## Tests first

In `tests/smoke_test.py`, failing before the implementation exists:

- `coarse_bbox_around` contains the exact-radius box for positions across a
  grid cell, including on a cell edge and at high latitude, and returns the
  identical box for two positions in the same cell.
- `SearchCentre`: configured point before any fix; adopts a valid position;
  keeps the last one on `None`, on garbage, and on a point outside every
  region, with `position_source` going `entity` to `last_known`; switches
  region when crossing; a fixed centre never changes.

The coordinator and config-flow glue has no harness in this repo and is
verified on the maintainer's live instance instead.

## Live test

Run on 2026-12-14 on the maintainer's instance (Home Assistant 2026.12.2),
with one of two entries following a person whose tracker has a GPS position.

What it showed:

- Both entries load, and every entry's hotspot sensor carries
  `position_source: configured` until an entity is picked.
- A person without coordinates is rejected in the options step with
  `no_position`, and nothing is stored.
- Picking a person with a position reloads the entry with
  `position_source: entity`. The fires of the fixed point are gone, `origin`
  stays the configured point, and the other entry is untouched.
- After a restart the first recorded state is already `entity`, with no
  `configured` state before it, so `after_dependencies` does what it is there
  for.
- Emptying the field removes the key from the stored options and brings the
  entry back to its fixed point.
- The diagnostics file has the followed entity redacted and no coordinates;
  the log has neither a coordinate nor the entity id.

What it did not show:

- **That the request box sits where the person is.** Nothing was burning
  around the followed position, so the entry reported zero fires without an
  error there, and a misplaced box would have looked the same. That the box
  contains the full radius around the position is covered by the smoke test
  only.
- **The rendered form.** The options steps were driven through the flow's API,
  not the browser, so the step description with the note on what NASA
  receives, the field hint and the error text have not been seen as a user
  sees them.
- **The first-fix listener.** The restart already started on the person's
  position, so the listener never had to act.
- **Movement.** Re-centring across several cycles and a change of FIRMS
  region need someone to actually travel; both rest on the smoke test.

## Left to the builder

Exact wording of the UI strings, names of private helpers, and where in the
README the section sits.

## Credit

The issue's reporter supplied a working patch. The options-field handling,
the region switch and the last-known fallback follow its lead; the release
notes should say so.
