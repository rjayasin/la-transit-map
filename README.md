# la-transit-map

**[Live map → rjayasin.github.io/la-transit-map](https://rjayasin.github.io/la-transit-map/)**

Animated 24-hour visualization of every scheduled transit vehicle in LA: Metro
bus and rail, 41 municipal systems and Metrolink, played over Metro's official
"Bus and Rail System" map (May 2026).

## Run

```sh
python3 -m http.server 8741
# open http://localhost:8741
```

- **Controls.** Play/pause, scrubber, speed (30-400×). It opens at the current
  Los Angeles time and runs on from there.
- **View mode.** Both modes play today's timetable. The popover switches
  between the time-lapse, which scrubs the whole day at 30-400×, and **Live**,
  which holds the map to Los Angeles' clock at 1×.
- **Navigation.** Drag to pan. On a Mac trackpad, gestures follow Maps.app:
  two-finger swipe pans, pinch zooms. A mouse wheel zooms. On a touch screen,
  one finger pans and two pinch. A flicked pan or pinch keeps going after
  release and slows to a stop. A touch during the glide stops it.
- **Tap a vehicle** to trace the line it runs, on the map or inside the
  Downtown call-out. Tap another to switch, empty space to clear.
- **Follow a vehicle.** Double-click or double-tap one to glide the map onto it
  and keep it centered as it moves. Zooming keeps following. A pan, or a tap
  elsewhere, stops it.
- **Find a line.** ⌘F (Ctrl+F) opens a search box. Type a designation and
  press Enter to zoom to that line and highlight it. The arrow keys pick
  between systems that share a designation. Escape closes the box, and a second
  Escape clears the highlight.
- **Help.** A card listing these controls opens on the first visit. The ?
  button in the settings popover opens it again.
- **Updates.** A new build refreshes the page automatically, keeping the map
  center, zoom, system filters, playback settings and searched line.
- **URL params.** `?t=8:30&speed=150&paused=1`, or `?live` to open live.

## How it works

The background is Metro's printed map. The vehicles are GTFS schedules warped
onto it. Everything below the browser is offline build tooling that runs once
and emits `schedule.json`.

- **Background.** A WebP tile pyramid (`tiles/{0.25,0.5,1,2,4,8}/`, 512 px
  tiles). The browser loads the overview and visible detail alongside the
  schedule. Higher levels come from the PDF vectors, up to about 700 dpi of
  the 47″ sheet. Zoom is capped at the deepest level's 1:1. `map.png` is an
  offline input for geometry tools and overview generation.
- **Data.** 44 static GTFS feeds are reduced to one service date per weekday
  and emitted as `schedule.json` (~12 MB): 53,465 trips on 475 routes for a
  whole week, around 29,250 of them on any one weekday. Each carries route
  colors and labels, shape polylines in map pixels, per-stop distance along
  each shape, stop arrival times, and a bitmask of the days the trip runs, so
  the week costs one list rather than seven. Trips crossing midnight are
  duplicated at −24 h onto the following day, so owl service appears at the
  start of the day.
- **Georeferencing.** The map is only quasi-geographic, so the lat/lon→pixel
  transform is fitted rather than assumed: color-mask the drawn rail lines,
  then ICP-align GTFS rail shapes to them (affine init, then a 2nd-order
  polynomial warp, median error ~11 px). Downtown is drawn as a rotated
  call-out panel and gets its own transform.
- **Line snapping.** The warp alone leaves vehicles beside the artwork, so
  every shape is pulled onto its system's drawn line. Each system's lines are
  found by color-masking the raster, or by reading the PDF's own strokes where
  a color mask can't separate them from the page. Shapes are pinned to the
  route badges the sheet prints; the drawn line is walked between consecutive
  badges, so corrections follow the drawn corridor rather than a chord across
  it; and the fit re-runs while each pass learns something the last one didn't
  have. Cleanup passes then remove the artifacts snapping introduces: hairpins,
  folds, and excursions onto a neighbouring route's ink. Every candidate is
  scored against the drawing and the snapper's own shape takes ties, so no
  shape comes out worse than it went in.
- **Rail platforms.** A train halts at the white marker the sheet draws, not at
  the warped stop. The platforms along a line are its stop sequence, so the two
  are aligned in order rather than by nearest match, which would double-book
  platforms wherever the warp lags.
- **Downtown inset.** The sheet redraws downtown as a rotated call-out panel,
  so routes reaching it are mirrored into the panel and snapped there
  separately. Its vehicles are tappable through the same placement function the
  renderer draws them with.
- **Rendering** (`index.html` + `app.js`, vanilla canvas). Each vehicle is a
  labeled circle in the color the map draws its line in. Trains accelerate,
  run, and brake to a stand at each station within the scheduled time; buses
  hold their speed through the kerbside stops the map doesn't mark. Rail draws
  above buses, vehicles off the drawn map are hidden, and the day loops
  midnight to midnight.

Where the artwork can't settle something on its own, it is named by hand in a
table in `build_data.py`. See `implementation_notes.md`.

## Source files

All the Python is offline build tooling; none of it runs in the browser. The
pipeline order is `georef.py` → `georef_inset.py` → `build_data.py`.
`make_tiles.py` is independent.

| File | What it does |
|---|---|
| `scripts/build_data.py` | Builds `schedule.json`: picks a service date per feed, warps and snaps every shape, projects stops onto them, emits routes / shapes / patterns / trips plus the inset geometry |
| `scripts/georef.py` | Fits the main lat/lon→pixel transform; owns the map constants the pipeline shares (drawn rail colors, mask tolerances, excluded regions) |
| `scripts/georef_inset.py` | Fits the Downtown call-out's own transform and that panel's geometry. The call-out redraws the rotated downtown grid square, so this is a separable fit in the grid's two axes rather than a polynomial in lon/lat |
| `scripts/make_tiles.py` | Rasterizes the background tile pyramid from the map PDF. Only rerun if the PDF changes |
| `index.html` | Markup, styles and a bootstrapper. Asks `version.json` which build is live and loads the client from that URL |
| `app.js` | The client: loader, canvas renderer, controls. Fetched at `app.js?v=<sha>` |
| `scripts/stamp_build.mjs` | Run by the deploy workflow. Rewrites `index.html`'s `__BUILD__` / `__V_*__` placeholders with the build id and data content hashes |

Checks. Each asks a different question about a path:

| File | Asks |
|---|---|
| `scripts/debug_line.py` | What does one route's stored path look like over the artwork? |
| `scripts/drift_check.py` | How much of each route runs off the line the sheet draws for it? |
| `scripts/path_check.py` | Which routes have the least straight paths, and where are the kinks? |
| `scripts/speed_check.py` | Which vehicles move implausibly fast, which is how a bad path shows in the animation? |
| `scripts/orphan_check.py` | Which vehicles carry a label the map never prints, so a rider can't look them up? |
| `scripts/ink_gap_check.py` | Where does an agency's mask have holes in its own drawn lines? |
| `scripts/freeze_log.py`, `freeze_report.py` | Where did the page stop? (serve and record, then read back) |

Browser tests, all `node scripts/<name>.mjs`. The last two need the map served
on :8741.

| File | Checks |
|---|---|
| `stall_test.mjs` | Under a fake clock: a backgrounded tab never reads as a stall, a stalled page always does |
| `deploy_test.mjs` | Build stamps and content hashes, automatic updates with restored view and controls, and protection against repeated reloads |
| `live_stall_test.mjs` | The watchdog in a real browser: kills `rAF`, checks the stall is caught, the verdict names the page, the tab strip warns, and the re-arm restores the loop |
| `inset_tap_test.mjs` | A tap on a vehicle in the Downtown panel selects the one drawn there; a tap on blank panel clears the selection |
| `live_mode_test.mjs` | Live mode runs on Los Angeles' clock at 1×, survives a gap in frames, and hands the clock back on the way out; both modes open on today's timetable, at the current time |

## Rebuild data

```sh
python3.14 -m venv .venv && .venv/bin/pip install -r requirements.txt
cd data/gtfs && for z in *.zip; do unzip -o "$z" -d "${z%.zip}"; done && cd ../..
.venv/bin/python scripts/georef.py      # refit the transform (optional)
.venv/bin/python scripts/georef_inset.py   # ... and the Downtown call-out's
.venv/bin/python scripts/build_data.py  # regenerate schedule.json
.venv/bin/python scripts/make_tiles.py  # only if the map PDF changes
```

Complete feed builds are cached under `scratch/feed-cache/`; masks are cached
under `scratch/mask-cache/`. An unchanged build reuses paths, stop assignments,
and inset runs. Input files, artwork, fitting code, settings, and library
versions invalidate the cache. Route-table edits invalidate the affected feed.

Use `--no-cache` to refit all feeds, `--only FEED[:ROUTE]` to write a complete
subset under `scratch/`, and `--out PATH` to choose a different output. Builds
validate the schedule before replacing the output atomically. Dependency
versions are pinned in `requirements.txt`; build keys and versions are recorded
in `scratch/build-manifest.json`.

Stops use GTFS shape distances when both shape and stop measures are valid and
agree with the geographic positions. Other stops use monotone projection.
Inset runs carry geographic entry and exit positions so vehicles remain visible
for the portions of a stop interval that fall inside the panel.

On each push, `scripts/geometry_check.py` checks fixed artwork corridors
and a rail platform, `scripts/build_test.py` checks caching and stop assignment,
`scripts/table_check.py` checks that every hand-tuned table row names a route
and shape the feeds still have, and `scripts/motion_test.mjs` checks path
interpolation and inset transitions. The geometry check also validates the
complete schedule structure.

## Checking a line against the artwork

`debug_line.py` answers why a bus is off its street. It writes
`scratch/debug_<system>_<line>.png`, cropped to the route and drawn on the
high-resolution tiles so badges and labels under the line stay legible. A route
reaching downtown also gets a `..._inset.png`.

```sh
.venv/bin/python scripts/debug_line.py <line>
.venv/bin/python scripts/debug_line.py <line> --system <name>   # shared number
.venv/bin/python scripts/debug_line.py <line> --no-stops        # just the path
.venv/bin/python scripts/debug_line.py <line> --shape N         # one variant only
.venv/bin/python scripts/debug_line.py <line> --inset           # only the panel
```

A label shared across systems prompts for which one to draw. `--system` skips
the prompt.

Paths come straight out of `schedule.json`, so what you see is what the
animation plays back. Each route has several shape variants, listed on stdout
by trip count and drawn in different colors. The top two are usually the two
directions of one corridor, so `--shape N` reads them one at a time.

```sh
.venv/bin/python scripts/speed_check.py              # worst 25 over 120 km/h
.venv/bin/python scripts/speed_check.py --over 300   # only the egregious ones
.venv/bin/python scripts/speed_check.py --inset      # inside the Downtown panel
.venv/bin/python scripts/speed_check.py --csv        # every hit, machine-readable

.venv/bin/python scripts/orphan_check.py                 # every orphan, busiest first
.venv/bin/python scripts/orphan_check.py --mislabelled   # only the fixable ones
```

`speed_check` rows carry a **detour** ratio: path length between two stops over
the straight line between them. It separates the two causes. Well above 1 means
the shape wanders and the vehicle sprints to keep the schedule, which is a
pathing error. Around 1 means the vehicle really does travel that far, and the
feed is worth a look.

`orphan_check` separates honest orphans, where the agency's lines aren't drawn
or the route is too minor to badge, from mislabelled ones, where the map
designates the route but not the way the feed does.

## Catching a freeze

The tab can freeze hard enough that only closing it helps, which also discards
the console and every snapshot that would have explained it. So the page
records its own liveness.

There is nothing to turn on. `stalledVisibleMs`, how long the page has been
visible without drawing, is the number to read first:

| `stalledVisibleMs` | what it means |
| --- | --- |
| seconds of it | the freeze. Already recorded; see below |
| near zero, `sinceFrameMs` large | a backgrounded tab. No fault; rAF is supposed to stop |
| near zero, `rafGapMax` large | it stalled and recovered between snapshots |
| near zero, `slowFrames` climbing | a different failure: the main thread, not the loop |

A locked, minimized or fully covered window reproduces the freeze signature
exactly (`fps: 0`, `sinceFrameMs` climbing into the minutes). Rule that out
first. `stalledVisibleMs` does it for you, since a hidden tab adds none of it.

Four seconds of stall trips a watchdog that snapshots to `localStorage`, so the
record outlives the tab. The page says at load that a record exists.

```js
transitFreeze()      // the snapshot at the stall, the run-up, and the verdict
transitFreeze(1)     // the run before that one
```

`verdict.browserRendering` says which of the two failures it was, read from
`document.timeline.currentTime`, which only the browser can advance:

| `verdict.browserRendering` | what stopped | what helps |
| --- | --- | --- |
| `true` | the browser is rendering; this page's rAF registration is gone | the watchdog re-arms it once a second, and it comes back on its own |
| `false` | the browser stopped updating the rendering for a visible document | nothing from in here. Reopen the tab; a reload keeps the same process |

`null` after a freeze is itself a finding: the watchdog's own timer didn't fire,
so the main thread was wedged rather than the loop starved. Under `?trace=1`
the page hands snapshots to a Worker, which reports from off the main thread
and so cannot be suppressed by it.

```sh
.venv/bin/python scripts/freeze_log.py           # serve on :8741 and record
# open http://localhost:8741/index.html?trace=1 and reproduce the freeze
.venv/bin/python scripts/freeze_report.py        # read back where it stopped
```

| what it says | what it means |
| --- | --- |
| stall reports, worker still posting | the main thread is blocked or gone, but the process lives. `last` is the final state the page reported |
| nothing after some point | the content process died with the tab; the last sample is what was climbing on the way out |
| samples continue, `rafGapMax` climbs | frames are being asked for and not delivered, so the compositor rather than this page |
| `tickLateMs` and `workerLateMs` climb together | the whole process is starved: memory pressure or the OS |
| `driftMs` jumps | the tab was suspended, not wedged, which is a different problem |

## Known limitations

- **Missing systems.** South Gate GATE (no public GTFS), OCTA and Amtrak.
  AVTA, Santa Clarita and Simi Valley run only the routes the sheet draws.
- **Old timetables.** Sierra Madre publishes nothing newer than 2023-24, so its
  vehicles run an old week's service.
- **Manual downloads.** The Glendale, West Hollywood, Calabasas, Cudahy and
  Glendora sites refuse scripted requests, so those archives are fetched in a
  browser.
- **Stale feeds.** Some municipal calendars end before the target service week.
  Those systems animate their busiest covered date of the same weekday instead.
- **Scheduled, not realtime.** There is no vehicle feed behind either mode.
  They read today's stored timetable, so they show where each vehicle is due,
  not where it is. The day is matched by weekday against cached feeds, so a
  holiday animates its ordinary weekday's service.
- **Schematic corners.** The map distorts the far San Fernando Valley and the
  far east, where buses can drift off their drawn streets.
- **Off the sheet.** A few outer-suburban workings run past the edge of the
  printed map. They are hidden at the edge rather than drawn where they aren't.
- **Downtown** is a ghosted call-out box on the source map. Vehicles cross it on
  the main map on the warp alone, since nothing is drawn under the panel to
  snap to, and are mirrored into the panel.

## Data sources

Background map: [LA Metro "Bus and Rail System" map (May 2026)](https://www.metro.net/riding/maps/)
— the PDF in this repo, © LACMTA.

GTFS feeds are cached in `data/gtfs/`. The table records each archive's latest
download date. Agency downloads are used where available; other feeds use the
[Mobility Database](https://mobilitydatabase.org) mirrors.

| Feed | Agency | Source | Downloaded |
|---|---|---|---|
| `gtfs_bus` | LA Metro bus | [Agency GTFS](https://gitlab.com/LACMTA/gtfs_bus/-/raw/master/gtfs_bus.zip) | 2026-09-24 |
| `gtfs_rail` | LA Metro rail | [Agency GTFS](https://gitlab.com/LACMTA/gtfs_rail/-/raw/master/gtfs_rail.zip) | 2026-09-24 |
| `metrolink` | Metrolink | [metrolinktrains.com GTFS](https://metrolinktrains.com/globalassets/about/gtfs/gtfs.zip) | 2026-07-19 |
| `bigbluebus` | Big Blue Bus (Santa Monica) | [Agency GTFS](https://gtfs.bigbluebus.com/current.zip) | 2026-09-24 |
| `culvercity` | Culver CityBus | [Agency GTFS](https://web.culvercity.org/gtfs/gtfsexport.zip) | 2026-09-24 |
| `ladot` | LADOT (DASH, Commuter Express) | [Mobility DB mirror](https://storage.googleapis.com/storage/v1/b/mdb-latest/o/us-california-los-angeles-department-of-transportation-ladot-gtfs-1210.zip?alt=media) | 2026-07-19 |
| `longbeach` | Long Beach Transit | [Agency GTFS](https://rapid.nationalrtap.org/GTFSFileManagement/UserUploadFiles/14866/google_transit.zip) | 2026-09-24 |
| `foothill` | Foothill Transit | [Mobility DB mirror](https://storage.googleapis.com/storage/v1/b/mdb-latest/o/us-california-foothill-transit-gtfs-101.zip?alt=media) | 2026-07-19 |
| `torrance` | Torrance Transit | [Mobility DB mirror](https://storage.googleapis.com/storage/v1/b/mdb-latest/o/us-california-torrance-transit-gtfs-34.zip?alt=media) | 2026-07-19 |
| `montebello` | Montebello Bus Lines | [Agency GTFS](https://mbl.rideralerts.com/infopoint/gtfs-zip.ashx) | 2026-09-24 |
| `gtrans` | GTrans (Gardena) | [Agency GTFS](https://ridegtrans.com/gtfs.zip) | 2026-09-24 |
| `pasadena` | Pasadena Transit | [Mobility DB mirror](https://storage.googleapis.com/storage/v1/b/mdb-latest/o/us-california-pasadena-transit-gtfs-41.zip?alt=media) | 2026-07-19 |
| `burbank` | BurbankBus | [Mobility DB mirror](https://storage.googleapis.com/storage/v1/b/mdb-latest/o/us-california-burbankbus-gtfs-2149.zip?alt=media) | 2026-07-19 |
| `beachcities` | Beach Cities Transit (Redondo) | [Mobility DB mirror](https://storage.googleapis.com/storage/v1/b/mdb-latest/o/us-california-beach-cities-transit-gtfs-1999.zip?alt=media) | 2026-07-19 |
| `norwalk` | Norwalk Transit System | [City of Norwalk GTFS](https://nts.rideralerts.com/infopoint/gtfs-zip.ashx) | 2026-07-19 |
| `alhambra` | Alhambra Community Transit | [Agency GTFS](https://passio3.com/alhambraca/passioTransit/gtfs/google_transit.zip) | 2026-10-06 |
| `arcadia` | Arcadia Transit | [Agency GTFS](https://passio3.com/ArcadiaCity/passioTransit/gtfs/google_transit.zip) | 2026-10-06 |
| `artesia` | Artesia Transit | [Caltrans GTFS](https://gtfs.dds.dot.ca.gov/gtfs_files/ArtesiaGTFS.zip) | 2026-10-06 |
| `avta` | Antelope Valley Transit Authority | [Agency GTFS](https://www.avta.com/userfiles/files/AVTA_GTFS.zip) | 2026-10-06 |
| `baldwinpark` | Baldwin Park Transit | [Agency GTFS](https://passio3.com/baldwinpark/passioTransit/gtfs/google_transit.zip) | 2026-10-06 |
| `bellflower` | Bellflower Bus | [Remix GTFS](https://gtfs.remix.com/CalITP.zip) | 2026-10-06 |
| `bellgardens` | Bell Gardens Transit | [Agency GTFS](https://www.ips-systems.com/GTFS/Schedule/21) | 2026-10-06 |
| `calabasas` | Calabasas Shuttle | [Agency GTFS](https://www.cityofcalabasas.com/home/showpublisheddocument/32961/638749699548630000) | 2026-10-06 |
| `cerritos` | Cerritos on Wheels | [Mobility DB mirror](https://files.mobilitydatabase.org/tld-4667/latest.zip) | 2026-10-06 |
| `commerce` | City of Commerce Transit | [Agency GTFS](https://citycommbus.com/gtfs) | 2026-10-06 |
| `compton` | Compton Renaissance | [Agency GTFS](https://rapid.nationalrtap.org/GTFSFileManagement/UserUploadFiles/14915/20260522-GTFS.zip) | 2026-10-06 |
| `cudahy` | Cudahy Area Rapid Transit | [Agency GTFS](https://www.cityofcudahyca.gov/DocumentCenter/View/2638/City_of_Cudahy_CART_-_8-20-26-2026-08-21-19-35-00-gtfs) | 2026-10-06 |
| `downey` | DowneyLINK | [Agency GTFS](https://downey.rideralerts.com/infopoint/gtfs-zip.ashx) | 2026-10-06 |
| `elmonte` | El Monte Transit | [Agency GTFS](https://rapid.nationalrtap.org/GTFSFileManagement/UserUploadFiles/11664/Google_Transit.zip) | 2026-10-06 |
| `flyaway` | LAX FlyAway | [Agency GTFS](https://laxflyaway.transloc.com/Secure/Admin/Reports/GTFSDownload.aspx) | 2026-10-06 |
| `glendora` | Glendora Transit | [Agency GTFS](https://www.cityofglendora.gov/files/assets/city/v/3/recreation-amp-human-services/transportation/documents/gtfs-6-2025.zip) | 2026-10-06 |
| `glendale` | Glendale Beeline | [Agency GTFS](https://www.glendaleca.gov/home/showdocument?id=29549) | 2026-10-06 |
| `westhollywood` | West Hollywood Cityline | [Agency GTFS](https://www.weho.org/home/showdocument?id=53383&t=637901042129473913) | 2026-10-06 |
| `huntingtonpark` | Huntington Park COMBI | [Agency GTFS](https://www.hpca.gov/DocumentCenter/View/11702) | 2026-10-06 |
| `lacampana` | La Campana (City of Bell) | [Agency GTFS](https://rapid.nationalrtap.org/GTFSFileManagement/UserUploadFiles/13119/LaCampanaGTFS-2025-01-17.zip) | 2026-10-06 |
| `lacounty` | LA County Public Works shuttles (El Sol, Sunshine Shuttle, The Link) | [Mobility DB mirror](https://files.mobilitydatabase.org/mdb-28/latest.zip) | 2026-10-06 |
| `lawndale` | Lawndale Beat | [Agency GTFS](https://data.trilliumtransit.com/gtfs/cityoflawndale-ca-us/cityoflawndale-ca-us.zip) | 2026-10-06 |
| `lynwood` | Lynwood Breeze | [Agency GTFS](https://www.ips-systems.com/GTFS/Schedule/53) | 2026-10-06 |
| `montereypark` | Monterey Park Spirit Bus | [Agency GTFS](https://passio3.com/montereyp/passioTransit/gtfs/google_transit.zip) | 2026-10-06 |
| `pvpta` | Palos Verdes Peninsula Transit Authority | [Agency GTFS](https://data.trilliumtransit.com/gtfs/pvpta-ca-us/pvpta-ca-us.zip) | 2026-10-06 |
| `santaclarita` | Santa Clarita Transit | [Agency GTFS](https://apps.santaclaritatransit.com/rtt/public/utility/gtfs.aspx) | 2026-10-06 |
| `sierramadre` | Sierra Madre Gateway Coach | [Mobility DB mirror](https://files.mobilitydatabase.org/mdb-2251/latest.zip) | 2026-10-06 |
| `simivalley` | Simi Valley Transit | [Agency GTFS](https://data.trilliumtransit.com/gtfs/simivalley-ca-us/simivalley-ca-us.zip) | 2026-10-06 |
| `westcovina` | Go West (West Covina) | [Agency GTFS](https://www.westcovina.gov/DocumentCenter/View/2039) | 2026-10-06 |
