# v0.10.0 — the circle comes with you

Two retired satellites leave, two options arrive, and two outages stop taking
an entry down with them. Nothing is renamed. Existing entries keep working
without reconfiguring.

### New

- **An entry can follow a person or a device**
  ([#9](https://github.com/bangboomben/ha-nasa-firms/issues/9)). *Configure* →
  **Follow a person or device**, pick a `person` or `device_tracker`. The
  search circle moves to their position on the regular 15-minute refresh, so
  distances can trail someone who is driving by up to one refresh. Leave the
  field empty and nothing changes.
  - The exact position stays in Home Assistant: the request sent to NASA is
    built around a point rounded to about 10 km.
  - The hotspot sensor says where it is searching in `position_source`:
    `configured`, `entity` or `last_known`.
  - Requested, with a patch, by @jfvole-gif.
- **`on_cropland` on every fire.** True or false, from a land-cover grid that
  ships with the integration. Nothing is fetched for it.
- **An optional switch, off by default: "Hide field fires".** *Configure* →
  *Satellites and filters*. It hides a fire only while all of this holds: on
  cropland, seen by day only, at most three detections per satellite pass,
  every detection under 15 MW, and more than 10 km away. A hidden fire that
  grows, strengthens or burns on at night comes back. The hotspot sensor counts
  what is hidden in `hidden_field_fires`.
  - **It hides real fires on purpose.** Leave it off if every detection
    matters to you. The rule looks at one pass at a time and does not count
    how long a burn was seen.

### Changed

- **Suomi NPP is retired.** NASA's fire data from it ended on 2026-11-02. It
  is gone from the satellite list, and existing entries drop it by themselves
  at the next start. An entry that watched Suomi NPP alone moves to NOAA-20
  and NOAA-21, the same instrument on the two satellites that still deliver.
- **Terra is out of the pass prediction.** Its observations ended on
  2026-12-01. The MODIS source stays and is Aqua alone now.

### Fixed

- **A used-up FIRMS transaction limit no longer stops an entry for good.**
  FIRMS answers it exactly like a wrong key, and the entry used to stay down
  until it was reloaded by hand. Now it keeps polling and recovers by itself.
  Home Assistant asks for a new key only after an hour of unbroken refusal,
  and withdraws the question if the stored key starts working again.
- **A short CelesTrak outage no longer blanks the next-observation sensor.**
  The orbital elements in hand stay in use for up to three days. The repair
  notice appears only once nothing usable is left.

### Good to know

- The package grows by about 0.8 MB for the land-cover grid.
- A timed-out CelesTrak request now waits an hour before the next attempt,
  like a busy server. After a restart with nothing cached, that can delay the
  first pass prediction by up to an hour.

Fire data courtesy of NASA FIRMS. Wind data from MET Norway and place names
from GeoNames, both used under CC BY 4.0. Land cover © ESA WorldCover project
2021, contains modified Copernicus Sentinel data, used under CC BY 4.0.
