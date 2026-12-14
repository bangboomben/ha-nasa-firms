# Task brief: cropland attribute and field-fire filter

Design for a later development session. Nothing here is built yet. Read
`CLAUDE.md` first.

## Goal

In farming regions most detections outside the summer are farmers burning crop
residue. They are real fires, so no confidence or intensity setting removes
them, and the learned heat sources do not help either: field burns almost never
return to the same place.

Two things ship together:

1. Every fire says whether it lies on cropland.
2. One optional switch hides small daytime fires on cropland.

## Who it is for

People who are not technical. Regions differ: in an arable plain two thirds of
all detections are field burns, at a forest edge almost none are. So the switch
is off by default, and there is exactly one of it. No sliders, no thresholds to
choose, no technical terms in the options text.

## What the user sees

One new switch next to the existing filters:

> **Hide field fires**
> Hides small fires that burn on cropland during the day. These are usually
> farmers burning crop residue.
> Fires closer than 10 km are always shown. If a fire grows or keeps burning
> at night, it appears again.

- Off by default. Whoever touches nothing sees everything as before.
- One counter on the hotspots sensor, next to `auto_ignored_detections`, so
  nobody has to wonder whether something is missing.
- One new attribute on every fire, `on_cropland` (true/false), whether or not
  the switch is on.
- German and English texts in the same plain register.

## The rule

A cluster is hidden only if all of these hold:

- every detection was made during the day (local solar time, computed from the acquisition
  time and the longitude; the WFS feed carries no day/night flag)
- at most 3 detections from any single overpass (the integration merges
  satellites and overpasses of two days into one fire, so a plain count would
  punish a burn merely for being seen twice). The count includes same-pass
  detections chained to the fire within 1.5 km, because a fire line is split
  into several clusters and each piece alone would look small
- every detection below 15 MW
- the fire's position lies in a cropland cell of the shipped grid
- more than 10 km from the entry's centre

The thresholds are fixed. They are the tested ones; a slider would offer
settings nobody has measured.

## Evidence (measured 2026-12-14)

Thresholds were set on one lowland region in northern Greece (2024–2026) and
then run unchanged elsewhere (2023–2025, public NASA country archives, static
sources removed via NASA's `type` column).

| Region | Detections the rule marks | Mapped burns (EFFIS) marked at first look |
|---|---|---|
| Calibration region | 66 % | 1 of 87 (50 ha) |
| Rest of Greece | 41 % | 4 of 439 (largest 137 ha) |
| Southern France | 9 % | 0 of 368 |
| Portugal | 5 % | 0 of 1,380 |

Portugal's official fire register is the hardest check: of 1,480 registered
wildfires the satellites saw, 4 were marked at first look (largest 18 ha) and
none of the 164 that reached 100 ha. Without the cropland condition the same
rule marks 555 of them, one of 8,162 ha. Size, strength and time of day alone
are not safe; the land cover is what makes the rule usable.

The 10 km protection costs almost nothing: in the calibration region 0.1 % of
the marked detections lay within 10 km of the centre.

## Known limits (go into the README)

- The land-cover map counts annual crops only. Olive groves, orchards and
  vineyards are classed as trees or shrubs, so pruning fires there are not
  hidden. In Portugal only 6 of 99 registered farm fires carried the mark.
- A fire that starts as a small daytime burn on a field appears one overpass
  later with the switch on, up to about twelve hours. That was up to 1 % of
  mapped burns.
- In Greece 0.4 % of marked places grew into something large within three
  days. Whether those were large stubble burns or wildfires is not known.
- Tested in four regions of southern Europe, nowhere else, and on archive
  data grouped per overpass. The integration's own merging across overpasses
  was not replayed; the per-overpass wording of the rule is the translation.

## Approaches

1. **Ship a world map "cropland yes/no"** — chosen. 2 km grid, one bit per
   cell, about 1–4 MB compressed (extrapolated from 23 tiles). Results at 2 km
   match the full-resolution footprint. Works offline and adds no service,
   like the place names since v0.8.0.
2. Ship four classes (cropland, woodland, built-up, other). Richer, larger,
   size not measured. Can follow if users ask.
3. Query a land-cover service per fire. No file, but a third external
   service; none was evaluated.

Source: ESA WorldCover 10 m 2021 v200, CC BY 4.0. Attribution goes into the
README and the bundle's header.

## Left to the builder

- The build script for the grid (repo, not shipped), the file format and the
  lookup in `api.py` (no Home Assistant imports), loaded once for all entries
  like the place index. A corrupt file must not break the update cycle.
- Names of the option key and the counter attribute.
- Where the filter sits relative to ignore zones and learned sources.
- Smoke tests first: rule boundaries, the 10 km protection, day/night at the
  date line, a missing or corrupt grid.
- Measure the real bundle size and memory once built; the place-name plan
  underestimated both.

## Not part of this

- No verdict in the wording. "On cropland" is a location fact; the card may
  say such fires are usually field burns and that this is not certain.
- No list of fixed heat sources from NASA's archive `type` column. Promising
  (caught 99–100 % of the following year's static detections), but licence and
  precision are open. Separate decision.
- Start only after the CelesTrak and Suomi NPP changes are merged; they touch
  the same files.

## Built and live-tested (2026-12-14)

Built as described above, with two things the build added: the per-pass count
reaches past a cluster's edge (same satellite, within ten minutes, chained at
1.5 km), and the bundle came out at 0.78 MB, 23 ms to load, about 1 MB in
memory.

One live run on the maintainer's instance, Home Assistant 2026.12.2, two
entries:

- Every fire of both entries carried `on_cropland`; the grid loaded with
  1,191 tiles; no warnings.
- With the switch on for one entry in arable lowland, 5 of 7 fires were
  hidden. All five were on cropland, daytime, under 15 MW and beyond 10 km.
  Both fires that stayed were off cropland. The other entry was unaffected.
- Switched off again, the seven fires were back unchanged.

One of the five sits exactly on the limit and is worth knowing about: three
passes saw it over 1 h 38 min (1, 1 and 3 detections, strongest 10.45 MW).
The largest pass had three detections, so the rule hid it; a fourth pixel in
that pass would have kept it visible. The rule does not count how often or for
how long a burn was seen. Checked against NASA's public archive files.

Not shown by the live run:

- a fire inside 10 km,
- a hidden fire coming back,
- the options form as rendered (the switch was set through the API).

The first two are covered by tests against real Home Assistant only, which are
kept out of tree until the repo has a test harness.
