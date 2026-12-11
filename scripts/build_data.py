"""Build schedule.json from all cached GTFS feeds in data/gtfs/.

- Gathers every trip active on each day of the target week (Wed 2026-07-22's);
  feeds whose calendar doesn't cover a day fall back to their busiest date of
  that same weekday.
- Projects shapes into map pixel space via data/transform.json (poly2 warp).
- Metro rail shapes are additionally snapped onto the drawn line pixels.
- Stops are projected onto shapes to get distance-along-shape per stop.
- Emits compact JSON: routes, shapes (px polylines), patterns (stop dists),
  trips (route, pattern, stop arrival times) and, per trip, a bitmask of the
  weekdays it runs on.

Trips crossing midnight (times >= 24:00) are also emitted shifted by -24h onto
the following day, so the after-midnight portion of yesterday's service appears
at the start of the day.

Complete feeds are cached under scratch/feed-cache. --only FEED[:ROUTE]
writes a complete subset, including stop distances, service days, and inset
runs, to scratch/refit_FEED.json. A route change refits its feed because badge
ownership and color calibration depend on sibling routes. --no-cache refits
all requested feeds. --out chooses the output path; subsets cannot overwrite
schedule.json.

"""
import argparse, colorsys, csv, hashlib, inspect, json, math, os, re, sys, time
from pathlib import Path
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import lru_cache
from operator import itemgetter

import numpy as np
from PIL import Image
from scipy import ndimage as ndi, sparse
from scipy.sparse.csgraph import dijkstra
from scipy.spatial import cKDTree

sys.path.insert(0, "scripts")
from georef import (EXCLUDE, MASK_LEVEL, MASK_TOL, ROUTE_COLORS, TILE, TILES,  # noqa: E402
                    TOL, load_masks, tile_scan)
from georef_inset import GEO as INSET_GEO, LEGEND as INSET_LEGEND, RECT as INSET_RECT  # noqa: E402
from schedule_timing import repair_estimates

TARGET = date(2026, 9, 24)  # reference date for the stored weekday timetables
GTFS = "data/gtfs"
PDF = "26-1720_blt_system_map_47x47.5-2.pdf"   # the sheet itself, read for both
                                               # its strokes and its knockouts
# gtfs_rail first so Metro trains draw config (snap) is applied; order otherwise cosmetic
# Norwalk Transit publishes only from its own site; the Mobility Database entry
# catalogued as "us-california-norwalk-transit-system-nts" is Connecticut's
# Norwalk Transit District, and warps a quarter of a million px off the sheet.
FEEDS = ["gtfs_rail", "gtfs_bus", "bigbluebus", "culvercity", "ladot", "longbeach",
         "foothill", "torrance", "montebello", "gtrans", "pasadena",
         "burbank", "beachcities", "norwalk",
         "alhambra", "arcadia", "artesia", "avta", "baldwinpark", "bellflower",
         "bellgardens", "calabasas", "cerritos", "commerce", "compton", "cudahy",
         "downey", "elmonte", "flyaway", "glendora", "huntingtonpark", "lacampana",
         "lacounty", "lawndale", "lynwood", "montereypark", "pvpta", "santaclarita",
         "sierramadre", "simivalley", "westcovina", "glendale", "westhollywood",
         "metrolink"]
WORKERS = min(8, (os.cpu_count() or 4))   # threads for the mask fits
METRO_BUS_COLOR, METRO_BUS_TEXT = "E16710", "FFFFFF"
FALLBACK_COLOR, FALLBACK_TEXT = "888888", "FFFFFF"

# display names for the system filter UI, keyed by feed
FEED_NAMES = {
    "gtfs_rail": "Metro Rail", "gtfs_bus": "Metro Bus",
    "bigbluebus": "Big Blue Bus", "culvercity": "Culver CityBus",
    "ladot": "LADOT", "longbeach": "Long Beach Transit",
    "foothill": "Foothill Transit", "torrance": "Torrance Transit",
    "montebello": "Montebello Bus Lines",
    "gtrans": "GTrans", "pasadena": "Pasadena Transit",
    "burbank": "BurbankBus", "beachcities": "Beach Cities Transit",
    "norwalk": "Norwalk Transit", "metrolink": "Metrolink",
    "alhambra": "Alhambra Community Transit", "arcadia": "Arcadia Transit",
    "artesia": "Artesia Transit", "avta": "Antelope Valley Transit",
    "baldwinpark": "Baldwin Park Transit", "bellflower": "Bellflower Bus",
    "bellgardens": "Bell Gardens Transit", "calabasas": "Calabasas Shuttle",
    "cerritos": "Cerritos on Wheels", "commerce": "Commerce Transit",
    "compton": "Compton Renaissance", "cudahy": "Cudahy Area Rapid Transit",
    "downey": "DowneyLINK", "elmonte": "El Monte Transit",
    "flyaway": "LAX FlyAway", "glendora": "Glendora Transit",
    "huntingtonpark": "Huntington Park COMBI", "lacampana": "La Campana",
    "lacounty": "LA County Shuttles", "lawndale": "Lawndale Beat",
    "lynwood": "Lynwood Breeze", "montereypark": "Monterey Park Spirit Bus",
    "pvpta": "Palos Verdes Peninsula Transit", "santaclarita": "Santa Clarita Transit",
    "sierramadre": "Sierra Madre Gateway Coach", "simivalley": "Simi Valley Transit",
    "westcovina": "Go West", "glendale": "Glendale Beeline",
    "westhollywood": "West Hollywood Cityline",
}

# Route ids a feed's trips.txt uses that its routes.txt spells differently.
# Without the mapping those trips have no route to belong to.
TRIP_ROUTE_IDS = {
    ("calabasas", "CalabasasTrolley"): "Trolley",
}

# Routes the sheet draws, for feeds that run more than it draws. Commuter
# operators from beyond the sheet's edge are drawn only for their express
# routes into the county, and the County's feed carries shuttles the sheet
# leaves out. A route not listed is dropped, since it has no line to ride.
SHEET_ROUTES = {
    "avta": {"785", "786", "787"},
    "calabasas": {"Line1", "Line3", "Line4", "Trolley"},
    "culvercity": {"1", "1C1", "2", "3", "4", "5", "6", "6R", "7"},
    "lacounty": {"13050", "13051", "13055", "13056", "13057", "13058", "13059",
                 "13060", "13062", "13065", "13066", "13067", "13068",
                 "13315"},
    "santaclarita": {"757", "791", "792", "794", "796", "797", "799"},
    "simivalley": {"15202"},
}

# Metrolink trips.txt leaves shape_id empty; shapes.txt carries per-line
# in/out geometry instead. direction_id orientation is not uniform across
# lines, so this mapping was measured by monotone-fitting each direction's
# stop sequence against both shapes (wrong one fits ~1000 px off, right
# one <1 px).
METROLINK_SHAPES = {
    ("91 Line", "0"): "91in", ("91 Line", "1"): "91out",
    ("Antelope Valley Line", "0"): "AVout", ("Antelope Valley Line", "1"): "AVin",
    ("Inland Emp.-Orange Co. Line", "0"): "IEOCin", ("Inland Emp.-Orange Co. Line", "1"): "IEOCout",
    ("Orange County Line", "0"): "OCin", ("Orange County Line", "1"): "OCout",
    ("Riverside Line", "0"): "RIVERout", ("Riverside Line", "1"): "RIVERin",
    ("San Bernardino Line", "0"): "SBout", ("San Bernardino Line", "1"): "SBin",
    ("Ventura County Line", "0"): "VTout", ("Ventura County Line", "1"): "VTin",
}

# Correct trip shape references whose direction disagrees with the stop order.
TRIP_SHAPE_IDS = {
    ("westhollywood", "WBHL"): "EBHL",
    ("westhollywood", "EBHL"): "WBHL",
}

with open("data/transform.json") as f:
    _TRJ = json.load(f)
TR = _TRJ["poly2"]
TR_INSET = _TRJ.get("inset", {}).get("grid")
if "geo" in _TRJ.get("inset", {}):
    INSET_GEO = tuple(_TRJ["inset"]["geo"])   # fitted frame coverage wins


def to_px(lon, lat):
    L, T = lon - TR["lon0"], lat - TR["lat0"]
    B = np.c_[np.ones_like(L), L, T, L * L, L * T, T * T]
    return B @ TR["cx"], B @ TR["cy"]


def _grid_axis(v, table):
    """One of the call-out's two axes: ground coordinate to drawn pixel,
    through the streets the fit named, straight on past either end."""
    c = np.array([r[0] for r in table]), np.array([r[1] for r in table])
    out = np.interp(v, c[0], c[1])
    lo, hi = v < c[0][0], v > c[0][-1]
    if lo.any():
        out[lo] = c[1][0] + (v[lo] - c[0][0]) * (c[1][1] - c[1][0]) / (c[0][1] - c[0][0])
    if hi.any():
        out[hi] = c[1][-1] + (v[hi] - c[0][-1]) * (c[1][-1] - c[1][-2]) / (c[0][-1] - c[0][-2])
    return out


def inset_grid_px(lon, lat):
    """The call-out's square grid alone: separable in the grid's own axes.
    See georef_inset."""
    e = np.asarray(TR_INSET["along"])
    g = np.c_[(np.asarray(lon) - TR_INSET["lon0"]) * TR_INSET["lon_scale"],
              np.asarray(lat) - TR_INSET["lat0"]]
    return (_grid_axis(g @ e, TR_INSET["x"]),
            _grid_axis(g @ np.array([-e[1], e[0]]), TR_INSET["y"]))


# Corners the call-out draws off its square grid: (lon, lat, x, y), the ground
# position of a street corner and the inset px the panel draws it at. North of
# Cesar Chavez the panel slants the streets, and east of Los Angeles St it
# closes them up, so the grid transform is 30 to 80 px out there. The lon/lat
# is the mean of the feeds' stops named for the corner. The px is read off the
# panel's strokes.
INSET_PINS = [
    (-118.23874, 34.06448, 3462.5, 2608.0),    # Hill / College
    (-118.23741, 34.06406, 3500.0, 2601.0),    # Broadway / College
    (-118.23805, 34.06577, 3443.0, 2567.0),    # Hill / Gin Ling
    (-118.23681, 34.06530, 3479.5, 2560.0),    # Broadway / Gin Ling
    (-118.23586, 34.06676, 3460.0, 2521.0),    # Broadway / Bernard
    (-118.23332, 34.06883, 3425.0, 2451.0),    # Broadway / Bishops
    (-118.23955, 34.06273, 3493.5, 2672.6),    # Hill / Alpine
    (-118.23836, 34.06223, 3528.8, 2656.0),    # Broadway / Alpine
    (-118.24043, 34.06086, 3515.3, 2718.2),    # Hill / Ord
    (-118.23919, 34.06032, 3550.0, 2702.5),    # Broadway / Ord
    (-118.23885, 34.06014, 3579.0, 2689.0),    # New High / Ord
    (-118.24047, 34.05867, 3587.5, 2773.0),    # Broadway / Cesar Chavez
    (-118.23970, 34.05818, 3619.0, 2759.0),    # New High / Cesar Chavez
    (-118.23934, 34.05816, 3670.0, 2734.0),    # Spring / Cesar Chavez
    (-118.23742, 34.05868, 3702.0, 2718.0),    # Main / Cesar Chavez
    (-118.23689, 34.05790, 3708.8, 2716.3),    # Alameda / Cesar Chavez
    (-118.23580, 34.06326, 3626.0, 2554.0),    # Alameda / College
    (-118.23193, 34.05675, 3827.5, 2665.0),    # Vignes / Cesar Chavez
    (-118.23402, 34.06282, 3699.5, 2548.0),    # Main / College
    (-118.23122, 34.06485, 3699.5, 2512.0),    # Main / Ann
    (-118.24399, 34.06627, 3400.0, 2617.0),    # College / Figueroa Terrace
    (-118.24601, 34.06241, 3379.7, 2772.8),    # Figueroa / Cesar Chavez
    (-118.24410, 34.06079, 3498.8, 2772.8),    # Grand / Cesar Chavez
    (-118.24221, 34.05694, 3617.4, 2791.0),    # Broadway / Arcadia
    (-118.23896, 34.05523, 3717.4, 2792.0),    # Los Angeles / Arcadia
    (-118.23975, 34.05490, 3717.4, 2826.0),    # Los Angeles / Aliso
    (-118.23774, 34.05464, 3745.0, 2790.0),    # Alameda / Arcadia
    (-118.23275, 34.05399, 3813.8, 2761.0),    # Patsaouras busway station
    (-118.23330, 34.05510, 3812.0, 2755.0),    # Patsaouras Transit Plaza
    (-118.24050, 34.05370, 3717.4, 2861.0),    # Los Angeles / Temple
    (-118.23817, 34.05120, 3783.0, 2855.5),    # Alameda / Temple
    (-118.23365, 34.05032, 3845.0, 2826.0),    # Vignes / Temple
    (-118.24110, 34.05062, 3752.0, 2925.0),    # San Pedro / 1st
    (-118.23924, 34.04896, 3794.0, 2904.0),    # Central / 1st
    (-118.23782, 34.04910, 3803.8, 2896.0),    # Alameda / 1st
    (-118.23407, 34.04846, 3850.0, 2876.0),    # Vignes / 1st
    (-118.24185, 34.04903, 3762.5, 2972.0),    # San Pedro / 2nd
    (-118.24242, 34.04753, 3772.5, 2999.0),    # San Pedro / 3rd
]
_INSET_WARP = []


def inset_warp():
    """The displacement INSET_PINS gives a point of the grid transform, as a
    function of grid px. Linear radial basis through the pins and through
    zero at the grid's own corners, held constant outside their bounding box."""
    if not _INSET_WARP:
        from scipy.interpolate import RBFInterpolator
        xs = [r[1] for r in TR_INSET["x"]]
        ys = sorted(r[1] for r in TR_INSET["y"])
        pin = np.array(INSET_PINS)
        gx, gy = inset_grid_px(pin[:, 0], pin[:, 1])
        src = [np.c_[gx, gy]]
        dst = [pin[:, 2:] - np.c_[gx, gy]]
        # held at zero: Temple west of Los Angeles St, 1st as far east as it,
        # every fitted corner from 5th south, and the frame's east edge from 6th
        hold = ([(x, ys[1]) for x in xs[:8]] + [(x, ys[2]) for x in xs[:9]]
                + [(x, y) for y in ys[3:] for x in xs]
                + [(INSET_RECT[2], y) for y in ys[4:]])
        src.append(np.array(hold))
        dst.append(np.zeros((len(hold), 2)))
        src, dst = np.vstack(src), np.vstack(dst)
        _INSET_WARP.append((RBFInterpolator(src, dst, kernel="linear"),
                            src.min(0), src.max(0)))
    return _INSET_WARP[0]


def to_inset_px(lon, lat):
    """Ground position to the call-out's px: the square grid, then the
    correction for the corners the panel draws off it."""
    x, y = inset_grid_px(lon, lat)
    f, lo, hi = inset_warp()
    d = f(np.clip(np.c_[x, y], lo, hi))
    return x + d[:, 0], y + d[:, 1]


def read_csv(feed, name):
    path = f"{GTFS}/{feed}/{name}"
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def read_cols(feed, name, cols):
    """Rows of just `cols`, as tuples. DictReader builds a dict per row, which
    is most of the parse time on the multi-million-row stop_times.txt files;
    the hot loops only ever want a handful of columns. Missing columns come
    back as ''."""
    path = f"{GTFS}/{feed}/{name}"
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig") as f:
        r = csv.reader(f)
        try:
            head = next(r)
        except StopIteration:
            return []
        idx = [head.index(c) if c in head else -1 for c in cols]
        n = len(head)
        # One C call per row rather than a generator frame per field, which is
        # worth having on a file of two million. The slow path stands behind it
        # for the rows it cannot index: a column the file doesn't carry, or a
        # short last field the reader dropped.
        lo, hi = min(idx), max(idx)
        wide = itemgetter(*idx) if len(idx) > 1 and lo >= 0 else None
        out = []
        for row in r:
            if len(row) < n - 1:
                continue
            out.append(wide(row) if wide is not None and len(row) > hi
                       else tuple(row[i] if 0 <= i < len(row) else "" for i in idx))
        return out


def active_services(feed, d):
    ds = d.strftime("%Y%m%d")
    dow = d.strftime("%A").lower()
    active = set()
    for row in read_csv(feed, "calendar.txt"):
        if row.get(dow) == "1" and row["start_date"] <= ds <= row["end_date"]:
            active.add(row["service_id"])
    for row in read_csv(feed, "calendar_dates.txt"):
        if row["date"] == ds:
            (active.add if row["exception_type"] == "1" else active.discard)(row["service_id"])
    return active


def pick_date(feed, trips_per_service, target):
    """`target` if it has service; else the busiest same-weekday date the feed
    covers. Staying on the weekday matters: the fallback stands in for the day
    it replaces, and a Sunday's service is not a Wednesday's."""
    def score(d):
        return sum(trips_per_service.get(s, 0) for s in active_services(feed, d))
    if score(target) > 0:
        return target
    wd = target.weekday()
    cands = set()
    for row in read_csv(feed, "calendar.txt"):
        d0 = datetime.strptime(row["start_date"], "%Y%m%d").date()
        d1 = datetime.strptime(row["end_date"], "%Y%m%d").date()
        d = d0 + timedelta(days=(wd - d0.weekday()) % 7)   # first one of that weekday
        while d <= d1 and len(cands) < 400:
            cands.add(d)
            d += timedelta(days=7)
    for row in read_csv(feed, "calendar_dates.txt"):
        d = datetime.strptime(row["date"], "%Y%m%d").date()
        if d.weekday() == wd and row["exception_type"] == "1":
            cands.add(d)
    best = max(cands, key=lambda d: (score(d), -abs((d - target).days)), default=None)
    return best if best and score(best) > 0 else None


def pick_dates(feed, trips_per_service):
    """A service date per weekday, indexed the way JS reads one: 0 = Sunday.
    Taken from TARGET's own week, so the seven are one week's service rather
    than seven days gathered from wherever each is busiest."""
    sunday = TARGET - timedelta(days=(TARGET.weekday() + 1) % 7)
    return [pick_date(feed, trips_per_service, sunday + timedelta(days=i)) for i in range(7)]


@lru_cache(maxsize=None)   # called once per stop time: millions of them, over
                           # a few tens of thousands of distinct clock readings
def parse_time(s):
    parts = s.split(":")
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2] if len(parts) > 2 else 0)


EXCURSION_RATIO = 4.0    # shape between two consecutive stops this many times
EXCURSION_KM = 3.0       # their straight distance, and this long, is a detour
                         # the trip does not make
EXCURSION_KMH = 80.0     # ... when its timetable leaves too little time to drive it


def cut_excursions(pts, seq_list, stops_ll, feed):
    """A shape with every stretch cut out that runs far round between two
    consecutive stops of a trip using it. Some feeds draw a school working's
    whole loop into a shape whose stop list skips it, and a vehicle then has
    a minute to cover several miles. A stretch is cut only where every trip
    on the shape skips it and its timetable could not cover it. The measures go with the cut, so stops are placed
    by projection."""
    if len(pts) < 3:
        return pts
    P = np.array([(q[1], q[2]) for q in pts])
    k = np.cos(np.radians(P[:, 1].mean()))
    xy = np.c_[P[:, 0] * k, P[:, 1]] * 111.0
    cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(xy, axis=0).T))])
    drop, judged = np.ones(len(pts), bool), False
    for seq, secs in seq_list:
        S = [stops_ll.get((feed, sid)) for sid in seq]
        if any(v is None for v in S):
            continue
        S = np.array(S)
        Sxy = np.c_[S[:, 0] * k, S[:, 1]] * 111.0
        # each stop to a shape point, in order, minimising the total distance:
        # a stop at a loop's shared start and end is the start for the first
        # stop and the end for the last, which a nearest-point search cannot say
        D = np.hypot(xy[None, :, 0] - Sxy[:, None, 0], xy[None, :, 1] - Sxy[:, None, 1])
        if (D.min(axis=1) > 0.3).any():
            continue                # a stop off the shape; nothing to judge by
        C = D.copy()
        for i in range(1, len(C)):
            C[i] += np.minimum.accumulate(C[i - 1])
        at = [int(np.argmin(C[-1]))]
        for i in range(len(C) - 2, -1, -1):
            at.append(int(np.argmin(C[i][:at[-1] + 1])))
        at = at[::-1]
        mine = np.zeros(len(pts), bool)
        for (a, b), qa, qb, t in zip(zip(at, at[1:]), Sxy, Sxy[1:], secs):
            straight = math.dist(qa, qb)
            arc = cum[b] - cum[a]
            if (arc > EXCURSION_KM and arc > EXCURSION_RATIO * max(straight, 0.1)
                    and arc / (max(t, 60) / 3600) > EXCURSION_KMH):
                mine[a + 1:b] = True
        drop &= mine                # cut only what no trip on the shape serves
        judged = True
    if not judged or not drop.any():
        return pts
    return [(q[0], q[1], q[2], None) for q, d in zip(pts, drop) if not d]


IMPOSSIBLE_KMH = 400.0   # straight-line speed between two timed stops that no
                         # bus or train makes. A feed that wraps its times at
                         # midnight produces trips claiming 30 km in a minute,
                         # and those are dropped rather than drawn teleporting.


def impossible_hop(sts, feed, stops_ll):
    """Whether a trip's own timetable asks for an impossible speed between two
    consecutive timed stops more than 2 km apart."""
    for a, b in zip(sts, sts[1:]):
        pa, pb = stops_ll.get((feed, a[3])), stops_ll.get((feed, b[3]))
        if pa is None or pb is None:
            continue
        km = math.hypot((pb[1] - pa[1]) * 111.0, (pb[0] - pa[0]) * 92.0)
        if km > 2 and km / (max(b[1] - a[2], 60) / 3600) > IMPOSSIBLE_KMH:
            return True
    return False


def chain_block_trips(stop_times, trip_info, trip_block):
    """Keep a vehicle continuous across adjacent trips on the same shape."""
    blocks = defaultdict(list)
    for ti, sts in stop_times.items():
        service, block = trip_block[ti]
        if block and len(sts) >= 2:
            sts.sort()
            blocks[(service, block)].append(ti)

    chained = 0
    for group in blocks.values():
        group.sort(key=lambda ti: (stop_times[ti][0][1], ti))
        current = group[0]
        for ti in group[1:]:
            a, b = stop_times[current], stop_times[ti]
            if (trip_info[current] == trip_info[ti]
                    and a[0][3] != a[-1][3]
                    and b[0][3] != b[-1][3]
                    and a[-1][3] == b[0][3]
                    and a[-1][2] == b[0][1]):
                offset = a[-1][0] + 1 - b[1][0]
                a.extend((seq + offset, arr, dep, sid, measure, fixed)
                         for seq, arr, dep, sid, measure, fixed in b[1:])
                del stop_times[ti]
                chained += 1
            else:
                current = ti
    return chained


def route_key(feed, route_id):
    """The key every per-route table is read with: the feed and the route id
    up to its first "-". That drops the timetable number a feed appends to its
    route ids ("2-13201"), which changes when the feed is refreshed. Ids that
    differ only after a dash share a key, so one row covers all of them."""
    return (feed, (route_id or "").split("-")[0])


# Designations the sheet prints that the feed never says. Getting this wrong
# costs twice over: a rider sees a designation the map never prints, *and* the
# badges are the anchors, so the shape has nothing pinning it to its own drawn
# line and wanders onto whichever of the agency's lines runs nearest.
#
# Three cases. A route branded rather than numbered carries the brand nowhere in
# its GTFS. A whole agency can be designated by one symbol for the operator, with
# no route number printed anywhere. And a named route (a DASH) has prose in
# route_short_name, which route_label initialises its own way, often onto a code
# the sheet prints for some other route entirely, which is worse than landing on
# nothing. Only a designation read off the artwork can settle any of them.
#
# Both directions of a loop share one badge; the sheet draws them as one line.
MAP_LABELS = {
    ("foothill", "20707"): "SS",   # Silver Streak
    ("beachcities", "4815"): "BC",  # 109, LAX Transit Center / Palos Verdes Blvd
    ("beachcities", "4819"): "BC",  # 102, Redondo Beach Pier / Green Line
    ("burbank", "3162"): "BU",      # Pink Route
    ("burbank", "3163"): "BU",      # NoHo - Airport
    ("lacounty", "13050"): "TL",    # Avocado Heights/Bassett/West Valinda
    ("lacounty", "13051"): "TL",    # East Valinda
    ("lacounty", "13055"): "ES",    # Union Pacific/Salazar Park
    ("lacounty", "13056"): "ES",    # City Terrace/ELAC
    ("lacounty", "13057"): "ES",    # Whittier Blvd/Saybrook Park
    ("lacounty", "13058"): "SU",    # Sunshine Shuttle C
    ("lacounty", "13059"): "SU",    # Sunshine Shuttle A
    ("lacounty", "13060"): "SU",    # Sunshine Shuttle B
    ("lacounty", "13062"): "TL",    # Athens
    ("lacounty", "13063"): "TL",    # Baldwin Hills Parklands
    ("lacounty", "13065"): "TL",    # Florence-Firestone/Walnut Park
    ("lacounty", "13066"): "TL",    # King Medical Center
    ("lacounty", "13067"): "TL",    # Lennox
    ("lacounty", "13068"): "TL",    # Willowbrook A
    ("lacounty", "13315"): "TL",    # Willowbrook B
    ("ladot", "708"): "WM",         # DASH Wilmington, clockwise
    ("ladot", "710"): "WM",         # DASH Wilmington, counterclockwise
    ("ladot", "711"): "SP",         # DASH San Pedro
    ("ladot", "713"): "WT",         # DASH Watts, clockwise
    ("ladot", "714"): "WT",         # DASH Watts, counterclockwise
    ("ladot", "4867"): "BE",        # DASH Boyle Heights
    ("ladot", "4868"): "SC",        # DASH El Sereno/City Terrace
    ("ladot", "1757"): "SE",        # DASH Southeast, clockwise
    ("ladot", "1758"): "SE",        # DASH Southeast, counterclockwise
    ("ladot", "576"): "MT",         # DASH Midtown
    ("ladot", "573"): "CR",         # DASH Crenshaw, clockwise
    ("ladot", "589"): "CR",         # DASH Crenshaw, counter-clockwise
    ("ladot", "6768"): "PA",        # DASH Pacoima, clockwise
    ("ladot", "6770"): "PA",        # DASH Pacoima, counter-clockwise
    ("ladot", "801"): "PV",         # DASH Panorama City/Van Nuys, clockwise
    ("ladot", "804"): "PV",         # DASH Panorama City/Van Nuys, counterclockwise
    ("ladot", "798"): "NR",         # DASH Northridge
    ("ladot", "799"): "VS",         # DASH Van Nuys/Studio City, clockwise
    ("ladot", "800"): "VS",         # DASH Van Nuys/Studio City, counterclockwise
    ("ladot", "563"): "FA",         # DASH Fairfax
    ("ladot", "564"): "HW",         # DASH Hollywood, clockwise
    ("ladot", "603"): "HW",         # DASH Hollywood, counterclockwise
    ("ladot", "566"): "HE",         # DASH Highland Park/Eagle Rock
    ("ladot", "567"): "LC",         # DASH Lincoln Heights/Chinatown, clockwise
    ("ladot", "568"): "LC",         # DASH Lincoln Heights/Chinatown, counterclockwise
    ("ladot", "571"): "WK",         # DASH Wilshire Center/Koreatown, clockwise
    ("ladot", "572"): "WK",         # DASH Wilshire Center/Koreatown, counterclockwise
    ("ladot", "574"): "KE",         # DASH King East, clockwise
    ("ladot", "604"): "KE",         # DASH King East, counterclockwise
    ("ladot", "575"): "LS",         # DASH Leimert/Slauson, clockwise
    ("ladot", "605"): "LS",         # DASH Leimert/Slauson, counterclockwise
    ("ladot", "5819"): "NH",       # DASH North Hollywood, clockwise
    ("ladot", "5820"): "NH",       # DASH North Hollywood, counterclockwise
    ("ladot", "715"): "VM",        # DASH Vermont/Main, clockwise
    ("ladot", "716"): "VM",        # DASH Vermont/Main, counterclockwise
    ("ladot", "4869"): "PE",       # DASH Pico Union/Echo Park
}

# The symbol a municipal operator is printed under, where the sheet gives one
# code for the whole agency rather than one per route. Every route of the feed
# takes it, as label and as anchor, unless MAP_LABELS names the route. See
# SYMBOL_FEEDS.
AGENCY_SYMBOLS = {
    "alhambra": "AC", "arcadia": "AT", "artesia": "AR", "avta": "AV",
    "baldwinpark": "BP", "bellflower": "BF", "bellgardens": "BG", "calabasas": "CS",
    "cerritos": "CW", "commerce": "CC", "compton": "CR", "cudahy": "CT",
    "downey": "DL", "elmonte": "EM", "flyaway": "FA", "glendora": "GT",
    "huntingtonpark": "HP", "lacampana": "LC", "lawndale": "LW", "lynwood": "LY",
    "montereypark": "MP", "pvpta": "PV", "santaclarita": "SC", "sierramadre": "GC",
    "simivalley": "SV", "westcovina": "GW", "glendale": "GB", "westhollywood": "CL",
}

# Systems the filter shows under one checkbox: the operators the sheet lists
# in its "Municipal & Neighboring Bus Lines" legend.
FILTER_GROUPS = {
    "Municipal & Neighboring Bus Lines":
        sorted(set(AGENCY_SYMBOLS) | {"lacounty", "beachcities", "burbank", "pasadena"}),
}


# Feed routes whose paired short name is two drawn lines, not one line renamed
# along its length; those ship as two routes, split by badge. A pair left out
# keeps route_label's first half, which is what 14/37 wants: one line, badged
# 14 at one end and 37 at the other. Add a row only where no working is badged
# as both.
SPLIT_LABELS = {
    ("gtfs_bus", "236"): ("235", "236"),   # Balboa north / Rinaldi
    ("gtfs_bus", "242"): ("242", "243"),   # Tampa / Winnetka
    ("gtfs_bus", "260"): ("260", "261"),   # Imperial / Atlantic south
    ("gtfs_bus", "487"): ("487", "489"),   # San Gabriel / Rosemead
}
SPLIT_NEAR = 25.0   # px a badge may stand from a fitted shape and speak for it


def split_variants(parts, shapes):
    """Which paired designation each variant of a route is drawn as, given
    {shape id: fitted points}, or None where the badges don't separate it.

    A badge near every variant is on the trunk they share and says nothing; one
    near some of them names those."""
    trees = {s: cKDTree(np.asarray(densify([tuple(q) for q in p], 4.0), dtype=float))
             for s, p in shapes.items()}
    votes = {s: Counter() for s in shapes}
    for part in parts:
        for xy in badge_words("main").get(part, ()):
            near = [s for s, t in trees.items() if t.query(xy)[0] < SPLIT_NEAR]
            if not near or len(near) == len(shapes):
                continue
            for s in near:
                votes[s][part] += 1
    won = {}
    for s, c in votes.items():
        top = c.most_common(2)
        won[s] = top[0][0] if top and (len(top) == 1 or top[0][1] > top[1][1]) else None
    return won


def printed_on_map(token):
    """Whether the sheet prints this token anywhere, i.e. whether a rider
    could look a vehicle's label up."""
    return any(token in badge_words(r) for r in ("main", "inset"))


def route_label(short, long_name):
    """The designation a vehicle carries, kept to four characters.

    A paired short name is badged on the map as its parts: 14/37 is printed
    "14" here and "37" there, never "1437", so running the halves together
    labels every one of those buses with something no rider can find. Where a
    designation splits, prefer whichever form the map prints. That keeps
    14/37 as "14" while leaving Metrolink's IE-OC alone, since the sheet
    prints neither "IE" nor "IEOC" and the joined form at least reads as the
    line's name.

    A lettered working of a numbered route goes the same way: where the feed
    suffixes a number and the sheet draws one line under the bare number, the
    suffix costs twice over, exactly as a split designation does: a label no
    rider can find, and no badges to anchor the shape with."""
    s = (short or long_name or "?").strip()
    for pre in ("Metro ", "Metrolink "):
        if s.startswith(pre):
            s = s[len(pre):]
    if s.endswith(" Line"):
        s = s[:-5]
    tok = s.split()[0]
    stem = re.match(r"(\d+)[A-Za-z]+$", tok)
    if stem and not printed_on_map(tok) and printed_on_map(stem.group(1)):
        return stem.group(1)
    if len(tok) <= 4:
        return tok
    joined = tok.replace("-", "").replace("/", "")
    for part in re.split(r"[/-]", tok):
        if badge_like(part) and not printed_on_map(joined) and printed_on_map(part):
            return part
    if len(joined) <= 4:
        return joined
    words = [w for w in s.replace("-", " ").split() if w]
    return "".join(w[0] for w in words[:3]).upper() if len(words) > 1 else tok[:3].upper()


# ---- drawn-line masks & snapping ----------------------------------------
# Every agency's lines are drawn in a distinct color; snapping each route's
# warped shape onto its color mask puts vehicles exactly on the drawn lines.

_IMG = None, None

def map_image():
    global _IMG
    if _IMG[0] is None:
        im = np.asarray(Image.open("map.png").convert("RGB"), dtype=np.int32)
        keep = np.ones(im.shape[:2], dtype=bool)
        for x0, y0, x1, y1 in EXCLUDE:
            keep[y0:y1, x0:x1] = False
        _IMG = im, keep
    return _IMG

_TREES = {}
_BG = None

def bg_palette(k=12):
    """The map's dominant colors (background, freeways, parks, water...).
    A muted agency line color can sit within mask tolerance of one of these, so
    masks exclude pixels that match an infrastructure color better than the
    agency's own."""
    global _BG
    if _BG is None:
        im, keep = map_image()
        sub = im[::4, ::4][keep[::4, ::4]]
        codes = (sub[:, 0] >> 3) * 1024 + (sub[:, 1] >> 3) * 32 + (sub[:, 2] >> 3)
        vals, counts = np.unique(codes, return_counts=True)
        top = vals[np.argsort(counts)[-k:]]
        _BG = np.c_[top // 1024, (top // 32) % 32, top % 32] * 8 + 4
    return _BG

LABEL_HALO = 24     # px; how far a label's knockout reaches past its glyphs
LABEL_REACH = 28    # px; how far into a gap the artwork is worth recovering
FADE_MIN = 0.30     # faintest line-over-page blend still read as drawn line
FADE_MARGIN = 6.0   # how much better this agency's blend must fit than a rival's;
                    # under a knockout panel, scaled by the ink the panel leaves


def box_dilate(m, radius):
    """Binary dilation by a (2*radius+1)² box. Separable running sums, so the
    cost doesn't grow with the radius the way a flat structuring element does.
    These radii are tens of pixels across the whole sheet."""
    f = m.astype(np.float32)
    for axis in (0, 1):
        f = ndi.uniform_filter1d(f, 2 * radius + 1, axis=axis, mode="constant")
    return f > 0


_GLYPHS = {}


def glyphs(sub):
    """Pixels that look like label text: near-gray and dark enough. Keyed by
    region shape and cached: it costs a full-sheet dilation and is the same
    for every agency, with only the "not this agency's own color" part
    differing."""
    key = sub.shape
    if key not in _GLYPHS:
        mx, mn = sub.max(axis=2), sub.min(axis=2)
        _GLYPHS[key] = ndi.binary_dilation((mx - mn) < 26,
                                           np.ones((5, 5), bool)) & (mx < 215)
    return _GLYPHS[key]


_PANELS = None
PANEL_MAX = 1e5     # px²; above this a page-colored fill is the page, not a panel


def knockout_panels():
    """A mask of the page-colored panels the sheet lays over its own artwork.

    A place name set across the drawing gets one of these behind it, and what
    it covers survives at a fraction of its ink rather than at the ~40% a
    label's halo leaves. They are a few hundred small fills of the page's own
    color in the PDF, named by the fill color the page reads as rather than by
    a constant of ours. The page itself is the one fill of that color too big
    to be a panel. Without pymupdf there are no panels and the
    deep-knockback rule below simply never fires."""
    global _PANELS
    if _PANELS is None:
        im, _ = map_image()
        h, w = im.shape[:2]
        _PANELS = np.zeros((h, w), dtype=bool)
        try:
            import fitz
            page = fitz.open(PDF)[0]
            s = w / page.rect.width
            paper = np.asarray(bg_palette()[-1], dtype=float)
            fills = []
            for it in page.get_drawings():
                if it["type"] != "f" or it.get("fill") is None:
                    continue
                r = it["rect"]
                fills.append((tuple(c * 255 for c in it["fill"]),
                              (r.x0 * s, r.y0 * s, r.x1 * s, r.y1 * s)))
            if fills:
                page_fill = min(set(c for c, _ in fills),
                                key=lambda c: ((np.asarray(c) - paper) ** 2).sum())
                for fill, (x0, y0, x1, y1) in fills:
                    if fill != page_fill or (x1 - x0) * (y1 - y0) > PANEL_MAX:
                        continue
                    _PANELS[max(0, int(y0)):int(y1) + 1,
                            max(0, int(x0)):int(x1) + 1] = True
        except Exception as e:                      # missing pdf / pymupdf
            print(f"knockout panels unavailable: {e}")
    return _PANELS


def unfade(m, sub, d2a, tol, colors):
    """Re-add drawn-line pixels that a place-name label has dimmed.

    Labels sit on top of the artwork, and a color mask breaks wherever a name
    crosses a line. A long place name can knock a ~45 px hole in one, and the
    snap then locks onto whichever parallel street stays unbroken. But the label
    isn't painting the line out: under its halo the map knocks the artwork back
    toward the page, and a place name set over the artwork adds a page-colored
    panel that knocks it back further still, to a quarter or a third of the
    ink. The line is still there, just too pale for the mask's tolerance.

    So inside the halo, take a pixel that reads as this agency's color painted
    over the page at partial opacity: near the segment from the page color to
    the line color, and at least FADE_MIN of the way along it. Muted line
    colors dim into ordinary map grays, so, as in the mask itself, a pixel
    counts only when this agency's blend explains it better than any background
    or rival agency's does. Without that test a gray livery claims every light
    gray on the sheet. Under a knockout panel that margin has to be read
    against the ink that is left: every blend line converges on the page color,
    so where the panel leaves a third of the ink the distance between this
    agency's blend and a rival's shrinks with it, and a fixed margin in RGB
    units becomes impossible to meet however distinct the two colors are.
    Scaling it by the fade there asks the same separation of a pale stretch as
    of a solid one; outside the panels, where a halo leaves enough ink to
    judge, the margin stays absolute and the reading stays as strict as it was.
    Recovery stays within LABEL_REACH of real artwork, since the point is to
    close gaps in drawn lines, not to find new ones.

    Glyphs still interrupt what's recovered, but only by a stroke width at a
    time, which nearest-pixel snapping rides straight over. Bridging those too
    (a morphological closing kept where text is) was tried and removed: it
    cannot span a hole where the line turns its corner inside the label, and
    it pulls the line low: dilating the word into the mask hangs a word-sized
    blob of text off the underside of the street."""
    text = glyphs(sub) & (d2a > (tol * 1.6) ** 2)  # an agency's own gray line isn't a label
    bgs = bg_palette()
    paper = np.asarray(bgs[-1], dtype=float)   # densest color: the page itself
    ys, xs = np.nonzero(box_dilate(text, LABEL_HALO) & box_dilate(m, LABEL_REACH) & ~m)
    out = np.zeros_like(m)
    if not len(ys):
        return out
    P = sub[ys, xs].astype(float) - paper

    def fit(c):
        """(distance², fraction of the way to `c`) for the page→c blend line."""
        d = np.asarray(c, dtype=float) - paper
        a = np.clip((P @ d) / (d @ d), 0, 1)
        return ((P - a[:, None] * d) ** 2).sum(1), a

    own, own_a = np.full(len(P), np.inf), np.zeros(len(P))
    for c in colors:
        d2, a = fit(c)
        take = d2 < own
        own, own_a = np.where(take, d2, own), np.where(take, a, own_a)
    # One independent fit per rival color, min-reduced. This is the bulk of
    # the build's cost.
    # numpy drops the GIL for work this size, so threads give real parallelism
    # and, unlike splitting the pixels up, every fit sees the same arithmetic
    # it would have alone.
    rivals = [r for r in np.vstack([bgs, rival_palette()])
              if min(((np.asarray(c) - r) ** 2).sum() for c in colors) >= 24 * 24
              and ((r - paper) ** 2).sum() >= 24 * 24]   # not our color, not the page
    rival = np.full(len(P), np.inf)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for d2 in pool.map(lambda r: fit(r)[0], rivals):
            rival = np.minimum(rival, d2)
    margin = np.where(knockout_panels()[ys, xs], FADE_MARGIN * own_a, FADE_MARGIN)
    ok = ((own_a > FADE_MIN) & (own < (tol * 0.6) ** 2)
          & (np.sqrt(own) + margin < np.sqrt(rival)))
    out[ys[ok], xs[ok]] = True
    return out


MASK_CACHE = "scratch/mask-cache"


def art_stamp(*paths):
    """Cheap identity for the artwork a mask is read from: size and mtime of
    each file. Digesting the pixels would cost more than some of the masks."""
    out = []
    for p in paths:
        st = os.stat(p)
        out.append((p, st.st_size, st.st_mtime_ns))
    return out


_SCRIPTS = os.path.dirname(os.path.abspath(__file__))


def code_stamp(*fns):
    """Identity for the code that produces a mask, so editing any of it
    invalidates the cache by itself. Beats a version constant nobody remembers
    to bump, and unrelated edits elsewhere in this file don't disturb it.

    The code is `fns` and everything they reach: the source of every function
    or class in scripts/ they name, followed through what those name in turn,
    and the value of every upper-case module constant read along the way. A
    mask whose builder reads a constant or a table, such as FADE_MIN or
    LEGEND_SEEDS, is rebuilt when that value changes. Upper-case names that
    start with "_" are memo caches and are left out."""
    from build_cache import canonical
    parts, seen, todo = {}, set(), list(fns)
    while todo:
        f = inspect.unwrap(todo.pop())
        if id(f) in seen:
            continue
        seen.add(id(f))
        where = os.path.basename(inspect.getsourcefile(f))
        parts[(where, f.__qualname__)] = inspect.getsource(f)
        for fn in [f] if inspect.isfunction(f) else [
                m for m in vars(f).values() if inspect.isfunction(m)]:
            # A default bound to a constant is evaluated when the def runs,
            # so its name is not among those the function's code looks up.
            parts[(where, fn.__qualname__ + "()")] = canonical(
                (fn.__defaults__, fn.__kwdefaults__))
            g = fn.__globals__
            for name in _global_names(fn.__code__) & g.keys():
                if _in_scripts(g[name]):
                    todo.append(g[name])
                elif name.isupper() and not name.startswith("_"):
                    parts[(where, name)] = canonical(g[name])
    text = "".join(f"{where} {name}\n{part}\n" for (where, name), part in sorted(parts.items()))
    return hashlib.blake2b(text.encode(), digest_size=8).hexdigest()


def _global_names(code):
    """The names a code object looks up, including those of its nested
    functions and lambdas."""
    names = set(code.co_names)
    for c in code.co_consts:
        if inspect.iscode(c):
            names |= _global_names(c)
    return names


def _in_scripts(v):
    """Whether `v` is a function or class defined in scripts/."""
    v = inspect.unwrap(v)
    if not (inspect.isfunction(v) or inspect.isclass(v)):
        return False
    try:
        return os.path.dirname(os.path.abspath(inspect.getsourcefile(v))) == _SCRIPTS
    except TypeError:               # built in, so no source file
        return False


def cached_pixels(key, build):
    """Coordinates from `build()`, memoized on disk under a digest of `key`.

    The masks depend only on the artwork and the code that reads it, never on
    a GTFS feed, so they come out identical on every run. Rebuilding all 28 of
    them was ~80% of the build. Only the coordinate array is stored; the
    KD-tree is rebuilt from it in well under the time it takes to read one."""
    from build_cache import library_versions
    key = (library_versions(), key)
    h = hashlib.blake2b(repr(key).encode(), digest_size=16).hexdigest()
    path = f"{MASK_CACHE}/{h}.npy"
    if os.path.exists(path):
        try:
            return np.load(path)
        except Exception:
            pass                               # truncated or stale format
    pts = build()
    os.makedirs(MASK_CACHE, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "wb") as f:                 # a handle, or np.save would
        np.save(f, pts)                        # append .npy to the temp name
    os.replace(tmp, path)                      # atomic, so a killed build can't
    return pts                                 # leave a half-written entry


def mask_tree(colors, tol=38.0, region="main"):
    """KD-tree over map pixels within tol of ANY of the given colors and
    closer to one of them than to any dominant background color. region
    "main" is the map outside EXCLUDE; "inset" is the DTLA inset frame
    (minus its legend), which the main masks deliberately exclude.

    Everything is computed on the region's bounding box rather than the whole
    sheet: the inset is 2% of the map's area and there is one mask per agency
    color per shape, so full-image passes dominated the build."""
    key = (tuple(map(tuple, colors)), tol, region)
    if key not in _TREES:
        pts = cached_pixels(
            ("mask", key, art_stamp("map.png", PDF), EXCLUDE,
             code_stamp(mask_pixels, unfade, knockout_panels, box_dilate,
                        bg_palette, rival_palette)),
            lambda: mask_pixels(colors, tol, region))
        _TREES[key] = cKDTree(pts) if len(pts) > 300 else None
    return _TREES[key]


STATION_MIN_AREA = 120     # px at MASK_LEVEL; a plain circle is about 220
STATION_RING_DARK = 0.5    # fraction of a marker's border that must be stroke


def station_markers(level=MASK_LEVEL):
    """Centres of the station markers the map draws, as an Nx3 array of
    (x, y, area) in map pixels.

    A station is a white shape with a black stroke: usually a circle, a pair
    of conjoined circles where lines meet, an oblong where more do, and odder
    oblongs again inside the Downtown panel. All of them share the same two
    properties, so the shape itself needn't be classified: the fill is pure
    white where the page around it is cream, and the border is stroke. Nothing
    else on the sheet is both at this size: label halos are white but
    unstroked, and a freeway shield is stroked but nowhere near a rail line,
    which is what the caller matches against."""
    def build():
        band = []
        for r in range(tile_rows(level)):
            band.append(np.hstack([
                np.asarray(Image.open(f"{TILES}/{level}/{c}_{r}.webp").convert("RGB"))
                for c in range(tile_cols(level))]))
        im = np.vstack(band).astype(np.int16)
        white, dark = im.min(2) >= 244, im.max(2) <= 90
        lab, n = ndi.label(white)
        areas = ndi.sum(white, lab, range(1, n + 1))
        big = np.nonzero(areas >= STATION_MIN_AREA)[0] + 1
        if not len(big):
            return np.zeros((0, 3))
        boxes = ndi.find_objects(lab)
        cy, cx = np.array(ndi.center_of_mass(white, lab, big)).T
        out = []
        for k, idx in enumerate(big):
            ys, xs = boxes[idx - 1]
            sub = lab[max(0, ys.start - 4):ys.stop + 4, max(0, xs.start - 4):xs.stop + 4] == idx
            d = dark[max(0, ys.start - 4):ys.stop + 4, max(0, xs.start - 4):xs.stop + 4]
            ring = ndi.binary_dilation(sub, np.ones((5, 5), bool)) & ~sub
            if ring.any() and d[ring].mean() >= STATION_RING_DARK:
                out.append((cx[k] / level, cy[k] / level, areas[idx - 1] / level ** 2))
        return np.array(out) if out else np.zeros((0, 3))
    return cached_pixels(("stations", level, STATION_MIN_AREA, STATION_RING_DARK,
                          art_stamp(f"{TILES}/{level}/0_0.webp"),
                          code_stamp(station_markers)), build)


_MARKER_TREE = []


def marker_tree():
    """station_markers() as a KD-tree, or None where the sheet drew none."""
    global _MARKER_TREE
    if _MARKER_TREE == []:
        M = station_markers()
        _MARKER_TREE = cKDTree(M[:, :2]) if len(M) else None
    return _MARKER_TREE


def tile_cols(level):
    n = 0
    while os.path.exists(f"{TILES}/{level}/{n}_0.webp"):
        n += 1
    return n


def tile_rows(level):
    n = 0
    while os.path.exists(f"{TILES}/{level}/0_{n}.webp"):
        n += 1
    return n


def tile_tree(colors, tol, level=MASK_LEVEL):
    """KD-tree of pixels matching `colors` read off the tile pyramid, in map
    pixels. For artwork whose printed color map.png's downscale destroys."""
    key = (tuple(map(tuple, colors)), tol, level)
    if key not in _TREES:
        pts = cached_pixels(
            ("tile", key, EXCLUDE, art_stamp(f"{TILES}/{level}/0_0.webp"),
             code_stamp(tile_scan)),
            lambda: tile_scan(colors, level, tol))
        _TREES[key] = cKDTree(pts[:, :2] / level) if len(pts) > 300 else None
    return _TREES[key]


def tile_region(box, level=MASK_LEVEL):
    """The tile pyramid over a map-px box, as an HxWx3 array at `level`."""
    x0, y0, x1, y1 = (int(v * level) for v in box)
    out = np.zeros((y1 - y0, x1 - x0, 3), dtype=np.int32)
    for ty in range(y0 // TILE, (y1 - 1) // TILE + 1):
        for tx in range(x0 // TILE, (x1 - 1) // TILE + 1):
            path = f"{TILES}/{level}/{tx}_{ty}.webp"
            if not os.path.exists(path):
                continue
            im = np.asarray(Image.open(path).convert("RGB"))
            ax0, ay0 = max(x0, tx * TILE), max(y0, ty * TILE)
            ax1, ay1 = min(x1, (tx + 1) * TILE), min(y1, (ty + 1) * TILE)
            out[ay0 - y0:ay1 - y0, ax0 - x0:ax1 - x0] = \
                im[ay0 - ty * TILE:ay1 - ty * TILE, ax0 - tx * TILE:ax1 - tx * TILE]
    return out


_INSET_TREES = {}

# A route chip printed inside a station's label plate is filled with the line's
# own colour, so no colour mask can tell it from the line. In the magnified
# call-out it is a solid disc of that colour sitting a few tens of px off the
# ribbon, near enough to capture a shape whose warp passes closer to it than to
# the line, so a route dives into its own chip and comes back out. A drawn line
# is longer than a chip is wide whichever way it runs, though: every ribbon
# component in the panel spans at least 19 map px along its length while the
# chips all measure 8-9 square. So
# a component that fits inside a chip's own footprint in both axes is not a line.
INSET_CHIP_SPAN = 12.0     # map px


def inset_tile_tree(colors, tol=MASK_TOL, level=MASK_LEVEL):
    """A mask of the Downtown call-out read off the tile pyramid, where the
    printed color is faithful, rather than off map.png's blend of it.

    Rail on the main map has always been masked this way. The call-out was not,
    and it is where it matters most, because the panel is the one place the
    sheet redraws every downtown line at a legible size, so a line that misses
    its mask there misses it in the only view that shows the difference.
    The 4096 px reduction shifts a printed colour far enough that a line can
    land exactly on the rail tolerance and match not one pixel of itself in the
    whole panel, keeping its raw warp and cutting diagonally across the blocks
    it is drawn along. On the pyramid the same colour sits 0.0 from its own.

    The scan is the call-out only, which `tile_tree` cannot do: EXCLUDE cuts
    this rectangle out of the sheet, being a redrawing of a network drawn
    elsewhere on it, and every other caller wants that."""
    key = (tuple(map(tuple, colors)), tol, level)
    if key not in _INSET_TREES:
        def build():
            band = tile_region(INSET_RECT, level)
            d2 = np.full(band.shape[:2], np.inf, dtype=float)
            for rgb in colors:
                d2 = np.minimum(d2, ((band - np.array(rgb)) ** 2).sum(2))
            m = d2 < tol * tol
            lx0, ly0, lx1, ly1 = INSET_LEGEND    # the panel's own key, not route
            m[(ly0 - INSET_RECT[1]) * level:(ly1 - INSET_RECT[1]) * level,
              (lx0 - INSET_RECT[0]) * level:(lx1 - INSET_RECT[0]) * level] = False
            lab, n = ndi.label(m)
            span = INSET_CHIP_SPAN * level
            for k, (ys, xs) in enumerate(ndi.find_objects(lab), 1):
                if max(ys.stop - ys.start, xs.stop - xs.start) < span:
                    m[ys, xs] &= lab[ys, xs] != k      # a chip, not a line
            ys, xs = np.nonzero(m)
            return np.c_[xs / level + INSET_RECT[0], ys / level + INSET_RECT[1]]
        P = cached_pixels(
            ("inset-tile", key, INSET_RECT, INSET_LEGEND,
             art_stamp(f"{TILES}/{level}/0_0.webp"),
             code_stamp(inset_tile_tree, tile_region)), build)
        _INSET_TREES[key] = cKDTree(P) if len(P) > 300 else None
    return _INSET_TREES[key]


def mask_pixels(colors, tol, region):
    """Coordinates of every pixel the mask covers, as an Nx2 array."""
    im, keep_full = map_image()
    if region == "inset":
        x0, y0, x1, y1 = INSET_RECT
        keep = np.ones((y1 - y0, x1 - x0), dtype=bool)
        lx0, ly0, lx1, ly1 = INSET_LEGEND
        keep[ly0 - y0:ly1 - y0, lx0 - x0:lx1 - x0] = False  # sample artwork
    else:
        x0, y0 = 0, 0
        y1, x1 = keep_full.shape
        keep = keep_full
    sub = im[y0:y1, x0:x1]
    d2a = np.full(keep.shape, np.inf)
    for rgb in colors:
        d2a = np.minimum(d2a, ((sub - np.array(rgb)) ** 2).sum(axis=2))
    m = d2a < tol * tol
    # The background test only matters where the color test already passed, so
    # run it on those pixels rather than the sheet: a few hundred thousand
    # instead of 17 million, and identical either way.
    ys, xs = np.nonzero(m)
    if len(ys):
        P, dc = sub[ys, xs], d2a[ys, xs]
        ok = np.ones(len(ys), dtype=bool)
        for bg in bg_palette():
            if min(((np.array(c) - bg) ** 2).sum() for c in colors) < 24 * 24:
                continue                   # bg IS this agency's color; keep
            ok &= dc < ((P - bg) ** 2).sum(1)
        m[ys[~ok], xs[~ok]] = False
    # after the background filter: line dimmed under a label reads as page
    # color, which every background test above would reject
    m = m | unfade(m, sub, d2a, tol, colors)
    ys, xs = np.nonzero(m & keep)
    return np.c_[xs + x0, ys + y0]

# Metro's drawn line colors (sampled from the map)
ORANGE = (217, 129, 83)     # Metro Local/Rapid orange
RAPID_RED = (180, 51, 61)   # 720/754/761
BUSWAY_GRAY = "969CA0"      # J Line 910/950 freeway busway ribbon
JLINE_GRAY = (173, 184, 191)     # that ribbon as the PDF strokes it (see JLINE_INK)
BUSWAY_ORANGE = (243, 123, 33)   # G Line busway ribbon, as printed on the sheet
BUSWAY_TOL = 30.0
# The busway holds that one ribbon and nothing else, so the snap can reach much
# further than it dares on the shared orange, and can follow the line closely
# instead of smoothing whole stretches together.
BUSWAY_CAPS = (100.0, 50.0, 25.0, 12.0)
BUSWAY_WIN = 9

# Drawn colors for feeds whose lines can't be color-masked, sampled from the
# map, so vehicle sprites still match the artwork they ride on.
DRAWN_COLORS = {
    # Plain gray, the same as the street art. Re-read once the shapes were
    # snapped onto that art: it had been sampled at (204,193,184) and the
    # sprites came out visibly paler than the lines they ride on. A line two or
    # three px wide is mostly edge, so anything that averages across its width,
    # or takes the dominant cluster, which for a gray line is the palest blend
    # rather than the fill, reads the page as much as the ink. Measured along
    # the snapped paths and taken across the line rather than along it, the
    # printed gray is this, and a direct profile of the drawn corridor at
    # (2225,1348) agrees: (160,160,151) to (185,178,172).
    "pasadena": (172, 171, 161),
    "metrolink": (120, 124, 126),  # crosshatched railroad gray
}

# ---- the street grid, for the one agency that has no line of its own ----
#
# Pasadena Transit has no livery at all: the sheet prints "PT" beside the street
# the route runs on and the line under that label *is* the street. For any other
# agency that would be fatal; here it isn't, because a PT bus runs on those
# streets. The grid is the right thing to snap to and the only question is which
# street of it. The warp answers that nearly everywhere (median 3 px, i.e. on
# the correct street and a line-width off it). The fault is in the
# excursions, where it drifts into the white between two streets for a few
# hundred px, and a short reach closes those without ever choosing a street.
#
# A grid runs both ways at once, and that is the difficulty: a route crossing it
# is *on* ink at every intersection. A run parallel to its own street but a few
# px off it touches ink only at the crossings, which contribute a displacement of
# zero and, smoothed over the 61-point window, outvote every point that wants to
# move. Widening the cap does nothing, because reach was never the problem. The
# problem is a north-south street claiming a point travelling east-west.
#
# So the ink is binned by the direction it runs, and a point may only be claimed
# by ink going roughly its own way. For a coloured livery this would be pointless;
# for the grid it is what makes the mask usable.
DIR_BINS = 6                # 30 deg apart; a line has no sense, so 0..180
DIR_SLACK = 1               # bins either side: accept within ~45 deg


# The street layer, taken from the PDF's strokes rather than from the raster.
#
# A raster mask cannot be used for this one. Every other agency's mask is keyed
# on a colour only that agency's lines are drawn in, so stray lettering inside
# the tolerance is a rim of speckle that solid_pixels() deals with. The street
# gray has no such luck: the sheet sets its labels in a gray of the same hue, and
# a word's antialiased strokes are indistinguishable from a one-px street. No
# luminance band separates them, and no direction test can either, since a
# horizontal word is horizontal.
#
# get_drawings() returns strokes, and text is not a stroke. It also gives the
# direction exactly, from the segment itself, rather than estimated off a raster.
STREET_STROKES = [(0.604, 0.561, 0.579), (0.61, 0.563, 0.583)]
STREET_STEP = 2.0          # px between sampled points along a stroke


def street_ink(step=STREET_STEP):
    """Points along every street stroke, as (x, y, direction bin): Nx3."""
    def build():
        try:
            import fitz
        except Exception as e:
            print(f"PDF ink extraction unavailable: {e}")
            return np.zeros((0, 3))
        page = fitz.open(PDF)[0]
        s = map_image()[0].shape[1] / page.rect.width
        out = []
        for it in page.get_drawings():
            c = it.get("color")
            if c is None or not any(sum((a - b) ** 2 for a, b in zip(c, k)) < 1e-4
                                    for k in STREET_STROKES):
                continue
            runs = []
            for seg in it["items"]:
                if seg[0] == "l":
                    runs.append([(seg[1].x * s, seg[1].y * s),
                                 (seg[2].x * s, seg[2].y * s)])
                elif seg[0] == "c":
                    p = [np.array([q.x * s, q.y * s]) for q in seg[1:5]]
                    t = np.linspace(0, 1, 12)[:, None]
                    b = ((1 - t) ** 3 * p[0] + 3 * (1 - t) ** 2 * t * p[1]
                         + 3 * (1 - t) * t ** 2 * p[2] + t ** 3 * p[3])
                    runs.append([tuple(q) for q in b])
            for r in runs:
                if len(r) < 2:
                    continue
                q = np.asarray(densify(r, step), dtype=float)
                if len(q) < 2:
                    continue
                d = np.gradient(q, axis=0)
                a = np.mod(np.arctan2(d[:, 1], d[:, 0]), np.pi)
                bins = np.minimum((a / (np.pi / DIR_BINS)).astype(np.int64),
                                  DIR_BINS - 1)
                out.append(np.c_[q, bins])
        if not out:
            return np.zeros((0, 3))
        P = np.vstack(out)
        keep = map_image()[1]
        h, w = keep.shape
        P = P[(P[:, 0] >= 0) & (P[:, 0] < w) & (P[:, 1] >= 0) & (P[:, 1] < h)]
        P = P[keep[P[:, 1].astype(int), P[:, 0].astype(int)]]
        return P[~inside_callout(P[:, :2])]

    return cached_pixels(
        ("street-ink", tuple(map(tuple, STREET_STROKES)), step, DIR_BINS,
         art_stamp(PDF), EXCLUDE, CALLOUT,
         code_stamp(street_ink, densify, inside_callout)),
        build)


class DirectionalTree:
    """A KD-tree that will only match ink running the same way as the line.

    Stands in for a cKDTree everywhere snap_coherent uses one: `.data`, and a
    `.query` that takes the polyline in order, which is what lets it know the
    heading at all, since the points arrive along the line rather than as a bag.
    `.plain` is the undirected tree, for solid_pixels."""

    def __init__(self, xyb):
        self.data = np.ascontiguousarray(xyb[:, :2], dtype=float)
        self.plain = cKDTree(self.data)
        bins = xyb[:, 2].astype(int)
        self._idx = [np.nonzero(bins == b)[0] for b in range(DIR_BINS)]
        self._trees = [cKDTree(self.data[i]) if len(i) else None
                       for i in self._idx]

    def query(self, P):
        P = np.asarray(P, dtype=float)
        step = np.gradient(P, axis=0)
        ang = np.mod(np.arctan2(step[:, 1], step[:, 0]), np.pi)
        pb = np.minimum((ang / (np.pi / DIR_BINS)).astype(np.int64), DIR_BINS - 1)
        best_d = np.full(len(P), np.inf)
        best_j = np.zeros(len(P), dtype=np.int64)
        for b in range(DIR_BINS):
            sel = np.nonzero(pb == b)[0]
            if not len(sel):
                continue
            for o in range(-DIR_SLACK, DIR_SLACK + 1):
                nb = (b + o) % DIR_BINS
                t = self._trees[nb]
                if t is None:
                    continue
                d, j = t.query(P[sel])
                win = d < best_d[sel]
                best_d[sel[win]] = d[win]
                best_j[sel[win]] = self._idx[nb][j[win]]
        return best_d, best_j


def street_tree():
    key = ("street-ink", tuple(map(tuple, STREET_STROKES)), DIR_BINS, STREET_STEP)
    if key not in _TREES:
        xyb = street_ink()
        _TREES[key] = DirectionalTree(xyb) if len(xyb) > 300 else None
    return _TREES[key]


# Short, because the grid is dense and a long reach would let a stretch hop to
# the next street over. The excursions this closes run 15-30 px against a 3 px
# median, and the coherent field does most of the work: the points either side of
# an excursion are already on the right street and hold it there. 34 is wide
# enough to reach a street the warp sits ~28 px off and still too short to reach
# past it to the next one.
STREET_CAPS = (34.0, 20.0, 10.0)

# Feeds with no drawn line of their own, snapped to the grid instead. Metrolink
# is deliberately not here: it has a livery (a crosshatched railroad gray) and
# its own anchors in the names the sheet writes along each track.
STREET_SNAP = {"pasadena"}

# Per-agency drawn-line color seeds, sampled from the map's legend swatches.
# Thin dashes sample washed-out, so each seed is refined against pixels found
# along the agency's actual routes before masking. Pasadena Transit's color is
# plain gray (identical to street art), so it keeps the polynomial warp.
# Badge fill colors that differ from the drawn line color: used only for anchor
# detection (the words sit on light chips), never for line snapping.
#
# An agency needs an entry here when its chips are its legend ink saturated while
# its lines are that ink laid thin over a cream page. The two can be further
# apart than the chip is from a rival agency's colour, so the gate that asks
# which agency best explains a chip answers with the rival and throws out every
# badge the agency has, leaving the whole network unanchored.
BADGE_FILLS = {
    "foothill": (118, 140, 120),
    "longbeach": (126, 33, 58),
    "ladot": (105, 103, 55),
}

LEGEND_SEEDS = {
    "culvercity": [(215, 215, 157)],
    "gtrans": [(198, 165, 188)],
    "ladot": [(175, 170, 141), (154, 150, 117)],   # DASH + Commuter Express olives
    "longbeach": [(136, 88, 92), (98, 38, 53)],
    "bigbluebus": [(143, 135, 136)],
    "foothill": [(62, 100, 78)],    # dark evergreen lines; legend swatch too pale
    "montebello": [(172, 186, 153)],
    "torrance": [(137, 139, 174)],
    "burbank": [(132, 168, 155)],
    "beachcities": [(62, 100, 78)],
    "norwalk": [(168, 208, 208)],
}

# The operators the sheet symbolises by *agency* rather than by route, and so
# the ones that snap on their legend ink rather than on a colour mask. None has
# a route number printed anywhere: one code beside every line the operator
# runs, set as plain text rather than on a chip, so the mask's presence test (the
# agency's own pixels *under* the word) finds only antialiased glyph strokes and
# rejects them, leaving the agency with no anchors at all. The legend strokes
# answer both halves: they are where the line is, and distance to them is a test
# a word standing beside a line can pass. See `route_anchors`'s `near`.
#
# Most of these inks are shared with a larger operator's colour, so the tree a
# route snaps on holds other agencies' lines too. The anchors and the snap's
# short reach keep a route on its own.
SYMBOL_FEEDS = {"beachcities", "burbank"} | set(AGENCY_SYMBOLS) | {"lacounty"}

# Which route each of those symbols stands for, where the sheet's own answer is
# "the operator" and the routes cannot be told apart any other way.
#
# One code for the whole agency makes every one of its words a candidate anchor
# for every one of its routes, and `branch_anchors` divides them by distance: a
# word speaks for whichever variant passes nearest it. That holds only while the
# warp is nearer the truth than the routes are to each other. Where it isn't, the
# distances come out backwards and one route is fitted bodily onto the other's
# drawing, so the assignment is made by hand instead.
#
# A route listed here takes exactly the words listed for it and nothing else; one
# left out is divided by `branch_anchors` as before. An agency whose routes run
# further apart than the warp is wrong does not need an entry.
SYMBOL_OWNERS = {
    ("burbank", "3162"): [(1425.4, 1431.8)],                    # Pink Route
    ("burbank", "3163"): [(1368.0, 1369.2), (1407.0, 1303.2)],  # Orange Route
}
SYMBOL_OWNER_NEAR = 6.0   # px a listed point may stand from the word it names

# Each agency's line as the sheet's own legend swatch strokes it, straight off
# the PDF. Where an agency's seed can't be refined against the artwork these
# say where its ink is, so the reading can be taken on the drawn line itself.
# A swatch is not always that ink. Where the sheet strokes one in a different
# tint the value has to be read off a drawn line instead, since pdf_ink matches
# a colour exactly.
LEGEND_INK = {
    "bigbluebus": (0.604, 0.5608, 0.5794),
    "culvercity": (0.8051, 0.8047, 0.4456),
    "gtrans": (0.7995, 0.5765, 0.74),
    "longbeach": (0.4995, 0.1196, 0.2324),
    "foothill": (0.1677, 0.4166, 0.3111),
    "beachcities": (0.1677, 0.4166, 0.3111),   # one swatch serves both
    "montebello": (0.6295, 0.7205, 0.5582),
    "norwalk": (0.5768, 0.8258, 0.8628),
    "torrance": (0.4859, 0.5034, 0.7086),
    "burbank": (0.2691, 0.5799, 0.5177),
    "alhambra": (0.6098, 0.5633, 0.5832),
    "arcadia": (0.3941, 0.773, 0.7071),
    "artesia": (0.8051, 0.8047, 0.4456),
    "avta": (0.3941, 0.773, 0.7071),
    "baldwinpark": (0.8051, 0.8047, 0.4456),
    "bellflower": (0.1677, 0.4166, 0.3111),
    "bellgardens": (0.4859, 0.5034, 0.7086),
    "calabasas": (0.6031, 0.5597, 0.5794),
    "cerritos": (0.4859, 0.5034, 0.7086),
    "commerce": (0.4995, 0.1196, 0.2324),
    "compton": (0.8051, 0.8047, 0.4456),
    "cudahy": (0.3941, 0.773, 0.7071),
    "downey": (0.604, 0.5608, 0.5794),
    "elmonte": (0.7995, 0.5765, 0.74),
    "flyaway": (0.7995, 0.5765, 0.74),
    "glendora": (0.4995, 0.1196, 0.2324),
    "huntingtonpark": (0.604, 0.5608, 0.5794),
    "lacampana": (0.8051, 0.8047, 0.4456),
    "lacounty": (0.604, 0.5608, 0.5794),
    "lawndale": (0.6284, 0.7163, 0.5526),
    "lynwood": (0.1677, 0.4166, 0.3111),
    "montereypark": (0.3941, 0.773, 0.7071),
    "pvpta": (0.604, 0.5608, 0.5794),
    "santaclarita": (0.4859, 0.5034, 0.7086),
    "sierramadre": (0.8051, 0.8047, 0.4456),
    "simivalley": (0.1677, 0.4166, 0.3111),
    "westcovina": (0.7995, 0.5765, 0.74),
    "glendale": (0.8051, 0.8047, 0.4456),
    "westhollywood": (0.2691, 0.5799, 0.5177),
}

# A symbol drawn in a different ink from the rest of its feed. The County's
# feed runs three services the sheet symbolises apart, and Sunshine Shuttle is
# drawn in yellow where El Sol and The Link are gray.
SYMBOL_INK = {
    ("lacounty", "SU"): (0.8051, 0.8047, 0.4456),
}


def symbol_ink(feed, label):
    """The stroke colour a symbol feed's route is drawn in."""
    return SYMBOL_INK.get((feed, label), LEGEND_INK[feed])

# Agencies that snap onto those strokes rather than onto their colour mask, the
# way Metro and LADOT do: the mask still supplies the anchors, since a badge is
# a chip filled with the line colour and not a stroke of it, but the line the
# shape is pulled onto is the drawing itself.
#
# Montebello is here because a colour mask cannot hold its sage at all. The
# corridors two or three routes share are drawn thick and mask solidly; the
# stretches one route runs alone are drawn thin, and at 4096 px a thin sage line
# is a blend with the cream page, leaving 35% of the agency's strokes with no
# mask pixel on them. What *is* in the mask is the sheet's grey street lettering, blending
# into range from the other side, so a badge-to-badge walk bridges along the
# words onto whatever thick corridor they reach.
#
# Long Beach's answer, naming the thin stroke as a second seed, is no use here:
# its thin lines have a dark core to name and Montebello's have none. The
# missed readings smear pale with no cluster in them, and a seed wide enough to
# cover the strokes takes the page with it (167k mask pixels to 977k).
#
# Foothill's evergreen has the same shape of fault over less of the network: its
# shared corridors mask solidly and the stretches one route runs alone thin out
# into the page, so the mask breaks in the middle of a drawn line with no label
# over it to blame, and a break is where a snap leaves for whichever parallel
# corridor is unbroken. The cost of the strokes is that they are centrelines
# with nothing either side, so where a warp runs between two of the agency's
# own corridors nothing widens the near one's pull. The pin and the overrides
# below settle the few junctions where that decides the wrong way.
#
# Norwalk's light blue thins out the same way. What drops it is the mask's
# background filter rather than the tolerance: blended toward the page it reads
# nearer the blue the sheet fills its rivers with than its own colour, 22
# against 28.
#
# The PDF has the same lines as vectors, thin and thick alike, complete under
# every label painted over them and with no chips or lettering in them at all.
# drift_check measures these agencies on those strokes for the same reason.
INK_SNAP = {"montebello", "bigbluebus", "foothill", "norwalk",
            "culvercity", "longbeach"}


def refine_color(shape_pts, seed, r2=55 * 55, need=250):
    """Median of pixels along the shapes that are close to the seed color.
    Pixels that match a dominant background color better than the seed are
    dropped: street gray sits within sampling range of the muted agency seeds
    and would drag the median gray (Montebello's sage came out gray)."""
    im, keep = map_image()
    h, w = keep.shape
    seed = np.array(seed)
    bgs = [b for b in bg_palette() if ((b - seed) ** 2).sum() > 24 * 24]
    samples = []
    for pts in shape_pts[:20]:
        for x, y in densify(pts, 10.0):
            xi, yi = int(x), int(y)
            if not (1 <= xi < w - 1 and 1 <= yi < h - 1) or not keep[yi, xi]:
                continue
            for dx, dy in ((0, 0), (2, 0), (-2, 0), (0, 2), (0, -2)):
                c = im[yi + dy, xi + dx]
                d2s = ((c - seed) ** 2).sum()
                if d2s < r2 and all(((c - b) ** 2).sum() > d2s for b in bgs):
                    samples.append(c)
    if len(samples) < need:
        return None
    return tuple(np.median(samples, axis=0).astype(int).tolist())


def stroke_color(feed):
    """What map.png makes of `feed`'s drawn line, read on the sheet's own
    strokes rather than along a route.

    `refine_color` samples along the warp, which asks the warp to be on the
    line already. That holds for most of the municipal agencies and fails for
    exactly the two that need it most. Beach Cities Transit is drawn twice, up
    the coast and out to LAX, and its warp is far enough off both that a
    correct seed still comes back gray, because the samples are the street art
    it is lying over rather than its own evergreen. BurbankBus is drawn barely at all: 1144
    stroke points on the whole sheet, and two shapes to sample along, which
    cannot reach the 250 samples a refinement needs however well aimed.

    The legend says which ink is whose, so there is somewhere better to look:
    the strokes themselves. The dominant cluster of what sits on them is the
    line's own fill. A median across a 1-2 px line at 4096 px is half page,
    the reading `drawn_color` describes, and this needs no route to be right
    about anything. Returns None where the sheet strokes too little of the
    agency to read."""
    rgb = LEGEND_INK.get(feed)
    if rgb is None:
        return None
    P = pdf_ink([rgb]).astype(int)
    im, keep = map_image()
    h, w = keep.shape
    P = P[(P[:, 0] >= 0) & (P[:, 0] < w) & (P[:, 1] >= 0) & (P[:, 1] < h)]
    if len(P) < 200:
        return None
    px = im[P[:, 1], P[:, 0]].astype(int)
    bins = (px // 12) @ np.array([10000, 100, 1])
    vals, counts = np.unique(bins, return_counts=True)
    return tuple(np.median(px[bins == vals[counts.argmax()]], axis=0)
                 .astype(int).tolist())


SPRITE_LEVEL = 2      # tile pyramid level the sprite colors are read from
HUE_TOL = 30.0        # deg a sampled pixel may differ from the seed's hue
_TILES = {}


def tile_pixel(x, y, level=SPRITE_LEVEL):
    """Color at map pixel (x, y) read off the tile pyramid, or None off-sheet.
    Tiles are cached as uint8; a route touches only a hundred or so."""
    tx, ty = int(x * level), int(y * level)
    key = (level, tx // TILE, ty // TILE)
    im = _TILES.get(key)
    if im is None:
        path = f"{TILES}/{level}/{key[1]}_{key[2]}.webp"
        if not os.path.exists(path):
            return None
        im = _TILES[key] = np.asarray(Image.open(path).convert("RGB"))
    return im[ty % TILE, tx % TILE].astype(np.int32)


def tile_patch(cx, cy, r, level=SPRITE_LEVEL):
    """The pixels of a (2r+1) map-px square around (cx, cy), off the tile
    pyramid, as an Nx3 array, or None where the pyramid doesn't cover it.
    Spans tile boundaries; the tiles it touches join `tile_pixel`'s cache."""
    x0, y0 = int((cx - r) * level), int((cy - r) * level)
    x1, y1 = int((cx + r) * level) + 1, int((cy + r) * level) + 1
    if x0 < 0 or y0 < 0:
        return None
    out = []
    for ty in range(y0 // TILE, (y1 - 1) // TILE + 1):
        for tx in range(x0 // TILE, (x1 - 1) // TILE + 1):
            key = (level, tx, ty)
            im = _TILES.get(key)
            if im is None:
                path = f"{TILES}/{level}/{tx}_{ty}.webp"
                if not os.path.exists(path):
                    return None
                im = _TILES[key] = np.asarray(Image.open(path).convert("RGB"))
            ax0, ay0 = max(x0, tx * TILE), max(y0, ty * TILE)
            ax1, ay1 = min(x1, (tx + 1) * TILE), min(y1, (ty + 1) * TILE)
            if ax1 <= ax0 or ay1 <= ay0:
                continue
            out.append(im[ay0 - ty * TILE:ay1 - ty * TILE,
                          ax0 - tx * TILE:ax1 - tx * TILE].reshape(-1, 3))
    return np.vstack(out).astype(int) if out else None


def drawn_color(shape_pts, seed, r2=55 * 55, need=250, level=SPRITE_LEVEL):
    """The color the map prints this agency's lines in, for its vehicle sprites.

    Read off the tile pyramid rather than map.png, and taken as the dominant
    color cluster rather than a median. map.png is a 4096 px reduction of a 47"
    sheet, so a thin drawn line is mostly edge there and averaging its blend
    with the page desaturates it: Foothill's evergreen came out (77,102,85), a
    gray-green, against the (54,103,77) actually printed. The dominant cluster
    recovers the line's own fill, the same way badge_line_color recovers a
    chip's, and every agency ends up at least as saturated as before.

    Pixels better explained by a dominant background color are dropped, as in
    refine_color. Where the seed is a colored line rather than a gray one, two
    more filters apply, because a dominant cluster is far more outlier-prone
    than a median: near-neutral pixels go, or the street grays the line crosses
    outvote it (LADOT's DASH olive came out neutral); and so does anything off
    the seed's hue, or a foreign line crossing does (LADOT then came out pink).
    Fading a line into the page keeps its hue, so this costs nothing real.

    The mask colors stay with refine_color: those search map.png, so they want
    that image's rendering of the line, not the sheet's true ink."""
    seed = np.array(seed)
    bgs = [b for b in bg_palette() if ((b - seed) ** 2).sum() > 24 * 24]
    chroma = int(seed.max() - seed.min())
    floor = chroma * 0.5 if chroma >= 20 else 0
    seed_hue = colorsys.rgb_to_hsv(*(seed / 255))[0] * 360
    samples = []
    for pts in shape_pts[:20]:
        for x, y in densify(pts, 10.0):
            for dx, dy in ((0, 0), (2, 0), (-2, 0), (0, 2), (0, -2)):
                c = tile_pixel(x + dx, y + dy, level)
                if c is None or int(c.max() - c.min()) < floor:
                    continue
                if floor:
                    h = colorsys.rgb_to_hsv(*(c / 255))[0] * 360
                    if min(abs(h - seed_hue) % 360, 360 - abs(h - seed_hue) % 360) > HUE_TOL:
                        continue
                d2s = ((c - seed) ** 2).sum()
                if d2s < r2 and all(((c - b) ** 2).sum() > d2s for b in bgs):
                    samples.append(c)
    if len(samples) < need:
        return None
    S = np.asarray(samples)
    bins = (S // 12) @ np.array([10000, 100, 1])
    vals, counts = np.unique(bins, return_counts=True)
    return tuple(np.median(S[bins == vals[counts.argmax()]], axis=0).astype(int).tolist())

# ---- drawn lines from the source PDF's vectors ---------------------------
# A color mask can only find a line the raster actually shows, and the sheet
# draws lines it does not. The two ways that happens both leave a shape snapped
# to whatever *is* visible nearby, which is a neighbouring street:
#
#  - The color is the page's own furniture. Metrolink rides the crosshatched
#    railroad, inked in the same gray the sheet uses for place labels and minor
#    street art, so masking that color selects most of the page: 141k pixels
#    spread over the whole sheet. LADOT's olive is the same story: its mask
#    comes back 278k pixels, most of them label glyphs, and every LADOT route
#    snaps to the nearest word instead of to its own line.
#  - The line is too slight to survive the rendering. A part-time service is
#    drawn as a thin dashed line, and at 4096 px those dashes blend into the
#    page or vanish under a heavier line drawn alongside, so that none of the
#    route reaches the raster at all.
#
# But the sheet is a vector PDF, and every route on it is a stroke in its
# agency's ink: no tolerance, no rival colors, no rendering to recover it from.
# Where two liveries share one ink they are two stroke styles of it: the
# railroad's centreline under its dashed ticks, LADOT's solid DASH against its
# dashed Commuter Express. The dash pattern selects between them too.

INK_STEP = 3.0      # px between samples along a stroke read from the PDF

# The inks, as the PDF has them. An agency's lines are laid down in two colors
# a rounding apart, so each is listed with both.
RAIL_INK = [(0.655, 0.664, 0.673)]
ORANGE_INK = [(0.961, 0.513, 0.272)]                       # Metro Local
RAPID_RED_INK = [(0.844, 0.086, 0.207)]                    # 720/754/761 rapid ribbon
BUSWAY_INK = [(0.957, 0.474, 0.126)]                       # G Line busway ribbon
# The J Line's transitway ribbon, drawn 5.5 wide in the line's own #ADB8BF,
# which is, to the byte, the route_color Metro's GTFS gives it. The raster is
# where its color collides with freeway gray, not the PDF: 1104 stroke points,
# all of them on this line bar two legend swatches down at y≈3700, which no cap
# here can reach from the route.
JLINE_INK = [(0.678, 0.723, 0.75)]
LADOT_INK = [(0.409, 0.398, 0.173), (0.419, 0.4, 0.164)]   # DASH + Commuter Express

# Where a feed's lines are read out of the PDF, the color it draws them in is
# the ink itself: no sampling, and no rendering to recover it from. It has to
# be, for the same reason the lines do: `drawn_color` samples along the *warp*,
# and LADOT's is a median 20 px off its drawn line, so most of what it reads is
# the page. Both liveries came out around (151,150,114), a pale khaki against
# the (104,101,44) the sheet prints, and the vehicles rode visibly lighter than
# the lines beneath them, which is the failure the note on
# DRAWN_COLORS["pasadena"] describes, at twice the size.
#
# One ink is also one sprite color for both liveries, and that is right: the
# dashes are a stroke style, not a second olive, and both of the roundings
# above appear under both styles. The two legend seeds are two readings of the one
# ink, a solid line and a dashed one blending differently into the page at
# 4096 px, and they stay as seeds for the color masks, which search that
# rendering and want it. Only the sprites, which are a rendering of nothing,
# take the ink.
INK_SPRITES = {"ladot": tuple(round(v * 255) for v in LADOT_INK[0])}

# The mask holds railroads and nothing else, so, as with the busway ribbon,
# the snap can reach much further than it dares on a shared color. It needs to:
# the warp sits a median 18-59 px off the drawn track, and 90% of it inside 60.
RAIL_CAPS = (100.0, 50.0, 25.0, 12.0)
RAIL_WIN = 9
# A mask smears each line across its casing, its badges and the fringe of
# whatever is drawn beside it, so a shape can sit on the mask while its own line
# is a couple of dozen px away, resting against a neighbour's ribbon. Ink is the
# centreline alone, and answering for that distance takes the coarse-to-fine
# ladder rather than the two tight passes anchored mask snapping settles for.
INK_CAPS = (40.0, 26.0, 14.0)

# Each LADOT livery's ink holds that livery and nothing else, so its snap can
# reach as far as the railroad's. It needs to: the warp is a median 20 px off
# the drawn line and locally as much as 100, and a shorter reach leaves the
# worst stretches with no ink in range at all.
LADOT_CAPS = RAIL_CAPS
LADOT_WIN = 9

_INK = {}


def pdf_ink(colors, dashed=None, step=INK_STEP, region="main"):
    """Points along every stroke the sheet draws in one of `colors`, in map px.

    dashed picks the stroke style: False for the solid strokes, True for the
    dashed ones, None for either. Beziers are sampled rather than taken at
    their control points: a drawn line follows long curves, and the endpoints
    alone leave gaps a snap falls into. Points inside the regions the masks
    skip are dropped, so a shape on the main map can't reach ink drawn in the
    legend or inside the Downtown call-out. region "inset" keeps the strokes
    inside the Downtown call-out panel instead, less its legend."""
    key = (tuple(map(tuple, colors)), dashed, step, region)
    if key not in _INK:
        _INK[key] = cached_pixels(
            ("pdf-ink", key, art_stamp(PDF), EXCLUDE, CALLOUT, INSET_RECT, INSET_LEGEND,
             code_stamp(pdf_ink, _ink_build, panel_floor, inside_callout, maskable)),
            lambda: _ink_build(colors, dashed, step, region))
    return _INK[key]


_PANEL_FLOOR = []


def panel_floor(drawings, s):
    """Index of the drawing that fills the Downtown call-out's background.
    The PDF keeps the main map's strokes under the panel, and every stroke
    drawn before this fill is one of them."""
    if not _PANEL_FLOOR:
        x0, y0, x1, y1 = INSET_RECT
        _PANEL_FLOOR.append(max(
            (i for i, it in enumerate(drawings)
             if it.get("fill") and it["rect"].x0 * s <= x0 and it["rect"].y0 * s <= y0
             and it["rect"].x1 * s >= x1 and it["rect"].y1 * s >= y1
             and (it["rect"].x1 - it["rect"].x0) * s < 2 * (x1 - x0)), default=-1))
    return _PANEL_FLOOR[0]


def _ink_build(colors, dashed, step, region="main"):
    try:
        import fitz
    except Exception as e:
        print(f"PDF ink extraction unavailable: {e}")
        return np.zeros((0, 2))
    doc = fitz.open(PDF)
    page = doc[0]
    s = map_image()[0].shape[1] / page.rect.width
    runs = []
    drawings = page.get_drawings()
    floor = panel_floor(drawings, s) if region == "inset" else -1
    for it in drawings[floor + 1:]:
        c = it.get("color")
        if c is None or not any(sum((a - b) ** 2 for a, b in zip(c, k)) < 1e-4
                                for k in colors):
            continue
        if dashed is not None and ((it.get("dashes") or "[] 0") != "[] 0") != dashed:
            continue
        for seg in it["items"]:
            if seg[0] == "l":
                runs.append([(seg[1].x * s, seg[1].y * s), (seg[2].x * s, seg[2].y * s)])
            elif seg[0] == "c":
                p = [np.array([q.x * s, q.y * s]) for q in seg[1:5]]
                t = np.linspace(0, 1, 12)[:, None]
                b = ((1 - t) ** 3 * p[0] + 3 * (1 - t) ** 2 * t * p[1]
                     + 3 * (1 - t) * t ** 2 * p[2] + t ** 3 * p[3])
                runs.append([tuple(q) for q in b])
    out = []
    for r in runs:
        if len(r) > 1:
            out += densify(r, step)
    P = np.asarray(out, dtype=float) if out else np.zeros((0, 2))
    if region == "inset":
        return P[maskable(P, "inset")]
    keep = map_image()[1]
    h, w = keep.shape
    P = P[(P[:, 0] >= 0) & (P[:, 0] < w) & (P[:, 1] >= 0) & (P[:, 1] < h)]
    P = P[keep[P[:, 1].astype(int), P[:, 0].astype(int)]]
    return P[~inside_callout(P)]


_INK_TREES = {}


def ink_tree(colors, dashed=None, region="main"):
    """KD-tree over one ink's strokes, or None where the sheet draws too few."""
    key = (tuple(map(tuple, colors)), dashed, region)
    if key not in _INK_TREES:
        P = pdf_ink(colors, dashed, region=region)
        _INK_TREES[key] = cKDTree(P) if len(P) > 300 else None
    return _INK_TREES[key]


def inset_ink_tree(parts, least=300):
    """KD-tree over the call-out's strokes in several inks, each (colors,
    dashed), or None where the panel draws `least` points or fewer."""
    key = ("inset", least) + tuple((tuple(map(tuple, c)), d) for c, d in parts)
    if key not in _INK_TREES:
        P = np.concatenate([pdf_ink(c, d, region="inset") for c, d in parts])
        _INK_TREES[key] = cKDTree(P) if len(P) > least else None
    return _INK_TREES[key]


def rail_line_tree():
    # the solid centreline only; the dashed style is the ticks across it, and
    # they stick out sideways from the line and would only pull a shape off it
    return ink_tree(RAIL_INK, dashed=False)


# Each Metro rail line's own stroke, keyed by route id. The sheet draws every
# ribbon as one stroke in the line's colour, so its points are the ribbon's
# centreline. The colour mask in `rail_trees` covers the whole ribbon width.
METRO_RAIL_INK = {
    "801": [(0.0, 0.446, 0.736)],      # A
    "802": [(0.93, 0.111, 0.141)],     # B
    "803": [(0.426, 0.752, 0.404)],    # C
    "804": [(0.993, 0.724, 0.073)],    # E
    "805": [(0.628, 0.366, 0.649)],    # D
    "807": [(0.897, 0.44, 0.672)],     # K
}
RAIL_CENTRE_STEP = 1.0    # px between stroke samples, so a point snapped to the
                          # nearest one lands within 0.5 px of the stroke


def rail_centre_tree(rid, region="main"):
    """KD-tree over one Metro rail line's stroke, or None where the sheet
    draws too little of it. region "inset" reads the Downtown call-out."""
    if rid not in METRO_RAIL_INK:
        return None
    key = ("rail-centre", rid, region)
    if key not in _INK_TREES:
        P = pdf_ink(METRO_RAIL_INK[rid], dashed=False, step=RAIL_CENTRE_STEP,
                    region=region)
        _INK_TREES[key] = cKDTree(P) if len(P) > 300 else None
    return _INK_TREES[key]


# ---- route-number badge anchors from the source PDF ----------------------
# The map draws a numbered badge on every route line. All routes of one agency
# share a drawn color, so mask snapping alone can lock a shape onto a parallel
# street belonging to a different route. Badge text extracted from the vector
# PDF pins each shape to its own drawn line: a word matching the route's number
# that sits on the agency's color mask is a point known to be ON that route.

_BADGES = None                     # {"main": {...}, "inset": {...}}

def badge_words(region="main"):
    """{token: [(x, y) map px, ...]} for every word on the map, split into
    the main map and the DTLA inset frame (whose badges anchor inset runs)."""
    global _BADGES
    if _BADGES is None:
        _BADGES = {"main": {}, "inset": {}}
        try:
            import fitz
            doc = fitz.open("26-1720_blt_system_map_47x47.5-2.pdf")
            page = doc[0]
            im, _ = map_image()
            s = im.shape[1] / page.rect.width
            main, inset = defaultdict(list), defaultdict(list)
            ix0, iy0, ix1, iy1 = INSET_RECT
            lx0, ly0, lx1, ly1 = INSET_LEGEND
            for x0, y0, x1, y1, w, *_r in page.get_text("words"):
                cx, cy = (x0 + x1) / 2 * s, (y0 + y1) / 2 * s
                if ix0 <= cx < ix1 and iy0 <= cy < iy1:
                    if not (lx0 <= cx < lx1 and ly0 <= cy < ly1):
                        inset[w.strip()].append((cx, cy))
                elif not any(ex0 <= cx < ex1 and ey0 <= cy < ey1
                             for ex0, ey0, ex1, ey1 in EXCLUDE):
                    main[w.strip()].append((cx, cy))
            _BADGES = {"main": dict(main), "inset": dict(inset)}
        except Exception as e:                      # missing pdf / pymupdf
            print(f"badge extraction unavailable: {e}")
    return _BADGES[region]


_PHRASES = None


def map_phrases():
    """{PHRASE: [(x, y) map px, ...]} for every run of text the sheet sets as a
    single line, upper-cased.

    badge_words() keys on one word, which is what a route badge is. A railroad
    is named rather than numbered: "ORANGE COUNTY LINE", set in italics along
    its own track. No word of that identifies anything on its own, since the
    sheet prints "ORANGE" as a city and a street, and "LINE" against five other
    railroads."""
    global _PHRASES
    if _PHRASES is None:
        _PHRASES = {}
        try:
            import fitz
            page = fitz.open(PDF)[0]
            s = map_image()[0].shape[1] / page.rect.width
            runs = defaultdict(list)
            for w in page.get_text("words"):
                runs[(w[5], w[6])].append(w)          # (block, line)
            out = defaultdict(list)
            for ws in runs.values():
                ws.sort(key=lambda w: w[7])           # word order within the line
                xs = [v for w in ws for v in (w[0], w[2])]
                ys = [v for w in ws for v in (w[1], w[3])]
                cx = (min(xs) + max(xs)) / 2 * s
                cy = (min(ys) + max(ys)) / 2 * s
                if any(ex0 <= cx < ex1 and ey0 <= cy < ey1
                       for ex0, ey0, ex1, ey1 in EXCLUDE):
                    continue
                out[" ".join(w[4].strip() for w in ws).upper()].append((cx, cy))
            _PHRASES = dict(out)
        except Exception as e:                        # missing pdf / pymupdf
            print(f"phrase extraction unavailable: {e}")
    return _PHRASES


LABEL_NEAR = 24.0   # px a printed railroad name may stand from its own track

# A route the sheet doesn't name rides one it does: where two railroads share a
# track for the whole of their length here, the sheet draws them as one line and
# writes only the one name along it. Borrowing that name is the only thing
# holding the unnamed one to its own track. A railroad that shares no track with
# a named one has nothing to borrow and keeps its warp.
SHARED_RAIL_LABEL = {"91 Line": "Orange County Line"}


def line_name_anchors(name, tree, near=LABEL_NEAR):
    """Anchors from the name the sheet writes along a railroad.

    Metrolink prints no badge anywhere on the map, and its lines share one ink
    and one crosshatched livery, so where two of them run parallel the artwork
    alone cannot say which is which. Two tracks drawn a couple of dozen px
    apart on the same heading are near enough that the warp lands one line's
    schedule closer to the other's track, and the snap leaves it there.

    The sheet does say which is which, though, and in the very words GTFS names
    the route with: metrolink's route_id is the line's printed name. Each is
    written along its own track and repeated down its length, so it pins the
    line at intervals the way a numbered route's badges do. The label is set
    beside the track rather than on it, a measured 5.5 to 9 px off, so the
    anchor is the nearest ink to the label, not the label itself."""
    if tree is None:
        return []
    out = []
    for cx, cy in map_phrases().get(SHARED_RAIL_LABEL.get(name, name).upper(), ()):
        d, j = tree.query([cx, cy])
        if d < near:
            out.append(tuple(tree.data[j]))
    return out


def badge_line_color(cx, cy, r=7):
    """Dominant fill color of the chip a route-number badge sits on.

    A badge is the number drawn on a small colored chip. In a tiny window the
    only pixels are the cream map background, the dark number glyphs, and the
    chip fill. Discard the background (cream/white, every channel high; keyed
    off min-channel so a saturated fill like Metro orange (217,129,83), bright
    in red but low in blue, isn't mistaken for it) and the glyphs (near-black),
    then take the largest color cluster of what remains: that is the chip.
    A plain median would blend chip and glyph and pull a saturated orange chip
    halfway to gray; the dominant cluster recovers the true fill (orange badges
    land within ~1 px of orange this way, ~48 px via the median). Returns None
    when there's no fill to read.

    Read off the tile pyramid, where the print is faithful, and only from
    map.png where the pyramid doesn't reach. map.png is a 4096 px reduction of
    a 47" sheet and a badge chip is a few px across in it, so its fill is mixed
    with the page before anything here can look at it, and the gate above this
    reads that mix as some *other* agency's color and throws the badge away.
    Foothill's seven "190" chips read (78,111,89) through (160,173,153) in
    map.png, a 131 px spread over one printed color, and six of the seven were
    rejected: 190 kept a single badge for the whole route and, with nothing
    pinning it, cut the corner at Badillo and again across Workman. Off the
    tiles the same seven all read (53-56,103-104,78-81), within a few px of the
    (62,100,78) legend seed. The reduction was the whole of the difference.

    This makes the color gate sharper rather than looser: against a chip read
    true, the nearest rival color sits 75 px away instead of 18."""
    sub = tile_patch(cx, cy, r)
    if sub is None:
        im, _ = map_image()
        h, w = im.shape[:2]
        xi, yi = int(round(cx)), int(round(cy))
        if not (r <= xi < w - r and r <= yi < h - r):
            return None
        sub = im[yi - r:yi + r + 1, xi - r:xi + r + 1].reshape(-1, 3).astype(int)
    fill = sub[(sub.min(1) <= 190) & (sub.max(1) >= 70)]   # not cream, not glyph
    if len(fill) < 6:
        return None
    codes = (fill // 24) @ np.array([10000, 100, 1])       # coarse color bins
    vals, counts = np.unique(codes, return_counts=True)
    return np.median(fill[codes == vals[counts.argmax()]], axis=0)


STATION_NEAR = 30.0    # px a printed station name may sit from its own ribbon
STATION_GATE = 160.0   # px the warp may be out and the name still be that stop's


def station_anchors(stops, tree, names, positions, near=STATION_NEAR, gate=STATION_GATE):
    """Anchors from the station names the map prints, for a line drawn as its
    own ribbon.

    A numbered route is pinned by its badges, but a rapid-transit line carries
    station names instead, and the G Line has no badge anywhere on the sheet.
    Its stations are all labelled, though, so each stop can be matched to its
    own label and the label to the ribbon beside it.

    The label sits next to the ribbon rather than on it, so the anchor is the
    nearest mask pixel to the label, not the label itself. Names repeat across
    the map ("College" appears twenty times), so a candidate has to be both
    within `near` of this line's ribbon and within `gate` of where the warp
    puts that stop. Neither test alone is enough: proximity to the ribbon alone
    matches a stop to a neighbouring station's label, and the warp is too far
    out to be trusted on its own."""
    if tree is None:
        return []
    out = []
    for sid in stops:
        name, pos = names.get(sid, ""), positions.get(sid)
        if not name or pos is None:
            continue
        best = None
        for word in name.replace("/", " ").replace("-", " ").split():
            if len(word) <= 3:                 # too short to identify a station
                continue
            for cx, cy in badge_words().get(word, ()):
                if math.hypot(cx - pos[0], cy - pos[1]) > gate:
                    continue
                d, j = tree.query([cx, cy])
                if d < near and (best is None or d < best[0]):
                    best = (d, tuple(tree.data[j]))
        if best:
            out.append(best[1])
    return out


def badge_like(token):
    """Whether a route's token could be printed on the map as a badge.

    Tokens come from route_short_name, which for the numbered agencies is the
    badge itself but for the named ones is prose, yielding one token per word.
    Those are street and place names,
    and the map is covered in street and place names, so any of them landing on
    the agency's color anchors the shape to a spot the route never goes near.

    A badge is a code, not a word: it carries a digit (720, 1X, 431B, 20cc) or
    it is an initialism short enough to fit the chip (LC, SYL, R3). Case
    settles the rest: a chip is set in capitals, so "Bay", "Del" and "Los"
    are prose out of a route's name however short they are."""
    return token.isalnum() and (any(c.isdigit() for c in token)
                                or (token.isupper() and len(token) <= 3))


_RIVAL_PALETTE = None


def rival_palette():
    """Every agency's drawn color, as a lookup for whose badge a chip is.
    Metro exact colors plus each municipal legend seed and badge fill, which
    is enough to tell one agency's chip from another's and all the anchor test
    needs."""
    global _RIVAL_PALETTE
    if _RIVAL_PALETTE is None:
        cols = [ORANGE, RAPID_RED, *ROUTE_COLORS.values()]
        for seeds in LEGEND_SEEDS.values():
            cols += seeds
        cols += list(BADGE_FILLS.values())
        _RIVAL_PALETTE = np.array(cols, dtype=float)
    return _RIVAL_PALETTE


BADGE_NEAR_INK = 25.0   # px a plain-text route number may stand from its line


def route_anchors(tokens, tree, region="main", colors=None, margin=8.0, near=None):
    """Badge positions for any of the route's number tokens that lie on the
    agency's drawn-line mask (rejects same-number badges of other agencies,
    highway shields, street labels). The agency color must be present AT the
    word itself (badge fill or colored glyph strokes), not merely nearby, so
    another agency's badge drawn against this agency's line does not match.

    near: for a tree of PDF strokes rather than mask pixels, the px a word may
    stand from the line to belong to it. The presence test above counts the
    agency's *pixels* under the word, which is how a badge chip reads. But a
    line's strokes are sampled along its length, so a handful of them fall
    under a word however squarely it sits on the line. And a number the sheet
    sets as plain text beside its line, which is how it writes a Commuter
    Express, never stands on the line at all. Distance to the ink covers both,
    and being one agency's ink it is already the test the colors stood in for.

    colors: the agency's drawn color(s). A route number can belong to several
    agencies at once, and where two such lines run bundled a foreign badge clips
    this agency's mask and passes the presence test above. So also read the
    badge's own chip color and drop it when some *other* agency's color
    explains it better than this one's. This is relative, not a fixed
    tolerance: a chip that is merely a faded shade of the agency's own color
    (its own color still the closest) is kept, so genuine badges survive.
    Passed only for agencies where the drawn colors are muted and mutually
    distinct; Metro's saturated orange fades toward other agencies' hues and
    so is left ungated."""
    if tree is None:
        return []
    own = [np.array(c, dtype=float) for c in (colors or [])]
    rivals = None
    if own:
        pal = rival_palette()
        own_arr = np.array(own)
        # drop palette entries that ARE this agency's own color
        d_to_own = np.sqrt(((pal[:, None, :] - own_arr[None, :, :]) ** 2).sum(2)).min(1)
        rivals = pal[d_to_own > 15]
    pts = []
    for t in sorted(t for t in tokens if badge_like(t)):
                                    # sorted: a set of strings iterates in an
                                    # order that varies with the hash seed, and
                                    # anchor order decides snap tie-breaks
        for cx, cy in badge_words(region).get(t, ()):
            if near is not None:
                if tree.query([[cx, cy]])[0][0] > near:
                    continue
            # >=10: a real badge fill / glyph has dozens of mask pixels here;
            # stray antialiased fringes near a foreign badge have a few
            elif len(tree.query_ball_point([cx, cy], 6.0)) < 10:
                continue
            if own:
                bc = badge_line_color(cx, cy)
                if bc is not None:
                    own_d = min(np.sqrt(((bc - c) ** 2).sum()) for c in own)
                    riv_d = np.sqrt(((rivals - bc) ** 2).sum(1)).min()
                    if riv_d < own_d - margin:
                        continue               # another agency's color fits better
            pts.append((cx, cy))
    return pts


def ladot_livery(tokens, is_dash, sheet_tokens=()):
    """The olive strokes a LADOT route is drawn among, and its badges on them.

    LADOT's two liveries are two stroke styles of one ink, so the dash pattern
    keeps a DASH loop and a Commuter Express off each other's streets. Which
    style a route is drawn in is not the route's *name* to say, though: dashes
    mark part-time service, which is what a Commuter Express usually is and a
    DASH never is, so the name predicts the style, and predicts it wrongly for
    the one Commuter Express that runs all day, drawn solid like a DASH. Looked
    for among the dashes it finds nothing within any cap and keeps the warp.

    So the name only proposes a livery and the printed badges settle it. A DASH
    is left with the name's answer, having nothing to settle with: it is named
    rather than numbered, and the designation the feed's name yields is one the
    sheet doesn't print.

    Which is not to say a DASH cannot be anchored, only that the feed cannot say
    what to anchor it on. `sheet_tokens` is the designation read off the artwork
    instead, by hand, in MAP_LABELS. It is the sheet's own word for this route,
    so it names badges printed along this route's line and no other. Nothing else the
    feed offers may anchor a DASH: an initialism is a guess, and a guess landing
    on a code the sheet *does* print is worse than one landing on nothing."""
    prefer = ink_tree(LADOT_INK, dashed=not is_dash)
    if is_dash:
        # On the chip, not merely near the ink. A Commuter Express number is
        # set as plain text beside its line, so distance to the ink is all there
        # is to go on; a DASH designation is printed on a chip, and needs to be,
        # because two capitals is also the shape of half the words on the
        # sheet: a street label abbreviated to the same two letters sits inside
        # the anchor gate, on this agency's own olive, and drags the shape
        # across the map to reach it. The chip is a flat olive (BADGE_FILLS) and street
        # labels are the teal the sheet letters streets in, so the colour under
        # the word separates them outright.
        return prefer, route_anchors(set(sheet_tokens), prefer,
                                     near=BADGE_NEAR_INK,
                                     colors=[BADGE_FILLS["ladot"]])
    anc = route_anchors(tokens, prefer, near=BADGE_NEAR_INK)
    other = ink_tree(LADOT_INK, dashed=is_dash)
    alt = route_anchors(tokens, other, near=BADGE_NEAR_INK)
    return (other, alt) if len(alt) > len(anc) else (prefer, anc)


# A point on the *drawn* line that serves as a badge does, for a stretch the
# sheet prints no badge over. Keyed by (feed, route), in map px.
#
# Three things bring it to this: a shared transit hub prints each route once in
# the municipal gray, so a chip there belongs to another agency and the colour
# gate rightly refuses it; the badge-to-badge corridor walk needs a continuous
# mask, which fails where another agency's ink crosses; and the badges can
# simply run out before the route does, leaving a whole limb unanchored past the
# last one, where the interpolation clamps.
#
# A pin near an end of a shape also cuts an overshoot back to itself, for the
# schematic that ends a route at its hub while the GTFS runs on to a layover the
# map omits. That doubles as a hazard; see trim_terminus and TRIM_TERMINI.
PINNED_ANCHORS = {
    ("gtfs_bus", "2"): [(1001, 1801)],
    ("gtfs_bus", "182"): [(1677.4, 1703.7), (1700.0, 1704.5)],
    ("bigbluebus", "4109"): [(1138, 2215), (1090, 2271)],
    ("bigbluebus", "4104"): [(991.6, 2006.5), (1092.0, 1949.6)],
    ("bigbluebus", "4099"): [(830.0, 1962.0)],
    ("bigbluebus", "4106"): [(705.0, 2085.7), (775.3, 2166.4)],
    ("longbeach", "2"): [(1610, 3044)],
    ("longbeach", "91"): [(2288, 3262), (2285.5, 3222.1)],
    ("longbeach", "92"): [(2288, 3262), (2285.5, 3222.1)],
    ("longbeach", "93"): [(2288, 3262), (2285.5, 3222.1)],
    ("longbeach", "94"): [(2288, 3262)],
    ("gtfs_bus", "55"): [(1746.5, 2120)],
    ("gtfs_bus", "222"): [(1334.8, 1040.3)],
    ("foothill", "20270"): [(2684.3, 1426.0)],
    ("foothill", "20284"): [(3209.0, 1712.0), (3236.0, 1695.5)],
    ("longbeach", "131"): [(2113, 3320)],
    ("longbeach", "405"): [(1990.0, 3071.1), (2030.0, 3071.1)],
    ("longbeach", "111"): [(2146, 2880)],
    ("longbeach", "61"): [(1930, 2752.2)],
    ("longbeach", "51"): [(1893, 2751)],
    ("longbeach", "41"): [(1850.9, 3105.0)],
    ("torrance", "6"): [(1378, 2822), (1575, 2785)],
    ("gtfs_bus", "217"): [(1802, 1499)],
    ("gtfs_bus", "233"): [(1040.9, 1755.1), (1004.7, 1810.7)],
    ("foothill", "10495"): [(1878.2, 1918.7), (1950.0, 1889.6), (2022.8, 1860.2),
                            (2699.5, 2045.3), (2788.5, 2101.0),
                            (3207.0, 2166.0), (3216.0, 2098.0)],
    ("foothill", "20498"): [(1878.2, 1918.7), (1950.0, 1889.6), (2022.8, 1860.2)],
    ("foothill", "10490"): [(2260.0, 1860.0), (2400.0, 1860.0)],
    ("foothill", "10499"): [(1878.2, 1918.7), (1950.0, 1889.6), (2022.8, 1860.2)],
    ("foothill", "10699"): [(1878.2, 1918.7), (1950.0, 1889.6), (2022.8, 1860.2)],
    ("foothill", "20707"): [(1878.2, 1918.7), (1950.0, 1889.6), (2022.8, 1860.2)],
    ("foothill", "20493"): [(1878.2, 1918.7), (1950.0, 1889.6), (2022.8, 1860.2),
                            (2699.5, 2045.3), (2788.5, 2101.0)],
    ("foothill", "20272"): [(2826.0, 1656.0)],
    ("foothill", "20185"): [(2785.4, 2218.4)],
    ("metrolink", "Riverside Line"): [(1860, 2077.4)],
    ("ladot", "28"): [(1328.0, 3093.5)],
    ("ladot", "576"): [(1389.1, 1944.5)],
    ("ladot", "573"): [(1299, 2080), (1310, 2103), (1313, 2117), (1322, 2130),
                       (1336, 2133), (1348, 2112), (1370, 2124), (1387, 2134),
                       (1417, 2134)],
    ("ladot", "589"): [(1299, 2080), (1310, 2103), (1313, 2117), (1322, 2130),
                       (1336, 2133), (1348, 2112), (1370, 2124), (1387, 2134),
                       (1417, 2134)],
    ("ladot", "4868"): [(2039.5, 1735.0), (2055.0, 1745.8), (1963.0, 1795.6),
                        (1954.6, 1804.0), (1954.6, 1828.0), (1963.0, 1835.6)],
    ("ladot", "798"): [(645, 1236), (652, 1140)],
    ("ladot", "799"): [(1032, 1472), (999, 1336), (1180, 1507)],
    ("ladot", "800"): [(1032, 1472), (999, 1336), (1180, 1507)],
    ("ladot", "856"): [(1313, 1405)],
    ("gtrans", "7X"): [(1400.0, 2489.5), (1440.0, 2514.5), (1500.0, 2514.5),
                       (1560.0, 2514.5), (1584.0, 2552.0), (1584.0, 2590.0),
                       (1569.0, 2640.0), (1569.0, 2680.0), (1569.0, 2748.0)],
}


# Badges the sheet prints for a route on a stretch its GTFS shapes don't run,
# in map px. Standing within ANCHOR_GATE of an end of the shape, they anchor it
# and pull that end onto a corridor the route never covers.
SKIP_ANCHORS = {
    ("gtfs_bus", "108"): [(2104.9, 2190.6)],
    ("culvercity", "3"): [(1106.9, 2231.3)],
    ("gtfs_bus", "169"): [(316.7, 1193.9), (347.3, 1161.8), (367.4, 1185.2)],
    ("foothill", "10195"): [(3463.6, 1865.9), (3478.7, 1888.5)],
    ("ladot", "571"): [(1499, 1800)],
    ("ladot", "572"): [(1499, 1800)],
}
SKIP_NEAR = 6.0   # px a listed point may stand from the badge it names


# Termini given in *warp* px instead of on the drawing, for trimming only. They
# are never read as anchors. A pin in PINNED_ANCHORS does both jobs at once, and
# that works only where the warp lands near enough the drawn terminus for one
# point to serve as both.
#
# Where it doesn't, distance is not what defeats the pin: the trim cuts to the
# *nearest* point of the shape, so at a schematic corner the layover's own start
# point can be nearer the drawn terminus than the terminus is, and every point of
# the drawn corridor answers the same way. So the terminus is named where the
# warp puts it instead.
TRIM_TERMINI = {
    ("torrance", "5"): [(1412, 3189)],   # PCH & Crenshaw, in warp px
    ("torrance", "10"): [(1412, 3189)],
    ("gtfs_bus", "182"): [(1970.4, 1732.1)],   # Rose Hill Transit Center
    ("bigbluebus", "4098"): [(836.2, 2189.9)],  # Big Blue Bus 1, Main St
    ("gtfs_bus", "761"): [(971.7, 762.9)],      # Sylmar/San Fernando
}

TERMINUS_REACH = 35.0   # px a shape must pass within of a pin to be cut to it
TERMINUS_TAIL = 110.0   # px of overshoot past the pin that gets trimmed off
CIRCUIT_GAP = 14.0      # px between a shape's two ends before it is a circuit
                        # rather than a line. Nothing sits between: a route that
                        # closes comes back within a few px, and the nearest one
                        # that merely starts and finishes nearby is 250 away


def trim_terminus(pts, pins, with_offset=False):
    """Cut a shape back to a pinned terminus it overshoots. The schematic ends a
    route at its hub; the GTFS runs on to a layover the map omits, and snapping
    that tail onto whatever line runs past the hub leaves the vehicle wandering
    beyond its drawn end. Where the shape passes close to a pin with only a short
    tail beyond, drop the tail so the shape ends there. A pin further into the
    route than that has more shape on both sides of it than a layover is long,
    and only anchors the snap.

    Every pin is measured against the whole shape and the cuts applied together,
    rather than each against what the last one left. Trimming in sequence lets
    the cuts compound: a first cut brings a pin further into the route, one
    that is no kind of terminus, inside the tail limit as measured from the new
    end, and the next pass cuts the route back to that as well.

    A shape that finishes where it started has no overshoot to cut: its two ends
    are one point of a circuit, passed through mid-journey as much as at either
    end, and the stretch either side of them is the route rather than a layover
    tail. Cutting there would take a piece out of the circuit and leave the last
    point short of the first. It also puts the whole of a circulator's first and
    last `TERMINUS_TAIL` px of arc, a quarter of a small loop, beyond what a
    pin can hold, which is the difference between anchoring one and needing an
    override for it."""
    P = np.asarray(densify(pts, 4.0), dtype=float)
    if len(P) < 2 or float(np.hypot(*(P[0] - P[-1]))) <= CIRCUIT_GAP:
        out = [tuple(p) for p in P]
        return (out, 0.0) if with_offset else out
    cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(P, axis=0).T))])
    lo, hi = 0, len(P) - 1
    for hx, hy in pins or ():
        d = np.hypot(P[:, 0] - hx, P[:, 1] - hy)
        j = int(d.argmin())
        if d[j] > TERMINUS_REACH:
            continue
        head, tail = cum[j], cum[-1] - cum[j]
        if head < tail and head <= TERMINUS_TAIL:
            lo = max(lo, j)
        elif tail < head and tail <= TERMINUS_TAIL:
            hi = min(hi, j)
    out = [tuple(p) for p in P[lo:hi + 1]]
    return (out, float(cum[lo])) if with_offset else out


# Hand-drawn geometry that replaces warp+snap over a stretch the snapper cannot
# reconstruct. Keyed by (feed, route): a `box` that brackets the stretch (the
# shape must pass through it exactly once) and a `path` tracing the drawn line
# across it. Both are map px; the box is matched against the pre-snap warp, so
# it goes where the shape is *before* snapping, not where the ink is drawn.
#
# A last resort: every entry here is a stretch where the badges cannot bracket
# the fault, the corridor walk cannot cross it, and no pin can be placed that
# attaches to the right part of the shape. See implementation_notes.md.
#
# A route with two such stretches gives a list of them instead of one corridor.
# They are spliced in order and must not overlap, since each is matched against
# the warp rather than against what the last one left. A spec with `shape_ids`
# applies only to those GTFS variants. A spec with `pass` replaces only that
# pass through the box (0 the first, -1 the last), for a circuit whose two ends
# run the same stretch of warp, where a box around either end holds both. A spec
# with `exact` keeps its path's corners to HAND_TOL rather than the 1.2 px the
# stored shapes are simplified to, for a drawn jog shorter than that. A spec
# with `forward` is spliced in the order given. A circuit that ends where it
# starts has no net heading for the orientation test to read, so its path is
# traced in the feed's direction of travel instead. `waypoints` pairs warp
# positions with drawn positions to keep stops on their street through a loop.
OVERRIDE_PATHS = {
    ("glendale", "1"): {
        "exact": True,
        "forward": True,
        "box": (1660, 1418, 1692, 1445),
        "path": [(1667.0, 1446.0), (1667.0, 1436.0), (1670.0, 1434.0), (1684.0, 1434.0), (1685.0, 1431.0), (1685.0, 1429.0), (1682.0, 1427.0), (1670.0, 1427.0), (1667.0, 1430.0), (1667.0, 1446.0)],
    },
    ("glendale", "5"): {
        "exact": True,
        "forward": True,
        "box": (1610, 1414, 1640, 1465),
        "path": [(1632.0, 1468.0), (1632.0, 1423.0), (1629.0, 1420.0), (1621.0, 1420.0), (1617.0, 1423.0), (1621.0, 1427.0), (1629.0, 1427.0), (1632.0, 1430.0), (1632.0, 1468.0)],
    },
    ("glendale", "7"): {
        "exact": True,
        "forward": True,
        "box": (1608, 1338, 1725, 1438),
        "path": [
            (1613.0, 1427.6), (1615.0, 1431.0), (1620.0, 1434.0), (1629.0, 1434.0),
            (1632.0, 1431.0), (1632.0, 1423.0), (1629.0, 1420.0), (1621.0, 1420.0),
            (1617.0, 1423.0), (1621.0, 1427.0), (1682.0, 1427.0), (1685.0, 1430.0),
            (1685.0, 1432.0), (1687.0, 1434.0), (1691.0, 1436.0), (1709.0, 1436.0),
            (1712.0, 1434.0), (1714.0, 1431.0), (1717.0, 1426.0), (1720.0, 1415.0),
            (1720.0, 1344.0), (1720.0, 1415.0), (1717.0, 1426.0), (1714.0, 1431.0),
            (1712.0, 1434.0), (1709.0, 1436.0), (1691.0, 1436.0), (1687.0, 1434.0),
            (1685.0, 1432.0), (1685.0, 1430.0), (1682.0, 1427.0), (1621.0, 1427.0),
            (1617.0, 1423.0), (1621.0, 1420.0), (1629.0, 1420.0), (1632.0, 1423.0),
            (1632.0, 1431.0), (1629.0, 1434.0), (1620.0, 1434.0), (1615.0, 1431.0),
            (1613.0, 1427.6),
        ],
    },
    ("pasadena", "40"): {
        "shape_ids": ("115",),
        "exact": True,
        "forward": True,
        "box": (2138, 1415, 2168, 1448),
        "path": [(2146.0, 1442.0), (2131.5, 1442.0), (2131.5, 1423.0), (2168.0, 1423.0)],
    },
    ("foothill", "10699"): [{
        "exact": True,
        "box": (3090, 1780, 3215, 1860),
        "path": [(3085.00, 1839.80), (3220.00, 1839.80)],
    }, {
        "box": (2660, 1822, 2791, 1846),
        "path": [
            (2665.5, 1865.6), (2682.3, 1865.6), (2685.1, 1865.5),
            (2688.1, 1865.1), (2691.2, 1864.4), (2694.4, 1863.6),
            (2697.4, 1862.6), (2700.2, 1861.4), (2702.7, 1860.2),
            (2728.6, 1845.2), (2731.1, 1844.0), (2733.9, 1842.8),
            (2736.9, 1841.8), (2740.1, 1841.0), (2743.2, 1840.3),
            (2746.2, 1839.9), (2749.0, 1839.7), (2790.5, 1839.7),
        ],
    }],
    ("foothill", "10499"): [{
        "box": (2660, 1822, 2791, 1846),
        "path": [
            (2665.5, 1865.6), (2682.3, 1865.6), (2685.1, 1865.5),
            (2688.1, 1865.1), (2691.2, 1864.4), (2694.4, 1863.6),
            (2697.4, 1862.6), (2700.2, 1861.4), (2702.7, 1860.2),
            (2728.6, 1845.2), (2731.1, 1844.0), (2733.9, 1842.8),
            (2736.9, 1841.8), (2740.1, 1841.0), (2743.2, 1840.3),
            (2746.2, 1839.9), (2749.0, 1839.7), (2790.5, 1839.7),
        ],
    }, {
        "exact": True,
        "box": (3090, 1780, 3215, 1860),
        "path": [(3088.5, 1839.8), (3213.0, 1839.8)],
    }],
    ("foothill", "20190"): [{
        "exact": True,
        "box": (3232, 1920, 3378, 1992),
        "path": [
            (3238.30, 1925.00), (3269.10, 1978.20), (3270.60, 1980.80),
            (3274.00, 1981.80), (3276.30, 1982.10), (3281.50, 1979.10),
            (3378.00, 1923.40),
        ],
    }, {
        "box": (2521, 1784, 2665, 1806),
        "path": [(2670.0, 1844.7), (2521.2, 1844.7)],
    }, {
        "shape_ids": (
            "22800_shp-v4E-a2",
            "22801_shp-v4E-a2",
            "22824_shp-v4E-a2",
            "22826_shp-v4E-a2",
        ),
        "forward": True,
        "box": (2760.7, 1730.3, 2870.0, 1760.5),
        "path": [
            (2853.1, 1750.1), (2850.5, 1751.1), (2758.1, 1804.6),
        ],
    }, {
        "shape_ids": (
            "22817_shp-v4E-a2",
            "22821_shp-v4E-a2",
            "22845_shp-v4E-a2",
        ),
        "forward": True,
        "box": (2758.2, 1731.1, 2866.1, 1761.9),
        "path": [
            (2758.1, 1804.6), (2850.5, 1751.1), (2853.1, 1750.1),
        ],
    }],
    ("gtfs_bus", "4"): {
        "exact": True,
        "box": (1610, 1690, 1745, 1845),
        "path": [
            (1607.0, 1698.7), (1608.7, 1698.1), (1610.4, 1697.9), (1612.0, 1698.4),
            (1613.5, 1699.3), (1614.6, 1700.6), (1618.8, 1708.0), (1622.9, 1715.2),
            (1624.2, 1717.2), (1625.6, 1719.0), (1627.3, 1720.6), (1629.0, 1722.0),
            (1631.0, 1723.3), (1682.8, 1753.2), (1683.8, 1753.6), (1685.5, 1753.9),
            (1710.0, 1753.9), (1712.8, 1754.2), (1715.3, 1755.0), (1717.7, 1756.4),
            (1719.7, 1758.2), (1721.3, 1760.4), (1738.7, 1790.6), (1739.4, 1845.4),
        ],
    },
    ("gtfs_bus", "10"): {
        "exact": True,
        "box": (1595, 1745, 1740, 1860),
        "path": [
            (1606.4, 1762.0), (1606.4, 1764.0), (1606.6, 1765.3), (1607.0, 1766.4),
            (1607.6, 1767.5), (1608.4, 1768.5), (1609.5, 1769.2), (1708.3, 1826.3),
            (1715.3, 1830.3),
        ],
    },
    ("gtfs_bus", "258"): {
        "shape_ids": ("2580042_JUNE26", "2580059_JUNE26"),
        "exact": True,
        "box": (2000, 1815, 2125, 1905),
        "path": [
            (2113.2, 1817.0), (2113.2, 1837.1), (2113.0, 1838.8), (2112.2, 1840.3),
            (2111.0, 1841.5), (2109.5, 1842.3), (2107.8, 1842.5), (2069.9, 1842.5),
            (2054.0, 1842.5), (2051.5, 1843.3), (2050.1, 1845.0), (2049.6, 1847.5),
            (2049.6, 1850.0),
        ],
    },
    ("ladot", "27"): {   # Commuter Express 438
        "exact": True,
        "box": (1105, 2490, 1320, 2520),
        "path": [
            (1310.0, 2481.9), (1301.4, 2481.9), (1295.1, 2481.9), (1291.6, 2485.3),
            (1288.8, 2490.1), (1285.8, 2495.6), (1281.3, 2503.3), (1273.2, 2508.1),
            (1264.3, 2508.1), (1227.5, 2508.2), (1209.1, 2498.3), (1206.6, 2496.8),
            (1196.2, 2491.4), (1193.2, 2489.7), (1189.8, 2488.8), (1186.4, 2488.8),
            (1179.1, 2488.8), (1130.0, 2488.8),
        ],
    },
    ("ladot", "856"): [{   # Commuter Express 549
        "shape_ids": ("2382",),
        "exact": True,
        "box": (858, 1315, 985, 1425),
        "path": [
            (1019.0, 1362.2), (966.5, 1362.2), (964.7, 1362.2), (963.2, 1363.6),
            (963.2, 1365.4), (963.2, 1474.7), (963.2, 1478.7), (959.7, 1481.7),
            (955.8, 1481.2), (931.5, 1477.8), (929.7, 1477.6), (926.8, 1477.1),
            (925.0, 1476.8), (922.0, 1476.3), (919.1, 1479.0), (918.0, 1480.0),
            (916.7, 1480.5), (915.3, 1480.3), (855.0, 1472.3),
        ],
    }, {
        "shape_ids": ("30024",),
        "exact": True,
        "box": (858, 1315, 985, 1425),
        "path": [
            (985.5, 1362.2), (926.3, 1362.2), (924.0, 1362.2), (922.1, 1364.1),
            (922.1, 1366.4), (922.1, 1474.7), (921.7, 1476.6), (920.1, 1478.1),
            (918.0, 1480.0), (916.7, 1480.5), (915.3, 1480.3), (855.0, 1472.3),
        ],
    }],
    ("ladot", "871"): {   # Commuter Express 534
        "exact": True,
        "box": (950, 1838, 1105, 1900),
        "path": [
            (1010.8, 1814.6), (1010.8, 1840.6), (1011.0, 1841.9), (1011.5, 1843.1),
            (1012.9, 1844.6), (1014.8, 1845.4), (1024.1, 1845.5), (1024.9, 1845.6),
            (1026.0, 1846.3), (1054.0, 1894.5), (1055.7, 1895.5), (1056.6, 1895.4),
            (1057.2, 1895.1), (1071.7, 1876.9), (1072.3, 1876.5), (1073.0, 1876.6),
            (1073.4, 1877.1), (1079.4, 1888.1), (1090.0, 1886.4), (1093.2, 1886.3),
            (1096.2, 1886.6), (1098.9, 1887.5), (1101.3, 1889.0), (1103.5, 1891.1),
            (1105.2, 1893.5), (1111.4, 1904.3),
        ],
    },
    ("gtfs_bus", "108"): [{
        "shape_ids": ("1080405_JUNE26", "1080428_JUNE26", "1080448_JUNE26", "1080451_JUNE26"),
        "exact": True,
        "forward": True,
        "box": (0, 2240, 980, 2400),
        "waypoints": [
            ((911.75, 2268.42), (840.65, 2284.58)),
            ((930.34, 2341.55), (839.89, 2336.96)),
            ((890.89, 2275.55), (811.31, 2292.27)),
        ],
        "path": [
            (951.99, 2275.79), (936.30, 2284.85), (935.54, 2285.22),
            (934.76, 2285.49), (933.95, 2285.65), (933.13, 2285.70),
            (932.31, 2285.65), (931.51, 2285.49), (930.72, 2285.22),
            (929.97, 2284.85), (884.71, 2258.72), (883.96, 2258.35),
            (883.17, 2258.09), (882.37, 2257.93), (881.55, 2257.87),
            (880.73, 2257.93), (879.93, 2258.09), (879.14, 2258.35),
            (878.39, 2258.72), (844.18, 2278.47), (843.40, 2278.99),
            (842.71, 2279.60), (842.10, 2280.29), (841.60, 2281.05),
            (841.19, 2281.87), (840.89, 2282.74), (840.71, 2283.65),
            (840.65, 2284.58), (840.65, 2308.55), (840.68, 2309.54),
            (840.78, 2310.52), (840.94, 2311.49), (841.16, 2312.44),
            (841.45, 2313.38), (841.79, 2314.30), (842.20, 2315.20),
            (842.66, 2316.07), (849.81, 2328.45), (850.01, 2328.89),
            (850.12, 2329.36), (850.13, 2329.82), (850.05, 2330.28),
            (849.89, 2330.71), (849.65, 2331.11), (849.33, 2331.46),
            (848.93, 2331.74), (839.89, 2336.96), (839.45, 2337.16),
            (838.99, 2337.26), (838.52, 2337.28), (838.07, 2337.20),
            (837.63, 2337.04), (837.24, 2336.80), (836.89, 2336.47),
            (836.60, 2336.08), (811.31, 2292.27), (811.11, 2291.82),
            (811.00, 2291.36), (810.99, 2290.90), (811.07, 2290.44),
            (811.23, 2290.01), (811.47, 2289.61), (811.80, 2289.26),
            (812.19, 2288.98), (851.42, 2266.33), (851.66, 2266.22),
            (851.91, 2266.16), (852.17, 2266.16), (852.42, 2266.20),
            (852.66, 2266.29), (852.88, 2266.42), (853.07, 2266.60),
            (853.23, 2266.82),
        ],
    }, {
        "shape_ids": ("1080460_JUNE26", "1080466_JUNE26", "1080468_JUNE26"),
        "exact": True,
        "forward": True,
        "box": (0, 2240, 980, 2400),
        "path": [
            (853.23, 2266.82), (854.07, 2268.27), (854.53, 2268.91),
            (855.08, 2269.42), (855.72, 2269.81), (856.41, 2270.07),
            (857.14, 2270.19), (857.88, 2270.17), (858.62, 2270.01),
            (859.33, 2269.69), (865.93, 2265.88), (879.14, 2258.35),
            (879.93, 2258.09), (880.73, 2257.93), (881.55, 2257.87),
            (882.37, 2257.93), (883.17, 2258.09), (883.96, 2258.35),
            (884.71, 2258.72), (929.97, 2284.85), (930.72, 2285.22),
            (931.51, 2285.49), (932.31, 2285.65), (933.13, 2285.70),
            (933.95, 2285.65), (934.76, 2285.49), (935.54, 2285.22),
            (936.30, 2284.85), (951.99, 2275.79),
        ],
    }],
    ("lacounty", "13050"): [{   # Avocado Heights/Bassett/West Valinda
        "shape_ids": ("p_531879",),
        "exact": True,
        "forward": True,
        "box": (2660, 1885, 2745.5, 2000),
        "path": [
            (2768.00, 1902.75), (2768.25, 1900.25), (2771.75, 1894.00), (2772.75, 1893.00),
            (2775.50, 1892.50), (2777.75, 1893.50), (2782.00, 1896.00), (2783.50, 1898.25),
            (2783.50, 1900.00), (2779.50, 1907.25), (2779.50, 1909.50), (2780.50, 1911.00),
        ],
    }, {
        "shape_ids": ("p_531880",),
        "exact": True,
        "forward": True,
        "box": (2660, 1885, 2745.5, 2000),
        "path": [
            (2780.50, 1911.00), (2779.50, 1909.50), (2779.50, 1907.25), (2783.50, 1900.00),
            (2783.50, 1898.25), (2782.00, 1896.00), (2777.75, 1893.50), (2775.50, 1892.50),
            (2772.75, 1893.00), (2771.75, 1894.00), (2768.25, 1900.25), (2768.00, 1902.75),
        ],
    }, {
        "shape_ids": ("p_531881",),
        "box": (2500, 1900, 2760, 2080),
        "path": [(2768.00, 1902.80), (2768.00, 1902.90)],
    }, {
        "shape_ids": ("p_531879", "p_531880"),
        "exact": True,
        "box": (2746, 1860, 2830, 1930),
        "path": [
            (2780.50, 1911.00), (2894.25, 1976.75), (2895.75, 1977.25), (2899.50, 1976.50),
            (2901.25, 1975.00), (2924.75, 1934.50),
        ],
    }],
    ("lacounty", "13051"): {   # East Valinda
        "exact": True,
        "box": (2960, 1980, 3160, 2150),
        "path": [
            (2780.50, 1911.00), (2781.00, 1918.00), (2776.50, 1926.00), (2776.00, 1929.25),
            (2776.75, 1931.25), (2778.00, 1932.75), (2790.50, 1939.75),
            (2791.75, 1940.75), (2792.75, 1942.50), (2792.50, 1944.25),
            (2787.75, 1953.00), (2789.00, 1955.75), (2813.00, 1969.75),
            (2814.75, 1970.25), (2817.25, 1969.00), (2822.00, 1960.75),
            (2822.75, 1960.25), (2825.00, 1960.00), (2896.50, 2001.00),
            (2898.25, 2003.00), (2899.25, 2005.50), (2899.25, 2024.00),
            (2901.50, 2027.75), (2905.75, 2030.25), (2909.75, 2031.75),
            (3002.25, 2031.75), (3004.25, 2032.50), (3005.25, 2034.50),
            (3004.75, 2036.25), (2986.25, 2068.75), (2984.50, 2070.25),
            (2980.75, 2071.00), (2979.25, 2070.50), (2936.50, 2045.50),
            (2934.25, 2042.00), (2933.00, 2034.25), (2931.25, 2032.50),
        ],
    },
    ("lacounty", "13315"): {   # Willowbrook B
        "exact": True,
        "box": (1779, 2500, 1806, 2512),
        "path": [(1781.0, 2516.5), (1780.9, 2511.3), (1803.8, 2488.6), (1824.8, 2488.6), (1827.0, 2490.8),
                 (1827.0, 2520.2), (1828.0, 2524.0)],
    },
    ("lacounty", "13065"): [{   # Florence-Firestone/Walnut Park
        "shape_ids": ("p_531926",),
        "exact": True,
        "forward": True,
        "box": (1700, 2240, 1865, 2398),
        "waypoints": [
            ((1738.3, 2247.6), (1753.5, 2257.2)), ((1856.0, 2289.2), (1877.6, 2318.0)),
            ((1850.7, 2334.0), (1875.0, 2341.9)), ((1773.9, 2320.4), (1782.3, 2323.0)),
            ((1755.3, 2389.5), (1765.6, 2390.5)),
        ],
        "path": [
            (1764.5, 2358.0), (1761.3, 2354.7), (1751.9, 2354.7), (1748.6, 2351.4),
            (1748.6, 2324.3), (1745.3, 2321.0), (1721.6, 2321.0), (1718.4, 2317.7),
            (1718.4, 2285.0), (1721.6, 2281.7), (1730.3, 2281.7), (1733.6, 2278.4),
            (1733.6, 2260.1), (1736.9, 2256.9), (1752.2, 2256.9), (1755.5, 2260.1),
            (1755.5, 2287.8), (1758.8, 2291.1), (1821.6, 2291.2), (1840.6, 2296.1),
            (1876.4, 2316.0), (1879.2, 2320.8), (1879.2, 2338.6), (1876.0, 2341.9),
            (1874.1, 2341.9), (1868.3, 2336.1), (1868.3, 2324.7), (1865.0, 2321.4),
            (1785.5, 2321.4), (1782.3, 2324.7), (1782.3, 2387.6), (1779.0, 2390.8),
            (1767.8, 2390.8), (1764.5, 2387.6), (1764.5, 2358.0),
        ],
    }, {
        "shape_ids": ("p_531928",),
        "exact": True,
        "forward": True,
        "box": (1700, 2240, 1865, 2398),
        "waypoints": [
            ((1755.3, 2389.5), (1765.6, 2390.5)), ((1773.9, 2320.4), (1782.3, 2323.0)),
            ((1850.7, 2334.0), (1875.0, 2341.9)), ((1856.0, 2289.2), (1877.6, 2318.0)),
            ((1738.3, 2247.6), (1753.5, 2257.2)),
        ],
        "path": [
            (1764.5, 2358.0), (1764.5, 2387.6), (1767.8, 2390.8), (1779.0, 2390.8),
            (1782.3, 2387.6), (1782.3, 2324.7), (1785.5, 2321.4), (1865.0, 2321.4),
            (1868.3, 2324.7), (1868.3, 2336.1), (1874.1, 2341.9), (1876.0, 2341.9),
            (1879.2, 2338.6), (1879.2, 2320.8), (1876.4, 2316.0), (1840.6, 2296.1),
            (1821.6, 2291.2), (1758.8, 2291.1), (1755.5, 2287.8), (1755.5, 2260.1),
            (1752.2, 2256.9), (1736.9, 2256.9), (1733.6, 2260.1), (1733.6, 2278.4),
            (1730.3, 2281.7), (1721.6, 2281.7), (1718.4, 2285.0), (1718.4, 2317.7),
            (1721.6, 2321.0), (1745.3, 2321.0), (1748.6, 2324.3), (1748.6, 2351.4),
            (1751.9, 2354.7), (1761.3, 2354.7), (1764.5, 2358.0),
        ],
    }],
    ("lacounty", "13057"): [{
        "shape_ids": ("p_531943",),
        "exact": True,
        "forward": True,
        "box": (1900, 1800, 2260, 2200),
        "path": [
            (2080.03, 2018.30), (2145.53, 2018.37), (2153.49, 2019.09),
            (2162.75, 2021.17), (2171.24, 2024.15), (2177.02, 2027.11),
            (2191.75, 2035.60), (2192.87, 2036.58), (2193.49, 2038.45),
            (2193.17, 2039.90), (2183.18, 2057.23), (2182.76, 2059.63),
            (2184.15, 2061.63), (2200.72, 2070.92), (2202.16, 2072.26),
            (2202.59, 2073.69), (2202.33, 2075.15), (2196.39, 2085.57),
            (2196.06, 2087.02), (2196.43, 2088.46), (2197.42, 2089.56),
            (2203.49, 2093.02), (2204.23, 2094.31), (2204.30, 2095.79),
            (2180.89, 2136.50), (2179.08, 2137.29), (2177.15, 2136.91),
            (2165.46, 2130.16), (2164.39, 2129.12), (2163.89, 2127.73),
            (2164.49, 2125.36), (2179.68, 2098.91), (2180.13, 2096.97),
            (2180.03, 2095.48), (2178.71, 2092.82), (2177.17, 2091.56),
            (2119.57, 2058.32), (2107.71, 2051.93), (2106.32, 2052.31),
            (2105.71, 2054.14), (2104.90, 2119.11), (2103.71, 2120.67),
            (2101.84, 2121.29), (2090.34, 2121.28), (2088.17, 2120.17),
            (2087.37, 2117.86), (2087.22, 2044.38), (2084.42, 2043.67),
            (2077.96, 2043.01), (2049.96, 2043.02), (2048.27, 2042.09),
            (2047.53, 2040.27), (2047.53, 2024.78), (2048.52, 2021.97),
            (2050.55, 2019.78), (2052.79, 2018.70), (2054.76, 2018.41),
            (2080.03, 2018.30),
        ],
    }, {
        "shape_ids": ("p_531942",),
        "exact": True,
        "forward": True,
        "box": (1900, 1800, 2260, 2200),
        "path": [
            (2080.03, 2018.30), (2054.76, 2018.41), (2052.79, 2018.70),
            (2050.55, 2019.78), (2048.52, 2021.97), (2047.53, 2024.78),
            (2047.53, 2040.27), (2048.27, 2042.09), (2049.96, 2043.02),
            (2077.96, 2043.01), (2084.42, 2043.67), (2087.22, 2044.38),
            (2087.37, 2117.86), (2088.17, 2120.17), (2090.34, 2121.28),
            (2101.84, 2121.29), (2103.71, 2120.67), (2104.90, 2119.11),
            (2105.71, 2054.14), (2106.32, 2052.31), (2107.71, 2051.93),
            (2119.57, 2058.32), (2177.17, 2091.56), (2178.71, 2092.82),
            (2180.03, 2095.48), (2180.13, 2096.97), (2179.68, 2098.91),
            (2164.49, 2125.36), (2163.89, 2127.73), (2164.39, 2129.12),
            (2165.46, 2130.16), (2177.15, 2136.91), (2179.08, 2137.29),
            (2180.89, 2136.50), (2204.30, 2095.79), (2204.23, 2094.31),
            (2203.49, 2093.02), (2197.42, 2089.56), (2196.43, 2088.46),
            (2196.06, 2087.02), (2196.39, 2085.57), (2202.33, 2075.15),
            (2202.59, 2073.69), (2202.16, 2072.26), (2200.72, 2070.92),
            (2184.15, 2061.63), (2182.76, 2059.63), (2183.18, 2057.23),
            (2193.17, 2039.90), (2193.49, 2038.45), (2192.87, 2036.58),
            (2191.75, 2035.60), (2177.02, 2027.11), (2171.24, 2024.15),
            (2162.75, 2021.17), (2153.49, 2019.09), (2145.53, 2018.37),
            (2080.03, 2018.30),
        ],
    }],
    ("lacounty", "13055"): [{
        "shape_ids": ("p_531940",),
        "exact": True,
        "forward": True,
        "box": (1900, 1800, 2260, 2200),
        "path": [
            (2080.03, 2018.30), (2053.54, 2018.53), (2050.37, 2019.92),
            (2048.18, 2022.61), (2047.46, 2026.00), (2047.57, 2095.49),
            (2046.94, 2097.38), (2045.81, 2099.02), (2042.94, 2100.97),
            (2040.50, 2101.43), (2029.00, 2101.47), (2027.18, 2102.21),
            (2026.28, 2103.40), (2025.98, 2104.85), (2025.71, 2140.35),
            (2025.36, 2141.79), (2024.39, 2142.93), (2022.54, 2143.58),
            (2009.04, 2143.59), (2007.59, 2143.28), (2006.43, 2142.34),
            (2005.73, 2140.50), (2005.70, 2117.00), (2005.29, 2115.58),
            (2003.85, 2114.23), (2002.40, 2113.91), (1968.40, 2113.91),
            (1966.94, 2113.61), (1965.77, 2112.70), (1965.03, 2110.37),
            (1965.20, 2045.39), (1966.36, 2043.80), (1968.22, 2043.16),
            (1993.72, 2043.10), (1995.78, 2041.80), (1996.42, 2039.44),
            (1996.39, 2025.94), (1995.95, 2024.52), (1994.92, 2023.45),
            (1993.02, 2022.92), (1968.52, 2022.89), (1967.13, 2022.37),
            (1966.12, 2021.28), (1965.67, 2019.36), (1965.52, 1989.36),
            (1965.80, 1987.90), (1966.70, 1986.72), (1969.01, 1985.96),
            (2029.00, 1986.10), (2030.01, 1987.11), (2029.83, 1988.56),
            (2023.35, 1999.83), (2022.07, 2003.61), (2021.79, 2015.09),
            (2022.14, 2016.53), (2023.11, 2017.66), (2024.97, 2018.29),
            (2080.03, 2018.30),
        ],
    }, {
        "shape_ids": ("p_531941",),
        "exact": True,
        "forward": True,
        "box": (1900, 1800, 2260, 2200),
        "path": [
            (2080.03, 2018.30), (2024.97, 2018.29), (2023.11, 2017.66),
            (2022.14, 2016.53), (2021.79, 2015.09), (2022.07, 2003.61),
            (2023.35, 1999.83), (2029.83, 1988.56), (2030.01, 1987.11),
            (2029.00, 1986.10), (1969.01, 1985.96), (1966.70, 1986.72),
            (1965.80, 1987.90), (1965.52, 1989.36), (1965.67, 2019.36),
            (1966.12, 2021.28), (1967.13, 2022.37), (1968.52, 2022.89),
            (1993.02, 2022.92), (1994.92, 2023.45), (1995.95, 2024.52),
            (1996.39, 2025.94), (1996.42, 2039.44), (1995.78, 2041.80),
            (1993.72, 2043.10), (1968.22, 2043.16), (1966.36, 2043.80),
            (1965.20, 2045.39), (1965.03, 2110.37), (1965.77, 2112.70),
            (1966.94, 2113.61), (1968.40, 2113.91), (2002.40, 2113.91),
            (2003.85, 2114.23), (2005.29, 2115.58), (2005.70, 2117.00),
            (2005.73, 2140.50), (2006.43, 2142.34), (2007.59, 2143.28),
            (2009.04, 2143.59), (2022.54, 2143.58), (2024.39, 2142.93),
            (2025.36, 2141.79), (2025.71, 2140.35), (2025.98, 2104.85),
            (2026.28, 2103.40), (2027.18, 2102.21), (2029.00, 2101.47),
            (2040.50, 2101.43), (2042.94, 2100.97), (2045.81, 2099.02),
            (2046.94, 2097.38), (2047.57, 2095.49), (2047.46, 2026.00),
            (2048.18, 2022.61), (2050.37, 2019.92), (2053.54, 2018.53),
            (2080.03, 2018.30),
        ],
    }],
    ("lacounty", "13056"): [{
        "shape_ids": ("p_531938",),
        "exact": True,
        "forward": True,
        "box": (1900, 1800, 2260, 2200),
        "path": [
            (2080.03, 2018.30), (2081.82, 2017.46), (2082.82, 2015.76),
            (2082.93, 2003.77), (2083.95, 1999.40), (2098.82, 1973.36),
            (2098.90, 1971.91), (2098.27, 1971.17), (2096.82, 1970.88),
            (2010.82, 1970.88), (2008.90, 1970.41), (2007.59, 1968.95),
            (2007.30, 1967.49), (2007.30, 1952.49), (2008.23, 1950.24),
            (2010.46, 1949.26), (2027.95, 1949.17), (2029.98, 1947.81),
            (2030.56, 1945.93), (2030.56, 1925.93), (2029.72, 1922.57),
            (2027.16, 1919.54), (2013.27, 1911.65), (2012.25, 1910.57),
            (2011.69, 1909.19), (2011.62, 1871.69), (2011.93, 1870.25),
            (2013.06, 1869.30), (2050.04, 1869.11), (2050.94, 1868.71),
            (2051.73, 1867.48), (2051.81, 1859.00), (2051.60, 1943.50),
            (2051.98, 1945.44), (2053.23, 1946.97), (2054.57, 1947.63),
            (2056.05, 1947.78), (2113.05, 1947.89), (2114.45, 1948.40),
            (2115.57, 1949.39), (2116.25, 1950.72), (2116.31, 1952.70),
            (2106.89, 1968.58), (2106.91, 1970.03), (2107.64, 1970.66),
            (2165.61, 1970.84), (2167.50, 1971.41), (2168.72, 1972.95),
            (2168.94, 2006.93), (2168.30, 2008.27), (2167.69, 2019.24),
            (2166.37, 2021.27), (2163.43, 2021.33), (2153.68, 2019.12),
            (2145.73, 2018.37), (2080.03, 2018.30),
        ],
    }, {
        "shape_ids": ("p_531939",),
        "exact": True,
        "forward": True,
        "box": (1900, 1800, 2260, 2200),
        "path": [
            (2080.03, 2018.30), (2145.73, 2018.37), (2153.68, 2019.12),
            (2163.43, 2021.33), (2166.37, 2021.27), (2167.69, 2019.24),
            (2168.30, 2008.27), (2168.94, 2006.93), (2168.72, 1972.95),
            (2167.50, 1971.41), (2165.61, 1970.84), (2107.64, 1970.66),
            (2106.91, 1970.03), (2106.89, 1968.58), (2116.31, 1952.70),
            (2116.25, 1950.72), (2115.57, 1949.39), (2114.45, 1948.40),
            (2113.05, 1947.89), (2056.05, 1947.78), (2054.57, 1947.63),
            (2053.23, 1946.97), (2051.98, 1945.44), (2051.60, 1943.50),
            (2051.81, 1859.00), (2051.73, 1867.48), (2050.94, 1868.71),
            (2050.04, 1869.11), (2013.06, 1869.30), (2011.93, 1870.25),
            (2011.62, 1871.69), (2011.69, 1909.19), (2012.25, 1910.57),
            (2013.27, 1911.65), (2027.16, 1919.54), (2029.72, 1922.57),
            (2030.56, 1925.93), (2030.56, 1945.93), (2029.98, 1947.81),
            (2027.95, 1949.17), (2010.46, 1949.26), (2008.23, 1950.24),
            (2007.30, 1952.49), (2007.30, 1967.49), (2007.59, 1968.95),
            (2008.90, 1970.41), (2010.82, 1970.88), (2096.82, 1970.88),
            (2098.27, 1971.17), (2098.90, 1971.91), (2098.82, 1973.36),
            (2083.95, 1999.40), (2082.93, 2003.77), (2082.82, 2015.76),
            (2081.82, 2017.46), (2080.03, 2018.30),
        ],
    }],
    ("lynwood", "49"): {
        "exact": True,
        "forward": True,
        "box": (1700, 2380, 2100, 2700),
        "path": [
            (1926.55, 2505.90), (1923.59, 2505.62), (1922.39, 2504.74),
            (1921.72, 2503.41), (1921.59, 2488.42), (1921.47, 2487.43),
            (1920.61, 2486.99), (1807.09, 2486.99), (1932.59, 2486.99),
            (1933.28, 2487.54), (1932.27, 2488.63), (1931.83, 2490.05),
            (1931.69, 2503.53), (1930.95, 2504.83), (1929.73, 2505.67),
            (1926.55, 2505.90),
        ],
    },
    ("lynwood", "48"): {
        "exact": True,
        "forward": True,
        "box": (1700, 2380, 2100, 2700),
        "path": [
            (1926.55, 2505.90), (1930.00, 2505.55), (1931.62, 2503.73),
            (1931.82, 2490.25), (1932.16, 2488.81), (1933.11, 2487.67),
            (1934.47, 2487.05), (1936.96, 2486.99), (1937.86, 2487.35),
            (1962.13, 2529.33), (1963.40, 2532.59), (1963.85, 2535.54),
            (1964.20, 2582.54), (1964.50, 2584.00), (1965.41, 2585.18),
            (1967.24, 2585.91), (1998.24, 2585.93), (2000.55, 2586.72),
            (2001.43, 2587.91), (2001.71, 2589.37), (2001.70, 2616.87),
            (2001.00, 2618.67), (2000.06, 2618.92), (1998.66, 2618.44),
            (1921.98, 2574.27), (1920.55, 2574.45), (1919.76, 2575.67),
            (1919.26, 2587.16), (1918.35, 2588.84), (1917.42, 2589.13),
            (1898.92, 2589.13), (1897.07, 2588.46), (1895.94, 2586.84),
            (1895.80, 2574.36), (1895.53, 2573.41), (1894.83, 2572.72),
            (1877.37, 2572.44), (1876.09, 2571.75), (1875.66, 2570.35),
            (1875.66, 2542.85), (1875.54, 2533.86), (1875.19, 2532.41),
            (1874.22, 2531.28), (1872.87, 2530.68), (1853.87, 2530.61),
            (1850.64, 2529.38), (1849.25, 2527.97), (1846.71, 2523.66),
            (1838.66, 2509.83), (1837.59, 2507.04), (1837.11, 2503.58),
            (1837.11, 2439.08), (1837.91, 2436.77), (1839.12, 2435.91),
            (1840.58, 2435.64), (1854.58, 2435.66), (1856.41, 2436.39),
            (1857.31, 2437.57), (1857.60, 2439.03), (1857.60, 2466.03),
            (1857.95, 2467.48), (1858.90, 2468.62), (1860.75, 2469.29),
            (1872.72, 2469.06), (1874.52, 2468.21), (1875.99, 2466.86),
            (1894.39, 2435.93), (1895.00, 2433.00), (1894.51, 2430.06),
            (1893.37, 2426.75), (1890.72, 2421.37), (1894.03, 2428.43),
            (1895.53, 2435.26), (1895.99, 2441.23), (1895.62, 2453.73),
            (1895.91, 2459.68), (1896.83, 2460.85), (1898.17, 2461.51),
            (1906.13, 2461.89), (1907.89, 2462.81), (1909.28, 2464.24),
            (1919.74, 2482.44), (1920.94, 2485.18), (1921.60, 2488.61),
            (1921.76, 2503.60), (1923.31, 2505.48), (1926.55, 2505.90),
        ],
    },
    ("lynwood", "47"): {
        "exact": True,
        "forward": True,
        "box": (1700, 2380, 2100, 2700),
        "path": [
            (1926.55, 2505.90), (1930.00, 2505.55), (1931.62, 2503.73),
            (1931.82, 2490.25), (1932.16, 2488.81), (1933.11, 2487.67),
            (1934.47, 2487.05), (1936.96, 2486.99), (1937.86, 2487.35),
            (1962.37, 2529.77), (1963.40, 2532.59), (1963.85, 2535.54),
            (1964.20, 2582.54), (1965.06, 2584.83), (1966.27, 2585.68),
            (1967.74, 2585.93), (1990.74, 2585.91), (1993.01, 2585.04),
            (1993.84, 2583.80), (1994.07, 2582.33), (1994.17, 2527.84),
            (1994.87, 2526.53), (1996.54, 2525.50), (2002.03, 2525.38),
            (2003.45, 2524.94), (2004.78, 2523.48), (2005.07, 2521.52),
            (2004.94, 2506.03), (2004.21, 2504.74), (2002.98, 2503.90),
            (1996.52, 2503.56), (1994.55, 2502.14), (1994.04, 2500.23),
            (1994.04, 2490.23), (1993.43, 2488.36), (1992.31, 2487.38),
            (1990.38, 2486.98), (1934.39, 2487.07), (1932.68, 2488.05),
            (1931.85, 2489.84), (1931.59, 2503.80), (1929.92, 2505.59),
            (1926.55, 2505.90),
        ],
    },
    ("lynwood", "46"): {
        "exact": True,
        "forward": True,
        "box": (1700, 2380, 2100, 2700),
        "path": [
            (1926.55, 2505.90), (1930.00, 2505.55), (1931.62, 2503.73),
            (1931.86, 2489.76), (1932.42, 2488.38), (1933.53, 2487.39),
            (1936.96, 2486.99), (1937.92, 2487.40), (1943.07, 2496.54),
            (1921.71, 2533.28), (1920.49, 2536.02), (1919.81, 2539.44),
            (1919.33, 2569.41), (1918.13, 2570.97), (1916.25, 2571.58),
            (1899.25, 2571.58), (1897.80, 2571.25), (1896.66, 2570.29),
            (1896.02, 2568.44), (1896.28, 2546.94), (1895.79, 2545.58),
            (1894.49, 2544.92), (1878.49, 2544.89), (1876.68, 2544.12),
            (1875.67, 2542.44), (1875.66, 2494.44), (1876.08, 2492.00),
            (1877.77, 2489.55), (1882.05, 2487.00), (1894.55, 2486.99),
            (1895.32, 2487.50), (1895.35, 2529.99), (1895.56, 2464.57),
            (1896.35, 2462.77), (1898.02, 2461.72), (1905.99, 2461.85),
            (1907.77, 2462.73), (1909.20, 2464.11), (1920.37, 2483.64),
            (1921.60, 2488.47), (1921.73, 2503.46), (1922.42, 2504.77),
            (1923.63, 2505.64), (1926.55, 2505.90),
        ],
    },
    ("lynwood", "45"): {
        "exact": True,
        "forward": True,
        "box": (1700, 2380, 2100, 2700),
        "path": [
            (1926.55, 2505.90), (1923.59, 2505.62), (1922.39, 2504.74),
            (1921.72, 2503.41), (1921.59, 2488.42), (1921.47, 2487.43),
            (1920.61, 2486.99), (1807.09, 2486.99), (1932.59, 2486.99),
            (1933.28, 2487.54), (1932.27, 2488.63), (1931.83, 2490.05),
            (1931.69, 2503.53), (1930.95, 2504.83), (1929.73, 2505.67),
            (1926.55, 2505.90),
        ],
    },
    ("lynwood", "44"): {
        "exact": True,
        "forward": True,
        "box": (1700, 2380, 2100, 2700),
        "path": [
            (1926.55, 2505.90), (1930.00, 2505.55), (1931.62, 2503.73),
            (1931.82, 2490.25), (1932.16, 2488.81), (1933.11, 2487.67),
            (1934.47, 2487.05), (1936.96, 2486.99), (1937.86, 2487.35),
            (1962.13, 2529.33), (1963.40, 2532.59), (1963.85, 2535.54),
            (1964.20, 2582.54), (1964.50, 2584.00), (1965.41, 2585.18),
            (1967.24, 2585.91), (1998.24, 2585.93), (2000.55, 2586.72),
            (2001.43, 2587.91), (2001.71, 2589.37), (2001.70, 2616.87),
            (2001.00, 2618.67), (2000.06, 2618.92), (1998.66, 2618.44),
            (1921.98, 2574.27), (1920.55, 2574.45), (1919.76, 2575.67),
            (1919.26, 2587.16), (1918.35, 2588.84), (1917.42, 2589.13),
            (1898.92, 2589.13), (1897.07, 2588.46), (1895.94, 2586.84),
            (1895.80, 2574.36), (1895.53, 2573.41), (1894.83, 2572.72),
            (1877.37, 2572.44), (1876.09, 2571.75), (1875.66, 2570.35),
            (1875.66, 2542.85), (1875.54, 2533.86), (1875.19, 2532.41),
            (1874.22, 2531.28), (1872.87, 2530.68), (1853.87, 2530.61),
            (1850.64, 2529.38), (1849.25, 2527.97), (1846.71, 2523.66),
            (1838.66, 2509.83), (1837.59, 2507.04), (1837.11, 2503.58),
            (1837.11, 2439.08), (1837.91, 2436.77), (1839.12, 2435.91),
            (1840.58, 2435.64), (1854.58, 2435.66), (1856.41, 2436.39),
            (1857.31, 2437.57), (1857.60, 2439.03), (1857.60, 2466.03),
            (1857.95, 2467.48), (1858.90, 2468.62), (1860.75, 2469.29),
            (1872.72, 2469.06), (1874.52, 2468.21), (1875.99, 2466.86),
            (1894.39, 2435.93), (1895.00, 2433.00), (1894.51, 2430.06),
            (1893.37, 2426.75), (1890.72, 2421.37), (1894.03, 2428.43),
            (1895.53, 2435.26), (1895.99, 2441.23), (1895.62, 2453.73),
            (1895.91, 2459.68), (1896.83, 2460.85), (1898.17, 2461.51),
            (1906.13, 2461.89), (1907.89, 2462.81), (1909.28, 2464.24),
            (1919.74, 2482.44), (1920.94, 2485.18), (1921.60, 2488.61),
            (1921.76, 2503.60), (1923.31, 2505.48), (1926.55, 2505.90),
        ],
    },
    ("lynwood", "43"): {
        "exact": True,
        "forward": True,
        "box": (1700, 2380, 2100, 2700),
        "path": [
            (1926.55, 2505.90), (1930.00, 2505.55), (1931.62, 2503.73),
            (1931.82, 2490.25), (1932.16, 2488.81), (1933.11, 2487.67),
            (1934.47, 2487.05), (1936.96, 2486.99), (1937.86, 2487.35),
            (1962.37, 2529.77), (1963.40, 2532.59), (1963.85, 2535.54),
            (1964.20, 2582.54), (1965.06, 2584.83), (1966.27, 2585.68),
            (1967.74, 2585.93), (1990.74, 2585.91), (1993.01, 2585.04),
            (1993.84, 2583.80), (1994.07, 2582.33), (1994.17, 2527.84),
            (1994.87, 2526.53), (1996.54, 2525.50), (2002.03, 2525.38),
            (2003.45, 2524.94), (2004.78, 2523.48), (2005.07, 2521.52),
            (2004.94, 2506.03), (2004.21, 2504.74), (2002.98, 2503.90),
            (1996.52, 2503.56), (1994.55, 2502.14), (1994.04, 2500.23),
            (1994.04, 2490.23), (1993.43, 2488.36), (1992.31, 2487.38),
            (1990.38, 2486.98), (1934.39, 2487.07), (1932.68, 2488.05),
            (1931.85, 2489.84), (1931.59, 2503.80), (1929.92, 2505.59),
            (1926.55, 2505.90),
        ],
    },
    ("lynwood", "42"): {
        "exact": True,
        "forward": True,
        "box": (1700, 2380, 2100, 2700),
        "path": [
            (1926.55, 2505.90), (1930.00, 2505.55), (1931.62, 2503.73),
            (1931.86, 2489.76), (1932.42, 2488.38), (1933.53, 2487.39),
            (1936.96, 2486.99), (1937.92, 2487.40), (1943.07, 2496.54),
            (1921.71, 2533.28), (1920.49, 2536.02), (1919.81, 2539.44),
            (1919.33, 2569.41), (1918.13, 2570.97), (1916.25, 2571.58),
            (1899.25, 2571.58), (1897.80, 2571.25), (1896.66, 2570.29),
            (1896.02, 2568.44), (1896.28, 2546.94), (1895.79, 2545.58),
            (1894.49, 2544.92), (1878.49, 2544.89), (1876.68, 2544.12),
            (1875.67, 2542.44), (1875.66, 2494.44), (1876.08, 2492.00),
            (1877.77, 2489.55), (1882.05, 2487.00), (1894.55, 2486.99),
            (1895.32, 2487.50), (1895.35, 2529.99), (1895.56, 2464.57),
            (1896.35, 2462.77), (1898.02, 2461.72), (1905.99, 2461.85),
            (1907.77, 2462.73), (1909.20, 2464.11), (1920.37, 2483.64),
            (1921.60, 2488.47), (1921.73, 2503.46), (1922.42, 2504.77),
            (1923.63, 2505.64), (1926.55, 2505.90),
        ],
    },
    ("huntingtonpark", "HuntingtonParkExpress"): [{
        "shape_ids": ("p_914785",),
        "exact": True,
        "forward": True,
        "box": (1720, 2150, 2010, 2400),
        "path": [
            (1900.98, 2259.57), (1899.79, 2260.94), (1899.49, 2262.31),
            (1899.49, 2284.81), (1900.02, 2286.64), (1900.98, 2287.61),
            (1902.28, 2288.10), (1916.79, 2288.17), (1918.77, 2289.26),
            (1919.54, 2290.93), (1919.58, 2338.91), (1918.77, 2341.12),
            (1916.79, 2342.21), (1906.76, 2342.25), (1905.39, 2341.95),
            (1904.30, 2341.12), (1903.63, 2339.92), (1903.50, 2313.60),
            (1901.90, 2307.50), (1891.90, 2289.40), (1890.56, 2285.50),
            (1890.60, 2262.26), (1890.32, 2260.86), (1889.15, 2259.50),
            (1887.38, 2258.97), (1875.97, 2259.00), (1874.67, 2259.50),
            (1873.48, 2260.86), (1873.18, 2262.24), (1873.18, 2302.63),
            (1872.72, 2304.14), (1871.54, 2304.65), (1863.84, 2300.47),
            (1862.40, 2298.87), (1861.69, 2297.37), (1861.39, 2274.50),
            (1860.89, 2273.20), (1859.53, 2272.01), (1858.15, 2271.71),
            (1810.66, 2271.71), (1808.51, 2270.90), (1807.40, 2268.92),
            (1807.47, 2263.36), (1808.45, 2261.83), (1809.65, 2261.17),
            (1838.46, 2261.03), (1839.83, 2260.72), (1840.92, 2259.90),
            (1841.73, 2257.76), (1841.76, 2230.61), (1842.53, 2228.95),
            (1844.52, 2227.85), (1855.76, 2227.85), (1857.74, 2228.95),
            (1858.55, 2231.09), (1858.68, 2244.75), (1859.67, 2246.28),
            (1861.82, 2247.08), (1868.01, 2247.05), (1869.31, 2246.55),
            (1870.27, 2245.59), (1870.80, 2243.81), (1870.83, 2230.61),
            (1871.60, 2228.95), (1873.59, 2227.85), (1940.02, 2227.82),
            (1941.40, 2228.12), (1942.76, 2229.31), (1943.29, 2231.09),
            (1943.15, 2236.68), (1942.49, 2237.88), (1941.40, 2238.70),
            (1940.02, 2239.00), (1921.18, 2239.00), (1919.80, 2239.31),
            (1918.71, 2240.13), (1917.91, 2242.27), (1917.87, 2256.26),
            (1916.78, 2258.24), (1915.12, 2259.01), (1902.76, 2259.05),
            (1900.98, 2259.57),
        ],
    }, {
        "shape_ids": ("6rin",),
        "exact": True,
        "forward": True,
        "box": (1720, 2150, 2010, 2400),
        "path": [
            (1900.98, 2259.57), (1902.76, 2259.05), (1915.12, 2259.01),
            (1916.78, 2258.24), (1917.87, 2256.26), (1917.91, 2242.27),
            (1918.71, 2240.13), (1919.80, 2239.31), (1921.18, 2239.00),
            (1940.02, 2239.00), (1941.40, 2238.70), (1942.76, 2237.51),
            (1943.29, 2235.59), (1943.15, 2230.15), (1942.49, 2228.95),
            (1941.40, 2228.12), (1940.02, 2227.82), (1873.59, 2227.85),
            (1871.60, 2228.95), (1870.83, 2230.61), (1870.80, 2243.81),
            (1870.27, 2245.59), (1869.31, 2246.55), (1868.01, 2247.05),
            (1861.82, 2247.08), (1859.67, 2246.28), (1858.68, 2244.75),
            (1858.55, 2231.09), (1857.74, 2228.95), (1855.76, 2227.85),
            (1844.52, 2227.85), (1842.53, 2228.95), (1841.76, 2230.61),
            (1841.73, 2257.26), (1841.59, 2258.70), (1840.92, 2259.90),
            (1839.83, 2260.72), (1838.46, 2261.03), (1809.65, 2261.17),
            (1808.45, 2261.83), (1807.47, 2263.36), (1807.40, 2268.92),
            (1808.51, 2270.90), (1810.66, 2271.71), (1858.15, 2271.71),
            (1859.53, 2272.01), (1860.89, 2273.20), (1861.39, 2274.50),
            (1861.69, 2297.37), (1862.40, 2298.87), (1863.84, 2300.47),
            (1871.54, 2304.65), (1872.72, 2304.14), (1873.18, 2302.63),
            (1873.18, 2262.24), (1873.48, 2260.86), (1874.67, 2259.50),
            (1875.97, 2259.00), (1887.38, 2258.97), (1889.15, 2259.50),
            (1890.32, 2260.86), (1890.60, 2262.26), (1890.56, 2285.50),
            (1891.90, 2289.40), (1901.90, 2307.50), (1903.50, 2313.60),
            (1903.63, 2339.92), (1904.30, 2341.12), (1905.39, 2341.95),
            (1906.76, 2342.25), (1916.79, 2342.21), (1918.77, 2341.12),
            (1919.58, 2338.91), (1919.54, 2290.93), (1918.77, 2289.26),
            (1916.79, 2288.17), (1902.28, 2288.10), (1900.98, 2287.61),
            (1900.02, 2286.64), (1899.49, 2284.81), (1899.49, 2262.31),
            (1899.79, 2260.94), (1900.98, 2259.57),
        ],
    }],
    ("baldwinpark", "8930"): {
        "exact": True,
        "forward": True,
        "box": (2600, 1560, 3000, 1920),
        "path": [
            (2839.18, 1737.47), (2839.18, 1697.97), (2839.71, 1696.19),
            (2840.68, 1695.23), (2842.45, 1694.70), (2926.42, 1694.67),
            (2928.08, 1693.90), (2929.17, 1691.91), (2929.21, 1680.83),
            (2928.90, 1679.46), (2927.71, 1678.09), (2925.78, 1677.56),
            (2863.80, 1677.53), (2862.14, 1676.76), (2861.32, 1675.67),
            (2860.98, 1671.97), (2860.21, 1670.31), (2859.12, 1669.49),
            (2857.45, 1669.18), (2837.00, 1669.32), (2835.80, 1669.99),
            (2834.98, 1671.08), (2834.64, 1674.77), (2834.15, 1676.07),
            (2833.18, 1677.03), (2831.89, 1677.53), (2811.44, 1677.53),
            (2809.78, 1676.76), (2808.69, 1674.77), (2808.66, 1663.27),
            (2808.13, 1661.49), (2807.16, 1660.53), (2805.87, 1660.04),
            (2801.51, 1660.04), (2799.85, 1660.80), (2798.76, 1662.79),
            (2798.70, 1671.33), (2797.54, 1676.01), (2780.62, 1705.37),
            (2779.13, 1706.42), (2777.78, 1706.57), (2771.15, 1703.09),
            (2769.52, 1702.81), (2767.40, 1703.05), (2758.72, 1707.95),
            (2757.40, 1709.71), (2756.75, 1711.70), (2756.72, 1746.90),
            (2757.25, 1748.68), (2758.62, 1749.86), (2760.12, 1750.17),
            (2782.60, 1750.21), (2784.26, 1750.97), (2785.25, 1752.50),
            (2785.39, 1788.06), (2784.66, 1790.66), (2783.37, 1792.36),
            (2782.11, 1793.23), (2698.53, 1841.52), (2697.08, 1843.15),
            (2696.16, 1845.63), (2696.13, 1854.12), (2696.59, 1855.63),
            (2697.77, 1856.13), (2698.54, 1855.95), (2722.93, 1841.77),
            (2726.11, 1841.08), (2728.83, 1841.81), (2743.78, 1850.10),
            (2745.35, 1851.70), (2746.16, 1853.66), (2745.95, 1855.56),
            (2745.19, 1856.89), (2745.49, 1857.46), (2758.48, 1849.96),
            (2761.68, 1849.21), (2764.29, 1849.88), (2783.10, 1860.72),
            (2784.93, 1860.88), (2786.54, 1860.06), (2826.31, 1791.60),
            (2830.18, 1788.02), (2849.37, 1776.90), (2851.33, 1774.31),
            (2851.79, 1772.27), (2851.79, 1762.92), (2850.99, 1760.78),
            (2849.00, 1759.68), (2844.02, 1759.62), (2841.55, 1759.87),
            (2839.16, 1761.22), (2838.65, 1760.74), (2839.17, 1757.91),
            (2839.18, 1737.47),
        ],
    },
    ("baldwinpark", "8929"): {
        "exact": True,
        "forward": True,
        "box": (2600, 1560, 3000, 1920),
        "path": [
            (2839.18, 1737.47), (2839.18, 1697.97), (2839.71, 1696.19),
            (2840.68, 1695.23), (2842.45, 1694.70), (2926.42, 1694.67),
            (2928.08, 1693.90), (2929.17, 1691.91), (2929.21, 1680.83),
            (2928.90, 1679.46), (2927.71, 1678.09), (2925.78, 1677.56),
            (2863.80, 1677.53), (2862.14, 1676.76), (2861.32, 1675.67),
            (2860.98, 1671.97), (2860.21, 1670.31), (2859.12, 1669.49),
            (2857.45, 1669.18), (2837.00, 1669.32), (2835.80, 1669.99),
            (2834.98, 1671.08), (2834.64, 1674.77), (2834.15, 1676.07),
            (2833.18, 1677.03), (2831.89, 1677.53), (2811.44, 1677.53),
            (2809.78, 1676.76), (2808.69, 1674.77), (2808.66, 1663.27),
            (2808.13, 1661.49), (2807.16, 1660.53), (2805.87, 1660.04),
            (2801.51, 1660.04), (2799.85, 1660.80), (2798.76, 1662.79),
            (2798.70, 1671.33), (2797.54, 1676.01), (2780.62, 1705.37),
            (2779.13, 1706.42), (2777.78, 1706.57), (2771.15, 1703.09),
            (2769.52, 1702.81), (2767.40, 1703.05), (2758.72, 1707.95),
            (2757.40, 1709.71), (2756.75, 1711.70), (2756.72, 1746.90),
            (2757.25, 1748.68), (2758.62, 1749.86), (2760.12, 1750.17),
            (2782.60, 1750.21), (2784.26, 1750.97), (2785.25, 1752.50),
            (2785.39, 1788.06), (2784.66, 1790.66), (2783.37, 1792.36),
            (2782.11, 1793.23), (2698.53, 1841.52), (2697.08, 1843.15),
            (2696.16, 1845.63), (2696.13, 1854.12), (2696.59, 1855.63),
            (2697.77, 1856.13), (2698.54, 1855.95), (2722.93, 1841.77),
            (2726.11, 1841.08), (2728.83, 1841.81), (2743.78, 1850.10),
            (2745.35, 1851.70), (2746.16, 1853.66), (2745.95, 1855.56),
            (2745.19, 1856.89), (2745.49, 1857.46), (2758.48, 1849.96),
            (2761.68, 1849.21), (2764.29, 1849.88), (2783.10, 1860.72),
            (2784.93, 1860.88), (2786.54, 1860.06), (2826.31, 1791.60),
            (2830.18, 1788.02), (2849.37, 1776.90), (2851.33, 1774.31),
            (2851.79, 1772.27), (2851.79, 1762.92), (2850.99, 1760.78),
            (2849.00, 1759.68), (2844.02, 1759.62), (2841.55, 1759.87),
            (2839.16, 1761.22), (2838.65, 1760.74), (2839.17, 1757.91),
            (2839.18, 1737.47),
        ],
    },
    ("baldwinpark", "8928"): {
        "exact": True,
        "forward": True,
        "box": (2600, 1560, 3000, 1920),
        "path": [
            (2839.18, 1737.47), (2839.18, 1697.97), (2839.71, 1696.19),
            (2840.68, 1695.23), (2842.45, 1694.70), (2926.42, 1694.67),
            (2928.08, 1693.90), (2929.17, 1691.91), (2929.21, 1680.83),
            (2928.90, 1679.46), (2927.71, 1678.09), (2925.78, 1677.56),
            (2863.80, 1677.53), (2862.14, 1676.76), (2861.32, 1675.67),
            (2860.98, 1671.97), (2860.21, 1670.31), (2859.12, 1669.49),
            (2857.45, 1669.18), (2837.00, 1669.32), (2835.80, 1669.99),
            (2834.98, 1671.08), (2834.64, 1674.77), (2834.15, 1676.07),
            (2833.18, 1677.03), (2831.89, 1677.53), (2811.44, 1677.53),
            (2809.78, 1676.76), (2808.69, 1674.77), (2808.66, 1663.27),
            (2808.13, 1661.49), (2807.16, 1660.53), (2805.87, 1660.04),
            (2801.51, 1660.04), (2799.85, 1660.80), (2798.76, 1662.79),
            (2798.70, 1671.33), (2797.54, 1676.01), (2780.62, 1705.37),
            (2779.13, 1706.42), (2777.78, 1706.57), (2771.15, 1703.09),
            (2769.52, 1702.81), (2767.40, 1703.05), (2758.72, 1707.95),
            (2757.40, 1709.71), (2756.75, 1711.70), (2756.72, 1746.90),
            (2757.25, 1748.68), (2758.62, 1749.86), (2760.12, 1750.17),
            (2782.60, 1750.21), (2784.26, 1750.97), (2785.25, 1752.50),
            (2785.39, 1788.06), (2784.66, 1790.66), (2783.37, 1792.36),
            (2782.11, 1793.23), (2698.53, 1841.52), (2697.08, 1843.15),
            (2696.16, 1845.63), (2696.13, 1854.12), (2696.59, 1855.63),
            (2697.77, 1856.13), (2698.54, 1855.95), (2722.93, 1841.77),
            (2726.11, 1841.08), (2728.83, 1841.81), (2743.78, 1850.10),
            (2745.35, 1851.70), (2746.16, 1853.66), (2745.95, 1855.56),
            (2745.19, 1856.89), (2745.49, 1857.46), (2758.48, 1849.96),
            (2761.68, 1849.21), (2764.29, 1849.88), (2783.10, 1860.72),
            (2784.93, 1860.88), (2786.54, 1860.06), (2826.31, 1791.60),
            (2830.18, 1788.02), (2849.37, 1776.90), (2851.33, 1774.31),
            (2851.79, 1772.27), (2851.79, 1762.92), (2850.99, 1760.78),
            (2849.00, 1759.68), (2844.02, 1759.62), (2841.55, 1759.87),
            (2839.16, 1761.22), (2838.65, 1760.74), (2839.17, 1757.91),
            (2839.18, 1737.47),
        ],
    },
    ("baldwinpark", "8926"): {
        "exact": True,
        "forward": True,
        "box": (2600, 1560, 3000, 1920),
        "path": [
            (2839.18, 1737.47), (2839.17, 1757.91), (2838.65, 1760.74),
            (2839.16, 1761.22), (2841.55, 1759.87), (2844.02, 1759.62),
            (2849.00, 1759.68), (2850.99, 1760.78), (2851.79, 1762.92),
            (2851.79, 1772.27), (2851.33, 1774.31), (2849.37, 1776.90),
            (2830.18, 1788.02), (2826.31, 1791.60), (2786.54, 1860.06),
            (2784.93, 1860.88), (2783.10, 1860.72), (2764.29, 1849.88),
            (2761.68, 1849.21), (2758.48, 1849.96), (2745.49, 1857.46),
            (2745.19, 1856.89), (2745.95, 1855.56), (2746.16, 1853.66),
            (2745.35, 1851.70), (2743.78, 1850.10), (2728.83, 1841.81),
            (2726.11, 1841.08), (2722.93, 1841.77), (2698.54, 1855.95),
            (2697.77, 1856.13), (2696.59, 1855.63), (2696.13, 1854.12),
            (2696.16, 1845.63), (2697.08, 1843.15), (2698.53, 1841.52),
            (2782.11, 1793.23), (2783.37, 1792.36), (2784.66, 1790.66),
            (2785.39, 1788.06), (2785.25, 1752.50), (2784.26, 1750.97),
            (2782.60, 1750.21), (2760.12, 1750.17), (2758.62, 1749.86),
            (2757.25, 1748.68), (2756.72, 1746.90), (2756.75, 1711.70),
            (2757.40, 1709.71), (2758.72, 1707.95), (2767.40, 1703.05),
            (2769.52, 1702.81), (2771.15, 1703.09), (2777.78, 1706.57),
            (2779.13, 1706.42), (2780.62, 1705.37), (2797.54, 1676.01),
            (2798.70, 1671.33), (2798.76, 1662.79), (2799.85, 1660.80),
            (2801.51, 1660.04), (2805.87, 1660.04), (2807.16, 1660.53),
            (2808.13, 1661.49), (2808.66, 1663.27), (2808.69, 1674.77),
            (2809.78, 1676.76), (2811.44, 1677.53), (2831.89, 1677.53),
            (2833.18, 1677.03), (2834.15, 1676.07), (2834.64, 1674.77),
            (2834.98, 1671.08), (2835.80, 1669.99), (2837.00, 1669.32),
            (2857.45, 1669.18), (2859.12, 1669.49), (2860.21, 1670.31),
            (2860.98, 1671.97), (2861.32, 1675.67), (2862.14, 1676.76),
            (2863.80, 1677.53), (2925.78, 1677.56), (2927.71, 1678.09),
            (2928.90, 1679.46), (2929.21, 1680.83), (2929.17, 1691.91),
            (2928.08, 1693.90), (2926.42, 1694.67), (2842.45, 1694.70),
            (2840.68, 1695.23), (2839.71, 1696.19), (2839.18, 1697.97),
            (2839.18, 1737.47),
        ],
    },
    ("baldwinpark", "8925"): {
        "exact": True,
        "forward": True,
        "box": (2600, 1560, 3000, 1920),
        "path": [
            (2839.18, 1737.47), (2839.17, 1757.91), (2838.65, 1760.74),
            (2839.16, 1761.22), (2841.55, 1759.87), (2844.02, 1759.62),
            (2849.00, 1759.68), (2850.99, 1760.78), (2851.79, 1762.92),
            (2851.79, 1772.27), (2851.33, 1774.31), (2849.37, 1776.90),
            (2830.18, 1788.02), (2826.31, 1791.60), (2786.54, 1860.06),
            (2784.93, 1860.88), (2783.10, 1860.72), (2764.29, 1849.88),
            (2761.68, 1849.21), (2758.48, 1849.96), (2745.49, 1857.46),
            (2745.19, 1856.89), (2745.95, 1855.56), (2746.16, 1853.66),
            (2745.35, 1851.70), (2743.78, 1850.10), (2728.83, 1841.81),
            (2726.11, 1841.08), (2722.93, 1841.77), (2698.54, 1855.95),
            (2697.77, 1856.13), (2696.59, 1855.63), (2696.13, 1854.12),
            (2696.16, 1845.63), (2697.08, 1843.15), (2698.53, 1841.52),
            (2782.11, 1793.23), (2783.37, 1792.36), (2784.66, 1790.66),
            (2785.39, 1788.06), (2785.25, 1752.50), (2784.26, 1750.97),
            (2782.60, 1750.21), (2760.12, 1750.17), (2758.62, 1749.86),
            (2757.25, 1748.68), (2756.72, 1746.90), (2756.75, 1711.70),
            (2757.40, 1709.71), (2758.72, 1707.95), (2767.40, 1703.05),
            (2769.52, 1702.81), (2771.15, 1703.09), (2777.78, 1706.57),
            (2779.13, 1706.42), (2780.62, 1705.37), (2797.54, 1676.01),
            (2798.70, 1671.33), (2798.76, 1662.79), (2799.85, 1660.80),
            (2801.51, 1660.04), (2805.87, 1660.04), (2807.16, 1660.53),
            (2808.13, 1661.49), (2808.66, 1663.27), (2808.69, 1674.77),
            (2809.78, 1676.76), (2811.44, 1677.53), (2831.89, 1677.53),
            (2833.18, 1677.03), (2834.15, 1676.07), (2834.64, 1674.77),
            (2834.98, 1671.08), (2835.80, 1669.99), (2837.00, 1669.32),
            (2857.45, 1669.18), (2859.12, 1669.49), (2860.21, 1670.31),
            (2860.98, 1671.97), (2861.32, 1675.67), (2862.14, 1676.76),
            (2863.80, 1677.53), (2925.78, 1677.56), (2927.71, 1678.09),
            (2928.90, 1679.46), (2929.21, 1680.83), (2929.17, 1691.91),
            (2928.08, 1693.90), (2926.42, 1694.67), (2842.45, 1694.70),
            (2840.68, 1695.23), (2839.71, 1696.19), (2839.18, 1697.97),
            (2839.18, 1737.47),
        ],
    },
    ("baldwinpark", "8924"): {
        "exact": True,
        "forward": True,
        "box": (2600, 1560, 3000, 1920),
        "path": [
            (2839.18, 1737.47), (2839.17, 1757.91), (2838.65, 1760.74),
            (2839.16, 1761.22), (2841.55, 1759.87), (2844.02, 1759.62),
            (2849.00, 1759.68), (2850.99, 1760.78), (2851.79, 1762.92),
            (2851.79, 1772.27), (2851.33, 1774.31), (2849.37, 1776.90),
            (2830.18, 1788.02), (2826.31, 1791.60), (2786.54, 1860.06),
            (2784.93, 1860.88), (2783.10, 1860.72), (2764.29, 1849.88),
            (2761.68, 1849.21), (2758.48, 1849.96), (2745.49, 1857.46),
            (2745.19, 1856.89), (2745.95, 1855.56), (2746.16, 1853.66),
            (2745.35, 1851.70), (2743.78, 1850.10), (2728.83, 1841.81),
            (2726.11, 1841.08), (2722.93, 1841.77), (2698.54, 1855.95),
            (2697.77, 1856.13), (2696.59, 1855.63), (2696.13, 1854.12),
            (2696.16, 1845.63), (2697.08, 1843.15), (2698.53, 1841.52),
            (2782.11, 1793.23), (2783.37, 1792.36), (2784.66, 1790.66),
            (2785.39, 1788.06), (2785.25, 1752.50), (2784.26, 1750.97),
            (2782.60, 1750.21), (2760.12, 1750.17), (2758.62, 1749.86),
            (2757.25, 1748.68), (2756.72, 1746.90), (2756.75, 1711.70),
            (2757.40, 1709.71), (2758.72, 1707.95), (2767.40, 1703.05),
            (2769.52, 1702.81), (2771.15, 1703.09), (2777.78, 1706.57),
            (2779.13, 1706.42), (2780.62, 1705.37), (2797.54, 1676.01),
            (2798.70, 1671.33), (2798.76, 1662.79), (2799.85, 1660.80),
            (2801.51, 1660.04), (2805.87, 1660.04), (2807.16, 1660.53),
            (2808.13, 1661.49), (2808.66, 1663.27), (2808.69, 1674.77),
            (2809.78, 1676.76), (2811.44, 1677.53), (2831.89, 1677.53),
            (2833.18, 1677.03), (2834.15, 1676.07), (2834.64, 1674.77),
            (2834.98, 1671.08), (2835.80, 1669.99), (2837.00, 1669.32),
            (2857.45, 1669.18), (2859.12, 1669.49), (2860.21, 1670.31),
            (2860.98, 1671.97), (2861.32, 1675.67), (2862.14, 1676.76),
            (2863.80, 1677.53), (2925.78, 1677.56), (2927.71, 1678.09),
            (2928.90, 1679.46), (2929.21, 1680.83), (2929.17, 1691.91),
            (2928.08, 1693.90), (2926.42, 1694.67), (2842.45, 1694.70),
            (2840.68, 1695.23), (2839.71, 1696.19), (2839.18, 1697.97),
            (2839.18, 1737.47),
        ],
    },
    ("downey", "6"): [{
        "shape_ids": ("123_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2180.33, 2454.61), (2178.08, 2458.51), (2180.73, 2458.98),
            (2248.39, 2497.86), (2249.58, 2497.63), (2250.48, 2496.79),
            (2261.31, 2478.49), (2263.31, 2477.96), (2270.78, 2482.17),
            (2272.58, 2482.34), (2273.76, 2481.37), (2281.66, 2467.86),
            (2283.66, 2467.32), (2286.85, 2468.95), (2288.60, 2468.61),
            (2297.18, 2454.03), (2297.63, 2452.52), (2297.39, 2451.64),
            (2296.54, 2450.74), (2263.65, 2431.47), (2263.26, 2430.33),
            (2263.55, 2429.13), (2278.24, 2403.84), (2278.41, 2402.05),
            (2277.44, 2400.87), (2268.63, 2395.77), (2267.81, 2394.18),
            (2268.36, 2392.55), (2264.53, 2390.63), (2263.52, 2391.67),
            (2262.03, 2391.85), (2252.35, 2386.37), (2251.13, 2386.07),
            (2249.99, 2386.46), (2249.35, 2387.15), (2234.71, 2412.51),
            (2233.23, 2413.56), (2231.73, 2413.31), (2203.15, 2396.81),
            (2201.90, 2396.50), (2200.52, 2397.09), (2189.78, 2415.50),
            (2189.50, 2416.70), (2189.89, 2417.84), (2190.59, 2418.47),
            (2205.25, 2426.78), (2206.10, 2427.67), (2206.19, 2429.46),
            (2202.55, 2435.81), (2202.46, 2436.30), (2202.90, 2436.55),
            (2202.46, 2436.30), (2202.05, 2436.68), (2196.80, 2445.77),
            (2195.09, 2446.47), (2194.24, 2446.40), (2189.61, 2444.11),
            (2188.23, 2443.91), (2186.91, 2444.27), (2185.56, 2445.55),
            (2180.33, 2454.61),
        ],
    }, {
        "shape_ids": ("124_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2180.33, 2454.61), (2185.56, 2445.55), (2186.91, 2444.27),
            (2189.16, 2443.98), (2193.37, 2446.13), (2196.30, 2446.64),
            (2202.05, 2436.68), (2202.03, 2436.05), (2169.55, 2417.31),
            (2168.27, 2415.96), (2167.93, 2414.18), (2168.39, 2412.77),
            (2182.74, 2387.64), (2182.65, 2385.82), (2181.94, 2384.65),
            (2176.00, 2380.71), (2175.41, 2378.99), (2175.85, 2377.16),
            (2194.90, 2343.72), (2194.30, 2340.20), (2192.30, 2339.00),
            (2183.80, 2334.00), (2182.00, 2330.70), (2182.00, 2320.70), (2183.10, 2320.40),
            (2188.00, 2328.90), (2187.10, 2331.80), (2185.30, 2332.70), (2185.30, 2334.90),
            (2190.90, 2338.20), (2194.61, 2340.36), (2221.48, 2356.22), (2222.68, 2356.51), (2223.55, 2356.28),
            (2224.45, 2355.43), (2237.17, 2333.33), (2238.25, 2332.38),
            (2238.89, 2332.53), (2257.13, 2363.45), (2259.73, 2365.82),
            (2272.69, 2373.31), (2273.25, 2374.39), (2273.00, 2375.89),
            (2264.42, 2390.82), (2263.52, 2391.67), (2262.64, 2391.90),
            (2261.44, 2391.62), (2251.74, 2386.12), (2249.75, 2386.66),
            (2234.71, 2412.51), (2233.23, 2413.56), (2231.73, 2413.31),
            (2203.15, 2396.81), (2201.90, 2396.50), (2200.52, 2397.09),
            (2189.78, 2415.50), (2189.50, 2416.70), (2189.89, 2417.84),
            (2190.59, 2418.47), (2205.25, 2426.78), (2206.10, 2427.67),
            (2206.19, 2429.46), (2196.74, 2445.80), (2195.48, 2446.43),
            (2194.24, 2446.40), (2189.61, 2444.11), (2188.23, 2443.91),
            (2186.91, 2444.27), (2185.56, 2445.55), (2180.33, 2454.61),
        ],
    }],
    ("downey", "5"): [{
        "shape_ids": ("110_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2180.33, 2454.61), (2178.08, 2458.51), (2180.40, 2458.83),
            (2186.37, 2462.25), (2187.23, 2462.24), (2187.24, 2462.75),
            (2250.35, 2499.25), (2251.44, 2500.23), (2252.36, 2502.56),
            (2252.53, 2508.28), (2252.21, 2509.46), (2251.04, 2510.37),
            (2220.91, 2510.53), (2219.21, 2511.29), (2218.67, 2512.72),
            (2218.67, 2524.72), (2219.03, 2526.02), (2219.67, 2526.66),
            (2220.85, 2527.01), (2247.85, 2526.94), (2249.21, 2527.14),
            (2249.94, 2527.69), (2250.48, 2529.12), (2250.27, 2557.28),
            (2249.48, 2558.19), (2248.30, 2558.55), (2216.59, 2558.55),
            (2214.95, 2559.30), (2214.41, 2560.73), (2214.41, 2591.93),
            (2214.06, 2593.11), (2213.15, 2593.91), (2146.46, 2594.19),
            (2145.11, 2594.76), (2143.87, 2596.00), (2133.54, 2613.95),
            (2132.54, 2614.66), (2131.34, 2614.72), (2126.14, 2611.83),
            (2125.29, 2610.93), (2125.06, 2609.75), (2134.82, 2592.43),
            (2134.99, 2590.64), (2134.01, 2589.46), (2124.42, 2583.98),
            (2123.71, 2582.99), (2123.63, 2581.77), (2144.95, 2543.72),
            (2146.53, 2542.88), (2147.74, 2543.16), (2165.15, 2552.99),
            (2167.36, 2553.83), (2169.76, 2554.11), (2185.38, 2554.05),
            (2186.29, 2553.27), (2186.64, 2552.09), (2186.64, 2536.59),
            (2187.14, 2533.56), (2200.10, 2510.64), (2200.01, 2508.85),
            (2199.16, 2507.95), (2185.95, 2500.33), (2184.31, 2498.87),
            (2210.96, 2452.73), (2211.24, 2451.83), (2211.01, 2450.65),
            (2210.17, 2449.75), (2206.77, 2447.79), (2205.58, 2447.51),
            (2204.23, 2448.11), (2202.62, 2450.15), (2201.15, 2450.34),
            (2197.11, 2448.22), (2195.90, 2448.29), (2195.85, 2446.35),
            (2193.81, 2446.29), (2189.61, 2444.11), (2188.23, 2443.91),
            (2186.91, 2444.27), (2185.83, 2445.16), (2180.33, 2454.61),
        ],
    }, {
        "shape_ids": ("112_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2180.33, 2454.61), (2185.56, 2445.55), (2186.91, 2444.27),
            (2189.16, 2443.98), (2193.81, 2446.29), (2195.85, 2446.35),
            (2195.90, 2448.29), (2194.48, 2449.69), (2187.23, 2462.24),
            (2187.24, 2462.75), (2200.41, 2470.37), (2200.42, 2470.95),
            (2157.00, 2545.91), (2155.48, 2546.70), (2153.76, 2546.55),
            (2104.72, 2518.28), (2104.17, 2517.21), (2104.43, 2515.71),
            (2126.47, 2477.61), (2126.24, 2476.43), (2125.40, 2475.54),
            (2108.14, 2465.57), (2107.29, 2464.67), (2107.11, 2463.18),
            (2136.79, 2411.78), (2138.17, 2411.19), (2139.37, 2411.48),
            (2173.87, 2431.29), (2175.07, 2431.22), (2176.06, 2430.51),
            (2179.21, 2425.03), (2180.20, 2424.32), (2180.38, 2423.55),
            (2202.03, 2436.05), (2202.05, 2436.68), (2196.74, 2445.80),
            (2195.48, 2446.43), (2194.24, 2446.40), (2189.61, 2444.11),
            (2188.23, 2443.91), (2186.91, 2444.27), (2185.56, 2445.55),
            (2180.33, 2454.61),
        ],
    }],
    ("downey", "4"): [{
        "shape_ids": ("111_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2180.33, 2454.61), (2178.08, 2458.51), (2180.73, 2458.98),
            (2248.39, 2497.86), (2249.58, 2497.63), (2250.48, 2496.79),
            (2261.31, 2478.49), (2263.31, 2477.96), (2270.78, 2482.17),
            (2272.58, 2482.34), (2273.76, 2481.37), (2281.66, 2467.86),
            (2283.66, 2467.32), (2286.85, 2468.95), (2288.60, 2468.61),
            (2297.18, 2454.03), (2297.63, 2452.52), (2297.39, 2451.64),
            (2296.54, 2450.74), (2263.65, 2431.47), (2263.26, 2430.33),
            (2263.55, 2429.13), (2278.24, 2403.84), (2278.41, 2402.05),
            (2277.44, 2400.87), (2268.63, 2395.77), (2267.81, 2394.18),
            (2268.36, 2392.55), (2264.53, 2390.63), (2263.52, 2391.67),
            (2262.03, 2391.85), (2252.35, 2386.37), (2251.13, 2386.07),
            (2249.99, 2386.46), (2249.35, 2387.15), (2234.71, 2412.51),
            (2233.23, 2413.56), (2231.73, 2413.31), (2203.15, 2396.81),
            (2201.90, 2396.50), (2200.52, 2397.09), (2189.78, 2415.50),
            (2189.50, 2416.70), (2189.89, 2417.84), (2190.59, 2418.47),
            (2205.25, 2426.78), (2206.10, 2427.67), (2206.19, 2429.46),
            (2202.55, 2435.81), (2202.46, 2436.30), (2202.90, 2436.55),
            (2202.46, 2436.30), (2202.05, 2436.68), (2196.80, 2445.77),
            (2195.09, 2446.47), (2194.24, 2446.40), (2189.61, 2444.11),
            (2188.23, 2443.91), (2186.91, 2444.27), (2185.56, 2445.55),
            (2180.33, 2454.61),
        ],
    }, {
        "shape_ids": ("113_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2292.65, 2448.49), (2263.65, 2431.47), (2263.26, 2430.33),
            (2263.55, 2429.13), (2278.24, 2403.84), (2278.41, 2402.05),
            (2277.44, 2400.87), (2268.63, 2395.77), (2267.81, 2394.18),
            (2268.36, 2392.55), (2264.53, 2390.63), (2263.52, 2391.67),
            (2262.03, 2391.85), (2252.35, 2386.37), (2251.13, 2386.07),
            (2249.99, 2386.46), (2249.35, 2387.15), (2234.71, 2412.51),
            (2233.23, 2413.56), (2231.73, 2413.31), (2203.15, 2396.81),
            (2201.90, 2396.50), (2200.52, 2397.09), (2189.78, 2415.50),
            (2189.50, 2416.70), (2189.89, 2417.84), (2190.59, 2418.47),
            (2205.25, 2426.78), (2206.10, 2427.67), (2206.19, 2429.46),
            (2202.55, 2435.81), (2202.46, 2436.30), (2202.90, 2436.55),
            (2202.46, 2436.30), (2202.05, 2436.68), (2196.80, 2445.77),
            (2195.09, 2446.47), (2194.24, 2446.40), (2189.61, 2444.11),
            (2188.23, 2443.91), (2186.91, 2444.27), (2185.56, 2445.55),
            (2180.33, 2454.61),
        ],
    }],
    ("downey", "3"): {
        "shape_ids": ("114_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2180.33, 2454.61), (2185.56, 2445.55), (2186.91, 2444.27),
            (2189.16, 2443.98), (2193.37, 2446.13), (2196.30, 2446.64),
            (2202.05, 2436.68), (2202.03, 2436.05), (2169.55, 2417.31),
            (2168.27, 2415.96), (2167.93, 2414.18), (2168.39, 2412.77),
            (2182.74, 2387.64), (2182.65, 2385.82), (2181.94, 2384.65),
            (2176.00, 2380.71), (2175.41, 2378.99), (2175.85, 2377.16),
            (2194.90, 2343.72), (2194.30, 2340.20), (2192.30, 2339.00),
            (2183.80, 2334.00), (2182.00, 2330.70), (2182.00, 2320.70), (2183.10, 2320.40),
            (2188.00, 2328.90), (2187.10, 2331.80), (2185.30, 2332.70), (2185.30, 2334.90),
            (2190.90, 2338.20), (2194.61, 2340.36), (2221.48, 2356.22), (2222.68, 2356.51), (2223.55, 2356.28),
            (2224.45, 2355.43), (2237.17, 2333.33), (2238.25, 2332.38),
            (2238.89, 2332.53), (2257.13, 2363.45), (2259.73, 2365.82),
            (2272.69, 2373.31), (2273.25, 2374.39), (2273.00, 2375.89),
            (2264.42, 2390.82), (2263.52, 2391.67), (2262.64, 2391.90),
            (2261.44, 2391.62), (2251.74, 2386.12), (2249.75, 2386.66),
            (2234.71, 2412.51), (2233.23, 2413.56), (2231.73, 2413.31),
            (2203.15, 2396.81), (2201.90, 2396.50), (2200.52, 2397.09),
            (2189.78, 2415.50), (2189.50, 2416.70), (2189.89, 2417.84),
            (2190.59, 2418.47), (2205.25, 2426.78), (2206.10, 2427.67),
            (2206.19, 2429.46), (2196.74, 2445.80), (2195.48, 2446.43),
            (2194.24, 2446.40), (2189.61, 2444.11), (2188.23, 2443.91),
            (2186.91, 2444.27), (2185.56, 2445.55), (2180.33, 2454.61),
        ],
    },
    ("downey", "2"): [{
        "shape_ids": ("116_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2180.33, 2454.61), (2185.56, 2445.55), (2186.91, 2444.27),
            (2189.16, 2443.98), (2193.81, 2446.29), (2195.85, 2446.35),
            (2195.90, 2448.29), (2194.48, 2449.69), (2187.23, 2462.24),
            (2187.24, 2462.75), (2200.41, 2470.37), (2200.42, 2470.95),
            (2157.00, 2545.91), (2155.48, 2546.70), (2153.76, 2546.55),
            (2104.72, 2518.28), (2104.17, 2517.21), (2104.43, 2515.71),
            (2126.47, 2477.61), (2126.24, 2476.43), (2125.40, 2475.54),
            (2108.14, 2465.57), (2107.29, 2464.67), (2107.11, 2463.18),
            (2136.79, 2411.78), (2138.17, 2411.19), (2139.37, 2411.48),
            (2173.87, 2431.29), (2175.07, 2431.22), (2176.06, 2430.51),
            (2179.21, 2425.03), (2180.20, 2424.32), (2180.38, 2423.55),
            (2202.03, 2436.05), (2202.05, 2436.68), (2196.74, 2445.80),
            (2195.48, 2446.43), (2194.24, 2446.40), (2189.61, 2444.11),
            (2188.23, 2443.91), (2186.91, 2444.27), (2185.56, 2445.55),
            (2180.33, 2454.61),
        ],
    }, {
        "shape_ids": ("118_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2197.41, 2448.32), (2195.90, 2448.29), (2194.91, 2449.05),
            (2187.23, 2462.24), (2187.24, 2462.75), (2200.41, 2470.37),
            (2200.42, 2470.95), (2157.56, 2545.20), (2155.90, 2546.58),
            (2153.76, 2546.55), (2147.14, 2542.93), (2105.22, 2518.68),
            (2104.37, 2517.78), (2104.14, 2516.60), (2104.43, 2515.71),
            (2126.47, 2477.61), (2126.24, 2476.43), (2125.40, 2475.54),
            (2108.14, 2465.57), (2107.29, 2464.67), (2107.11, 2463.18),
            (2136.39, 2412.28), (2137.29, 2411.43), (2138.17, 2411.19),
            (2139.37, 2411.48), (2173.87, 2431.29), (2175.07, 2431.22),
            (2176.06, 2430.51), (2179.21, 2425.03), (2180.20, 2424.32),
            (2180.38, 2423.55), (2202.03, 2436.05), (2202.05, 2436.68),
            (2196.74, 2445.80), (2195.48, 2446.43), (2194.24, 2446.40),
            (2189.61, 2444.11), (2188.23, 2443.91), (2186.91, 2444.27),
            (2185.56, 2445.55), (2180.33, 2454.61),
        ],
    }],
    ("downey", "1"): [{
        "shape_ids": ("125_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2180.33, 2454.61), (2178.08, 2458.51), (2180.40, 2458.83),
            (2186.37, 2462.25), (2187.23, 2462.24), (2187.24, 2462.75),
            (2250.35, 2499.25), (2251.44, 2500.23), (2252.36, 2502.56),
            (2252.53, 2508.28), (2252.21, 2509.46), (2251.04, 2510.37),
            (2220.91, 2510.53), (2219.21, 2511.29), (2218.67, 2512.72),
            (2218.67, 2524.72), (2219.03, 2526.02), (2219.67, 2526.66),
            (2220.85, 2527.01), (2247.85, 2526.94), (2249.21, 2527.14),
            (2249.94, 2527.69), (2250.48, 2529.12), (2250.27, 2557.28),
            (2249.48, 2558.19), (2248.30, 2558.55), (2216.59, 2558.55),
            (2214.95, 2559.30), (2214.41, 2560.73), (2214.41, 2591.93),
            (2214.06, 2593.11), (2213.15, 2593.91), (2146.46, 2594.19),
            (2145.11, 2594.76), (2143.87, 2596.00), (2133.54, 2613.95),
            (2132.54, 2614.66), (2131.34, 2614.72), (2126.14, 2611.83),
            (2125.29, 2610.93), (2125.06, 2609.75), (2134.82, 2592.43),
            (2134.99, 2590.64), (2134.01, 2589.46), (2124.42, 2583.98),
            (2123.71, 2582.99), (2123.63, 2581.77), (2144.95, 2543.72),
            (2146.53, 2542.88), (2147.74, 2543.16), (2165.15, 2552.99),
            (2167.36, 2553.83), (2169.76, 2554.11), (2185.38, 2554.05),
            (2186.29, 2553.27), (2186.64, 2552.09), (2186.64, 2536.59),
            (2187.14, 2533.56), (2200.10, 2510.64), (2200.01, 2508.85),
            (2199.16, 2507.95), (2185.95, 2500.33), (2184.31, 2498.87),
            (2210.96, 2452.73), (2211.24, 2451.83), (2211.01, 2450.65),
            (2210.17, 2449.75), (2206.77, 2447.79), (2205.58, 2447.51),
            (2204.23, 2448.11), (2202.62, 2450.15), (2201.15, 2450.34),
            (2197.11, 2448.22), (2195.90, 2448.29), (2195.85, 2446.35),
            (2193.81, 2446.29), (2189.61, 2444.11), (2188.23, 2443.91),
            (2186.91, 2444.27), (2185.83, 2445.16), (2180.33, 2454.61),
        ],
    }, {
        "shape_ids": ("127_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2134.66, 2612.05), (2133.09, 2614.38), (2131.34, 2614.72),
            (2126.14, 2611.83), (2125.29, 2610.93), (2125.06, 2609.75),
            (2125.34, 2608.85), (2134.82, 2592.43), (2135.10, 2591.23),
            (2134.87, 2590.36), (2134.01, 2589.46), (2124.42, 2583.98),
            (2123.71, 2582.99), (2123.63, 2581.77), (2144.95, 2543.72),
            (2146.53, 2542.88), (2147.74, 2543.16), (2165.15, 2552.99),
            (2167.36, 2553.83), (2169.76, 2554.11), (2185.38, 2554.05),
            (2186.29, 2553.27), (2186.64, 2552.09), (2186.64, 2536.59),
            (2187.14, 2533.56), (2200.10, 2510.64), (2200.01, 2508.85),
            (2199.16, 2507.95), (2185.95, 2500.33), (2184.31, 2498.87),
            (2210.96, 2452.73), (2211.24, 2451.83), (2211.01, 2450.65),
            (2210.17, 2449.75), (2206.77, 2447.79), (2205.58, 2447.51),
            (2204.23, 2448.11), (2202.62, 2450.15), (2201.15, 2450.34),
            (2197.11, 2448.22), (2195.90, 2448.29), (2195.85, 2446.35),
            (2193.81, 2446.29), (2189.61, 2444.11), (2188.23, 2443.91),
            (2186.91, 2444.27), (2185.83, 2445.16), (2180.33, 2454.61),
        ],
    }, {
        "shape_ids": ("119_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2201.46, 2450.39), (2197.11, 2448.22), (2195.90, 2448.29),
            (2195.85, 2446.35), (2193.81, 2446.29), (2189.61, 2444.11),
            (2187.78, 2443.97), (2185.83, 2445.16), (2180.33, 2454.61),
        ],
    }, {
        "shape_ids": ("126_shp",),
        "exact": True,
        "forward": True,
        "box": (2060, 2280, 2380, 2660),
        "path": [
            (2190.23, 2457.05), (2187.24, 2462.75), (2250.35, 2499.25),
            (2251.85, 2500.86), (2252.36, 2502.56), (2252.53, 2508.28),
            (2252.21, 2509.46), (2251.04, 2510.37), (2220.91, 2510.53),
            (2219.21, 2511.29), (2218.67, 2512.72), (2218.67, 2524.72),
            (2219.03, 2526.02), (2219.67, 2526.66), (2220.85, 2527.01),
            (2247.85, 2526.94), (2249.21, 2527.14), (2249.94, 2527.69),
            (2250.48, 2529.12), (2250.27, 2557.28), (2249.48, 2558.19),
            (2248.30, 2558.55), (2216.59, 2558.55), (2214.95, 2559.30),
            (2214.41, 2560.73), (2214.41, 2591.93), (2214.06, 2593.11),
            (2213.15, 2593.91), (2146.46, 2594.19), (2145.11, 2594.76),
            (2143.87, 2596.00), (2133.54, 2613.95), (2132.54, 2614.66),
            (2131.34, 2614.72), (2126.14, 2611.83), (2125.29, 2610.93),
            (2125.06, 2609.75), (2134.82, 2592.43), (2134.99, 2590.64),
            (2134.01, 2589.46), (2124.42, 2583.98), (2123.71, 2582.99),
            (2123.63, 2581.77), (2144.95, 2543.72), (2146.53, 2542.88),
            (2147.74, 2543.16), (2165.15, 2552.99), (2167.36, 2553.83),
            (2169.76, 2554.11), (2185.38, 2554.05), (2186.29, 2553.27),
            (2186.64, 2552.09), (2186.64, 2536.59), (2187.14, 2533.56),
            (2200.10, 2510.64), (2200.01, 2508.85), (2199.16, 2507.95),
            (2185.95, 2500.33), (2184.31, 2498.87), (2210.96, 2452.73),
            (2211.24, 2451.83), (2211.01, 2450.65), (2210.17, 2449.75),
            (2206.77, 2447.79), (2205.58, 2447.51), (2204.23, 2448.11),
            (2202.62, 2450.15), (2201.15, 2450.34), (2197.11, 2448.22),
            (2195.90, 2448.29), (2195.85, 2446.35), (2193.81, 2446.29),
            (2189.61, 2444.11), (2188.23, 2443.91), (2186.91, 2444.27),
            (2185.83, 2445.16), (2180.33, 2454.61),
        ],
    }],
    ("elmonte", "pmflair"): {
        "pass": -1,
        "exact": True,
        "box": (2480, 1775, 2560, 1807),
        "path": [
            (2531.5, 1809.9), (2541.7, 1792.0), (2542.4, 1791.2), (2543.2, 1790.7),
            (2544.2, 1790.4), (2545.2, 1790.4), (2546.2, 1790.8), (2552.2, 1794.3),
            (2551.7, 1794.2), (2551.2, 1794.4), (2550.9, 1794.9), (2550.6, 1795.7),
            (2550.6, 1796.7), (2550.6, 1800.0),
        ],
    },
    ("elmonte", "pmcivic"): {
        "exact": True,
        "forward": True,
        "box": (2420, 1620, 2760, 2060),
        "path": [
            (2547.87, 1823.18), (2532.75, 1814.37), (2531.71, 1813.41),
            (2531.17, 1812.15), (2531.58, 1809.82), (2541.72, 1792.01),
            (2542.67, 1790.97), (2543.92, 1790.43), (2545.73, 1790.60),
            (2583.14, 1812.12), (2585.09, 1812.63), (2586.80, 1812.04),
            (2587.75, 1810.99), (2600.27, 1789.17), (2587.75, 1810.99),
            (2586.80, 1812.04), (2585.09, 1812.63), (2583.14, 1812.12),
            (2552.18, 1794.32), (2551.49, 1794.23), (2550.95, 1794.74),
            (2550.57, 1796.18), (2550.52, 1821.89), (2549.57, 1823.33),
            (2547.87, 1823.18),
        ],
    },
    ("elmonte", "blueroute"): {
        "exact": True,
        "forward": True,
        "box": (2420, 1620, 2760, 2060),
        "path": [
            (2547.87, 1823.18), (2532.75, 1814.37), (2531.71, 1813.41),
            (2531.17, 1812.15), (2531.58, 1809.82), (2542.31, 1791.26),
            (2543.92, 1790.43), (2545.73, 1790.60), (2561.88, 1799.93),
            (2564.24, 1800.38), (2565.50, 1799.84), (2566.45, 1798.81),
            (2574.16, 1785.53), (2575.65, 1784.47), (2577.01, 1784.31),
            (2578.35, 1784.73), (2594.30, 1793.93), (2595.67, 1794.16),
            (2597.38, 1793.57), (2598.61, 1792.06), (2636.99, 1725.88),
            (2637.98, 1724.78), (2639.69, 1724.19), (2641.50, 1724.62),
            (2676.61, 1744.81), (2678.07, 1746.26), (2678.42, 1748.03),
            (2677.99, 1749.38), (2658.49, 1783.15), (2657.92, 1784.76),
            (2658.09, 1786.10), (2659.16, 1787.57), (2670.01, 1793.77),
            (2670.85, 1795.36), (2670.69, 1797.17), (2640.58, 1849.25),
            (2638.70, 1851.10), (2635.67, 1852.08), (2625.59, 1851.81),
            (2625.07, 1851.38), (2624.84, 1850.06), (2627.77, 1844.23),
            (2627.26, 1843.04), (2626.21, 1842.62), (2584.75, 1842.59),
            (2580.77, 1841.87), (2547.87, 1823.18),
        ],
    },
    ("elmonte", "redroute"): {
        "exact": True,
        "forward": True,
        "box": (2420, 1620, 2760, 2060),
        "path": [
            (2547.87, 1823.18), (2508.07, 1800.09), (2506.80, 1799.00),
            (2506.27, 1797.74), (2506.64, 1795.48), (2531.04, 1753.46),
            (2533.29, 1751.90), (2535.34, 1751.44), (2580.34, 1751.44),
            (2583.51, 1750.49), (2585.43, 1748.61), (2608.58, 1708.34),
            (2610.34, 1706.89), (2611.70, 1706.72), (2613.04, 1707.14),
            (2636.70, 1720.82), (2637.87, 1722.76), (2637.49, 1725.02),
            (2598.61, 1792.06), (2597.38, 1793.57), (2595.67, 1794.16),
            (2594.30, 1793.93), (2578.35, 1784.73), (2577.01, 1784.31),
            (2575.65, 1784.47), (2574.16, 1785.53), (2566.45, 1798.81),
            (2565.50, 1799.84), (2564.24, 1800.38), (2561.88, 1799.93),
            (2545.73, 1790.60), (2543.92, 1790.43), (2541.99, 1791.61),
            (2531.58, 1809.82), (2531.17, 1812.15), (2531.71, 1813.41),
            (2532.75, 1814.37), (2547.87, 1823.18),
        ],
    },
    ("elmonte", "orangeroute"): {
        "exact": True,
        "forward": True,
        "box": (2420, 1620, 2760, 2060),
        "path": [
            (2547.87, 1823.18), (2580.77, 1841.87), (2584.75, 1842.59),
            (2626.21, 1842.62), (2627.26, 1843.04), (2627.77, 1844.23),
            (2624.97, 1849.66), (2625.07, 1851.38), (2626.35, 1852.05),
            (2633.17, 1852.08), (2634.10, 1855.32), (2634.86, 1855.56),
            (2635.65, 1856.60), (2635.51, 1857.73), (2604.26, 1913.80),
            (2605.87, 1910.76), (2605.52, 1909.67), (2604.18, 1909.11),
            (2566.08, 1909.09), (2565.67, 1908.48), (2565.62, 1888.98),
            (2565.08, 1887.20), (2564.12, 1886.23), (2562.82, 1885.74),
            (2553.03, 1885.57), (2551.50, 1884.58), (2550.73, 1882.92),
            (2550.69, 1828.10), (2549.72, 1825.07), (2547.87, 1823.18),
        ],
    },
    ("elmonte", "yellowroute"): {
        "exact": True,
        "forward": True,
        "box": (2420, 1620, 2760, 2060),
        "path": [
            (2547.87, 1823.18), (2549.72, 1825.07), (2550.69, 1828.10),
            (2550.83, 1906.76), (2551.82, 1908.28), (2553.48, 1909.05),
            (2565.08, 1909.09), (2565.68, 1909.48), (2565.72, 1924.98),
            (2565.72, 1924.48), (2566.49, 1924.57), (2567.39, 1926.75),
            (2580.60, 1950.32), (2581.23, 1951.20), (2582.45, 1951.67),
            (2583.36, 1951.20), (2583.91, 1950.28), (2635.07, 1858.59),
            (2635.68, 1856.95), (2635.55, 1856.28), (2634.10, 1855.32),
            (2622.86, 1855.27), (2618.74, 1854.32), (2601.01, 1844.26),
            (2597.63, 1843.00), (2595.41, 1842.64), (2584.19, 1842.57),
            (2580.18, 1841.67), (2547.87, 1823.18),
        ],
    },
    ("elmonte", "greenroute"): {
        "exact": True,
        "forward": True,
        "box": (2420, 1620, 2760, 2060),
        "path": [
            (2547.87, 1823.18), (2580.19, 1841.84), (2581.92, 1843.36),
            (2583.08, 1845.95), (2585.04, 1847.79), (2610.11, 1862.04),
            (2611.39, 1863.38), (2611.74, 1865.15), (2611.32, 1866.49),
            (2587.45, 1907.42), (2585.55, 1908.63), (2583.51, 1909.09),
            (2528.10, 1909.05), (2526.44, 1908.28), (2525.45, 1906.76),
            (2525.28, 1896.88), (2524.51, 1895.21), (2522.98, 1894.23),
            (2467.80, 1894.09), (2466.02, 1893.56), (2465.06, 1892.59),
            (2464.57, 1891.30), (2464.57, 1882.03), (2465.33, 1880.37),
            (2467.32, 1879.28), (2547.44, 1879.24), (2548.81, 1878.94),
            (2549.90, 1878.12), (2550.69, 1876.05), (2550.69, 1828.10),
            (2550.41, 1826.53), (2549.17, 1823.90), (2550.52, 1821.89),
            (2550.55, 1796.93), (2551.18, 1793.72), (2545.28, 1790.46),
            (2543.06, 1790.73), (2541.72, 1792.01), (2531.19, 1810.78),
            (2531.29, 1812.60), (2532.00, 1813.78), (2537.00, 1816.79),
        ],
    },
    ("lawndale", "14208"): {
        "shape_ids": ("1433651",),
        "exact": True,
        "box": (1335, 2735, 1350, 2765),
        "path": [(1348.0, 2730.0), (1345.8, 2730.0), (1342.6, 2733.3), (1342.6, 2739.4),
                 (1339.7, 2744.3), (1328.3, 2750.9)],
    },
    ("lawndale", "14209"): [{
        "shape_ids": ("1433653",),
        "exact": True,
        "forward": True,
        "box": (1200, 2560, 1420, 2840),
        "path": [
            (1247.07, 2660.51), (1312.99, 2660.38), (1314.52, 2659.39),
            (1315.29, 2657.73), (1315.32, 2623.41), (1315.63, 2622.01),
            (1316.45, 2620.92), (1318.59, 2620.12), (1368.09, 2620.12),
            (1370.28, 2620.92), (1371.10, 2622.01), (1371.41, 2623.39),
            (1371.41, 2657.39), (1371.10, 2658.89), (1370.28, 2659.98),
            (1368.14, 2660.78), (1321.64, 2660.78), (1321.40, 2752.00),
        ],
    }, {
        "shape_ids": ("1433652",),
        "exact": True,
        "forward": True,
        "box": (1200, 2560, 1420, 2840),
        "path": [
            (1321.40, 2752.00), (1321.40, 2774.00), (1317.50, 2788.00),
            (1317.50, 2799.00), (1316.50, 2800.10), (1315.50, 2799.00),
            (1315.50, 2788.50), (1321.40, 2774.00), (1321.40, 2660.78), (1300.05, 2660.51),
            (1247.07, 2660.51),
        ],
    }],
    ("commerce", "1693"): {
        "forward": True,
        "box": (2090, 2098, 2192, 2328),
        "waypoints": [
            ((2119.5, 2313.3), (2132.0, 2297.9)),
            ((2185.3, 2319.7), (2168.0, 2318.2)),
            ((2157.8, 2287.5), (2165.0, 2282.6)),
        ],
        "path": [
            (2134.9, 2118.9), (2155.1, 2131.0), (2157.1, 2130.5), (2208.4, 2160.6), (2208.2, 2162.2),
            (2200.5, 2176.6), (2148.9, 2265.9), (2147.1, 2269.1), (2147.0, 2270.9), (2145.6, 2271.8),
            (2132.1, 2294.8), (2131.7, 2296.2), (2132.0, 2297.9), (2133.6, 2299.5), (2164.9, 2317.5),
            (2167.9, 2318.2), (2170.4, 2317.4), (2172.3, 2315.3), (2182.9, 2297.1), (2183.4, 2295.9),
            (2183.3, 2294.1), (2182.3, 2292.6), (2181.0, 2291.8), (2149.0, 2273.4), (2147.5, 2272.2),
            (2147.0, 2270.9), (2147.1, 2269.1), (2167.9, 2232.8), (2168.0, 2231.0), (2169.4, 2230.2),
            (2200.3, 2177.0), (2208.2, 2162.2), (2208.4, 2160.6), (2157.1, 2130.5), (2155.1, 2131.0),
            (2134.9, 2118.9),
        ],
    },
    ("commerce", "1697"): {
        "forward": True,
        "box": (2066, 2098, 2188, 2327),
        "waypoints": [
            ((2092.6, 2192.4), (2093.3, 2196.0)),
            ((2182.4, 2290.5), (2181.0, 2291.8)),
            ((2174.1, 2317.8), (2167.9, 2318.2)),
            ((2118.6, 2310.3), (2132.0, 2297.9)),
        ],
        "path": [
            (2134.9, 2118.9), (2155.1, 2131.0), (2157.1, 2130.5), (2208.4, 2160.6), (2208.2, 2162.2),
            (2200.5, 2176.6), (2169.4, 2230.2), (2167.7, 2228.9), (2151.3, 2201.0), (2149.9, 2201.2),
            (2149.2, 2202.2), (2147.1, 2203.0), (2096.1, 2202.9), (2094.1, 2201.8), (2093.2, 2200.0),
            (2093.3, 2193.0), (2092.8, 2191.4), (2094.1, 2191.4), (2096.0, 2190.2), (2111.7, 2190.4),
            (2113.0, 2191.0), (2114.1, 2193.0), (2114.3, 2200.2), (2113.6, 2201.8), (2114.8, 2203.0),
            (2147.1, 2203.0), (2148.8, 2202.5), (2149.6, 2201.7), (2151.3, 2201.0), (2167.3, 2228.0),
            (2168.0, 2230.0), (2167.9, 2232.8), (2148.9, 2265.9), (2146.9, 2270.0), (2147.5, 2272.2),
            (2149.0, 2273.4), (2181.0, 2291.8), (2182.3, 2292.6), (2183.3, 2294.1), (2183.4, 2295.9),
            (2182.9, 2297.1), (2172.3, 2315.3), (2170.4, 2317.4), (2167.9, 2318.2), (2165.1, 2317.5),
            (2132.9, 2299.0), (2132.0, 2297.9), (2131.7, 2296.2), (2132.1, 2294.8), (2146.0, 2271.1),
            (2146.9, 2270.0), (2147.5, 2268.5), (2167.9, 2232.8), (2168.0, 2231.0), (2169.4, 2230.2),
            (2200.3, 2177.0), (2208.2, 2162.2), (2208.4, 2160.6), (2157.1, 2130.5), (2155.1, 2131.0),
            (2134.9, 2118.9),
        ],
    },
    ("commerce", "1690"): {
        "forward": True,
        "box": (2016, 2098, 2125, 2198),
        "waypoints": [
            ((2027.0, 2156.8), (2001.0, 2149.5)),
        ],
        "path": [
            (2134.9, 2118.9), (2133.8, 2118.8), (2124.3, 2135.3), (2123.2, 2136.2), (2121.0, 2136.4),
            (2115.8, 2133.9), (2113.6, 2134.5), (2112.6, 2135.7), (2104.5, 2149.7), (2105.0, 2151.5),
            (2103.9, 2151.7), (2102.7, 2152.9), (2095.1, 2166.2), (2093.9, 2169.1), (2093.3, 2173.0),
            (2093.4, 2187.9), (2094.1, 2189.1), (2096.0, 2190.2), (2110.8, 2190.2), (2113.0, 2191.0),
            (2114.1, 2193.0), (2114.3, 2200.2), (2113.3, 2202.1), (2111.8, 2203.0), (2097.2, 2203.0),
            (2094.8, 2202.4), (2093.2, 2200.0), (2093.2, 2192.0), (2092.2, 2190.9), (2091.0, 2190.4),
            (2069.1, 2190.6), (2065.0, 2191.7), (2055.9, 2196.7), (2053.8, 2197.0), (2052.1, 2196.7),
            (1995.0, 2163.8), (1993.6, 2162.1), (1993.5, 2160.2), (1994.1, 2158.9), (1998.7, 2151.0),
            (2000.1, 2149.7), (2000.9, 2149.4), (2003.2, 2149.8), (2008.4, 2152.8), (2009.4, 2153.7),
            (2009.9, 2155.0), (2009.8, 2156.8), (2004.6, 2165.6), (2004.2, 2166.9), (2004.7, 2169.1),
            (2005.8, 2170.0), (2050.8, 2196.0), (2053.2, 2196.9), (2055.9, 2196.7), (2065.0, 2191.7),
            (2069.1, 2190.6), (2090.1, 2190.3), (2091.0, 2190.4), (2092.8, 2191.4), (2094.1, 2191.4),
            (2096.0, 2190.2), (2110.8, 2190.2), (2113.0, 2191.0), (2114.1, 2193.0), (2114.3, 2200.2),
            (2113.3, 2202.1), (2111.8, 2203.0), (2096.1, 2202.9), (2094.8, 2202.4), (2093.6, 2201.1),
            (2093.2, 2200.0), (2093.2, 2192.0), (2095.2, 2189.9), (2093.6, 2188.3), (2093.3, 2187.0),
            (2093.3, 2172.0), (2093.9, 2169.1), (2098.0, 2161.0), (2097.9, 2160.2), (2099.2, 2159.0),
            (2112.6, 2135.7), (2113.6, 2134.5), (2115.8, 2133.9), (2121.0, 2136.4), (2123.2, 2136.2),
            (2124.3, 2135.3), (2133.8, 2118.8), (2134.9, 2118.9),
        ],
    },
    ("commerce", "1691"): {
        "forward": True,
        "box": (2018, 2098, 2131, 2208),
        "waypoints": [
            ((2023.9, 2120.8), (2015.0, 2120.2)),
            ((2112.4, 2202.6), (2111.8, 2203.0)),
        ],
        "path": [
            (2134.9, 2118.9), (2133.8, 2118.8), (2124.3, 2135.3), (2123.2, 2136.2), (2121.0, 2136.4),
            (2115.8, 2133.9), (2113.6, 2134.5), (2112.6, 2135.7), (2104.5, 2149.7), (2105.0, 2151.5),
            (2103.9, 2151.7), (2102.7, 2152.9), (2099.2, 2159.0), (2097.9, 2160.2), (2097.1, 2160.5),
            (2094.9, 2159.9), (2068.8, 2141.9), (2065.0, 2141.6), (2010.1, 2141.6), (2008.9, 2141.2),
            (2008.0, 2140.0), (2007.9, 2122.0), (2008.6, 2120.7), (2010.1, 2120.2), (2021.1, 2120.2),
            (2022.7, 2119.8), (2023.7, 2120.9), (2023.7, 2138.8), (2023.6, 2140.0), (2023.0, 2141.1),
            (2023.8, 2141.6), (2065.0, 2141.6), (2068.8, 2141.9), (2094.9, 2159.9), (2098.0, 2161.0),
            (2094.7, 2166.9), (2093.3, 2172.0), (2093.3, 2187.0), (2094.1, 2189.1), (2095.2, 2189.9),
            (2093.3, 2193.0), (2093.2, 2200.0), (2093.6, 2201.1), (2094.8, 2202.4), (2096.1, 2202.9),
            (2111.8, 2203.0), (2113.3, 2202.1), (2114.3, 2200.2), (2114.1, 2193.0), (2113.0, 2191.0),
            (2110.8, 2190.2), (2096.0, 2190.2), (2095.2, 2189.9), (2093.6, 2188.3), (2093.3, 2187.0),
            (2093.4, 2171.0), (2094.4, 2167.4), (2098.0, 2161.0), (2094.9, 2159.9), (2068.8, 2141.9),
            (2065.0, 2141.6), (2010.1, 2141.6), (2008.9, 2141.2), (2008.0, 2140.0), (2007.9, 2138.9),
            (2007.9, 2122.0), (2008.6, 2120.7), (2010.1, 2120.2), (2021.1, 2120.2), (2022.7, 2119.8),
            (2023.7, 2120.9), (2023.7, 2138.8), (2023.6, 2140.0), (2023.0, 2141.1), (2023.8, 2141.6),
            (2065.0, 2141.6), (2068.8, 2141.9), (2094.9, 2159.9), (2097.1, 2160.5), (2097.9, 2160.2),
            (2099.2, 2159.0), (2112.6, 2135.7), (2113.6, 2134.5), (2115.8, 2133.9), (2121.0, 2136.4),
            (2123.2, 2136.2), (2124.3, 2135.3), (2133.8, 2118.8), (2134.9, 2118.9),
        ],
    },
    ("commerce", "1692"): {
        "forward": True,
        "box": (2019, 1896, 2125, 2165),
        "waypoints": [
            ((2059.8, 1902.8), (2047.4, 1856.3)),
        ],
        "path": [
            (2134.9, 2118.9), (2133.8, 2118.8), (2124.3, 2135.3), (2123.2, 2136.2), (2121.0, 2136.4),
            (2115.8, 2133.9), (2113.6, 2134.5), (2112.6, 2135.7), (2104.5, 2149.7), (2105.0, 2151.5),
            (2103.9, 2151.7), (2102.7, 2152.9), (2099.2, 2159.0), (2097.9, 2160.2), (2097.1, 2160.5),
            (2094.9, 2159.9), (2068.8, 2141.9), (2065.0, 2141.6), (2010.1, 2141.6), (2008.9, 2141.2),
            (2008.0, 2140.0), (2007.9, 2122.0), (2008.6, 2120.7), (2010.1, 2120.2), (2022.1, 2120.1),
            (2023.3, 2119.2), (2023.7, 2118.0), (2024.0, 2115.3), (2023.7, 2104.9), (2024.0, 2103.1),
            (2024.7, 2101.7), (2025.8, 2100.6), (2027.8, 2099.6), (2040.1, 2099.4), (2041.9, 2099.1),
            (2044.4, 2097.4), (2045.4, 2095.3), (2045.6, 2026.2), (2045.2, 2023.8), (2044.0, 2021.9),
            (2043.1, 2021.1), (2040.9, 2020.3), (2023.0, 2020.1), (2021.6, 2019.3), (2020.7, 2018.1),
            (2020.0, 2016.0), (2020.0, 2013.8), (2020.3, 2005.0), (2022.2, 1998.2), (2045.1, 1958.1),
            (2047.0, 1951.9), (2047.4, 1947.8), (2047.4, 1856.3), (2047.4, 1947.8), (2047.0, 1951.9),
            (2046.0, 1955.8), (2044.7, 1958.8), (2022.2, 1998.2), (2020.3, 2005.0), (2020.0, 2013.8),
            (2020.0, 2016.0), (2020.7, 2018.1), (2021.6, 2019.3), (2023.0, 2020.1), (2040.9, 2020.3),
            (2043.1, 2021.1), (2044.0, 2021.9), (2045.2, 2023.8), (2045.6, 2026.2), (2045.5, 2094.8),
            (2044.4, 2097.4), (2041.9, 2099.1), (2040.1, 2099.4), (2027.8, 2099.6), (2025.8, 2100.6),
            (2024.7, 2101.7), (2024.0, 2103.1), (2023.7, 2104.9), (2024.0, 2115.3), (2023.7, 2118.0),
            (2023.3, 2119.2), (2022.1, 2120.1), (2010.1, 2120.2), (2008.6, 2120.7), (2007.9, 2122.0),
            (2008.0, 2140.0), (2008.9, 2141.2), (2010.1, 2141.6), (2065.0, 2141.6), (2068.8, 2141.9),
            (2094.9, 2159.9), (2097.1, 2160.5), (2097.9, 2160.2), (2099.2, 2159.0), (2112.6, 2135.7),
            (2113.6, 2134.5), (2115.8, 2133.9), (2121.0, 2136.4), (2123.2, 2136.2), (2124.3, 2135.3),
            (2133.8, 2118.8), (2134.9, 2118.9),
        ],
    },
    ("commerce", "1694"): [{
        "forward": True,
        "pass": 0,
        "box": (2066, 2160, 2112, 2214),
        "waypoints": [
            ((2094.8, 2187.2), (2114.3, 2197.0)),
            ((2092.7, 2191.8), (2097.5, 2203.0)),
        ],
        "path": [
            (2093.3, 2190.5), (2096.5, 2190.2), (2110.8, 2190.2), (2113.0, 2191.0), (2114.1, 2193.0),
            (2114.3, 2200.2), (2113.3, 2202.1), (2111.8, 2203.0), (2096.6, 2203.0), (2088.5, 2206.0),
            (2073.0, 2215.1),
        ],
    }, {
        "forward": True,
        "pass": -1,
        "box": (2066, 2160, 2112, 2214),
        "path": [(2070.0, 2216.9), (2088.5, 2206.0), (2093.3, 2199.2), (2093.3, 2190.5)],
    }],
    ("commerce", "1695"): [{
        "forward": True,
        "pass": 0,
        "box": (2070, 2160, 2140, 2220),
        "waypoints": [
            ((2097.8, 2178.2), (2111.7, 2190.4)),
            ((2092.1, 2197.0), (2114.8, 2203.0)),
        ],
        "path": [
            (2093.3, 2190.5), (2096.0, 2190.2), (2111.7, 2190.4), (2113.0, 2191.0), (2114.1, 2193.0),
            (2114.3, 2200.2), (2113.6, 2201.8), (2114.8, 2203.0), (2147.1, 2203.0), (2148.8, 2202.5),
            (2149.6, 2201.7), (2151.3, 2201.0), (2144.0, 2189.3), (2134.3, 2177.8), (2122.5, 2165.8),
            (2106.0, 2151.8), (2105.0, 2151.5), (2103.9, 2151.7), (2102.7, 2152.9), (2099.2, 2159.0),
        ],
    }, {
        "forward": True,
        "pass": -1,
        "box": (2070, 2160, 2140, 2220),
        "waypoints": [
            ((2125.4, 2203.7), (2151.3, 2201.0)),
            ((2092.1, 2196.7), (2114.0, 2203.0)),
            ((2078.4, 2189.9), (2094.8, 2202.4)),
        ],
        "path": [
            (2114.5, 2159.0), (2122.5, 2165.8), (2134.3, 2177.8), (2144.0, 2189.3), (2151.3, 2201.0), (2149.6, 2201.7), (2148.8, 2202.5), (2147.1, 2203.0),
            (2096.6, 2203.0), (2094.8, 2202.4), (2093.3, 2199.7), (2093.3, 2190.5),
        ],
    }, {
        "pass": 0,
        "box": (1992, 2088, 2056, 2128),
        "path": [(2009.4, 2107.5), (2053.0, 2133.3)],
    }, {
        "pass": -1,
        "box": (1992, 2088, 2056, 2128),
        "path": [(2009.4, 2107.5), (2053.0, 2133.3)],
    }],
    ("compton", "1"): [{
        "pass": 0,
        "box": (1810, 2632, 1845, 2668),
        "path": [(1834.1, 2660.3), (1830.2, 2660.3), (1826.9, 2657.0), (1826.9, 2630.0)],
    }, {
        "pass": -1,
        "box": (1810, 2632, 1845, 2668),
        "path": [(1826.9, 2632.0), (1826.9, 2657.0), (1830.2, 2660.3), (1834.1, 2660.3)],
    }],
    ("compton", "2"): [{
        "exact": True,
        "box": (1736, 2684, 1787, 2712),
        "path": [(1756.5, 2690.0), (1752.4, 2690.1), (1749.1, 2693.3), (1749.1, 2704.2), (1752.4, 2707.5),
                 (1779.3, 2707.5), (1782.5, 2710.8), (1782.5, 2736.0), (1781.3, 2738.0)],
    }, {
        "pass": 0,
        "box": (1810, 2628, 1840, 2668),
        "path": [(1834.1, 2660.3), (1830.1, 2660.3), (1827.5, 2662.5)],
    }, {
        "pass": -1,
        "box": (1810, 2628, 1840, 2668),
        "path": [(1827.0, 2662.5), (1830.1, 2660.3), (1834.1, 2660.3)],
    }],
    ("compton", "3"): {
        "exact": True,
        "forward": True,
        "box": (1810, 2550, 1900, 2660),
        "waypoints": [
            ((1837.3, 2652.7), (1845.0, 2659.3)), ((1869.9, 2641.5), (1885.0, 2638.8)),
            ((1884.4, 2582.5), (1900.0, 2591.3)), ((1866.5, 2618.9), (1885.0, 2620.2)),
        ],
        "path": [
            (1834.1, 2660.3), (1838.7, 2660.3), (1852.3, 2658.2), (1854.6, 2658.2),
            (1856.8, 2654.9), (1856.9, 2623.5), (1854.8, 2620.2), (1852.7, 2616.9),
            (1852.6, 2562.8), (1855.9, 2559.5), (1870.9, 2559.5), (1874.2, 2562.8),
            (1874.3, 2635.5), (1877.5, 2638.8), (1915.9, 2638.9), (1919.2, 2635.6),
            (1919.2, 2594.6), (1915.9, 2591.3), (1899.2, 2591.3), (1895.9, 2594.6),
            (1895.9, 2616.9), (1892.6, 2620.2), (1877.5, 2620.2), (1874.3, 2616.9),
            (1874.2, 2562.8), (1870.9, 2559.5), (1855.9, 2559.5), (1852.6, 2562.8),
            (1852.7, 2616.9), (1854.8, 2620.2), (1856.9, 2623.5), (1856.8, 2654.9),
            (1854.6, 2658.2), (1852.3, 2658.2), (1838.7, 2660.3), (1834.1, 2660.3),
        ],
    },
    ("compton", "4"): {
        "exact": True,
        "forward": True,
        "box": (1780, 2600, 2080, 2780),
        "path": [
            (1834.05, 2660.32), (1829.12, 2660.46), (1827.92, 2661.12),
            (1826.93, 2662.65), (1826.81, 2686.51), (1825.99, 2689.77),
            (1869.49, 2689.60), (1870.87, 2689.90), (1872.23, 2691.08),
            (1872.72, 2692.37), (1872.73, 2712.94), (1873.53, 2715.08),
            (1874.62, 2715.90), (1876.00, 2716.20), (1893.32, 2716.08),
            (1894.98, 2715.31), (1896.08, 2713.32), (1896.14, 2690.55),
            (1896.63, 2689.26), (1898.00, 2688.07), (1899.38, 2687.77),
            (2014.99, 2687.67), (2017.00, 2686.79), (2018.53, 2685.36),
            (2024.51, 2674.25), (2025.39, 2669.73), (2025.39, 2661.39),
            (2024.86, 2659.61), (2023.50, 2658.42), (2022.08, 2658.12),
            (1860.08, 2658.12), (1857.94, 2657.74), (1856.95, 2657.01),
            (1856.25, 2657.04), (1855.20, 2658.03), (1853.05, 2658.17),
            (1834.00, 2660.30),
        ],
    },
    ("compton", "5"): [{
        "exact": True,
        "pass": 0,
        "box": (1820, 2630, 1900, 2717),
        "path": [(1834.1, 2660.3), (1838.7, 2660.3), (1852.3, 2658.2), (1860.1, 2658.1), (1890.7, 2658.1),
                 (1896.1, 2663.5), (1896.1, 2673.0)],
    }, {
        "exact": True,
        "pass": -1,
        "box": (1725, 2525, 1845, 2650),
        "path": [
            (1721.0, 2576.0), (1721.0, 2563.0), (1724.2, 2559.5), (1779.4, 2559.5),
            (1782.7, 2556.2), (1782.7, 2511.3), (1782.7, 2556.2), (1785.9, 2559.5),
            (1802.6, 2559.5), (1807.5, 2562.3), (1818.0, 2580.3), (1821.5, 2586.3),
            (1827.0, 2609.9), (1827.0, 2651.9), (1826.9, 2657.0), (1830.2, 2660.3),
            (1834.1, 2660.3),
        ],
    }],
    ("westcovina", "GreenLine"): [{
        "shape_ids": ("p_901761",),
        "exact": True,
        "forward": True,
        "box": (2880, 1700, 3220, 2220),
        "path": [
            (3158.93, 2073.71), (3156.96, 2074.24), (3134.96, 2074.24),
            (3133.59, 2073.93), (3132.22, 2072.75), (3131.69, 2070.93),
            (3131.69, 2031.93), (3129.81, 2028.21), (3127.13, 2025.22),
            (3124.25, 2023.52), (3120.94, 2022.67), (3090.39, 2022.54),
            (3088.63, 2022.26), (3086.15, 2021.16), (3083.71, 2018.77),
            (3082.32, 2015.39), (3082.17, 1996.69), (3081.53, 1992.23),
            (3079.62, 1988.29), (3076.69, 1985.06), (3072.93, 1982.71),
            (3068.23, 1981.33), (3030.94, 1981.16), (3027.96, 1980.41),
            (3025.88, 1978.23), (3025.26, 1976.01), (3025.24, 1947.25),
            (3024.83, 1945.22), (3024.06, 1943.89), (3022.32, 1942.44),
            (3020.10, 1941.82), (2995.32, 1941.74), (2993.40, 1941.05),
            (2992.20, 1940.11), (2990.80, 1937.43), (2990.75, 1905.15),
            (2991.28, 1903.36), (2992.28, 1901.83), (2993.66, 1900.64),
            (2995.33, 1899.86), (2999.97, 1899.59), (3105.97, 1899.87),
            (3107.86, 1899.60), (3109.53, 1898.82), (3111.46, 1896.90),
            (3112.48, 1893.84), (3112.51, 1858.19),
        ],
    }, {
        "shape_ids": ("p_901771",),
        "exact": True,
        "forward": True,
        "box": (2880, 1700, 3220, 2220),
        "path": [
            (3112.51, 1858.19), (3112.48, 1893.84), (3111.46, 1896.90),
            (3109.53, 1898.82), (3107.86, 1899.60), (3105.97, 1899.87),
            (2999.97, 1899.59), (2995.33, 1899.86), (2993.66, 1900.64),
            (2992.28, 1901.83), (2991.28, 1903.36), (2990.75, 1905.15),
            (2990.80, 1937.43), (2992.20, 1940.11), (2993.40, 1941.05),
            (2995.32, 1941.74), (3020.10, 1941.82), (3022.32, 1942.44),
            (3024.06, 1943.89), (3024.83, 1945.22), (3025.24, 1947.25),
            (3025.26, 1976.01), (3025.88, 1978.23), (3027.96, 1980.41),
            (3030.94, 1981.16), (3068.23, 1981.33), (3072.93, 1982.71),
            (3076.69, 1985.06), (3079.62, 1988.29), (3081.53, 1992.23),
            (3082.17, 1996.69), (3082.32, 2015.39), (3083.71, 2018.77),
            (3086.15, 2021.16), (3088.63, 2022.26), (3090.39, 2022.54),
            (3119.67, 2022.58), (3123.31, 2023.16), (3126.33, 2024.62),
            (3128.36, 2026.36), (3129.81, 2028.21), (3131.69, 2031.93),
            (3131.69, 2044.93), (3135.16, 2043.81), (3157.16, 2043.81),
            (3159.30, 2044.62), (3160.12, 2045.71), (3160.43, 2047.08),
            (3160.43, 2070.97), (3159.90, 2072.75), (3158.93, 2073.71),
        ],
    }],
    ("cudahy", "CART"): {
        "exact": True,
        "forward": True,
        "box": (1850, 2250, 2100, 2420),
        "waypoints": [
            ((2031.4, 2346.2), (2013.4, 2338.9)), ((2034.3, 2323.2), (2015.1, 2319.8)),
            ((1927.0, 2303.7), (1929.0, 2319.8)), ((1944.6, 2332.6), (1944.2, 2333.0)),
        ],
        "path": [
            (1975.0, 2346.0), (1975.0, 2338.9), (2013.4, 2338.9), (2016.6, 2335.7),
            (2016.6, 2333.4), (2013.4, 2330.1), (1975.0, 2330.1), (1975.0, 2319.8),
            (2015.1, 2319.8), (1929.0, 2319.8), (1925.8, 2323.0), (1925.8, 2326.9),
            (1929.0, 2330.1), (1944.2, 2330.1), (1944.2, 2319.8), (1975.0, 2319.8),
            (1975.0, 2330.1), (1944.2, 2330.1), (1944.3, 2336.6), (1945.4, 2338.1), (1947.0, 2338.9),
            (2013.4, 2338.9), (2015.2, 2338.4),
        ],
    },
    ("bellflower", "NorthRoute"): [{
        "shape_ids": ("NorthRoute-A-IB",),
        "exact": True,
        "forward": True,
        "box": (2100, 2560, 2330, 2840),
        "path": [
            (2218.89, 2702.08), (2218.83, 2657.08), (2218.52, 2655.70),
            (2217.70, 2654.61), (2215.55, 2653.81), (2156.21, 2653.81),
            (2154.83, 2653.50), (2153.75, 2652.68), (2152.95, 2650.54),
            (2153.06, 2627.53), (2153.37, 2626.16), (2154.97, 2624.57),
            (2156.35, 2624.26), (2254.90, 2624.26), (2256.09, 2623.89),
            (2257.90, 2624.26), (2265.37, 2624.20), (2268.27, 2624.57),
            (2269.36, 2625.39), (2270.16, 2627.81), (2270.11, 2651.81),
            (2269.30, 2653.96), (2268.21, 2654.78), (2266.84, 2655.08),
            (2256.55, 2655.12), (2266.84, 2655.08), (2268.21, 2654.78),
            (2269.30, 2653.96), (2269.97, 2652.76), (2270.16, 2627.81),
            (2269.36, 2625.39), (2268.27, 2624.57), (2265.37, 2624.20),
            (2257.90, 2624.26), (2256.09, 2623.89), (2254.90, 2624.26),
            (2221.90, 2624.26), (2218.99, 2623.04), (2219.07, 2596.81),
            (2219.88, 2594.67), (2220.97, 2593.85), (2222.35, 2593.54),
            (2250.92, 2593.54), (2253.06, 2594.35), (2253.89, 2595.44),
            (2254.19, 2596.81), (2254.19, 2620.81), (2254.50, 2622.30),
            (2256.09, 2623.89), (2257.46, 2624.20), (2265.37, 2624.20),
            (2268.27, 2624.57), (2269.36, 2625.39), (2270.16, 2627.81),
            (2269.97, 2652.76), (2269.30, 2653.96), (2268.21, 2654.78),
            (2266.84, 2655.08), (2256.55, 2655.12), (2254.89, 2655.89),
            (2254.07, 2656.98), (2253.76, 2658.35), (2253.76, 2718.65),
            (2253.45, 2720.02), (2251.86, 2721.61), (2250.49, 2721.92),
            (2237.35, 2721.91), (2235.97, 2721.60), (2234.38, 2720.01),
            (2233.77, 2715.63), (2232.18, 2714.04), (2230.81, 2713.74),
            (2222.17, 2713.74), (2220.03, 2712.95), (2219.21, 2711.89),
            (2218.76, 2709.63), (2218.89, 2705.08),
        ],
    }, {
        "shape_ids": ("NorthRoute-B-IB",),
        "exact": True,
        "forward": True,
        "box": (2100, 2560, 2330, 2840),
        "path": [
            (2218.89, 2702.08), (2218.83, 2657.08), (2218.52, 2655.70),
            (2217.70, 2654.61), (2215.55, 2653.81), (2156.21, 2653.81),
            (2154.83, 2653.50), (2153.75, 2652.68), (2152.95, 2650.54),
            (2153.06, 2627.53), (2153.37, 2626.16), (2154.20, 2625.07),
            (2156.35, 2624.26), (2254.90, 2624.26), (2256.09, 2623.89),
            (2257.90, 2624.26), (2266.90, 2624.26), (2268.27, 2624.57),
            (2269.36, 2625.39), (2270.16, 2627.81), (2269.97, 2652.76),
            (2269.30, 2653.96), (2268.21, 2654.78), (2266.84, 2655.08),
            (2257.03, 2655.08), (2255.66, 2655.39), (2254.57, 2656.21),
            (2253.90, 2657.41), (2253.76, 2718.65), (2253.45, 2720.02),
            (2251.86, 2721.61), (2250.49, 2721.92), (2237.35, 2721.91),
            (2235.97, 2721.60), (2234.38, 2720.01), (2233.77, 2715.63),
            (2232.18, 2714.04), (2230.81, 2713.74), (2222.17, 2713.74),
            (2220.03, 2712.95), (2219.21, 2711.89), (2218.76, 2709.63),
            (2218.89, 2705.08),
        ],
    }],
    ("bellflower", "SouthRoute"): {
        "exact": True,
        "forward": True,
        "box": (2100, 2560, 2330, 2840),
        "path": [
            (2233.27, 2714.87), (2234.08, 2717.01), (2234.38, 2720.01),
            (2235.97, 2721.60), (2237.35, 2721.91), (2248.46, 2721.92),
            (2249.64, 2722.22), (2250.58, 2723.05), (2251.27, 2725.19),
            (2251.27, 2749.19), (2256.06, 2750.12), (2280.06, 2750.12),
            (2281.43, 2750.43), (2283.02, 2752.02), (2283.33, 2753.39),
            (2283.33, 2784.88), (2283.02, 2786.25), (2281.43, 2787.84),
            (2280.06, 2788.15), (2254.54, 2788.15), (2252.40, 2787.34),
            (2251.57, 2786.25), (2251.27, 2784.88), (2251.27, 2752.19),
            (2247.06, 2750.12), (2156.31, 2750.12), (2154.94, 2749.82),
            (2153.35, 2748.23), (2153.04, 2746.85), (2153.04, 2695.85),
            (2153.85, 2693.46), (2154.94, 2692.63), (2156.31, 2692.32),
            (2183.38, 2692.31), (2184.58, 2692.97), (2185.41, 2694.05),
            (2185.71, 2695.42), (2185.71, 2703.91), (2186.02, 2705.29),
            (2187.61, 2706.89), (2188.98, 2707.20), (2216.57, 2707.49),
            (2217.77, 2708.14), (2218.60, 2709.21), (2219.43, 2712.28),
            (2220.80, 2713.44), (2222.17, 2713.74), (2230.81, 2713.74),
            (2232.18, 2714.04), (2233.27, 2714.87),
        ],
    },
    ("glendora", "MiddayShuttle:Orange"): [{
        "shape_ids": ("MiddayShuttle:Orange-B-IB",),
        "exact": True,
        "forward": True,
        "box": (3130, 1420, 3222, 1745),
        "path": [
            (3157.0, 1435.1), (3166.0, 1435.1), (3201.6, 1435.1), (3203.3, 1435.4),
            (3204.8, 1436.2), (3205.9, 1437.4), (3206.7, 1438.9), (3207.0, 1440.6),
            (3207.0, 1783.6), (3206.8, 1784.6), (3206.4, 1785.5), (3205.7, 1786.2),
            (3204.8, 1786.7), (3203.7, 1786.8), (3181.0, 1786.8), (3179.9, 1786.7),
            (3179.0, 1786.2), (3178.3, 1785.5), (3177.9, 1784.6), (3177.7, 1783.6),
            (3177.7, 1775.4), (3177.9, 1774.4), (3178.3, 1773.5), (3179.0, 1772.8),
            (3179.9, 1772.3), (3181.0, 1772.2), (3203.7, 1772.2), (3204.8, 1772.0),
            (3205.7, 1771.5), (3206.4, 1770.8), (3206.8, 1769.9), (3207.0, 1768.9),
            (3207.0, 1570.9), (3206.8, 1569.9), (3206.4, 1569.0), (3205.7, 1568.3),
            (3204.8, 1567.8), (3203.7, 1567.7), (3180.9, 1567.7), (3179.9, 1567.5),
            (3179.0, 1567.0), (3178.3, 1566.3), (3177.8, 1565.4), (3177.7, 1564.4),
            (3177.7, 1528.4), (3177.9, 1526.7), (3178.7, 1525.2), (3179.9, 1524.0),
            (3181.4, 1523.3), (3183.1, 1523.0), (3201.4, 1523.0), (3203.2, 1522.7),
            (3204.7, 1521.9), (3205.8, 1520.8), (3206.6, 1519.3), (3207.0, 1517.5),
            (3207.0, 1440.6), (3206.7, 1438.9), (3205.9, 1437.4), (3204.8, 1436.2),
            (3203.3, 1435.4), (3201.6, 1435.1), (3143.4, 1435.1), (3142.4, 1435.3),
            (3141.5, 1435.8), (3140.8, 1436.5), (3140.3, 1437.4), (3140.2, 1438.4),
            (3140.2, 1452.0),
        ],
    }, {
        "shape_ids": ("MiddayShuttle:Orange-C-IB",),
        "exact": True,
        "forward": True,
        "box": (3163, 1450, 3222, 1745),
        "path": [
            (3166.0, 1435.1), (3201.6, 1435.1), (3203.3, 1435.4), (3204.8, 1436.2),
            (3205.9, 1437.4), (3206.7, 1438.9), (3207.0, 1440.6), (3207.0, 1783.6),
            (3206.8, 1784.6), (3206.4, 1785.5), (3205.7, 1786.2), (3204.8, 1786.7),
            (3203.7, 1786.8), (3181.0, 1786.8), (3179.9, 1786.7), (3179.0, 1786.2),
            (3178.3, 1785.5), (3177.9, 1784.6), (3177.7, 1783.6), (3177.7, 1775.4),
            (3177.9, 1774.4), (3178.3, 1773.5), (3179.0, 1772.8), (3179.9, 1772.3),
            (3181.0, 1772.2), (3203.7, 1772.2), (3204.8, 1772.0), (3205.7, 1771.5),
            (3206.4, 1770.8), (3206.8, 1769.9), (3207.0, 1768.9), (3207.0, 1570.9),
            (3206.8, 1569.9), (3206.4, 1569.0), (3205.7, 1568.3), (3204.8, 1567.8),
            (3203.7, 1567.7), (3180.9, 1567.7), (3179.9, 1567.5), (3179.0, 1567.0),
            (3178.3, 1566.3), (3177.8, 1565.4), (3177.7, 1564.4), (3177.7, 1528.4),
            (3177.9, 1526.7), (3178.7, 1525.2), (3179.9, 1524.0), (3181.4, 1523.3),
            (3183.1, 1523.0), (3201.4, 1523.0), (3203.2, 1522.7), (3204.7, 1521.9),
            (3205.8, 1520.8), (3206.6, 1519.3), (3207.0, 1517.5), (3207.0, 1475.5),
        ],
    }],
    ("sierramadre", "GatewayCoach"): [{
        "shape_ids": ("p_1274268",),
        "exact": True,
        "forward": True,
        "box": (2380, 1280, 2580, 1440),
        "waypoints": [
            ((2530.7, 1355.5), (2532.8, 1357.0)),
            ((2528.3, 1334.0), (2532.0, 1317.8)),
            ((2517.6, 1334.7), (2513.8, 1315.2)),
            ((2515.8, 1323.2), (2511.8, 1303.6)),
            ((2502.0, 1324.7), (2496.3, 1303.6)),
            ((2502.7, 1335.9), (2494.3, 1315.5)),
            ((2449.2, 1341.0), (2455.1, 1318.2)),
            ((2450.7, 1362.7), (2455.1, 1357.9)),
            ((2462.4, 1361.6), (2472.1, 1360.6)),
            ((2464.5, 1383.5), (2472.1, 1375.1)),
            ((2453.1, 1384.7), (2455.0, 1377.8)),
            ((2456.0, 1412.2), (2454.4, 1415.0)),
        ],
        "path": [
            (2550.0, 1359.2), (2535.9, 1359.2), (2534.9, 1359.1), (2534.0, 1358.6),
            (2533.3, 1357.9), (2532.8, 1357.0), (2532.6, 1356.0), (2532.6, 1319.8),
            (2532.5, 1318.7), (2532.0, 1317.8), (2531.3, 1317.1), (2530.4, 1316.7),
            (2529.4, 1316.5), (2516.5, 1316.5), (2515.4, 1316.3), (2514.5, 1315.9),
            (2513.8, 1315.2), (2513.3, 1314.3), (2513.2, 1313.2), (2513.2, 1306.2),
            (2513.0, 1305.2), (2512.5, 1304.3), (2511.8, 1303.6), (2510.9, 1303.1),
            (2509.9, 1303.0), (2498.2, 1303.0), (2497.2, 1303.1), (2496.3, 1303.6),
            (2495.6, 1304.3), (2495.1, 1305.2), (2494.9, 1306.2), (2494.9, 1313.6),
            (2494.8, 1314.6), (2494.3, 1315.5), (2493.6, 1316.2), (2492.7, 1316.7),
            (2491.7, 1316.8), (2457.7, 1316.8), (2456.7, 1317.0), (2455.8, 1317.5),
            (2455.1, 1318.2), (2454.6, 1319.1), (2454.4, 1320.1), (2454.4, 1356.0),
            (2454.6, 1357.0), (2455.1, 1357.9), (2455.8, 1358.6), (2456.7, 1359.1),
            (2457.7, 1359.3), (2469.4, 1359.3), (2470.5, 1359.5), (2471.4, 1359.9),
            (2472.1, 1360.6), (2472.5, 1361.5), (2472.7, 1362.6), (2472.7, 1373.2),
            (2472.5, 1374.2), (2472.1, 1375.1), (2471.4, 1375.8), (2470.5, 1376.3),
            (2469.4, 1376.5), (2457.6, 1376.5), (2456.6, 1376.6), (2455.7, 1377.1),
            (2455.0, 1377.8), (2454.5, 1378.7), (2454.4, 1379.7), (2454.4, 1416.5),
            (2454.2, 1417.5), (2453.7, 1418.4), (2453.0, 1419.1), (2452.1, 1419.6),
            (2451.1, 1419.7), (2441.3, 1419.7),
        ],
    }, {
        "shape_ids": ("p_1274269",),
        "exact": True,
        "forward": True,
        "box": (2380, 1280, 2580, 1440),
        "waypoints": [
            ((2497.0, 1362.7), (2485.8, 1363.6)),
            ((2504.1, 1364.5), (2496.1, 1366.5)),
            ((2492.0, 1365.6), (2485.8, 1369.5)),
            ((2477.0, 1338.8), (2476.4, 1317.2)),
            ((2492.8, 1337.0), (2486.6, 1317.7)),
            ((2494.6, 1347.2), (2487.5, 1335.9)),
            ((2502.6, 1347.0), (2496.3, 1337.7)),
            ((2503.7, 1357.9), (2497.1, 1358.5)),
            ((2519.2, 1356.0), (2510.8, 1358.5)),
            ((2518.4, 1345.6), (2511.7, 1337.7)),
            ((2529.0, 1344.8), (2532.2, 1337.7)),
            ((2531.3, 1355.5), (2533.3, 1357.9)),
        ],
        "path": [
            (2457.7, 1359.3), (2475.5, 1359.3), (2475.5, 1361.4), (2475.6, 1362.1),
            (2475.9, 1362.7), (2476.4, 1363.2), (2477.0, 1363.5), (2477.7, 1363.6),
            (2493.9, 1363.6), (2494.6, 1363.7), (2495.2, 1364.0), (2495.6, 1364.5),
            (2495.9, 1365.1), (2496.1, 1365.8), (2496.1, 1367.3), (2495.9, 1368.0),
            (2495.6, 1368.6), (2495.2, 1369.1), (2494.6, 1369.4), (2493.9, 1369.5),
            (2477.7, 1369.5), (2477.0, 1369.4), (2476.4, 1369.1), (2475.9, 1368.6),
            (2475.6, 1368.0), (2475.5, 1367.3), (2475.5, 1319.0), (2475.6, 1318.3),
            (2475.9, 1317.7), (2476.4, 1317.2), (2477.0, 1316.9), (2477.7, 1316.8),
            (2484.9, 1316.8), (2485.6, 1316.9), (2486.2, 1317.2), (2486.6, 1317.7),
            (2487.0, 1318.3), (2487.1, 1319.0), (2487.1, 1334.6), (2487.2, 1335.3),
            (2487.5, 1335.9), (2488.0, 1336.3), (2488.6, 1336.7), (2489.2, 1336.8),
            (2494.5, 1336.8), (2495.2, 1336.9), (2495.8, 1337.2), (2496.3, 1337.7),
            (2496.6, 1338.3), (2496.7, 1339.0), (2496.7, 1357.2), (2496.8, 1357.9),
            (2497.1, 1358.5), (2497.6, 1358.9), (2498.2, 1359.3), (2498.9, 1359.4),
            (2509.1, 1359.4), (2509.7, 1359.3), (2510.3, 1358.9), (2510.8, 1358.5),
            (2511.1, 1357.9), (2511.2, 1357.2), (2511.2, 1339.0), (2511.3, 1338.3),
            (2511.7, 1337.7), (2512.1, 1337.2), (2512.7, 1336.9), (2513.4, 1336.8),
            (2530.4, 1336.8), (2531.1, 1336.9), (2531.7, 1337.2), (2532.2, 1337.7),
            (2532.5, 1338.3), (2532.6, 1339.0), (2532.6, 1355.2), (2532.8, 1357.0),
            (2533.3, 1357.9), (2534.0, 1358.6), (2534.9, 1359.1), (2535.9, 1359.2),
            (2550.0, 1359.2),
        ],
    }, {
        "shape_ids": ("p_1274324",),
        "exact": True,
        "forward": True,
        "box": (2380, 1280, 2580, 1440),
        "path": [
            (2457.7, 1359.3), (2475.5, 1359.3),
        ],
    }],
    ("simivalley", "15202"): [{
        "shape_ids": ("p_898113",),
        "exact": True,
        "forward": True,
        "box": (385, 960, 410, 1010),
        "path": [
            (384.6, 1002.2), (422.2, 1002.2), (426.3, 1002.9), (429.9, 1004.7),
            (432.8, 1007.6), (434.6, 1011.2), (435.3, 1015.3), (435.3, 1038.3),
        ],
    }, {
        "shape_ids": ("p_898185", "p_898186", "p_898484", "p_898485"),
        "exact": True,
        "forward": True,
        "box": (385, 960, 410, 1010),
        "path": [
            (435.3, 1038.3), (435.3, 1015.3), (434.6, 1011.2), (432.8, 1007.6),
            (429.9, 1004.7), (426.3, 1002.9), (422.2, 1002.2), (384.6, 1002.2),
        ],
    }],
    ("arcadia", "4404"): {
        "exact": True,
        "forward": True,
        "box": (2440, 1400, 2640, 1580),
        "waypoints": [
            ((2507.1, 1457.2), (2500.0, 1466.6)),
            ((2586.1, 1461.0), (2586.9, 1466.4)),
        ],
        "path": [
            (2586.9, 1483.3), (2586.2, 1483.3), (2581.2, 1483.6), (2576.2, 1484.4),
            (2571.4, 1485.7), (2566.7, 1487.5), (2562.2, 1489.8), (2555.2, 1493.8),
            (2508.0, 1521.1), (2506.9, 1521.6), (2505.7, 1522.1), (2504.5, 1522.4),
            (2503.2, 1522.6), (2501.9, 1522.7), (2501.8, 1522.7), (2501.2, 1522.6),
            (2500.7, 1522.4), (2500.4, 1522.0), (2500.1, 1521.5), (2500.0, 1521.0),
            (2500.0, 1466.6), (2500.0, 1521.0), (2500.1, 1521.5), (2500.4, 1522.0),
            (2500.7, 1522.4), (2501.2, 1522.6), (2501.8, 1522.7), (2501.9, 1522.7),
            (2503.2, 1522.6), (2504.5, 1522.4), (2505.7, 1522.1), (2506.9, 1521.6),
            (2508.0, 1521.1), (2555.2, 1493.8), (2562.2, 1489.8), (2566.7, 1487.5),
            (2571.4, 1485.7), (2576.2, 1484.4), (2581.2, 1483.6), (2586.2, 1483.3),
            (2586.9, 1483.3), (2586.9, 1466.4), (2595.9, 1466.4), (2596.5, 1466.5),
            (2597.0, 1466.7), (2597.4, 1467.2), (2597.7, 1467.7), (2597.8, 1468.3),
            (2597.8, 1475.0),
        ],
    },
    ("alhambra", "8576"): [{
        "shape_ids": ("72292",),
        "exact": True,
        "forward": True,
        "box": (2000, 1600, 2320, 1900),
        "path": [
            (2051.05, 1846.00), (2051.28, 1830.28), (2052.39, 1828.28),
            (2054.93, 1826.63), (2105.60, 1826.40), (2107.89, 1825.89),
            (2110.17, 1823.91), (2111.05, 1820.95), (2111.05, 1735.51),
            (2111.56, 1733.22), (2113.54, 1730.94), (2116.50, 1730.06),
            (2131.50, 1730.04), (2133.20, 1729.19), (2134.50, 1730.04),
            (2203.50, 1729.98), (2206.39, 1729.47), (2208.67, 1727.49),
            (2209.32, 1726.09), (2209.55, 1721.80), (2210.36, 1720.20),
            (2207.65, 1714.74), (2209.30, 1712.20), (2209.53, 1710.63),
            (2209.43, 1693.64), (2207.97, 1687.73), (2205.32, 1682.17),
            (2205.27, 1679.86), (2206.61, 1677.11), (2207.83, 1676.09),
            (2224.74, 1666.00), (2225.93, 1665.93), (2227.30, 1666.70),
            (2228.05, 1669.20), (2228.05, 1711.20),
        ],
    }, {
        "shape_ids": ("72293",),
        "exact": True,
        "forward": True,
        "box": (2000, 1600, 2320, 1900),
        "path": [
            (2228.05, 1711.20), (2228.03, 1716.08), (2227.23, 1718.23),
            (2226.14, 1719.05), (2224.76, 1719.35), (2212.82, 1719.35),
            (2211.05, 1719.75), (2210.08, 1720.47), (2209.55, 1721.80),
            (2209.32, 1726.09), (2208.67, 1727.49), (2206.39, 1729.47),
            (2204.90, 1729.92), (2134.50, 1730.04), (2133.20, 1729.19),
            (2131.50, 1730.04), (2116.50, 1730.06), (2113.54, 1730.94),
            (2111.56, 1733.22), (2111.05, 1735.51), (2111.05, 1820.95),
            (2110.17, 1823.91), (2108.56, 1825.51), (2105.60, 1826.40),
            (2054.93, 1826.63), (2052.39, 1828.28), (2051.28, 1830.28),
            (2051.05, 1846.00),
        ],
    }],
    ("alhambra", "8579"): {
        "exact": True,
        "forward": True,
        "box": (2000, 1600, 2320, 1900),
        "path": [
            (2261.92, 1791.55), (2260.54, 1791.25), (2244.86, 1791.25),
            (2243.48, 1790.94), (2241.89, 1789.35), (2241.59, 1787.98),
            (2241.35, 1746.88), (2240.70, 1745.49), (2239.10, 1743.88),
            (2237.71, 1743.23), (2231.93, 1742.77), (2230.54, 1742.12),
            (2228.56, 1739.84), (2228.05, 1737.55), (2228.05, 1723.20),
            (2225.71, 1719.22), (2212.82, 1719.35), (2211.05, 1719.75),
            (2206.37, 1715.57), (2204.07, 1716.08), (2140.03, 1716.08),
            (2137.07, 1716.96), (2135.47, 1718.57), (2134.58, 1721.53),
            (2134.45, 1726.19), (2134.09, 1727.58), (2132.82, 1729.56),
            (2131.50, 1730.04), (2114.93, 1730.29), (2112.39, 1731.94),
            (2111.56, 1733.22), (2111.05, 1735.51), (2111.05, 1796.95),
            (2112.93, 1798.95), (2114.31, 1798.64), (2260.54, 1798.64),
            (2261.92, 1798.34),
        ],
    },
    ("alhambra", "8575"): {
        "exact": True,
        "forward": True,
        "box": (2000, 1600, 2320, 1900),
        "path": [
            (2261.92, 1798.34), (2260.54, 1798.64), (2114.31, 1798.64),
            (2112.93, 1798.95), (2111.05, 1796.95), (2111.05, 1735.51),
            (2111.56, 1733.22), (2113.54, 1730.94), (2114.93, 1730.29),
            (2131.50, 1730.04), (2132.82, 1729.56), (2134.09, 1727.58),
            (2134.45, 1726.19), (2134.58, 1721.53), (2135.47, 1718.57),
            (2137.07, 1716.96), (2140.03, 1716.08), (2204.07, 1716.08),
            (2206.37, 1715.57), (2211.05, 1719.75), (2212.82, 1719.35),
            (2225.71, 1719.22), (2228.05, 1723.20), (2228.05, 1737.55),
            (2228.56, 1739.84), (2230.54, 1742.12), (2231.93, 1742.77),
            (2237.71, 1743.23), (2239.10, 1743.88), (2240.70, 1745.49),
            (2241.35, 1746.88), (2241.59, 1787.98), (2241.89, 1789.35),
            (2243.48, 1790.94), (2244.86, 1791.25), (2260.54, 1791.25),
            (2261.92, 1791.55),
        ],
    },
    ("cerritos", "2325"): {
        "shape_ids": ("21494",),
        "exact": True,
        "forward": True,
        "box": (2405, 2700, 2565, 2895),
        "waypoints": [
            ((2454.7, 2857.6), (2454.4, 2864.5)), ((2521.4, 2843.6), (2533.2, 2840.0)),
            ((2523.0, 2787.1), (2534.0, 2781.5)), ((2506.4, 2715.2), (2521.0, 2718.8)),
            ((2419.7, 2715.9), (2415.7, 2724.0)), ((2470.0, 2771.9), (2480.0, 2785.7)),
        ],
        "path": [
            (2454.4, 2779.0), (2454.4, 2877.0), (2454.6, 2878.0), (2455.1, 2878.9),
            (2455.8, 2879.6), (2456.7, 2880.1), (2457.7, 2880.3), (2529.9, 2880.3),
            (2531.0, 2880.1), (2531.8, 2879.6), (2532.6, 2878.9), (2533.0, 2878.0),
            (2533.2, 2877.0), (2533.2, 2783.9), (2533.4, 2782.9), (2533.8, 2782.0),
            (2534.5, 2781.3), (2535.4, 2780.8), (2536.5, 2780.6), (2554.2, 2780.3),
            (2555.2, 2780.1), (2556.1, 2779.7), (2556.8, 2778.9), (2557.3, 2778.0),
            (2557.4, 2777.0), (2557.4, 2758.5), (2557.3, 2757.5), (2556.8, 2756.6),
            (2556.1, 2755.9), (2555.2, 2755.4), (2554.2, 2755.3), (2538.5, 2755.3),
            (2537.5, 2755.1), (2536.6, 2754.6), (2535.9, 2753.9), (2535.4, 2753.0),
            (2535.2, 2752.0), (2535.2, 2722.1), (2535.1, 2721.1), (2534.6, 2720.2),
            (2533.9, 2719.5), (2533.0, 2719.0), (2532.0, 2718.8), (2418.9, 2718.8),
            (2417.9, 2719.0), (2417.0, 2719.5), (2416.3, 2720.2), (2415.8, 2721.1),
            (2415.7, 2722.1), (2415.7, 2751.9), (2415.8, 2752.9), (2416.3, 2753.8),
            (2417.0, 2754.5), (2417.9, 2755.0), (2418.9, 2755.2), (2451.2, 2755.2),
            (2452.2, 2755.3), (2453.1, 2755.8), (2453.8, 2756.5), (2454.3, 2757.4),
            (2454.5, 2758.4), (2454.4, 2767.7), (2454.6, 2768.8), (2455.0, 2769.9),
            (2455.6, 2771.0), (2456.4, 2771.9), (2457.3, 2772.6), (2500.8, 2797.8),
            (2501.7, 2798.4), (2502.5, 2799.4), (2503.1, 2800.4), (2503.5, 2801.5),
            (2503.6, 2802.7), (2503.6, 2812.3), (2503.5, 2813.3), (2503.0, 2814.2),
            (2502.3, 2814.9), (2501.4, 2815.4), (2500.3, 2815.6), (2454.4, 2815.6),
            (2454.4, 2779.0),
        ],
    },
    ("cerritos", "2326"): [{
        "shape_ids": ("21503",),
        "exact": True,
        "forward": True,
        "box": (2405, 2700, 2565, 2895),
        "waypoints": [
            ((2470.1, 2771.9), (2480.0, 2785.7)), ((2420.2, 2717.6), (2415.7, 2726.0)),
            ((2505.3, 2715.6), (2521.0, 2718.8)), ((2525.3, 2786.6), (2540.0, 2780.6)),
            ((2520.8, 2843.6), (2533.2, 2840.0)), ((2455.2, 2854.9), (2454.4, 2862.0)),
        ],
        "path": [
            (2454.4, 2779.0), (2454.4, 2815.6), (2500.3, 2815.6), (2501.4, 2815.4),
            (2502.3, 2814.9), (2503.0, 2814.2), (2503.5, 2813.3), (2503.6, 2812.3),
            (2503.6, 2802.7), (2503.5, 2801.5), (2503.1, 2800.4), (2502.5, 2799.4),
            (2501.7, 2798.4), (2500.8, 2797.8), (2457.3, 2772.6), (2456.4, 2771.9),
            (2455.6, 2771.0), (2455.0, 2769.9), (2454.6, 2768.8), (2454.4, 2767.7),
            (2454.5, 2758.4), (2454.3, 2757.4), (2453.8, 2756.5), (2453.1, 2755.8),
            (2452.2, 2755.3), (2451.2, 2755.2), (2418.9, 2755.2), (2417.9, 2755.0),
            (2417.0, 2754.5), (2416.3, 2753.8), (2415.8, 2752.9), (2415.7, 2751.9),
            (2415.7, 2722.1), (2415.8, 2721.1), (2416.3, 2720.2), (2417.0, 2719.5),
            (2417.9, 2719.0), (2418.9, 2718.8), (2532.0, 2718.8), (2533.0, 2719.0),
            (2533.9, 2719.5), (2534.6, 2720.2), (2535.1, 2721.1), (2535.2, 2722.1),
            (2535.2, 2752.0), (2535.4, 2753.0), (2535.9, 2753.9), (2536.6, 2754.6),
            (2537.5, 2755.1), (2538.5, 2755.3), (2554.2, 2755.3), (2555.2, 2755.4),
            (2556.1, 2755.9), (2556.8, 2756.6), (2557.3, 2757.5), (2557.4, 2758.5),
            (2557.4, 2777.0), (2557.3, 2778.0), (2556.8, 2778.9), (2556.1, 2779.7),
            (2555.2, 2780.1), (2554.2, 2780.3), (2536.5, 2780.6), (2535.4, 2780.8),
            (2534.5, 2781.3), (2533.8, 2782.0), (2533.4, 2782.9), (2533.2, 2783.9),
            (2533.2, 2877.0), (2533.0, 2878.0), (2532.6, 2878.9), (2531.8, 2879.6),
            (2531.0, 2880.1), (2529.9, 2880.3), (2457.7, 2880.3), (2456.7, 2880.1),
            (2455.8, 2879.6), (2455.1, 2878.9), (2454.6, 2878.0), (2454.4, 2877.0),
            (2454.4, 2815.6), (2500.3, 2815.6), (2501.4, 2815.4), (2502.3, 2814.9),
            (2503.0, 2814.2), (2503.5, 2813.3), (2503.6, 2812.3), (2503.6, 2802.7),
            (2503.5, 2801.5), (2503.1, 2800.4), (2502.5, 2799.4), (2501.7, 2798.4),
            (2500.8, 2797.8), (2457.2, 2772.6), (2456.3, 2772.2), (2455.5, 2772.3),
            (2454.9, 2772.6), (2454.5, 2773.3), (2454.4, 2774.2), (2454.4, 2779.0),
        ],
    }, {
        "shape_ids": ("21504",),
        "exact": True,
        "box": (2390, 2770, 2470, 2826),
        "path": [
            (2454.4, 2779.0), (2454.4, 2812.4), (2454.2, 2813.4), (2453.7, 2814.3),
            (2453.0, 2815.0), (2452.1, 2815.5), (2451.1, 2815.6), (2430.5, 2815.7),
        ],
    }, {
        "shape_ids": ("21504",),
        "exact": True,
        "box": (2305, 2733, 2345, 2792),
        "path": [(2346.2, 2794.0), (2346.2, 2788.8), (2342.9, 2785.5), (2323.1, 2785.5), (2317.6, 2780.1), (2317.5, 2743.5)],
    }, {
        "shape_ids": ("21505",),
        "exact": True,
        "box": (2290, 2780, 2428, 2890),
        "path": [
            (2302.5, 2788.1), (2309.3, 2788.1), (2312.6, 2791.3), (2312.6, 2848.9),
            (2315.9, 2852.2), (2380.6, 2852.2), (2383.9, 2855.5), (2383.9, 2874.5),
            (2387.2, 2877.7), (2413.5, 2877.7), (2416.8, 2874.5), (2416.8, 2819.0),
            (2420.1, 2815.7), (2440.5, 2815.7),
        ],
    }],
    ("flyaway", "TL"): [{
        "shape_ids": ("TL-2", "TL-6"),
        "pass": 0,
        "box": (1628, 1900, 1692, 2030),
        "path": [(1594.5, 2050.0), (1594.5, 2046.3), (1594.7, 2042.0), (1595.1, 2037.6), (1595.7, 2033.0),
                 (1596.7, 2028.4), (1597.8, 2023.8), (1606.9, 2003.6), (1609.8, 1998.6), (1625.0, 1985.0),
                 (1668.0, 1910.0)],
    }, {
        "shape_ids": ("TL-2", "TL-6"),
        "pass": -1,
        "box": (1628, 1900, 1692, 2030),
        "path": [(1594.5, 2050.0), (1594.5, 2046.3), (1594.7, 2042.0), (1595.1, 2037.6), (1595.7, 2033.0),
                 (1596.7, 2028.4), (1597.8, 2023.8), (1606.9, 2003.6), (1609.8, 1998.6), (1625.0, 1985.0),
                 (1668.0, 1910.0)],
    }],
    ("bellgardens", "130"): {
        "exact": True,
        "forward": True,
        "box": (1950, 2150, 2300, 2500),
        "path": [
            (2139.78, 2338.93), (2138.63, 2337.40), (2139.01, 2336.21),
            (2152.84, 2312.08), (2153.79, 2311.04), (2155.04, 2310.51),
            (2156.41, 2310.54), (2167.10, 2316.27), (2168.51, 2316.14),
            (2170.44, 2314.79), (2172.03, 2312.20), (2172.94, 2308.74),
            (2172.64, 2299.88), (2172.28, 2298.51), (2171.41, 2297.42),
            (2169.23, 2296.63), (2132.40, 2296.77), (2128.36, 2296.03),
            (2126.30, 2295.14), (2057.89, 2255.44), (2056.70, 2255.05),
            (2055.33, 2255.84), (2055.06, 2257.06), (2055.06, 2292.68),
            (2056.55, 2297.07), (2055.37, 2298.44), (2055.06, 2299.82),
            (2055.06, 2307.68), (2055.52, 2309.72), (2055.09, 2311.25),
            (2055.13, 2343.00), (2054.55, 2345.91), (2053.41, 2348.52),
            (2043.73, 2363.94), (2043.47, 2365.28), (2044.02, 2366.97),
            (2045.04, 2367.92), (2075.92, 2385.74), (2077.27, 2386.17),
            (2078.62, 2386.00), (2080.12, 2384.95), (2084.51, 2377.41),
            (2086.39, 2375.55), (2087.89, 2374.84), (2112.90, 2374.58),
            (2115.44, 2373.88), (2117.81, 2371.75), (2124.83, 2359.52),
            (2124.89, 2358.08), (2123.86, 2357.22), (2122.99, 2357.10),
            (2072.61, 2356.98), (2071.51, 2355.82), (2071.90, 2354.30),
            (2085.28, 2332.17), (2085.73, 2330.84), (2085.58, 2329.50),
            (2084.14, 2327.74), (2058.16, 2312.74), (2056.36, 2311.17),
            (2055.33, 2309.21), (2055.06, 2307.68), (2055.06, 2299.82),
            (2055.37, 2298.44), (2056.96, 2296.85), (2058.33, 2296.55),
            (2101.85, 2296.55), (2103.07, 2296.81), (2103.86, 2297.85),
            (2103.52, 2299.40), (2088.44, 2326.44), (2088.04, 2327.80),
            (2088.22, 2329.16), (2088.93, 2330.35), (2135.40, 2357.65),
            (2136.73, 2358.07), (2138.85, 2357.47), (2139.76, 2356.41),
            (2147.44, 2341.94), (2147.74, 2340.37), (2146.93, 2339.32),
            (2145.70, 2339.05), (2140.19, 2339.02),
        ],
    },
    ("westhollywood", "CLEB"): {
        "exact": True,
        "box": (1150, 1630, 1400, 1800),
        "path": [
            (1209.12, 1785.74), (1194.86, 1761.04), (1160.88, 1761.04),
            (1194.86, 1761.04), (1181.07, 1737.15), (1162.02, 1704.81),
            (1161.85, 1704.29), (1161.91, 1703.79), (1162.16, 1703.35),
            (1162.57, 1703.05), (1163.10, 1702.93), (1178.02, 1702.93),
            (1178.94, 1703.08), (1179.74, 1703.49), (1180.36, 1704.12),
            (1180.78, 1704.92), (1180.92, 1705.84), (1180.92, 1717.93),
            (1180.95, 1718.64), (1180.95, 1718.64), (1181.04, 1719.56),
            (1181.21, 1720.45), (1181.46, 1721.33), (1181.80, 1722.17),
            (1182.22, 1722.98), (1183.76, 1725.76), (1184.05, 1726.10),
            (1184.43, 1726.30), (1184.85, 1726.34), (1185.26, 1726.22),
            (1185.62, 1725.94), (1189.68, 1721.15), (1190.13, 1720.82),
            (1190.64, 1720.76), (1191.12, 1720.93), (1191.47, 1721.30),
            (1191.61, 1721.84), (1191.61, 1725.95), (1191.74, 1726.80),
            (1192.12, 1727.53), (1192.70, 1728.11), (1193.43, 1728.49),
            (1194.27, 1728.62), (1195.31, 1728.62), (1196.15, 1728.49),
            (1196.88, 1728.11), (1197.46, 1727.53), (1197.84, 1726.80),
            (1197.98, 1725.95), (1197.98, 1721.49), (1197.84, 1720.64),
            (1197.46, 1719.91), (1196.88, 1719.33), (1196.15, 1718.96),
            (1195.31, 1718.82), (1191.61, 1718.82), (1191.46, 1719.47),
            (1197.01, 1712.09), (1198.56, 1710.47), (1200.34, 1709.24),
            (1202.22, 1708.37), (1204.08, 1707.87), (1205.80, 1707.70),
            (1240.34, 1707.70), (1241.33, 1707.86), (1242.20, 1708.31),
            (1242.87, 1708.98), (1243.32, 1709.84), (1243.48, 1710.84),
            (1243.48, 1728.86), (1243.65, 1729.90), (1244.11, 1730.79),
            (1244.82, 1731.50), (1245.72, 1731.97), (1246.75, 1732.14),
            (1248.55, 1732.14), (1249.58, 1731.97), (1250.48, 1731.50),
            (1251.19, 1730.79), (1251.65, 1729.90), (1251.82, 1728.86),
            (1251.82, 1715.87), (1251.99, 1714.84), (1252.45, 1713.94),
            (1253.16, 1713.23), (1254.06, 1712.77), (1255.09, 1712.60),
            (1268.01, 1712.60), (1269.04, 1712.43), (1269.94, 1711.96),
            (1270.65, 1711.25), (1271.11, 1710.36), (1271.28, 1709.32),
            (1271.28, 1685.03), (1271.45, 1684.00), (1271.92, 1683.10),
            (1272.63, 1682.39), (1273.52, 1681.92), (1274.55, 1681.76),
            (1298.65, 1681.76), (1299.68, 1681.92), (1300.58, 1682.39),
            (1301.29, 1683.10), (1301.75, 1684.00), (1301.92, 1685.03),
            (1301.92, 1704.43), (1302.09, 1705.46), (1302.55, 1706.36),
            (1303.26, 1707.07), (1304.16, 1707.53), (1305.19, 1707.70),
            (1311.81, 1707.70), (1334.27, 1707.70), (1334.83, 1707.79),
            (1335.32, 1708.04), (1335.70, 1708.43), (1335.96, 1708.92),
            (1336.05, 1709.48), (1336.05, 1720.83), (1335.99, 1721.22),
            (1335.81, 1721.56), (1335.54, 1721.82), (1335.21, 1722.00),
            (1334.82, 1722.06), (1330.76, 1722.06), (1330.37, 1722.00),
            (1330.03, 1721.82), (1329.77, 1721.56), (1329.59, 1721.22),
            (1329.53, 1720.83), (1329.53, 1693.95), (1329.59, 1693.56),
            (1329.77, 1693.22), (1330.03, 1692.96), (1330.37, 1692.78),
            (1330.76, 1692.72), (1337.42, 1692.72), (1337.81, 1692.66),
            (1338.15, 1692.48), (1338.42, 1692.21), (1338.59, 1691.87),
            (1338.66, 1691.49), (1338.66, 1682.99), (1338.72, 1682.60),
            (1338.90, 1682.26), (1339.16, 1681.99), (1339.50, 1681.82),
            (1339.89, 1681.76), (1344.56, 1681.76), (1344.95, 1681.82),
            (1345.29, 1681.99), (1345.56, 1682.26), (1345.73, 1682.60),
            (1345.79, 1682.99), (1345.79, 1699.66), (1345.86, 1700.05),
            (1346.03, 1700.39), (1346.30, 1700.65), (1346.64, 1700.83),
            (1347.03, 1700.89), (1352.81, 1700.89), (1353.20, 1700.83),
            (1353.54, 1700.65), (1353.80, 1700.39), (1353.98, 1700.05),
            (1354.04, 1699.66), (1354.04, 1682.99), (1354.10, 1682.60),
            (1354.28, 1682.26), (1354.54, 1681.99), (1354.88, 1681.82),
            (1355.27, 1681.76), (1358.10, 1681.75), (1358.52, 1681.81),
            (1358.90, 1682.00), (1359.19, 1682.30), (1359.38, 1682.67),
            (1359.45, 1683.10), (1359.45, 1683.38),
        ],
    },
    ("westhollywood", "CLWB"): {
        "exact": True,
        "box": (1150, 1630, 1400, 1800),
        "path": [
            (1209.12, 1785.74), (1194.86, 1761.04), (1160.88, 1761.04),
            (1194.86, 1761.04), (1181.07, 1737.15), (1162.02, 1704.81),
            (1161.85, 1704.29), (1161.91, 1703.79), (1162.16, 1703.35),
            (1162.57, 1703.05), (1163.10, 1702.93), (1178.02, 1702.93),
            (1178.94, 1703.08), (1179.74, 1703.49), (1180.36, 1704.12),
            (1180.78, 1704.92), (1180.92, 1705.84), (1180.92, 1717.93),
            (1180.95, 1718.64), (1180.95, 1718.64), (1181.04, 1719.56),
            (1181.21, 1720.45), (1181.46, 1721.33), (1181.80, 1722.17),
            (1182.22, 1722.98), (1183.76, 1725.76), (1184.05, 1726.10),
            (1184.43, 1726.30), (1184.85, 1726.34), (1185.26, 1726.22),
            (1185.62, 1725.94), (1189.68, 1721.15), (1190.13, 1720.82),
            (1190.64, 1720.76), (1191.12, 1720.93), (1191.47, 1721.30),
            (1191.61, 1721.84), (1191.61, 1725.95), (1191.74, 1726.80),
            (1192.12, 1727.53), (1192.70, 1728.11), (1193.43, 1728.49),
            (1194.27, 1728.62), (1195.31, 1728.62), (1196.15, 1728.49),
            (1196.88, 1728.11), (1197.46, 1727.53), (1197.84, 1726.80),
            (1197.98, 1725.95), (1197.98, 1721.49), (1197.84, 1720.64),
            (1197.46, 1719.91), (1196.88, 1719.33), (1196.15, 1718.96),
            (1195.31, 1718.82), (1191.61, 1718.82), (1191.46, 1719.47),
            (1197.01, 1712.09), (1198.56, 1710.47), (1200.34, 1709.24),
            (1202.22, 1708.37), (1204.08, 1707.87), (1205.80, 1707.70),
            (1240.34, 1707.70), (1241.33, 1707.86), (1242.20, 1708.31),
            (1242.87, 1708.98), (1243.32, 1709.84), (1243.48, 1710.84),
            (1243.48, 1728.86), (1243.65, 1729.90), (1244.11, 1730.79),
            (1244.82, 1731.50), (1245.72, 1731.97), (1246.75, 1732.14),
            (1248.55, 1732.14), (1249.58, 1731.97), (1250.48, 1731.50),
            (1251.19, 1730.79), (1251.65, 1729.90), (1251.82, 1728.86),
            (1251.82, 1715.87), (1251.99, 1714.84), (1252.45, 1713.94),
            (1253.16, 1713.23), (1254.06, 1712.77), (1255.09, 1712.60),
            (1268.01, 1712.60), (1269.04, 1712.43), (1269.94, 1711.96),
            (1270.65, 1711.25), (1271.11, 1710.36), (1271.28, 1709.32),
            (1271.28, 1685.03), (1271.45, 1684.00), (1271.92, 1683.10),
            (1272.63, 1682.39), (1273.52, 1681.92), (1274.55, 1681.76),
            (1298.65, 1681.76), (1299.68, 1681.92), (1300.58, 1682.39),
            (1301.29, 1683.10), (1301.75, 1684.00), (1301.92, 1685.03),
            (1301.92, 1704.43), (1302.09, 1705.46), (1302.55, 1706.36),
            (1303.26, 1707.07), (1304.16, 1707.53), (1305.19, 1707.70),
            (1311.81, 1707.70), (1334.27, 1707.70), (1334.83, 1707.79),
            (1335.32, 1708.04), (1335.70, 1708.43), (1335.96, 1708.92),
            (1336.05, 1709.48), (1336.05, 1720.83), (1335.99, 1721.22),
            (1335.81, 1721.56), (1335.54, 1721.82), (1335.21, 1722.00),
            (1334.82, 1722.06), (1330.76, 1722.06), (1330.37, 1722.00),
            (1330.03, 1721.82), (1329.77, 1721.56), (1329.59, 1721.22),
            (1329.53, 1720.83), (1329.53, 1693.95), (1329.59, 1693.56),
            (1329.77, 1693.22), (1330.03, 1692.96), (1330.37, 1692.78),
            (1330.76, 1692.72), (1337.42, 1692.72), (1337.81, 1692.66),
            (1338.15, 1692.48), (1338.42, 1692.21), (1338.59, 1691.87),
            (1338.66, 1691.49), (1338.66, 1682.99), (1338.72, 1682.60),
            (1338.90, 1682.26), (1339.16, 1681.99), (1339.50, 1681.82),
            (1339.89, 1681.76), (1344.56, 1681.76), (1344.95, 1681.82),
            (1345.29, 1681.99), (1345.56, 1682.26), (1345.73, 1682.60),
            (1345.79, 1682.99), (1345.79, 1699.66), (1345.86, 1700.05),
            (1346.03, 1700.39), (1346.30, 1700.65), (1346.64, 1700.83),
            (1347.03, 1700.89), (1352.81, 1700.89), (1353.20, 1700.83),
            (1353.54, 1700.65), (1353.80, 1700.39), (1353.98, 1700.05),
            (1354.04, 1699.66), (1354.04, 1682.99), (1354.10, 1682.60),
            (1354.28, 1682.26), (1354.54, 1681.99), (1354.88, 1681.82),
            (1355.27, 1681.76), (1358.10, 1681.75), (1358.52, 1681.81),
            (1358.90, 1682.00), (1359.19, 1682.30), (1359.38, 1682.67),
            (1359.45, 1683.10), (1359.45, 1683.38),
        ],
    },
    ("westhollywood", "PU"): {
        "exact": True,
        "box": (1150, 1630, 1400, 1800),
        "path": [
            (1160.88, 1761.04), (1194.86, 1761.04), (1181.07, 1737.15),
            (1162.02, 1704.81), (1161.85, 1704.29), (1161.91, 1703.79),
            (1162.16, 1703.35), (1162.57, 1703.05), (1163.10, 1702.93),
            (1178.02, 1702.93), (1178.94, 1703.08), (1179.74, 1703.49),
            (1180.36, 1704.12), (1180.78, 1704.92), (1180.92, 1705.84),
            (1180.92, 1717.93), (1180.95, 1718.64), (1180.95, 1718.64),
            (1181.04, 1719.56), (1181.21, 1720.45), (1181.46, 1721.33),
            (1181.80, 1722.17), (1182.22, 1722.98), (1183.76, 1725.76),
            (1184.05, 1726.10), (1184.43, 1726.30), (1184.85, 1726.34),
            (1185.26, 1726.22), (1185.62, 1725.94), (1189.68, 1721.15),
            (1190.13, 1720.82), (1190.64, 1720.76), (1191.12, 1720.93),
            (1191.47, 1721.30), (1191.61, 1721.84), (1191.61, 1725.95),
            (1191.74, 1726.80), (1192.12, 1727.53), (1192.70, 1728.11),
            (1193.43, 1728.49), (1194.27, 1728.62), (1195.31, 1728.62),
            (1196.15, 1728.49), (1196.88, 1728.11), (1197.46, 1727.53),
            (1197.84, 1726.80), (1197.98, 1725.95), (1197.98, 1721.49),
            (1197.84, 1720.64), (1197.46, 1719.91), (1196.88, 1719.33),
            (1196.15, 1718.96), (1195.31, 1718.82), (1191.61, 1718.82),
            (1191.46, 1719.47), (1197.01, 1712.09), (1198.56, 1710.47),
            (1200.34, 1709.24), (1202.22, 1708.37), (1204.08, 1707.87),
            (1205.80, 1707.70), (1240.34, 1707.70), (1255.06, 1707.70),
            (1355.93, 1707.70), (1359.45, 1707.70), (1359.45, 1717.57),
            (1359.57, 1718.28), (1359.88, 1718.90), (1360.37, 1719.38),
            (1360.99, 1719.70), (1361.69, 1719.82), (1365.86, 1719.82),
            (1366.66, 1719.69), (1367.36, 1719.33), (1367.91, 1718.78),
            (1368.27, 1718.08), (1368.40, 1717.27), (1368.40, 1711.13),
        ],
    },
    ("westhollywood", "HHL"): [{
        "shape_ids": ("EBHL",),
        "exact": True,
        "box": (1150, 1630, 1400, 1800),
        "path": [
            (1160.88, 1761.04), (1194.86, 1761.04), (1181.07, 1737.15),
            (1162.02, 1704.81), (1161.85, 1704.29), (1161.91, 1703.79),
            (1162.16, 1703.35), (1162.57, 1703.05), (1163.10, 1702.93),
            (1178.02, 1702.93), (1178.94, 1703.08), (1179.74, 1703.49),
            (1180.36, 1704.12), (1180.78, 1704.92), (1180.92, 1705.84),
            (1180.92, 1717.93), (1180.95, 1718.64), (1180.95, 1718.64),
            (1181.04, 1719.56), (1181.21, 1720.45), (1181.46, 1721.33),
            (1181.80, 1722.17), (1182.22, 1722.98), (1183.76, 1725.76),
            (1184.05, 1726.10), (1184.43, 1726.30), (1184.85, 1726.34),
            (1185.26, 1726.22), (1185.62, 1725.94), (1189.68, 1721.15),
            (1190.13, 1720.82), (1190.64, 1720.76), (1191.12, 1720.93),
            (1191.47, 1721.30), (1191.61, 1721.84), (1191.61, 1725.95),
            (1191.74, 1726.80), (1192.12, 1727.53), (1192.70, 1728.11),
            (1193.43, 1728.49), (1194.27, 1728.62), (1195.31, 1728.62),
            (1196.15, 1728.49), (1196.88, 1728.11), (1197.46, 1727.53),
            (1197.84, 1726.80), (1197.98, 1725.95), (1197.98, 1721.49),
            (1197.84, 1720.64), (1197.46, 1719.91), (1196.88, 1719.33),
            (1196.15, 1718.96), (1195.31, 1718.82), (1191.61, 1718.82),
            (1191.46, 1719.47), (1197.01, 1712.09), (1198.56, 1710.47),
            (1200.34, 1709.24), (1202.22, 1708.37), (1204.08, 1707.87),
            (1205.80, 1707.70), (1240.34, 1707.70), (1255.06, 1707.70),
            (1355.93, 1707.70), (1359.45, 1707.70), (1359.45, 1637.41),
            (1359.61, 1636.43), (1360.05, 1635.57), (1360.73, 1634.90),
            (1361.58, 1634.46), (1362.57, 1634.30), (1374.07, 1634.30),
        ],
    }, {
        "shape_ids": ("WBHL",),
        "exact": True,
        "box": (1150, 1630, 1400, 1800),
        "path": [
            (1374.07, 1634.30), (1374.07, 1679.39), (1373.99, 1679.87),
            (1373.77, 1680.30), (1373.44, 1680.63), (1373.01, 1680.85),
            (1372.52, 1680.93), (1361.60, 1680.93), (1360.92, 1681.04),
            (1360.33, 1681.35), (1359.87, 1681.81), (1359.56, 1682.40),
            (1359.45, 1683.08), (1359.45, 1717.57), (1359.57, 1718.28),
            (1359.88, 1718.90), (1360.37, 1719.38), (1360.99, 1719.70),
            (1361.69, 1719.82), (1365.86, 1719.82), (1366.66, 1719.69),
            (1367.36, 1719.33), (1367.91, 1718.78), (1368.27, 1718.08),
            (1368.40, 1717.27), (1368.40, 1711.13), (1368.40, 1709.84),
            (1368.29, 1709.17), (1367.98, 1708.58), (1367.52, 1708.11),
            (1366.93, 1707.81), (1366.25, 1707.70), (1355.93, 1707.70),
            (1255.06, 1707.70), (1240.34, 1707.70), (1205.80, 1707.70),
            (1204.08, 1707.87), (1202.22, 1708.37), (1200.34, 1709.24),
            (1198.56, 1710.47), (1197.01, 1712.09), (1191.46, 1719.47),
            (1191.61, 1718.82), (1195.31, 1718.82), (1196.15, 1718.96),
            (1196.88, 1719.33), (1197.46, 1719.91), (1197.84, 1720.64),
            (1197.98, 1721.49), (1197.98, 1725.95), (1197.84, 1726.80),
            (1197.46, 1727.53), (1196.88, 1728.11), (1196.15, 1728.49),
            (1195.31, 1728.62), (1194.27, 1728.62), (1193.43, 1728.49),
            (1192.70, 1728.11), (1192.12, 1727.53), (1191.74, 1726.80),
            (1191.61, 1725.95), (1191.61, 1721.84), (1191.47, 1721.30),
            (1191.12, 1720.93), (1190.64, 1720.76), (1190.13, 1720.82),
            (1189.68, 1721.15), (1185.62, 1725.94), (1185.26, 1726.22),
            (1184.85, 1726.34), (1184.43, 1726.30), (1184.05, 1726.10),
            (1183.76, 1725.76), (1182.22, 1722.98), (1181.80, 1722.17),
            (1181.46, 1721.33), (1181.21, 1720.45), (1181.04, 1719.56),
            (1180.95, 1718.64), (1180.95, 1718.64), (1180.92, 1717.93),
            (1180.92, 1705.84), (1180.78, 1704.92), (1180.36, 1704.12),
            (1179.74, 1703.49), (1178.94, 1703.08), (1178.02, 1702.93),
            (1163.10, 1702.93), (1162.57, 1703.05), (1162.16, 1703.35),
            (1161.91, 1703.79), (1161.85, 1704.29), (1162.02, 1704.81),
            (1181.07, 1737.15), (1194.86, 1761.04), (1160.88, 1761.04),
        ],
    }],
    ("gtfs_bus", "161"): {
        "exact": True,
        "box": (110, 1380, 270, 1480),
        "path": [
            (321.80, 1460.00), (321.80, 1488.89), (321.69, 1490.06),
            (321.39, 1491.18), (320.89, 1492.22), (320.21, 1493.16),
            (319.36, 1493.97), (273.47, 1530.69), (273.06, 1531.08),
            (272.73, 1531.53), (272.49, 1532.04), (272.34, 1532.58),
            (272.29, 1533.14), (272.29, 1551.53), (272.18, 1552.54),
            (271.87, 1553.50), (271.37, 1554.36), (270.70, 1555.10),
            (269.88, 1555.70), (236.09, 1575.21), (234.24, 1575.80),
            (232.42, 1575.59), (230.85, 1574.68), (229.75, 1573.21),
            (229.34, 1571.31), (229.34, 1522.65), (229.24, 1522.02),
            (228.95, 1521.46), (228.51, 1521.03), (227.96, 1520.74),
            (227.32, 1520.64), (168.30, 1520.64),
        ],
    },
    ("gtfs_bus", "165"): {
        "exact": True,
        "box": (1410, 1200, 1515, 1300),
        "path": [
            (1446.3, 1285.8), (1476.3, 1285.8), (1478.0, 1286.0), (1479.7, 1286.6),
            (1481.4, 1287.4), (1482.8, 1288.5), (1484.0, 1289.8), (1485.0, 1291.4),
            (1514.5, 1342.7), (1516.2, 1345.5), (1517.5, 1348.2), (1518.3, 1351.2),
            (1518.0, 1352.7), (1517.3, 1354.1), (1515.6, 1355.7), (1513.0, 1357.2),
            (1502.6, 1363.2), (1500.7, 1364.3), (1498.8, 1364.9), (1497.2, 1364.5),
            (1496.2, 1363.0), (1496.0, 1361.6), (1496.0, 1350.2),
        ],
    },
    ("ladot", "4577"): {
        "box": (1495, 1520, 1548, 1600),
        "path": [
            (1548.84, 1563.64), (1548.27, 1563.60), (1547.72, 1563.48),
            (1547.21, 1563.28), (1546.74, 1563.02), (1546.31, 1562.69),
            (1545.93, 1562.31), (1545.60, 1561.88), (1545.34, 1561.41),
            (1545.14, 1560.90), (1545.02, 1560.35), (1544.98, 1559.78),
            (1544.98, 1556.45), (1544.98, 1553.45), (1544.98, 1550.45),
            (1544.98, 1547.45), (1544.98, 1544.45), (1544.98, 1541.45),
            (1544.98, 1538.45), (1544.98, 1535.74), (1544.93, 1535.04),
            (1544.78, 1534.37), (1544.54, 1533.74), (1544.22, 1533.16),
            (1543.82, 1532.63), (1543.35, 1532.17), (1542.82, 1531.77),
            (1542.24, 1531.44), (1541.61, 1531.20), (1540.95, 1531.06),
            (1540.25, 1531.00), (1537.25, 1531.00), (1534.25, 1531.00),
            (1531.25, 1531.00), (1528.25, 1531.00), (1525.25, 1531.00),
            (1522.25, 1531.00), (1519.25, 1531.00), (1516.25, 1531.00),
            (1513.25, 1531.00), (1512.14, 1531.00),
        ],
    },
    ("ladot", "576"): {
        "box": (1365, 1940, 1510, 2120),
        "path": [
            (1389.1, 1944.5), (1393.9, 1944.5), (1395.6, 1947.3),
            (1373.1, 1986.4), (1372.2, 1988.0), (1373.0, 1989.2),
            (1374.8, 1989.2), (1478.2, 1989.2), (1480.0, 1989.2),
            (1481.5, 1990.7), (1481.5, 1992.5), (1481.5, 2028.1),
            (1481.5, 2029.9), (1480.0, 2031.4), (1478.2, 2031.4),
            (1387.1, 2031.4), (1385.3, 2031.4), (1383.9, 2032.8),
            (1383.9, 2034.6), (1383.9, 2056.1), (1383.9, 2057.9),
            (1385.3, 2059.4), (1387.1, 2059.4), (1416.8, 2059.4),
            (1418.0, 2059.4), (1419.0, 2060.4), (1419.0, 2082.8),
        ],
    },
    ("ladot", "573"): [{          # DASH Crenshaw, clockwise
        "exact": True,
        "box": (1340.95, 2095, 1361.9, 2110),
        "path": [
            (1356.90, 2116.72), (1350.08, 2112.78), (1349.79, 2112.63),
            (1349.49, 2112.54), (1349.18, 2112.49), (1348.88, 2112.49),
            (1348.57, 2112.52), (1348.28, 2112.60), (1348.00, 2112.72),
            (1347.73, 2112.88), (1347.49, 2113.07), (1347.28, 2113.30),
            (1347.10, 2113.57), (1336.04, 2132.62), (1335.86, 2132.89),
            (1335.64, 2133.16), (1335.38, 2133.41), (1335.10, 2133.64),
            (1334.79, 2133.85), (1334.47, 2134.04), (1334.13, 2134.20),
            (1333.79, 2134.33), (1333.44, 2134.42), (1333.10, 2134.48),
            (1332.77, 2134.50),
        ],
    }, {
        "pass": 0,
        "exact": True,
        "box": (1315, 2060, 1340.9, 2110),
        "path": [
            (1331.70, 2134.50), (1323.78, 2134.50), (1323.46, 2134.48),
            (1323.15, 2134.41), (1322.86, 2134.30), (1322.59, 2134.15),
            (1322.35, 2133.97), (1322.13, 2133.75), (1321.95, 2133.51),
            (1321.80, 2133.24), (1321.69, 2132.95), (1321.62, 2132.64),
            (1321.60, 2132.32), (1321.60, 2120.51), (1321.57, 2120.19),
            (1321.50, 2119.88), (1321.39, 2119.60), (1321.24, 2119.33),
            (1321.06, 2119.08), (1320.85, 2118.87), (1320.60, 2118.68),
            (1320.33, 2118.54), (1320.04, 2118.42), (1319.74, 2118.36),
            (1319.42, 2118.33), (1314.92, 2118.33), (1314.59, 2118.31),
            (1314.29, 2118.24), (1314.00, 2118.13), (1313.73, 2117.98),
            (1313.49, 2117.80), (1313.27, 2117.58), (1313.09, 2117.34),
            (1312.94, 2117.07), (1312.83, 2116.78), (1312.76, 2116.47),
            (1312.73, 2116.15), (1312.73, 2105.34), (1312.71, 2105.02),
            (1312.64, 2104.71), (1312.53, 2104.42), (1312.38, 2104.16),
            (1312.20, 2103.91), (1311.98, 2103.70), (1311.74, 2103.51),
            (1311.47, 2103.36), (1311.18, 2103.25), (1310.88, 2103.18),
            (1310.56, 2103.16), (1301.94, 2103.13), (1301.48, 2103.02),
            (1301.04, 2102.86), (1300.64, 2102.63), (1300.28, 2102.36),
            (1299.95, 2102.04), (1299.68, 2101.67), (1299.45, 2101.27),
            (1299.29, 2100.83), (1299.18, 2100.37), (1299.15, 2099.89),
            (1299.15, 2088.50),
        ],
    }, {
        "pass": -1,
        "box": (1315, 2060, 1340.9, 2110),
        "path": [
            (1299.15, 2085.20), (1299.15, 2099.89), (1299.18, 2100.37),
            (1299.29, 2100.83), (1299.45, 2101.27), (1299.68, 2101.67),
            (1299.95, 2102.04), (1300.28, 2102.36), (1300.64, 2102.63),
            (1301.04, 2102.86), (1301.48, 2103.02), (1301.94, 2103.13),
            (1333.50, 2103.13),
        ],
    }, {
        "pass": -1,
        "box": (1386, 2065, 1406, 2112),
        "path": [
            (1375.50, 2103.13), (1415.66, 2103.14), (1416.14, 2103.18),
            (1416.60, 2103.29), (1417.04, 2103.46), (1417.44, 2103.68),
            (1417.80, 2103.96), (1418.13, 2104.28), (1418.40, 2104.65),
            (1418.63, 2105.05), (1418.79, 2105.49), (1418.90, 2105.95),
            (1418.93, 2106.43), (1418.93, 2130.92), (1418.90, 2131.40),
            (1418.79, 2131.86), (1418.63, 2132.29), (1418.40, 2132.70),
            (1418.13, 2133.06), (1417.80, 2133.39), (1417.44, 2133.67),
            (1417.04, 2133.89), (1416.60, 2134.06), (1416.14, 2134.17),
            (1415.66, 2134.21),
        ],
    }],
    ("ladot", "589"): [{          # DASH Crenshaw, counter-clockwise
        "pass": 0,
        "box": (1341, 2065, 1406, 2112),
        "path": [
            (1415.66, 2134.21), (1416.14, 2134.17), (1416.60, 2134.06),
            (1417.04, 2133.89), (1417.44, 2133.67), (1417.80, 2133.39),
            (1418.13, 2133.06), (1418.40, 2132.70), (1418.63, 2132.29),
            (1418.79, 2131.86), (1418.90, 2131.40), (1418.93, 2130.92),
            (1418.93, 2106.43), (1418.90, 2105.95), (1418.79, 2105.49),
            (1418.63, 2105.05), (1418.40, 2104.65), (1418.13, 2104.28),
            (1417.80, 2103.96), (1417.44, 2103.68), (1417.04, 2103.46),
            (1416.60, 2103.29), (1416.14, 2103.18), (1415.66, 2103.14),
            (1332.00, 2103.14),
        ],
    }, {
        "pass": 0,
        "box": (1315, 2060, 1340.9, 2110),
        "path": [
            (1330.50, 2103.14), (1301.94, 2103.13), (1301.48, 2103.02),
            (1301.04, 2102.86), (1300.64, 2102.63), (1300.28, 2102.36),
            (1299.95, 2102.04), (1299.68, 2101.67), (1299.45, 2101.27),
            (1299.29, 2100.83), (1299.18, 2100.37), (1299.15, 2099.89),
            (1299.15, 2089.80),
        ],
    }, {
        "pass": -1,
        "exact": True,
        "box": (1315, 2060, 1340.9, 2110),
        "path": [
            (1299.15, 2085.20), (1299.15, 2099.89), (1299.18, 2100.37),
            (1299.29, 2100.83), (1299.45, 2101.27), (1299.68, 2101.67),
            (1299.95, 2102.04), (1300.28, 2102.36), (1300.64, 2102.63),
            (1301.04, 2102.86), (1301.48, 2103.02), (1301.94, 2103.13),
            (1310.56, 2103.16), (1310.88, 2103.18), (1311.18, 2103.25),
            (1311.47, 2103.36), (1311.74, 2103.51), (1311.98, 2103.70),
            (1312.20, 2103.91), (1312.38, 2104.16), (1312.53, 2104.42),
            (1312.64, 2104.71), (1312.71, 2105.02), (1312.73, 2105.34),
            (1312.73, 2116.15), (1312.76, 2116.47), (1312.83, 2116.78),
            (1312.94, 2117.07), (1313.09, 2117.34), (1313.27, 2117.58),
            (1313.49, 2117.80), (1313.73, 2117.98), (1314.00, 2118.13),
            (1314.29, 2118.24), (1314.59, 2118.31), (1314.92, 2118.33),
            (1319.42, 2118.33), (1319.74, 2118.36), (1320.04, 2118.42),
            (1320.33, 2118.54), (1320.60, 2118.68), (1320.85, 2118.87),
            (1321.06, 2119.08), (1321.24, 2119.33), (1321.39, 2119.60),
            (1321.50, 2119.88), (1321.57, 2120.19), (1321.60, 2120.51),
            (1321.60, 2132.32), (1321.62, 2132.64), (1321.69, 2132.95),
            (1321.80, 2133.24), (1321.95, 2133.51), (1322.13, 2133.75),
            (1322.35, 2133.97), (1322.59, 2134.15), (1322.86, 2134.30),
            (1323.15, 2134.41), (1323.46, 2134.48), (1323.78, 2134.50),
            (1331.90, 2134.50),
        ],
    }, {
        "exact": True,
        "box": (1340.95, 2095, 1361.9, 2110),
        "path": [
            (1332.77, 2134.50), (1333.10, 2134.48), (1333.44, 2134.42),
            (1333.79, 2134.33), (1334.13, 2134.20), (1334.47, 2134.04),
            (1334.79, 2133.85), (1335.10, 2133.64), (1335.38, 2133.41),
            (1335.64, 2133.16), (1335.86, 2132.89), (1336.04, 2132.62),
            (1347.10, 2113.57), (1347.28, 2113.30), (1347.49, 2113.07),
            (1347.73, 2112.88), (1348.00, 2112.72), (1348.28, 2112.60),
            (1348.57, 2112.52), (1348.88, 2112.49), (1349.18, 2112.49),
            (1349.49, 2112.54), (1349.79, 2112.63), (1350.08, 2112.78),
            (1353.50, 2114.76),
        ],
    }, {
        "pass": -1,
        "box": (1362, 2090, 1406, 2135),
        "path": [
            (1354.90, 2115.57), (1385.51, 2133.26), (1385.81, 2133.42),
            (1386.15, 2133.57), (1386.51, 2133.71), (1386.89, 2133.85),
            (1387.28, 2133.97), (1387.69, 2134.07), (1388.09, 2134.16),
            (1388.49, 2134.24), (1388.87, 2134.29), (1389.24, 2134.32),
            (1389.58, 2134.33), (1415.66, 2134.21),
        ],
    }],
    ("ladot", "1757"): [{          # DASH Southeast, clockwise
        "box": (1540, 2085, 1612, 2170),
        "pass": 0,
        "exact": True,
        "path": [
            (1601.3, 2102.5), (1587.3, 2102.5), (1585.6, 2103.0), (1584.6, 2104.0),
            (1584.1, 2105.3), (1584.1, 2114.1), (1583.5, 2115.8), (1582.6, 2116.8),
            (1581.7, 2117.2), (1576.5, 2117.4), (1576.5, 2152.1), (1577.1, 2153.9),
            (1578.4, 2155.1), (1579.8, 2155.4), (1600.0, 2155.4),
        ],
    }, {
        "box": (1612, 2085, 1790, 2170),
        "exact": True,
        "path": [
            (1601.2, 2155.4), (1670.3, 2155.3), (1672.0, 2154.6), (1673.0, 2153.1),
            (1673.1, 2145.4), (1673.4, 2144.1), (1674.6, 2142.7), (1676.4, 2142.2),
            (1685.3, 2142.2), (1686.3, 2142.3), (1687.5, 2143.0), (1688.1, 2143.7),
            (1688.6, 2144.9), (1688.7, 2153.1), (1689.4, 2154.3), (1690.9, 2155.2),
            (1715.9, 2155.3), (1717.5, 2154.6), (1718.5, 2153.1), (1718.7, 2140.9),
            (1719.2, 2139.7), (1720.2, 2138.7), (1721.9, 2138.2), (1740.2, 2138.2),
            (1741.7, 2138.0), (1743.6, 2136.9), (1744.8, 2135.8), (1749.5, 2127.1),
            (1750.0, 2126.3), (1751.3, 2125.2), (1752.8, 2124.5), (1753.8, 2124.3),
            (1763.2, 2124.3), (1764.5, 2124.8), (1765.2, 2125.4), (1765.7, 2126.1),
            (1766.0, 2127.5), (1766.0, 2184.0),
        ],
    }, {
        "box": (1612, 2170, 1790, 2240),
        "exact": True,
        "path": [
            (1766.0, 2185.2), (1766.0, 2204.3), (1765.3, 2205.9), (1764.7, 2206.5),
            (1763.6, 2207.0), (1712.0, 2207.1), (1711.5, 2206.9), (1711.1, 2206.4),
            (1711.1, 2203.1), (1710.6, 2202.3), (1710.0, 2202.2), (1704.5, 2202.2),
            (1704.0, 2202.4), (1703.6, 2203.1), (1703.6, 2211.3), (1703.1, 2212.2),
            (1702.5, 2212.4), (1689.7, 2212.4), (1688.9, 2212.2), (1688.6, 2211.5),
            (1688.5, 2203.1), (1688.3, 2202.5), (1687.8, 2202.2), (1648.7, 2202.2),
            (1647.0, 2203.0), (1646.1, 2204.5), (1645.9, 2217.7), (1645.4, 2219.0),
            (1644.0, 2220.2), (1642.7, 2220.5), (1600.0, 2220.5),
        ],
    }, {
        "box": (1540, 2170, 1612, 2240),
        "exact": True,
        "path": [
            (1598.8, 2220.5), (1548.1, 2220.5), (1546.8, 2220.2), (1546.0, 2219.7),
            (1545.4, 2219.0), (1544.9, 2217.7), (1544.8, 2177.7),
        ],
    }, {
        "box": (1540, 2085, 1612, 2170),
        "pass": -1,
        "exact": True,
        "path": [
            (1544.8, 2176.5), (1544.8, 2120.6), (1545.1, 2119.2), (1545.6, 2118.5),
            (1546.7, 2117.7), (1548.0, 2117.3), (1581.7, 2117.2), (1583.3, 2116.2),
            (1583.9, 2115.0), (1584.1, 2105.3), (1584.4, 2104.4), (1585.2, 2103.3),
            (1586.4, 2102.6), (1587.3, 2102.5), (1601.3, 2102.5),
        ],
    }],
    ("ladot", "1758"): [{          # DASH Southeast, counterclockwise
        "box": (1540, 2085, 1612, 2170),
        "pass": 0,
        "exact": True,
        "path": [
            (1601.3, 2102.5), (1587.3, 2102.5), (1586.4, 2102.6), (1585.2, 2103.3),
            (1584.4, 2104.4), (1584.1, 2105.3), (1583.9, 2115.0), (1583.3, 2116.2),
            (1581.7, 2117.2), (1548.0, 2117.3), (1546.7, 2117.7), (1545.6, 2118.5),
            (1545.1, 2119.2), (1544.8, 2120.6), (1544.8, 2177.7),
        ],
    }, {
        "box": (1540, 2170, 1612, 2240),
        "exact": True,
        "path": [
            (1544.8, 2178.9), (1544.9, 2217.7), (1545.4, 2219.0), (1546.0, 2219.7),
            (1546.8, 2220.2), (1548.1, 2220.5), (1600.0, 2220.5),
        ],
    }, {
        "box": (1612, 2170, 1790, 2240),
        "exact": True,
        "path": [
            (1601.2, 2220.5), (1642.7, 2220.5), (1644.0, 2220.2), (1645.4, 2219.0),
            (1645.9, 2217.7), (1646.1, 2204.5), (1647.0, 2203.0), (1648.7, 2202.2),
            (1687.8, 2202.2), (1688.3, 2202.5), (1688.5, 2203.1), (1688.6, 2211.5),
            (1688.9, 2212.2), (1689.7, 2212.4), (1702.5, 2212.4), (1703.1, 2212.2),
            (1703.6, 2211.3), (1703.6, 2203.1), (1704.0, 2202.4), (1704.5, 2202.2),
            (1710.0, 2202.2), (1710.6, 2202.3), (1711.1, 2203.1), (1711.1, 2206.4),
            (1711.5, 2206.9), (1712.0, 2207.1), (1748.3, 2207.1), (1748.3, 2184.5),
        ],
    }, {
        "box": (1612, 2085, 1790, 2170),
        "exact": True,
        "path": [
            (1748.3, 2183.3), (1748.3, 2130.2), (1744.4, 2136.2), (1743.2, 2137.2),
            (1741.7, 2138.0), (1740.2, 2138.2), (1721.9, 2138.2), (1721.0, 2138.3),
            (1719.8, 2139.0), (1719.2, 2139.7), (1718.7, 2140.9), (1718.5, 2153.1),
            (1717.5, 2154.6), (1715.9, 2155.3), (1690.9, 2155.2), (1689.4, 2154.3),
            (1688.7, 2153.1), (1688.6, 2144.9), (1688.1, 2143.7), (1687.5, 2143.0),
            (1686.3, 2142.3), (1685.3, 2142.2), (1676.4, 2142.2), (1674.6, 2142.7),
            (1673.4, 2144.1), (1673.1, 2145.4), (1673.0, 2153.1), (1672.0, 2154.6),
            (1670.3, 2155.3), (1600.0, 2155.4),
        ],
    }, {
        "box": (1540, 2085, 1612, 2170),
        "pass": -1,
        "exact": True,
        "path": [
            (1598.8, 2155.4), (1579.8, 2155.4), (1578.4, 2155.1), (1577.1, 2153.9),
            (1576.5, 2152.1), (1576.5, 2117.4), (1581.7, 2117.2), (1582.6, 2116.8),
            (1583.5, 2115.8), (1584.1, 2114.1), (1584.1, 2105.3), (1584.6, 2104.0),
            (1585.6, 2103.0), (1587.3, 2102.5), (1601.3, 2102.5),
        ],
    }],
    ("culvercity", "7"): {
        "box": (950, 2225, 1045, 2330),
        "path": [
            (926.09, 2322.90), (957.54, 2304.75), (957.79, 2304.55),
            (957.95, 2304.30), (958.04, 2304.02), (958.04, 2303.73),
            (957.95, 2303.44), (957.79, 2303.19), (957.54, 2302.99),
            (937.26, 2291.28), (937.01, 2291.09), (936.85, 2290.84),
            (936.76, 2290.55), (936.76, 2290.26), (936.85, 2289.98),
            (937.01, 2289.73), (937.26, 2289.53), (942.68, 2286.40),
            (942.93, 2286.20), (943.09, 2285.95), (943.17, 2285.67),
            (943.17, 2285.38), (943.09, 2285.10), (942.93, 2284.85),
            (942.68, 2284.65), (901.93, 2261.13), (901.22, 2260.60),
            (900.66, 2259.94), (900.27, 2259.19), (900.05, 2258.37),
            (900.01, 2257.53), (900.17, 2256.68), (900.52, 2255.86),
            (911.13, 2237.48), (911.70, 2236.57), (912.34, 2235.71),
            (913.04, 2234.90), (913.79, 2234.14), (914.60, 2233.44),
            (915.46, 2232.80), (916.36, 2232.22), (927.65, 2225.63),
            (928.41, 2225.26), (929.20, 2225.01), (930.02, 2224.88),
            (930.85, 2224.88), (931.67, 2225.00), (932.46, 2225.25),
            (933.23, 2225.61), (951.56, 2236.20), (952.19, 2236.50),
            (952.85, 2236.70), (953.53, 2236.80), (954.21, 2236.81),
            (954.89, 2236.71), (955.55, 2236.51), (956.18, 2236.20),
            (976.44, 2224.59), (977.71, 2224.05), (979.02, 2223.81),
            (980.34, 2223.87), (981.60, 2224.21), (982.77, 2224.82),
            (983.79, 2225.69), (984.61, 2226.80), (993.04, 2241.40),
            (993.80, 2242.34), (994.75, 2242.97), (995.82, 2243.28),
            (996.93, 2243.28), (998.00, 2242.97), (998.95, 2242.34),
            (999.71, 2241.40), (1012.89, 2218.56), (1025.61, 2198.32),
            (1039.76, 2179.17), (1052.50, 2164.40),
        ],
    },
    ("culvercity", "3"): [{
        "box": (1000, 1800, 1200, 1980),
        "path": [
            (1079.1, 1896.4), (1072.7, 1885.3), (1072.5, 1885.0),
            (1072.2, 1884.9), (1071.8, 1885.0), (1071.5, 1885.2),
            (1070.2, 1886.9), (1069.9, 1887.3), (1069.8, 1887.7),
            (1069.9, 1888.2), (1070.0, 1888.7), (1076.2, 1899.1),
            (1092.7, 1927.1), (1093.4, 1929.1), (1093.3, 1931.2),
            (1092.4, 1933.1), (1090.8, 1934.5), (1082.9, 1939.0),
            (1081.3, 1940.4), (1080.4, 1942.3), (1080.3, 1944.4),
            (1081.0, 1946.4), (1085.6, 1954.5), (1086.3, 1956.5),
            (1086.1, 1958.6), (1085.2, 1960.5), (1083.6, 1961.9),
        ],
    }, {
        "shape_ids": ("shp-3-12", "shp-3-26", "shp-3-27", "shp-3-54", "shp-3-62",
                      "shp-3-76"),
        "box": (1140, 2110, 1250, 2275),
        "path": [
            (1161.9, 2144.0), (1173.4, 2163.4), (1174.4, 2165.4), (1175.1, 2167.3),
            (1175.7, 2169.3), (1176.1, 2171.3), (1176.4, 2174.0), (1176.4, 2185.4),
            (1176.2, 2187.1), (1175.6, 2188.8), (1174.8, 2190.4), (1173.6, 2191.9),
            (1172.4, 2193.1), (1171.7, 2193.6), (1141.3, 2211.1), (1140.0, 2212.8),
            (1141.0, 2214.0), (1144.0, 2214.2), (1199.5, 2214.2), (1200.2, 2214.5),
            (1200.7, 2215.0), (1200.8, 2215.6), (1200.8, 2221.2), (1200.7, 2221.7),
            (1200.2, 2222.3), (1199.5, 2222.5), (1186.4, 2222.5), (1185.7, 2222.6),
            (1185.1, 2222.9), (1184.5, 2223.4), (1184.3, 2223.8), (1174.6, 2240.4),
        ],
    }, {
        "shape_ids": ("shp-3-11", "shp-3-15", "shp-3-56", "shp-3-67"),
        "box": (1140, 2170, 1250, 2275),
        "path": [
            (1176.4, 2176.0), (1176.4, 2185.4), (1176.2, 2187.1), (1175.6, 2188.8),
            (1174.8, 2190.4), (1173.6, 2191.9), (1172.4, 2193.1), (1171.7, 2193.6),
            (1141.3, 2211.1), (1140.0, 2212.8), (1141.0, 2214.0), (1144.0, 2214.2),
            (1199.5, 2214.2), (1200.2, 2214.5), (1200.7, 2215.0), (1200.8, 2215.6),
            (1200.8, 2221.2), (1200.7, 2221.7), (1200.2, 2222.3), (1199.5, 2222.5),
            (1186.4, 2222.5), (1185.7, 2222.6), (1185.1, 2222.9), (1184.5, 2223.4),
            (1184.3, 2223.8), (1174.6, 2240.4),
        ],
    }, {
        "shape_ids": ("shp-3-11",),
        "forward": True,
        "box": (1123.7, 2062.7, 1138.7, 2104.0),
        "path": [
            (1141.9, 2110.2), (1137.4, 2102.6), (1137.1, 2101.1),
            (1137.4, 2099.6), (1138.2, 2098.1), (1139.5, 2096.8),
            (1149.5, 2090.9), (1151.0, 2088.7), (1151.4, 2086.2),
            (1150.7, 2084.0), (1136.3, 2058.2),
        ],
    }, {
        "shape_ids": ("shp-3-12",),
        "forward": True,
        "box": (1123.5, 2057.5, 1136.5, 2090.1),
        "path": [
            (1141.9, 2110.2), (1137.4, 2102.6), (1137.1, 2101.1),
            (1137.4, 2099.6), (1138.2, 2098.1), (1139.5, 2096.8),
            (1149.5, 2090.9), (1151.0, 2088.7), (1151.4, 2086.2),
            (1150.7, 2084.0), (1136.3, 2058.2),
        ],
    }, {
        "shape_ids": ("shp-3-15",),
        "forward": True,
        "box": (1123.4, 2057.4, 1136.9, 2101.5),
        "path": [
            (1141.9, 2110.2), (1137.4, 2102.6), (1137.1, 2101.1),
            (1137.4, 2099.6), (1138.2, 2098.1), (1139.5, 2096.8),
            (1149.5, 2090.9), (1151.0, 2088.7), (1151.4, 2086.2),
            (1150.7, 2084.0), (1136.3, 2058.2),
        ],
    }, {
        "shape_ids": ("shp-3-26", "shp-3-27"),
        "forward": True,
        "box": (1123.7, 2062.3, 1136.5, 2094.6),
        "path": [
            (1141.9, 2110.2), (1137.4, 2102.6), (1137.1, 2101.1),
            (1137.4, 2099.6), (1138.2, 2098.1), (1139.5, 2096.8),
            (1149.5, 2090.9), (1151.0, 2088.7), (1151.4, 2086.2),
            (1150.7, 2084.0), (1136.3, 2058.2),
        ],
    }, {
        "shape_ids": ("shp-3-54", "shp-3-62"),
        "forward": True,
        "box": (1121.9, 2056.3, 1135.6, 2090.9),
        "path": [
            (1136.3, 2058.2), (1150.7, 2084.0), (1151.4, 2086.2),
            (1151.0, 2088.7), (1149.5, 2090.9), (1139.5, 2096.8),
            (1138.2, 2098.1), (1137.4, 2099.6), (1137.1, 2101.1),
            (1137.4, 2102.6), (1141.9, 2110.2),
        ],
    }, {
        "shape_ids": ("shp-3-56",),
        "forward": True,
        "box": (1123.1, 2058.7, 1135.6, 2098.7),
        "path": [
            (1136.3, 2058.2), (1150.7, 2084.0), (1151.4, 2086.2),
            (1151.0, 2088.7), (1149.5, 2090.9), (1139.5, 2096.8),
            (1138.2, 2098.1), (1137.4, 2099.6), (1137.1, 2101.1),
            (1137.4, 2102.6), (1141.9, 2110.2),
        ],
    }, {
        "shape_ids": ("shp-3-67",),
        "forward": True,
        "box": (1123.1, 2060.9, 1135.9, 2100.8),
        "path": [
            (1136.3, 2058.2), (1150.7, 2084.0), (1151.4, 2086.2),
            (1151.0, 2088.7), (1149.5, 2090.9), (1139.5, 2096.8),
            (1138.2, 2098.1), (1137.4, 2099.6), (1137.1, 2101.1),
            (1137.4, 2102.6), (1141.9, 2110.2),
        ],
    }, {
        "shape_ids": ("shp-3-76",),
        "forward": True,
        "box": (1123.1, 2060.9, 1135.6, 2096.3),
        "path": [
            (1136.3, 2058.2), (1150.7, 2084.0), (1151.4, 2086.2),
            (1151.0, 2088.7), (1149.5, 2090.9), (1139.5, 2096.8),
            (1138.2, 2098.1), (1137.4, 2099.6), (1137.1, 2101.1),
            (1137.4, 2102.6), (1141.9, 2110.2),
        ],
    }],
    ("culvercity", "4"): [{
        "box": (1170, 1985, 1275, 2175),
        "path": [
            (1164.5, 2147.3), (1202.7, 2125.2), (1239.4, 2103.5), (1240.2, 2103.1),
            (1240.8, 2102.5), (1241.4, 2102.0), (1241.9, 2101.3), (1242.4, 2100.7),
            (1242.8, 2100.0), (1243.2, 2099.2), (1243.4, 2098.4), (1243.6, 2097.6),
            (1243.8, 2096.8), (1243.8, 2066.7), (1244.0, 2063.6), (1264.7, 2027.7),
            (1265.1, 2027.2), (1265.6, 2026.9), (1266.2, 2026.6), (1270.3, 2026.6),
        ],
    }, {
        "shape_ids": ("shp-4-02",),
        "forward": True,
        "box": (1036.6, 2191.2, 1170.4, 2304.5),
        "path": [
            (1011.0, 2276.0), (1033.8, 2262.8), (1035.4, 2262.7),
            (1036.6, 2263.5), (1046.7, 2280.7), (1047.8, 2281.7),
            (1049.7, 2282.7), (1053.0, 2282.7), (1115.5, 2246.7),
            (1116.3, 2245.8), (1116.8, 2244.4), (1116.7, 2242.9),
            (1115.9, 2241.5), (1095.3, 2229.4), (1095.1, 2228.6),
            (1096.0, 2227.4), (1110.0, 2219.5), (1113.0, 2219.0),
            (1134.1, 2219.0), (1139.8, 2214.9), (1139.8, 2185.2),
        ],
    }, {
        "shape_ids": ("shp-4-03",),
        "forward": True,
        "box": (1036.6, 2191.4, 1170.4, 2304.5),
        "path": [
            (1011.0, 2276.0), (1033.8, 2262.8), (1035.4, 2262.7),
            (1036.6, 2263.5), (1046.7, 2280.7), (1047.8, 2281.7),
            (1049.7, 2282.7), (1053.0, 2282.7), (1115.5, 2246.7),
            (1116.3, 2245.8), (1116.8, 2244.4), (1116.7, 2242.9),
            (1115.9, 2241.5), (1095.3, 2229.4), (1095.1, 2228.6),
            (1096.0, 2227.4), (1110.0, 2219.5), (1113.0, 2219.0),
            (1134.1, 2219.0), (1139.8, 2214.9), (1139.8, 2185.2),
        ],
    }, {
        "shape_ids": ("shp-4-52", "shp-4-53"),
        "forward": True,
        "box": (1049.4, 2189.9, 1170.5, 2297.3),
        "path": [
            (1139.8, 2185.2), (1139.8, 2214.9), (1134.1, 2219.0),
            (1113.0, 2219.0), (1110.0, 2219.5), (1096.0, 2227.4),
            (1095.1, 2228.6), (1095.3, 2229.4), (1115.9, 2241.5),
            (1116.7, 2242.9), (1116.8, 2244.4), (1116.3, 2245.8),
            (1115.5, 2246.7), (1053.0, 2282.7), (1049.7, 2282.7),
            (1047.8, 2281.7), (1046.7, 2280.7), (1036.6, 2263.5),
            (1035.4, 2262.7), (1033.8, 2262.8), (1011.0, 2276.0),
        ],
    }],
    ("bigbluebus", "4115"): [{          # Big Blue Bus 41, clockwise
        "pass": 0,
        "box": (826, 2046, 880, 2110),
        "path": [
            (816.2, 2104.0), (815.9, 2096.4),
        ],
    }, {
        "box": (765, 1990, 826, 2110),
        "path": [
            (815.9, 2096.4), (795.2, 2108.3), (794.5, 2108.6), (793.8, 2108.7),
            (793.0, 2108.7), (792.4, 2108.5), (791.7, 2108.1), (791.2, 2107.7),
            (790.7, 2107.1), (720.4, 1985.3), (719.9, 1984.3), (719.8, 1983.3),
            (719.8, 1982.2), (720.1, 1981.3), (720.5, 1980.4), (721.2, 1979.6),
            (722.1, 1978.9), (749.0, 1963.3), (749.6, 1963.0), (750.2, 1962.6),
            (750.7, 1962.3), (751.3, 1962.0), (751.8, 1961.7), (752.3, 1961.4),
            (752.8, 1961.1), (753.8, 1960.6), (754.9, 1960.4), (755.9, 1960.5),
            (757.0, 1960.7), (757.9, 1961.2), (758.8, 1961.9), (759.4, 1962.8),
            (789.1, 2012.6),
        ],
    }, {
        "pass": -1,
        "box": (826, 1990, 880, 2063),
        "path": [
            (789.1, 2012.6), (800.1, 2031.1), (800.5, 2031.6), (800.8, 2032.2),
            (801.2, 2032.8), (801.6, 2033.5), (801.9, 2034.1), (802.3, 2034.7),
            (802.6, 2035.3), (828.9, 2081.1), (829.5, 2082.5), (829.8, 2083.9),
            (829.7, 2085.4), (829.3, 2086.8), (828.7, 2088.0), (827.7, 2089.2),
            (826.5, 2090.1), (826.1, 2090.3), (825.6, 2090.6), (825.2, 2090.8),
            (824.8, 2091.1), (824.3, 2091.3), (823.8, 2091.6), (823.4, 2091.9),
            (818.8, 2094.5), (817.5, 2095.5), (816.5, 2096.7),
        ],
    }, {
        "pass": -1,
        "box": (826, 2063, 880, 2110),
        "path": [
            (816.5, 2096.7), (815.8, 2098.0), (815.4, 2099.5), (815.3, 2101.0),
            (815.6, 2102.5), (816.2, 2104.0),
        ],
    }],
    ("burbank", "3163"): {           # NoHo - Airport
        "exact": True,
        "box": (1230, 1190, 1390, 1340),
        "path": [
            (1306.62, 1388.99), (1312.20, 1398.65), (1313.91, 1401.07),
            (1315.41, 1402.10), (1316.59, 1401.79), (1317.37, 1400.14),
            (1317.64, 1397.19), (1317.64, 1368.01), (1317.81, 1366.98),
            (1318.28, 1366.08), (1318.99, 1365.37), (1319.88, 1364.91),
            (1320.91, 1364.74), (1382.44, 1364.74), (1383.61, 1364.66),
            (1384.91, 1364.42), (1386.23, 1364.07), (1387.48, 1363.62),
            (1388.53, 1363.10), (1409.25, 1351.07), (1410.73, 1349.93),
            (1412.03, 1348.41), (1413.05, 1346.63), (1413.72, 1344.75),
            (1413.96, 1342.89), (1413.96, 1292.73), (1413.79, 1291.70),
            (1413.32, 1290.80), (1412.61, 1290.09), (1411.71, 1289.62),
            (1410.68, 1289.45), (1400.49, 1289.45), (1399.46, 1289.29),
            (1398.56, 1288.82), (1397.85, 1288.11), (1397.38, 1287.21),
            (1397.21, 1286.18), (1397.21, 1262.09), (1397.04, 1261.05),
            (1396.58, 1260.15), (1395.86, 1259.44), (1394.96, 1258.97),
            (1393.93, 1258.81), (1370.98, 1258.81), (1386.34, 1258.81),
            (1387.11, 1258.93), (1387.77, 1259.28), (1388.30, 1259.80),
            (1388.65, 1260.47), (1388.77, 1261.24), (1388.77, 1361.18),
            (1388.71, 1361.80), (1388.52, 1362.36), (1388.22, 1362.85),
            (1387.81, 1363.28), (1387.30, 1363.64), (1386.25, 1364.12),
            (1382.44, 1364.74), (1320.91, 1364.74), (1319.88, 1364.91),
            (1318.99, 1365.37), (1318.28, 1366.08), (1317.81, 1366.98),
            (1317.64, 1368.01), (1317.64, 1397.19), (1317.37, 1400.14),
            (1316.59, 1401.79), (1315.41, 1402.10), (1313.91, 1401.07),
            (1312.20, 1398.65), (1306.62, 1388.99),
        ],
    },
    ("gtrans", "7X"): [{
        "shape_ids": ("shp-7X-11",),
        "forward": True,
        "box": (1300.0, 2380.0, 1501.9, 2541.7),
        "path": [
            (1478.8, 2518.8), (1418.8, 2518.8), (1417.6, 2518.5),
            (1416.4, 2517.3), (1416.0, 2516.0), (1419.3, 2494.7),
            (1418.3, 2491.8), (1417.1, 2490.7), (1415.5, 2490.0),
            (1327.5, 2489.8), (1322.6, 2489.8), (1319.0, 2488.0),
            (1317.5, 2484.8), (1317.5, 2478.0), (1317.5, 2460.0),
            (1317.5, 2440.0), (1317.5, 2420.0), (1317.5, 2398.0),
            (1318.0, 2394.0), (1320.5, 2391.0), (1324.5, 2389.7),
            (1335.0, 2389.7), (1355.0, 2389.7), (1374.4, 2389.7),
        ],
    }, {
        "shape_ids": ("shp-7X-60",),
        "forward": True,
        "box": (1300.0, 2380.0, 1481.9, 2535.4),
        "path": [
            (1374.4, 2389.7), (1355.0, 2389.7), (1335.0, 2389.7),
            (1324.5, 2389.7), (1320.5, 2391.0), (1318.0, 2394.0),
            (1317.5, 2398.0), (1317.5, 2420.0), (1317.5, 2440.0),
            (1317.5, 2460.0), (1317.5, 2478.0), (1317.5, 2484.8),
            (1319.0, 2488.0), (1322.6, 2489.8), (1327.5, 2489.8),
            (1415.5, 2490.0), (1417.1, 2490.7), (1418.3, 2491.8),
            (1419.3, 2494.7), (1416.0, 2516.0), (1416.4, 2517.3),
            (1417.6, 2518.5), (1418.8, 2518.8), (1478.8, 2518.8),
        ],
    }],
    ("gtrans", "5"): {
        "box": (1650, 2495, 1795, 2580),
        "path": [
            (1650.0, 2557.4), (1753.2, 2557.4), (1754.9, 2557.2),
            (1756.4, 2556.4), (1757.7, 2555.3), (1758.6, 2553.9),
            (1759.1, 2552.3), (1759.2, 2537.0), (1759.7, 2535.3),
            (1760.6, 2533.9), (1761.9, 2532.8), (1763.4, 2532.1),
            (1765.2, 2531.8), (1770.2, 2532.2), (1772.6, 2531.9),
            (1774.9, 2530.9), (1776.7, 2529.3), (1778.0, 2527.3),
            (1778.7, 2524.9), (1778.8, 2511.7),
        ],
    },
    ("gtrans", "2"): [{
        "shape_ids": ("shp-2-02", "shp-2-05", "shp-2-06"),
        "pass": 0,
        "box": (1480, 3024.5, 1600, 3260),
        "path": [
            (1478.7, 3023.0), (1478.7, 3125.1), (1479.0, 3126.9), (1479.7, 3128.4),
            (1480.8, 3129.7), (1482.2, 3130.6), (1484.7, 3131.1), (1501.9, 3131.1),
            (1503.6, 3130.9), (1505.2, 3130.2), (1506.4, 3129.1), (1507.4, 3127.7),
            (1507.9, 3125.1),
        ],
    }, {
        "shape_ids": ("shp-2-53", "shp-2-56", "shp-2-57", "shp-2-59", "shp-2-60"),
        "pass": -1,
        "box": (1480, 3024.5, 1600, 3260),
        "path": [
            (1478.7, 3023.0), (1478.7, 3125.1), (1479.0, 3126.9), (1479.7, 3128.4),
            (1480.8, 3129.7), (1482.2, 3130.6), (1484.7, 3131.1), (1501.9, 3131.1),
            (1503.6, 3130.9), (1505.2, 3130.2), (1506.4, 3129.1), (1507.4, 3127.7),
            (1507.9, 3125.1),
        ],
    }, {
        "shape_ids": (
            "shp-2-51", "shp-2-52", "shp-2-54", "shp-2-55", "shp-2-58", "shp-2-60",
        ),
        "pass": 0,
        "box": (1480, 3024.5, 1600, 3260),
        "path": [
            (1507.9, 3037.0), (1507.9, 3125.1),
        ],
    }, {
        "shape_ids": ("shp-2-01", "shp-2-03", "shp-2-04", "shp-2-07", "shp-2-06"),
        "pass": -1,
        "box": (1480, 3024.5, 1600, 3260),
        "path": [
            (1507.9, 3037.0), (1507.9, 3125.1),
        ],
    }, {
        "shape_ids": (
            "shp-2-02", "shp-2-05", "shp-2-06", "shp-2-53", "shp-2-57", "shp-2-59",
            "shp-2-60",
        ),
        "box": (1490, 2770, 1520, 3024.5),
        "path": [
            (1478.7, 2774.0), (1478.7, 3022.0),
        ],
    }, {
        "shape_ids": ("shp-2-56",),
        "box": (1490, 2745, 1520, 3024.5),
        "path": [
            (1478.7, 2749.0), (1478.7, 3022.0),
        ],
    }, {
        "shape_ids": (
            "shp-2-01", "shp-2-03", "shp-2-04", "shp-2-06", "shp-2-07", "shp-2-51",
            "shp-2-52", "shp-2-54", "shp-2-58", "shp-2-60",
        ),
        "box": (1520, 2750, 1610, 2860),
        "path": [
            (1534.4, 2750.0), (1534.4, 2766.1), (1534.7, 2768.2), (1535.0, 2769.2),
            (1535.5, 2770.0), (1536.1, 2770.8), (1536.8, 2771.5), (1537.6, 2772.2),
            (1538.5, 2772.6), (1539.5, 2773.0), (1541.0, 2773.5), (1566.8, 2773.5),
            (1541.0, 2773.5), (1518.2, 2773.5), (1516.8, 2773.7), (1514.0, 2774.6),
            (1512.6, 2775.2), (1511.4, 2776.0), (1510.5, 2777.0), (1509.6, 2778.0),
            (1508.9, 2779.4), (1508.3, 2780.8), (1508.0, 2782.3), (1508.0, 2784.0),
            (1508.0, 2885.0),
        ],
    }, {
        "shape_ids": ("shp-2-59",),
        "box": (1520, 2750, 1610, 2860),
        "path": [
            (1566.8, 2773.5), (1541.0, 2773.5), (1539.5, 2773.0), (1538.5, 2772.6),
            (1537.6, 2772.2), (1536.8, 2771.5), (1536.1, 2770.8), (1535.5, 2770.0),
            (1535.0, 2769.2), (1534.7, 2768.2), (1534.4, 2766.1), (1534.4, 2753.0),
        ],
    }, {
        "shape_ids": ("shp-2-55",),
        "box": (1520, 2750, 1610, 2860),
        "path": [
            (1508.0, 2858.0), (1508.0, 2784.0), (1508.0, 2782.3), (1508.3, 2780.8),
            (1508.9, 2779.4), (1509.6, 2778.0), (1510.5, 2777.0), (1511.4, 2776.0),
            (1512.6, 2775.2), (1514.0, 2774.6), (1516.8, 2773.7), (1518.2, 2773.5),
            (1566.8, 2773.5),
        ],
    }, {
        "shape_ids": (
            "shp-2-01", "shp-2-02", "shp-2-04", "shp-2-06", "shp-2-51", "shp-2-57",
            "shp-2-59", "shp-2-60",
        ),
        "box": (1490, 2490, 1580, 2600),
        "path": [
            (1534.4, 2595.0), (1534.4, 2514.6), (1528.5, 2506.4), (1528.5, 2493.0),
            (1528.1, 2491.7), (1527.3, 2490.5), (1526.3, 2489.6), (1525.1, 2489.1),
            (1523.7, 2488.9), (1483.0, 2488.9), (1481.7, 2489.3), (1480.5, 2490.0),
            (1479.7, 2491.0), (1479.1, 2492.3), (1478.9, 2493.7), (1478.9, 2595.0),
        ],
    }, {
        "shape_ids": ("shp-2-58",),
        "box": (1490, 2490, 1580, 2600),
        "path": [
            (1534.4, 2595.0), (1534.4, 2514.6), (1531.5, 2510.5),
        ],
    }],
    ("gtrans", "2SCH"): [{
        "shape_ids": ("shp-2SCH-09",),
        "box": (1480, 3024.5, 1600, 3260),
        "path": [
            (1478.7, 3023.0), (1478.7, 3125.1),
        ],
    }, {
        "shape_ids": ("shp-2SCH-10",),
        "box": (1480, 3024.5, 1600, 3260),
        "path": [
            (1478.7, 3023.0), (1478.7, 3119.0),
        ],
    }, {
        "shape_ids": ("shp-2SCH-54",),
        "box": (1480, 3024.5, 1600, 3260),
        "path": [
            (1478.7, 3119.0), (1478.7, 3125.1), (1479.0, 3126.9), (1479.7, 3128.4),
            (1480.8, 3129.7), (1482.2, 3130.6), (1484.7, 3131.1), (1501.9, 3131.1),
            (1503.6, 3130.9), (1505.2, 3130.2), (1506.4, 3129.1), (1507.4, 3127.7),
            (1507.9, 3125.1), (1507.9, 3037.0),
        ],
    }, {
        "shape_ids": ("shp-2SCH-09", "shp-2SCH-10"),
        "box": (1490, 2770, 1520, 3024.5),
        "path": [
            (1478.7, 2774.0), (1478.7, 3022.0),
        ],
    }, {
        "shape_ids": ("shp-2SCH-54",),
        "box": (1520, 2750, 1610, 2860),
        "path": [
            (1534.4, 2750.0), (1534.4, 2766.1), (1534.7, 2768.2), (1535.0, 2769.2),
            (1535.5, 2770.0), (1536.1, 2770.8), (1536.8, 2771.5), (1537.6, 2772.2),
            (1538.5, 2772.6), (1539.5, 2773.0), (1541.0, 2773.5), (1566.8, 2773.5),
            (1541.0, 2773.5), (1518.2, 2773.5), (1516.8, 2773.7), (1514.0, 2774.6),
            (1512.6, 2775.2), (1511.4, 2776.0), (1510.5, 2777.0), (1509.6, 2778.0),
            (1508.9, 2779.4), (1508.3, 2780.8), (1508.0, 2782.3), (1508.0, 2784.0),
            (1508.0, 2885.0),
        ],
    }, {
        "shape_ids": ("shp-2SCH-55",),
        "box": (1520, 2750, 1610, 2860),
        "path": [
            (1566.8, 2773.5), (1541.0, 2773.5), (1539.5, 2773.0), (1538.5, 2772.6),
            (1537.6, 2772.2), (1536.8, 2771.5), (1536.1, 2770.8), (1535.5, 2770.0),
            (1535.0, 2769.2), (1534.7, 2768.2), (1534.4, 2766.1), (1534.4, 2753.0),
        ],
    }, {
        "shape_ids": ("shp-2SCH-09", "shp-2SCH-10"),
        "box": (1490, 2490, 1580, 2600),
        "path": [
            (1478.9, 2595.0), (1478.9, 2493.7), (1479.1, 2492.3), (1479.7, 2491.0),
            (1480.5, 2490.0), (1481.7, 2489.3), (1483.0, 2488.9), (1523.7, 2488.9),
            (1525.1, 2489.1), (1526.3, 2489.6), (1527.3, 2490.5), (1528.1, 2491.7),
            (1528.5, 2493.0), (1528.5, 2506.4), (1534.4, 2514.6), (1534.4, 2557.0),
        ],
    }, {
        "shape_ids": ("shp-2SCH-11",),
        "box": (1490, 2490, 1580, 2600),
        "path": [
            (1478.9, 2530.0), (1478.9, 2493.7), (1479.1, 2492.3), (1479.7, 2491.0),
            (1480.5, 2490.0), (1481.7, 2489.3), (1483.0, 2488.9), (1523.7, 2488.9),
            (1525.1, 2489.1), (1526.3, 2489.6), (1527.3, 2490.5), (1528.1, 2491.7),
            (1528.5, 2493.0), (1528.5, 2506.4), (1534.4, 2514.6), (1534.4, 2557.0),
        ],
    }, {
        "shape_ids": ("shp-2SCH-54", "shp-2SCH-55"),
        "box": (1490, 2490, 1580, 2600),
        "path": [
            (1534.4, 2595.0), (1534.4, 2514.6), (1528.5, 2506.4), (1528.5, 2493.0),
            (1528.1, 2491.7), (1527.3, 2490.5), (1526.3, 2489.6), (1525.1, 2489.1),
            (1523.7, 2488.9), (1483.0, 2488.9), (1481.7, 2489.3), (1480.5, 2490.0),
            (1479.7, 2491.0), (1479.1, 2492.3), (1478.9, 2493.7), (1478.9, 2557.0),
        ],
    }],
    ("ladot", "567"): {          # DASH Lincoln Heights/Chinatown, clockwise
        "box": (1847, 1775, 1916, 1862),
        "exact": True,
        "path": [
            (1846.0, 1801.3), (1895.2, 1801.3), (1896.0, 1801.0), (1896.7, 1800.5),
            (1897.1, 1799.8), (1897.3, 1799.0), (1897.3, 1786.6), (1897.6, 1785.3),
            (1898.3, 1784.3), (1899.3, 1783.6), (1900.6, 1783.3), (1901.8, 1783.4),
            (1903.1, 1783.6), (1904.1, 1784.3), (1904.8, 1785.4), (1905.1, 1786.7),
            (1905.1, 1788.6), (1905.5, 1790.7), (1906.7, 1792.4), (1908.4, 1793.6),
            (1910.5, 1794.0), (1915.0, 1794.0), (1916.3, 1794.3), (1917.3, 1795.0),
            (1918.0, 1796.0), (1918.3, 1797.3), (1918.3, 1803.1), (1918.0, 1804.4),
            (1917.3, 1805.4), (1916.3, 1806.1), (1915.0, 1806.4), (1908.0, 1806.5),
            (1906.7, 1806.8), (1905.7, 1807.5), (1905.0, 1808.6), (1904.7, 1809.8),
            (1904.7, 1838.9), (1904.5, 1840.2), (1903.8, 1841.3), (1902.7, 1842.0),
            (1901.4, 1842.2), (1896.1, 1842.2), (1894.8, 1842.0), (1893.8, 1841.3),
            (1893.1, 1840.2), (1892.8, 1838.9), (1892.8, 1832.1), (1892.6, 1830.8),
            (1891.9, 1829.8), (1890.8, 1829.1), (1889.6, 1828.8), (1847.7, 1828.8),
        ],
    },
    ("ladot", "568"): {          # DASH Lincoln Heights/Chinatown, counterclockwise
        "box": (1847, 1775, 1916, 1862),
        "exact": True,
        "path": [
            (1846.0, 1801.3), (1895.2, 1801.3), (1896.0, 1801.0), (1896.7, 1800.5),
            (1897.1, 1799.8), (1897.3, 1799.0), (1897.3, 1786.6), (1897.6, 1785.3),
            (1898.3, 1784.3), (1899.3, 1783.6), (1900.6, 1783.3), (1901.8, 1783.4),
            (1903.1, 1783.6), (1904.1, 1784.3), (1904.8, 1785.4), (1905.1, 1786.7),
            (1905.1, 1788.6), (1905.5, 1790.7), (1906.7, 1792.4), (1908.4, 1793.6),
            (1910.5, 1794.0), (1915.0, 1794.0), (1916.3, 1794.3), (1917.3, 1795.0),
            (1918.0, 1796.0), (1918.3, 1797.3), (1918.3, 1803.1), (1918.0, 1804.4),
            (1917.3, 1805.4), (1916.3, 1806.1), (1915.0, 1806.4), (1908.0, 1806.5),
            (1906.7, 1806.8), (1905.7, 1807.5), (1905.0, 1808.6), (1904.7, 1809.8),
            (1904.7, 1838.9), (1904.5, 1840.2), (1903.8, 1841.3), (1902.7, 1842.0),
            (1901.4, 1842.2), (1896.1, 1842.2), (1894.8, 1842.0), (1893.8, 1841.3),
            (1893.1, 1840.2), (1892.8, 1838.9), (1892.8, 1832.1), (1892.6, 1830.8),
            (1891.9, 1829.8), (1890.8, 1829.1), (1889.6, 1828.8), (1847.7, 1828.8),
        ],
    },
    ("ladot", "574"): [{       # DASH King East, clockwise
        "box": (1686, 2020, 1725, 2099.5),
        "exact": True,
        "path": [
            (1712.5, 2052.7), (1718.4, 2056.0), (1701.7, 2084.9), (1701.3, 2086.1),
            (1701.4, 2087.4), (1701.9, 2088.5), (1702.9, 2089.4), (1708.5, 2092.8),
            (1709.5, 2093.8), (1710.4, 2095.0), (1711.0, 2096.4), (1711.2, 2097.8),
            (1711.2, 2100.5),
        ],
    }, {
        "box": (1600, 2099.5, 1725, 2112),
        "exact": True,
        "path": [
            (1711.2, 2101.0), (1711.2, 2113.5), (1711.0, 2114.8), (1710.3, 2115.8),
            (1709.2, 2116.5), (1708.0, 2116.8), (1606.5, 2116.8), (1604.6, 2115.6),
            (1603.6, 2113.5), (1603.0, 2109.5),
        ],
    }],
    ("ladot", "604"): [{       # DASH King East, counterclockwise
        "box": (1686, 2020, 1725, 2097.5),
        "exact": True,
        "path": [
            (1712.5, 2052.7), (1718.4, 2056.0), (1701.7, 2084.9), (1701.3, 2086.1),
            (1701.4, 2087.4), (1701.9, 2088.5), (1702.9, 2089.4), (1708.5, 2092.8),
            (1709.5, 2093.8), (1710.4, 2095.0), (1711.0, 2096.4), (1711.2, 2097.8),
            (1711.2, 2100.5),
        ],
    }, {
        "box": (1600, 2097.5, 1725, 2112),
        "exact": True,
        "path": [
            (1711.2, 2101.0), (1711.2, 2113.5), (1711.0, 2114.8), (1710.3, 2115.8),
            (1709.2, 2116.5), (1708.0, 2116.8), (1606.5, 2116.8), (1604.6, 2115.6),
            (1603.6, 2113.5), (1603.0, 2109.5),
        ],
    }],
    ("ladot", "1756"): {          # DASH Pueblo Del Rio
        "box": (1745, 2130, 1785, 2255),
        "exact": True,
        "path": [
            (1766.0, 2158.0), (1766.0, 2205.2), (1766.2, 2206.0), (1766.7, 2206.7),
            (1767.3, 2207.2), (1768.2, 2207.3), (1794.4, 2207.3), (1795.3, 2207.5),
            (1796.0, 2208.0), (1796.4, 2208.7), (1796.6, 2209.5), (1796.6, 2238.2),
            (1796.9, 2239.5), (1797.6, 2240.5), (1798.6, 2241.2), (1799.9, 2241.5),
            (1815.8, 2241.5), (1817.1, 2241.7), (1818.1, 2242.5), (1818.8, 2243.5),
            (1819.1, 2244.8), (1819.1, 2255.5), (1818.8, 2256.8), (1818.1, 2257.9),
            (1817.1, 2258.6), (1815.8, 2258.8), (1799.9, 2258.8), (1798.6, 2258.5),
            (1797.6, 2257.8), (1796.9, 2256.8), (1796.6, 2255.5), (1796.6, 2196.9),
            (1796.4, 2195.6), (1795.7, 2194.6), (1794.6, 2193.9), (1793.3, 2193.6),
            (1769.3, 2193.6), (1768.0, 2193.4), (1767.0, 2192.7), (1766.3, 2191.6),
            (1766.0, 2190.4), (1766.0, 2158.0),
        ],
    },
    ("ladot", "713"): {          # DASH Watts, clockwise
        "box": (1665, 2350, 1820, 2540),
        "exact": True,
        "path": [
            (1773.4, 2529.8), (1695.7, 2529.8), (1694.8, 2529.6), (1694.1, 2529.1),
            (1693.6, 2528.4), (1693.5, 2527.6), (1693.5, 2515.1), (1696.2, 2505.9),
            (1696.2, 2490.9), (1696.5, 2489.6), (1697.2, 2488.6), (1698.2, 2487.9),
            (1699.5, 2487.6), (1723.5, 2487.6), (1724.8, 2487.4), (1725.8, 2486.7),
            (1726.5, 2485.6), (1726.8, 2484.4), (1726.8, 2461.5), (1726.5, 2460.2),
            (1725.8, 2459.2), (1724.8, 2458.4), (1723.5, 2458.2), (1699.4, 2458.2),
            (1698.1, 2457.9), (1697.1, 2457.2), (1696.4, 2456.2), (1696.1, 2454.9),
            (1696.1, 2426.3), (1696.3, 2425.0), (1697.0, 2424.0), (1698.0, 2423.3),
            (1699.3, 2423.0), (1708.3, 2423.0), (1709.6, 2422.7), (1710.6, 2422.0),
            (1711.3, 2421.0), (1711.6, 2419.7), (1711.3, 2365.0), (1711.6, 2363.8),
            (1712.2, 2362.7), (1713.3, 2362.0), (1714.6, 2361.8), (1731.1, 2361.8),
            (1732.4, 2362.0), (1733.5, 2362.7), (1734.2, 2363.8), (1734.4, 2365.0),
            (1734.6, 2389.9), (1734.8, 2391.2), (1735.5, 2392.2), (1736.6, 2392.9),
            (1737.8, 2393.2), (1779.1, 2393.0), (1780.4, 2393.3), (1781.5, 2394.0),
            (1782.2, 2395.0), (1782.4, 2396.3), (1782.6, 2419.3), (1782.4, 2420.5),
            (1781.7, 2421.6), (1780.7, 2422.3), (1779.4, 2422.5), (1737.3, 2422.3),
            (1736.1, 2422.6), (1735.0, 2423.3), (1734.3, 2424.3), (1734.1, 2425.6),
            (1734.1, 2427.3), (1734.4, 2428.6), (1735.1, 2429.6), (1736.1, 2430.3),
            (1737.4, 2430.6), (1811.5, 2430.6), (1812.8, 2430.8), (1813.8, 2431.5),
            (1814.5, 2432.6), (1814.8, 2433.8), (1814.9, 2443.8), (1815.2, 2445.1),
            (1815.9, 2446.2), (1816.9, 2446.8), (1818.2, 2447.1), (1825.6, 2447.0),
            (1826.9, 2447.3), (1827.9, 2448.0), (1828.6, 2449.0), (1828.9, 2450.3),
            (1829.1, 2519.2), (1829.2, 2520.6), (1829.5, 2522.2), (1830.0, 2523.6),
            (1830.7, 2524.8), (1831.3, 2525.7), (1831.8, 2526.5), (1832.1, 2527.0),
            (1832.6, 2527.8), (1832.8, 2528.6), (1832.7, 2529.2), (1832.2, 2529.6),
            (1831.4, 2529.8), (1796.8, 2529.7),
        ],
    },
    ("ladot", "714"): {          # DASH Watts, counterclockwise
        "box": (1665, 2350, 1820, 2540),
        "exact": True,
        "path": [
            (1791.3, 2529.8), (1831.4, 2529.8), (1832.2, 2529.6), (1832.7, 2529.2),
            (1832.8, 2528.6), (1832.6, 2527.8), (1832.1, 2527.0), (1831.8, 2526.5),
            (1831.3, 2525.7), (1830.7, 2524.8), (1830.0, 2523.6), (1829.5, 2522.2),
            (1829.2, 2520.6), (1829.1, 2519.2), (1828.9, 2450.3), (1828.6, 2449.0),
            (1827.9, 2448.0), (1826.9, 2447.3), (1825.6, 2447.0), (1818.2, 2447.1),
            (1816.9, 2446.8), (1815.9, 2446.2), (1815.2, 2445.1), (1814.9, 2443.8),
            (1814.8, 2433.8), (1814.5, 2432.6), (1813.8, 2431.5), (1812.8, 2430.8),
            (1811.5, 2430.6), (1737.4, 2430.6), (1736.1, 2430.3), (1735.1, 2429.6),
            (1734.4, 2428.6), (1734.1, 2427.3), (1734.1, 2425.6), (1734.3, 2424.3),
            (1735.0, 2423.3), (1736.1, 2422.6), (1737.3, 2422.3), (1779.4, 2422.5),
            (1780.7, 2422.3), (1781.7, 2421.6), (1782.4, 2420.5), (1782.6, 2419.3),
            (1782.4, 2396.3), (1782.2, 2395.0), (1781.5, 2394.0), (1780.4, 2393.3),
            (1779.1, 2393.0), (1737.8, 2393.2), (1736.6, 2392.9), (1735.5, 2392.2),
            (1734.8, 2391.2), (1734.6, 2389.9), (1734.4, 2365.0), (1734.2, 2363.8),
            (1733.5, 2362.7), (1732.4, 2362.0), (1731.1, 2361.8), (1714.6, 2361.8),
            (1713.3, 2362.0), (1712.2, 2362.7), (1711.6, 2363.8), (1711.3, 2365.0),
            (1711.6, 2419.7), (1711.3, 2421.0), (1710.6, 2422.0), (1709.6, 2422.7),
            (1708.3, 2423.0), (1699.3, 2423.0), (1698.0, 2423.3), (1697.0, 2424.0),
            (1696.3, 2425.0), (1696.1, 2426.3), (1696.1, 2454.9), (1696.4, 2456.2),
            (1697.1, 2457.2), (1698.1, 2457.9), (1699.4, 2458.2), (1723.5, 2458.2),
            (1724.8, 2458.4), (1725.8, 2459.2), (1726.5, 2460.2), (1726.8, 2461.5),
            (1726.8, 2484.4), (1726.5, 2485.6), (1725.8, 2486.7), (1724.8, 2487.4),
            (1723.5, 2487.6), (1699.5, 2487.6), (1698.2, 2487.9), (1697.2, 2488.6),
            (1696.5, 2489.6), (1696.2, 2490.9), (1696.2, 2505.9), (1693.5, 2515.1),
            (1693.5, 2527.6), (1693.6, 2528.4), (1694.1, 2529.1), (1694.8, 2529.6),
            (1695.7, 2529.8), (1768.3, 2529.8),
        ],
    },
    ("ladot", "4868"): [{
        "shape_ids": ("14465",),
        "box": (1925, 1675, 2080, 1857),
        "exact": True,
        "path": [
            (2071.5, 1715.5), (2074.0, 1712.6), (2075.6, 1709.7), (2077.0, 1707.3),
            (2077.7, 1706.2), (2078.6, 1704.5), (2079.1, 1703.3), (2079.6, 1701.9),
            (2079.9, 1700.3), (2080.0, 1698.9), (2080.0, 1694.6), (2079.7, 1693.3),
            (2079.0, 1692.3), (2078.0, 1691.6), (2076.7, 1691.3), (2049.7, 1691.3),
            (2048.5, 1691.6), (2047.4, 1692.3), (2046.7, 1693.3), (2046.5, 1694.6),
            (2046.5, 1716.8), (2046.3, 1718.0), (2045.9, 1719.1), (2045.2, 1719.8),
            (2044.5, 1720.0), (2043.1, 1720.0), (2041.8, 1720.3), (2040.8, 1721.0),
            (2040.1, 1722.0), (2039.8, 1723.3), (2039.8, 1743.2), (2040.1, 1744.5),
            (2040.8, 1745.5), (2041.8, 1746.2), (2043.1, 1746.5), (2064.2, 1746.5),
            (2065.6, 1746.7), (2067.0, 1747.3), (2068.2, 1748.2), (2069.1, 1749.3),
            (2082.8, 1772.6), (2083.2, 1773.8), (2083.1, 1775.1), (2082.6, 1776.2),
            (2081.6, 1777.1), (2073.3, 1781.8), (2072.0, 1782.4), (2070.5, 1782.5),
            (2069.0, 1782.4), (2067.6, 1781.9), (2042.7, 1768.4), (2041.6, 1768.1),
            (2040.7, 1768.3), (2040.0, 1769.0), (2039.8, 1770.2), (2039.8, 1792.1),
            (2039.6, 1793.4), (2038.9, 1794.4), (2037.8, 1795.1), (2036.5, 1795.4),
            (1956.9, 1795.7), (1955.7, 1795.9), (1954.6, 1796.6), (1953.9, 1797.7),
            (1953.7, 1799.0), (1953.7, 1832.5), (1953.9, 1833.7), (1954.6, 1834.8),
            (1955.7, 1835.5), (1956.9, 1835.7), (1967.5, 1835.7),
        ],
    }, {
        "shape_ids": ("14466",),
        "box": (1925, 1675, 2080, 1857),
        "exact": True,
        "path": [
            (2071.5, 1715.5), (2068.0, 1717.9), (2063.9, 1719.5), (2059.8, 1720.0),
            (2043.1, 1720.0), (2041.8, 1720.3), (2040.8, 1721.0), (2040.1, 1722.0),
            (2039.8, 1723.3), (2039.8, 1743.2), (2040.1, 1744.5), (2040.8, 1745.5),
            (2041.8, 1746.2), (2043.1, 1746.5), (2064.2, 1746.5), (2065.6, 1746.7),
            (2067.0, 1747.3), (2068.2, 1748.2), (2069.1, 1749.3), (2082.8, 1772.6),
            (2083.2, 1773.8), (2083.1, 1775.1), (2082.6, 1776.2), (2081.6, 1777.1),
            (2073.3, 1781.8), (2072.0, 1782.4), (2070.5, 1782.5), (2069.0, 1782.4),
            (2067.6, 1781.9), (2042.7, 1768.4), (2041.6, 1768.1), (2040.7, 1768.3),
            (2040.0, 1769.0), (2039.8, 1770.2), (2039.8, 1792.1), (2039.6, 1793.4),
            (2038.9, 1794.4), (2037.8, 1795.1), (2036.5, 1795.4), (1956.9, 1795.7),
            (1955.7, 1795.9), (1954.6, 1796.6), (1953.9, 1797.7), (1953.7, 1799.0),
            (1953.7, 1832.5), (1953.9, 1833.7), (1954.6, 1834.8), (1955.7, 1835.5),
            (1956.9, 1835.7), (1967.5, 1835.7),
        ],
    }, {
        "box": (1948, 1858, 1990, 1884),
        "path": [
            (1974.5, 1835.7), (1978.5, 1835.8), (1980.2, 1836.6),
            (1980.6, 1838.5), (1980.6, 1842.8), (1981.4, 1844.7),
            (1983.2, 1845.3), (1985.2, 1844.4), (1992.5, 1839.7),
            (1999.5, 1835.7), (2006.5, 1831.7), (2013.5, 1827.7),
            (2020.0, 1824.0), (2022.5, 1822.3), (2024.8, 1821.0),
            (2026.0, 1821.6), (2026.5, 1823.5), (2026.5, 1835.0),
            (2026.5, 1848.0), (2026.6, 1858.2),
        ],
    }, {
        "box": (1968, 1912, 2008, 1958),
        "path": [
            (2044.7, 1896.5), (2044.5, 1910.0), (2044.5, 1917.0),
            (2043.0, 1919.0), (2042.0, 1921.0), (2040.5, 1923.0),
            (2040.5, 1935.0), (2040.5, 1942.5), (2039.8, 1945.0),
            (2038.0, 1946.3), (2030.0, 1946.5), (2020.0, 1946.6),
            (2010.0, 1946.7), (2006.5, 1947.2), (2005.0, 1948.8),
            (2004.6, 1951.0), (2004.6, 1952.5),
        ],
    }],
    ("foothill", "20861"): {
        "exact": True,
        "forward": True,
        "box": (2700, 1400, 2970, 1620),
        "path": [
            (2738.25, 1491.75), (2737.75, 1598.25), (2738.75, 1599.75),
            (2741.00, 1600.75), (2756.00, 1600.75), (2758.00, 1600.00),
            (2759.25, 1598.25), (2759.25, 1583.75), (2760.50, 1581.00),
            (2762.25, 1580.25), (2770.50, 1580.25), (2772.50, 1579.25),
            (2773.25, 1577.25), (2773.25, 1543.25), (2773.75, 1542.00),
            (2775.25, 1540.50), (2778.75, 1539.50), (2823.00, 1539.50),
            (2825.25, 1538.75), (2827.00, 1536.75), (2827.75, 1534.75),
            (2827.75, 1517.50), (2828.25, 1517.00), (2828.25, 1467.00),
            (2828.75, 1464.25), (2830.00, 1462.00), (2833.00, 1460.00),
            (2835.50, 1459.50), (2896.00, 1459.50), (2899.50, 1457.25),
            (2912.25, 1432.00), (2914.75, 1428.25), (2917.25, 1427.00),
            (2930.25, 1427.00), (2931.50, 1427.50), (2933.00, 1429.75),
            (2933.00, 1464.50), (2932.50, 1466.75), (2928.75, 1473.50),
            (2921.50, 1483.75), (2918.50, 1486.00), (2900.50, 1486.25),
            (2899.00, 1485.25), (2898.25, 1484.00), (2898.25, 1462.50),
            (2897.50, 1460.75), (2894.75, 1459.50), (2835.50, 1459.50),
            (2833.00, 1460.00), (2830.00, 1462.00), (2828.75, 1464.25),
            (2828.25, 1467.00), (2828.25, 1517.50), (2827.75, 1518.00),
            (2827.75, 1534.75), (2827.00, 1536.75), (2825.25, 1538.75),
            (2823.00, 1539.50), (2778.25, 1539.50), (2775.25, 1540.50),
            (2773.75, 1542.00), (2773.25, 1543.25), (2773.25, 1577.25),
            (2772.50, 1579.25), (2770.50, 1580.25), (2762.25, 1580.25),
            (2760.50, 1581.00), (2759.25, 1583.75), (2759.25, 1598.25),
            (2758.00, 1600.00), (2756.00, 1600.75), (2741.00, 1600.75),
            (2738.75, 1599.75), (2737.75, 1598.25), (2738.25, 1491.75),
        ],
    },
    ("ladot", "868"): {
        "box": (720, 850, 900, 1000),
        "path": [
            (922, 995), (920, 1001), (910, 1004), (890, 1004), (882, 1002),
            (881, 995), (881, 989), (876, 988), (840, 988), (800, 988),
            (791, 993), (787, 1002),
        ],
    },
    ("ladot", "869"): {
        "box": (700, 1260, 900, 1550),
        "path": [
            (787.23, 1236.70), (787.23, 1266.70), (787.23, 1296.70),
            (787.23, 1326.70), (787.23, 1356.70), (787.23, 1386.70),
            (787.23, 1412.95), (787.46, 1414.52), (788.11, 1415.91),
            (789.11, 1417.06), (790.39, 1417.89), (791.88, 1418.34),
            (792.68, 1418.40), (807.00, 1418.40), (822.00, 1418.40),
            (837.00, 1418.40), (852.00, 1418.40), (861.62, 1418.40),
            (866.52, 1418.59), (871.62, 1419.04), (877.00, 1419.84),
            (883.58, 1420.79), (885.14, 1421.24), (886.52, 1422.08),
            (887.65, 1423.24), (888.48, 1424.63), (888.92, 1426.18),
            (888.98, 1426.99), (888.97, 1457.00), (888.95, 1487.00),
            (888.93, 1517.00), (888.90, 1547.00), (888.86, 1572.15),
        ],
    },
    ("gtfs_bus", "236"): {
        "box": (830, 795, 897, 838),
        "path": [
            (857.0, 896.2), (866.0, 895.8), (873.0, 895.8), (875.5, 896.6),
            (876.8, 898.5), (877.0, 902.0), (877.0, 920.0), (877.0, 940.0),
            (877.0, 946.0), (877.6, 948.4), (879.6, 950.3), (890.0, 950.5),
            (903.0, 950.5), (905.6, 949.7), (907.2, 947.6), (907.5, 940.0),
            (907.5, 920.0), (907.5, 900.0), (908.2, 897.6), (910.5, 896.3),
            (924.0, 896.1), (938.0, 896.2),
        ],
    },
    ("gtfs_bus", "169"): [{
        "shape_ids": ("1690152_JUNE26", "1690157_JUNE26"),
        "box": (222, 1160, 395, 1246),
        "path": [
            (252.5, 1274.5), (315.7, 1274.5), (317.8, 1274.1), (319.5, 1272.9),
            (320.7, 1271.2), (321.1, 1269.1), (321.1, 1248.6), (320.4, 1245.1),
            (318.4, 1242.1), (315.4, 1240.1), (311.9, 1239.4), (285.0, 1239.4),
            (282.9, 1239.0), (281.2, 1237.8), (280.0, 1236.1), (279.6, 1234.0),
            (279.6, 1214.5), (280.0, 1212.4), (281.2, 1210.7), (282.9, 1209.5),
            (285.0, 1209.1), (436.5, 1209.1),
        ],
    }, {
        "box": (1325.0, 1136.9, 1341.9, 1194.7),
        "path": [
            (1372.8, 1192.7), (1383.7, 1211.4), (1385.0, 1214.3),
            (1386.4, 1220.6), (1386.4, 1239.0),
        ],
    }],
    ("gtfs_bus", "244"): [{
        "shape_ids": ("2440002_JUNE26", "2440007_JUNE26"),
        "box": (340, 1250, 420, 1385),
        "path": [
            (484.0, 1303.0), (484.0, 1392.4), (483.6, 1394.4), (482.5, 1396.0),
            (480.9, 1397.1), (478.9, 1397.5), (433.7, 1397.5), (431.4, 1398.0),
            (429.4, 1399.3), (428.1, 1401.3), (427.6, 1403.6), (427.6, 1434.9),
            (428.0, 1436.8), (429.0, 1438.4), (430.6, 1439.4), (432.5, 1439.8),
            (479.1, 1439.8),
        ],
    }, {
        "shape_ids": ("2440001_JUNE26",),
        "box": (340, 1250, 420, 1385),
        "path": [
            (479.1, 1439.8), (481.0, 1439.4), (482.6, 1438.4), (483.6, 1436.8),
            (484.0, 1434.9), (484.0, 1313.0),
        ],
    }],
    ("gtfs_bus", "81"): [{
        "shape_ids": ("810370_JUNE26", "810371_JUNE26", "810375_JUNE26",
                      "810376_JUNE26", "810377_JUNE26"),
        "box": (1918, 1490, 1976, 1536),
        "path": [
            (1958.8, 1530.0), (1958.2, 1529.2), (1957.8, 1528.5), (1957.2, 1527.8),
            (1956.6, 1527.2), (1955.9, 1526.6), (1955.1, 1526.1), (1954.3, 1525.6),
            (1953.5, 1525.2), (1952.6, 1524.9), (1951.8, 1524.7), (1950.9, 1524.5),
            (1904.0, 1524.5),
        ],
    }, {
        "shape_ids": ("810358_JUNE26",),
        "box": (1752, 1720, 1863, 1879),
        "path": [
            (1847.0, 1705.5), (1797.0, 1792.2), (1786.8, 1806.1), (1781.5, 1808.7),
            (1773.4, 1812.2), (1764.7, 1816.3), (1758.2, 1820.3), (1752.0, 1825.7),
            (1746.4, 1832.0), (1742.0, 1839.3), (1738.5, 1846.5), (1735.6, 1852.5),
            (1732.9, 1857.0), (1729.0, 1861.3), (1724.8, 1865.1),
        ],
    }],
    ("gtfs_bus", "74"): [{
        "shape_ids": ("740002_JUNE26", "740004_JUNE26"),
        "box": (2145, 1974, 2219, 1999),
        "path": [
            (2172.3, 1991.5), (2172.4, 1972.4), (2172.6, 1971.4), (2173.0, 1970.5),
            (2173.7, 1969.7), (2174.5, 1969.2), (2175.5, 1968.9), (2176.0, 1968.8),
            (2205.7, 1968.8), (2206.6, 1969.0), (2207.5, 1969.4), (2208.2, 1970.0),
            (2208.7, 1970.8), (2209.0, 1971.7), (2209.1, 1972.9), (2209.1, 1997.4),
            (2209.3, 1998.7), (2209.8, 1999.4), (2210.5, 2000.0), (2211.3, 2000.4),
            (2212.1, 2000.5), (2221.0, 2000.8),
        ],
    }, {
        "box": (1812, 1856, 1950, 1922),
        "path": [
            (1806.0, 1891.4), (1815.3, 1877.8), (1887.4, 1877.9), (1891.1, 1877.4),
            (1894.9, 1876.1), (1898.5, 1874.0), (1901.5, 1871.5), (1903.8, 1870.5),
            (1908.5, 1863.0), (1909.5, 1861.6), (1911.0, 1860.6), (1912.7, 1860.0),
            (1914.4, 1860.0), (1916.1, 1860.4), (1923.8, 1863.8), (1927.8, 1865.2),
            (1946.8, 1876.1), (1948.7, 1877.7), (1949.9, 1879.7), (1950.6, 1881.9),
            (1950.5, 1884.3), (1949.6, 1886.6), (1947.2, 1893.3), (1946.9, 1894.1),
            (1947.0, 1895.7), (1947.5, 1896.4), (1948.1, 1896.9), (1962.6, 1905.3),
        ],
    }, {
        "box": (2000, 1820, 2240, 1885),
        "path": [
            (2009.7, 1887.0), (2009.8, 1870.2), (2010.0, 1869.2), (2010.5, 1868.3),
            (2011.2, 1867.6), (2012.1, 1867.1), (2013.1, 1866.9), (2046.4, 1866.9),
            (2067.4, 1863.9), (2078.9, 1863.9), (2080.7, 1864.1), (2082.6, 1864.8),
            (2084.4, 1865.8), (2085.9, 1867.1), (2087.0, 1868.6), (2094.5, 1882.1),
            (2095.6, 1883.6), (2097.1, 1884.9), (2098.9, 1885.9), (2100.7, 1886.6),
            (2102.6, 1886.8), (2172.6, 1886.9),
        ],
    }],
    ("gtfs_bus", "110"): {
        "box": (1730, 2240, 1810, 2292),
        "path": [
            (1735.0, 2253.3), (1746.6, 2253.3), (1749.8, 2254.4), (1751.8, 2257.1),
            (1752.1, 2258.8), (1752.1, 2280.0), (1752.5, 2282.4), (1753.6, 2284.5),
            (1755.3, 2286.2), (1757.4, 2287.3), (1759.8, 2287.7), (1787.5, 2287.6),
            (1789.2, 2287.4), (1790.7, 2286.6), (1791.9, 2285.4), (1792.7, 2283.9),
            (1793.0, 2282.2), (1793.0, 2260.6), (1793.3, 2258.9), (1794.0, 2257.4),
            (1795.2, 2256.2), (1796.7, 2255.4), (1798.4, 2255.1), (1810.0, 2255.1),
        ],
    },
    ("gtfs_bus", "127"): {
        "shape_ids": ("1270041_JUNE26", "1270043_JUNE26"),
        "box": (2160, 2660, 2205, 2706),
        "path": [
            (2152.0, 2656.0), (2182.2, 2656.0), (2182.9, 2656.0), (2183.4, 2656.3),
            (2183.9, 2656.7), (2184.2, 2657.2), (2184.4, 2657.8), (2184.4, 2687.7),
            (2184.5, 2688.3), (2184.8, 2688.8), (2185.2, 2689.3), (2185.7, 2689.6),
            (2186.6, 2689.8), (2194.0, 2689.8),
        ],
    },
    ("gtfs_bus", "232"): {
        "box": (1560, 3185, 1606, 3195),
        "path": [
            (1556.5, 3135.5), (1573.0, 3135.5), (1576.0, 3140.0), (1592.3, 3140.0),
            (1593.7, 3140.4), (1594.8, 3141.2), (1595.7, 3142.2), (1596.3, 3143.4),
            (1596.5, 3144.8), (1596.5, 3195.5),
        ],
    },
    ("gtfs_bus", "93"): {
        "box": (1695, 1566, 1746, 1668),
        "path": [
            (1694.4, 1610.1), (1695.9, 1612.7), (1697.4, 1615.3), (1698.9, 1617.9),
            (1700.4, 1620.5), (1701.9, 1623.1), (1703.4, 1625.7), (1704.9, 1628.3),
            (1720.2, 1654.8), (1721.5, 1657.6), (1722.8, 1660.3), (1724.1, 1663.0),
            (1724.9, 1664.6), (1725.3, 1665.5), (1725.4, 1666.7), (1725.3, 1668.5),
            (1725.0, 1669.6), (1724.6, 1670.6), (1723.0, 1673.1), (1707.4, 1698.7),
            (1706.0, 1700.0), (1705.5, 1701.8), (1705.0, 1703.0), (1704.8, 1704.5),
            (1705.0, 1705.9), (1705.5, 1706.8), (1706.1, 1707.4), (1708.6, 1709.1),
            (1711.0, 1710.8), (1713.6, 1711.8), (1715.5, 1713.2),
        ],
    },
    ("gtfs_bus", "152"): {
        "shape_ids": ("1520168_JUNE26", "1520170_JUNE26", "1520171_JUNE26"),
        "box": (225, 1138, 272, 1215),
        "path": [
            (320.7, 1188.5), (320.7, 1234.0), (320.4, 1235.6), (319.8, 1236.9),
            (318.8, 1238.1), (317.5, 1238.9), (316.1, 1239.3), (315.1, 1239.4),
            (286.0, 1239.4), (284.5, 1239.2), (283.1, 1238.5), (281.9, 1237.5),
            (281.1, 1236.3), (280.7, 1234.8), (280.6, 1233.6),
        ],
    },
    ("gtfs_bus", "222"): {
        "box": (1338, 1322, 1380, 1420),
        "path": [
            (1386.4, 1385.5), (1386.4, 1414.9), (1386.5, 1415.7), (1386.9, 1418.6),
            (1387.7, 1421.6), (1388.8, 1424.3), (1390.1, 1426.5), (1391.7, 1429.1),
            (1407.0, 1454.9), (1407.8, 1456.3), (1408.5, 1457.9), (1409.1, 1459.5),
            (1409.6, 1461.0), (1409.8, 1462.7), (1409.5, 1464.1), (1409.0, 1464.9),
            (1408.3, 1465.4), (1407.4, 1465.8), (1406.4, 1466.0), (1397.0, 1466.0),
        ],
    },
    ("gtfs_bus", "167"): [{
        "box": (1040, 1250, 1095, 1387),
        "exact": True,
        "path": [
            (1116.7, 1320.0), (1116.7, 1339.7), (1116.4, 1341.4), (1115.6, 1342.9),
            (1114.5, 1344.1), (1113.0, 1344.9), (1111.3, 1345.2), (1106.4, 1345.2),
            (1104.7, 1345.4), (1103.2, 1346.2), (1102.0, 1347.4), (1101.3, 1348.9),
            (1101.0, 1350.6), (1101.0, 1364.4), (1111.5, 1364.5), (1113.2, 1364.8),
            (1114.7, 1365.6), (1115.9, 1366.7), (1116.7, 1368.2), (1116.9, 1370.0),
            (1116.9, 1461.5),
        ],
    }, {
        "shape_ids": ("1670108_JUNE26", "1670110_JUNE26", "1670112_JUNE26",
                      "1670113_JUNE26"),
        "box": (1085, 1388, 1130, 1470),
        "exact": True,
        "path": [
            (1116.9, 1466.0), (1116.9, 1473.9), (1117.2, 1475.5), (1118.3, 1477.5),
            (1120.1, 1478.9), (1122.4, 1479.4), (1157.7, 1479.4), (1159.2, 1479.9),
            (1161.0, 1481.3), (1161.8, 1482.5), (1162.3, 1484.0), (1162.3, 1502.0),
            (1161.5, 1504.1), (1159.9, 1505.7), (1158.5, 1506.4), (1156.9, 1506.6),
            (1122.4, 1506.6),
        ],
    }, {
        "shape_ids": ("1670109_JUNE26", "1670111_JUNE26", "1670114_JUNE26",
                      "1670115_JUNE26"),
        "box": (1085, 1438, 1095, 1470),
        "exact": True,
        "path": [
            (1122.4, 1506.6), (1120.1, 1506.1), (1118.2, 1504.7), (1117.1, 1502.7),
            (1116.9, 1500.8),
        ],
    }, {
        "box": (350, 915, 455, 1000),
        "path": [
            (483.7, 1034.0), (483.7, 1011.7), (483.4, 1009.9), (482.6, 1008.4),
            (481.4, 1007.3), (480.0, 1006.5), (478.2, 1006.3), (446.7, 1006.4),
            (445.0, 1006.7), (443.5, 1007.4), (442.3, 1008.6), (441.6, 1010.1),
            (441.3, 1011.8), (441.3, 1021.8),
        ],
    }, {
        "shape_ids": ("1670108_JUNE26", "1670109_JUNE26", "1670111_JUNE26",
                      "1670114_JUNE26", "1670115_JUNE26"),
        "box": (978.5, 1009.6, 1007.0, 1058.8),
        "path": [
            (1025.2, 1085.2), (1054.6, 1102.7), (1057.4, 1106.0),
            (1058.6, 1109.9), (1058.5, 1121.1), (1057.3, 1123.4),
            (1055.2, 1124.9), (1053.5, 1125.3), (1035.9, 1125.4),
        ],
    }],
    ("gtfs_bus", "164"): [{
        "shape_ids": ("1640069_JUNE26",),
        "box": (180, 1270, 277, 1290),
        "path": [
            (281.0, 1312.6), (273.3, 1312.6), (271.7, 1312.4), (270.3, 1311.7),
            (269.2, 1310.7), (268.3, 1309.4), (267.9, 1307.9), (267.8, 1307.1),
            (267.8, 1276.5), (267.2, 1275.1), (265.8, 1274.5), (236.3, 1274.5),
            (234.7, 1274.7), (233.4, 1275.3), (232.2, 1276.3), (231.4, 1277.6),
            (230.9, 1279.1), (230.9, 1300.0),
        ],
    }, {
        "exact": True,
        "box": (1435, 1240, 1515, 1300),
        "path": [
            (1440.0, 1312.6), (1448.3, 1312.6), (1449.9, 1312.8), (1451.3, 1313.5),
            (1452.4, 1314.5), (1453.3, 1315.7), (1453.7, 1317.2), (1453.8, 1318.0),
            (1453.8, 1358.1), (1454.6, 1360.3), (1457.0, 1359.3), (1501.2, 1333.9),
            (1503.5, 1332.6), (1505.0, 1332.3), (1506.5, 1332.4), (1508.0, 1332.9),
            (1509.3, 1334.1), (1509.4, 1335.7), (1509.1, 1337.3), (1508.4, 1338.8),
            (1507.2, 1340.0), (1506.5, 1340.4), (1500.5, 1343.9),
        ],
    }],
    ("gtfs_bus", "212"): {
        "box": (1325, 2400, 1375, 2510),
        "path": [
            (1321.4, 2445.0), (1321.4, 2452.0), (1322.2, 2453.3), (1324.0, 2453.7),
            (1363.8, 2453.7), (1366.8, 2453.9), (1368.5, 2454.8), (1369.3, 2456.5),
            (1369.3, 2479.6), (1369.1, 2480.5), (1368.7, 2481.4), (1368.3, 2482.2),
            (1367.8, 2482.9), (1367.1, 2483.5), (1366.4, 2484.1), (1365.6, 2484.5),
            (1364.7, 2484.8), (1363.8, 2485.1), (1343.0, 2485.1),
        ],
    },
    ("gtfs_bus", "180"): [{
        "box": (1690, 1425, 1747, 1493),
        "path": [(1696.0, 1475.6), (1744.0, 1475.6)],
    }, {
        "shape_ids": ("1800274_JUNE26",),
        "box": (2205, 1430, 2250, 1460),
        "path": [(2206.0, 1434.2), (2230.0, 1434.2)],
    }, {
        "shape_ids": ("1800277_JUNE26", "1800278_JUNE26"),
        "box": (2205, 1430, 2250, 1460),
        "path": [
            (2230.0, 1434.2), (2239.6, 1433.6), (2240.5, 1433.7), (2241.4, 1434.1),
            (2242.1, 1434.7), (2242.6, 1435.4), (2242.9, 1436.8), (2242.9, 1467.3),
            (2242.7, 1468.3), (2242.3, 1469.1), (2241.7, 1469.8), (2241.0, 1470.3),
            (2240.1, 1470.5), (2239.6, 1470.6), (2215.1, 1470.6), (2214.1, 1470.4),
            (2213.3, 1470.1), (2212.6, 1469.5), (2212.1, 1468.7), (2211.8, 1467.8),
            (2211.8, 1436.0), (2211.2, 1434.8), (2210.0, 1434.2), (2206.0, 1434.2),
        ],
    }, {
        "box": (1967.8, 1453.0, 2033.6, 1476.5),
        "path": [(1964.9, 1470.0), (2022.9, 1436.4), (2025.1, 1435.4)],
    }],
    ("gtfs_bus", "205"): {
        "box": (1778, 2705, 1845, 2785),
        "path": [
            (1784.7, 2706.0), (1784.7, 2745.0), (1785.5, 2744.2), (1786.2, 2743.6),
            (1787.1, 2743.2), (1788.0, 2743.1), (1838.0, 2743.1), (1788.0, 2743.1),
            (1787.1, 2743.2), (1786.2, 2743.6), (1785.5, 2744.2), (1784.7, 2745.0),
            (1784.7, 2760.0),
        ],
    },
    ("gtfs_bus", "60"): {
        "shape_ids": ("600183_JUNE26", "600188_JUNE26", "600189_JUNE26", "600190_JUNE26"),
        "box": (1820, 2700, 1960, 2800),
        "path": [
            (1898.7, 2700.0), (1898.7, 2737.5), (1898.6, 2739.1), (1898.2, 2740.6),
            (1897.7, 2742.0), (1896.9, 2743.4), (1896.0, 2744.6), (1894.9, 2745.7),
            (1893.7, 2746.6), (1892.4, 2747.3), (1890.9, 2747.9), (1889.4, 2748.3),
            (1887.8, 2748.4), (1848.3, 2748.4),
        ],
    },
    ("gtfs_bus", "237"): {
        "box": (735, 793, 815, 860),
        "path": [
            (785.0, 912.0), (784.6, 905.0), (784.6, 898.0), (785.4, 896.2),
            (788.0, 895.6), (800.0, 895.6), (820.0, 895.6), (840.0, 895.6),
            (851.0, 895.8), (853.0, 896.6), (853.6, 899.0), (853.6, 906.0),
            (853.7, 914.0), (853.8, 922.7),
        ],
    },
    ("gtfs_bus", "224"): [{
        "box": (1000, 856.0, 1200, 1035),
        "path": [
            (1256.2, 1031.0), (1256.2, 1024.8), (1255.9, 1022.2),
            (1254.9, 1019.9), (1253.4, 1017.9), (1251.4, 1016.4),
            (1083.3, 919.3),
        ],
    }, {
        "shape_ids": ("2240270_JUNE26", "2240272_JUNE26", "2240274_JUNE26",
                      "2240277_JUNE26"),
        "box": (930, 737.5, 1100, 856.0),
        "path": [(1083.3, 919.3), (979.3, 859.3)],
    }, {
        "shape_ids": ("2240271_JUNE26", "2240273_JUNE26", "2240275_JUNE26"),
        "box": (930, 715, 1100, 856.0),
        "path": [(1083.3, 919.3), (968.0, 852.8)],
    }, {
        "shape_ids": ("2240270_JUNE26", "2240272_JUNE26", "2240274_JUNE26",
                      "2240277_JUNE26"),
        "box": (840, 645, 1000, 737.5),
        "path": [
            (979.3, 859.3), (968.0, 852.8), (910.3, 819.8), (907.4, 817.3),
            (905.8, 813.9), (905.5, 810.1),
        ],
    }, {
        "box": (840, 540, 905, 645),
        "path": [
            (905.5, 810.1), (906.8, 806.4), (914.5, 793.8), (919.1, 786.3),
            (923.1, 779.7), (926.3, 774.6), (928.0, 771.9), (929.0, 770.8),
            (930.3, 769.9), (931.7, 769.4),
        ],
    }, {
        "shape_ids": ("2240270_JUNE26", "2240277_JUNE26"),
        "box": (905, 540, 1000, 645),
        "path": [
            (931.7, 769.4), (933.2, 769.2), (965.1, 769.2), (966.6, 769.0),
            (967.9, 768.4), (969.0, 767.4), (969.7, 766.1), (978.9, 744.5),
            (979.1, 743.2), (979.2, 732.9), (978.9, 731.2), (977.9, 729.9),
            (976.6, 728.9), (974.9, 728.6), (967.2, 728.6), (965.5, 728.9),
            (964.1, 729.9), (963.2, 731.2), (962.8, 732.9),
        ],
    }, {
        "shape_ids": ("2240272_JUNE26", "2240274_JUNE26"),
        "box": (905, 540, 1000, 645),
        "path": [
            (962.8, 732.9), (962.8, 743.2), (963.2, 744.9), (964.1, 746.3),
            (965.5, 747.2), (967.2, 747.5), (974.8, 747.5), (976.5, 747.2),
            (977.9, 746.3), (978.8, 744.9), (969.7, 766.1), (969.0, 767.4),
            (967.9, 768.4), (966.6, 769.0), (965.1, 769.2), (933.2, 769.2),
            (931.7, 769.4),
        ],
    }, {
        "shape_ids": ("2240270_JUNE26", "2240271_JUNE26", "2240272_JUNE26",
                      "2240273_JUNE26"),
        "box": (1278.3, 1427.6, 1295.7, 1479.5),
        "path": [(1328.5, 1437.9), (1347.7, 1471.0)],
    }, {
        "shape_ids": ("2240274_JUNE26", "2240275_JUNE26", "2240277_JUNE26"),
        "box": (1278.3, 1427.6, 1295.7, 1484.0),
        "path": [(1328.5, 1437.9), (1351.8, 1478.1)],
    }],
    ("gtfs_bus", "234"): [{
        "shape_ids": ("2340080_JUNE26", "2340081_JUNE26", "2340084_JUNE26"),
        "box": (970, 590, 1140, 793),
        "path": [
            (1012.2, 844.6), (1023.9, 824.1), (1024.3, 823.3), (1024.5, 822.6),
            (1024.6, 821.8), (1024.6, 821.1), (1024.5, 820.3), (1024.3, 819.6),
            (1024.0, 818.9), (1023.6, 818.2), (1023.1, 817.6), (1022.5, 817.1),
            (1021.9, 816.7), (984.1, 795.8), (983.4, 795.4), (982.8, 794.8),
            (982.3, 794.3), (981.9, 793.6), (981.6, 792.9), (981.4, 792.2),
            (981.4, 791.5), (981.4, 790.7), (981.5, 790.0), (981.8, 789.2),
            (982.1, 788.5), (990.0, 775.9), (990.4, 775.2), (991.0, 774.6),
            (991.6, 774.1), (992.3, 773.7), (993.1, 773.3), (993.9, 773.1),
            (994.7, 772.9), (995.5, 772.8), (996.3, 772.8), (997.1, 773.0),
            (997.8, 773.1), (998.2, 773.1), (998.6, 773.1), (999.0, 773.0),
            (999.4, 772.8), (999.8, 772.6), (1000.1, 772.4), (1000.4, 772.1),
            (1000.7, 771.8), (1000.9, 771.5), (1019.7, 738.9), (1020.2, 738.2),
            (1020.7, 737.6), (1021.3, 737.2), (1022.0, 736.8), (1022.7, 736.5),
            (1023.4, 736.3), (1024.2, 736.2), (1024.9, 736.2), (1025.7, 736.3),
            (1026.5, 736.5), (1027.2, 736.9), (1064.5, 758.4),
        ],
    }, {
        "shape_ids": ("2340083_JUNE26",),
        "box": (970, 590, 1140, 793),
        "path": [
            (1012.2, 844.6), (1023.9, 824.1), (1024.3, 823.3), (1024.5, 822.6),
            (1024.6, 821.8), (1024.6, 821.1), (1024.5, 820.3), (1024.3, 819.6),
            (1024.0, 818.9), (1023.6, 818.2), (1023.1, 817.6), (1022.5, 817.1),
            (1021.9, 816.7), (984.1, 795.8), (983.4, 795.4), (982.8, 794.8),
            (982.3, 794.3), (981.9, 793.6), (981.6, 792.9), (981.4, 792.2),
            (981.4, 791.5), (981.4, 790.7), (981.5, 790.0), (981.8, 789.2),
            (982.1, 788.5), (990.0, 775.9), (990.4, 775.2), (991.0, 774.6),
            (991.6, 774.1), (992.3, 773.7), (993.1, 773.3), (993.9, 773.1),
            (994.7, 772.9), (995.5, 772.8), (996.3, 772.8), (997.1, 773.0),
            (997.8, 773.1), (998.2, 773.1), (998.6, 773.1), (999.0, 773.0),
            (999.4, 772.8), (999.8, 772.6), (1000.1, 772.4), (1000.4, 772.1),
            (1000.7, 771.8), (1000.9, 771.5),
        ],
    }],
    ("gtfs_bus", "92"): [{
        "box": (930, 685, 1090, 790),
        "path": [
            (1026.4, 833.2), (998.9, 817.1), (996.9, 816.5), (994.8, 816.6),
            (993.0, 817.6), (991.6, 819.2), (973.4, 850.7),
        ],
    }, {
        "shape_ids": ("920299_JUNE26", "920300_JUNE26", "920303_JUNE26",
                      "920304_JUNE26", "920305_JUNE26", "920308_JUNE26"),
        "box": (1478, 1255, 1592, 1336),
        "path": [
            (1460.0, 1238.2), (1462.6, 1239.8), (1503.5, 1263.4),
            (1508.0, 1266.3), (1512.6, 1269.7), (1517.1, 1273.4),
            (1521.3, 1277.3), (1525.1, 1281.3), (1528.3, 1285.1),
            (1530.7, 1288.7), (1541.8, 1308.0), (1542.1, 1308.7),
            (1542.3, 1309.4), (1542.2, 1310.1), (1542.1, 1310.8),
            (1541.7, 1311.5), (1541.2, 1312.0), (1540.6, 1312.5),
            (1510.8, 1329.8), (1510.2, 1330.3), (1509.7, 1330.9),
            (1509.4, 1331.5), (1509.2, 1332.2), (1509.2, 1332.9),
            (1509.3, 1333.6), (1509.6, 1334.3), (1514.5, 1342.7),
            (1514.9, 1343.3), (1515.5, 1343.8), (1516.1, 1344.1),
            (1516.8, 1344.3), (1517.5, 1344.3), (1518.2, 1344.2),
            (1518.9, 1343.9), (1542.5, 1330.1), (1549.3, 1326.2),
            (1550.9, 1325.6), (1552.0, 1326.0), (1552.9, 1327.2),
            (1557.3, 1335.7), (1559.0, 1338.6),
        ],
    }, {
        "shape_ids": ("920224_JUNE26", "920225_JUNE26"),   # Olive/San Fernando short turns
        "box": (1478, 1255, 1592, 1336),
        "path": [
            (1495.1, 1258.6), (1503.5, 1263.4), (1508.0, 1266.3),
            (1512.6, 1269.7), (1517.1, 1273.4), (1521.3, 1277.3),
            (1525.1, 1281.3), (1528.3, 1285.1), (1530.7, 1288.7),
            (1541.8, 1308.0), (1542.1, 1308.7), (1542.3, 1309.4),
            (1542.2, 1310.1), (1542.1, 1310.8), (1541.7, 1311.5),
            (1541.2, 1312.0), (1540.6, 1312.5), (1510.8, 1329.8),
            (1510.2, 1330.3), (1509.7, 1330.9), (1509.4, 1331.5),
            (1509.2, 1332.2), (1509.2, 1332.9), (1509.3, 1333.6),
            (1509.6, 1334.3), (1514.5, 1342.7), (1514.9, 1343.3),
            (1515.5, 1343.8), (1516.1, 1344.1), (1516.8, 1344.3),
            (1517.5, 1344.3),
        ],
    }, {
        "shape_ids": ("920301_JUNE26", "920302_JUNE26",   # IKEA workings
                      "920306_JUNE26", "920307_JUNE26"),
        "box": (1478, 1255, 1606, 1347),
        "path": [
            (1516.8, 1344.3), (1517.5, 1344.3), (1518.2, 1344.2),
            (1518.9, 1343.9), (1542.5, 1330.1), (1549.3, 1326.2),
            (1550.9, 1325.6), (1552.0, 1326.0), (1552.9, 1327.2),
            (1557.3, 1335.7), (1568.1, 1354.5),
        ],
    }],
    ("gtfs_bus", "134"): {
        "box": (674, 2040, 812, 2135),
        "path": [
            (660.2, 2055.6), (715.5, 2150.8), (716.6, 2152.2), (718.0, 2153.1),
            (719.6, 2153.7), (721.2, 2153.8), (722.9, 2153.4), (723.7, 2153.0),
            (732.3, 2148.2), (709.9, 2108.3), (709.1, 2104.4), (709.8, 2101.6),
            (711.0, 2100.0), (712.5, 2098.8), (715.3, 2097.2), (722.2, 2093.3),
            (743.0, 2081.5),
        ],
    },
    ("gtfs_bus", "761"): {
        "box": (930, 1786, 1002, 1861),
        "path": [
            (930, 1744), (985, 1744), (1010, 1744), (1022, 1745), (1030, 1750),
            (1035, 1755), (1038, 1765), (1038, 1778), (1037, 1789), (1035, 1795),
            (1029, 1800), (1019, 1804), (1010, 1806), (1003, 1808), (1001, 1816),
            (1001, 1830), (1001, 1845), (1001, 1858),
        ],
    },
    ("gtfs_bus", "125"): [{
        "box": (1150, 2615, 1214.5, 2660),
        "path": [
            (1157.5, 2603.0), (1148.6, 2603.0), (1147.2, 2604.3), (1147.2, 2618.8),
            (1148.0, 2619.6), (1169.8, 2619.6), (1171.4, 2619.2), (1172.6, 2618.2),
            (1173.3, 2616.8), (1173.4, 2611.4), (1173.9, 2609.6), (1175.0, 2608.1),
            (1176.7, 2607.3), (1177.7, 2607.2), (1197.8, 2607.3), (1199.8, 2608.1),
            (1201.0, 2610.6), (1201.0, 2618.9), (1201.4, 2620.4), (1202.9, 2621.9),
            (1204.3, 2622.2), (1215.0, 2622.2),
        ],
    }, {
        "exact": True,
        "box": (1790, 2540, 2290, 2680),
        "path": [
            (1805.60, 2622.20), (1855.60, 2622.20), (1858.80, 2625.50),
            (1858.80, 2652.70), (1862.10, 2656.00), (1872.70, 2656.00),
            (1876.00, 2652.70), (1876.30, 2625.40), (1879.60, 2622.10),
            (2248.50, 2622.10), (2251.80, 2618.90), (2251.40, 2559.70),
            (2254.70, 2556.50), (2283.20, 2556.50),
        ],
    }],
    ("gtfs_bus", "662"): [{
        "shape_ids": ("6620014_JUNE26",),
        "pass": -1,
        "box": (2111, 1220, 2195, 1480),
        "path": [
            (2094.0, 1351.2), (2174.8, 1351.2), (2175.9, 1351.4), (2176.8, 1351.8),
            (2177.5, 1352.6), (2177.9, 1353.5), (2178.1, 1354.5), (2178.1, 1428.8),
            (2177.9, 1429.8), (2177.5, 1430.7), (2176.8, 1431.4), (2175.9, 1431.9),
            (2174.8, 1432.1), (2135.0, 1434.1), (2133.3, 1434.4), (2131.8, 1435.2),
            (2130.6, 1436.3), (2129.8, 1437.8), (2129.6, 1439.6), (2129.6, 1466.7),
            (2129.8, 1468.4), (2130.6, 1469.9), (2131.8, 1471.1), (2133.3, 1471.8),
            (2135.0, 1472.1), (2198.5, 1472.1), (2199.6, 1471.9), (2200.5, 1471.5),
            (2201.2, 1470.7), (2201.6, 1469.9), (2201.8, 1468.8), (2201.8, 1304.0),
            (2200.0, 1302.2), (2198.8, 1301.9), (2139.7, 1264.4), (2138.7, 1263.6),
            (2137.9, 1262.6), (2137.4, 1261.5), (2137.0, 1260.3), (2137.0, 1259.1),
            (2137.2, 1257.9), (2137.6, 1256.7), (2140.6, 1250.9), (2141.0, 1249.9),
            (2141.1, 1249.0), (2141.0, 1248.0), (2140.8, 1247.1), (2140.3, 1246.2),
            (2139.7, 1245.5), (2138.6, 1244.7), (2132.6, 1241.0), (2128.1, 1238.3),
        ],
    }, {
        "shape_ids": ("6620013_JUNE26",),
        "box": (2114, 1244, 2195, 1480),
        "path": [
            (2179.5, 1270.0), (2199.0, 1282.1), (2199.7, 1282.6), (2200.3, 1283.2),
            (2200.8, 1283.9), (2201.2, 1284.7), (2201.5, 1285.5), (2201.7, 1286.3),
            (2201.8, 1287.1), (2201.8, 1468.8), (2201.6, 1469.9), (2201.2, 1470.7),
            (2200.5, 1471.5), (2199.6, 1471.9), (2198.5, 1472.1), (2135.0, 1472.1),
            (2133.3, 1471.8), (2131.8, 1471.1), (2130.6, 1469.9), (2129.8, 1468.4),
            (2129.6, 1466.7), (2129.6, 1439.6), (2129.8, 1437.8), (2130.6, 1436.3),
            (2131.8, 1435.2), (2133.3, 1434.4), (2135.0, 1434.1), (2174.8, 1432.1),
            (2175.9, 1431.9), (2176.8, 1431.4), (2177.5, 1430.7), (2177.9, 1429.8),
            (2178.1, 1428.8), (2178.1, 1354.5), (2177.9, 1353.5), (2177.5, 1352.6),
            (2176.8, 1351.8), (2175.9, 1351.4), (2174.8, 1351.2), (2094.0, 1351.2),
        ],
    }],
    ("longbeach", "112"): {
        "shape_ids": ("1120058",),
        "box": (2145, 3066, 2190, 3180),
        "path": [
            (2181.5, 3058.8), (2181.5, 3067.0), (2181.2, 3069.0), (2180.2, 3070.8),
            (2178.8, 3072.2), (2177.0, 3073.2), (2174.9, 3073.5), (2168.4, 3073.5),
            (2166.3, 3073.8), (2164.5, 3074.8), (2163.1, 3076.2), (2162.2, 3078.0),
            (2161.8, 3080.0), (2161.8, 3168.5),
        ],
    },
    ("beachcities", "4819"): [{
        "shape_ids": ("20881",),
        "exact": True,
        "forward": True,
        "box": (1263, 2742, 1340, 2832),
        "waypoints": [((1318.0, 2815.6), (1302.2, 2761.9))],
        "path": [
            (1229.3, 2831.0), (1229.1, 2824.2), (1230.5, 2822.8), (1235.8, 2822.8), (1237.2, 2821.4),
            (1237.2, 2767.8), (1243.1, 2761.9), (1302.2, 2761.9), (1248.1, 2761.9), (1242.3, 2756.0),
            (1242.3, 2737.5),
        ],
    }, {
        "shape_ids": ("20883",),
        "exact": True,
        "forward": True,
        "box": (1263, 2742, 1340, 2832),
        "waypoints": [((1318.0, 2815.6), (1302.2, 2761.9))],
        "path": [
            (1242.3, 2729.0), (1242.3, 2756.0), (1248.1, 2761.9), (1302.2, 2761.9), (1243.1, 2761.9),
            (1237.2, 2767.8), (1237.2, 2778.5),
        ],
    }, {
        "shape_ids": ("20883", "14362"),
        "box": (1240, 2790, 1262, 2878),
        "path": [
            (1217.50, 2856.39), (1224.67, 2852.20), (1224.86, 2852.06),
            (1225.02, 2851.90), (1225.13, 2851.71), (1225.21, 2851.51),
            (1225.25, 2851.29), (1225.25, 2851.08), (1225.21, 2850.86),
            (1225.13, 2850.66), (1225.01, 2850.47), (1224.86, 2850.31),
            (1224.66, 2850.17), (1219.59, 2847.24), (1216.99, 2845.74),
            (1216.71, 2845.54), (1216.48, 2845.29), (1216.31, 2845.02),
            (1216.20, 2844.73), (1216.14, 2844.42), (1216.14, 2844.11),
            (1216.20, 2843.80), (1216.31, 2843.50), (1216.48, 2843.23),
            (1216.71, 2842.99), (1216.99, 2842.78), (1222.87, 2839.39),
            (1228.06, 2836.39), (1228.39, 2836.16), (1228.66, 2835.87),
            (1228.88, 2835.54), (1229.02, 2835.17), (1229.10, 2834.78),
            (1229.11, 2834.58), (1229.11, 2824.18), (1229.17, 2823.78),
            (1229.33, 2823.42), (1229.59, 2823.12), (1229.92, 2822.91),
            (1230.31, 2822.79), (1230.52, 2822.78), (1235.79, 2822.78),
            (1236.20, 2822.72), (1236.55, 2822.55), (1236.85, 2822.29),
            (1237.07, 2821.96), (1237.18, 2821.58), (1237.20, 2821.37),
            (1237.20, 2779.00),
        ],
    }, {
        "shape_ids": ("20881",),
        "box": (1250, 2805, 1262, 2867),
        "path": [
            (1220.50, 2854.63), (1224.67, 2852.20), (1224.86, 2852.06),
            (1225.02, 2851.90), (1225.13, 2851.71), (1225.21, 2851.51),
            (1225.25, 2851.29), (1225.25, 2851.08), (1225.21, 2850.86),
            (1225.13, 2850.66), (1225.01, 2850.47), (1224.86, 2850.31),
            (1224.66, 2850.17), (1219.59, 2847.24), (1216.99, 2845.74),
            (1216.71, 2845.54), (1216.48, 2845.29), (1216.31, 2845.02),
            (1216.20, 2844.73), (1216.14, 2844.42), (1216.14, 2844.11),
            (1216.20, 2843.80), (1216.31, 2843.50), (1216.48, 2843.23),
            (1216.71, 2842.99), (1216.99, 2842.78), (1222.87, 2839.39),
            (1226.76, 2837.14),
        ],
    }],
    ("beachcities", "4815"): [{
        "shape_ids": ("27992",),
        "exact": True,
        "box": (1076, 2650, 1095, 2671),
        "path": [(1082.0, 2622.0), (1038.7, 2622.0), (1033.6, 2623.1), (1029.7, 2626.0), (1027.3, 2630.2),
                 (1026.7, 2635.0), (1028.3, 2640.0), (1031.5, 2645.6)],
    }, {
        "shape_ids": ("27968",),
        "exact": True,
        "box": (1140, 2560, 1216, 2662),
        "waypoints": [((1213.5, 2640.2), (1183.2, 2609.6))],
        "path": [
            (1125.5, 2621.9), (1151.5, 2621.9), (1170.3, 2621.9), (1172.0, 2621.6),
            (1173.6, 2620.8), (1174.8, 2619.6), (1175.6, 2618.1), (1175.9, 2616.3),
            (1175.9, 2611.4), (1176.0, 2610.8), (1176.2, 2610.3), (1176.6, 2609.9),
            (1177.1, 2609.6), (1177.7, 2609.6), (1183.2, 2609.6), (1177.7, 2609.6),
            (1177.1, 2609.6), (1176.6, 2609.9), (1176.2, 2610.3), (1176.0, 2610.8),
            (1175.9, 2611.4), (1175.9, 2616.3), (1175.6, 2618.1), (1174.8, 2619.6),
            (1173.6, 2620.8), (1172.0, 2621.6), (1170.3, 2621.9), (1151.5, 2621.9),
            (1147.4, 2621.9), (1146.6, 2621.8), (1145.8, 2621.4), (1145.2, 2620.8),
            (1144.9, 2620.1), (1144.7, 2619.2), (1144.7, 2604.2), (1144.9, 2603.0),
            (1145.4, 2602.0), (1146.3, 2601.1), (1147.3, 2600.6), (1148.5, 2600.4),
            (1169.0, 2600.4), (1170.9, 2600.1), (1172.6, 2599.2), (1174.0, 2597.9),
            (1174.9, 2596.2), (1175.2, 2594.2), (1175.2, 2573.4), (1174.9, 2571.5),
            (1174.0, 2569.8), (1172.6, 2568.4), (1170.9, 2567.5), (1169.0, 2567.2),
            (1146.0, 2567.2), (1144.0, 2566.9), (1142.3, 2566.0), (1141.0, 2564.7),
            (1140.1, 2563.0), (1139.8, 2561.0), (1139.8, 2550.6), (1139.5, 2548.6),
            (1138.6, 2546.9), (1137.2, 2545.6), (1135.5, 2544.7), (1133.6, 2544.4),
            (1107.5, 2544.4),
        ],
    }, {
        "shape_ids": ("27992",),
        "exact": True,
        "box": (1140, 2560, 1216, 2662),
        "waypoints": [((1213.5, 2640.2), (1183.2, 2609.6))],
        "path": [
            (1106.5, 2544.4), (1133.6, 2544.4), (1135.5, 2544.7), (1137.2, 2545.6),
            (1138.6, 2546.9), (1139.5, 2548.6), (1139.8, 2550.6), (1139.8, 2561.0),
            (1140.1, 2563.0), (1141.0, 2564.7), (1142.3, 2566.0), (1144.0, 2566.9),
            (1146.0, 2567.2), (1169.0, 2567.2), (1170.9, 2567.5), (1172.6, 2568.4),
            (1174.0, 2569.8), (1174.9, 2571.5), (1175.2, 2573.4), (1175.2, 2594.2),
            (1174.9, 2596.2), (1174.0, 2597.9), (1172.6, 2599.2), (1170.9, 2600.1),
            (1169.0, 2600.4), (1148.5, 2600.4), (1147.3, 2600.6), (1146.3, 2601.1),
            (1145.4, 2602.0), (1144.9, 2603.0), (1144.7, 2604.2), (1144.7, 2619.2),
            (1144.9, 2620.1), (1145.2, 2620.8), (1145.8, 2621.4), (1146.6, 2621.8),
            (1147.4, 2621.9), (1151.5, 2621.9), (1170.3, 2621.9), (1172.0, 2621.6),
            (1173.6, 2620.8), (1174.8, 2619.6), (1175.6, 2618.1), (1175.9, 2616.3),
            (1175.9, 2611.4), (1176.0, 2610.8), (1176.2, 2610.3), (1176.6, 2609.9),
            (1177.1, 2609.6), (1177.7, 2609.6), (1183.2, 2609.6), (1177.7, 2609.6),
            (1177.1, 2609.6), (1176.6, 2609.9), (1176.2, 2610.3), (1176.0, 2610.8),
            (1175.9, 2611.4), (1175.9, 2616.3), (1175.6, 2618.1), (1174.8, 2619.6),
            (1173.6, 2620.8), (1172.0, 2621.6), (1170.3, 2621.9), (1151.5, 2621.9),
            (1120.0, 2621.9),
        ],
    }],
    ("foothill", "20188"): {
        "box": (3758, 1648, 3845, 1730),
        "path": [
            (3761, 1656), (3770, 1656), (3780, 1656), (3788, 1656),
            (3791, 1657), (3793.5, 1659), (3795, 1662), (3795.5, 1668),
            (3795.5, 1690), (3795.5, 1712), (3795.5, 1728), (3795, 1733),
            (3793, 1736.5), (3790, 1738), (3782, 1738), (3772, 1738),
            (3761, 1738),
        ],
    },
    ("foothill", "20270"): {
        "box": (2515, 1785, 2615, 1825),
        "path": [
            (2604.3, 1786.0), (2595.5, 1801.4), (2576.1, 1835.3),
            (2575.2, 1836.6), (2574.1, 1838.0), (2572.8, 1839.2),
            (2571.4, 1840.4), (2569.9, 1841.5), (2568.3, 1842.4),
            (2566.6, 1843.2), (2564.9, 1843.8), (2563.2, 1844.3),
            (2561.4, 1844.6), (2559.8, 1844.7), (2521.2, 1844.7),
        ],
    },
    ("foothill", "20178"): [{
        "exact": True,
        "box": (2521, 1781, 2648, 1851),
        "path": [
            (2651.7, 1800.0), (2617.7, 1859.2), (2617.5, 1859.6),
            (2617.2, 1860.1), (2616.9, 1860.6), (2616.5, 1861.3),
            (2616.0, 1862.1), (2615.5, 1863.0), (2614.9, 1863.8),
            (2614.1, 1864.3), (2613.2, 1864.7), (2612.1, 1864.9),
            (2611.0, 1864.8), (2609.8, 1864.5), (2608.7, 1864.0),
            (2602.1, 1860.2), (2597.5, 1857.6), (2580.0, 1847.4),
            (2578.7, 1846.8), (2577.3, 1846.2), (2575.8, 1845.7),
            (2574.2, 1845.3), (2572.7, 1845.0), (2571.2, 1844.8),
            (2569.8, 1844.7), (2521.2, 1844.7),
        ],
    }, {
        "shape_ids": ("22825_shp-v4E-a2",),
        "forward": True,
        "box": (2825.3, 1706.9, 2873.9, 1770.8),
        "path": [
            (2800.3, 1752.3), (2822.7, 1752.3), (2824.5, 1752.8),
            (2826.0, 1753.8), (2827.2, 1755.6), (2827.7, 1757.4),
            (2827.7, 1785.1), (2829.0, 1789.1), (2830.5, 1791.3),
            (2832.1, 1792.7), (2854.9, 1805.8),
        ],
    }, {
        "shape_ids": ("22834_shp-v4E-a2",),
        "forward": True,
        "box": (2813.2, 1706.8, 2881.2, 1777.9),
        "path": [
            (2854.9, 1805.8), (2832.1, 1792.7), (2830.5, 1791.3),
            (2829.0, 1789.1), (2827.7, 1785.1), (2827.7, 1757.4),
            (2827.2, 1755.6), (2826.0, 1753.8), (2824.5, 1752.8),
            (2822.7, 1752.3), (2800.3, 1752.3),
        ],
    }, {
        "shape_ids": ("22842_shp-v4E-a2",),
        "forward": True,
        "box": (2813.3, 1706.9, 2877.9, 1774.6),
        "path": [
            (2800.3, 1752.3), (2822.7, 1752.3), (2824.5, 1752.8),
            (2826.0, 1753.8), (2827.2, 1755.6), (2827.7, 1757.4),
            (2827.7, 1785.1), (2829.0, 1789.1), (2830.5, 1791.3),
            (2832.1, 1792.7), (2854.9, 1805.8),
        ],
    }, {
        "shape_ids": ("22850_shp-v4E-a2",),
        "forward": True,
        "box": (2797.6, 1706.8, 2875.8, 1772.7),
        "path": [
            (2854.9, 1805.8), (2832.1, 1792.7), (2830.5, 1791.3),
            (2829.0, 1789.1), (2827.7, 1785.1), (2827.7, 1757.4),
            (2827.2, 1755.6), (2826.0, 1753.8), (2824.5, 1752.8),
            (2822.7, 1752.3), (2800.3, 1752.3),
        ],
    }],
    ("foothill", "20194"): [{
        "box": (2521, 1799, 2675, 1891),
        "path": [
            (2665.0, 1896.5), (2597.5, 1857.6), (2580.0, 1847.4),
            (2578.7, 1846.8), (2577.3, 1846.2), (2575.8, 1845.7),
            (2574.2, 1845.3), (2572.7, 1845.0), (2571.2, 1844.8),
            (2569.8, 1844.7), (2521.2, 1844.7),
        ],
    }, {
        "shape_ids": ("22802_shp-v4E-a2", "22810_shp-v4E-a2", "22818_shp-v4E-a2",
                      "22851_shp-v4E-a2"),
        "exact": True,
        "box": (3262, 1930, 3330, 2005),
        "waypoints": [((3299.0, 1942.0), (3295.3, 1947.9))],
        "path": [
            (3274.4, 1994.9), (3273.2, 1992.7), (3272.4, 1990.4), (3272.3, 1988.0),
            (3272.9, 1985.8), (3274.2, 1983.8), (3276.1, 1982.2), (3295.8, 1971.0),
            (3301.2, 1967.8), (3302.4, 1966.8), (3303.1, 1965.6), (3303.5, 1964.2),
            (3303.4, 1962.7), (3302.8, 1961.3), (3295.3, 1947.9), (3302.8, 1961.5),
            (3303.8, 1962.7), (3305.0, 1963.5), (3306.4, 1963.9), (3307.8, 1963.8),
            (3309.2, 1963.3), (3314.8, 1960.3), (3332.0, 1949.9),
        ],
    }, {
        "shape_ids": ("22813_shp-v4E-a2", "22853_shp-v4E-a2"),
        "exact": True,
        "box": (3262, 1930, 3330, 2005),
        "path": [
            (3274.4, 1994.9), (3273.2, 1992.7), (3272.4, 1990.4), (3272.3, 1988.0),
            (3272.9, 1985.8), (3274.2, 1983.8), (3276.1, 1982.2), (3303.2, 1966.5),
            (3332.0, 1949.9),
        ],
    }],
    ("foothill", "10488"): [{
        "box": (2515, 1785, 2664, 1805),
        "path": [(2670.0, 1844.7), (2521.2, 1844.7)],
    }, {
        "shape_ids": ("15755_shp-v49-a1",),
        "box": (3060, 1640, 3200, 1830),
        "path": [
            (3175.4, 1636.3), (3175.4, 1799.8), (3175.1, 1801.6), (3173.9, 1803.5),
            (3172.0, 1804.8), (3169.7, 1805.2), (3033.0, 1805.2),
        ],
    }, {
        "shape_ids": ("15756_shp-v49-a1",),
        "box": (3060, 1640, 3200, 1830),
        "path": [
            (3175.4, 1636.3), (3175.4, 1799.8), (3175.1, 1801.6), (3173.9, 1803.5),
            (3172.0, 1804.8), (3169.7, 1805.2), (3076.0, 1805.2),
        ],
    }],
    ("foothill", "10486"): [{
        "box": (2515, 1799, 2783, 1898),
        "path": [
            (2770.0, 1901.2), (2719.1, 1871.7), (2718.5, 1871.3),
            (2718.1, 1870.8), (2717.9, 1870.3), (2717.9, 1869.8),
            (2718.1, 1869.3), (2718.5, 1868.9), (2719.1, 1868.5),
            (2741.2, 1855.8), (2741.8, 1855.4), (2742.2, 1855.0),
            (2742.4, 1854.5), (2742.4, 1854.0), (2742.2, 1853.5),
            (2741.8, 1853.0), (2741.2, 1852.6), (2731.0, 1847.1),
            (2730.3, 1846.7), (2729.5, 1846.5), (2728.6, 1846.4),
            (2727.7, 1846.4), (2726.9, 1846.6), (2726.1, 1846.8),
            (2725.3, 1847.1), (2705.2, 1858.8), (2702.7, 1860.2),
            (2700.2, 1861.4), (2697.4, 1862.6), (2694.4, 1863.6),
            (2691.2, 1864.4), (2688.1, 1865.1), (2685.1, 1865.5),
            (2682.3, 1865.6), (2519.4, 1865.8),
        ],
    }, {
        "box": (3420, 1840, 3540, 1910),
        "path": [
            (3428.0, 1894.0), (3445.2, 1883.8), (3447.0, 1882.4), (3448.1, 1880.9),
            (3449.2, 1878.4), (3449.6, 1876.6), (3449.7, 1862.5), (3450.0, 1861.0),
            (3451.3, 1859.1), (3453.2, 1858.0), (3454.7, 1857.7), (3470.5, 1857.6),
            (3472.1, 1857.9), (3473.2, 1858.3), (3474.6, 1859.4), (3475.4, 1860.3),
            (3489.9, 1888.3), (3491.9, 1891.0), (3494.9, 1893.2), (3499.1, 1895.0),
            (3535.5, 1895.0),
        ],
    }],
    ("foothill", "10495"): {
        "box": (2643, 1834, 2697, 1948),
        "path": [
            (2571.0, 1865.7), (2622.0, 1866.8), (2641.2, 1866.8),
            (2642.7, 1866.9), (2644.1, 1867.2), (2645.3, 1867.7),
            (2646.2, 1868.3), (2647.0, 1869.1), (2647.5, 1870.1),
            (2647.9, 1871.1), (2647.9, 1872.3), (2647.8, 1873.6),
            (2647.4, 1874.9), (2646.7, 1876.3), (2620.7, 1922.0),
        ],
    },
    ("foothill", "20493"): {
        "box": (2643, 1834, 2697, 1948),
        "path": [
            (2571.0, 1865.7), (2622.0, 1866.8), (2641.2, 1866.8),
            (2642.7, 1866.9), (2644.1, 1867.2), (2645.3, 1867.7),
            (2646.2, 1868.3), (2647.0, 1869.1), (2647.5, 1870.1),
            (2647.9, 1871.1), (2647.9, 1872.3), (2647.8, 1873.6),
            (2647.4, 1874.9), (2646.7, 1876.3), (2620.7, 1922.0),
        ],
    },
    ("foothill", "20269"): {
        "box": (2516, 1800, 2533, 1924),
        "path": [(2512.3, 1920.0), (2512.3, 1863.3)],
    },
    ("foothill", "20274"): {
        "box": (2832, 1760, 2882, 1830),
        "path": [
            (2818.12, 1809.70), (2821.86, 1803.20), (2825.60, 1796.70),
            (2826.25, 1795.58), (2826.70, 1794.91), (2827.23, 1794.34),
            (2827.83, 1793.85), (2828.49, 1793.45), (2829.19, 1793.16),
            (2829.92, 1792.96), (2830.68, 1792.86), (2831.45, 1792.88),
            (2832.21, 1793.00), (2832.96, 1793.23), (2833.69, 1793.58),
            (2833.96, 1793.74), (2846.95, 1801.24), (2859.94, 1808.74),
            (2872.93, 1816.24), (2885.92, 1823.74), (2893.72, 1828.24),
        ],
    },
    ("foothill", "10285"): [{
        "box": (2895, 2125, 2960, 2180),
        "path": [
            (2895.8, 2128.9), (2898.4, 2130.4), (2901.0, 2131.9),
            (2903.1, 2133.2), (2905.6, 2134.3), (2908.5, 2135.2),
            (2912.4, 2135.9), (2919.2, 2135.9), (2928.2, 2135.9),
            (2937.0, 2135.9), (2946.0, 2135.9), (2954.0, 2135.9),
            (2956.3, 2136.4), (2958.1, 2137.8), (2959.2, 2139.8),
            (2959.4, 2144.4), (2959.4, 2153.4), (2959.4, 2162.4),
            (2959.4, 2171.4), (2959.4, 2180.1),
        ],
    }, {
        "box": (2828, 2108, 2852, 2139),
        "path": [(2849.2, 2108.3), (2830.7, 2140.0)],
    }],
    ("foothill", "10282"): [{
        "box": (2515, 1799, 2675, 1891),
        "path": [
            (2665.0, 1896.5), (2597.5, 1857.6), (2580.0, 1847.4),
            (2578.7, 1846.8), (2577.3, 1846.2), (2575.8, 1845.7),
            (2574.2, 1845.3), (2572.7, 1845.0), (2571.2, 1844.8),
            (2569.8, 1844.7), (2521.2, 1844.7),
        ],
    }, {
        "box": (2765, 1970, 2800, 2035),
        "path": [
            (2784.5, 1965.5), (2837.3, 1996.0), (2838.2, 1996.6), (2839.5, 1997.6),
            (2840.4, 1998.8), (2840.9, 2000.3), (2840.8, 2002.5), (2840.2, 2004.0),
            (2839.2, 2006.0), (2817.5, 2043.5),
        ],
    }, {
        "box": (2800, 2150, 2870, 2200),
        "path": [
            (2822.9, 2153.4), (2819.9, 2158.6), (2816.9, 2163.8),
            (2813.9, 2169.0), (2810.9, 2174.2), (2807.9, 2179.4),
            (2804.9, 2184.6), (2801.9, 2189.8), (2798.9, 2195.0),
            (2796.2, 2199.7), (2795.0, 2204.9), (2796.6, 2207.6),
            (2798.7, 2208.8), (2801.6, 2209.2), (2810.6, 2209.2),
            (2822.6, 2209.2), (2834.6, 2209.2), (2846.6, 2209.2),
            (2858.6, 2209.2), (2867.6, 2209.2),
        ],
    }],
    ("foothill", "20280"): {
        "shape_ids": ("22858_shp-v4E-a2",),
        "box": (3040, 1480, 3055, 1532),
        "path": [(3021.6, 1524.5), (3021.6, 1448.0)],
    },
    ("foothill", "20707"): [{
        "box": (2660, 1822, 2791, 1846),
        "path": [
            (2667.5, 1865.6), (2682.3, 1865.6), (2685.1, 1865.5),
            (2688.1, 1865.1), (2691.2, 1864.4), (2694.4, 1863.6),
            (2697.4, 1862.6), (2700.2, 1861.4), (2702.7, 1860.2),
            (2728.6, 1845.2), (2731.1, 1844.0), (2733.9, 1842.8),
            (2736.9, 1841.8), (2740.1, 1841.0), (2743.2, 1840.3),
            (2746.2, 1839.9), (2749.0, 1839.7), (2790.5, 1839.7),
        ],
    }, {
        "shape_ids": ("22803_shp-v4E-a2",),
        "box": (3383, 1868, 3452, 1915),
        "path": [
            (3384.9, 1856.5), (3384.9, 1881.9), (3384.7, 1883.3), (3384.1, 1884.6),
            (3383.2, 1885.6), (3382.4, 1886.2), (3379.8, 1887.7), (3378.6, 1888.4),
            (3377.8, 1889.0), (3377.2, 1889.9), (3376.9, 1890.9), (3376.8, 1892.0),
            (3377.1, 1893.0), (3377.4, 1893.5), (3379.0, 1896.0), (3380.6, 1898.5),
            (3382.3, 1901.1), (3383.9, 1903.6), (3385.5, 1906.1), (3387.1, 1908.6),
            (3388.2, 1910.3), (3389.4, 1911.6), (3390.8, 1912.6), (3392.4, 1913.1),
            (3394.2, 1913.1), (3395.9, 1912.7), (3396.9, 1912.3), (3444.8, 1884.1),
            (3446.3, 1883.0), (3447.6, 1881.7), (3448.6, 1880.1), (3449.2, 1878.4),
            (3449.6, 1876.6), (3449.6, 1863.0), (3449.9, 1861.5), (3450.5, 1860.1),
            (3451.5, 1859.0), (3452.8, 1858.1), (3454.2, 1857.7), (3455.0, 1857.6),
            (3458.5, 1857.6),
        ],
    }, {
        "shape_ids": ("22803_shp-v4E-a2",),
        "box": (3453, 1855, 3548, 1880),
        "path": [
            (3458.5, 1857.6), (3471.0, 1857.7), (3472.7, 1858.1), (3474.6, 1859.4),
            (3475.7, 1860.8), (3483.9, 1877.0), (3490.4, 1889.3), (3492.8, 1891.8),
            (3496.1, 1893.8), (3499.1, 1895.0), (3540.0, 1895.0),
        ],
    }, {
        "shape_ids": ("22803_shp-v4E-a2",),
        "box": (3570, 1840, 3681, 1893),
        "path": [
            (3571.0, 1895.0), (3585.1, 1895.0), (3588.0, 1895.6), (3589.6, 1896.6),
            (3591.4, 1898.9), (3591.9, 1900.8), (3592.0, 1903.2), (3592.2, 1904.8),
            (3592.7, 1906.4), (3593.5, 1907.8), (3594.6, 1908.9), (3595.9, 1909.9),
            (3597.3, 1910.5), (3599.5, 1910.8), (3664.0, 1910.8), (3666.4, 1910.6),
            (3668.7, 1910.1), (3671.1, 1909.1), (3673.1, 1908.0), (3676.0, 1905.5),
            (3677.4, 1903.7), (3678.8, 1901.3), (3679.6, 1899.2), (3680.2, 1896.9),
            (3680.3, 1894.5), (3680.3, 1842.0),
        ],
    }, {
        "shape_ids": (
            "22814_shp-v4E-a2",
            "22820_shp-v4E-a2",
            "22831_shp-v4E-a2",
            "22841_shp-v4E-a2",
            "22848_shp-v4E-a2",
            "22849_shp-v4E-a2",
        ),
        "box": (3600, 1820, 3681, 1893),
        "path": [
            (3592.0, 1849.5), (3592.0, 1903.2), (3592.2, 1904.8), (3592.7, 1906.4),
            (3593.5, 1907.8), (3594.6, 1908.9), (3595.9, 1909.9), (3597.3, 1910.5),
            (3599.5, 1910.8), (3664.0, 1910.8), (3666.4, 1910.6), (3668.7, 1910.1),
            (3671.1, 1909.1), (3673.1, 1908.0), (3676.0, 1905.5), (3677.4, 1903.7),
            (3678.8, 1901.3), (3679.6, 1899.2), (3680.2, 1896.9), (3680.3, 1894.5),
            (3680.3, 1826.0),
        ],
    }, {
        "shape_ids": (
            "22803_shp-v4E-a2",
            "22814_shp-v4E-a2",
            "22841_shp-v4E-a2",
            "22849_shp-v4E-a2",
        ),
        "exact": True,
        "box": (2893, 1800, 2972, 1832),
        "path": [
            (2895.3, 1839.8), (2906.6, 1839.8), (2909.4, 1840.2), (2912.4, 1841.0),
            (2915.9, 1842.5), (2937.8, 1855.0), (2942.2, 1856.4), (2948.0, 1856.6),
            (2956.3, 1856.5), (2957.7, 1856.0), (2958.9, 1855.1), (2959.9, 1853.9),
            (2960.6, 1852.0), (2960.6, 1845.2), (2961.0, 1843.4), (2961.7, 1842.0),
            (2963.3, 1840.5), (2964.8, 1839.9), (2966.1, 1839.8), (2974.5, 1839.8),
        ],
    }, {
        "shape_ids": (
            "22820_shp-v4E-a2",
            "22831_shp-v4E-a2",
            "22848_shp-v4E-a2",
        ),
        "exact": True,
        "box": (2893, 1800, 2972, 1832),
        "path": [
            (2942.2, 1856.4), (2948.0, 1856.6), (2956.3, 1856.5), (2957.7, 1856.0),
            (2958.9, 1855.1), (2959.9, 1853.9), (2960.6, 1852.0), (2960.6, 1845.2),
            (2961.0, 1843.4), (2961.7, 1842.0), (2963.3, 1840.5), (2964.8, 1839.9),
            (2966.1, 1839.8), (2974.5, 1839.8),
        ],
    }, {
        "shape_ids": (
            "22820_shp-v4E-a2",
            "22831_shp-v4E-a2",
            "22849_shp-v4E-a2",
        ),
        "box": (3355, 1845, 3425, 1866),
        "path": [(3370.5, 1839.6), (3429.0, 1839.8)],
    }, {
        "shape_ids": ("22841_shp-v4E-a2",),
        "exact": True,
        "box": (3345, 1840, 3440, 1895),
        "path": [
            (3447.5, 1839.8), (3390.0, 1839.8), (3384.9, 1844.7), (3384.9, 1882.0),
            (3384.9, 1844.7), (3390.0, 1839.8), (3354.0, 1839.8),
        ],
    }],
    ("foothill", "10197"): [{
        "box": (3496, 1712, 3634, 1834),
        "path": [
            (3514.7, 1832.5), (3514.7, 1813.5), (3514.9, 1811.8), (3515.4, 1810.1),
            (3516.3, 1808.5), (3517.4, 1807.0), (3518.7, 1805.8), (3519.4, 1805.3),
            (3528.2, 1800.3), (3529.8, 1799.6), (3531.5, 1799.2), (3533.4, 1799.1),
            (3535.2, 1799.4), (3536.9, 1799.9), (3537.6, 1800.3), (3553.2, 1809.3),
            (3555.2, 1810.4), (3556.5, 1810.9), (3557.7, 1811.0), (3558.7, 1810.6),
            (3559.4, 1809.7), (3559.8, 1808.4), (3559.9, 1807.7), (3559.9, 1750.0),
            (3560.1, 1748.5), (3560.6, 1747.4), (3561.5, 1746.8), (3562.6, 1746.6),
            (3563.9, 1746.9), (3564.6, 1747.2), (3566.4, 1748.3), (3610.6, 1773.8),
            (3611.5, 1774.3), (3612.5, 1774.7), (3613.5, 1775.0), (3614.5, 1775.2),
            (3615.6, 1775.3), (3618.6, 1775.3), (3618.6, 1723.6), (3618.2, 1723.0),
            (3617.5, 1721.9), (3616.5, 1721.1), (3615.3, 1720.5), (3614.0, 1720.3),
            (3604.8, 1720.3), (3614.0, 1720.3), (3615.3, 1720.5), (3616.5, 1721.1),
            (3617.5, 1721.9), (3618.2, 1723.0), (3618.6, 1723.6), (3618.6, 1775.3),
            (3625.5, 1775.3),
        ],
    }, {
        "box": (3561, 1838, 3647, 1893),
        "path": [
            (3570.5, 1866.4), (3585.2, 1866.4), (3586.4, 1866.6),
            (3587.6, 1867.0), (3588.6, 1867.6), (3589.5, 1868.5),
            (3590.1, 1869.5), (3590.6, 1870.6), (3590.7, 1871.9),
            (3590.9, 1880.0), (3593.2, 1884.5), (3593.2, 1891.6),
            (3593.3, 1892.4), (3593.6, 1893.1), (3594.0, 1893.8),
            (3594.6, 1894.3), (3595.2, 1894.7), (3596.0, 1894.9),
            (3596.7, 1895.0), (3610.2, 1895.0), (3611.9, 1895.2),
            (3613.5, 1895.7), (3614.9, 1896.6), (3616.1, 1897.8),
            (3617.0, 1899.2), (3617.6, 1900.8), (3617.8, 1902.6),
            (3617.8, 1928.0),
        ],
    }],
    ("montebello", "10"): {
        "box": (2085, 1966, 2158, 2078),
        "path": [
            (2177, 1961), (2177, 1976), (2177, 1992), (2177, 2007), (2176, 2019),
            (2175, 2027), (2173, 2034), (2170, 2040), (2166, 2046), (2162, 2052),
            (2159, 2058), (2157, 2064), (2157, 2071),
        ],
    },
    ("metrolink", "Orange County Line"): {
        "box": (3040, 3000, 3330, 3500),
        "path": [
            (3076.4, 2981.0), (3076.8, 2986.7), (3076.8, 3014.3), (3077.9, 3021.2),
            (3080.9, 3028.2), (3085.4, 3034.3), (3090.9, 3038.8), (3224.1, 3115.6),
            (3229.6, 3120.1), (3234.1, 3126.2), (3237.1, 3133.2), (3238.2, 3140.2),
            (3238.2, 3351.9), (3239.3, 3358.9), (3242.4, 3365.9), (3246.9, 3372.0),
            (3252.4, 3376.5), (3310.0, 3409.7),
        ],
    },
    ("santaclarita", "757"): [{
        "shape_ids": ("176", "185"),
        "exact": True,
        "box": (1180, 1310, 1255, 1350),
        "path": [
            (1199.50, 1290.55), (1214.61, 1316.73), (1237.00, 1355.53),
            (1238.14, 1357.02), (1239.66, 1358.31), (1241.43, 1359.34),
            (1243.32, 1360.01), (1245.18, 1360.25), (1269.77, 1360.25),
            (1270.89, 1360.39), (1272.02, 1360.79), (1273.10, 1361.40),
            (1274.03, 1362.17), (1274.73, 1363.05), (1278.18, 1368.73),
        ],
    }, {
        "shape_ids": ("202", "204"),
        "exact": True,
        "box": (1180, 1310, 1255, 1350),
        "path": [
            (1199.50, 1290.55), (1214.61, 1316.73), (1237.00, 1355.53),
            (1238.14, 1357.02), (1239.66, 1358.31), (1241.43, 1359.34),
            (1243.32, 1360.01), (1245.18, 1360.25), (1269.77, 1360.25),
            (1270.89, 1360.39), (1272.02, 1360.79), (1273.10, 1361.40),
            (1274.03, 1362.17), (1274.73, 1363.05), (1278.18, 1368.73),
            (1274.73, 1363.05), (1274.03, 1362.17), (1273.10, 1361.40),
            (1272.02, 1360.79), (1270.89, 1360.39), (1269.77, 1360.25),
            (1245.18, 1360.25), (1243.32, 1360.01), (1241.43, 1359.34),
            (1239.66, 1358.31), (1238.14, 1357.02), (1237.00, 1355.53),
            (1214.61, 1316.73), (1199.50, 1290.55), (1185.00, 1265.61),
        ],
    }],
    ("santaclarita", "791"): [{
        "shape_ids": ("35", "54"),
        "box": (325, 950, 415, 1285),
        "path": [
            (481.5, 998.3), (473.1, 1002.2), (451.1, 1002.2), (441.2, 1003.6),
            (437.2, 1013.9), (437.2, 1019.9), (431.2, 1028.6), (384.4, 1028.6),
            (376.0, 1029.8), (375.2, 1040.1), (375.2, 1304.1), (376.3, 1315.6),
            (378.0, 1316.3), (423.4, 1316.7), (424.5, 1317.5), (425.3, 1340.8),
        ],
    }, {
        "shape_ids": ("55", "59"),
        "box": (325, 950, 415, 1285),
        "path": [
            (481.5, 998.3), (473.1, 1002.2), (451.1, 1002.2), (441.2, 1003.6),
            (437.2, 1013.9), (437.2, 1019.9), (431.2, 1028.6), (384.4, 1028.6),
            (376.0, 1029.8), (375.2, 1040.1), (375.2, 1304.1), (376.3, 1315.6),
            (378.0, 1316.3), (400.0, 1316.5),
        ],
    }, {
        "shape_ids": ("35", "54", "55", "59"),
        "box": (832, 795, 872, 870),
        "path": [
            (795.0, 960.5), (813.9, 972.2), (823.9, 976.7),
            (829.9, 978.8), (840.7, 980.8), (884.6, 980.8), (895.0, 974.3),
            (895.0, 910.1), (894.6, 900.1), (892.4, 889.2), (888.7, 880.2),
            (879.0, 867.7), (861.0, 837.5),
        ],
    }],
    ("santaclarita", "796"): [{
        "shape_ids": ("186", "207"),
        "box": (325, 950, 415, 1285),
        "path": [
            (481.5, 998.3), (473.1, 1002.2), (451.1, 1002.2), (441.2, 1003.6),
            (437.2, 1013.9), (437.2, 1019.9), (431.2, 1028.6), (384.4, 1028.6),
            (376.0, 1029.8), (375.2, 1037.1), (375.2, 1253.1),
        ],
    }, {
        "shape_ids": ("186", "207"),
        "box": (832, 795, 872, 870),
        "path": [
            (795.0, 960.5), (813.9, 972.2), (823.9, 976.7),
            (829.9, 978.8), (840.7, 980.8), (884.6, 980.8), (895.0, 974.3),
            (895.0, 910.1), (894.6, 900.1), (892.4, 889.2), (888.7, 880.2),
            (879.0, 867.7), (861.0, 837.5),
        ],
    }],
    ("avta", "786"): [{
        "shape_ids": ("9653_shp", "9793_shp"),
        "box": (1150, 1660, 1400, 1900),
        "path": [
            (1366.4, 1701.4), (1366.4, 1718.7), (1366.4, 1736.2), (1366.4, 1754.5),
            (1366.4, 1774.2), (1366.4, 1793.3), (1366.4, 1812.2), (1366.4, 1836.4),
            (1366.4, 1857.9), (1352.8, 1869.4), (1333.2, 1869.4), (1312.4, 1869.4),
            (1292.1, 1869.4), (1273.1, 1869.4), (1253.8, 1866.1), (1236.5, 1857.4),
            (1215.9, 1857.3), (1196.7, 1857.3), (1177.7, 1857.3), (1163.0, 1857.3),
            (1150.0, 1857.3),
        ],
    }, {
        "shape_ids": ("9657_shp", "9795_shp"),
        "box": (1150, 1660, 1400, 1900),
        "path": [
            (1132.2, 1857.4), (1163.0, 1857.3), (1177.7, 1857.3), (1196.7, 1857.3),
            (1215.9, 1857.3), (1236.5, 1857.4), (1253.8, 1866.1), (1273.1, 1869.4),
            (1292.1, 1869.4), (1312.4, 1869.4), (1333.2, 1869.4), (1352.8, 1869.4),
            (1366.4, 1857.9), (1366.4, 1836.4), (1366.4, 1812.2), (1366.4, 1793.3),
            (1366.4, 1774.2), (1366.4, 1754.5), (1366.4, 1736.2), (1366.4, 1718.7),
            (1366.4, 1736.2), (1366.4, 1754.5), (1366.4, 1774.2), (1366.4, 1793.3),
            (1366.4, 1812.2), (1366.4, 1836.4), (1366.4, 1857.9), (1352.8, 1869.4),
            (1333.2, 1869.4), (1312.4, 1869.4), (1292.1, 1869.4), (1273.1, 1869.4),
            (1253.8, 1866.1), (1236.5, 1857.4), (1215.9, 1857.3), (1196.7, 1857.3),
            (1177.7, 1857.3), (1163.0, 1857.3), (1175.5, 1857.3),
        ],
    }],
    ("avta", "787"): {
        "shape_ids": ("9661_shp", "9797_shp"),
        "box": (600, 800, 866, 930),
        "path": [
            (652.6, 949.4), (652.6, 927.9), (657.0, 919.7), (663.2, 917.5),
            (707.4, 917.5), (725.9, 921.5), (740.4, 927.9), (812.0, 973.6),
            (830.3, 981.1), (840.9, 982.8), (885.8, 982.7), (889.2, 982.6),
            (893.4, 978.1), (894.0, 908.2), (889.8, 886.9), (893.7, 882.2),
            (880.3, 865.8), (862.0, 835.1), (861.7, 831.8), (856.3, 824.5),
        ],
    },
    ("gtfs_bus", "460"): [{
        "shape_ids": ("4600199_JUNE26", "4600200_JUNE26", "4600207_JUNE26",
                      "4600208_JUNE26"),
        "box": (2960, 3000, 3060, 3125),
        "exact": True,
        "path": [
            (2989.0, 2961.8), (2994.9, 2968.0), (3007.0, 2987.7), (3011.5, 3005.7),
            (3011.5, 3011.0), (3011.8, 3012.3), (3012.5, 3013.3), (3013.5, 3014.0),
            (3014.8, 3014.3), (3019.1, 3014.3), (3020.5, 3014.5), (3021.9, 3015.1),
            (3023.1, 3016.0), (3024.0, 3017.1), (3029.1, 3026.1), (3029.8, 3027.4),
            (3030.3, 3029.1), (3030.6, 3030.7), (3030.7, 3032.2), (3030.7, 3050.9),
            (3030.5, 3052.2), (3029.8, 3053.2), (3028.7, 3054.0), (3027.5, 3054.2),
            (3014.8, 3054.2), (3013.5, 3054.0), (3012.5, 3053.2), (3011.8, 3052.2),
            (3011.5, 3050.9), (3011.5, 3035.0),
        ],
    }, {
        "shape_ids": ("4600205_JUNE26", "4600206_JUNE26"),
        "box": (2960, 3000, 3060, 3125),
        "exact": True,
        "path": [
            (3011.5, 3035.0), (3011.5, 3005.7), (3007.0, 2987.7), (2994.9, 2968.0),
            (2989.0, 2961.8),
        ],
    }],
    ("gtfs_bus", "487"): [{
        "shape_ids": ("4870117_JUNE26", "4870118_JUNE26", "4870119_JUNE26",
                      "4870121_JUNE26", "4870125_JUNE26"),
        "box": (2235, 1750, 2300, 1815),
        "exact": True,
        "path": [
            (2237.5, 1842.7), (2287.6, 1842.7), (2289.7, 1842.3), (2291.4, 1841.1),
            (2292.6, 1839.4), (2293.0, 1837.3), (2293.0, 1808.8), (2292.6, 1806.6),
            (2291.4, 1804.9), (2289.7, 1803.7), (2287.6, 1803.3), (2276.0, 1802.3),
            (2273.1, 1801.8), (2271.3, 1800.6), (2270.1, 1798.8), (2269.7, 1796.7),
            (2269.7, 1778.0),
        ],
    }, {
        "shape_ids": ("4870115_JUNE26", "4870123_JUNE26", "4870124_JUNE26"),
        "box": (2235, 1790, 2306, 1815),
        "exact": True,
        "path": [
            (2234.5, 1842.7), (2287.6, 1842.7), (2289.7, 1842.3), (2291.4, 1841.1),
            (2292.6, 1839.4), (2293.0, 1837.3), (2293.0, 1808.8), (2293.6, 1806.6),
            (2294.7, 1804.9), (2296.5, 1803.7), (2298.6, 1803.3), (2312.0, 1802.5),
        ],
    }, {
        "box": (1832, 1850, 2000, 1900),
        "path": [
            (1840.3, 1901.4), (1873.4, 1901.5), (1881.3, 1900.9), (1890.0, 1899.4),
            (1898.8, 1897.0), (1907.1, 1894.0), (1914.1, 1890.6), (1978.1, 1853.6),
            (1985.2, 1850.2), (1993.5, 1847.2), (1994.6, 1846.9),
        ],
    }],
    ("gtfs_bus", "40"): {
        "box": (1395, 2105, 1534, 2163),
        "path": [
            (1422.7, 2166.0), (1422.7, 2127.7), (1423.0, 2125.5), (1424.0, 2123.6),
            (1425.5, 2122.1), (1427.4, 2121.1), (1429.6, 2120.8), (1543.0, 2120.8),
        ],
    },
    ("gtfs_bus", "94"): {
        "box": (1660, 1430, 1712, 1520),
        "exact": True,
        "path": [
            (1683.0, 1527.0), (1681.3, 1518.0), (1681.3, 1476.3), (1681.0, 1474.4),
            (1680.2, 1472.9), (1678.9, 1471.6), (1677.3, 1470.8), (1675.5, 1470.5),
            (1648.0, 1470.5),
        ],
    },
    ("gtfs_bus", "501"): [{
        "box": (1180, 1320, 1345, 1440),
        "path": [
            (1289.5, 1382.5), (1303.0, 1393.5), (1310.6, 1406.0),
            (1318.5, 1419.8), (1326.8, 1432.4), (1333.0, 1443.1),
            (1338.7, 1452.9), (1343.6, 1455.7),
        ],
    }, {
        "box": (1362.5, 1382.2, 1489.5, 1414.1),
        "path": [
            (1370.1, 1455.7), (1393.6, 1455.8), (1395.3, 1456.4),
            (1397.1, 1458.0), (1399.9, 1463.5), (1401.6, 1465.1),
            (1404.5, 1466.0), (1409.5, 1465.7), (1411.2, 1464.9),
            (1412.6, 1463.7), (1422.1, 1447.4), (1424.3, 1444.8),
            (1426.5, 1443.1), (1439.6, 1435.3), (1441.8, 1434.6),
            (1443.3, 1435.0), (1444.4, 1436.0), (1454.1, 1452.9),
            (1456.1, 1454.9), (1459.0, 1455.7), (1480.0, 1455.7),
        ],
    }],
    ("gtfs_bus", "251"): [{
        "box": (1780, 1430, 1875, 1580),
        "path": [
            (1745.0, 1489.5), (1757.0, 1489.5), (1769.0, 1489.5),
            (1777.0, 1489.6), (1780.5, 1490.2), (1782.5, 1492.0),
            (1783.6, 1494.5), (1784.0, 1497.5), (1784.0, 1510.0),
            (1784.0, 1525.0), (1784.0, 1545.0), (1784.0, 1570.0),
        ],
    }, {
        "shape_ids": ("2510203_JUNE26", "2510209_JUNE26", "2510210_JUNE26",
                      "2510211_JUNE26", "2510212_JUNE26", "2510214_JUNE26"),
        "box": (1815, 2195, 1935, 2345),
        "exact": True,
        "path": [
            (1869.6, 2199.0), (1869.6, 2218.7), (1869.3, 2220.2), (1868.7, 2221.6),
            (1867.1, 2223.3), (1864.9, 2224.1), (1853.7, 2224.3), (1851.0, 2225.1),
            (1849.8, 2225.8), (1847.7, 2227.6), (1846.2, 2229.9), (1845.8, 2231.2),
            (1845.3, 2234.0), (1845.3, 2283.4), (1845.9, 2288.3), (1846.9, 2291.4),
            (1848.2, 2294.2), (1850.7, 2297.4), (1857.7, 2301.7), (1867.6, 2307.3),
            (1871.1, 2308.8), (1874.9, 2310.1), (1881.0, 2311.5), (1886.4, 2312.0),
            (1888.2, 2313.1), (1898.4, 2313.2), (1899.7, 2313.6), (1900.4, 2314.2),
            (1901.1, 2315.4), (1901.2, 2316.4), (1901.2, 2349.0),
        ],
    }, {
        "shape_ids": ("2510203_JUNE26", "2510209_JUNE26", "2510210_JUNE26",
                      "2510211_JUNE26", "2510212_JUNE26", "2510214_JUNE26"),
        "box": (1815, 2345, 1935, 2430),
        "exact": True,
        "path": [
            (1901.2, 2350.2), (1901.2, 2370.8), (1901.7, 2372.6), (1902.7, 2373.5),
            (1903.5, 2373.9), (1907.0, 2374.0), (1909.5, 2376.5), (1919.3, 2376.5),
            (1920.9, 2377.3), (1921.9, 2378.8), (1922.0, 2430.0),
        ],
    }, {
        "shape_ids": ("2510203_JUNE26", "2510209_JUNE26", "2510210_JUNE26",
                      "2510211_JUNE26", "2510212_JUNE26", "2510214_JUNE26"),
        "box": (1815, 2430, 1935, 2540),
        "exact": True,
        "path": [
            (1922.0, 2431.2), (1922.0, 2452.5), (1922.5, 2455.5), (1923.5, 2457.7),
            (1936.8, 2480.2), (1937.3, 2481.4), (1937.2, 2482.6), (1936.3, 2484.2),
            (1934.7, 2485.1), (1906.5, 2485.1), (1903.6, 2485.8), (1901.4, 2487.4),
            (1900.0, 2489.9), (1899.8, 2491.8), (1899.8, 2498.3), (1898.6, 2530.6),
        ],
    }, {
        "shape_ids": ("2510207_JUNE26", "2510213_JUNE26", "2510218_JUNE26"),
        "box": (1815, 2195, 1935, 2345),
        "exact": True,
        "path": [
            (1869.6, 2199.0), (1869.6, 2218.7), (1869.3, 2220.2), (1868.7, 2221.6),
            (1867.1, 2223.3), (1864.9, 2224.1), (1853.7, 2224.3), (1851.0, 2225.1),
            (1848.7, 2226.6), (1846.9, 2228.7), (1845.8, 2231.2), (1845.4, 2232.6),
            (1845.3, 2323.6),
        ],
    }],
    ("gtfs_bus", "246"): {
        "box": (1540, 3185, 1620, 3218),
        "path": [
            (1633.0, 3212.2), (1601.3, 3212.2), (1600.6, 3212.1),
            (1599.9, 3211.9), (1599.3, 3211.7), (1598.7, 3211.4),
            (1598.2, 3211.0), (1597.7, 3210.5), (1597.3, 3209.9),
            (1596.9, 3209.3), (1596.7, 3208.7), (1596.5, 3208.0),
            (1596.5, 3207.3), (1596.5, 3144.8), (1596.4, 3144.1),
            (1596.3, 3143.4), (1596.0, 3142.8), (1595.7, 3142.2),
            (1595.3, 3141.6), (1594.8, 3141.2), (1594.3, 3140.8),
            (1593.7, 3140.4), (1593.0, 3140.2), (1592.3, 3140.0),
            (1591.6, 3140.0), (1514.5, 3140.2), (1513.5, 3140.2),
            (1512.6, 3140.5), (1511.7, 3140.8), (1510.9, 3141.2),
            (1510.2, 3141.8), (1509.5, 3142.4), (1509.0, 3143.2),
            (1508.5, 3144.0), (1508.2, 3144.9), (1508.0, 3145.8),
            (1507.9, 3146.8), (1507.9, 3206.0),
        ],
    },
    # The Wilmington DASH is a circulator, and the sheet draws its whole
    # network: the ring the clockwise working runs, the two blocks either side
    # of Wilmington Blvd the other one takes in, and the block north of PCH a
    # few trips add. Snapping had none of it, because the warp is a loop and
    # its two ends are the same point, so no anchor holds a direction and the
    # fit rounded the ring into a blob. Each working gets the drawn course it
    # runs, walked the way the stop list runs it; the box takes the whole
    # shape, and a closed warp leaves apply_override no orientation to read,
    # so the path is written in the direction of travel.
    ("ladot", "708"): {
        "box": (1560, 3080, 1800, 3360),
        "path": [
            (1689.7, 3178.0), (1688.7, 3179.2), (1688.4, 3180.6),
            (1688.4, 3206.9), (1687.6, 3208.5), (1686.1, 3209.5),
            (1601.5, 3209.5), (1599.7, 3208.2), (1599.2, 3206.4),
            (1599.1, 3144.4), (1600.4, 3142.6), (1602.2, 3142.1),
            (1736.1, 3142.1), (1737.4, 3142.4), (1738.8, 3143.6),
            (1739.4, 3145.4), (1739.6, 3174.1), (1739.3, 3175.4),
            (1738.1, 3176.8), (1736.3, 3177.3), (1691.7, 3177.3),
            (1689.7, 3178.0),
        ],
    },
    ("ladot", "710"): [{
        "shape_ids": ("12829",),
        "box": (1560, 3080, 1800, 3360),
        "path": [
            (1688.4, 3178.5), (1688.4, 3145.4), (1687.6, 3143.2),
            (1685.1, 3142.1), (1658.6, 3142.1), (1657.0, 3142.3),
            (1655.1, 3143.4), (1653.8, 3145.2), (1653.3, 3147.5),
            (1653.1, 3236.2), (1652.4, 3237.5), (1650.8, 3239.2),
            (1647.8, 3240.0), (1624.9, 3240.0), (1622.6, 3239.5),
            (1620.8, 3238.2), (1619.7, 3236.2), (1619.5, 3234.6),
            (1619.5, 3215.1), (1620.0, 3212.8), (1621.9, 3210.5),
            (1624.9, 3209.6), (1665.8, 3209.6), (1668.0, 3210.5),
            (1669.1, 3212.4), (1669.1, 3236.8), (1669.6, 3238.5),
            (1671.0, 3239.7), (1672.4, 3240.0), (1685.1, 3240.0),
            (1687.3, 3239.2), (1688.4, 3236.8), (1688.4, 3178.5),
        ],
    }, {
        "shape_ids": ("12831",),
        "box": (1560, 3080, 1800, 3360),
        "path": [
            (1688.4, 3178.5), (1688.4, 3145.4), (1685.9, 3140.0),
            (1685.8, 3101.6), (1685.0, 3100.6), (1683.8, 3100.3),
            (1654.6, 3100.5), (1653.6, 3101.3), (1653.3, 3102.5),
            (1653.1, 3236.2), (1652.4, 3237.5), (1650.8, 3239.2),
            (1647.8, 3240.0), (1624.9, 3240.0), (1622.6, 3239.5),
            (1620.8, 3238.2), (1619.7, 3236.2), (1619.5, 3234.6),
            (1619.5, 3215.1), (1620.0, 3212.8), (1621.9, 3210.5),
            (1624.9, 3209.6), (1665.8, 3209.6), (1668.0, 3210.5),
            (1669.1, 3212.4), (1669.1, 3236.8), (1669.6, 3238.5),
            (1671.0, 3239.7), (1672.4, 3240.0), (1685.1, 3240.0),
            (1687.3, 3239.2), (1688.4, 3236.8), (1688.4, 3178.5),
        ],
    }],
    ("ladot", "5285"): {          # DASH Sylmar
        "box": (930, 580, 1090, 760),
        "path": [
            (969.7, 852.2), (994.2, 809.9), (995.1, 808.3), (1025.7, 755.4),
            (1030.9, 746.0), (1031.2, 745.5), (1031.3, 745.0), (1031.4, 744.5),
            (1031.4, 744.1), (1031.3, 743.6), (1031.2, 743.1), (1031.0, 742.6),
            (1030.8, 742.2), (1030.4, 741.8), (1030.1, 741.5), (1029.6, 741.2),
            (1053.7, 755.1), (1029.6, 741.2), (1026.2, 739.7), (1025.8, 739.5),
            (1025.3, 739.3), (1024.8, 739.2), (1024.3, 739.2), (1023.9, 739.3),
            (1023.4, 739.4), (1022.9, 739.6), (1022.5, 739.9), (1022.1, 740.2),
            (1021.8, 740.5), (1021.5, 741.0), (1004.8, 770.0), (991.1, 793.6),
            (991.0, 793.9), (990.9, 794.3), (990.8, 794.7), (990.8, 795.1),
            (990.8, 795.5), (990.9, 795.8), (991.1, 796.2), (991.3, 796.5),
            (991.5, 796.8), (991.8, 797.1), (992.1, 797.3), (994.9, 798.9),
            (997.0, 800.1), (997.3, 800.3), (997.6, 800.5), (997.8, 800.8),
            (997.9, 801.1), (998.1, 801.4), (998.2, 801.7), (998.2, 802.0),
            (998.2, 802.4), (998.1, 802.7), (998.0, 803.0), (997.9, 803.3),
            (995.4, 807.8), (994.2, 809.9), (969.7, 852.2),
        ],
    },
    ("ladot", "564"): {           # DASH Hollywood, clockwise
        "box": (1370, 1630, 1580, 1725),
        "path": [
            (1424.4, 1681.6), (1377.8, 1681.6), (1377.8, 1614.0),
            (1378.9, 1613.6), (1379.6, 1612.5), (1380.4, 1611.6),
            (1381.5, 1610.8), (1406.2, 1596.4), (1407.4, 1595.9),
            (1408.9, 1595.7), (1410.3, 1596.1), (1411.1, 1596.8),
            (1411.5, 1598.3), (1411.5, 1616.9), (1445.5, 1616.9),
            (1445.5, 1595.7), (1545.0, 1595.7), (1545.0, 1697.6),
            (1544.7, 1699.0), (1543.9, 1700.1), (1542.7, 1700.8),
            (1541.7, 1700.9), (1519.6, 1701.0), (1519.6, 1681.6),
            (1488.4, 1681.6), (1488.4, 1655.5), (1439.5, 1655.5),
            (1439.5, 1681.6), (1424.4, 1681.6),
        ],
    },
    ("ladot", "603"): {           # DASH Hollywood, counterclockwise
        "box": (1370, 1630, 1580, 1725),
        "path": [
            (1424.4, 1681.6), (1439.5, 1681.6), (1439.5, 1655.5),
            (1488.4, 1655.5), (1488.4, 1681.6), (1519.6, 1681.6),
            (1519.6, 1701.0), (1541.7, 1700.9), (1542.7, 1700.8),
            (1543.9, 1700.1), (1544.7, 1699.0), (1545.0, 1697.6),
            (1545.0, 1595.7), (1445.5, 1595.7), (1445.5, 1616.9),
            (1411.5, 1616.9), (1411.5, 1598.3), (1411.1, 1596.8),
            (1410.3, 1596.1), (1408.9, 1595.7), (1407.4, 1595.9),
            (1406.2, 1596.4), (1381.5, 1610.8), (1380.4, 1611.6),
            (1379.6, 1612.5), (1378.9, 1613.6), (1377.8, 1614.0),
            (1377.8, 1681.6), (1424.4, 1681.6),
        ],
    },
    ("ladot", "5819"): {          # DASH North Hollywood, clockwise
        "box": (1140, 1195, 1275, 1370),
        "path": [
            (1297.0, 1380.0), (1289.2, 1369.7), (1275.7, 1346.3),
            (1275.2, 1345.5), (1274.6, 1344.7), (1273.8, 1344.1),
            (1272.8, 1343.6), (1271.9, 1343.3), (1270.8, 1343.2),
            (1211.0, 1343.2), (1209.4, 1343.0), (1208.0, 1342.3),
            (1206.8, 1341.4), (1206.0, 1340.1), (1205.6, 1338.6),
            (1205.5, 1337.8), (1205.5, 1283.3), (1205.6, 1282.5),
            (1206.0, 1281.0), (1206.8, 1279.7), (1208.0, 1278.7),
            (1209.4, 1278.1), (1210.9, 1277.8), (1271.8, 1277.8),
            (1273.3, 1278.1), (1274.7, 1278.7), (1275.9, 1279.7),
            (1276.7, 1281.0), (1277.2, 1282.5), (1277.2, 1283.3),
            (1277.2, 1302.9), (1277.4, 1304.5), (1278.1, 1305.9),
            (1279.1, 1307.0), (1280.4, 1307.8), (1281.9, 1308.3),
            (1282.7, 1308.3), (1305.0, 1308.3), (1306.6, 1308.6),
            (1308.0, 1309.2), (1309.1, 1310.2), (1309.9, 1311.5),
            (1310.4, 1313.0), (1310.4, 1313.8), (1310.4, 1396.2),
            (1310.2, 1396.8), (1309.5, 1397.1), (1308.8, 1396.6),
            (1306.4, 1392.5), (1297.0, 1380.0),
        ],
    },
    ("ladot", "5820"): {          # DASH North Hollywood, counterclockwise
        "box": (1140, 1195, 1275, 1370),
        "path": [
            (1297.0, 1380.0), (1306.4, 1392.5), (1308.8, 1396.6),
            (1309.5, 1397.1), (1310.2, 1396.8), (1310.4, 1396.2),
            (1310.4, 1313.8), (1310.4, 1313.0), (1309.9, 1311.5),
            (1309.1, 1310.2), (1308.0, 1309.2), (1306.6, 1308.6),
            (1305.0, 1308.3), (1282.7, 1308.3), (1281.9, 1308.3),
            (1280.4, 1307.8), (1279.1, 1307.0), (1278.1, 1305.9),
            (1277.4, 1304.5), (1277.2, 1302.9), (1277.2, 1283.3),
            (1277.2, 1282.5), (1276.7, 1281.0), (1275.9, 1279.7),
            (1274.7, 1278.7), (1273.3, 1278.1), (1271.8, 1277.8),
            (1210.9, 1277.8), (1209.4, 1278.1), (1208.0, 1278.7),
            (1206.8, 1279.7), (1206.0, 1281.0), (1205.6, 1282.5),
            (1205.5, 1283.3), (1205.5, 1337.8), (1205.6, 1338.6),
            (1206.0, 1340.1), (1206.8, 1341.4), (1208.0, 1342.3),
            (1209.4, 1343.0), (1211.0, 1343.2), (1270.8, 1343.2),
            (1271.9, 1343.3), (1272.8, 1343.6), (1273.8, 1344.1),
            (1274.6, 1344.7), (1275.2, 1345.5), (1275.7, 1346.3),
            (1289.2, 1369.7), (1297.0, 1380.0),
        ],
    },
    ("ladot", "575"): {              # DASH Leimert/Slauson, clockwise
        "box": (1480, 2095, 1600, 2205),
        "path": [
            (1485.6, 2117.1), (1541.5, 2117.1), (1543.4, 2117.7), (1544.6, 2119.3),
            (1544.8, 2120.4), (1544.8, 2159.7), (1544.1, 2161.6), (1542.5, 2162.8),
            (1541.5, 2162.9), (1503.5, 2162.9), (1501.6, 2163.6), (1500.4, 2165.2),
            (1500.3, 2166.2), (1500.3, 2198.6), (1499.6, 2200.6), (1498.0, 2201.7),
            (1497.0, 2201.9), (1487.4, 2201.9),
        ],
    },
    ("ladot", "605"): {              # DASH Leimert/Slauson, counterclockwise
        "box": (1480, 2095, 1600, 2205),
        "path": [
            (1485.6, 2117.1), (1541.5, 2117.1), (1543.4, 2117.7), (1544.6, 2119.3),
            (1544.8, 2120.4), (1544.8, 2159.7), (1544.1, 2161.6), (1542.5, 2162.8),
            (1541.5, 2162.9), (1503.5, 2162.9), (1501.6, 2163.6), (1500.4, 2165.2),
            (1500.3, 2166.2), (1500.3, 2198.6), (1499.6, 2200.6), (1498.0, 2201.7),
            (1497.0, 2201.9), (1487.4, 2201.9),
        ],
    },
    ("ladot", "712"): {              # DASH Chesterfield Square
        "box": (1580, 2230, 1595, 2284),
        "path": [
            (1560.8, 2230.5), (1560.8, 2280.7), (1560.9, 2281.6), (1561.3, 2282.5),
            (1561.9, 2283.1), (1562.7, 2283.6), (1563.6, 2283.9), (1588.0, 2283.9),
        ],
    },
    ("ladot", "870"): {
        "box": (1560, 3380, 1700, 3500),
        "path": [
            (1617.5, 3404.5), (1617.5, 3390.0), (1617.5, 3378.9),
            (1616.0, 3375.6), (1614.2, 3375.6), (1580.0, 3375.6),
            (1555.1, 3375.6), (1551.8, 3372.4), (1551.8, 3350.0),
            (1551.8, 3326.0), (1554.9, 3322.9), (1600.0, 3322.9),
            (1682.0, 3322.9),
        ],
    },
    ("ladot", "28"): {
        "box": (1150, 3150, 1332, 3400),
        "path": [
            (1301.7, 3149.3), (1290.6, 3157.2), (1274.4, 3166.6),
            (1258.8, 3175.6), (1248.4, 3181.6), (1245.8, 3183.1),
            (1242.6, 3184.6), (1239.3, 3185.7), (1235.8, 3186.3),
            (1220.6, 3186.4), (1200.6, 3186.4), (1185.6, 3186.4),
            (1181.0, 3186.5), (1178.9, 3187.2), (1177.4, 3188.8),
            (1176.6, 3191.6), (1176.6, 3213.8), (1176.6, 3241.7),
            (1176.5, 3248.5), (1175.4, 3253.6), (1173.1, 3258.1),
            (1170.1, 3263.3), (1169.6, 3264.9), (1170.8, 3267.9),
            (1172.5, 3269.0), (1177.8, 3272.0), (1183.0, 3274.9),
            (1188.2, 3277.8), (1192.8, 3279.1), (1196.6, 3278.5),
            (1199.5, 3277.0), (1204.6, 3274.0), (1208.4, 3272.6),
            (1211.6, 3272.5), (1223.6, 3272.5), (1229.6, 3272.5),
            (1232.2, 3272.2), (1234.7, 3271.3), (1235.4, 3270.9),
            (1240.6, 3267.9), (1245.8, 3264.9), (1251.0, 3261.9),
            (1256.2, 3258.9),
        ],
    },
    ("montebello", "20"): {
        "box": (2186, 2080, 2276, 2146),
        "path": [
            (2271.0, 2136.5), (2260.0, 2129.4), (2252.0, 2124.9),
            (2244.0, 2120.4), (2236.0, 2115.8), (2228.0, 2111.2),
            (2220.0, 2106.6), (2212.0, 2103.0), (2220.0, 2106.6),
            (2228.0, 2111.2), (2236.0, 2115.8), (2244.0, 2120.4),
            (2252.0, 2124.9), (2260.0, 2129.4), (2271.0, 2136.5),
        ],
    },
    ("torrance", "1"): [{
        "box": (1360, 2925, 1499.9, 2975),
        "path": [
            (1343.50, 2913.46), (1419.90, 2913.46), (1420.78, 2913.40),
            (1421.63, 2913.21), (1422.42, 2912.91), (1423.16, 2912.50),
            (1423.83, 2912.00), (1424.42, 2911.40), (1424.92, 2910.74),
            (1425.33, 2910.00), (1425.63, 2909.21), (1425.82, 2908.36),
            (1425.89, 2907.48), (1425.90, 2893.00), (1425.89, 2907.48),
            (1425.95, 2908.36), (1426.14, 2909.21), (1426.44, 2910.00),
            (1426.85, 2910.74), (1427.36, 2911.40), (1427.95, 2912.00),
            (1428.62, 2912.50), (1429.35, 2912.91), (1430.15, 2913.21),
            (1430.99, 2913.40), (1431.88, 2913.46), (1443.11, 2913.46),
            (1444.18, 2913.41), (1445.24, 2913.27), (1446.29, 2913.04),
            (1447.33, 2912.73), (1448.36, 2912.36), (1449.38, 2911.94),
            (1450.39, 2911.47), (1451.38, 2910.97), (1452.35, 2910.45),
            (1453.31, 2909.92), (1454.24, 2909.38), (1475.03, 2897.38),
            (1475.55, 2897.08), (1476.63, 2896.49), (1477.74, 2895.96),
            (1478.86, 2895.47), (1480.01, 2895.05), (1481.17, 2894.67),
        ],
    }, {
        "box": (1500, 2825, 1625, 3000),
        "path": [
            (1481.17, 2894.67), (1482.35, 2894.36), (1483.55, 2894.10),
            (1484.75, 2893.90), (1485.97, 2893.75), (1487.19, 2893.66),
            (1488.42, 2893.63), (1493.41, 2893.49), (1506.97, 2893.49),
            (1507.69, 2893.55), (1508.38, 2893.70), (1509.04, 2893.95),
            (1509.64, 2894.29), (1510.19, 2894.70), (1510.67, 2895.18),
            (1511.09, 2895.73), (1511.42, 2896.33), (1511.67, 2896.99),
            (1511.82, 2897.68), (1511.88, 2898.41), (1511.88, 2936.10),
            (1511.93, 2936.83), (1512.08, 2937.52), (1512.33, 2938.17),
            (1512.67, 2938.78), (1513.08, 2939.33), (1513.57, 2939.81),
            (1514.11, 2940.22), (1514.72, 2940.56), (1515.37, 2940.81),
            (1516.06, 2940.96), (1516.79, 2941.01), (1536.56, 2941.04),
            (1537.26, 2940.88), (1537.92, 2940.64), (1538.52, 2940.31),
            (1539.08, 2939.89), (1539.56, 2939.41), (1539.98, 2938.86),
            (1540.32, 2938.25), (1540.57, 2937.60), (1540.72, 2936.90),
            (1540.78, 2936.17), (1540.68, 2790.00),
        ],
    }, {
        "box": (1500, 2700, 1625, 2825),
        "path": [
            (1540.68, 2790.00), (1540.68, 2784.76), (1540.76, 2783.72),
            (1540.98, 2782.73), (1541.34, 2781.79), (1541.82, 2780.93),
            (1542.41, 2780.14), (1543.10, 2779.45), (1543.89, 2778.86),
            (1544.75, 2778.38), (1545.69, 2778.02), (1546.70, 2777.72),
            (1569.02, 2777.72), (1539.83, 2777.72), (1539.63, 2777.71),
            (1539.44, 2777.66), (1539.26, 2777.60), (1539.09, 2777.50),
            (1538.94, 2777.39), (1538.80, 2777.25), (1538.69, 2777.10),
            (1538.60, 2776.93), (1538.53, 2776.75), (1538.48, 2776.56),
            (1538.47, 2776.36), (1538.47, 2720.35), (1538.50, 2719.91),
            (1538.59, 2719.49), (1538.74, 2719.10), (1538.94, 2718.74),
            (1539.19, 2718.41), (1539.48, 2718.12), (1539.81, 2717.87),
            (1540.18, 2717.67), (1540.57, 2717.52), (1540.99, 2717.42),
            (1541.42, 2717.39), (1590.31, 2717.39), (1590.74, 2717.36),
            (1591.16, 2717.27), (1591.55, 2717.12), (1591.91, 2716.91),
            (1592.24, 2716.67), (1592.54, 2716.37), (1592.78, 2716.04),
            (1592.99, 2715.68), (1593.14, 2715.29), (1593.23, 2714.87),
            (1593.26, 2714.43), (1593.26, 2648.60),
        ],
    }],
    ("torrance", "3"): [{
        "box": (1196, 2950, 1450, 3010),
        "path": [
            (1190.40, 2913.62), (1215.00, 2913.62), (1240.00, 2913.62),
            (1265.00, 2913.62), (1290.00, 2913.62), (1315.73, 2913.62),
            (1317.46, 2913.87), (1318.99, 2914.59), (1320.25, 2915.68),
            (1321.16, 2917.09), (1321.66, 2918.73), (1321.72, 2919.61),
            (1321.72, 2934.66), (1321.99, 2936.52), (1322.76, 2938.17),
            (1323.94, 2939.53), (1325.45, 2940.51), (1327.22, 2941.04),
            (1328.17, 2941.11), (1350.00, 2941.11), (1375.00, 2941.11),
            (1400.00, 2941.11), (1425.00, 2941.08), (1449.90, 2941.05),
        ],
    }, {
        "box": (1545, 2970, 1700, 3070),
        "path": [
            (1546.0, 2941.1), (1685.2, 2941.2), (1686.2, 2941.3), (1687.0, 2941.7),
            (1687.7, 2942.3), (1688.2, 2943.1), (1688.5, 2944.0), (1688.5, 2978.2),
            (1688.4, 2979.2), (1688.0, 2980.0), (1687.4, 2980.7), (1686.6, 2981.2),
            (1685.7, 2981.4), (1653.8, 2981.4), (1652.9, 2981.6), (1652.2, 2982.1),
            (1651.6, 2982.8), (1651.2, 2983.6), (1651.0, 2984.6), (1650.9, 3072.0),
        ],
    }, {
        "box": (1840, 3170, 2000, 3320),
        "path": [
            (1859.0, 3139.7), (1895.3, 3139.7), (1896.3, 3139.9), (1897.1, 3140.3),
            (1897.8, 3140.9), (1898.3, 3141.6), (1898.6, 3142.5), (1898.6, 3143.0),
            (1898.9, 3254.2),
        ],
    }],
    ("torrance", "R3"): [{
        "box": (1310, 2925, 1490, 3005),
        "path": [
            (1425.9, 2886.0), (1425.9, 2907.5), (1425.4, 2909.8), (1424.1, 2911.7),
            (1422.2, 2913.0), (1419.9, 2913.5), (1328.2, 2913.5), (1325.7, 2914.0),
            (1323.6, 2915.4), (1322.2, 2917.5), (1321.7, 2920.0), (1321.7, 2934.7),
            (1322.2, 2937.1), (1323.6, 2939.2), (1325.7, 2940.6), (1328.1, 2941.1),
            (1491.5, 2940.0),
        ],
    }, {
        "shape_ids": ("shp-R3-04",),
        "forward": True,
        "box": (1665.5, 2988.6, 1681.4, 3030.5),
        "path": [
            (1661.5, 2941.1), (1685.5, 2941.2), (1686.8, 2941.6),
            (1687.9, 2942.6), (1688.5, 2944.5), (1688.5, 2977.2),
        ],
    }, {
        "shape_ids": ("shp-R3-53",),
        "forward": True,
        "box": (1665.7, 2987.7, 1682.2, 3030.1),
        "path": [
            (1688.5, 2977.2), (1688.5, 2944.5), (1687.9, 2942.6),
            (1686.8, 2941.6), (1685.5, 2941.2), (1661.5, 2941.1),
        ],
    }],
    ("torrance", "5"): [{
        "box": (1405, 3106, 1470, 3210),
        "path": [
            (1396.0, 3132.5), (1408.0, 3132.5), (1421.0, 3132.5),
            (1433.0, 3132.5),
        ],
    }, {
        "shape_ids": ("shp-5-04",),
        "forward": True,
        "box": (1420.0, 2912.9, 1480.5, 2970.1),
        "path": [
            (1448.3, 2993.6), (1448.3, 2942.6), (1449.0, 2941.3),
            (1452.2, 2941.1), (1453.5, 2940.4), (1453.7, 2926.9),
            (1453.0, 2921.7), (1448.3, 2912.0),
        ],
    }, {
        "shape_ids": ("shp-5-54",),
        "forward": True,
        "box": (1420.0, 2911.2, 1479.4, 2970.5),
        "path": [
            (1448.3, 2912.0), (1453.0, 2921.7), (1453.7, 2926.9),
            (1453.5, 2940.4), (1452.2, 2941.1), (1449.0, 2941.3),
            (1448.3, 2942.6), (1448.3, 2993.6),
        ],
    }, {
        "shape_ids": ("shp-5-55",),
        "forward": True,
        "box": (1419.9, 2911.2, 1479.4, 2970.5),
        "path": [
            (1448.3, 2912.0), (1453.0, 2921.7), (1453.7, 2926.9),
            (1453.5, 2940.4), (1452.2, 2941.1), (1449.0, 2941.3),
            (1448.3, 2942.6), (1448.3, 2993.6),
        ],
    }],
    ("torrance", "10"): {
        "box": (1405, 3070, 1470, 3200),
        "path": [
            (1425.9, 3077.0), (1425.9, 3085.0), (1425.9, 3092.2),
            (1425.5, 3095.3), (1425.0, 3097.1), (1424.3, 3098.8),
            (1423.4, 3100.3), (1422.2, 3101.8), (1420.6, 3103.3),
            (1418.2, 3105.0), (1415.6, 3106.5), (1413.0, 3108.0),
            (1410.4, 3109.5), (1407.8, 3111.0), (1405.2, 3112.5),
            (1402.6, 3114.0), (1400.0, 3115.5), (1397.3, 3117.0),
            (1394.7, 3118.5), (1392.5, 3119.8), (1391.7, 3120.5),
            (1391.3, 3121.4), (1391.2, 3122.5), (1391.5, 3123.5),
            (1392.1, 3124.3), (1393.2, 3125.0), (1394.9, 3126.0),
            (1396.7, 3127.0), (1398.4, 3128.0), (1400.1, 3129.0),
            (1401.0, 3129.5),
        ],
    },
    ("longbeach", "1"): {
        "box": (1655, 2800, 1790, 2925),
        "path": [
            (1716.0, 2779.0), (1708.0, 2778.7), (1700.0, 2778.6),
            (1693.0, 2778.5), (1689.8, 2779.6), (1688.2, 2782.0),
            (1687.6, 2786.0), (1687.5, 2800.0), (1687.5, 2820.0),
            (1687.5, 2840.0), (1687.5, 2860.0), (1687.6, 2872.0),
            (1688.2, 2877.0), (1690.0, 2880.2), (1693.5, 2881.3),
            (1700.0, 2881.5), (1720.0, 2881.5), (1740.0, 2881.5),
            (1765.0, 2881.5), (1791.0, 2881.2),
        ],
    },
    ("longbeach", "2"): {
        "box": (1660, 2805, 1765, 2916),
        "path": [
            (1716.0, 2779.0), (1721.0, 2779.4), (1724.5, 2781.0),
            (1726.5, 2783.2), (1734.0, 2783.5), (1742.0, 2783.5),
            (1746.0, 2784.5), (1748.0, 2787.0), (1748.5, 2800.0),
            (1748.5, 2820.0), (1748.5, 2840.0), (1748.5, 2860.0),
            (1748.4, 2872.0), (1747.8, 2877.5), (1746.0, 2880.4),
            (1742.5, 2881.4), (1730.0, 2881.5), (1710.0, 2881.5),
            (1698.0, 2881.5), (1694.0, 2882.0), (1692.5, 2884.5),
            (1692.5, 2900.0), (1692.5, 2925.0), (1692.5, 2948.0),
        ],
    },
    ("longbeach", "21"): {
        "box": (1940, 3290, 2075, 3330),
        "path": [
            (2049.6, 3287.0), (2049.6, 3331.2), (2049.5, 3332.2),
            (2049.3, 3333.1), (2049.0, 3334.0), (2048.5, 3334.8),
            (2048.0, 3335.6), (2047.3, 3336.2), (2046.6, 3336.8),
            (2045.8, 3337.2), (2044.9, 3337.5), (2043.9, 3337.7),
            (2043.0, 3337.8), (1947.9, 3337.8),
        ],
    },
    ("longbeach", "22"): [{
        "box": (2070, 2790, 2125, 2905),
        "path": [
            (2117.0, 2792.0), (2117.0, 2836.2), (2116.9, 2837.2),
            (2116.5, 2838.0), (2115.9, 2838.7), (2115.1, 2839.2),
            (2114.2, 2839.5), (2087.0, 2839.5), (2086.1, 2839.8),
            (2085.3, 2840.3), (2084.7, 2841.0), (2084.3, 2841.8),
            (2084.2, 2842.8), (2084.2, 2899.5),
        ],
    }, {
        "shape_ids": ("220108", "220109"),
        "box": (1940, 3110, 2075, 3330),
        "path": [
            (2049.6, 3107.0),
            (2049.6, 3331.2), (2049.5, 3332.2), (2049.3, 3333.1),
            (2049.0, 3334.0), (2048.5, 3334.8), (2048.0, 3335.6),
            (2047.3, 3336.2), (2046.6, 3336.8), (2045.8, 3337.2),
            (2044.9, 3337.5), (2043.9, 3337.7), (2043.0, 3337.8),
            (1947.9, 3337.8),
        ],
    }, {
        "shape_ids": ("220107", "220110"),
        "box": (1940, 3290, 2075, 3330),
        "path": [
            (2049.6, 3291.0),
            (2049.6, 3331.2), (2049.5, 3332.2), (2049.3, 3333.1),
            (2049.0, 3334.0), (2048.5, 3334.8), (2048.0, 3335.6),
            (2047.3, 3336.2), (2046.6, 3336.8), (2045.8, 3337.2),
            (2044.9, 3337.5), (2043.9, 3337.7), (2043.0, 3337.8),
            (1947.9, 3337.8),
        ],
    }],
    ("longbeach", "61"): {
        "box": (1940, 3280, 2010, 3320),
        "path": [
            (1993.1, 3279.0), (1993.1, 3331.2), (1993.1, 3332.2),
            (1992.9, 3333.1), (1992.5, 3334.0), (1992.1, 3334.8),
            (1991.5, 3335.5), (1990.9, 3336.2), (1990.1, 3336.8),
            (1989.3, 3337.2), (1988.4, 3337.5), (1987.5, 3337.7),
            (1986.5, 3337.8), (1947.9, 3337.8),
        ],
    },
    ("longbeach", "41"): {
        "box": (1860, 3196, 1900, 3240),
        "path": [
            (1821.2, 3169.8), (1821.1, 3180.0), (1821.0, 3191.0),
            (1820.6, 3203.3), (1821.7, 3204.8), (1822.2, 3206.4),
            (1823.0, 3207.8), (1824.3, 3208.8), (1825.8, 3209.5),
            (1827.4, 3209.8), (1835.0, 3209.7), (1845.0, 3209.7),
            (1855.0, 3209.7), (1865.0, 3209.7),
        ],
    },
    ("longbeach", "405"): [{
        "shape_ids": ("4050011",),
        "box": (1540, 2800, 1965, 3200),
        "path": [
            (1554.0, 2817.8), (1555.8, 2818.4), (1560.9, 2820.8),
            (1566.8, 2823.9), (1573.0, 2827.3), (1715.6, 2910.3),
            (1721.5, 2914.9), (1726.8, 2921.0), (1730.9, 2928.1),
            (1733.7, 2935.6), (1734.8, 2943.1), (1735.0, 2950.1),
            (1736.2, 2957.0), (1739.4, 2963.0), (1744.2, 2967.7),
            (1750.3, 2970.8), (1757.2, 2971.9), (1879.6, 2971.9),
            (1886.4, 2972.8), (1892.4, 2975.2), (1897.1, 2978.8),
            (1900.2, 2983.4), (1901.3, 2988.7), (1901.3, 2994.0),
            (1901.3, 2998.6), (1901.2, 3002.3), (1901.2, 3004.7),
            (1901.2, 3005.5), (1901.2, 3061.2), (1901.2, 3065.9),
            (1901.4, 3067.3), (1902.0, 3068.4), (1902.9, 3069.3),
            (1904.0, 3069.9), (1905.4, 3070.1), (1909.2, 3070.1),
            (2025.0, 3070.1),
        ],
    }, {
        "shape_ids": ("4050016",),
        "box": (1540, 2800, 2009, 3200),
        "path": [
            (1554.0, 2817.8), (1555.8, 2818.4), (1560.9, 2820.8),
            (1566.8, 2823.9), (1573.0, 2827.3), (1715.6, 2910.3),
            (1721.5, 2914.9), (1726.8, 2921.0), (1730.9, 2928.1),
            (1733.7, 2935.6), (1734.8, 2943.1), (1735.0, 2950.1),
            (1736.2, 2957.0), (1739.4, 2963.0), (1744.2, 2967.7),
            (1750.3, 2970.8), (1757.2, 2971.9), (1879.6, 2971.9),
            (1886.4, 2972.8), (1892.4, 2975.2), (1897.1, 2978.8),
            (1900.2, 2983.4), (1901.3, 2988.7), (1901.3, 2994.0),
            (1901.3, 2998.6), (1901.2, 3002.3), (1901.2, 3004.7),
            (1901.2, 3005.5), (1901.2, 3061.2), (1901.2, 3065.9),
            (1901.4, 3067.3), (1902.0, 3068.4), (1902.9, 3069.3),
            (1904.0, 3069.9), (1905.4, 3070.1), (1909.2, 3070.1),
            (2025.0, 3070.1),
        ],
    }, {
        "shape_ids": ("4050011",),
        "forward": True,
        "box": (2116.9, 3049.5, 2163.9, 3125.8),
        "path": [
            (2161.8, 3062.0), (2161.8, 3036.0), (2161.8, 3066.0),
            (2161.7, 3068.8), (2161.2, 3069.7), (2160.5, 3070.4),
            (2159.6, 3070.9), (2158.6, 3071.1), (2095.0, 3071.0),
        ],
    }, {
        "shape_ids": ("4050016",),
        "forward": True,
        "box": (2128.7, 3048.8, 2164.7, 3126.5),
        "path": [
            (2095.0, 3071.0), (2158.6, 3071.1), (2159.6, 3070.9),
            (2160.5, 3070.4), (2161.2, 3069.7), (2161.7, 3068.8),
            (2161.8, 3066.0), (2161.8, 3036.0), (2161.8, 3058.0),
        ],
    }],
    ("longbeach", "181"): [{
        "box": (1925, 3035, 1955, 3105),
        "path": [
            (1921.5, 3002.4), (1878.3, 3002.4), (1877.0, 3002.7),
            (1876.3, 3003.2), (1875.8, 3003.8), (1875.4, 3004.5),
            (1875.3, 3005.4), (1875.3, 3073.0),
        ],
    }, {
        "box": (1915, 3240, 1975, 3305),
        "path": [
            (1874.7, 3218.0), (1874.7, 3283.6), (1875.0, 3284.5),
            (1875.4, 3285.4), (1875.9, 3286.2), (1876.5, 3287.0),
            (1877.2, 3287.6), (1878.0, 3288.2), (1878.8, 3288.6),
            (1879.7, 3289.0), (1880.7, 3289.2), (1881.7, 3289.2),
            (1886.0, 3289.2),
        ],
    }],
    ("longbeach", "191"): [{
        "box": (1830, 2995, 1880, 3042),
        "exact": True,
        "path": [
            (1793.9, 2967.0), (1793.9, 2972.2), (1794.0, 2973.1), (1794.2, 2973.5),
            (1794.4, 2973.9), (1794.7, 2974.3), (1795.0, 2974.6), (1795.4, 2974.9),
            (1795.8, 2975.1), (1796.2, 2975.3), (1796.7, 2975.4), (1797.2, 2975.4),
            (1801.5, 2975.4), (1801.9, 2975.5), (1802.4, 2975.6), (1802.8, 2975.7),
            (1803.2, 2976.0), (1803.6, 2976.2), (1803.9, 2976.6), (1804.2, 2976.9),
            (1804.4, 2977.3), (1804.6, 2977.8), (1804.7, 2978.2), (1804.7, 2999.2),
            (1804.8, 2999.6), (1804.9, 3000.1), (1805.0, 3000.5), (1805.2, 3000.9),
            (1805.5, 3001.3), (1805.8, 3001.6), (1806.2, 3001.9), (1806.6, 3002.1),
            (1807.1, 3002.3), (1807.5, 3002.4), (1808.0, 3002.4), (1818.1, 3002.4),
            (1818.6, 3002.5), (1819.0, 3002.6), (1819.5, 3002.7), (1819.9, 3003.0),
            (1820.2, 3003.2), (1820.5, 3003.6), (1820.8, 3003.9), (1821.0, 3004.3),
            (1821.2, 3004.8), (1821.3, 3005.2), (1821.4, 3005.7), (1821.4, 3014.0),
        ],
    }, {
        "box": (1860, 3180, 1945, 3265),
        "path": [
            (1821.0, 3150.5), (1821.0, 3165.0), (1821.0, 3180.0),
            (1820.7, 3194.0), (1820.6, 3203.3), (1820.6, 3209.3),
            (1820.9, 3211.2), (1821.7, 3212.9), (1822.9, 3214.3),
            (1824.4, 3215.3), (1826.2, 3215.9), (1835.0, 3215.9),
            (1845.0, 3215.9), (1855.0, 3215.9), (1865.0, 3215.9),
            (1869.0, 3216.0), (1870.9, 3216.5), (1872.4, 3217.5),
            (1873.6, 3218.9), (1874.4, 3220.6), (1874.7, 3222.5),
            (1874.7, 3228.0), (1874.7, 3233.0), (1874.7, 3238.2),
        ],
    }, {
        "shape_ids": ("1910364",),
        "forward": True,
        "box": (2119.4, 2909.9, 2218.0, 2911.4),
        "path": [
            (2125.8, 2879.9), (2213.6, 2879.9),
        ],
    }, {
        "shape_ids": ("1910378",),
        "forward": True,
        "box": (2168.5, 2909.6, 2256.6, 2911.1),
        "path": [
            (2213.6, 2879.9), (2125.8, 2879.9),
        ],
    }, {
        "shape_ids": ("1910379",),
        "forward": True,
        "box": (2167.3, 2910.2, 2255.9, 2911.7),
        "path": [
            (2125.8, 2879.9), (2213.6, 2879.9),
        ],
    }],
    ("longbeach", "192"): {
        "box": (1860, 3180, 1945, 3265),
        "path": [
            (1821.0, 3163.9), (1821.0, 3178.0), (1820.7, 3192.0),
            (1820.6, 3203.3), (1820.6, 3209.3), (1820.9, 3211.2),
            (1821.7, 3212.9), (1822.9, 3214.3), (1824.4, 3215.3),
            (1826.2, 3215.9), (1835.0, 3215.9), (1845.0, 3215.9),
            (1855.0, 3215.9), (1865.0, 3215.9), (1869.0, 3216.0),
            (1870.9, 3216.5), (1872.4, 3217.5), (1873.6, 3218.9),
            (1874.4, 3220.6), (1874.7, 3222.5), (1874.7, 3231.0),
            (1874.7, 3241.0), (1874.7, 3251.4),
        ],
    },
    ("longbeach", "91"): [{
        "box": (1950, 3255, 2080, 3310),
        "path": [(1980.3, 3267.3), (2075.0, 3267.3)],
    }, {
        "box": (2180, 3250, 2260, 3280),
        "path": [
            (2286.9, 3245.0), (2286.9, 3263.5), (2286.8, 3264.1),
            (2286.7, 3264.6), (2286.5, 3265.1), (2286.3, 3265.6),
            (2285.9, 3266.0), (2285.6, 3266.4), (2285.1, 3266.7),
            (2284.7, 3267.0), (2284.2, 3267.1), (2283.6, 3267.3),
            (2283.1, 3267.3), (2189.0, 3267.3),
        ],
    }, {
        "box": (2140, 2785, 2225, 2960),
        "shape_ids": ("910224", "910225", "910226"),
        "path": [(2217.1, 2797.0), (2217.1, 2957.0)],
    }, {
        "box": (2140, 2785, 2225, 2960),
        "shape_ids": ("910222", "910223"),
        "path": [
            (2217.1, 2797.0), (2217.1, 2876.8), (2216.2, 2878.9),
            (2214.0, 2879.9), (2184.6, 2879.9), (2182.4, 2879.0),
            (2181.5, 2876.8), (2181.6, 2846.1), (2181.4, 2844.6),
            (2180.9, 2843.2), (2180.1, 2842.0), (2179.1, 2841.0),
            (2177.9, 2840.2), (2176.5, 2839.7), (2175.1, 2839.5),
            (2151.6, 2839.5), (2150.9, 2839.6), (2150.2, 2839.9),
            (2149.6, 2840.2), (2149.1, 2840.8), (2148.7, 2841.4),
            (2148.4, 2842.0), (2148.4, 2842.8), (2148.4, 2877.9),
            (2148.7, 2879.0), (2149.5, 2879.7), (2150.5, 2879.9),
            (2214.0, 2879.9), (2216.2, 2880.9), (2217.1, 2883.0),
            (2217.1, 2957.0),
        ],
    }, {
        "box": (2140, 2785, 2225, 2960),
        "shape_ids": ("910227",),
        "path": [
            (2148.4, 2862.0), (2148.4, 2877.9), (2148.7, 2879.0),
            (2149.5, 2879.7), (2150.5, 2879.9), (2214.0, 2879.9),
            (2216.2, 2880.9), (2217.1, 2883.0), (2217.1, 2957.0),
        ],
    }],
    ("longbeach", "121"): [{
        "box": (2150, 3185, 2262, 3273.9),
        "path": [
            (2162.0, 3140.9), (2211.4, 3140.9), (2213.3, 3141.0), (2215.0, 3141.3),
            (2216.4, 3141.8), (2217.4, 3142.4), (2217.9, 3143.1), (2218.0, 3143.5),
            (2218.0, 3149.9), (2218.3, 3151.2), (2218.8, 3152.8), (2219.5, 3154.6),
            (2220.4, 3156.4), (2221.4, 3158.2), (2244.9, 3197.5), (2246.4, 3200.1),
            (2248.2, 3204.4), (2249.6, 3207.0), (2251.1, 3209.6), (2252.6, 3212.2),
            (2253.7, 3213.7), (2255.2, 3215.0), (2257.0, 3216.1), (2258.8, 3216.9),
            (2260.7, 3217.4), (2281.8, 3217.5), (2283.4, 3218.0), (2284.8, 3218.9),
            (2285.9, 3220.2), (2286.6, 3221.7), (2286.9, 3223.4), (2286.9, 3263.5),
            (2286.5, 3265.1), (2285.6, 3266.4), (2284.2, 3267.1), (2283.1, 3267.8),
            (2267.3, 3268.3), (2265.9, 3268.6), (2264.8, 3269.5), (2264.1, 3270.7),
            (2264.0, 3271.6), (2264.0, 3276.2), (2264.3, 3278.4), (2264.9, 3280.8),
            (2265.9, 3282.8), (2268.2, 3286.6), (2269.6, 3288.1), (2271.1, 3288.9),
            (2272.6, 3289.3), (2277.0, 3289.3),
        ],
    }, {
        "box": (2245, 3274, 2276, 3349.8),
        "path": [
            (2279.0, 3289.3), (2286.0, 3289.3), (2292.0, 3289.3),
            (2296.5, 3289.3), (2299.0, 3289.3), (2300.5, 3289.7),
            (2301.5, 3290.2), (2302.4, 3290.9), (2303.1, 3291.7),
            (2303.4, 3292.1), (2304.4, 3293.8), (2305.9, 3296.4),
            (2307.4, 3299.0), (2308.9, 3301.6), (2310.4, 3304.2),
            (2311.9, 3306.8), (2313.4, 3309.4), (2314.9, 3312.0),
            (2315.3, 3312.9), (2315.4, 3313.8), (2315.2, 3314.7),
            (2314.5, 3315.9), (2313.7, 3316.4), (2310.9, 3318.1),
            (2308.3, 3319.6), (2305.6, 3321.1), (2303.0, 3322.5),
            (2300.4, 3324.0), (2297.8, 3325.5), (2295.2, 3327.0),
            (2294.5, 3327.6), (2294.0, 3328.3), (2293.6, 3329.6),
            (2293.7, 3330.6), (2294.0, 3331.4), (2294.9, 3333.0),
            (2296.2, 3335.2), (2297.6, 3337.6), (2299.1, 3340.2),
            (2300.6, 3342.8), (2302.1, 3345.4), (2303.6, 3348.0),
            (2305.1, 3350.6), (2305.7, 3351.9), (2305.7, 3353.1),
            (2305.3, 3354.1), (2304.4, 3354.8), (2303.2, 3355.3),
        ],
    }, {
        "shape_ids": ("1210176", "1210178"),
        "forward": True,
        "box": (1952.9, 3298.5, 1965.7, 3302.2),
        "path": [
            (1921.6, 3337.8), (1904.6, 3337.8), (1903.3, 3337.5),
            (1902.1, 3336.6), (1901.4, 3335.2), (1901.4, 3328.7),
        ],
    }, {
        "shape_ids": ("1210182",),
        "forward": True,
        "box": (1943.3, 3301.4, 1954.5, 3305.0),
        "path": [
            (1901.4, 3328.7), (1901.4, 3335.2), (1902.1, 3336.6),
            (1903.3, 3337.5), (1904.6, 3337.8), (1921.6, 3337.8),
        ],
    }],
    ("longbeach", "131"): {
        "box": (2013, 3040, 2125, 3105),
        "path": [
            (2020.4, 3001.30), (2032.0, 3001.30), (2043.36, 3001.30),
            (2044.16, 3001.36), (2044.93, 3001.54), (2045.65, 3001.81),
            (2046.32, 3002.19), (2046.93, 3002.65), (2047.47, 3003.18),
            (2047.93, 3003.79), (2048.30, 3004.46), (2048.58, 3005.19),
            (2048.75, 3005.95), (2048.81, 3006.76), (2049.80, 3017.90),
            (2050.84, 3029.05), (2050.90, 3029.85), (2051.07, 3030.62),
            (2051.35, 3031.34), (2051.72, 3032.01), (2052.18, 3032.62),
            (2052.72, 3033.16), (2053.33, 3033.62), (2054.00, 3033.99),
            (2054.72, 3034.27), (2055.49, 3034.44), (2070.0, 3034.50),
            (2090.0, 3034.50), (2108.24, 3034.50), (2109.01, 3034.73),
            (2109.73, 3035.01), (2110.40, 3035.38), (2111.01, 3035.84),
            (2111.55, 3036.38), (2112.01, 3036.99), (2112.38, 3037.66),
            (2112.66, 3038.38), (2112.83, 3039.15), (2112.89, 3039.95),
            (2112.89, 3055.0), (2112.89, 3077.5),
        ],
    },
    ("longbeach", "141"): {
        "box": (2305, 2790, 2360, 2870),
        "path": [
            (2319.8, 2770.0), (2319.8, 2774.0), (2319.8, 2778.5),
            (2320.0, 2779.9), (2320.6, 2781.2), (2321.5, 2782.2),
            (2322.6, 2783.0), (2324.0, 2783.4), (2328.0, 2783.4),
            (2333.0, 2783.4), (2338.0, 2783.4), (2343.4, 2783.4),
            (2344.8, 2783.6), (2346.1, 2784.2), (2347.1, 2785.1),
            (2347.9, 2786.3), (2348.3, 2787.6), (2348.3, 2792.0),
            (2348.3, 2799.4),
        ],
    },
    ("longbeach", "171"): [{
        "shape_ids": ("1710195", "1710196"),
        "box": (1800, 3150, 2320, 3440),
        "path": [
            (1804.8, 3116.4), (1806.1, 3116.6), (1807.1, 3117.3),
            (1807.8, 3118.3), (1808.1, 3119.6), (1808.1, 3134.0),
            (1808.4, 3135.3), (1809.1, 3136.3), (1810.1, 3137.0),
            (1811.4, 3137.2), (1813.2, 3137.2), (1939.9, 3137.2),
            (2147.8, 3139.0), (2158.6, 3139.7), (2160.0, 3140.0),
            (2161.4, 3140.7), (2162.6, 3141.6), (2163.5, 3142.7),
            (2179.6, 3170.7), (2186.3, 3182.2), (2187.2, 3183.5),
            (2188.3, 3184.7), (2189.5, 3185.8), (2190.7, 3186.7),
            (2242.9, 3217.1), (2244.2, 3217.8), (2245.8, 3218.3),
            (2247.4, 3218.7), (2248.9, 3218.8), (2282.1, 3218.8),
            (2283.4, 3219.1), (2284.4, 3219.8), (2285.2, 3220.8),
            (2285.5, 3222.1), (2285.9, 3231.9), (2286.9, 3240.2),
            (2286.9, 3263.5), (2286.6, 3265.0), (2285.8, 3266.2),
            (2284.6, 3267.0), (2283.1, 3267.3), (2274.4, 3268.4),
            (2267.3, 3268.3), (2266.0, 3268.6), (2265.0, 3269.3),
            (2264.3, 3270.3), (2264.0, 3271.6), (2264.0, 3276.2),
            (2264.1, 3277.7), (2264.5, 3279.3), (2265.0, 3280.9),
            (2265.6, 3282.3), (2276.9, 3301.9), (2365.7, 3455.7),
            (2366.1, 3456.9), (2366.0, 3458.1), (2365.5, 3459.2),
            (2364.5, 3460.1), (2349.5, 3468.8),
        ],
    }, {
        "shape_ids": ("1710197",),
        "box": (1800, 3150, 2190, 3220),
        "path": [
            (1804.8, 3116.4), (1806.1, 3116.6), (1807.1, 3117.3),
            (1807.8, 3118.3), (1808.1, 3119.6), (1808.1, 3134.0),
            (1808.4, 3135.3), (1809.1, 3136.3), (1810.1, 3137.0),
            (1811.4, 3137.2), (1813.2, 3137.2), (1939.9, 3137.2),
            (2149.2, 3137.3), (2156.4, 3137.3), (2158.5, 3136.9),
            (2160.2, 3135.7), (2161.4, 3134.0), (2161.8, 3131.9),
            (2161.8, 3127.0),
        ],
    }],
    ("longbeach", "172"): [{
        "box": (2290, 2500, 2345, 2740),
        "path": [(2319.8, 2576.1), (2319.8, 2694.5)],
    }, {
        "box": (1940, 3180, 2070, 3310),
        "path": [
            (2064.0, 3138.5), (1906.5, 3138.5), (1906.0, 3138.5),
            (1905.5, 3138.7), (1905.0, 3138.8), (1904.6, 3139.1),
            (1904.2, 3139.4), (1903.8, 3139.7), (1903.5, 3140.1),
            (1903.3, 3140.6), (1903.1, 3141.1), (1903.0, 3141.6),
            (1902.9, 3142.1), (1902.9, 3252.3),
        ],
    }, {
        "shape_ids": ("1720123",),
        "forward": True,
        "box": (2303.7, 2830.0, 2349.3, 2856.1),
        "path": [
            (2317.2, 2783.6), (2315.7, 2784.8), (2315.1, 2786.5),
            (2315.0, 2814.9), (2314.7, 2816.4), (2313.7, 2817.6),
            (2312.2, 2818.1), (2299.1, 2818.2),
        ],
    }, {
        "shape_ids": ("1720125",),
        "forward": True,
        "box": (2301.5, 2819.4, 2319.2, 2856.3),
        "path": [
            (2299.1, 2818.2), (2312.2, 2818.1), (2313.7, 2817.6),
            (2314.7, 2816.4), (2315.0, 2814.9), (2315.1, 2786.5),
            (2315.7, 2784.8), (2317.2, 2783.6),
        ],
    }, {
        "shape_ids": ("1720126",),
        "forward": True,
        "box": (2301.5, 2795.5, 2349.8, 2856.3),
        "path": [
            (2299.1, 2818.2), (2312.2, 2818.1), (2313.7, 2817.6),
            (2314.7, 2816.4), (2315.0, 2814.9), (2315.1, 2786.5),
            (2315.7, 2784.8), (2317.2, 2783.6),
        ],
    }],
    ("longbeach", "173"): [{
        "box": (2290, 2500, 2345, 2740),
        "path": [(2319.8, 2576.1), (2319.8, 2696.3)],
    }, {
        "box": (1940, 3180, 2070, 3310),
        "path": [
            (2061.0, 3138.5), (1906.5, 3138.5), (1906.0, 3138.5),
            (1905.5, 3138.7), (1905.0, 3138.8), (1904.6, 3139.1),
            (1904.2, 3139.4), (1903.8, 3139.7), (1903.5, 3140.1),
            (1903.3, 3140.6), (1903.1, 3141.1), (1903.0, 3141.6),
            (1902.9, 3142.1), (1902.9, 3252.3),
        ],
    }],
    ("torrance", "6"): {
        "box": (1320, 2950, 1400, 3010),
        "path": [
            (1321.0, 2941.0), (1335.0, 2941.0), (1350.0, 2941.0),
            (1362.0, 2941.0), (1366.5, 2939.0), (1368.3, 2934.0),
            (1368.5, 2925.0), (1368.5, 2910.5),
        ],
    },
    ("gtfs_bus", "344"): {
        "box": (1105, 3262, 1225, 3450),
        "path": [
            (1162.7, 3271.7), (1152.2, 3289.9), (1151.1, 3294.3),
            (1163.4, 3317.9), (1160.0, 3324.6), (1139.2, 3336.6),
            (1133.1, 3337.4), (1129.3, 3334.3), (1123.3, 3323.9),
            (1118.0, 3319.3), (1103.4, 3326.9), (1102.9, 3336.8),
            (1109.6, 3348.4), (1118.6, 3351.8), (1165.8, 3351.8),
            (1170.3, 3351.0), (1197.5, 3335.4), (1170.3, 3351.0),
            (1165.8, 3351.8), (1118.6, 3351.8),
        ],
    },
    ("bigbluebus", "4112"): [{
        "box": (1128.1, 1990, 1215, 2060),
        "path": [
            (1201.7, 2037.5), (1201.7, 2009.2), (1201.5, 2008.2),
            (1201.1, 2007.3), (1200.4, 2006.6), (1199.6, 2006.2),
            (1198.6, 2005.9), (1197.6, 2006.0), (1196.7, 2006.4),
            (1141.7, 2040.45),
        ],
    }, {
        "box": (960, 1965, 1128, 2100),
        "path": [
            (1140.0, 2041.5), (1050.2, 2097.2), (1047.2, 2098.6),
            (1044.1, 2099.3), (1041.0, 2099.2), (1038.0, 2098.4),
            (1035.2, 2097.0), (1032.8, 2095.0), (1030.8, 2092.3),
            (999.2, 2037.4), (998.2, 2035.1), (997.8, 2032.8),
            (997.9, 2030.5), (998.5, 2028.2), (999.6, 2026.2),
            (1001.1, 2024.4), (1003.1, 2022.9), (1024.9, 2010.4),
            (1005.6, 2021.6), (1002.8, 2022.8), (999.8, 2023.3),
            (996.8, 2023.2), (994.0, 2022.5), (991.4, 2021.1),
            (989.1, 2019.1), (987.2, 2016.6), (952.2, 1956.1),
        ],
    }],
    ("bigbluebus", "4111"): {
        "box": (840, 1985, 1015, 2236),
        "path": [
            (869.6, 1976.5), (888.2, 2009.7), (895.0, 2021.4), (895.2, 2021.9),
            (895.3, 2022.4), (895.2, 2023.0), (895.1, 2023.5), (894.9, 2024.0),
            (894.5, 2024.4), (894.1, 2024.7), (880.2, 2032.7), (879.8, 2033.0),
            (879.5, 2033.4), (879.2, 2033.9), (879.1, 2034.4), (879.1, 2034.9),
            (879.1, 2035.5), (879.4, 2036.0), (895.4, 2063.7), (896.0, 2065.2),
            (896.3, 2066.6), (896.2, 2068.1), (895.8, 2069.5), (895.2, 2070.8),
            (894.2, 2072.0), (893.0, 2072.9), (845.3, 2100.4), (844.4, 2101.1),
            (843.7, 2101.9), (843.2, 2102.9), (843.0, 2103.9), (842.9, 2105.0),
            (843.1, 2106.1), (843.5, 2107.1), (866.2, 2146.8), (866.8, 2147.5),
            (867.5, 2148.1), (868.3, 2148.6), (869.2, 2148.8), (870.1, 2148.9),
            (871.1, 2148.7), (871.9, 2148.3), (889.0, 2138.5), (889.5, 2138.3),
            (890.1, 2138.2), (890.6, 2138.3), (891.1, 2138.4), (891.6, 2138.6),
            (892.0, 2139.0), (892.3, 2139.4), (921.3, 2189.4), (921.6, 2189.8),
            (922.0, 2190.2), (922.5, 2190.4), (923.0, 2190.6), (923.5, 2190.6),
            (924.1, 2190.5), (924.6, 2190.3), (951.6, 2174.7), (952.9, 2174.1),
            (954.2, 2173.9), (955.5, 2173.9), (956.8, 2174.3), (957.9, 2174.9),
            (959.0, 2175.7), (959.8, 2176.9), (964.6, 2185.5), (965.2, 2186.8),
            (965.4, 2188.1), (965.4, 2189.4), (965.0, 2190.7), (964.4, 2191.9),
            (963.6, 2192.9), (962.4, 2193.7), (935.8, 2209.1), (919.3, 2218.6),
            (919.0, 2218.9), (918.8, 2219.2), (918.7, 2219.5), (918.7, 2219.9),
            (918.8, 2220.2), (919.0, 2220.6), (919.3, 2220.8), (928.5, 2226.1),
            (941.0, 2233.6),
        ],
    },
    ("bigbluebus", "4113"): [{
        "box": (730, 2020, 800, 2084),
        "path": [
            (721.5, 1978.9), (706.8, 1987.4), (705.9, 1988.1), (705.4, 1989.0),
            (705.1, 1989.8), (705.1, 1990.7), (705.2, 1991.5), (705.4, 1992.2),
            (705.6, 1992.7), (751.7, 2072.3), (752.4, 2073.9), (752.7, 2075.5),
            (752.6, 2077.2),
        ],
    }, {
        "box": (730, 2084.01, 800, 2108),
        "path": [
            (752.2, 2078.7), (751.4, 2080.2), (750.3, 2081.4), (748.9, 2082.4),
            (747.0, 2083.5), (737.1, 2089.4), (739.0, 2089.7), (741.3, 2088.7),
            (743.7, 2088.2), (746.1, 2088.3), (748.4, 2088.8), (750.6, 2089.9),
            (752.5, 2091.4), (754.1, 2093.4), (762.1, 2107.0), (762.7, 2108.3),
            (763.0, 2109.6), (762.9, 2110.9), (762.6, 2112.2), (762.0, 2113.4),
            (761.2, 2114.4), (760.0, 2115.2), (747.9, 2122.5), (739.7, 2108.9),
            (739.2, 2108.2), (738.6, 2107.7), (737.9, 2107.4), (737.2, 2107.2),
            (736.4, 2107.2), (735.6, 2107.3), (734.9, 2107.6), (733.6, 2108.4),
            (732.6, 2108.9), (732.0, 2109.4), (731.5, 2110.0), (731.1, 2110.7),
            (730.9, 2111.5), (730.9, 2112.3), (731.0, 2113.1), (731.3, 2113.8),
            (749.0, 2138.0),
        ],
    }, {
        "box": (730, 2108.01, 856, 2192),
        "path": [
            (749.0, 2138.0), (793.9, 2210.9), (794.5, 2211.7), (795.3, 2212.3),
            (796.1, 2212.7), (797.0, 2213.0),
        ],
    }, {
        "box": (856.01, 2165, 950, 2300),
        "shape_ids": ('28288',),
        "path": [
            (797.0, 2213.0), (798.0, 2213.0), (798.9, 2212.8), (799.8, 2212.4),
            (811.5, 2205.7), (812.4, 2205.3), (813.3, 2205.2), (814.3, 2205.2),
            (815.2, 2205.4), (816.0, 2205.9), (816.7, 2206.5), (817.3, 2207.3),
            (821.4, 2214.4), (821.8, 2215.2), (822.1, 2216.0), (822.2, 2216.9),
            (822.2, 2217.7), (822.1, 2218.6), (821.8, 2219.4), (821.4, 2220.2),
            (817.7, 2226.6), (817.5, 2227.0), (817.4, 2227.5), (817.3, 2227.9),
            (817.3, 2228.4), (817.4, 2228.8), (817.5, 2229.2), (817.7, 2229.7),
            (817.9, 2229.9), (818.2, 2230.3), (818.5, 2230.7), (818.8, 2231.1),
            (819.2, 2231.5), (819.6, 2231.8), (820.1, 2232.0), (820.5, 2232.3),
            (848.4, 2244.3), (848.5, 2244.4), (848.6, 2244.4), (848.7, 2244.4),
            (848.8, 2244.5), (848.9, 2244.5), (849.0, 2244.6), (849.2, 2244.6),
            (860.4, 2248.5), (861.0, 2248.8), (861.4, 2249.3), (861.6, 2249.9),
            (861.7, 2250.5), (861.6, 2251.1), (861.2, 2251.6), (860.7, 2252.0),
            (829.6, 2270.0), (829.2, 2270.3), (828.9, 2270.7), (828.6, 2271.1),
            (828.5, 2271.6), (828.4, 2272.1), (830.3, 2276.3), (832.2, 2280.2),
            (820.0, 2287.3), (819.6, 2287.6), (819.2, 2288.0), (819.0, 2288.5),
            (818.9, 2289.0), (818.8, 2289.5), (818.9, 2290.1), (819.2, 2290.6),
            (828.6, 2307.0), (829.0, 2307.4), (829.4, 2307.8), (829.9, 2308.0),
            (830.4, 2308.2), (830.9, 2308.2), (831.4, 2308.1), (831.9, 2307.9),
            (832.3, 2307.6), (832.6, 2307.4), (832.8, 2307.0), (833.0, 2306.7),
            (833.2, 2306.3), (833.3, 2305.9), (833.3, 2305.5), (833.3, 2282.8),
        ],
    }, {
        "box": (856.01, 2165, 950, 2300),
        "shape_ids": ('28291',),
        "path": [
            (797.0, 2213.0), (798.0, 2213.0), (798.9, 2212.8), (799.8, 2212.4),
            (811.5, 2205.7), (812.4, 2205.3), (813.3, 2205.2), (814.3, 2205.2),
            (815.2, 2205.4), (816.0, 2205.9), (816.7, 2206.5), (817.3, 2207.3),
            (821.4, 2214.4), (821.8, 2215.2), (822.1, 2216.0), (822.2, 2216.9),
            (822.2, 2217.7), (822.1, 2218.6), (821.8, 2219.4), (821.4, 2220.2),
            (817.7, 2226.6), (817.5, 2227.0), (817.4, 2227.5), (817.3, 2227.9),
            (817.3, 2228.4), (817.4, 2228.8), (817.5, 2229.2), (817.7, 2229.7),
            (817.9, 2229.9), (818.2, 2230.3), (818.5, 2230.7), (818.8, 2231.1),
            (819.2, 2231.5), (819.6, 2231.8), (820.1, 2232.0), (820.5, 2232.3),
            (848.4, 2244.3), (848.5, 2244.4), (848.6, 2244.4), (848.7, 2244.4),
            (848.8, 2244.5), (848.9, 2244.5), (849.0, 2244.6), (849.2, 2244.6),
            (860.4, 2248.5), (861.0, 2248.8), (861.4, 2249.3), (861.6, 2249.9),
            (861.7, 2250.5), (861.6, 2251.1), (861.2, 2251.6), (860.7, 2252.0),
            (829.6, 2270.0), (829.2, 2270.3), (828.9, 2270.7), (828.6, 2271.1),
            (828.5, 2271.6), (828.4, 2272.1), (828.5, 2272.6), (828.7, 2273.1),
            (833.0, 2281.6), (833.1, 2281.8), (833.1, 2281.9), (833.2, 2282.1),
            (833.3, 2282.3), (833.3, 2282.5), (833.3, 2282.6), (833.3, 2282.8),
            (833.3, 2305.5), (833.3, 2305.9), (833.2, 2306.3), (833.0, 2306.7),
            (832.8, 2307.0), (832.6, 2307.4), (832.3, 2307.6), (831.9, 2307.9),
            (831.4, 2308.1), (830.9, 2308.2), (830.4, 2308.2), (829.9, 2308.0),
            (829.4, 2307.8), (829.0, 2307.4), (828.6, 2307.0), (819.2, 2290.6),
            (818.9, 2289.4),
        ],
    }, {
        "box": (856.01, 2165, 950, 2300),
        "shape_ids": ('28290',),
        "path": [
            (797.0, 2213.0), (798.0, 2213.0), (798.9, 2212.8), (799.8, 2212.4),
            (811.5, 2205.7), (812.4, 2205.3), (813.3, 2205.2), (814.3, 2205.2),
            (815.2, 2205.4), (816.0, 2205.9), (816.7, 2206.5), (817.3, 2207.3),
            (821.4, 2214.4), (821.8, 2215.2), (822.1, 2216.0), (822.2, 2216.9),
            (822.2, 2217.7), (822.1, 2218.6), (821.8, 2219.4), (821.4, 2220.2),
            (817.7, 2226.6), (817.5, 2227.0), (817.4, 2227.5), (817.3, 2227.9),
            (817.3, 2228.4), (817.4, 2228.8), (817.5, 2229.2), (817.7, 2229.7),
            (817.9, 2229.9), (818.2, 2230.3), (818.5, 2230.7), (818.8, 2231.1),
            (819.2, 2231.5), (819.6, 2231.8), (820.1, 2232.0), (820.5, 2232.3),
            (848.4, 2244.3), (848.5, 2244.4), (848.6, 2244.4), (848.7, 2244.4),
            (848.8, 2244.5), (848.9, 2244.5), (849.0, 2244.6), (849.2, 2244.6),
            (860.4, 2248.5), (861.0, 2248.8), (861.4, 2249.3), (861.6, 2249.9),
            (861.7, 2250.5), (861.6, 2251.1), (861.2, 2251.6), (860.7, 2252.0),
            (829.6, 2270.0), (829.2, 2270.3), (828.9, 2270.7), (828.6, 2271.1),
            (828.5, 2271.6), (828.4, 2272.1), (828.5, 2272.6), (828.7, 2273.1),
            (833.0, 2281.6), (833.1, 2281.8), (833.1, 2281.9), (833.2, 2282.1),
            (833.3, 2282.3), (833.3, 2282.5), (833.3, 2282.6), (833.3, 2282.8),
            (833.3, 2283.5),
        ],
    }, {
        "shape_ids": ("28288",),
        "forward": True,
        "box": (874.6, 1909.8, 916.3, 1925.4),
        "path": [
            (862.5, 1889.2), (901.0, 1889.4), (903.3, 1888.5), (906.4, 1885.3),
        ],
    }, {
        "shape_ids": ("28290", "28291"),
        "forward": True,
        "box": (874.5, 1908.9, 916.5, 1923.5),
        "path": [
            (906.4, 1885.3), (903.3, 1888.5), (901.0, 1889.4), (862.5, 1889.2),
        ],
    }],
    ("bigbluebus", "4106"): {
        "box": (600, 1930, 740, 2072),
        "path": [
            (714.6, 2085.2), (657.1, 1983.5), (656.8, 1982.6),
            (656.8, 1981.8), (657.1, 1981.2), (657.9, 1980.6),
            (673.7, 1971.5), (674.4, 1970.9), (674.8, 1970.2),
            (674.8, 1969.5), (674.4, 1968.6), (666.2, 1954.5),
            (665.7, 1953.7), (665.0, 1953.4), (664.2, 1953.3),
            (663.4, 1953.7), (647.3, 1963.0), (645.9, 1964.0),
            (644.9, 1965.2), (644.4, 1966.7), (644.2, 1968.4),
            (644.2, 1986.6), (644.0, 1988.3), (643.4, 1989.8),
            (642.4, 1991.0), (641.0, 1992.1), (628.6, 1999.3),
            (628.1, 1999.4), (627.8, 1999.4), (627.6, 1999.1),
            (627.5, 1998.6), (627.5, 1921.9), (627.4, 1921.0),
            (627.0, 1920.3), (626.3, 1920.0), (625.4, 1919.8),
            (607.0, 1919.8),
        ],
    },
    ("bigbluebus", "4098"): {           # Big Blue Bus 1
        "exact": True,
        "box": (772, 2031, 837, 2104),
        "path": [
            (837.9, 2032.7), (810.2, 2048.7), (829.1, 2081.6), (829.8, 2084.3),
            (829.4, 2086.5), (828.0, 2088.9), (817.9, 2095.1), (815.9, 2097.8),
            (815.3, 2101.1), (816.2, 2105.3), (819.4, 2111.2), (819.4, 2112.9),
            (818.7, 2114.4), (817.2, 2115.7), (804.6, 2122.9), (803.0, 2124.5),
            (802.5, 2126.2), (802.8, 2127.9), (807.3, 2135.8),
        ],
    },
    ("gtfs_bus", "182"): [{
        "shape_ids": ("1820042_JUNE26", "1820044_JUNE26"),
        "box": (1590, 1600, 1640, 1655),
        "path": [
            (1587.9, 1651.7), (1587.9, 1645.7), (1587.9, 1639.7),
            (1587.9, 1633.7), (1587.9, 1627.7), (1587.9, 1621.7),
            (1587.9, 1615.7), (1587.9, 1609.7), (1587.9, 1603.7),
            (1588.0, 1597.2), (1588.5, 1595.9), (1589.4, 1594.9),
            (1591.2, 1594.4), (1594.9, 1594.4), (1597.9, 1594.4),
            (1600.9, 1594.4), (1602.2, 1594.7), (1603.3, 1595.5),
            (1604.0, 1596.7), (1604.1, 1598.7), (1604.1, 1601.7),
            (1604.4, 1603.0), (1605.3, 1604.1), (1606.5, 1604.8),
            (1607.4, 1604.9), (1611.0, 1604.9), (1614.0, 1604.9),
            (1616.0, 1605.4), (1617.4, 1606.1), (1618.5, 1607.1),
            (1619.2, 1608.3), (1619.8, 1609.5), (1620.2, 1610.1),
            (1621.3, 1612.1), (1622.8, 1614.7), (1624.3, 1617.3),
            (1625.7, 1619.9), (1627.2, 1622.5), (1628.7, 1625.1),
            (1630.2, 1627.8), (1631.6, 1630.4), (1633.1, 1633.0),
            (1634.6, 1635.6), (1636.1, 1638.2), (1637.5, 1640.8),
            (1639.0, 1643.4), (1640.0, 1645.0),
        ],
    }, {
        "shape_ids": ("1820017_JUNE26", "1820040_JUNE26", "1820045_JUNE26"),
        "box": (1540, 1595, 1645, 1700),
        "path": [
            (1620.2, 1610.1), (1619.9, 1609.5), (1619.4, 1608.7), (1618.8, 1607.5),
            (1618.3, 1606.9), (1617.8, 1606.4), (1617.1, 1605.9), (1616.4, 1605.5),
            (1615.6, 1605.2), (1614.8, 1605.0), (1614.0, 1604.9), (1607.4, 1604.9),
            (1606.7, 1604.9), (1606.0, 1604.6), (1605.4, 1604.2), (1604.9, 1603.7),
            (1604.5, 1603.1), (1604.2, 1602.4), (1604.1, 1601.7), (1604.1, 1597.7),
            (1604.0, 1596.9), (1603.8, 1596.2), (1603.4, 1595.6), (1602.9, 1595.1),
            (1602.3, 1594.7), (1601.6, 1594.5), (1600.9, 1594.4), (1591.2, 1594.4),
            (1590.5, 1594.5), (1589.8, 1594.7), (1589.2, 1595.1), (1588.6, 1595.6),
            (1588.3, 1596.2), (1588.0, 1596.9), (1587.9, 1597.7), (1587.9, 1678.8),
            (1587.8, 1679.5), (1587.6, 1680.2), (1587.2, 1680.8), (1586.7, 1681.3),
            (1586.1, 1681.7), (1585.4, 1681.9), (1584.7, 1682.0), (1573.4, 1682.0),
        ],
    }, {
        "shape_ids": ("1820039_JUNE26",),
        "box": (1540, 1595, 1645, 1700),
        "path": [
            (1620.2, 1610.1), (1632.9, 1632.6), (1645.5, 1655.0),
        ],
    }, {
        "box": (1865, 1722, 1935, 1800),
        "path": [
            (1907.57, 1737.5), (1907.57, 1760.0), (1907.57, 1788.26),
            (1907.61, 1788.74), (1907.71, 1789.20), (1907.88, 1789.64),
            (1908.10, 1790.04), (1908.38, 1790.40), (1908.70, 1790.72),
            (1909.07, 1791.00), (1909.47, 1791.22), (1909.90, 1791.38),
            (1910.36, 1791.48), (1910.85, 1791.52), (1914.99, 1791.49),
            (1915.47, 1791.45), (1915.93, 1791.35), (1916.36, 1791.18),
            (1916.76, 1790.95), (1917.13, 1790.68), (1917.45, 1790.35),
            (1917.73, 1789.99), (1917.95, 1789.58), (1918.12, 1789.15),
            (1918.22, 1788.69), (1918.26, 1788.21), (1918.26, 1760.0),
            (1918.26, 1730.40), (1918.32, 1729.60), (1918.49, 1728.83),
            (1918.77, 1728.11), (1919.14, 1727.44), (1919.60, 1726.83),
            (1920.14, 1726.29), (1920.75, 1725.83), (1921.42, 1725.46),
            (1922.14, 1725.18), (1922.91, 1725.01), (1923.71, 1724.95),
            (1928.0, 1724.95),
        ],
    }],
    ("torrance", "13"): [{
        "box": (1140, 2788, 1186, 2860),
        "path": [
            (1156.0, 2760.0), (1152.0, 2759.0), (1148.0, 2759.5), (1145.5, 2761.0),
            (1144.7, 2764.0), (1144.5, 2772.0), (1144.5, 2782.0),
            (1144.5, 2790.0), (1143.7, 2794.5), (1141.0, 2797.0),
            (1137.0, 2799.0), (1132.0, 2801.0), (1129.0, 2803.0),
            (1125.5, 2805.5), (1123.0, 2807.0), (1121.5, 2809.0),
            (1121.5, 2811.0), (1122.0, 2813.0), (1123.2, 2815.5),
            (1124.5, 2817.0), (1126.5, 2820.0), (1127.5, 2823.0),
            (1130.0, 2826.0), (1131.5, 2829.0), (1133.0, 2832.0),
            (1134.5, 2835.0), (1136.5, 2838.0), (1137.5, 2840.0),
            (1139.0, 2842.0), (1140.5, 2845.0), (1142.0, 2848.0),
            (1144.5, 2851.0),
        ],
    }, {
        "box": (1500, 2780, 1680, 2865),
        "exact": True,
        "path": [
            (1503.0, 2762.2), (1535.2, 2762.2), (1536.6, 2762.5), (1537.7, 2763.3),
            (1538.3, 2764.5), (1538.5, 2765.5), (1538.5, 2776.4), (1538.7, 2777.1),
            (1539.3, 2777.6), (1539.8, 2777.7), (1574.0, 2777.7), (1576.1, 2777.3),
            (1578.2, 2776.2), (1580.4, 2774.5), (1582.5, 2772.5), (1584.6, 2770.6),
            (1586.8, 2768.9), (1588.9, 2767.8), (1591.0, 2767.4), (1611.3, 2767.4),
            (1612.7, 2767.7), (1613.8, 2768.5), (1614.4, 2769.6), (1614.6, 2770.5),
            (1614.6, 2777.0), (1615.1, 2778.5), (1615.9, 2779.8), (1617.1, 2780.8),
            (1618.4, 2781.4), (1620.0, 2781.7), (1662.0, 2781.7),
        ],
    }],
    ("torrance", "7"): {
        "exact": True,
        "box": (1265, 2925, 1490, 3060),
        "path": [
            (1270.00, 2968.09), (1314.90, 2968.09), (1318.22, 2968.09), (1319.42, 2967.86),
            (1320.48, 2967.24), (1321.24, 2966.31), (1321.53, 2965.17), (1321.48, 2944.04),
            (1321.71, 2942.90), (1322.34, 2941.97), (1323.27, 2941.34), (1324.41, 2941.11),
            (1366.33, 2941.11), (1367.47, 2941.34), (1368.40, 2941.97), (1369.02, 2942.90),
            (1369.25, 2944.04), (1368.93, 2984.38), (1369.33, 2987.41), (1370.48, 2990.19),
            (1372.31, 2992.58), (1374.74, 2994.44), (1443.73, 3034.27), (1455.00, 3040.75),
        ],
    },
    ("torrance", "8"): {
        "box": (1100, 2300, 1400, 2830),
        "path": [
            (1226.9, 2392.5), (1231.3, 2392.5), (1231.3, 2480.0),
            (1214.1, 2480.0), (1179.1, 2480.0), (1177.7, 2480.3),
            (1176.6, 2481.1), (1175.9, 2482.2), (1175.6, 2483.6),
            (1175.6, 2552.1), (1176.1, 2554.4), (1177.3, 2556.3),
            (1179.2, 2557.6), (1181.6, 2558.1), (1217.7, 2558.1),
            (1220.0, 2558.6), (1221.9, 2559.8), (1223.2, 2561.7),
            (1223.7, 2564.1), (1223.7, 2576.8), (1223.5, 2753.4),
            (1224.0, 2755.8), (1225.3, 2757.7), (1227.2, 2759.0),
            (1229.5, 2759.4), (1307.5, 2759.4), (1311.3, 2759.4),
            (1311.3, 2784.3), (1311.3, 2800.6), (1311.6, 2802.0),
            (1312.3, 2803.1), (1313.4, 2803.8), (1314.7, 2804.1),
            (1319.4, 2804.1), (1320.3, 2804.3), (1321.0, 2804.8),
            (1321.5, 2805.5), (1321.7, 2806.4), (1321.7, 2808.6),
            (1321.7, 2830.0),
        ],
    },
    ("torrance", "9"): [{
        "shape_ids": ("shp-9-01",),
        "exact": True,
        "box": (1545, 3100, 1760, 3200),
        "path": [
            (1544.0, 3097.8), (1685.1, 3097.8), (1686.2, 3097.7), (1687.1, 3097.2),
            (1687.8, 3096.5), (1688.2, 3095.6), (1688.4, 3094.6), (1688.4, 3058.6),
            (1685.9, 3054.5),
        ],
    }, {
        "box": (1296, 2988, 1372, 3062),
        "path": [
            (1368.5, 2940.5), (1355.0, 2940.5), (1340.0, 2940.5),
            (1325.0, 2940.5), (1310.0, 2940.5), (1298.0, 2940.5),
            (1291.0, 2941.5), (1287.0, 2943.5), (1285.2, 2947.0),
            (1284.7, 2952.0), (1284.7, 2960.0), (1284.7, 2968.0),
            (1284.7, 2976.0), (1284.7, 2983.0), (1285.4, 2986.5),
            (1286.0, 2988.0), (1289.5, 2990.5), (1294.0, 2993.5),
            (1300.0, 2996.5), (1304.5, 2999.5), (1310.5, 3002.5),
            (1315.0, 3005.5), (1320.5, 3008.5),
        ],
    }],
    ("torrance", "4X"): [{
        "exact": True,
        "box": (1490, 2690, 1620, 2975),
        "path": [
            (1575.00, 2690.00), (1575.00, 2765.00), (1569.00, 2777.75),
            (1545.00, 2777.75), (1544.75, 2778.50), (1542.00, 2780.50),
            (1540.75, 2783.25), (1540.75, 2889.25), (1540.00, 2891.25),
            (1538.75, 2892.50), (1536.50, 2893.50), (1509.00, 2894.00),
            (1507.50, 2893.50), (1489.00, 2893.50), (1482.25, 2894.25),
            (1475.50, 2897.00), (1463.30, 2904.15),
        ],
    }, {
        "box": (1405, 2925, 1490, 2975),
        "path": [
            (1463.30, 2904.15), (1462.04, 2904.88), (1459.44, 2906.38),
            (1456.84, 2907.88), (1454.24, 2909.38), (1453.31, 2909.92),
            (1452.35, 2910.45), (1451.38, 2910.97), (1450.39, 2911.47),
            (1449.38, 2911.94), (1448.36, 2912.36), (1447.33, 2912.73),
            (1446.29, 2913.04), (1445.24, 2913.27), (1444.18, 2913.41),
            (1443.11, 2913.46), (1431.88, 2913.46), (1430.99, 2913.40),
            (1430.15, 2913.21), (1429.35, 2912.91), (1428.62, 2912.50),
            (1427.95, 2912.00), (1427.36, 2911.40), (1426.85, 2910.74),
            (1426.44, 2910.00), (1426.14, 2909.21), (1425.95, 2908.36),
            (1425.89, 2907.48), (1425.90, 2893.00), (1425.89, 2907.48),
            (1425.82, 2908.36), (1425.63, 2909.21), (1425.33, 2910.00),
            (1424.92, 2910.74), (1424.42, 2911.40), (1423.83, 2912.00),
            (1423.16, 2912.50), (1422.42, 2912.91), (1421.63, 2913.21),
            (1420.78, 2913.40), (1419.90, 2913.46), (1405.00, 2913.46),
        ],
    }, {
        "box": (1320, 2950, 1405, 3040),
        "path": [
            (1405.00, 2913.46), (1328.23, 2913.46), (1327.27, 2913.53),
            (1326.35, 2913.74), (1325.49, 2914.07), (1324.69, 2914.51),
            (1323.97, 2915.06), (1323.33, 2915.70), (1322.78, 2916.42),
            (1322.34, 2917.22), (1322.01, 2918.08), (1321.80, 2919.00),
            (1321.73, 2919.96), (1321.20, 2986.40),
        ],
    }, {
        "shape_ids": ("shp-4X-05",),
        "forward": True,
        "box": (1611.2, 2324.0, 1615.4, 2401.9),
        "path": [
            (1598.2, 2347.2), (1598.2, 2273.2),
        ],
    }, {
        "shape_ids": ("shp-4X-55",),
        "forward": True,
        "box": (1609.8, 2323.3, 1613.8, 2399.6),
        "path": [
            (1598.2, 2273.2), (1598.2, 2347.2),
        ],
    }],
    ("metrolink", "Antelope Valley Line"): {
        "box": (670, 425, 975, 763),
        "path": [
            (950.0, 831.8), (914.8, 811.5), (912.5, 810.3), (910.0, 809.2),
            (907.3, 808.1), (904.5, 807.1), (901.5, 806.2), (898.5, 805.4),
            (895.5, 804.7), (892.5, 804.1), (889.6, 803.7), (886.8, 803.5),
            (884.3, 803.4), (836.3, 803.6), (833.7, 803.6), (831.2, 803.5),
            (828.7, 803.0), (826.1, 802.3), (823.5, 801.3), (821.0, 800.2),
            (818.6, 798.8), (816.3, 797.2), (814.1, 795.4), (812.2, 793.6),
            (810.6, 791.6), (809.2, 789.5), (762.7, 709.0), (752.7, 691.7),
            (705.1, 401.7),
        ],
    },
    ("gtfs_bus", "296"): {
        "box": (1470, 1250, 1557, 1393),
        "path": [
            (1505.5, 1437.0), (1490.3, 1407.8), (1489.8, 1406.7),
            (1489.6, 1405.4), (1489.7, 1404.2), (1490.1, 1403.1),
            (1490.7, 1402.0), (1491.5, 1401.1), (1492.5, 1400.3),
            (1564.7, 1359.5), (1565.8, 1358.8), (1566.6, 1357.9),
            (1567.1, 1356.8), (1567.4, 1355.7), (1567.5, 1354.5),
            (1567.3, 1353.3), (1566.8, 1352.1), (1563.9, 1347.1),
            (1555.5, 1335.7), (1555.0, 1334.7), (1554.1, 1333.2),
            (1553.0, 1331.3), (1552.3, 1330.3), (1551.4, 1329.6),
            (1550.4, 1329.1), (1549.2, 1328.8), (1548.1, 1328.8),
            (1546.9, 1329.0), (1545.7, 1329.6), (1497.0, 1357.7),
        ],
    },
    ("gtfs_bus", "120"): [{
        "box": (1712, 2495, 1800, 2540),
        "path": [
            (1722.0, 2485.1), (1754.8, 2485.1), (1755.8, 2485.2),
            (1756.7, 2485.5), (1757.5, 2486.0), (1758.1, 2486.7),
            (1758.6, 2487.5), (1758.9, 2488.3), (1759.0, 2489.3),
            (1759.0, 2499.4), (1759.6, 2501.4), (1761.5, 2502.0),
            (1792.0, 2502.0),
        ],
    }, {
        "shape_ids": ("1200116_JUNE26", "1200117_JUNE26", "1200124_JUNE26", "1200125_JUNE26"),
        "exact": True,
        "box": (2245, 2492, 2340, 2595),
        "path": [
            (2245.5, 2556.5), (2306.3, 2556.5), (2314.4, 2556.5), (2316.1, 2556.3),
            (2317.6, 2555.5), (2318.8, 2554.3), (2319.5, 2552.8), (2319.7, 2551.1),
            (2319.7, 2489.5),
        ],
    }],
    ("ladot", "566"): [{
        "box": (1790, 1430, 1870, 1480),
        "path": [
            (1862.0, 1502.6), (1802.6, 1502.6), (1800.7, 1502.6),
            (1798.7, 1502.3), (1796.9, 1502.0), (1795.0, 1501.5),
            (1793.2, 1500.9), (1791.5, 1500.1), (1789.8, 1499.2),
            (1786.9, 1497.5), (1774.7, 1490.4), (1759.4, 1481.7),
            (1758.9, 1481.5), (1758.3, 1481.2), (1757.7, 1481.0),
            (1757.1, 1480.9), (1756.4, 1480.7), (1755.8, 1480.7),
            (1755.3, 1480.6), (1750.4, 1480.6), (1749.9, 1480.6),
            (1749.5, 1480.8), (1749.1, 1481.0), (1748.7, 1481.4),
            (1748.5, 1481.8), (1748.3, 1482.2), (1748.2, 1482.7),
            (1748.2, 1484.8), (1748.3, 1485.3), (1748.5, 1485.7),
            (1748.7, 1486.1), (1749.1, 1486.5), (1749.5, 1486.7),
            (1749.9, 1486.9), (1750.4, 1487.0), (1766.3, 1486.9),
            (1766.8, 1487.0), (1767.4, 1487.0), (1768.1, 1487.2),
            (1768.7, 1487.3), (1769.3, 1487.5), (1769.9, 1487.8),
            (1770.4, 1488.0), (1774.7, 1490.4),
        ],
    }, {
        "box": (1972, 1560, 2007, 1599),
        "path": [
            (1959.5, 1573.3), (1968.5, 1568.1), (1969.9, 1567.1),
            (1971.0, 1565.8), (1971.7, 1564.3), (1972.2, 1562.7),
            (1972.2, 1561.0), (1971.9, 1559.3), (1971.2, 1557.7),
            (1964.6, 1546.5), (1959.3, 1537.4), (1959.1, 1536.9),
            (1959.1, 1536.5), (1959.1, 1536.2), (1959.3, 1535.9),
            (1959.6, 1535.7), (1959.9, 1535.5), (1960.4, 1535.5),
            (1977.9, 1535.5), (1978.4, 1535.5), (1978.8, 1535.7),
            (1979.2, 1536.0), (1979.6, 1536.3), (1979.8, 1536.7),
            (1980.0, 1537.2), (1980.1, 1537.7), (1980.1, 1554.4),
            (1980.1, 1554.9), (1980.3, 1555.5), (1980.5, 1556.0),
            (1980.8, 1556.5), (1981.1, 1557.0), (1981.5, 1557.4),
            (1981.9, 1557.7), (1994.4, 1565.3), (1994.9, 1565.5),
            (1995.4, 1565.7), (1996.0, 1565.7), (1996.6, 1565.8),
            (1997.2, 1565.7), (1997.7, 1565.5), (1998.2, 1565.3),
            (2005.5, 1561.1),
        ],
    }],
    ("longbeach", "111"): [{
        "box": (2095, 2970, 2170, 3178),
        "shape_ids": ("1110106", "1110108"),
        "path": [
            (2148.2, 2970.5), (2148.8, 3003.2), (2158.6, 3003.2),
            (2159.3, 3003.3), (2160.0, 3003.5), (2160.6, 3003.9),
            (2161.1, 3004.4), (2161.5, 3005.1), (2161.8, 3005.7),
            (2161.8, 3006.5), (2161.8, 3031.2), (2161.8, 3032.0),
            (2161.5, 3032.7), (2161.1, 3033.3), (2160.6, 3033.8),
            (2160.0, 3034.2), (2159.3, 3034.4), (2158.6, 3034.5),
            (2140.9, 3034.5), (2140.2, 3034.6), (2139.5, 3034.8),
            (2138.9, 3035.2), (2138.4, 3035.7), (2138.0, 3036.3),
            (2137.8, 3037.0), (2137.7, 3037.8), (2137.7, 3047.2),
            (2137.5, 3048.3), (2137.1, 3049.4), (2136.5, 3050.3),
            (2135.6, 3051.0), (2134.6, 3051.6), (2133.5, 3052.0),
            (2132.2, 3052.1), (2118.3, 3052.1), (2117.1, 3052.3),
            (2115.9, 3052.7), (2114.9, 3053.3), (2114.1, 3054.2),
            (2113.4, 3055.2), (2113.0, 3056.3), (2112.9, 3057.6),
            (2112.9, 3065.6), (2113.1, 3066.8), (2113.5, 3067.9),
            (2114.1, 3069.0), (2115.0, 3069.8), (2116.0, 3070.4),
            (2117.1, 3070.8), (2118.4, 3071.0), (2158.6, 3071.1),
            (2159.3, 3071.2), (2160.0, 3071.4), (2160.6, 3071.8),
            (2161.1, 3072.3), (2161.5, 3072.9), (2161.8, 3073.6),
            (2161.8, 3074.3), (2161.8, 3166.0),
        ],
    }, {
        "box": (2095, 3040, 2170, 3140),
        "shape_ids": ("1110107",),
        "path": [(2161.8, 3127.0), (2161.8, 3036.0)],
    }],
    ("longbeach", "93"): [{
        "box": (2140, 2800, 2225, 3000),
        "shape_ids": ("930183", "930184"),
        "path": [
            (2187.0, 2797.0), (2187.0, 2836.3), (2186.9, 2837.0),
            (2186.7, 2837.7), (2186.3, 2838.3), (2185.8, 2838.8),
            (2185.2, 2839.2), (2184.5, 2839.4), (2183.8, 2839.5),
            (2151.6, 2839.5), (2150.9, 2839.6), (2150.2, 2839.9),
            (2149.6, 2840.2), (2149.1, 2840.8), (2148.7, 2841.4),
            (2148.4, 2842.0), (2148.4, 2842.8), (2148.4, 2877.9),
            (2148.7, 2879.0), (2149.5, 2879.7), (2150.5, 2879.9),
            (2179.5, 2879.9), (2180.5, 2880.1), (2181.2, 2880.8),
            (2181.5, 2881.9), (2181.5, 2932.1), (2181.7, 2933.9),
            (2182.3, 2935.5), (2183.2, 2936.9), (2184.4, 2938.1),
            (2185.8, 2939.0), (2187.4, 2939.5), (2189.1, 2939.7),
            (2209.2, 2939.7), (2211.0, 2939.9), (2212.6, 2940.5),
            (2214.0, 2941.4), (2215.2, 2942.6), (2216.1, 2944.0),
            (2216.7, 2945.6), (2216.9, 2947.4), (2217.1, 2962.3),
            (2217.1, 2982.0),
        ],
    }, {
        "box": (2140, 2800, 2225, 3000),
        "shape_ids": ("930185",),
        "path": [
            (2148.4, 2862.0), (2148.4, 2877.9), (2148.7, 2879.0),
            (2149.5, 2879.7), (2150.5, 2879.9), (2179.5, 2879.9),
            (2180.5, 2880.1), (2181.2, 2880.8), (2181.5, 2881.9),
            (2181.5, 2932.1), (2181.7, 2933.9), (2182.3, 2935.5),
            (2183.2, 2936.9), (2184.4, 2938.1), (2185.8, 2939.0),
            (2187.4, 2939.5), (2189.1, 2939.7), (2209.2, 2939.7),
            (2211.0, 2939.9), (2212.6, 2940.5), (2214.0, 2941.4),
            (2215.2, 2942.6), (2216.1, 2944.0), (2216.7, 2945.6),
            (2216.9, 2947.4), (2217.1, 2962.3), (2217.1, 2980.0),
        ],
    }],
    ("gtfs_bus", "158"): [{
        "box": (945, 1320, 1030, 1445),
        "path": [
            (1064.4, 1398.0), (1064.4, 1440.0), (1064.4, 1470.0),
            (1064.4, 1493.5), (1064.3, 1494.4), (1064.1, 1495.3),
            (1063.8, 1496.0), (1063.3, 1496.8), (1062.8, 1497.4),
            (1062.2, 1497.9), (1061.5, 1498.4), (1060.7, 1498.7),
            (1059.9, 1499.0), (1058.1, 1499.0), (1005.1, 1492.2),
            (1004.6, 1492.1), (1004.2, 1491.8), (1003.9, 1491.5),
            (1003.6, 1491.1), (1003.4, 1490.3), (1003.4, 1489.2),
        ],
    }, {
        "box": (350, 915, 402, 1000),
        "path": [
            (446.7, 1006.4), (445.0, 1006.7), (443.5, 1007.4), (442.3, 1008.6),
            (441.6, 1010.1), (441.3, 1011.8), (441.3, 1021.8),
        ],
    }],
    ("gtfs_bus", "155"): {
        "box": (875, 1385, 1000, 1435),
        "path": [
            (925.8, 1432.0), (925.8, 1455.0), (924.6, 1460.2), (924.6, 1480.2),
            (924.7, 1481.2), (925.0, 1482.1), (925.5, 1482.9), (926.1, 1483.6),
            (926.8, 1484.2), (927.7, 1484.6), (928.6, 1484.8), (934.3, 1485.6),
            (963.0, 1490.5), (985.4, 1492.2), (987.5, 1492.3), (989.4, 1491.8),
            (991.2, 1490.9), (992.7, 1489.6), (993.9, 1487.9), (994.6, 1486.0),
            (994.9, 1484.0), (994.9, 1458.0), (996.7, 1451.0), (996.7, 1439.7),
            (996.8, 1438.5), (997.2, 1437.3), (997.9, 1436.3), (998.7, 1435.5),
            (999.7, 1434.8), (1000.9, 1434.4), (1002.1, 1434.3), (1009.0, 1434.3),
        ],
    },
    ("gtfs_bus", "233"): [{
        "shape_ids": ("2330202_JUNE26", "2330207_JUNE26", "2330208_JUNE26",
                      "2330209_JUNE26", "2330211_JUNE26"),
        "box": (940, 1350, 975, 1445),
        "path": [
            (995.6, 1385.0), (995.6, 1455.0), (994.9, 1458.0),
            (994.9, 1484.0), (994.8, 1485.3), (994.4, 1486.6),
            (993.9, 1487.8), (993.3, 1488.9), (992.5, 1489.8),
            (991.5, 1490.6), (990.4, 1491.3), (989.3, 1491.8),
            (988.0, 1492.2), (985.4, 1492.2),
        ],
    }, {
        "shape_ids": ("2330203_JUNE26",),
        "box": (940, 1350, 975, 1445),
        "path": [
            (995.6, 1428.0), (995.6, 1455.0), (994.9, 1458.0),
            (994.9, 1484.0), (994.8, 1485.3), (994.4, 1486.6),
            (993.9, 1487.8), (993.3, 1488.9), (992.5, 1489.8),
            (991.5, 1490.6), (990.4, 1491.3), (989.3, 1491.8),
            (988.0, 1492.2), (985.4, 1492.2),
        ],
    }, {
        "shape_ids": ("2330214_JUNE26", "2330215_JUNE26", "2330216_JUNE26",
                      "2330217_JUNE26", "2330218_JUNE26", "2330219_JUNE26"),
        "box": (828, 1350, 975, 1500),
        "path": [
            (995.6, 1356.0), (995.6, 1455.0), (994.9, 1458.0),
            (994.9, 1484.0), (994.8, 1485.3), (994.4, 1486.6),
            (993.9, 1487.8), (993.3, 1488.9), (992.5, 1489.8),
            (991.5, 1490.6), (990.4, 1491.3), (989.3, 1491.8),
            (988.0, 1492.2), (985.4, 1492.2), (964.4, 1490.6),
            (929.8, 1487.6), (928.2, 1487.7), (927.5, 1487.9),
            (926.9, 1488.2), (926.2, 1488.6), (925.7, 1489.1),
            (925.2, 1489.7), (924.9, 1490.3), (924.6, 1491.0),
            (924.4, 1491.8), (924.4, 1500.6), (924.3, 1501.9),
            (924.1, 1503.2), (923.8, 1504.5), (923.4, 1505.7),
            (922.9, 1506.9), (922.2, 1508.1), (921.5, 1509.2),
            (920.7, 1510.2), (919.8, 1511.1), (918.8, 1512.0),
            (917.7, 1512.7),
        ],
    }],
    ("montebello", "60"): [{
        "shape_ids": ("9312_shp",),
        "box": (2340, 2050, 2500, 2236),
        "path": [
            (2396.2, 2253.0), (2413.4, 2223.0), (2413.9, 2221.8), (2414.1, 2220.6),
            (2414.0, 2219.4), (2413.7, 2218.3), (2413.2, 2217.2), (2412.4, 2216.2),
            (2411.4, 2215.5), (2385.8, 2200.3), (2384.8, 2199.6), (2384.0, 2198.6),
            (2383.5, 2197.5), (2383.2, 2196.4), (2383.1, 2195.2), (2383.3, 2194.0),
            (2383.8, 2192.8), (2392.1, 2178.9), (2392.8, 2177.9), (2393.8, 2177.1),
            (2394.8, 2176.6), (2396.0, 2176.3), (2397.2, 2176.2), (2398.4, 2176.5),
            (2399.5, 2177.0), (2406.2, 2181.0), (2407.4, 2181.5), (2408.6, 2181.7),
            (2409.8, 2181.7), (2410.9, 2181.4), (2412.0, 2180.8), (2412.9, 2180.0),
            (2413.7, 2179.0), (2457.2, 2103.7), (2457.9, 2102.8), (2458.7, 2102.1),
            (2459.5, 2101.8), (2460.4, 2101.8),
        ],
    }, {
        "shape_ids": ("9316_shp",),
        "box": (2340, 2050, 2500, 2236),
        "path": [
            (2460.4, 2101.8), (2461.2, 2102.1), (2462.0, 2102.8), (2462.7, 2103.7),
            (2469.0, 2114.6), (2469.5, 2115.8), (2469.9, 2117.2), (2470.1, 2118.6),
            (2470.1, 2120.1), (2469.9, 2121.5), (2469.5, 2122.9), (2469.0, 2124.1),
            (2431.4, 2189.2), (2430.7, 2190.2), (2429.7, 2191.0), (2428.7, 2191.5),
            (2427.5, 2191.8), (2426.3, 2191.9), (2425.1, 2191.7), (2424.0, 2191.2),
            (2406.2, 2181.0), (2399.5, 2177.0), (2398.4, 2176.5), (2397.2, 2176.2),
            (2396.0, 2176.3), (2394.8, 2176.6), (2393.8, 2177.1), (2392.8, 2177.9),
            (2392.1, 2178.9), (2383.8, 2192.8), (2383.3, 2194.0), (2383.1, 2195.2),
            (2383.2, 2196.4), (2383.5, 2197.5), (2384.0, 2198.6), (2384.8, 2199.6),
            (2385.8, 2200.3), (2411.4, 2215.5), (2412.4, 2216.2), (2413.2, 2217.2),
            (2413.7, 2218.3), (2414.0, 2219.4), (2414.1, 2220.6), (2413.9, 2221.8),
            (2413.4, 2223.0), (2396.2, 2253.0),
        ],
    }],
    ("montebello", "70"): {
        "shape_ids": ("9311_shp",),
        "box": (2225, 1900, 2400, 2000),
        "path": [
            (2268.6, 2034.1), (2251.7, 2004.6), (2250.9, 2002.8), (2250.6, 2001.0),
            (2250.7, 1999.2), (2251.1, 1997.4), (2252.0, 1995.8), (2253.2, 1994.4),
            (2254.7, 1993.2), (2324.5, 1953.2), (2325.1, 1953.0), (2325.7, 1953.0),
            (2326.3, 1953.1), (2326.8, 1953.4), (2327.2, 1953.8), (2327.5, 1954.4),
            (2327.6, 1955.0), (2327.6, 1979.6), (2327.6, 1980.4), (2327.4, 1981.1),
            (2327.1, 1981.8), (2326.8, 1982.5), (2326.3, 1983.1), (2325.8, 1983.6),
            (2325.2, 1984.1), (2321.6, 1986.4), (2313.1, 1991.7), (2312.2, 1992.5),
            (2311.4, 1993.5), (2310.9, 1994.6), (2310.6, 1995.8), (2310.5, 1997.0),
            (2310.8, 1998.2), (2311.3, 1999.3), (2325.3, 2023.5),
        ],
    },
    ("ladot", "4290"): [{   # Commuter Express 437B
        "shape_ids": ("11699",),
        "box": (1000, 2028, 1200, 2400),
        "path": [
            (1117.8, 2112.3), (1088.8, 2133.3), (1079.7, 2140.9),
            (1068.7, 2151.0), (1050.1, 2170.4), (1029.9, 2196.2), (1015.4, 2218.9),
            (1001.7, 2242.6), (1000.1, 2244.4), (998.0, 2245.5), (995.7, 2245.7),
            (993.5, 2245.1), (991.6, 2243.6), (990.3, 2241.7), (987.3, 2236.5),
        ],
    }],
    ("ladot", "867"): {   # Commuter Express 419
        "box": (1094, 1010, 1167, 1037),
        "path": [
            (1091.0, 1009.9), (1100.1, 1015.3), (1101.6, 1015.9), (1117.5, 1025.2),
            (1123.0, 1028.8), (1128.0, 1033.0), (1132.6, 1037.6), (1136.6, 1042.6),
            (1140.0, 1048.0), (1142.9, 1053.8), (1145.1, 1059.8), (1146.7, 1066.1),
            (1147.3, 1070.8), (1147.3, 1073.0),
        ],
    },
    ("longbeach", "46"): [{
        "shape_ids": ("460097",),
        "box": (2185, 3220, 2300, 3270),
        "path": [
            (2201.6, 3210.9), (2214.3, 3210.9), (2216.0, 3211.0), (2217.5, 3211.4),
            (2219.0, 3212.0), (2220.4, 3212.8), (2221.7, 3213.8), (2222.8, 3215.0),
            (2223.7, 3216.3), (2249.9, 3261.9), (2250.8, 3263.2), (2251.9, 3264.4),
            (2253.2, 3265.4), (2254.6, 3266.2), (2256.1, 3266.8), (2257.7, 3267.2),
            (2259.3, 3267.3), (2283.1, 3267.3), (2283.9, 3267.2), (2284.7, 3266.9),
            (2285.4, 3266.5), (2286.0, 3265.9), (2286.5, 3265.2), (2286.8, 3264.4),
            (2286.9, 3263.5), (2286.9, 3234.0),
        ],
    }, {
        "shape_ids": ("460099",),
        "box": (2185, 3220, 2300, 3270),
        "path": [
            (2175.0, 3210.9), (2214.3, 3210.9), (2216.0, 3211.0), (2217.5, 3211.4),
            (2219.0, 3212.0), (2220.4, 3212.8), (2221.7, 3213.8), (2222.8, 3215.0),
            (2223.7, 3216.3), (2249.9, 3261.9), (2250.8, 3263.2), (2251.9, 3264.4),
            (2253.2, 3265.4), (2254.6, 3266.2), (2256.1, 3266.8), (2257.7, 3267.2),
            (2259.3, 3267.3), (2283.1, 3267.3), (2283.9, 3267.2), (2284.7, 3266.9),
            (2285.4, 3266.5), (2286.0, 3265.9), (2286.5, 3265.2), (2286.8, 3264.4),
            (2286.9, 3263.5), (2286.9, 3234.0),
        ],
    }],
    ("foothill", "10490"): [{
        "box": (2660, 1822, 2791, 1846),
        "path": [
            (2665.5, 1865.6), (2682.3, 1865.6), (2685.1, 1865.5),
            (2688.1, 1865.1), (2691.2, 1864.4), (2694.4, 1863.6),
            (2697.4, 1862.6), (2700.2, 1861.4), (2702.7, 1860.2),
            (2728.6, 1845.2), (2731.1, 1844.0), (2733.9, 1842.8),
            (2736.9, 1841.8), (2740.1, 1841.0), (2743.2, 1840.3),
            (2746.2, 1839.9), (2749.0, 1839.7), (2790.5, 1839.7),
        ],
    }, {
        "shape_ids": ("15790_shp-v49-a1",),
        "box": (3040, 1638, 3181, 1716),
        "path": [
            (3022.8, 1707.0), (3022.8, 1701.3), (3023.0, 1700.0), (3023.4, 1698.9),
            (3024.0, 1697.8), (3024.9, 1697.0), (3025.9, 1696.4), (3027.0, 1696.0),
            (3028.3, 1695.8), (3172.1, 1695.8), (3172.9, 1695.7), (3173.6, 1695.5),
            (3174.2, 1695.1), (3174.7, 1694.6), (3175.1, 1694.0), (3175.3, 1693.3),
            (3175.4, 1692.5), (3175.4, 1645.0),
        ],
    }, {
        "shape_ids": ("15786_shp-v49-a1",),
        "box": (3040, 1670, 3125, 1705),
        "path": [
            (3022.8, 1706.0), (3022.8, 1701.3), (3023.0, 1700.0), (3023.4, 1698.9),
            (3024.0, 1697.8), (3024.9, 1697.0), (3025.9, 1696.4), (3027.0, 1696.0),
            (3028.3, 1695.8), (3110.0, 1695.8),
        ],
    }],
    ("gtfs_bus", "166"): {
        "box": (462.6, 1025.7, 510.2, 1045.6),
        "path": [
            (473.3, 1087.5), (493.6, 1087.5), (497.4, 1088.4), (500.7, 1090.5),
            (503.1, 1094.0), (503.9, 1097.0), (504.0, 1103.7), (504.5, 1106.3),
            (505.7, 1109.1), (508.0, 1111.6), (510.6, 1113.2), (513.5, 1114.0),
            (529.0, 1114.1),
        ],
    },
    ("gtfs_bus", "601"): [{
        "shape_ids": ("6010001_JUNE26", "6010002_JUNE26"),
        "box": (351.4, 1298.4, 391.4, 1339.1),
        "path": [
            (403.0, 1345.8), (403.0, 1361.3), (404.0, 1363.3), (406.0, 1364.2),
            (424.9, 1364.3), (426.9, 1365.5), (427.6, 1367.3), (427.7, 1385.0),
            (429.0, 1387.2), (431.0, 1387.9), (448.7, 1387.9),
        ],
    }, {
        "shape_ids": ("6010003_JUNE26",),
        "forward": True,
        "box": (367.0, 1343.5, 405.0, 1372.5),
        "path": [
            (403.0, 1353.0), (403.0, 1361.3), (404.0, 1363.3), (406.0, 1364.2),
            (424.9, 1364.3), (426.9, 1365.5), (427.6, 1367.3), (427.7, 1385.0),
            (429.0, 1387.2), (431.0, 1387.9), (437.0, 1387.9), (431.0, 1387.9),
            (429.0, 1387.2), (427.7, 1385.0), (427.6, 1367.3), (426.9, 1365.5),
            (424.9, 1364.3), (406.0, 1364.2), (404.0, 1363.3), (403.0, 1361.3),
            (403.0, 1343.0),
        ],
    }],
    ("gtfs_bus", "602"): [{
        "shape_ids": ("6020024_JUNE26", "6020025_JUNE26"),
        "exact": True,
        "forward": True,
        "box": (845, 1795, 1000, 1900),
        "waypoints": [
            ((880.3, 1820.2), (878.6, 1743.9)),
            ((906.2, 1842.9), (918.0, 1780.3)),
            ((936.0, 1827.5), (955.8, 1781.0)),
            ((957.3, 1860.4), (985.3, 1798.0)),
            ((966.5, 1873.3), (985.5, 1827.4)),
        ],
        "path": [
            (856.1, 1769.2), (858.7, 1767.7), (861.0, 1766.4), (862.7, 1765.3),
            (864.3, 1764.0), (865.8, 1762.6), (867.1, 1761.1), (868.3, 1759.4),
            (868.8, 1758.6), (871.8, 1753.4), (874.8, 1748.2), (876.6, 1745.1),
            (878.6, 1743.9), (880.5, 1744.6), (882.8, 1746.2), (884.8, 1747.0),
            (885.8, 1747.7), (886.3, 1749.1), (886.3, 1778.4), (886.8, 1779.7),
            (888.3, 1780.3), (952.5, 1780.5), (954.4, 1780.6), (955.8, 1781.0),
            (957.5, 1781.8), (981.8, 1795.8), (985.3, 1798.0), (986.8, 1801.5),
            (986.8, 1823.9), (986.3, 1826.1), (985.5, 1827.4), (984.3, 1828.3),
            (983.0, 1829.0), (981.4, 1829.2), (959.7, 1829.2),
        ],
    }, {
        "shape_ids": ("6020007_JUNE26",),
        "exact": True,
        "forward": True,
        "box": (845, 1795, 1000, 1900),
        "waypoints": [
            ((906.2, 1842.9), (918.0, 1780.3)),
            ((936.0, 1827.5), (955.8, 1781.0)),
            ((957.3, 1860.4), (985.3, 1798.0)),
        ],
        "path": [
            (884.2, 1729.2), (883.9, 1730.5), (883.3, 1732.6), (882.6, 1734.5),
            (881.6, 1736.4), (880.8, 1737.8), (879.3, 1740.4), (877.8, 1743.0),
            (878.6, 1743.9), (880.5, 1744.6), (882.8, 1746.2), (884.8, 1747.0),
            (885.8, 1747.7), (886.3, 1749.1), (886.3, 1778.4), (886.8, 1779.7),
            (888.3, 1780.3), (952.5, 1780.5), (954.4, 1780.6), (955.8, 1781.0),
            (957.5, 1781.8), (981.8, 1795.8), (985.3, 1798.0), (986.8, 1801.5),
            (986.8, 1806.0),
        ],
    }, {
        "shape_ids": ("6020030_JUNE26",),
        "exact": True,
        "forward": True,
        "box": (845, 1795, 1000, 1900),
        "waypoints": [
            ((971.2, 1880.0), (1004.7, 1844.0)),
            ((956.7, 1859.8), (988.0, 1798.4)),
            ((936.6, 1826.0), (955.8, 1781.0)),
            ((905.4, 1842.8), (918.0, 1780.3)),
            ((885.1, 1814.0), (912.1, 1717.5)),
            ((876.2, 1814.6), (884.4, 1727.4)),
            ((878.1, 1820.3), (878.3, 1742.1)),
        ],
        "path": [
            (959.7, 1829.2), (958.6, 1829.3), (957.6, 1829.6), (956.7, 1830.1),
            (956.0, 1830.7), (955.3, 1831.4), (954.8, 1832.3), (954.5, 1833.2),
            (954.3, 1834.2), (954.4, 1835.2), (954.6, 1836.2), (955.1, 1837.2),
            (956.6, 1839.8), (958.1, 1842.4), (959.6, 1845.0), (961.1, 1847.6),
            (962.4, 1850.0), (963.0, 1850.8), (963.8, 1851.5), (964.6, 1852.0),
            (965.5, 1852.4), (967.0, 1852.6), (999.4, 1852.6), (1000.9, 1852.4),
            (1002.3, 1851.8), (1003.4, 1850.8), (1004.2, 1849.5), (1004.7, 1847.3),
            (1004.7, 1806.0), (1002.5, 1802.6), (999.0, 1800.6), (985.3, 1797.8),
            (981.8, 1795.8), (957.5, 1781.8), (955.8, 1781.0), (954.4, 1780.6),
            (952.5, 1780.5), (916.6, 1780.3), (915.7, 1780.1), (915.0, 1779.6),
            (914.5, 1778.5), (914.5, 1723.9), (914.4, 1722.5), (914.0, 1721.1),
            (913.5, 1719.8), (912.9, 1718.6), (912.1, 1717.5), (911.1, 1716.5),
            (910.0, 1715.7), (908.8, 1715.0), (907.5, 1714.5), (906.1, 1714.2),
            (904.7, 1714.1), (903.9, 1714.2), (902.9, 1714.6), (901.8, 1715.2),
            (886.3, 1724.4), (885.4, 1725.1), (884.8, 1726.0), (884.4, 1727.4),
            (884.2, 1729.2), (883.9, 1730.5), (883.3, 1732.6), (882.6, 1734.5),
            (881.6, 1736.4), (880.8, 1737.8), (879.3, 1740.4), (877.8, 1743.0),
            (876.6, 1745.1), (874.8, 1748.2), (871.8, 1753.4), (868.8, 1758.6),
            (868.3, 1759.4), (867.1, 1761.1), (865.8, 1762.6), (864.3, 1764.0),
            (862.7, 1765.3), (861.0, 1766.4),
        ],
    }, {
        "shape_ids": ("6020029_JUNE26",),
        "exact": True,
        "forward": True,
        "box": (845, 1795, 1000, 1900),
        "waypoints": [
            ((956.7, 1859.8), (988.0, 1798.4)),
            ((936.6, 1826.0), (955.8, 1781.0)),
            ((905.4, 1842.8), (918.0, 1780.3)),
            ((885.1, 1814.0), (912.1, 1717.5)),
        ],
        "path": [
            (999.0, 1800.6), (985.3, 1797.8), (981.8, 1795.8), (957.5, 1781.8),
            (955.8, 1781.0), (954.4, 1780.6), (952.5, 1780.5), (916.6, 1780.3),
            (915.7, 1780.1), (915.0, 1779.6), (914.5, 1778.5), (914.5, 1723.9),
            (914.4, 1722.5), (914.0, 1721.1), (913.5, 1719.8), (912.9, 1718.6),
            (912.1, 1717.5), (911.1, 1716.5), (910.0, 1715.7), (908.8, 1715.0),
            (907.5, 1714.5), (906.1, 1714.2), (904.7, 1714.1), (903.9, 1714.2),
            (902.9, 1714.6), (901.8, 1715.2), (886.3, 1724.4), (885.4, 1725.1),
            (884.8, 1726.0), (884.4, 1727.4), (884.2, 1729.2),
        ],
    }],
    ("gtfs_bus", "117"): [{
        "shape_ids": ("1170087_JUNE26", "1170090_JUNE26", "1170092_JUNE26",
                      "1170093_JUNE26", "1170094_JUNE26"),
        "box": (1989.5, 2445.0, 2000.7, 2498.9),
        "path": [
            (1985.5, 2454.9), (1985.6, 2479.2), (1986.4, 2481.2),
            (1987.7, 2482.6), (1990.7, 2483.7), (2005.8, 2483.7),
        ],
    }, {
        "shape_ids": ("1170089_JUNE26",),
        "box": (1993.7, 2445.3, 1997.1, 2483.0),
        "path": [
            (1985.5, 2452.6), (1985.6, 2479.2), (1986.4, 2481.2),
            (1987.7, 2482.6), (1990.7, 2483.7), (2001.0, 2483.7),
        ],
    }],
    ("gtfs_bus", "242"): {
        "box": (538.5, 949.5, 539.8, 1012.0),
        "path": [(597.1, 1040.1), (597.1, 1097.5)],
    },
    ("gtfs_bus", "294"): {
        "box": (1341.5, 1197.7, 1459.3, 1233.5),
        "path": [
            (1366.6, 1181.9), (1383.7, 1211.4), (1385.0, 1214.3),
            (1385.5, 1216.6),
        ],
    },
    ("montebello", "90"): [{
        "shape_ids": ("9310_shp",),
        "forward": True,
        "box": (2221.1, 2054.1, 2318.1, 2081.6),
        "path": [
            (2310.8, 2100.5), (2226.2, 2051.6),
        ],
    }, {
        "shape_ids": ("9313_shp",),
        "forward": True,
        "box": (2217.6, 2046.2, 2315.9, 2081.0),
        "path": [
            (2226.2, 2051.6), (2310.8, 2100.5),
        ],
    }, {
        "shape_ids": ("9310_shp",),
        "forward": True,
        "box": (2141.9, 2028.1, 2192.3, 2054.1),
        "path": [
            (2200.3, 2036.7), (2177.0, 2023.2), (2172.5, 2021.0),
            (2161.5, 2017.3), (2150.2, 2015.3),
        ],
    }, {
        "shape_ids": ("9313_shp", "9314_shp"),
        "forward": True,
        "box": (2145.1, 2031.2, 2196.1, 2054.8),
        "path": [
            (2150.2, 2015.3), (2161.5, 2017.3), (2172.5, 2021.0),
            (2177.0, 2023.2), (2200.3, 2036.7),
        ],
    }, {
        "shape_ids": ("9315_shp",),
        "forward": True,
        "box": (2141.9, 2028.1, 2196.3, 2054.3),
        "path": [
            (2200.3, 2036.7), (2177.0, 2023.2), (2172.5, 2021.0),
            (2161.5, 2017.3), (2150.2, 2015.3),
        ],
    }],
    ("lacounty", "13059"): [{
        "shape_ids": ("p_531916",),
        "forward": True,
        "box": (2446.1, 2243.0, 2494.8, 2296.7),
        "path": [
            (2480.3, 2260.2), (2478.8, 2259.4), (2477.5, 2259.2),
            (2476.2, 2259.6), (2475.2, 2260.5), (2464.0, 2279.9),
            (2463.4, 2281.8), (2463.5, 2284.0), (2465.9, 2288.6),
        ],
    }, {
        "shape_ids": ("p_531917",),
        "forward": True,
        "box": (2446.1, 2243.0, 2492.7, 2299.9),
        "path": [
            (2465.9, 2288.6), (2463.5, 2284.0), (2463.4, 2281.8),
            (2464.0, 2279.9), (2475.2, 2260.5), (2476.2, 2259.6),
            (2477.5, 2259.2), (2478.8, 2259.4), (2480.3, 2260.2),
        ],
    }],
    ("culvercity", "5"): [{
        "shape_ids": ("shp-5-12",),
        "forward": True,
        "box": (1154.1, 2039.8, 1214.5, 2093.5),
        "path": [
            (1152.3, 2110.5), (1198.5, 2083.8), (1199.5, 2082.3),
            (1199.5, 2080.5), (1195.4, 2073.2), (1195.2, 2071.6),
            (1195.5, 2070.4), (1196.5, 2069.2), (1209.1, 2062.0),
        ],
    }, {
        "shape_ids": ("shp-5-54",),
        "forward": True,
        "box": (1153.0, 2039.3, 1214.9, 2093.3),
        "path": [
            (1209.1, 2062.0), (1196.5, 2069.2), (1195.5, 2070.4),
            (1195.2, 2071.6), (1195.4, 2073.2), (1199.5, 2080.5),
            (1199.5, 2082.3), (1198.5, 2083.8), (1152.3, 2110.5),
        ],
    }],
    ("bigbluebus", "4107"): [{
        "shape_ids": ("28271",),
        "forward": True,
        "box": (1122.6, 2000.6, 1201.7, 2026.3),
        "path": [
            (1121.0, 2021.9), (1147.7, 2015.0), (1160.3, 2012.9),
            (1171.9, 2012.4), (1202.3, 2013.4),
        ],
    }, {
        "shape_ids": ("28272",),
        "forward": True,
        "box": (1123.1, 1996.7, 1205.2, 2025.5),
        "path": [
            (1202.3, 2013.4), (1171.9, 2012.4), (1160.3, 2012.9),
            (1147.7, 2015.0), (1121.0, 2021.9),
        ],
    }],
    ("norwalk", "3"): [{
        "shape_ids": ("770_shp",),
        "forward": True,
        "box": (2369.6, 2476.0, 2418.3, 2529.2),
        "path": [
            (2416.6, 2531.1), (2416.6, 2501.2), (2415.7, 2499.0),
            (2413.6, 2497.9), (2382.3, 2497.9), (2380.9, 2497.6),
            (2379.6, 2496.5), (2379.0, 2495.1), (2379.0, 2483.2),
            (2378.6, 2481.7), (2377.8, 2480.7), (2376.6, 2480.1),
            (2371.8, 2479.9),
        ],
    }, {
        "shape_ids": ("782_shp",),
        "forward": True,
        "box": (2369.6, 2476.2, 2417.8, 2530.8),
        "path": [
            (2371.8, 2479.9), (2376.6, 2480.1), (2377.8, 2480.7),
            (2378.6, 2481.7), (2379.0, 2483.2), (2379.0, 2495.1),
            (2379.6, 2496.5), (2380.9, 2497.6), (2382.3, 2497.9),
            (2413.6, 2497.9), (2415.7, 2499.0), (2416.6, 2501.2),
            (2416.6, 2531.1),
        ],
    }, {
        "shape_ids": ("783_shp",),
        "forward": True,
        "box": (2369.6, 2476.2, 2417.7, 2527.7),
        "path": [
            (2371.8, 2479.9), (2376.6, 2480.1), (2377.8, 2480.7),
            (2378.6, 2481.7), (2379.0, 2483.2), (2379.0, 2495.1),
            (2379.6, 2496.5), (2380.9, 2497.6), (2382.3, 2497.9),
            (2413.6, 2497.9), (2415.7, 2499.0), (2416.6, 2501.2),
            (2416.6, 2531.1),
        ],
    }],
    ("gtrans", "4"): [{
        "shape_ids": ("shp-4-03",),
        "forward": True,
        "box": (1468.0, 2635.8, 1469.8, 2716.2),
        "path": [
            (1478.9, 2719.3), (1478.9, 2637.4),
        ],
    }, {
        "shape_ids": ("shp-4-51",),
        "forward": True,
        "box": (1467.4, 2637.3, 1469.5, 2719.1),
        "path": [
            (1478.9, 2637.4), (1478.9, 2719.1),
        ],
    }],
    ("foothill", "10853"): [{
        "shape_ids": ("15761_shp-v49-a1",),
        "forward": True,
        "box": (3334.3, 2103.5, 3411.3, 2165.6),
        "path": [
            (3405.3, 2109.7), (3401.4, 2112.8), (3341.8, 2147.4),
        ],
    }, {
        "shape_ids": ("15769_shp-v49-a1",),
        "forward": True,
        "box": (3349.9, 2103.5, 3411.3, 2166.7),
        "path": [
            (3341.8, 2147.4), (3401.4, 2112.8), (3405.3, 2109.7),
        ],
    }],
    ("foothill", "10482"): [{
        "shape_ids": ("15793_shp-v49-a1", "15803_shp-v49-a1"),
        "forward": True,
        "box": (3438.4, 1859.8, 3508.6, 1882.7),
        "path": [
            (3440.5, 1886.6), (3446.3, 1883.1), (3447.8, 1881.5),
            (3449.0, 1879.2), (3449.6, 1876.1), (3449.7, 1862.3),
            (3450.3, 1860.5), (3451.4, 1859.1), (3452.9, 1858.1),
            (3454.7, 1857.6), (3471.0, 1857.7), (3473.7, 1858.6),
            (3475.4, 1860.4), (3490.7, 1889.9), (3492.6, 1892.4),
            (3495.2, 1894.1), (3497.7, 1894.9), (3511.9, 1895.0),
        ],
    }, {
        "shape_ids": ("15795_shp-v49-a1", "15798_shp-v49-a1"),
        "forward": True,
        "box": (3433.3, 1859.5, 3505.8, 1884.5),
        "path": [
            (3511.9, 1895.0), (3497.7, 1894.9), (3495.2, 1894.1),
            (3492.6, 1892.4), (3490.7, 1889.9), (3475.4, 1860.4),
            (3473.7, 1858.6), (3471.0, 1857.7), (3454.7, 1857.6),
            (3452.9, 1858.1), (3451.4, 1859.1), (3450.3, 1860.5),
            (3449.7, 1862.3), (3449.6, 1876.1), (3449.0, 1879.2),
            (3447.8, 1881.5), (3446.3, 1883.1), (3440.5, 1886.6),
        ],
    }],
    ("foothill", "20272"): [{
        "shape_ids": (
            "22794_shp-v4E-a2",
            "22795_shp-v4E-a2",
            "22839_shp-v4E-a2",
        ),
        "forward": True,
        "box": (2808.0, 1737.8, 2828.7, 1772.9),
        "path": [
            (2827.7, 1743.2), (2827.7, 1771.6), (2827.1, 1774.1),
            (2825.7, 1776.8), (2823.0, 1779.4), (2789.0, 1799.0),
        ],
    }, {
        "shape_ids": ("22806_shp-v4E-a2", "22844_shp-v4E-a2"),
        "forward": True,
        "box": (2807.9, 1739.1, 2829.3, 1775.2),
        "path": [
            (2789.0, 1799.0), (2823.0, 1779.4), (2825.7, 1776.8),
            (2827.1, 1774.1), (2827.7, 1771.6), (2827.7, 1743.2),
        ],
    }, {
        "box": (2880, 1822, 2965, 1863),
        "path": [
            (2880.5, 1865.1), (2905.8, 1879.7), (2907.8, 1880.4), (2909.3, 1880.4),
            (2911.5, 1879.6), (2912.6, 1878.6), (2921.0, 1864.5), (2922.2, 1863.2),
            (2923.7, 1862.1), (2926.2, 1860.9), (2927.9, 1860.5), (2939.9, 1860.5),
        ],
    }],
    ("bigbluebus", "4104"): {
        "shape_ids": ("28254", "28255"),
        "forward": True,
        "box": (916.3, 2022.0, 960.0, 2050.8),
        "path": [
            (937.5, 2075.5), (955.9, 2064.8), (957.9, 2062.6), (958.5, 2060.1),
            (958.5, 2032.5), (959.3, 2029.9),
        ],
    },
    ("bigbluebus", "4102"): {           # Big Blue Bus 5
        "exact": True,
        "box": (1098, 1929, 1135, 2000),
        "path": [
            (1121.1, 1925.0), (1122.7, 1927.7), (1123.5, 1929.7), (1123.6, 1931.8),
            (1123.0, 1933.8), (1121.9, 1935.6), (1120.1, 1936.9), (1110.6, 1942.0),
            (1105.3, 1946.1), (1104.6, 1946.7), (1104.1, 1947.5), (1103.8, 1948.4),
            (1103.9, 1949.3), (1104.2, 1950.2), (1131.8, 1997.8),
        ],
    },
    ("bigbluebus", "4105"): {           # Big Blue Bus 8
        "box": (946.0, 1896.0, 1064.0, 2068.0),
        "exact": True,
        "path": [
            (963.7, 2092.3), (966.7, 2090.7), (977.6, 2071.7), (979.3, 2068.1),
            (980.1, 2065.2), (980.4, 2062.1), (980.5, 2047.4), (980.7, 2046.5),
            (981.6, 2045.7), (982.9, 2045.6), (983.9, 2046.5), (1005.0, 2082.9),
            (1007.0, 2084.5), (1008.5, 2085.0), (1010.2, 2085.1), (1012.8, 2084.3),
            (1085.5, 2042.2), (1087.4, 2040.4), (1088.3, 2038.1), (1088.4, 2036.4),
            (1088.0, 2034.8), (1084.6, 2028.7), (1001.9, 1884.2),
        ],
    },
    ("foothill", "20281"): [{
        "shape_ids": ("22804_shp-v4E-a2", "22822_shp-v4E-a2"),
        "forward": True,
        "box": (2940.2, 2159.6, 2960.1, 2195.3),
        "path": [
            (2948.0, 2135.9), (2955.5, 2136.1), (2957.7, 2137.4),
            (2959.1, 2139.5), (2959.4, 2141.4), (2959.4, 2168.2),
        ],
    }, {
        "shape_ids": ("22854_shp-v4E-a2",),
        "forward": True,
        "box": (2938.3, 2158.8, 2960.9, 2181.7),
        "path": [
            (2959.4, 2168.2), (2959.4, 2141.4), (2959.1, 2139.5),
            (2957.7, 2137.4), (2955.5, 2136.1), (2948.0, 2135.9),
        ],
    }, {
        "exact": True,
        "box": (2853, 1822, 2992, 1916),
        "path": [
            (2880.4, 1934.5), (2918.7, 1868.3), (2921.0, 1864.5), (2922.2, 1863.2),
            (2923.7, 1862.1), (2926.2, 1860.9), (2927.9, 1860.5), (2953.5, 1860.5),
            (2955.0, 1861.5), (2955.6, 1863.5), (2955.8, 1892.2), (2956.2, 1894.3),
            (2957.5, 1896.2), (2959.4, 1897.4), (2961.2, 1897.7), (2988.7, 1897.7),
        ],
    }],
    ("ladot", "572"): {
        "forward": True,
        "box": (1513.7, 1819.7, 1567.6, 1823.8),
        "path": [
            (1544.8, 1826.2), (1544.8, 1802.2), (1544.4, 1800.4),
            (1543.3, 1798.9), (1541.6, 1797.7), (1539.8, 1797.2),
            (1516.6, 1797.2),
        ],
    },
    ("longbeach", "37"): [{
        "shape_ids": ("370057",),
        "forward": True,
        "box": (1926.5, 3245.3, 1972.1, 3384.0),
        "path": [
            (1961.8, 3245.3), (1961.8, 3333.5), (1960.6, 3336.3),
            (1957.6, 3337.8), (1925.0, 3337.8),
        ],
    }, {
        "shape_ids": ("370059",),
        "forward": True,
        "box": (1926.9, 3245.2, 1972.1, 3338.5),
        "path": [
            (1925.0, 3337.8), (1957.6, 3337.8), (1960.6, 3336.3),
            (1961.8, 3333.5), (1961.8, 3245.3),
        ],
    }],
    ("santaclarita", "792"): {
        "shape_ids": ("201",),
        "forward": True,
        "box": (1054.1, 1860.1, 1098.6, 1923.4),
        "path": [
            (1063.4, 1883.9), (1070.0, 1875.4), (1070.9, 1874.4),
            (1071.5, 1873.9), (1072.1, 1873.7), (1072.7, 1873.7),
            (1073.3, 1873.9), (1073.8, 1874.3), (1074.3, 1874.9),
            (1081.3, 1887.2), (1074.3, 1874.9), (1073.8, 1874.3),
            (1073.3, 1873.9), (1072.7, 1873.7), (1072.1, 1873.7),
            (1071.5, 1873.9), (1070.9, 1874.4), (1070.0, 1875.4),
            (1057.8, 1891.1), (1057.2, 1891.6), (1056.7, 1891.9),
            (1056.0, 1891.9), (1055.4, 1891.8), (1054.9, 1891.5),
            (1054.4, 1890.9), (1052.0, 1886.8),
        ],
    },
    ("ladot", "26"): [{
        "shape_ids": ("9891",),
        "forward": True,
        "box": (904.6, 1825.6, 966.2, 1902.6),
        "path": [
            (933.2, 1877.1), (931.2, 1873.6), (927.2, 1866.7), (923.2, 1859.7),
            (919.2, 1852.8), (918.0, 1850.7), (915.8, 1846.7), (914.1, 1840.7),
            (913.9, 1832.6), (914.0, 1799.7), (914.0, 1789.6), (915.3, 1787.2),
            (919.7, 1786.6), (952.9, 1786.8), (956.3, 1788.2), (961.0, 1791.0),
            (956.3, 1788.2), (952.9, 1786.8), (919.7, 1786.6), (915.3, 1787.2),
            (914.0, 1789.6), (914.0, 1799.7), (913.9, 1832.6), (914.1, 1840.7),
            (915.8, 1846.7), (918.0, 1850.7), (919.2, 1852.8), (923.2, 1859.7),
            (927.2, 1866.7), (931.2, 1873.6), (933.2, 1877.1),
        ],
    }, {
        "shape_ids": ("9892",),
        "forward": True,
        "box": (904.4, 1825.5, 966.8, 1902.4),
        "path": [
            (933.2, 1877.1), (931.2, 1873.6), (927.2, 1866.7), (923.2, 1859.7),
            (919.2, 1852.8), (918.0, 1850.7), (915.8, 1846.7), (914.1, 1840.7),
            (913.9, 1832.6), (914.0, 1799.7), (914.0, 1789.6), (915.3, 1787.2),
            (919.7, 1786.6), (952.9, 1786.8), (956.3, 1788.2), (961.0, 1791.0),
            (956.3, 1788.2), (952.9, 1786.8), (919.7, 1786.6), (915.3, 1787.2),
            (914.0, 1789.6), (914.0, 1799.7), (913.9, 1832.6), (914.1, 1840.7),
            (915.8, 1846.7), (918.0, 1850.7), (919.2, 1852.8), (923.2, 1859.7),
            (927.2, 1866.7), (931.2, 1873.6), (933.2, 1877.1),
        ],
    }, {
        "exact": True,
        "box": (1059, 1983, 1140, 2032),
        "path": [
            (1091.0, 1998.4), (1115.2, 2040.2), (1115.5, 2040.8), (1116.0, 2041.2),
            (1116.5, 2041.6), (1118.3, 2042.6), (1120.5, 2042.0), (1121.5, 2040.2),
            (1132.0, 2022.0), (1132.5, 2021.2), (1133.3, 2020.6), (1134.2, 2020.3),
            (1135.5, 2020.0),
        ],
    }],
    ("ladot", "1524"): {   # Commuter Express 431
        "exact": True,
        "box": (1059, 1983, 1140, 2032),
        "path": [
            (1091.0, 1998.4), (1115.2, 2040.2), (1115.5, 2040.8), (1116.0, 2041.2),
            (1116.5, 2041.6), (1118.3, 2042.6), (1120.5, 2042.0), (1121.5, 2040.2),
            (1132.0, 2022.0), (1132.5, 2021.2), (1133.3, 2020.6), (1134.2, 2020.3),
            (1135.5, 2020.0),
        ],
    },
    ("foothill", "10195"): {
        "box": (3650, 1860, 3725, 1915),
        "path": [
            (3658.3, 1895.1), (3700.0, 1895.1), (3701.8, 1895.3), (3703.3, 1896.1),
            (3704.4, 1897.3), (3705.2, 1898.8), (3705.5, 1900.5), (3705.5, 1918.2),
        ],
    },
    ("foothill", "20187"): [{
        "shape_ids": (
            "22797_shp-v4E-a2",
            "22852_shp-v4E-a2",
        ),
        "exact": True,
        "box": (2985, 1485, 3060, 1515),
        "path": [
            (2987.5, 1486.7), (2992.1, 1486.7), (2994.5, 1486.4), (2996.6, 1485.3),
            (2998.2, 1483.6), (2999.3, 1481.5), (2999.7, 1479.1), (2999.7, 1443.5),
            (3000.0, 1441.8), (3000.8, 1440.3), (3002.0, 1439.1), (3003.5, 1438.4),
            (3005.2, 1438.1), (3016.2, 1438.1), (3017.9, 1438.4), (3019.4, 1439.1),
            (3020.5, 1440.3), (3021.3, 1441.8), (3021.6, 1443.5), (3021.6, 1444.5),
        ],
    }, {
        "shape_ids": (
            "22796_shp-v4E-a2",
            "22846_shp-v4E-a2",
        ),
        "exact": True,
        "box": (2985, 1485, 3060, 1515),
        "path": [
            (3021.6, 1437.1), (3021.6, 1471.5), (3021.3, 1477.9), (3020.9, 1480.3),
            (3019.7, 1482.5), (3018.6, 1483.7), (3016.3, 1485.3), (3013.5, 1486.3),
            (3012.0, 1486.6), (2985.1, 1486.7),
        ],
    }],
    ("foothill", "20284"): [{
        "shape_ids": ("22857_shp-v4E-a2",),
        "box": (3125, 1758, 3150, 1800),
        "path": [
            (3138.9, 1805.2), (3138.9, 1794.4), (3139.2, 1792.7), (3140.0, 1791.2),
            (3141.2, 1790.0), (3142.7, 1789.2), (3144.4, 1789.0), (3173.0, 1789.0),
        ],
    }, {
        "shape_ids": ("22793_shp-v4E-a2", "22837_shp-v4E-a2"),
        "box": (3140, 1758, 3160, 1790),
        "path": [(3189.5, 1789.0), (3169.0, 1789.0)],
    }],
    ("foothill", "10286"): {
        "box": (3588, 1884, 3648, 1915),
        "path": [
            (3616.9, 1925.7), (3616.9, 1946.9), (3616.7, 1948.6), (3615.9, 1950.1),
            (3614.7, 1951.3), (3613.2, 1952.1), (3611.5, 1952.4), (3591.6, 1952.4),
        ],
    },
    ("foothill", "10292"): [{
        "box": (3675, 1795, 3697, 1813),
        "path": [(3682.9, 1830.7), (3680.3, 1827.1), (3680.3, 1790.6)],
    }, {
        "shape_ids": ("15791_shp-v49-a1",),
        "box": (3700, 1720, 3820, 1745),
        "path": [
            (3792.0, 1739.0), (3793.2, 1739.6), (3794.5, 1740.7), (3795.4, 1742.1),
            (3795.9, 1744.1), (3795.9, 1771.1), (3795.5, 1772.9), (3794.9, 1773.9),
            (3794.0, 1774.6), (3792.9, 1775.1), (3791.7, 1775.3), (3729.0, 1775.3),
        ],
    }],
}


DESPIKE_WIN = 3         # densified points (~12 px each side), matching path_check
DESPIKE_ANGLE = 110.0   # deg; sharper than a square street corner
DESPIKE_GAP = 10.0      # px; the path returning this close to where it was a
                        # window ago has doubled back on itself
DESPIKE_MAX = 160.0     # px of arc; a doubling-back longer than this is a real
                        # loop, not a snapping sliver, and is left alone
DESPIKE_CHORD = 34.0    # px; and its two ends must land this close together.
                        # A sliver leaves the line and returns beside where it
                        # left, so straightening it barely moves anything, while
                        # a run whose ends are far apart spans a real bend that
                        # straightening would cut a corner off


def spike_penalty(pts, step=2.0, win=12.0):
    """How un-straight a polyline is: the turning it does beyond a square corner
    where it doubles back on itself, plus what it pays for sewing between two
    streets, measured on a uniform resampling so it is blind to vertex spacing.

    This is scripts/path_check.py's score, computed the same way on the same
    grid. Matching it is what lets the caller's gate promise that no shape
    comes out of a cleanup pass ranking worse than it went in. Cheap enough to
    run on every candidate for every shape, so no pass is kept on faith."""
    P = np.asarray(pts, dtype=float)
    seg = np.hypot(*np.diff(P, axis=0).T)
    cum = np.concatenate([[0], np.cumsum(seg)])
    if cum[-1] < 2 * step:
        return 0.0
    t = np.arange(0, cum[-1], step)
    R = np.c_[np.interp(t, cum, P[:, 0]), np.interp(t, cum, P[:, 1])]
    n = len(R)
    w = max(1, int(round(win / step)))
    if n < 2 * w + 1:
        return 0.0
    a = R[w:-w] - R[:-2 * w]
    b = R[2 * w:] - R[w:-w]
    na, nb = np.hypot(*a.T), np.hypot(*b.T)
    turn = np.degrees(np.arctan2(a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0],
                                 a[:, 0] * b[:, 0] + a[:, 1] * b[:, 1]))
    gap = np.hypot(*(R[2 * w:] - R[:-2 * w]).T)
    # Score only where path_check would: on the drawn map, outside the ghosted
    # Downtown call-out, where the ends of the window are far enough apart to
    # have a turn at all.
    mid = R[w:-w]
    drawn = ((na > 1e-6) & (nb > 1e-6) & (mid[:, 0] >= 0) & (mid[:, 0] <= 4096)
             & (mid[:, 1] >= 708) & (mid[:, 1] <= 4139)
             & ~np.asarray(inside_callout(mid), dtype=bool))
    turn = np.where(drawn, turn, 0.0)
    mag = np.abs(turn)
    cusp = np.where(gap < 12.0, np.maximum(0.0, mag - 92.0), 0.0).sum()
    # and the zigzag: adjacent sharp turns in opposite directions, charged by
    # how sharp the tighter of the pair is, whatever either owes on its own
    sewn = (mag[1:] > 45.0) & (mag[:-1] > 45.0) & (np.sign(turn[1:]) != np.sign(turn[:-1]))
    zig = np.where(sewn, np.minimum(mag[1:], mag[:-1]) - 45.0, 0.0).sum()
    return float(cusp + zig)


def stored_penalty(full):
    """spike_penalty of exactly what a shape would be written out as: simplified
    and rounded to the tenth of a pixel schedule.json carries.

    Not a detail. The doubling-back test turns on a hard 12 px threshold, so a
    hundredth of a pixel can carry a whole run of points across it: jittering a
    shape by 0.02 px can swing its score by half. Score the geometry that ships,
    or the gate below can promise nothing about it."""
    return spike_penalty(np.round(simplify(full), 1))


def despike(full):
    """Straighten thin retrace spikes out of a snapped polyline.

    The snapper sometimes crushes a sharp deviation into a hairpin that darts
    out and straight back on itself within a dozen px, a shape no drawn line
    makes. Each such run is replaced by a straight line between the good points
    just outside it, which removes the dart without moving those points, so no
    new corner appears at the join. Only genuine doubling-back is touched: a
    square street corner turns without returning (its window stays open) and a
    real terminal loop keeps its two arms a block apart, so both are left as
    they are, as is any reversal longer than a snapping sliver could be."""
    n = len(full)
    w = DESPIKE_WIN
    if n < 4 * w:
        return full
    a = full[w:-w] - full[:-2 * w]
    b = full[2 * w:] - full[w:-w]
    na, nb = np.hypot(*a.T), np.hypot(*b.T)
    ang = np.abs(np.degrees(np.arctan2(a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0],
                                       a[:, 0] * b[:, 0] + a[:, 1] * b[:, 1])))
    gap = np.hypot(*(full[2 * w:] - full[:-2 * w]).T)
    hit = (na > 1e-6) & (nb > 1e-6) & (ang > DESPIKE_ANGLE) & (gap < DESPIKE_GAP)
    idx = np.nonzero(hit)[0] + w          # back to full-index space
    if not len(idx):
        return full
    seg = np.hypot(*np.diff(full, axis=0).T)
    cum = np.concatenate([[0], np.cumsum(seg)])
    out = full.copy()
    runs, s, p = [], idx[0], idx[0]
    for i in idx[1:]:
        if i <= p + w:
            p = i
        else:
            runs.append((s, p)); s = p = i
    runs.append((s, p))
    for s, p in runs:
        lo, hi = max(0, s - w), min(n - 1, p + w)
        if (hi - lo < 2 or cum[hi] - cum[lo] > DESPIKE_MAX
                or np.hypot(*(full[hi] - full[lo])) > DESPIKE_CHORD):
            continue
        t = np.linspace(0, 1, hi - lo + 1)[:, None]
        out[lo:hi + 1] = full[lo] * (1 - t) + full[hi] * t
    return out


FOLD_GAP = 14.0     # px; a run that ends this close to where it began has come
                    # back to a point the line already occupied
FOLD_MIN = 24.0     # px of arc; anything shorter is despike's sliver
FOLD_MAX = 190.0    # px of arc; a longer way round is a circuit the sheet draws
                    # rather than a line laid back over itself
FOLD_OUT = 6.0      # px; the run has to go somewhere before coming back, or it
                    # is a line dawdling in place, not a fold
FOLD_REACH = 70.0   # px, and no further. However the arc is spent, this is the
                    # most route a fold can be hiding, and so the most that
                    # flattening one can cost: past it the doubling-back is more
                    # line than any sliver of snapping, and the sheet is likelier
                    # to be drawing a working that really does run out and back.
FOLD_WIDTH = 12.0   # px; and it has to come back *along itself*. Twice the area
                    # a run encloses over its own length is the mean distance
                    # between its two arms: a fold's arms lie on top of each
                    # other, while a route going round something holds them a
                    # block apart.
FOLD_WARP = 4.0     # px of that same gap, in the warp the fold was crushed from
                    # enough that the route went somewhere over the stretch
                    # rather than out and back down one street. Under it the
                    # doubling-back is the route's own and the snapper only
                    # inherited it.
FOLD_KEEP = 0.75    # of the snapped line's arc, the least a cleanup may leave.
                    # The tests above read one fold at a time, and a route whose
                    # arms run a block apart in the warp (a one-way pair, a
                    # circulator drawn as a single line) offers a fold at every
                    # point along it, each of them ordinary. Taken together they
                    # are half the route. Stop distances are carried through this
                    # geometry, so a line that comes out short does not merely
                    # look wrong: the stops stack up on what is left of it, and
                    # the vehicle stands at one of them for the leg it should
                    # have spent driving.


def arc_length(P):
    """Total length along a polyline, px."""
    P = np.asarray(P, dtype=float)
    return float(np.hypot(*np.diff(P, axis=0).T).sum()) if len(P) > 1 else 0.0


def arm_gap(P, i, j):
    """Mean distance between the two arms of the run P[i:j+1]: twice the area
    it encloses over its own length. Near zero where the run doubles back along
    itself, a block's width where it goes round something."""
    run = P[i:j + 1]
    length = np.hypot(*np.diff(run, axis=0).T).sum()
    if length <= 0:
        return 0.0
    x, y = run[:, 0], run[:, 1]
    xr, yr = np.empty_like(x), np.empty_like(y)      # np.roll(-1), without the
    xr[:-1], xr[-1] = x[1:], x[0]                    # gather and the concatenate
    yr[:-1], yr[-1] = y[1:], y[0]
    return abs(np.sum(x * yr - xr * y)) / length


def strands_badge(before, after, badges):
    """Whether reshaping a line from `before` to `after` leaves one of the route's
    own printed badges with no path near it any more.

    A badge stands on the line it names, so a detour that is the only thing
    reaching one is a detour the sheet draws. A run out to a badge and back
    doubles over exactly the way the snapper's folds do, and is the route.
    Gated at the distance a badge is read from its line to begin with, so a
    badge the shape still passes doesn't count."""
    for b in badges:
        if (np.hypot(*(before - b).T).min() <= BADGE_NEAR_INK
                < np.hypot(*(after - b).T).min()):
            return True
    return False


def folds(full, base):
    """The runs of a snapped polyline that double back to where they started,
    and that the warp they came from does not, so the fold is the snapper's
    doing and not the route's.

    Each is the longest run from its start that returns within FOLD_GAP without
    exceeding FOLD_MAX of arc; where two overlap, the one doubling more line
    over itself wins, since it is the one with more to be rid of."""
    n = len(full)
    cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(full, axis=0).T))])
    lo = np.searchsorted(cum, cum + FOLD_MIN, side="left")
    hi = np.minimum(np.searchsorted(cum, cum + FOLD_MAX, side="right") - 1, n - 1)
    # Which points come back within FOLD_GAP of which, asked once of a tree
    # rather than scanned window by window: the pairs are a handful per point,
    # and finding them by hand cost more than everything else here. The tree
    # only narrows the candidates: each is still measured with the same
    # np.hypot on the same two points, so the answer is the scan's, and the
    # slack on the radius keeps a pair sitting exactly on FOLD_GAP from turning
    # on which of the two computes the distance.
    pairs = cKDTree(full).query_pairs(FOLD_GAP * (1 + 1e-9), output_type="ndarray")
    far = np.full(n, -1)
    if len(pairs):
        pi, pj = pairs[:, 0], pairs[:, 1]
        keep = ((np.hypot(*(full[pj] - full[pi]).T) <= FOLD_GAP)
                & (pj >= lo[pi]) & (pj <= hi[pi]))
        pi, pj = pi[keep], pj[keep]
        if len(pi):
            order = np.lexsort((pj, pi))
            pi, pj = pi[order], pj[order]
            last = np.append(pi[1:] != pi[:-1], True)   # each point's furthest partner
            far[pi[last]] = pj[last]
    cands = []
    for i in np.nonzero(far >= 0)[0]:
        i, j = int(i), int(far[i])
        if not FOLD_OUT <= np.hypot(*(full[i:j + 1] - full[i]).T).max() <= FOLD_REACH:
            continue
        if arm_gap(full, i, j) > FOLD_WIDTH or arm_gap(base, i, j) <= FOLD_WARP:
            continue
        cands.append((cum[j] - cum[i], i, j))
    taken, used = [], np.zeros(n, bool)
    for _, i, j in sorted(cands, reverse=True):
        if used[i:j + 1].any():
            continue
        used[i:j + 1] = True
        taken.append((i, j))
    return sorted(taken)


def unfold(full, base, badges=()):
    """Take the folds out of a snapped polyline.

    Where the sheet draws a route the GTFS detours off (a bus pulling round a
    transit centre, a jog through an office park, a terminal loop the schematic
    ends in a stub), the detour has no ink of its own and the snapper crushes it
    onto the line it does have. Nothing there is drawn twice, so the line runs
    out along that ink and straight back down it.

    Only the snapper's folds go, and two things speak for the route against
    taking one out. `base` is the warp the snap displaced point for point, so
    where the warp doubles back too, the retracing is the route's own. `badges`
    are the chips the sheet prints for this route, and one the line would no
    longer reach is the sheet saying it draws the route out there. The badges are
    read against the line as it stands after the folds already taken, so two that
    each look harmless can't between them strand a badge neither would have alone.

    The ink test `undetour` asks (see `_ink_vouches`) does *not* belong here,
    though it looks as though it should. It leaves total drift unchanged and
    costs path_check. The asymmetry is in what replaces a fold: an interior fold
    collapses to a chord between two points already within FOLD_GAP of each
    other, so the test can never fire, while an end fold's replacement is a whole
    leg that reads as marginally further from the strokes than the doubled-over
    pair it replaces, which vetoes precisely the fixes this pass exists for.

    An interior fold is replaced by the straight line between the points either
    side, which don't move. A fold at an *end* doubles over the run to the
    terminus, and collapsing it would leave the route stopping short of the end
    the sheet draws, so that one keeps the leg reaching the terminus and drops
    the other, stretched over the same indices."""
    out = full.copy()
    n = len(full)
    B = np.asarray(badges, dtype=float).reshape(-1, 2)
    for i, j in folds(full, base):
        cand = out.copy()
        if i == 0 or j == n - 1:
            e = j if i == 0 else i
            m = int(np.hypot(*(full[i:j + 1] - full[e]).T).argmax()) + i
            leg = resample(full[m:j + 1] if i == 0 else full[i:m + 1], j - i + 1)
            cand[i:j + 1] = leg if len(leg) == j - i + 1 else full[m]
        else:
            t = np.linspace(0, 1, j - i + 1)[:, None]
            cand[i:j + 1] = full[i] * (1 - t) + full[j] * t
        if not strands_badge(out, cand, B):
            out = cand
    return out


# ---- detours: the snapper riding a neighbour's ink and coming back ----------
# The mask a bus route snaps onto is the whole *agency's* drawn lines: one
# undifferentiated blob of ink per legend colour (see `agency_tree` in main).
# It cannot tell one route of an agency from another. That is fine while a
# route's own line is drawn, since its own line is the nearest ink. It stops being
# fine where the sheet paints something over that line: a place label, a station
# marker, another route crossing on top. The ink under the label is missing from
# the mask, so the nearest ink for that stretch is a *sibling route*, and the
# smoothed displacement walks the path onto it and back.
#
# Nothing else in the build sees this. `maskable` covers the opposite case, where
# the sheet drew nothing at all and the warp is rightly kept; here there is
# plenty of ink and it belongs to the wrong line. And `spike_penalty` charges
# only turning that doubles back within 12 px, while the 61-point smoothing makes
# an occlusion a *smooth bulge* with no sharp turn in it.
#
# What does see it is the warp. `base` and `full` are the same points before and
# after snapping, index for index, so a stretch leaving `base` far and returning
# is the snapper having found ink the warp says is not this route's. The
# discriminators against a legitimate correction: it returns (a real fix to a bad
# warp stays moved), it is bounded in arc, and no badge vouches for it. A chip
# inside the excursion means the sheet really does print the line out there.
DETOUR_MIN = 13.0     # px *past the sustained correction*; under this the
                      # snapper is refining, not relocating
DETOUR_ENDS = 7.0     # px; the run has to start and finish back on the
                      # correction, which separates an excursion from a fix
DETOUR_PEAK = 21.0    # px; and reach this far past it at its worst, or it is
                      # inside the warp's own error and not worth charging
DETOUR_ARC = 650.0    # px of arc. Longer than this the snapper is not detouring
                      # round an obstruction, it is tracking something for a
                      # sustained stretch, and the badges are the better judge
DETOUR_WEIGHT = float(os.environ.get("DETOUR_WEIGHT", 6.0))
                      # degrees of spurious turning that one px of excursion is
                      # worth, for the ballot in main(). The two measures are in
                      # different units and the ballot has to add them: a spike
                      # score runs to the hundreds while an excursion is tens of
                      # px, so unweighted the detour term is noise and the pass
                      # that fixes it never wins, even where it takes the
                      # excursion to zero. A
                      # detour is also the worse defect of the two: it puts the
                      # vehicle on the wrong street, where a kink only makes the
                      # right one look untidy.
DETOUR_BADGE = 40.0   # px; how near a chip has to be for the path to count as
                      # sitting on it at all
DETOUR_VOUCH = 9.0    # px. A chip near the excursion is not evidence *for* it:
                      # the sheet prints them every 50-100 px, so a route is
                      # within a chip's length of one almost everywhere along
                      # itself, so a plain proximity test vetoes every detour
                      # there is. A chip only speaks for
                      # the excursion if *taking it out* would walk the path
                      # this much further from it than it is now.
DETOUR_INK = 5.0      # px, at INK_QUANTILE over the run. Where the drawing is
                      # to be had it gets the last word over the chips: a
                      # flattening that would stand this much further from the
                      # drawn line than the excursion does is not a flattening,
                      # it is the removal of the line.
INK_QUANTILE = float(os.environ.get("INK_QUANTILE", 0.85))
                      # of the run, sorted by distance from the drawing. The
                      # ends of a widened run agree whatever is done to its
                      # middle, so a median mostly reports that agreement; this
                      # reads the far end of the run instead. Set at the most a
                      # label can knock out of a mask; see `_ink_vouches`.


def _flatten_run(full, base, lo, hi):
    """The run with its excursion taken out. See undetour, which applies it."""
    d = full - base
    t = np.linspace(0, 1, hi - lo + 1)[:, None]
    return base[lo:hi + 1] + d[lo] * (1 - t) + d[hi] * t


def _badge_vouches(full, base, lo, hi, B):
    """Whether a route-number chip speaks for this excursion, i.e. whether
    flattening it would carry the path away from a chip it is currently on."""
    R = full[lo:hi + 1]
    cur = float(np.sqrt(((B[:, None, :] - R[None]) ** 2).sum(-1)).min())
    if cur > DETOUR_BADGE:
        return False                       # not on a chip to begin with
    F = _flatten_run(full, base, lo, hi)
    new = float(np.sqrt(((B[:, None, :] - F[None]) ** 2).sum(-1)).min())
    return new > cur + DETOUR_VOUCH


def _ink_vouches(full, base, lo, hi, tree):
    """Whether the drawn line itself speaks for this excursion, i.e. whether
    flattening it would carry the path off the artwork altogether.

    The badge test above is a coarse proxy for this: chips are printed every
    50-100 px, so a run a few hundred px long can hold two of them, and a
    flattening that trades one for the other passes even when it cuts a genuine
    corner across blank page.

    Where the PDF's own strokes are to be had they are the better witness, being
    the drawing itself, whole underneath every label painted over it. The
    agencies that most need this test have no vector ink and snap onto a colour
    mask, which has label-shaped holes in it, and the stretch a genuine detour
    should flatten back onto is exactly the stretch a label knocked out. That
    only defeats a test that reads the hole: a word covers a short piece of a run
    and the drawing resumes either side of it, so the comparison need only be
    made somewhere the hole cannot reach.

    Which is why the two versions are compared at `INK_QUANTILE` of their
    distance rather than at the median. The widened run reaches out to where the
    displacement has come back, so over its ends both versions sit on the same
    ink and a median mostly reports that agreement, enough to flatten real
    corners. Reading further out is worse rather than better: at the maximum
    a single stray point decides, and the ink-snapped routes, whose strokes have
    no holes to forgive, start losing genuine fixes. 0.85 is the swept floor of
    total drift.

    What the drawing cannot answer for is ground it is deliberately kept off.
    `pdf_ink` drops every stroke inside the Downtown call-out and the other
    regions the masks skip, so *any* flattening landing there reads as leaving
    the artwork and the test would vouch for whatever the snapper did on the way
    in. So the comparison is made only where a mask could have held something,
    and a run flattening mostly into the panel is left to the badges as before."""
    R = full[lo:hi + 1]
    F = np.asarray(_flatten_run(full, base, lo, hi))
    keep = maskable(R) & maskable(F)
    if keep.sum() < max(4, len(F) // 2):
        return False
    q = 100 * INK_QUANTILE
    cur = float(np.percentile(tree.query(R[keep])[0], q))
    new = float(np.percentile(tree.query(F[keep])[0], q))
    return new > cur + DETOUR_INK


def detour_runs(full, base, badges=(), ink=None):
    """Stretches where `full` leaves `base` a long way and returns to it.

    Measured against the *sustained* part of the correction, not against the
    warp itself. A shape the badges have rightly carried bodily onto its street
    sits at a steady offset from the warp for its whole length, and against an
    absolute threshold that baseline either swamps every excursion or, worse,
    never lets
    one close, because the displacement never returns to zero for the run to end
    at. A median over a window wider than any detour recovers that baseline
    without being dragged up by the detour sitting inside it, and what is left
    over it is the excursion.

    Yields (lo, hi, peak): the index span, widened out to where the path is
    genuinely back on the sustained correction, and how far past it it got."""
    off = np.hypot(*(full - base).T)
    n = len(off)
    if n < 16:
        return []
    cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(base, axis=0).T))])
    step = max(1e-6, cum[-1] / max(1, n - 1))
    w = int(min(n // 2 * 2 - 1, max(9, DETOUR_ARC / step))) | 1
    off = off - ndi.median_filter(off, size=w, mode="nearest")
    B = np.asarray(badges, dtype=float) if len(badges) else None
    out, i = [], 0
    while i < n:
        if off[i] <= DETOUR_MIN:
            i += 1
            continue
        j = i
        while j + 1 < n and off[j + 1] > DETOUR_MIN:
            j += 1
        nxt = j + 1
        # widen to where the displacement has actually come back to the warp
        lo, hi = i, j
        while lo > 0 and off[lo] > DETOUR_ENDS:
            lo -= 1
        while hi < n - 1 and off[hi] > DETOUR_ENDS:
            hi += 1
        i = nxt
        # An excursion that runs off the end of the shape never came back, so
        # there is nothing to say it is an excursion rather than a correction.
        if off[lo] > DETOUR_ENDS or off[hi] > DETOUR_ENDS:
            continue
        if cum[hi] - cum[lo] > DETOUR_ARC:
            continue
        k = lo + int(np.argmax(off[lo:hi + 1]))
        peak = float(off[k])
        if peak < DETOUR_PEAK:
            continue
        if B is not None and _badge_vouches(full, base, lo, hi, B):
            continue
        if ink is not None and _ink_vouches(full, base, lo, hi, ink):
            continue
        out.append((lo, hi, peak))
    return out


def detour_penalty(full, base, badges=(), ink=None):
    """How much of a shape is off its line and back. The measure `spike_penalty`
    cannot make, and the reason the ballot in main() scores both."""
    return float(sum(pk - DETOUR_PEAK
                     for _, _, pk in detour_runs(full, base, badges, ink)))


def undetour(full, base, badges=(), ink=None):
    """Put a detoured stretch back on the warp.

    The correction either side of the excursion is real, since it is what put
    the line on its own ink, so it is kept and interpolated across rather than
    dropping the stretch flat onto the warp and leaving a step at each join.
    What the stretch loses is only the part of the displacement that took it to
    a neighbour's ink, which is the part with nothing to vouch for it."""
    runs = detour_runs(full, base, badges, ink)
    if not runs:
        return full
    out, d = full.copy(), full - base
    for lo, hi, _ in runs:
        t = np.linspace(0, 1, hi - lo + 1)[:, None]
        out[lo:hi + 1] = base[lo:hi + 1] + d[lo] * (1 - t) + d[hi] * t
    return out


DETOUR_AUDIT = []     # (peak, feed, route, x, y) for the report main() prints


def apply_override(full, base, spec, sid=None):
    """Splice a hand-drawn corridor into a snapped shape.

    A `shape_ids` tuple limits the spec to named GTFS variants.

    `full` (snapped) and `base` (warped) are equal-length and index-aligned, so
    stops keep projecting onto the warp and carrying over. `spec["box"]` (warp
    px) brackets the stretch to replace; the run of the shape inside it is
    swapped for `spec["path"]`, resampled to the same point count and oriented
    to the shape's direction of travel, so the alignment and the stop timing
    both hold. A shape that doesn't enter the box is left untouched.

    `spec["pass"]` picks one contiguous run of the shape inside the box.
    Without it the run is everything from the first point inside to the last."""
    if spec.get("shape_ids") and sid not in spec["shape_ids"]:
        return full
    B = np.asarray(base, dtype=float)
    x0, y0, x1, y1 = spec["box"]
    inside = np.where((B[:, 0] >= x0) & (B[:, 0] <= x1)
                      & (B[:, 1] >= y0) & (B[:, 1] <= y1))[0]
    if "pass" in spec and len(inside):
        runs = np.split(inside, np.where(np.diff(inside) > 1)[0] + 1)
        inside = runs[spec["pass"]]
    if len(inside) < 2:
        return full
    lo, hi = int(inside[0]), int(inside[-1])
    path = np.asarray(spec["path"], dtype=float)
    # Orient by the course the shape holds across the box, not by which end of
    # the corridor its entry point is nearer. The two agree wherever the box is
    # entered near one end of the drawn stretch, but where the sheet ends a route
    # partway along the corridor the entry point can stand all but equidistant
    # from the path's two ends. A distance that close to tied decides nothing,
    # while the direction of travel is not close at all.
    seg = (path if spec.get("forward") or np.dot(B[hi] - B[lo], path[-1] - path[0]) >= 0
           else path[::-1])                # run the corridor the way the shape does
    d = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(seg, axis=0).T))])
    t = np.linspace(0, d[-1], hi - lo + 1)
    if spec.get("waypoints"):
        prior = B[lo:hi + 1]
        source_d = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(prior, axis=0).T))])
        source, target = zip(*spec["waypoints"])
        a = np.r_[0, project_onto(prior, source_d, source)[0], source_d[-1]]
        b = np.r_[0, project_onto(seg, d, target)[0], d[-1]]
        if np.any(np.diff(a) <= 0) or np.any(np.diff(b) <= 0):
            raise ValueError("override waypoints must follow the shape and drawn path")
        t = np.interp(source_d, a, b)
    res = np.c_[np.interp(t, d, seg[:, 0]), np.interp(t, d, seg[:, 1])]
    out = np.array(full, dtype=float)
    out[lo:hi + 1] = res
    return [tuple(p) for p in out]


BRANCH_FLOOR = 24.0    # px further than the nearest variant a badge may sit and
                       # still be shared, about the width of a drawn street
SLIDE_SPAN = 800.0     # px across a route's badges that one slide can stand for:
                       # the warp's error holds over a few miles of map, and a
                       # route badged over more ground than this is out by a
                       # different vector at each end


def branch_anchors(anchors, sid, sids, kd_for, slide_for, skip=()):
    """The badges that belong to *this* variant of a route, less any the route
    is not to anchor on at all (SKIP_ANCHORS).

    route_anchors finds every badge the sheet prints for a route, and a shape
    gets all of them. But a shape is one variant, and where a route forks, the
    badges on one fork still fall inside the anchor gate of a variant taking the
    other, and the fit drags that variant bodily across.

    A badge is printed on one line, so it speaks for whichever variant passes
    nearest it: keep it while this shape comes within a street's width of as
    near, drop it when another explains it better. On the trunk every variant is
    equally close and they all keep it, so this only bites at a fork. A route
    with one shape has nothing to compare against and keeps the lot.

    The comparison is additive rather than a ratio, which fails in exactly the
    places badges are needed most: where the warp is good every variant is a few
    px away and a ratio is meaningless, and where it is bad every distance is
    inflated by the same local error, so the slack is measured in the error
    rather than in streets. 24 px is under the 30 that separates parallel drawn
    lines, so a badge on the next street over can't be shared.

    That slack is what the badges are read against the *slid* route for. Where
    the warp is out by about half the distance between two parallel drawn
    lines (a feed pairing two lines under one route puts a variant on each, so
    the pair's badges are printed a street apart), a badge sitting between them
    is nearer the wrong variant by less than the slack, and every variant keeps
    every badge. The error is common to the variants, so taking it off first
    leaves the comparison to be decided by the distance between the drawn lines,
    which is wider than the slack."""
    if skip:
        anchors = [a for a in anchors
                   if all(math.dist(a, q) > SKIP_NEAR for q in skip)]
    if not anchors or len(sids) < 2:
        return anchors
    A = np.asarray(anchors, dtype=float)
    A = A - slide_for(sids, A)
    dists = [kd_for(s).query(A)[0] for s in sids]
    best = np.min(np.vstack(dists), axis=0)
    mine = dists[sids.index(sid)]
    return [a for a, k in zip(anchors, mine <= best + BRANCH_FLOOR) if k]


TRACE_STEP = 4.0          # px; lattice pitch for walking the drawn line
TRACE_PAD = 80.0          # px of slack around the two badges, for a bowed line
                          # and for a corridor that leaves their box entirely, which
                          # a route turning a corner between two badges does: Metro
                          # 182 runs 63 px east of the eastern badge before turning
                          # back, so at 60 the lattice cut the corner off the map and
                          # the walk came back "no path" for a corridor that is drawn
TRACE_REACH = 5.0         # px; how close a lattice cell must be to drawn pixels,
                          # loose enough to step over the glyphs crossing a line
TRACE_SPAN = (float(os.environ.get("TRACE_MIN", 60.0)), 700.0)   # px between badges
                          # worth walking between
TRACE_DETOUR = (float(os.environ.get("TRACE_LO", 0.75)),
                float(os.environ.get("TRACE_HI", 1.35)))  # trusted band of
                          # walked length / shape length; sweepable, since what it
                          # costs is measured in routes rather than argued
TRACE_SAMPLE = 30.0       # px of walked line per intermediate anchor
TRACE_LIMIT = float(os.environ.get("TRACE_LIMIT", 4.0))   # times the shape's arc a
                          # walk may run to be worth aligning at all; past this it
                          # is not a rate difference, it is a different journey
BRIDGE_MAX = 40.0         # px of interruption a walk may step across
BRIDGE_HOOD = 7.0         # px of drawing read to say which way a line runs there
BRIDGE_INTO = 0.5         # cos 60 deg: how squarely each side must run into
                          # the hole, which allows a corner inside it

_PATHS = {}   # keyed by tree identity, safe because _TREES holds every tree
              # for the life of the process, so no id is ever reused


def line_headings(P, tree, hood=BRIDGE_HOOD):
    """Unit direction the drawing runs in at each of the points P, or (0,0)
    where there isn't enough of it nearby to say.

    The principal axis of the drawn pixels around a point: a line's pixels lie
    along it, so the largest eigenvector of their covariance is the direction
    it runs. Sign is arbitrary and every caller treats it that way."""
    out = np.zeros((len(P), 2))
    data = np.asarray(tree.data)
    rows, mats = [], []
    for i, nb in enumerate(tree.query_ball_point(P, hood, workers=-1)):
        if len(nb) < 4:
            continue
        Q = data[nb]
        Q = Q - Q.mean(0)
        rows.append(i)
        mats.append(Q.T @ Q)
    if not rows:
        return out
    # One call for every neighbourhood rather than one per point: each
    # covariance is still built from its own pixels the same way, and eigh on a
    # stack is the same 2x2 decomposition of each of them.
    w, v = np.linalg.eigh(np.stack(mats))
    line = w[:, 1] > 3 * np.maximum(w[:, 0], 1e-9)   # a line, not a blob or a corner
    out[np.array(rows)[line]] = v[line][:, :, 1]
    return out


def bridges(C, free, tree, step, gap=BRIDGE_MAX):
    """Edges that step across an interruption in the drawing, as (rows, cols,
    weights) for the lattice graph.

    The sheet interrupts its own lines. It knocks the stroke out to make room
    for the chips it prints on them, leaving a hole a few tens of px wide, and a
    label crossing a line takes a bite out of any mask of it. Either way the
    corridor walk stops dead, `trace_anchors` gets nothing, and the stretch is
    interpolated straight: the chord across whatever corner the route turns
    there. It is the root cause behind most corners cut across blank page.

    A hole is not a shortcut, and the difference is legible: at a hole the line
    stops and starts again *on the same heading*, while a shortcut leaves one
    line for another that runs some other way. So from every cell where the
    drawing runs in a definite direction, look along that direction: if the
    lattice goes unfree and then free again within `gap`, and the drawing at
    the far side runs the same way, connect them. The edge costs what it spans,
    so a bridged walk is still judged on its length by the band above.

    This is the directed bridge the notes reached for and ruled the isotropic
    version out of: a closing operation hangs word-shaped blobs off the
    underside of every street it touches, because it fills in all directions at
    once. This one fills along the line and nowhere else."""
    nx, ny = free.shape
    P = C.reshape(-1, 2)
    cand = np.flatnonzero(free)
    if not len(cand):
        return np.empty(0, int), np.empty(0, int), np.empty(0)
    H = line_headings(P[cand], tree)
    known = np.abs(H).sum(1) > 0
    cand, H = cand[known], H[known]
    if not len(cand):
        return np.empty(0, int), np.empty(0, int), np.empty(0)

    # Where the drawing stops: one step on along its own heading is off it.
    # `out` is the way it was running when it stopped, so it points into the
    # hole. Only these can carry a bridge, which is most of the safety in this:
    # a line crossing another, or running past it, is not an end and is never a
    # candidate, so nothing here can hop between two lines that merely meet.
    ends, out = [], []
    for sign in (1.0, -1.0):
        nxt = P[cand] + sign * H * step
        gx = np.clip(np.rint((nxt[:, 0] - C[0, 0, 0]) / step).astype(int), 0, nx - 1)
        gy = np.clip(np.rint((nxt[:, 1] - C[0, 0, 1]) / step).astype(int), 0, ny - 1)
        for i in np.flatnonzero(~free[gx, gy]):
            ends.append(int(i))
            out.append(sign * H[i])
    if not ends:
        return np.empty(0, int), np.empty(0, int), np.empty(0)
    ends, out = np.asarray(ends), np.asarray(out)

    # Two ends bridge when each runs into the hole the other runs into. A
    # straight line interrupted mid-run is the easy case, both pointing along
    # the same axis; the case that matters more is a corner whose *junction* is
    # what got knocked out, where the two arms stop a couple of dozen px apart
    # and no test of "same heading" can join them, the drawing having turned
    # inside the hole. Facing each other is what they still do, so that is asked.
    # Anything perpendicular fails it flat, and the gap between two parallel
    # streets is exactly that, which is the failure to avoid.
    kd = cKDTree(P[cand[ends]])
    rows, cols, w = [], [], []
    for i in range(len(ends)):
        best, bestd = None, np.inf
        for k in kd.query_ball_point(P[cand[ends[i]]], gap):
            d = P[cand[ends[k]]] - P[cand[ends[i]]]
            n = float(np.hypot(*d))
            if n <= step or n >= bestd:
                continue
            u = d / n
            if u @ out[i] < BRIDGE_INTO or -u @ out[k] < BRIDGE_INTO:
                continue                    # not the two sides of one hole
            best, bestd = k, n
        if best is not None:
            rows.append(cand[ends[i]]); cols.append(cand[ends[best]]); w.append(bestd)
    return (np.asarray(rows, int), np.asarray(cols, int), np.asarray(w, float))


def mask_path(a, b, tree, step=TRACE_STEP, pad=TRACE_PAD, reach=TRACE_REACH,
              over_holes=False):
    """(polyline, length) of the shortest route from a to b that stays on the
    drawn mask, or (None, None) if the mask doesn't connect them.

    A coarse lattice over the two points' bounding box, cells kept where drawn
    pixels are within `reach`, 8-connected, Dijkstra. The lattice is
    deliberately blunt: drawn lines are ~8 px wide, so a 4 px pitch keeps every
    corridor connected while leaving only a few thousand nodes to search. The
    walk is only ever used to aim the snap, which then refines onto the pixels.

    The drawing is interrupted, and the walk steps across the interruptions it
    can justify; see `bridges` below. Widening `reach` instead is the wrong
    tool: at 6 px the lattice steps onto the glyphs beside a line and comes back
    with a shortcut through the words. A bridge crosses blank page only where
    the line resumes on the same
    heading, which is what an interruption looks like and a shortcut doesn't.

    over_holes offers them from the start, for a caller that can judge the
    answer's length: where a block closes round a hole the drawing still
    connects, so the ordering above never asks for a bridge."""
    key = (id(tree), round(a[0]), round(a[1]), round(b[0]), round(b[1]), over_holes)
    if key in _PATHS:                  # a route's variants share their badges
        return _PATHS[key]
    a, b = np.asarray(a, float), np.asarray(b, float)
    lo, hi = np.minimum(a, b) - pad, np.maximum(a, b) + pad
    nx, ny = (int(np.ceil((hi[k] - lo[k]) / step)) + 1 for k in (0, 1))
    C = np.stack(np.meshgrid(lo[0] + step * np.arange(nx),
                             lo[1] + step * np.arange(ny), indexing="ij"), -1)
    # Only whether each cell is within `reach` of the drawing, never how far
    # past it, so the query is bounded, which lets the tree stop descending on
    # the cells over blank page, and spread over the cores.
    free = (tree.query(C.reshape(-1, 2), distance_upper_bound=reach,
                       workers=-1)[0] < reach).reshape(nx, ny)
    ia, ib = (int(np.abs(C - p).sum(2).argmin()) for p in (a, b))
    free.flat[[ia, ib]] = True         # the badges themselves are on the line
    idx = np.arange(nx * ny).reshape(nx, ny)
    rows, cols, w = [], [], []
    for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
        s0 = idx[max(0, -dx):nx - max(0, dx), max(0, -dy):ny - max(0, dy)]
        s1 = idx[max(0, dx):nx - max(0, -dx), max(0, dy):ny - max(0, -dy)]
        ok = free.flat[s0] & free.flat[s1]
        rows.append(s0[ok])
        cols.append(s1[ok])
        w.append(np.full(int(ok.sum()), step * math.hypot(dx, dy)))

    def solve(extra=None):
        r, c, ww = list(rows), list(cols), list(w)
        if extra is not None:
            r.append(extra[0]); c.append(extra[1]); ww.append(extra[2])
        G = sparse.coo_matrix((np.concatenate(ww),
                               (np.concatenate(r), np.concatenate(c))),
                              shape=(nx * ny, nx * ny))
        return dijkstra(G + G.T, indices=ia, return_predecessors=True)

    dist, pred = solve(bridges(C, free, tree, step) if over_holes else None)
    if not np.isfinite(dist[ib]) and not over_holes:
        # Only now, and this ordering is the whole safety of it. A bridge is for
        # a corridor the drawing does not connect at all; where it does connect,
        # the drawn way round is the one to take. Offered as an ordinary edge
        # instead, a bridge cuts corners that are drawn: the two ends either
        # side of a drawn corner face each other across it, so the shortcut wins
        # on length and the route leaves the ink it was sitting on.
        dist, pred = solve(bridges(C, free, tree, step))
    if not np.isfinite(dist[ib]):
        _PATHS[key] = (None, None)
        return _PATHS[key]
    walk = [ib]
    while walk[-1] != ia:
        walk.append(pred[walk[-1]])
    _PATHS[key] = (C.reshape(-1, 2)[walk[::-1]], float(dist[ib]))
    return _PATHS[key]


ALIGN_SAMPLES = 24     # points each curve is read at when the two are aligned
_ALIGN_OFF = False     # set while the same shape is fitted without aligned walks
_ALIGN_USED = 0        # aligned walks taken since the count was last read


def align_used():
    """How many aligned walks the last fit took, and reset. The caller fits the
    shape a second time without them when this is non-zero, and keeps whichever
    result is better. Nothing here is trusted, only measured."""
    global _ALIGN_USED
    n, _ALIGN_USED = _ALIGN_USED, 0
    return n


_LAST_SNAP = None      # the arguments of the last snap, so it can be repeated


def snap_recording(*args, **kw):
    """snap_coherent, remembering how it was called so the same fit can be run
    again with the aligned walks refused."""
    global _LAST_SNAP
    _LAST_SNAP = (args, kw)
    return snap_coherent(*args, **kw)


def resnap_without_alignment():
    """The last snap, fitted again with out-of-band walks left out."""
    global _ALIGN_OFF
    if _LAST_SNAP is None:
        return None
    _ALIGN_OFF = True
    try:
        return snap_coherent(*_LAST_SNAP[0], **_LAST_SNAP[1])
    finally:
        _ALIGN_OFF = False
        align_used()


def ink_offset(P, tree, q=0.85):
    """How far a path sits from the drawing it should be on, read high enough
    up the distribution that a hole in a mask cannot answer for the whole of
    it, the same reading `_ink_vouches` takes and for the same reason."""
    if tree is None or P is None or not len(P):
        return 0.0
    return float(np.quantile(tree.query(np.asarray(P, float))[0], q))
ALIGN_SPACING = float(os.environ.get("ALIGN_SPACING", 10.0))   # px of shape
                       # between two aligned anchors, so the field stays smooth
ALIGN_DEG = float(os.environ.get("ALIGN_DEG", 70.0))   # mean heading
                       # disagreement, deg, an alignment may leave. Loose on
                       # purpose: what decides an alignment is the measurement
                       # afterwards, not this, and swept from 20 to 999 the
                       # results stop changing at 70, so it bounds the absurd
                       # and nothing else. Tightening it to 20 costs 6 % of
                       # the drift and 19 % of the hairpin score


def _headings(P, k):
    """Unit-tangent angles at k evenly spaced steps along a polyline."""
    P = np.asarray(P, float)
    cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(P, axis=0).T))])
    if cum[-1] <= 0:
        return None, None
    t = np.linspace(0, cum[-1], k + 1)
    Q = np.c_[np.interp(t, cum, P[:, 0]), np.interp(t, cum, P[:, 1])]
    d = np.diff(Q, axis=0)
    if (np.hypot(*d.T) > 1e-9).sum() < 3:
        return None, None
    return np.arctan2(d[:, 1], d[:, 0]), t


def align_walk(walk, seg):
    """Where each point of `walk` sits along `seg`, as a fraction of `seg`.

    The walk and the shape's own stretch run over the same ground at different
    rates, which is the difficulty here. The rate is not constant either: the
    sheet compresses one street and stretches the next, so no single scale
    relates them. What survives is the *order* of the turns, because the warp is
    smooth: it can put a corner in the wrong place but not in the wrong order.

    So align the two by their headings, letting either run slow or fast
    (Dynamic Time Warping over the wrapped angle difference), and read each
    walk sample's place along the shape off the alignment. Returns None when the
    two courses cannot be aligned at all, which is the honest reading of "this
    walk is not this stretch of route"."""
    ka, kb = ALIGN_SAMPLES, ALIGN_SAMPLES
    wa, wt = _headings(walk, ka)
    sa, st = _headings(seg, kb)
    if wa is None or sa is None:
        return None, None
    d = wa[:, None] - sa[None, :]
    cost = np.abs(np.arctan2(np.sin(d), np.cos(d)))
    D = np.full((ka + 1, kb + 1), np.inf)
    D[0, 0] = 0.0
    for i in range(1, ka + 1):
        prev, cur = D[i - 1], D[i]
        for j in range(1, kb + 1):
            cur[j] = cost[i - 1, j - 1] + min(prev[j], cur[j - 1], prev[j - 1])
    i, j, pairs = ka, kb, []
    while i > 0 and j > 0:
        pairs.append((i - 1, j - 1))
        k = int(np.argmin([D[i - 1, j - 1], D[i - 1, j], D[i, j - 1]]))
        i, j = (i - 1, j - 1) if k == 0 else (i - 1, j) if k == 1 else (i, j - 1)
    pairs.reverse()
    if not pairs:
        return None, None
    mean_deg = math.degrees(sum(cost[p] for p in pairs) / len(pairs))
    # each walk sample's place along the shape, in [0,1], made non-decreasing
    frac = np.zeros(ka)
    seen = np.zeros(ka, bool)
    for a, b in pairs:
        frac[a] = max(frac[a], (b + 0.5) / kb)
        seen[a] = True
    for a in range(1, ka):
        if not seen[a]:
            frac[a] = frac[a - 1]
        frac[a] = max(frac[a], frac[a - 1])
    return frac, mean_deg


def trace_anchors(s, D, A, P, cum, tree):
    """Add intermediate anchors by walking the drawn line between badges.

    Two badges of a route bracket a stretch of its drawn line, but the
    displacement between them is interpolated straight, and where the map is
    schematic that straight guess lands on the wrong street: a warp out by more
    than the width of a block settles the interpolation onto the neighbouring
    one. Walking the mask from badge to badge recovers the corridor itself, and
    sampling that walk pins the stretch to it, close enough for the snap passes
    to finish.

    The walk is trusted only when it comes out about as long as the shape says
    the stretch should be. The drawn lines are one connected web, so a walk
    that cuts a corner the route actually turns shows up as conspicuously
    shorter than the shape; anything outside the band keeps the straight
    interpolation.

    "As long as the shape says" is measured on the shape as it stands, which on
    the first pass is the warp. So where the warp is bad enough to need this,
    the measure is bad too, and the walk that would fix it can read as a
    detour. That is why the count of walks taken comes back with the anchors:
    the caller re-fits while it keeps rising, and a stretch the warp talked it
    out of is walked on a later pass, once the badges have brought the arc
    length to something like the truth."""
    out_s, out_D, walked, believed = [s[:1]], [D[:1]], 0, 0
    for i in range(len(s) - 1):
        ds = s[i + 1] - s[i]
        if ds > 0 and TRACE_SPAN[0] < math.dist(A[i], A[i + 1]) < TRACE_SPAN[1]:
            walk, length = mask_path(A[i], A[i + 1], tree)
            if walk is not None and not (TRACE_DETOUR[0] * ds < length
                                         < TRACE_DETOUR[1] * ds):
                # Out of band may be a walk round a hole rather than along the
                # drawing. Ask again across the holes; the band is what keeps
                # the corner-cutting bridges out.
                w2, l2 = mask_path(A[i], A[i + 1], tree, over_holes=True)
                if w2 is not None and TRACE_DETOUR[0] * ds < l2 < TRACE_DETOUR[1] * ds:
                    walk, length = w2, l2
            if walk is None:
                pass
            elif TRACE_DETOUR[0] * ds < length < TRACE_DETOUR[1] * ds:
                # Comparable lengths: run at the same rate, as before.
                wcum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(walk, axis=0).T))])
                k = max(1, round(length / TRACE_SAMPLE))
                t = np.arange(1, k) / k
                q = np.c_[np.interp(t * wcum[-1], wcum, walk[:, 0]),
                          np.interp(t * wcum[-1], wcum, walk[:, 1])]
                sv = s[i] + t * ds
                out_s.append(sv)
                out_D.append(q - np.c_[np.interp(sv, cum, P[:, 0]),
                                       np.interp(sv, cum, P[:, 1])])
                walked += 1
                believed += 1
            elif not _ALIGN_OFF and length < TRACE_LIMIT * ds:
                # Out of band, which until now threw the walk away. But the band
                # is not a test of whether the corridor is the route's. It is
                # the range over which "same rate" holds, and outside it the
                # anchors land at the wrong points and saw the line into
                # hairpins. Align the two courses instead and place the anchors
                # where they actually correspond; if they cannot be aligned,
                # then it really is the wrong corridor and it goes.
                seg = P[max(0, int(np.searchsorted(cum, s[i]))):
                        int(np.searchsorted(cum, s[i + 1])) + 1]
                frac, deg = align_walk(walk, seg)
                if frac is None or deg > ALIGN_DEG:
                    out_s.append(s[i + 1:i + 2]); out_D.append(D[i + 1:i + 2])
                    continue
                wcum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(walk, axis=0).T))])
                k = max(1, round(length / TRACE_SAMPLE))
                t = np.arange(1, k) / k
                q = np.c_[np.interp(t * wcum[-1], wcum, walk[:, 0]),
                          np.interp(t * wcum[-1], wcum, walk[:, 1])]
                # each sampled walk point's place along the shape, off the alignment
                ft = np.interp(t, (np.arange(len(frac)) + 0.5) / len(frac), frac)
                ft = np.maximum.accumulate(np.clip(ft, 0.0, 1.0))
                sv = s[i] + ft * ds
                # Spaced along the *shape*, not along the walk. A walk three
                # times the arc packs three anchors into every px of shape it
                # corresponds to, and neighbouring anchors a px apart carrying
                # displacements tens of px apart is a cliff in the field the fit
                # interpolates, which comes out as the hairpins that made the
                # widened band look like a bad idea in the first place.
                keep = np.diff(sv, prepend=s[i] - ALIGN_SPACING) >= ALIGN_SPACING
                if keep.sum() < 1:
                    out_s.append(s[i + 1:i + 2]); out_D.append(D[i + 1:i + 2])
                    continue
                sv, q = sv[keep], q[keep]
                out_s.append(sv)
                out_D.append(q - np.c_[np.interp(sv, cum, P[:, 0]),
                                       np.interp(sv, cum, P[:, 1])])
                walked += 1
                global _ALIGN_USED
                _ALIGN_USED += 1
        out_s.append(s[i + 1:i + 2])
        out_D.append(D[i + 1:i + 2])
    return np.concatenate(out_s), np.concatenate(out_D), walked, believed


ANCHOR_GATE = 120.0   # px a badge may stand from a shape and still count for it,
                      # and so also the furthest a slide is worth searching
ANCHOR_PASSES = 3     # times the anchor fit may be re-run to pick up more badges
ANCHOR_PITCH = (8.0, 2.0)   # px; the slide is searched coarse, then refined
ANCHOR_DRAG = 0.15    # px of residual charged per px of slide, per badge
ANCHOR_GAIN = 0.5     # of the badge residual a slide must clear to be believed
CROSSED_APART = 20.0  # px between two badges before they are different streets
CROSSED_SPAN = 30.0   # px along the shape within which they'd be the same stretch

PASS_SLACK = 4.0      # px. A second place the shape comes this near a badge is
                      # the same drawn line run twice, not a parallel one: half
                      # a line width, where two parallel streets are a street.
PASS_RISE = 40.0      # px. And it is a second *pass* only if the shape left the
                      # badge in between, going at least this far from it and
                      # coming back. A route running alongside a badge holds much
                      # the same distance for hundreds of px, and every point of
                      # that run is within the slack of every other.
PASS_BACK = -0.5      # cos 120 deg: and it has to be running back the other way
PASS_HOOD = 12.0      # px of shape read either side of a pass, for its heading


def _pass_heading(P, cum, k, hood=PASS_HOOD):
    """Unit course the shape holds where it passes a badge."""
    lo = int(np.searchsorted(cum, cum[k] - hood))
    hi = min(len(P) - 1, int(np.searchsorted(cum, cum[k] + hood)))
    v = P[hi] - P[lo]
    n = float(np.hypot(*v))
    return v / n if n > 1e-9 else np.zeros(2)


def badge_passes(P, cum, A, gate, slack=PASS_SLACK, rise=PASS_RISE):
    """(badge index, shape index) for every pass the shape makes at each badge.

    A badge belongs to the point of the shape nearest it, and for almost every
    route that is enough. A route running the same drawn corridor twice
    is nearest it twice, at two places far apart along its own length, and
    pinning only the nearer leaves the other pass unanchored, free to be walked
    onto a neighbouring route drawn in the same ink.

    Three conditions, and the last two keep this from firing everywhere. A pass
    counts only if the shape comes back within `slack` of the distance the
    nearest one stands at, which is under a line width. It has to have *left* in
    between, going `rise` px from the badge and returning. Otherwise a route
    running alongside a chip for a few hundred px is pinned to it over and over,
    each anchor demanding its own point be the one on the badge. And it has to be
    running back the other way, which is what doubling along one drawn line
    means; two legs on *parallel* streets running the same way are a street apart
    at the badge and stay one leg's, which is `crossed_badges` and `anchor_slide`'s
    case rather than this one.

    The nearest pass is kept whatever its course; the test is on the others,
    against it."""
    out = []
    for i, a in enumerate(A):
        d = np.hypot(P[:, 0] - a[0], P[:, 1] - a[1])
        best = float(d.min())
        if best >= gate:
            continue
        # One visit per run of the shape that stays inside `rise` of the badge;
        # the shape has to go further than that for the next run to be a second
        # pass rather than more of the same approach.
        near = d <= best + rise
        edges = np.flatnonzero(np.diff(near.astype(np.int8)))
        starts = np.r_[0 if near[0] else [], edges[near[edges + 1]] + 1].astype(int)
        hits = []
        for s in starts:
            e = s
            while e + 1 < len(near) and near[e + 1]:
                e += 1
            k = s + int(np.argmin(d[s:e + 1]))
            if d[k] <= best + slack:
                hits.append(k)
        if not hits:
            continue
        first = min(hits, key=lambda k: d[k])
        h0 = _pass_heading(P, cum, first)
        out += [(i, k) for k in hits
                if k == first or float(h0 @ _pass_heading(P, cum, k)) <= PASS_BACK]
    return out


def crossed_badges(A, cum, j):
    """Whether two badges on different streets are claiming the same stretch.

    A badge is read as belonging to whichever point of the shape is nearest it,
    which asks the warp to be closer to the truth than the streets are to each
    other. Where it isn't, a route running out and back on parallel streets
    hands both streets' badges to whichever leg the warp favours. The shape
    carries one line through that stretch, so at most one of them can be
    right. Two badges a street apart on the sheet claiming the same few px
    along the shape is that failure, visible without knowing which is wrong."""
    if len(A) < 2:
        return False
    order = np.argsort(cum[j])
    s, pos = cum[j][order], A[order]
    return bool(((np.diff(s) < CROSSED_SPAN) &
                 (np.hypot(*np.diff(pos, axis=0).T) > CROSSED_APART)).any())


def anchor_slide(P, A, gate):
    """The translation of the whole shape that best explains its badges.

    A route that runs out and back on parallel streets asks the warp to be nearer
    the truth than the streets are to each other, and where it isn't, every badge
    on one leg comes out nearest the other and the fit drags each leg across onto
    the other's street.

    The warp's error varies slowly over a few miles of map, so a shape's legs are
    all out by much the same vector. Slide the shape by it and each badge is
    nearest its own leg again. The slide is searched on a coarse grid, then
    refined, and charged for its length, so the smallest slide that sorts the
    badges out is taken. It only decides which point of the shape each badge
    speaks for; the displacement fitted afterwards is still measured from the
    unslid shape, so the correction carries the whole error, slide included.

    Two ways of refusing: a slide wanting to run past the search bound is one the
    badges don't agree on a direction for, and a slide leaving most of the
    residual behind has only nudged them. Only a slide taking the shape from
    missing its badges to running through them is worth re-reading against.

    The bound is the anchor gate itself, because past it there is nothing to
    slide onto: a badge further from the shape than the gate does not count for
    it at any offset, so a longer reach only chases badges the fit will ignore.
    A shorter bound is worse than useless where the warp's own error exceeds it,
    which is exactly where the slide exists. Reaching that far is only safe with
    the gain read tight (0.5): looser is not a test at all once the base residual
    is hundreds of px, since a slide could leave a badge well off its line and
    still "clear" it.

    A handful of routes score worse on path_check for this and are not worse to
    look at: a shape now sitting on its drawn line is charged for retracing a
    stub the sheet actually draws, and terminus scars get traded for smaller ones
    path_check prices higher. Read drift alongside it."""
    kd = cKDTree(P)
    # A badge no offset in the search can bring within the gate scores the gate
    # in `base` and in every candidate alike. It cannot say which slide is
    # better, and the constant it adds to both sides is enough on its own to
    # fail the gain test. One such badge, and no slide is believed however
    # squarely it puts every other badge on its line. So only the badges a slide
    # could reach are scored, and the bound is twice the gate: the gate itself,
    # plus the furthest the search may carry the shape.
    A = np.asarray(A, dtype=float)
    A = A[kd.query(A)[0] < 2 * gate]
    if len(A) < 2:
        return np.zeros(2)
    base = np.minimum(kd.query(A)[0], gate).sum()
    t, resid = np.zeros(2), base
    span = gate
    for pitch in ANCHOR_PITCH:
        g = np.arange(-span, span + pitch / 2, pitch)
        T = t + np.stack(np.meshgrid(g, g, indexing="ij"), -1).reshape(-1, 2)
        # Everything past the gate scores the gate whatever its distance, so
        # the search never has to find it: bounding the query returns inf for
        # exactly those and lets the tree stop looking, which is most of the
        # coarse grid's thousand offsets.
        d = kd.query((A[:, None, :] - T[None, :, :]).reshape(-1, 2),
                     distance_upper_bound=gate, workers=-1)[0]
        r = np.minimum(d.reshape(len(A), len(T)), gate).sum(0)
        k = int((r + ANCHOR_DRAG * np.hypot(*T.T) * len(A)).argmin())
        t, resid = T[k], r[k]
        span = pitch
    if np.hypot(*t) >= gate or resid > ANCHOR_GAIN * base:
        return np.zeros(2)
    return t


# The Downtown call-out, as the PDF draws it: a cream panel laid over downtown
# at an angle, carrying a ghosted schematic in place of the network it covers.
# Not one route that crosses downtown is drawn inside it, so it is a hole in
# every mask. The panel is the reason EXCLUDE can't say so, being the one
# region of the sheet that isn't square with the page.
CALLOUT = [(1731, 1774), (1609, 1993), (1731, 2061), (1853, 1841)]


def inside_callout(P):
    """Which points fall inside the Downtown call-out panel."""
    Q = np.asarray(CALLOUT, dtype=float)
    E = np.roll(Q, -1, axis=0) - Q
    D = P[:, None, :] - Q[None, :, :]
    side = E[None, :, 0] * D[:, :, 1] - E[None, :, 1] * D[:, :, 0]
    return (side >= 0).all(1) | (side <= 0).all(1)   # same side of every edge


def maskable(P, region="main"):
    """Which points lie where a mask could have artwork to offer: on the sheet,
    outside the regions the masks deliberately skip. Points under the title
    banner or a call-out box have nothing to snap to no matter how well the
    route is drawn, so they must not count against it.

    "inset-ink" is the whole call-out frame. The panel's legend box is printed
    over streets whose lines run on round it, and its own swatches are left out
    of the panel's strokes, so a run snapped on the strokes can take a
    correction from them under the box. A mask would find the swatches."""
    x, y = P[:, 0], P[:, 1]
    if region == "inset-ink":
        x0, y0, x1, y1 = INSET_RECT
        return (x >= x0) & (x < x1) & (y >= y0) & (y < y1)
    if region == "inset":
        x0, y0, x1, y1 = INSET_RECT
        lx0, ly0, lx1, ly1 = INSET_LEGEND
        return ((x >= x0) & (x < x1) & (y >= y0) & (y < y1) &
                ~((x >= lx0) & (x < lx1) & (y >= ly0) & (y < ly1)))
    h, w = map_image()[1].shape
    ok = (x >= 0) & (x < w) & (y >= 0) & (y < h)
    for ex0, ey0, ex1, ey1 in EXCLUDE:
        ok &= ~((x >= ex0) & (x < ex1) & (y >= ey0) & (y < ey1))
    return ok & ~inside_callout(P)


SOLID_R = 2.5      # px; radius a mask pixel must be crowded within
SOLID_MIN = 8      # neighbours inside it before the pixel counts as artwork
_SOLID = {}


def solid_pixels(tree):
    """Which of a mask's pixels sit in real artwork rather than in speckle.

    The muted agency colors sit close to the gray the sheet antialiases its
    text and line casings with, so every mask carries a rim of stray pixels
    around the labels: half of Torrance's is blobs under ten pixels, and the
    median blob across every agency is a single pixel.

    The coarse passes are unbothered, because they move the line by a
    displacement smoothed over tens of points and a stray pixel is outvoted. The final pass
    is not: it sets each point *onto* the mask pixel nearest it, and where
    that pixel is a speck, neighbouring points get pinned to different specks
    and the line arrives jagged. So that last pass only lands on a pixel with
    company. A drawn line is at least a few pixels wide, so its pixels are
    crowded; a speck's are not.

    Only masks read out of the raster speckle; a tree of PDF strokes is the
    drawn line itself, sampled along its length rather than across its width,
    and would fail this test everywhere. See snap_coherent's `speckled`."""
    key = id(tree)
    if key not in _SOLID:
        # DirectionalTree.query wants the points in line order; crowding is a
        # question about the mask alone, so ask its undirected tree.
        base = getattr(tree, "plain", tree)
        n = min(SOLID_MIN, len(base.data))
        _SOLID[key] = base.query(base.data, k=n)[0][:, -1] <= SOLID_R
    return _SOLID[key]


def snap_coherent(pts, tree, caps=None, win=61, anchors=None,
                  anchor_gate=ANCHOR_GATE, min_frac=0.5, tail=(10.0, 11), region="main",
                  speckled=True, sole=False, aim=None):
    """Snap a warped polyline onto a drawn-line mask. The displacement field is
    smoothed along the line so whole stretches move to the same drawn street
    instead of individual points grabbing different parallels. Returns None if
    the line isn't substantially drawn on the map.

    anchors: points known to lie on this route's drawn line (its map badges).
    The global warp's local error can exceed the spacing of parallel drawn
    streets, so first shift the polyline by a displacement field interpolated
    between anchors, with `trace_anchors` filling in the stretches between them
    by walking the drawn line, then snap with tighter caps so the corrected line
    can't wander back onto a neighboring route.

    The anchor fit is re-run while it keeps learning something the last pass
    didn't have: a badge it couldn't reach, *or* a corridor it couldn't walk.
    A badge only counts for a shape it passes within `anchor_gate` of, and where
    the warp is poor the badges that would fix it start out beyond that; one fit
    on the badges it can see brings the rest within reach. This is self-limiting
    in a way that widening the gate is not, since a badge on another branch stays
    far from the corrected line and never joins in. The walks need it for the
    same reason and are the half a badge count cannot see: `trace_anchors`
    believes a walk only when its length matches what the shape says, and on the
    first pass the shape saying so is the warp.

    tail: (cap, window) for one last pass with a short smoothing window. The wide
    window that keeps whole stretches together also averages the correction
    across junctions, leaving the line sagging a px or two off the artwork where
    parallel routes crowd it. The cap is kept below the spacing of neighbouring
    drawn streets, so this can only refine within the corridor the wide passes
    chose.

    Raising that cap is a trap, and drift_check will recommend it: every wider
    value cuts total distance from the drawn lines, because most stretches really
    are a few px short of their ink. It also breaks routes outright. The cap
    bounds which points may *contribute* a displacement, not how far the pass may
    carry one. The field is interpolated across non-contributing points and then
    smoothed, so more contributors let a stretch with no ink of its own be
    dragged by its neighbours, out across blank page. Judge a change like this on
    routes, not on the total.

    speckled: whether the tree came out of the raster, and so needs the final
    landing guarded against stray pixels. A tree of PDF strokes does not.

    sole: the mask holds this one route's drawn line and nothing else, so
    whatever it finds is this route's, and the regions the mask skips stop being
    a reason to leave a point where it is. Ordinarily they are: a point the
    sheet drew nothing under has no correction of its own, and interpolating one
    carries the line off into blank page. But that failure is a point dragged
    onto a *neighbour's* line, and a one-line mask has no neighbour. The Downtown
    call-out needs this, its legend box otherwise vetoing every point under it.
    `min_frac` still counts only what the mask could cover, so a route the panel
    doesn't draw keeps its warp."""
    P = np.array(densify(pts, 4.0), dtype=float)
    n = len(P)
    if n < 8 or tree is None:
        return None
    default_caps = caps is None
    if default_caps:
        caps = (40.0, 26.0, 14.0)
    if anchors:
        A = np.asarray(anchors, dtype=float)
        used = walked = believed = 0
        for _ in range(ANCHOR_PASSES):
            cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(P, axis=0).T))])
            # (badge, shape point): one per badge in reach, and one per *pass*
            # where the shape runs its drawn corridor twice; see badge_passes
            hit = badge_passes(P, cum, A, anchor_gate)
            ai = np.array([h[0] for h in hit], dtype=int)
            j = np.array([h[1] for h in hit], dtype=int)
            if len(ai) and crossed_badges(A[ai], cum, j):
                # the warp is out by more than the streets are apart; read the
                # badges again against a shape slid onto them
                S = A - anchor_slide(P, A, anchor_gate)
                hit = badge_passes(P, cum, S, anchor_gate)
                ai = np.array([h[0] for h in hit], dtype=int)
                j = np.array([h[1] for h in hit], dtype=int)
            if not len(ai):
                break
            order = np.argsort(cum[j], kind="stable")
            s = cum[j][order]
            D = (A[ai] - P[j])[order]
            s, D, w, b = trace_anchors(s, D, A[ai][order], P, cum, tree)
            # nothing the last fit didn't already have: no badge it couldn't
            # reach, and no corridor it couldn't walk, nor one it could only
            # walk by *aligning*, which is the fallback for a corridor whose
            # length the shape cannot yet vouch for, and which the next pass
            # may well be able to believe outright. Counting the two together
            # made converting one into the other look like standing still: a
            # corner can go in as one aligned node on the first pass and be
            # believed outright on the second, laying several, with the walk
            # *count* unchanged. The loop then stopped and threw away the better
            # fit it had just computed.
            if len(ai) <= used and w <= walked and b <= believed:
                break
            used, walked = max(used, len(ai)), max(walked, w)
            believed = max(believed, b)
            P = P + np.c_[np.interp(cum, s, D[:, 0]), np.interp(cum, s, D[:, 1])]
        if used and default_caps:
            caps = (26.0, 14.0)            # anchors pin the street; stay tight
    idx = np.arange(n)
    qt = tree if aim is None else aim
    passes = [(cap, win) for cap in caps] + ([tail] if tail else [])
    for ci, (cap, pwin) in enumerate(passes):
        pwin = min(pwin, max(3, (n // 2) * 2 - 1))
        is_tail = bool(tail) and ci == len(passes) - 1
        d, j = qt.query(P)
        # A point where no mask could hold artwork is not a point that failed to
        # find any: it is one the sheet never drew. Interpolating a correction
        # into it carries the last one the line had off into blank page, and
        # the stretch piles up against whatever is nearest the far side. Those
        # points keep the warp, and the smoothing below ramps the correction
        # down to them.
        cov = maskable(P, region)
        ok = (d < cap) & (cov | sole)
        if ci == 0:
            # "mostly undrawn" is judged only over the stretch a mask could
            # cover. A route running a large part of its length under the title
            # banner, or any other excluded region, is otherwise failed out of
            # snapping altogether and left on a warp that may be far off its
            # drawn line.
            if ok.sum() < max(1, cov.sum()) * min_frac:
                return None                # keep the warp
        if ok.sum() < 4:
            if is_tail:
                break                      # nothing close enough to refine; keep it
            return None
        disp = np.full((n, 2), np.nan)
        disp[ok] = qt.data[j[ok]] - P[ok]
        k = np.ones(pwin) / pwin
        for c in (0, 1):
            col = np.interp(idx, idx[~np.isnan(disp[:, c])], disp[:, c][~np.isnan(disp[:, c])])
            if not sole:
                col[~cov] = 0.0
            disp[:, c] = np.convolve(np.pad(col, pwin // 2, mode="edge"), k, "valid")
        P = P + disp
    d, j = qt.query(P)                     # final tight snap + light smoothing
    ok = (d < 8) & (maskable(P, region) | sole)
    if speckled:
        ok &= solid_pixels(qt)[j]          # onto artwork, never onto a speck
    P[ok] = qt.data[j[ok]]
    k = np.ones(7) / 7
    for c in (0, 1):
        P[:, c] = np.convolve(np.pad(P[:, c], 3, mode="edge"), k, "valid")
    return [tuple(p) for p in P]


def span_points(P, span):
    """`span` px of line, as an odd number of points of the polyline `P`.

    A window over a fitted shape is a length of line, but the arrays are
    indexed by point, and how much line a point stands for is the feed's
    business rather than ours: densify() puts a ceiling on the step and nothing
    under it, so a feed drawing its shapes finely keeps its own spacing: under
    a px for some feeds, three for others. A window counted in points is
    therefore a different window on every feed."""
    if len(P) < 3:
        return 3
    step = float(np.hypot(*np.diff(P, axis=0).T).mean())
    w = int(round(span / max(step, 1e-6))) | 1
    return max(3, min(w, (len(P) // 2) * 2 - 1))


JITTER_SPAN = 28.0    # px of line a fitted shape is averaged over. Long enough
                      # to outrun the tracing wander, short enough to leave the
                      # corner between two straight runs where the sheet put it.


JITTER_KEEP = 6.0     # px of drawing the smoothing may give up before it is
                      # charged for it. Above the wander's own amplitude, so
                      # removing the wander is never what gets vetoed, and well
                      # under the legs of a drawn detour, so a corner is.


SEAT_SPAN = 14.0      # px of line the re-seating correction is averaged over.
                      # Half the averaging span: short enough to give a corner
                      # back most of the way, long enough that the ink's own
                      # sampling averages out of the correction.
SEAT_CAP = 8.0        # px the drawing may stand from the smoothed line and
                      # still be what it is seated on. Below the spacing of
                      # neighbouring drawn streets, so this refines within the
                      # corridor the fit chose rather than choosing one.
SEAT_PASSES = 2       # the correction is smoothed like the line it corrects,
                      # which hands back about half of what the average took;
                      # asking again off the moved line recovers most of the
                      # rest. It is self-limiting, since a line on its ink has
                      # nothing left to give back, so this is a count not a cap.


# ---- onto the strokes themselves, for the municipal symbol feeds ----
#
# The snap moves a whole stretch by a smoothed displacement, so it rounds every
# corner by the smoothing window and leaves thin lines a few px off. The
# municipal operators are drawn thin and square, so for them the snapped shape
# is taken the last step onto the strokes: each point goes to the nearest stroke
# of its own ink within reach, or of another bus line's ink a little closer in
# (an operator riding a street the sheet draws in another agency's colour), and
# wherever consecutive points land apart the gap is walked along the strokes, so
# a corner comes back as the drawn corner rather than a chord across it.
MATCH_OWN = 20.0     # px a point may move onto its own agency's ink
MATCH_OTHER = 8.0    # px it may move onto another bus line's ink
MATCH_OTHER_RUN = 40.0  # px a stretch must run along another line's ink
                        # before it is taken to ride it
MATCH_JUMP = 3.0     # px between neighbours that counts as a gap to walk
MATCH_DETOUR = 3.0   # a walk longer than this many times the gap is refused,
                     # since the two points are then on different lines
MATCH_CHORD = 0.75   # px a gap's chord may stray from its own stroke and still
                     # be kept rather than walked. The walk's graph joins
                     # every line within a few px, so walking a straight gap
                     # where another line runs alongside hops between the two.
STROKE_BRIDGE = 12.0  # px a stroke end is joined across to the next stroke
MATCH_GRAPH_R = 80.0  # px of strokes round the shape a walk may use, enough
                      # for a drawn course a block or two off the shape


ALIGN_SPAN = 1200.0    # px across a feed's shapes beyond which one transform
                       # cannot stand for the warp's error
ALIGN_GAIN = 0.8       # kept only if it cuts the median distance to the ink
                       # to this fraction or less
# Feeds the alignment moves onto the wrong line. Their ink is shared with
# neighbours drawn a street or two away, so the nearest strokes after a shift
# belong to another operator.
ALIGN_SKIP = {"westcovina", "huntingtonpark"}


# Street positions, warp and drawn, where the sheet redraws a grid at its own
# scale. Each crossing is a pin the warp is moved onto before snapping.
# "points" lists pins directly, as (warp, drawn) pairs; a drawn None holds the
# feed's move without pins.
GRID_PINS = {
    "pasadena": {
        "x": [   # warp x, drawn x, warp y range
            (2112.6, 2111.0, (1370, 1450)),    # Fair Oaks
            (2112.8, 2117.5, (1455, 1530)),    # Fair Oaks, south of Del Mar
            (2118.6, 2131.5, (1415, 1530)),    # Raymond
            (2129.7, 2156.0, (1370, 1450)),    # Marengo
            (2124.5, 2154.0, (1480, 1530)),    # Arroyo Pkwy
            (2147.3, 2180.5, (1390, 1490)),    # Los Robles
            (2182.1, 2199.5, (1370, 1490)),    # Lake
            (2199.4, 2223.5, (1390, 1465)),    # Wilson
        ],
        "y": [   # warp y, drawn y
            (1378.4, 1381.0),    # Orange Grove
            (1395.3, 1393.0),    # Villa
            (1418.5, 1423.0),    # Walnut
            (1437.2, 1433.5),    # Colorado
            (1444.0, 1442.0),    # Green
            (1461.8, 1474.5),    # Del Mar
            (1486.5, 1508.5),    # California
            (1525.9, 1546.0),    # Glenarm
        ],
    },
    "glendale": {
        "margin": 60.0,
        "points": [
            ((1699.6, 1354.0), (1667.0, 1427.0)),    # Central / Stocker
            ((1696.7, 1371.3), (1667.0, 1434.0)),    # Central / Glenoaks
            ((1696.8, 1433.5), (1667.0, 1479.0)),    # Central / Broadway
            ((1697.0, 1454.0), (1667.0, 1491.0)),    # Central / Colorado
            ((1697.3, 1499.2), (1667.0, 1520.0)),    # Central / Chevy Chase
            ((1697.6, 1528.1), (1667.0, 1563.0)),    # Central / Laurel
            ((1689.0, 1543.9), (1660.0, 1576.0)),    # Transportation Center
            ((1706.0, 1351.6), (1685.0, 1427.0)),    # Brand / Stocker
            ((1706.4, 1375.6), (1685.0, 1435.0)),    # Brand / Glenoaks
            ((1707.5, 1437.0), (1685.0, 1479.0)),    # Brand / Broadway
            ((1708.2, 1444.8), (1685.0, 1487.0)),    # Brand / Harvard
            ((1707.0, 1457.7), (1685.0, 1491.0)),    # Brand / Colorado
            ((1708.0, 1500.0), (1685.0, 1520.0)),    # Brand / Chevy Chase
            ((1709.7, 1549.3), (1685.0, 1584.0)),    # Brand / San Fernando
            ((1667.8, 1354.3), (1632.0, 1427.0)),    # Pacific / Stocker
            ((1670.4, 1371.4), (1632.0, 1434.0)),    # Pacific / Glenoaks
            ((1671.9, 1454.9), (1632.0, 1491.0)),    # Pacific / Colorado
            ((1670.8, 1474.0), (1631.0, 1500.0)),    # Pacific / Riverdale
            ((1669.6, 1483.0), (1629.0, 1503.0)),    # Pacific / San Fernando
            ((1650.2, 1344.2), (1624.0, 1423.0)),    # Hoover High
            ((1659.7, 1372.4), (1620.0, 1434.0)),    # Glenoaks / Kenilworth
            ((1739.0, 1435.0), (1700.0, 1479.0)),    # Glendale / Broadway
            ((1730.1, 1455.6), (1700.0, 1491.0)),    # Glendale / Colorado
            ((1718.9, 1500.6), (1700.0, 1520.0)),    # Glendale / Chevy Chase
            ((1717.0, 1525.3), (1700.0, 1550.0)),    # Glendale / Los Feliz
            ((1713.0, 1551.5), (1699.0, 1607.0)),    # Glendale / San Fernando
            ((1756.8, 1388.9), (1706.0, 1445.0)),    # Glendale / Monterey
            ((1767.2, 1373.9), (1714.0, 1431.0)),    # Glendale / Glenoaks
            ((1778.3, 1364.0), (1720.0, 1415.0)),    # Glendale / Verdugo
            ((1727.4, 1377.9), (1695.0, 1436.0)),    # Glenoaks / Jackson
            ((1766.8, 1440.0), (1720.0, 1479.0)),    # Chevy Chase / Broadway
            ((1767.8, 1455.6), (1720.0, 1491.0)),    # Chevy Chase / Colorado
            ((1785.8, 1438.1), (1740.0, 1479.0)),    # Verdugo / Broadway
            ((1788.6, 1451.0), (1740.0, 1491.0)),    # Verdugo / Colorado
            ((1805.5, 1437.3), (1755.0, 1479.0)),    # Carr / Broadway
            ((1807.3, 1453.2), (1755.0, 1491.0)),    # Carr / Colorado
            ((1679.6, 1500.7), (1643.0, 1528.0)),    # San Fernando / Chevy Chase
            ((1690.6, 1523.9), (1658.0, 1556.0)),    # San Fernando / Los Feliz
            ((1658.6, 1474.0), (1627.0, 1501.0)),    # San Fernando / Riverdale
            ((1653.6, 1461.8), (1625.0, 1496.0)),    # San Fernando / Elk
            ((1650.3, 1456.1), (1622.0, 1490.0)),    # San Fernando / Colorado
            ((1643.5, 1437.0), (1601.0, 1456.0)),    # San Fernando / Broadway
            ((1620.5, 1386.2), (1595.0, 1446.0)),    # San Fernando / Highland
            ((1612.3, 1374.8), (1591.0, 1439.0)),    # San Fernando / Pelanconi
            ((1597.4, 1366.4), (1586.0, 1436.0)),    # Grandview / Air Way
            ((1589.3, 1376.3), (1567.0, 1446.0)),    # Grandview / Flower
            ((1585.0, 1373.7), (1562.7, 1444.5)),    # Flower / Circle Seven
            ((1572.7, 1362.5), (1554.8, 1431.2)),    # Flower / Davis
            ((1564.9, 1356.5), (1550.2, 1423.3)),    # Flower / Sonora
            ((1549.3, 1341.2), (1539.9, 1405.8)),    # Flower / Western
            ((1535.1, 1328.2), (1530.8, 1390.5)),    # Flower / Allen
            ((1519.6, 1314.3), (1520.3, 1374.3)),    # Flower / Alameda
            ((1496.2, 1295.0), (1496.0, 1360.0)),    # Flower / Verdugo
            ((1484.9, 1283.2), (1492.0, 1357.0)),    # Downtown Burbank
            ((1556.2, 1367.4), (1530.0, 1427.0)),    # Sonora / Lake
            ((1541.0, 1355.2), (1515.9, 1412.6)),    # Western / Lake
            ((1533.3, 1366.8), (1501.0, 1424.0)),    # Victory / Western
            ((1561.8, 1326.3), (1559.0, 1388.0)),    # San Fernando / Western
            ((1554.5, 1320.8), (1559.9, 1382.8)),    # San Fernando / Thompson
            ((1548.7, 1314.3), (1557.5, 1378.4)),    # San Fernando / Allen
            ((1534.2, 1300.9), (1555.0, 1368.0)),    # San Fernando / Alameda
            ((1541.0, 1290.8), (1571.0, 1359.5)),    # Alameda / Glenoaks
            ((1557.8, 1304.0), (1580.0, 1371.3)),    # Glenoaks / Allen
            ((1563.6, 1309.3), (1582.8, 1376.1)),    # Glenoaks / Thompson
            ((1572.8, 1317.7), (1587.3, 1383.7)),    # Glenoaks / Western
            ((1580.1, 1324.4), (1590.9, 1389.8)),    # Glenoaks / Justin
            ((1588.2, 1331.6), (1594.8, 1396.5)),    # Glenoaks / Sonora
            ((1603.3, 1345.4), (1602.2, 1409.1)),    # Glenoaks / Grandview
            ((1617.3, 1358.1), (1609.0, 1420.7)),    # Glenoaks / Graynold
            ((1631.1, 1367.5), (1615.0, 1431.0)),    # Glenoaks / Highland
            ((1775.2, 1060.8), (1729.0, 1088.0)),    # Foothill / Raymond
            ((1814.0, 1087.2), (1771.1, 1112.4)),    # Foothill / Ocean View
            ((1906.5, 1141.4), (1867.2, 1168.2)),    # Foothill / Cornishon
            ((1936.7, 1159.1), (1898.5, 1186.4)),    # Foothill / Commonwealth
            ((1962.2, 1173.6), (1924.9, 1201.7)),    # Foothill / Gould
            ((1982.6, 1185.4), (1946.0, 1214.0)),    # Foothill / Crown
            ((2006.3, 1195.2), (1975.0, 1229.0)),    # Oak Grove / Foothill
            ((2015.6, 1179.7), (1977.0, 1213.0)),    # JPL
            ((2003.7, 1202.2), (1966.0, 1241.0)),    # La Canada High School
            ((1766.0, 1116.2), None),    # Honolulu / La Crescenta
            ((1820.3, 1147.3), None),    # Verdugo / Honolulu
            ((1824.2, 1136.7), None),    # Montrose / Waltonia
            ((1810.6, 1123.2), None),    # Ocean View / Montrose
            ((1816.0, 1158.3), None),    # Verdugo / Sunview
            ((1820.1, 1256.0), None),    # Verdugo / Fern
            ((1816.6, 1311.7), None),    # Verdugo / Kirkby
        ],
    },
}
GRID_MARGIN = 50.0


def grid_move(feed, base=None):
    """The move GRID_PINS gives a feed, as a function of points, or None. Away
    from the pins it eases to `base`, the feed's move without them."""
    spec = GRID_PINS.get(feed)
    if not spec:
        return None
    from scipy.interpolate import LinearNDInterpolator
    src, dst = [], []
    for wx, dx, (y0, y1) in spec.get("x", ()):
        for wy, dy in spec["y"]:
            if y0 <= wy <= y1:
                src.append((wx, wy))
                dst.append((dx, dy))
    far = (lambda P: np.asarray(base(P), float) - P) if base else np.zeros_like
    for w, d in spec.get("points", ()):
        src.append(w)
        dst.append(d if d is not None else tuple(w + far(np.array([w], float))[0]))
    src, dst = np.array(src, float), np.array(dst, float)
    margin = spec.get("margin", GRID_MARGIN)
    lo, hi = src.min(0) - margin, src.max(0) + margin
    ring = np.array([(x, y) for x in np.linspace(lo[0], hi[0], 9) for y in (lo[1], hi[1])]
                    + [(x, y) for y in np.linspace(lo[1], hi[1], 9)[1:-1] for x in (lo[0], hi[0])])
    f = LinearNDInterpolator(np.vstack([src, ring]), np.vstack([dst - src, far(ring)]))

    def move(P):
        P = np.asarray(P, float)
        d = f(P)
        out = np.isnan(d[:, 0])
        if out.any():
            d[out] = far(P[out])
        return P + d
    return move


def align_to_ink(W, ink, iters=30, r0=60.0, r1=12.0):
    """The similarity transform taking a feed's warped points `W` onto its ink,
    as a function of points, or None. The warp's error is smooth over a few
    miles, so over a small operator's patch it is mostly one shift, turn and
    scale, and taking that off first brings thin lines within the snap's reach.
    Fitted as trimmed ICP with a shrinking radius; turn and scale are clamped
    so a sparse drawing cannot spin the network onto a neighbour."""
    W = np.asarray(W, float)
    if not len(W) or not len(ink) or np.hypot(*(W.max(0) - W.min(0))) > ALIGN_SPAN:
        return None
    t = cKDTree(ink)
    c = W.mean(0)
    A, b = np.eye(2), np.zeros(2)
    for k in range(iters):
        r = r0 + (r1 - r0) * k / (iters - 1)
        d, j = t.query((W - c) @ A.T + c + b)
        m = d < r
        if m.sum() < 20:
            return None
        P, Q = W[m] - c, ink[j[m]] - c
        pm, qm = P.mean(0), Q.mean(0)
        U, S, Vt = np.linalg.svd((P - pm).T @ (Q - qm))
        R = (U @ Vt).T
        if np.linalg.det(R) < 0:
            Vt[-1] *= -1
            R = (U @ Vt).T
        ang = np.clip(math.atan2(R[1, 0], R[0, 0]), -0.09, 0.09)
        sc = np.clip(S.sum() / ((P - pm) ** 2).sum(), 0.9, 1.1)
        A = sc * np.array([[math.cos(ang), -math.sin(ang)], [math.sin(ang), math.cos(ang)]])
        b = qm - A @ pm
    before = np.median(t.query(W)[0])
    after = np.median(t.query((W - c) @ A.T + c + b)[0])
    if after > ALIGN_GAIN * before:
        return None
    return lambda X: (np.asarray(X, float) - c) @ A.T + c + b


STOP_HOP_STRETCH = 2.5   # a walk along the strokes up to this many times the
                         # straight hop between two stops stands for it


def stops_on_strokes(pts, ink):
    """A shape drawn through its stops, each hop walked along the agency's
    strokes where both stops sit near them and the walk is not much longer
    than the hop. A feed without shapes otherwise gets straight chords that
    cut every block, too far from the drawing for the snap to recover."""
    P = np.asarray(pts, float)
    if len(P) < 2 or not len(ink):
        return pts
    near = cKDTree(ink).query_ball_point(P, 80.0)
    keep = np.unique(np.concatenate([np.asarray(v, int) for v in near if v] or [np.zeros(0, int)]))
    if not len(keep):
        return pts
    nodes, ntree, G = stroke_graph(ink[keep])
    d, nid = ntree.query(P)
    out = [P[0]]
    for a in range(len(P) - 1):
        hop = math.dist(P[a], P[a + 1])
        if d[a] <= MATCH_OWN and d[a + 1] <= MATCH_OWN and hop > 1:
            D, pred = dijkstra(G, indices=[nid[a]], limit=STOP_HOP_STRETCH * hop + 20,
                               return_predecessors=True)
            if np.isfinite(D[0][nid[a + 1]]):
                path = [nid[a + 1]]
                while path[-1] != nid[a]:
                    path.append(pred[0][path[-1]])
                out += list(nodes[path[::-1]])
        out.append(P[a + 1])
    return [tuple(q) for q in out]


HMM_GAIN = 0.03      # share of length a match must bring onto the ink to be kept
HMM_STRETCH = 1.3    # ... without lengthening the shape by more than this


def on_ink_share(P, tree, tol=3.0):
    Q = np.array(densify([tuple(q) for q in P], 2.0))
    return float(np.mean(tree.query(Q)[0] <= tol))


def hmm_strokes(prior, ink, R=35.0, sigma=10.0, beta=3.0, every=2, K=24, null=8.0):
    """`prior` matched onto the stroke graph as a hidden Markov model: each
    sample picks a stroke point within `R`, scored by distance, and moving
    between samples costs the difference between the walk along the strokes
    and the step the shape takes. A null state lets a stretch with nothing
    drawn under it keep the prior. Consecutive matched samples are joined by
    their walk, so the result follows the drawing rather than chords."""
    prior = np.asarray(prior, float)
    n = len(prior)
    idx = list(range(0, n, every))
    if idx[-1] != n - 1:
        idx.append(n - 1)
    S = prior[idx]
    near = cKDTree(ink).query_ball_point(S, R + 40)
    keep = np.unique(np.concatenate([np.asarray(v, int) for v in near if v] or [np.zeros(0, int)]))
    if not len(keep):
        return prior
    # A 1 px grid: on the default 2 px one a walk along a diagonal stroke
    # steps up to 1 px either side of it.
    nodes, ntree, G = stroke_graph(ink[keep], cell=1.0)
    cands = []
    for s in S:
        ii = ntree.query_ball_point(s, R)
        if len(ii) > K:
            dd = np.hypot(*(nodes[ii] - s).T)
            bins = {}
            for j, dj in zip(ii, dd):
                key = tuple(np.round(nodes[j] / 5).astype(int))
                if key not in bins or dj < bins[key][1]:
                    bins[key] = (j, dj)
            ii = [j for j, _ in sorted(bins.values(), key=lambda t: t[1])[:K]]
        cands.append(np.asarray(ii, int))
    T = len(S)
    cost, back = [None] * T, [None] * T
    em = lambda k: np.hypot(*(nodes[cands[k]] - S[k]).T) ** 2 / (2 * sigma ** 2)
    cost[0] = np.concatenate([em(0), [null]])
    for k in range(1, T):
        a, bb = cands[k - 1], cands[k]
        step = np.hypot(*(S[k] - S[k - 1]))
        na, nb = len(a), len(bb)
        tr = np.full((na + 1, nb + 1), np.inf)
        if na and nb:
            D = dijkstra(G, indices=a, limit=3 * step + 15)[:, bb]
            tr[:na, :nb] = np.abs(D - step) / beta
        tr[na, :nb] = 2.0
        tr[:na, nb] = 2.0
        tr[na, nb] = 0.0
        tot = cost[k - 1][:, None] + tr
        back[k] = np.argmin(tot, axis=0)
        cost[k] = tot[back[k], np.arange(nb + 1)] + np.concatenate([em(k), [null]])
    st = [int(np.argmin(cost[-1]))]
    for k in range(T - 1, 0, -1):
        st.append(int(back[k][st[-1]]))
    st = st[::-1]
    ch = [cands[k][s] if s < len(cands[k]) else -1 for k, s in enumerate(st)]
    out = prior.copy()
    k = 0
    while k < T:
        if ch[k] < 0:
            k += 1
            continue
        e = k
        poly = [nodes[ch[k]][None]]
        while e + 1 < T and ch[e + 1] >= 0:
            a, c = ch[e], ch[e + 1]
            if a != c:
                D, pr = dijkstra(G, indices=[a], limit=4 * np.hypot(*(S[e + 1] - S[e])) + 20,
                                 return_predecessors=True)
                if not np.isfinite(D[0][c]):
                    break
                path = [c]
                while path[-1] != a:
                    path.append(pr[0][path[-1]])
                poly.append(nodes[path[::-1]][1:])
            e += 1
        i0, i1 = idx[k], idx[e]
        pl = np.vstack(poly)
        if i1 > i0 and len(pl) > 1:
            cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(pl, axis=0).T))])
            pa = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(prior[i0:i1 + 1], axis=0).T))])
            t = pa / pa[-1] * cum[-1] if pa[-1] > 0 else np.linspace(0, cum[-1], i1 - i0 + 1)
            out[i0:i1 + 1] = np.c_[np.interp(t, cum, pl[:, 0]), np.interp(t, cum, pl[:, 1])]
        else:
            out[i0] = pl[0]
        k = e + 1
    return out


def stroke_graph(P, cell=2.0, r=3.0, bridge=STROKE_BRIDGE):
    """Ink points on a `cell` grid, joined where they touch. A drawn line is
    split into strokes at corners and crossings and the pieces stop a few px
    short of each other, so a stroke end, a node with neighbours on one side
    only, is joined to everything within `bridge` as well."""
    q = np.unique(np.round(np.asarray(P) / cell).astype(np.int64), axis=0) * cell
    tree = cKDTree(q)
    pairs = tree.query_pairs(r, output_type="ndarray")
    nb = [[] for _ in range(len(q))]
    for i, j in pairs:
        nb[i].append(j)
        nb[j].append(i)
    extra = []
    for i, js in enumerate(nb):
        if js:
            v = q[js] - q[i]
            u = v / np.maximum(np.hypot(*v.T), 1e-9)[:, None]
            if np.hypot(*u.mean(0)) <= 0.7:
                continue
        extra += [(min(i, j), max(i, j)) for j in tree.query_ball_point(q[i], bridge) if j != i]
    if extra:
        pairs = np.unique(np.vstack([pairs.reshape(-1, 2), np.array(extra)]), axis=0)
    w = np.hypot(*(q[pairs[:, 0]] - q[pairs[:, 1]]).T)
    G = sparse.coo_matrix((w, (pairs[:, 0], pairs[:, 1])), shape=(len(q), len(q))).tocsr()
    return q, tree, (G + G.T).tocsr()     # dijkstra reads a graph as directed


def follow_stroke_network(prior, base, ink):
    """Walk the drawn network between samples and carry their source distances."""
    prior, base = np.asarray(prior, float), np.asarray(base, float)
    lo, hi = prior.min(0) - 150, prior.max(0) + 150
    ink = ink[np.all((ink >= lo) & (ink <= hi), axis=1)]
    if not len(ink):
        raise ValueError("missing drawn network")
    nodes, tree, graph = stroke_graph(ink, cell=0.1, r=0.8, bridge=2.0)
    _, ids = tree.query(prior)
    on = maskable(prior)
    snapped = prior.copy()
    snapped[on] = nodes[ids[on]]
    # Continue the western exit outside the sheet without a diagonal at its edge.
    west = prior[:, 0] < 0
    snapped[west, 1] = nodes[ids[west], 1]
    out, source = [snapped[0]], [base[0]]
    walks = {}
    for i in range(1, len(prior)):
        path = np.array([snapped[i - 1], snapped[i]])
        if on[i - 1] and on[i] and ids[i - 1] != ids[i]:
            a, b = int(ids[i - 1]), int(ids[i])
            if a not in walks:
                walks[a] = dijkstra(graph, indices=a, return_predecessors=True)
            distances, pred = walks[a]
            if not np.isfinite(distances[b]):
                raise ValueError("disconnected drawn network")
            route = [b]
            while route[-1] != a:
                route.append(int(pred[route[-1]]))
            path = nodes[route[::-1]]
        arc = np.r_[0, np.cumsum(np.hypot(*np.diff(path, axis=0).T))]
        fraction = arc / arc[-1] if arc[-1] else np.linspace(0, 1, len(path))
        out.extend(path[1:])
        source.extend(base[i - 1] + fraction[1:, None] * (base[i] - base[i - 1]))
    return np.asarray(out), np.asarray(source)


SPUR_LEN = 30.0     # px
# Feeds run through drop_spurs, and px the return may stand from the way out.
# Keep it below the feed's smallest drawn loop.
SPUR_FITS = {"pasadena": 9.0, "glendale": 5.0, "montereypark": 5.0}
SPUR_DRIVEN = 0.5   # source share of a spur's length that marks it as driven
SPUR_TINY = 10.0    # px; a spur this short is dropped even if driven

NET_REACH = 18.0    # px a shape point may stand from the stroke it is matched to
NET_SIGMA = 6.0     # px of that distance the match treats as ordinary
NET_BETA = 2.0      # px of walk-against-step mismatch costing one unit
NET_JUMP = 200.0    # cost of crossing between strokes that do not join


def match_stroke_network(prior, base, ink, spur_fit=None):
    """`prior` matched onto a dense drawn network as a hidden Markov model, then
    walked along the strokes with source positions carried as in
    follow_stroke_network. Points with no stroke within NET_REACH are
    dropped, and the walk between their neighbours spans them.

    Nearest-stroke snapping fails where the sheet draws two streets a dozen px
    apart: the shape sews between them. Here each point picks among nearby
    stroke points, and a step costs the difference between the walk along the
    strokes and the step the shape takes, so the match holds one stroke.
    Consecutive matches are joined by the walk along the strokes, however much
    longer than the step, so the path stays on the drawing. Where the route
    runs a street the sheet leaves out, the vehicle covers the way round in the
    step's time. Only a crossing between strokes the sheet leaves unjoined is
    drawn straight."""
    prior, base = np.asarray(prior, float), np.asarray(base, float)
    lo, hi = prior.min(0) - 150, prior.max(0) + 150
    ink = ink[np.all((ink >= lo) & (ink <= hi), axis=1)]
    if not len(ink):
        raise ValueError("missing drawn network")
    nodes, tree, graph = stroke_graph(ink, cell=0.25, r=0.8)
    cands = []
    for p in prior:
        dd, ii = tree.query(p, k=32, distance_upper_bound=NET_REACH)
        pick = []
        for d, i in zip(dd, ii):
            if np.isfinite(d) and all(math.dist(nodes[i], nodes[j]) > 2.0 for j, _ in pick):
                pick.append((int(i), d))
            if len(pick) == 8:
                break
        cands.append(pick)
    keep = [k for k, c in enumerate(cands) if c]
    if not keep:
        raise ValueError("missing drawn network")
    em = lambda c: np.array([d * d for _, d in c]) / (2 * NET_SIGMA ** 2)
    cost, back = em(cands[keep[0]]), []
    for k0, k1 in zip(keep, keep[1:]):
        a, b = cands[k0], cands[k1]
        step = math.dist(prior[k0], prior[k1])
        D = dijkstra(graph, indices=[i for i, _ in a], limit=3 * step + 4 * NET_REACH)
        tr = np.empty((len(a), len(b)))
        for x, (i, _) in enumerate(a):
            for y, (j, _) in enumerate(b):
                straight = math.dist(nodes[i], nodes[j])
                r = D[x, j]
                tr[x, y] = abs(r - straight) / NET_BETA if np.isfinite(r) else NET_JUMP + straight
        tot = cost[:, None] + tr
        back.append(np.argmin(tot, axis=0))
        cost = tot[back[-1], np.arange(len(b))] + em(b)
    s = int(np.argmin(cost))
    pick = [s]
    for bk in back[::-1]:
        s = int(bk[s])
        pick.append(s)
    chosen = {k: cands[k][s][0] for k, s in zip(keep, pick[::-1])}
    out, source = [], []
    prev = None
    for i in keep:
        c = chosen[i]
        if prev is None:
            out.append(nodes[c]); source.append(base[i]); prev = (i, c)
            continue
        pi, pc = prev
        path = np.array([nodes[pc], nodes[c]])
        if pc != c:
            D, pred = dijkstra(graph, indices=pc, return_predecessors=True)
            if np.isfinite(D[c]):
                route = [c]
                while route[-1] != pc:
                    route.append(int(pred[route[-1]]))
                path = nodes[route[::-1]]
        arc = np.r_[0, np.cumsum(np.hypot(*np.diff(path, axis=0).T))]
        fraction = arc / arc[-1] if arc[-1] else np.linspace(0, 1, len(path))
        out.extend(path[1:])
        source.extend(base[pi] + fraction[1:, None] * (base[i] - base[pi]))
        prev = (i, c)
    source = np.asarray(source)
    out = np.asarray(out)
    return (drop_spurs(out, source, spur_fit) if spur_fit else out), source


def drop_spurs(P, source, fit):
    """`P` with short out-and-backs the source doesn't drive held at their root."""
    P = np.array(P, dtype=float)
    cum = np.r_[0, np.cumsum(np.hypot(*np.diff(P, axis=0).T))]
    scum = np.r_[0, np.cumsum(np.hypot(*np.diff(source, axis=0).T))]

    def at(c):
        return np.array([np.interp(c, cum, P[:, 0]), np.interp(c, cum, P[:, 1])])
    i = 0
    while i < len(P) - 2:
        end = int(np.searchsorted(cum, cum[i] + 2 * SPUR_LEN, side="right"))
        r = np.hypot(*(P[i:end] - P[i]).T)
        reach = np.maximum.accumulate(r)
        cand = np.where((r <= fit) & (reach > r + 3.0))[0]
        for j in cand[::-1]:
            run = P[i:i + j + 1]
            tip = int(np.argmax(r[:j + 1]))
            back = cKDTree(densify([tuple(q) for q in run[tip:]], 0.5))
            if (back.query(densify([tuple(q) for q in run[:tip + 1]], 0.5))[0].max() <= fit
                    and not (   # a turnaround retraces the route past it
                        SPUR_LEN <= cum[i] and cum[i + j] <= cum[-1] - SPUR_LEN / 2
                        and np.hypot(*(P[(cum >= cum[i] - SPUR_LEN) & (cum <= cum[i])]
                                       - at(cum[i + j] + SPUR_LEN / 2)).T).min() <= fit)
                    and (r[tip] <= SPUR_TINY
                         or scum[i + j] - scum[i] < SPUR_DRIVEN * (cum[i + j] - cum[i]))):
                P[i + 1:i + j + 1] = P[i]
                i += j
                break
        else:
            i += 1
            continue
    return P


# Feeds matched onto their drawn network by match_stroke_network: a dense
# schematic of parallel streets close enough that nearest-stroke snapping
# sews between them. The value lists other inks the network includes, for a
# line drawn on top of the feed's own stroke where the two share a street.
# Without it the feed's network breaks there and the match hops straight across.
STROKE_MATCH = {"pvpta": ORANGE_INK, "commerce": (),
                "pasadena": STREET_STROKES + ORANGE_INK, "glendale": ORANGE_INK,
                "montereypark": ()}

# Straight joins added to a STROKE_MATCH network, in map px, where the sheet
# stops a street short on both sides of a line drawn across it. Without one the
# two halves connect only the long way round, and a route along the street
# runs that way at several times its speed.
STROKE_JOINS = {
    "pvpta": [((1320.8, 3166.0), (1266.5, 3129.5))],   # PV Dr N across Hawthorne
    "montereypark": [((2266.5, 1953.7), (2269.9, 1965.8))],   # Orange Ave to Saturn
}


def stroke_joins(feed, step=0.5):
    """Points along a feed's STROKE_JOINS, to add to its ink."""
    pts = [np.linspace(a, b, max(2, int(math.dist(a, b) / step) + 1))
           for a, b in STROKE_JOINS.get(feed, ())]
    return np.vstack(pts) if pts else np.zeros((0, 2))


def onto_strokes(prior, own, other):
    """`prior` moved onto the drawn strokes, index for index."""
    prior = np.asarray(prior, float)
    n = len(prior)
    t_own = cKDTree(own)
    d, j = t_own.query(prior)
    on = d <= MATCH_OWN
    snap = prior.copy()
    snap[on] = own[j[on]]
    mine = on.copy()

    def on_own_chord(a, b):
        """Whether the straight line a-b lies along one of the own strokes."""
        q = a + np.linspace(0, 1, 5)[1:-1, None] * (b - a)
        dist, k = t_own.query(q, 2)
        p0, p1 = own[k[:, 0]], own[k[:, 1]]
        v, w = p1 - p0, q - p0
        across = np.abs(v[:, 0] * w[:, 1] - v[:, 1] * w[:, 0]) / np.maximum(np.hypot(*v.T), 1e-9)
        return bool((dist[:, 0] <= INK_STEP / 2 + MATCH_CHORD).all()
                    and (np.hypot(*v.T) <= INK_STEP + 0.5).all()
                    and (across <= MATCH_CHORD).all())

    allp = own
    if len(other):
        d, j = cKDTree(other).query(prior)
        use = ~on & (d <= MATCH_OTHER)
        # A street the operator rides with another agency's line is a run of
        # points along that ink. A single point near it is a crossing street,
        # and snapping it there walks the shape round the block.
        k = 0
        while k < n:
            if use[k]:
                e = k
                while e + 1 < n and use[e + 1]:
                    e += 1
                if math.dist(prior[k], prior[e]) < MATCH_OTHER_RUN:
                    use[k:e + 1] = False
                k = e + 1
            else:
                k += 1
        snap[use] = other[j[use]]
        on |= use
        allp = np.vstack([own, other])
    if not on.any():
        return prior
    near = cKDTree(allp).query_ball_point(snap[on], MATCH_GRAPH_R)
    keep = np.unique(np.concatenate([np.asarray(v, int) for v in near if v]))
    nodes, ntree, G = stroke_graph(allp[keep])
    nid = ntree.query(snap)[1]
    out = prior.copy()
    i = 0
    while i < n:
        if not on[i]:
            i += 1
            continue
        j, poly = i, [snap[i][None]]
        while j + 1 < n and on[j + 1]:
            gap = math.hypot(*(snap[j + 1] - snap[j]))
            if gap > MATCH_JUMP and not (mine[j] and mine[j + 1]
                                         and on_own_chord(snap[j], snap[j + 1])):
                D, pred = dijkstra(G, indices=[nid[j]], limit=MATCH_DETOUR * gap + 10,
                                   return_predecessors=True)
                if np.isfinite(D[0][nid[j + 1]]):
                    path = [nid[j + 1]]
                    while path[-1] != nid[j]:
                        path.append(pred[0][path[-1]])
                    poly.append(nodes[path[::-1]][1:])
            poly.append(snap[j + 1][None])
            j += 1
        # spread the run's points along what was walked, at the prior's pace,
        # so the stops keep their places along it
        pl = np.vstack(poly)
        cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(pl, axis=0).T))])
        pa = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(prior[i:j + 1], axis=0).T))])
        t = pa / pa[-1] * cum[-1] if pa[-1] > 0 else np.linspace(0, cum[-1], j - i + 1)
        out[i:j + 1] = np.c_[np.interp(t, cum, pl[:, 0]), np.interp(t, cum, pl[:, 1])]
        i = j + 1
    return bridge_off_ink(out, on, nodes, ntree, G)


GAP_SPAN = 400.0     # px of shape a bridge over open map may replace
GAP_STRETCH = 1.9    # a walk along the strokes up to this many times the gap's
                     # own length stands for it


def bridge_off_ink(out, on, nodes, ntree, G):
    """Each stretch left off the ink between two stretches on it, walked along
    the strokes instead where the walk is about as long as the stretch. A
    stretch the sheet draws nothing under has no such walk and is kept."""
    n = len(out)
    idx = np.where(on)[0]
    for a, b in zip(idx, idx[1:]):
        if b - a < 2:
            continue
        arc = np.hypot(*np.diff(out[a:b + 1], axis=0).T).sum()
        if arc > GAP_SPAN:
            continue
        na, nb = ntree.query(out[a])[1], ntree.query(out[b])[1]
        D, pred = dijkstra(G, indices=[na], limit=GAP_STRETCH * arc + 10,
                           return_predecessors=True)
        if not np.isfinite(D[0][nb]):
            continue
        path = [nb]
        while path[-1] != na:
            path.append(pred[0][path[-1]])
        pl = np.vstack([out[a][None], nodes[path[::-1]], out[b][None]])
        cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(pl, axis=0).T))])
        t = np.linspace(0, cum[-1], b - a + 1)
        out[a:b + 1] = np.c_[np.interp(t, cum, pl[:, 0]), np.interp(t, cum, pl[:, 1])]
    return out


@lru_cache(maxsize=None)
def bus_ink_except(ink):
    """Every bus line's strokes but those of `ink`."""
    cols = {tuple(c) for c in LEGEND_INK.values()} | {tuple(c) for c in ORANGE_INK} \
        | {tuple(c) for c in LADOT_INK}
    cols.discard(tuple(ink))
    return pdf_ink(sorted(cols))


def unjitter(P, span=JITTER_SPAN, tree=None):
    """A fitted shape with the feed's own tracing wander taken out of it.

    A GTFS shape is a driven trace, and at map scale its vertices wander a
    couple of px either side of the street. That is inside the width of the
    line the sheet draws, so the fit carries the whole wander onto the drawn
    line rather than flattening it, and a corridor drawn dead straight ships as
    a zigzag. Nothing else takes it out and no check reports it: every reversal
    is wide enough for simplify() to keep, and far too shallow for path_check,
    which scores turning past a square corner.

    Averaging the line over a stretch longer than the wander is what removes
    it. The span is a length rather than a count of points; see span_points.

    An average over a length of line pulls every bend inside it toward the
    inside of the turn, and a schematic is nothing but bends: where the sheet
    rounds a corner the smoothed line cuts the arc off, by several px on a
    corner drawn tight. So `tree`, the drawing this shape was fitted on, is
    asked for the corner back afterwards: each point's offset from the ink,
    averaged over half the span so the correction is as smooth as the line it
    corrects, and taken across the line only. The drawing says how far off a
    point sits, not where along it the point belongs, and carrying the
    along-line half of the offset brings the ink's own sampling in with it.
    Smoothing the correction also halves it, so the line is seated
    `SEAT_PASSES` times, each pass asking the drawing again from where the last
    one left it. That is what brings back a jog the sheet draws in a couple of
    blocks, where one pass only meets it halfway.

    What that leaves is charged for: each point keeps whatever share of the
    whole correction leaves it no further from the ink than the wander it
    removes, so a corner too tight to be seated back onto keeps its own place
    instead. The share falls off smoothly rather than switching, since a step
    in the correction is a kink in the line. Off the drawing entirely, on a
    stretch the sheet doesn't draw or one further than SEAT_CAP from it, there
    is nothing to seat on and nothing to give up, and the average stands."""
    P = np.asarray(P, dtype=float)

    def smooth(A, w):
        k = np.ones(w) / w
        out = np.empty_like(A)
        for c in range(A.shape[1]):
            out[:, c] = np.convolve(np.pad(A[:, c], w // 2, mode="edge"), k, "valid")
        return out

    out = smooth(P, span_points(P, span))
    if tree is None:
        return out
    seat_w = span_points(P, SEAT_SPAN)
    for _ in range(SEAT_PASSES):
        tan = np.gradient(out, axis=0)
        tan /= np.maximum(np.hypot(*tan.T), 1e-9)[:, None]
        across = np.c_[-tan[:, 1], tan[:, 0]]
        d, j = tree.query(out)
        off = np.where(d < SEAT_CAP, ((tree.data[j] - out) * across).sum(1), 0.0)
        out = out + smooth(off[:, None], seat_w) * across
    lost = tree.query(out)[0] - np.maximum(tree.query(P)[0], JITTER_KEEP)
    share = 1.0 / (1.0 + np.maximum(lost, 0.0) / JITTER_KEEP)
    return P + share[:, None] * (out - P)


def densify(pts, max_step=6.0):
    out = [pts[0]]
    for p in pts[1:]:
        q = out[-1]
        d = math.hypot(p[0] - q[0], p[1] - q[1])
        for i in range(1, int(d // max_step) + 1):
            t = i * max_step / d
            out.append((q[0] + (p[0] - q[0]) * t, q[1] + (p[1] - q[1]) * t))
        if out[-1] != p:
            out.append(p)
    return out


def cum_arc(P):
    """Cumulative length along a polyline, starting at 0."""
    P = np.asarray(P, float)
    return np.r_[0, np.cumsum(np.hypot(*np.diff(P, axis=0).T))]


def chaikin(pts, iters=2):
    """Round a polyline's corners (Chaikin corner cutting), keeping endpoints.
    Collinear runs stay straight, so only turns get curved."""
    P = np.asarray(pts, dtype=float)
    for _ in range(iters):
        if len(P) < 3:
            break
        a, b = P[:-1], P[1:]
        cut = np.empty((2 * len(a), 2))
        cut[0::2] = 0.75 * a + 0.25 * b
        cut[1::2] = 0.25 * a + 0.75 * b
        P = np.vstack([P[0], cut, P[-1]])
    return P


TAIL_LIMIT = 90.0    # px of drawn track a terminus may sit beyond the warp's end
TAIL_STEP = 3.0      # px; lattice pitch for the walk out
TAIL_REACH = 8.0     # px a lattice cell may sit from drawn pixels
TAIL_MARKER = 13.0   # px; a platform bridges the gap it cuts in its own ribbon
TAIL_BLOCK = 16.0    # px around the stretch already covered, kept off the walk
TAIL_FREE = 30.0     # px of line by the end left unblocked, so the walk can start
TAIL_AHEAD = 0.75    # cosine of the widest cone off the line's heading a
                     # terminus may be found in
TRIM_LIMIT = 60.0    # px an end may overshoot the drawn line and still be cut
                     # back to it, rather than read as artwork that isn't there


def rail_heading(pts, end):
    """Unit vector out of one end of a line, along the way it was running when
    it got there, or None if the line doubles back on itself in TAIL_FREE px."""
    D = np.asarray(pts, dtype=float)
    if end == 0:
        D = D[::-1]
    cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(D, axis=0).T))])
    out = D[-1] - D[np.searchsorted(cum, cum[-1] - TAIL_FREE)]
    n = np.hypot(*out)
    return out / n if n > 1e-6 else None


def rail_trim(P, tree, end, limit=TRIM_LIMIT):
    """How many points to drop from one end of a snapped rail line that
    overshoots the artwork.

    The snap smooths its displacement along the line and pads that smoothing at
    the ends, so the last points inherit the shift of their neighbours and slide
    on along the line's own heading, past the end of the drawn line and out
    into blank page. Points lying on neither ribbon nor platform are cut back to the
    artwork.

    Only a short overrun, though: where a line crosses the Downtown call-out
    nothing is drawn for 200 px and the warp is all there is to go on, so a long
    run off the ink is the artwork's absence rather than the snap's error."""
    D = P[::-1] if end == 0 else P
    off = tree.query(D)[0] >= TAIL_REACH
    mt = marker_tree()
    if mt is not None:
        off &= mt.query(D)[0] >= TAIL_MARKER
    n = 0
    while n < len(off) - 1 and off[-1 - n]:
        n += 1
    return n if n and np.hypot(*(D[-1] - D[-1 - n])) <= limit else 0


def rail_platform(P, end):
    """Finish one end in the middle of the platform the map draws there.

    A drawn platform interrupts its own ribbon, so a line laid along the ink
    stops at the marker's edge, and one cut back off a blank-page overshoot
    stops at the other. The middle of the marker is where the map says the
    train stands, so whichever side it finished on, the points inside the
    marker give way to its centre."""
    mt = marker_tree()
    if mt is None:
        return P
    D = P[::-1] if end == 0 else P
    md, mj = mt.query(D[-1])
    c = mt.data[mj]
    if md >= TAIL_MARKER:
        return P
    k = len(D)
    while k > 2 and np.hypot(*(D[k - 1] - c)) < TAIL_MARKER:
        k -= 1
    D = np.vstack([D[:k], c])
    return D[::-1] if end == 0 else D


def centre_on_ink(pts, tree, r=7.0, need=4):
    """Slide each point sideways to the middle of the ribbon beneath it.

    The walk runs on a lattice whose cells only have to be *near* the drawn
    line, so it comes out a few px off centre and wanders across the ribbon.
    Nearest-pixel snapping would pin it to whichever edge is closer; averaging
    the ink either side puts it down the middle instead."""
    P = np.asarray(pts, dtype=float)
    if len(P) < 2:
        return P
    t = np.gradient(P, axis=0)
    t /= np.maximum(np.hypot(*t.T), 1e-9)[:, None]
    for i, (p, n) in enumerate(zip(P, np.c_[-t[:, 1], t[:, 0]])):
        q = tree.data[tree.query_ball_point(p, r)]
        if len(q) >= need:
            P[i] = p + n * float(((q - p) @ n).mean())
    return P


def rail_tail(pts, tree, end, limit=TAIL_LIMIT):
    """The drawn track running on past one end of a snapped rail line, if any.

    Snapping only ever moves a point sideways onto the artwork, so where the
    warp lands a terminus short of where the sheet draws it the line simply
    stops early, a station or so before the end, and the last stretch of track
    is left bare. This walks the mask outward from the endpoint and returns the
    piece to append.

    The lattice is the one mask_path() walks on, with two differences. Cells
    within TAIL_BLOCK of the stretch already covered are cut, all but a short
    window by the end itself, so the walk can only head away from the line
    rather than doubling back along it; and a drawn platform counts as track,
    since the white marker interrupts its own ribbon by a dozen px or so and the
    walk has to cross that to reach the terminus behind it. The farthest inked
    cell ahead of the endpoint is the target; standing
    the line in the platform there is rail_platform()'s job.

    Two gates keep the walk from inventing track. Only ink inside a narrow cone
    off the heading the line arrived on counts as the line carrying on, so track
    that turns away is not followed. Otherwise a terminal loop the drawn line
    runs both ways round would be walked into. And a walk longer than `limit` says
    this isn't a terminus at all: the line runs on and the end is a short-turn.
    Either way the answer is empty and the end stays where the warp put it."""
    D = np.array(densify([tuple(p) for p in pts], 2.0), dtype=float)
    if end == 0:
        D = D[::-1]
    a = D[-1]
    cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(D, axis=0).T))])
    out = rail_heading(pts, end)
    if out is None:
        return np.zeros((0, 2))

    span = limit + 30.0
    lo, hi = a - span, a + span
    nx, ny = (int(np.ceil((hi[k] - lo[k]) / TAIL_STEP)) + 1 for k in (0, 1))
    C = np.stack(np.meshgrid(lo[0] + TAIL_STEP * np.arange(nx),
                             lo[1] + TAIL_STEP * np.arange(ny), indexing="ij"), -1)
    cells = C.reshape(-1, 2)
    ink = tree.query(cells)[0] < TAIL_REACH
    free = ink & ((cells - a) @ out > -TAIL_BLOCK)
    mt = marker_tree()
    if mt is not None:
        free |= mt.query(cells)[0] < TAIL_MARKER
    covered = cum <= cum[-1] - TAIL_FREE
    if covered.any():
        free &= cKDTree(D[covered]).query(cells)[0] > TAIL_BLOCK
    ia = int(np.abs(cells - a).sum(1).argmin())
    free[ia] = True

    idx = np.arange(nx * ny).reshape(nx, ny)
    rows, cols, w = [], [], []
    for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
        s0 = idx[max(0, -dx):nx - max(0, dx), max(0, -dy):ny - max(0, dy)]
        s1 = idx[max(0, dx):nx - max(0, -dx), max(0, dy):ny - max(0, -dy)]
        ok = free.flat[s0] & free.flat[s1]
        rows.append(s0[ok])
        cols.append(s1[ok])
        w.append(np.full(int(ok.sum()), TAIL_STEP * math.hypot(dx, dy)))
    G = sparse.coo_matrix((np.concatenate(w),
                           (np.concatenate(rows), np.concatenate(cols))),
                          shape=(nx * ny, nx * ny))
    dist, pred = dijkstra(G + G.T, indices=ia, return_predecessors=True)

    reach = np.hypot(*(cells - a).T)
    ahead = np.isfinite(dist) & ink & ((cells - a) @ out > TAIL_AHEAD * reach)
    if not ahead.any():
        return np.zeros((0, 2))
    ib = int(np.argmax(np.where(ahead, reach, -1.0)))
    if dist[ib] > limit:
        return np.zeros((0, 2))
    walk = [ib]
    while walk[-1] != ia:
        walk.append(pred[walk[-1]])
    return centre_on_ink(cells[walk[-2::-1]], tree)


RAIL_HOOD = 7.0    # px of ribbon read to say which way the track runs there
_RAIL_DIR = {}     # keyed by tree identity, as _PATHS is and for the same reason


def rail_dir_tree(tree):
    """A rail mask binned by the direction its ribbon runs, so a line only
    matches track running its own way.

    One mask holds one line, which is usually enough to place a shape. It is
    not enough at a corner: where the warp's corner and the drawn one are a
    block apart, the limb the shape is not on is the nearer of the two for the
    whole run up to the turn, every point in that run is pulled to it, and the
    corner comes out as a chord across the block. Track more than ~45 deg off
    the shape's own heading is rejected, which separates the two limbs.

    Pixels too tightly curved to yield a heading go into every bin. Those are
    the corners, where a line changing course has to be able to land."""
    key = id(tree)
    if key not in _RAIL_DIR:
        P = np.asarray(tree.data)
        head = line_headings(P, tree, hood=RAIL_HOOD)
        known = np.hypot(*head.T) > 0
        ang = np.mod(np.arctan2(head[known, 1], head[known, 0]), np.pi)
        b = np.minimum((ang / (np.pi / DIR_BINS)).astype(np.int64), DIR_BINS - 1)
        rows = [np.c_[P[known], b]]
        rows += [np.c_[P[~known], np.full((~known).sum(), k)] for k in range(DIR_BINS)]
        _RAIL_DIR[key] = DirectionalTree(np.vstack(rows))
    return _RAIL_DIR[key]


# Terminal loops the sheet draws run one way round. The snap puts both
# directions on whichever side of the loop the warp lies nearer, so one of them
# runs it backwards and the stops on the far side land on the near one. Each row
# is the whole loop in map px, traced off the line's stroke from where it leaves
# the trunk round to where it rejoins it, with the index of the terminal
# platform. A shape ending at the terminus runs the loop up to the platform; a
# shape starting there runs the rest. `passes` are platforms within
# PLATFORM_NEAR of the leaving half that it does not serve. Left in,
# `platform_stops` matches the next stop to one and every stop after it shifts
# by one station.
RAIL_LOOPS = {
    "801": {  # A, Downtown Long Beach
        "path": [(1949.6, 3240.0), (1949.6, 3305.5), (1948.0, 3309.3), (1944.2, 3310.9),
                 (1923.6, 3310.9), (1919.8, 3309.3), (1918.2, 3305.5), (1918.2, 3302.1),
                 (1918.2, 3269.8), (1919.8, 3266.0), (1923.6, 3264.4), (1946.5, 3264.4),
                 (1949.6, 3258.0), (1949.6, 3240.0)],
        "platform": 7,
        "passes": [(1949.0, 3272.0)],     # 5th Street
    },
}
RAIL_LOOP_REACH = 60.0    # px a shape's end may stop short of the loop's platform


def rail_loop(P, spec):
    """`P` with its run round a terminal loop replaced by the drawn one.

    Which half applies is read off which end of `P` is at the platform. A shape
    with neither end within RAIL_LOOP_REACH of it is returned unchanged."""
    P = np.asarray(P, dtype=float)
    L = np.asarray(spec["path"], dtype=float)
    k = spec["platform"]
    to_end, to_start = (np.hypot(*(P[e] - L[k])) for e in (-1, 0))
    if min(to_end, to_start) > RAIL_LOOP_REACH:
        return P
    arc = cum_arc(P)
    reach = cum_arc(L)[-1]
    if to_end <= to_start:
        near = np.nonzero(arc >= arc[-1] - reach)[0]
        i = near[np.hypot(*(P[near] - L[0]).T).argmin()]
        return np.vstack([P[:i], L[:k + 1]])
    near = np.nonzero(arc <= reach)[0]
    j = near[np.hypot(*(P[near] - L[-1]).T).argmin()]
    return np.vstack([L[k:], P[j + 1:]])


def loop_passes(rid, P):
    """Platforms the shape `P` runs past without serving: the `passes` of its
    route's loop when `P` leaves that loop's terminus, else none."""
    spec = RAIL_LOOPS.get(rid)
    if spec is None or np.hypot(*(np.asarray(P[0]) - spec["path"][spec["platform"]])) > 1:
        return ()
    return spec["passes"]


def rail_pass(P, aimed, cap, win, max_gap, sideways=False):
    """One coherent snap pass of `snap_rail`, or None where fewer than 4 points
    are within `cap` of the track. With `sideways`, only the part of each
    point's move across the line is kept."""
    n = len(P)
    idx = np.arange(n)
    dist, j = aimed.query(P)
    ok = dist < cap
    if ok.sum() < 4:
        return None
    disp = np.full((n, 2), np.nan)
    disp[ok] = aimed.data[j[ok]] - P[ok]
    if sideways:
        disp = across(P, disp)
    i = 0                                    # keep the warp through long gaps
    while i < n:
        if not ok[i]:
            k = i
            while k < n and not ok[k]:
                k += 1
            if k - i > max_gap:
                disp[i:k] = 0.0
            i = k
        else:
            i += 1
    known = ~np.isnan(disp[:, 0])
    kern = np.ones(win) / win
    for c in (0, 1):
        col = np.interp(idx, idx[known], disp[known, c])
        disp[:, c] = np.convolve(np.pad(col, win // 2, mode="edge"), kern, "valid")
    return P + disp


# Passes that move a line snapped on its ribbon mask onto the ribbon's stroke.
# The mask is the ribbon's full width, so the mask snap leaves a line on
# whichever edge of the ribbon the warp approached from. The first cap reaches
# a line that cut a corner of the ribbon; the second holds within half a ribbon.
RAIL_CENTRE_CAPS = (12.0, 5.0)
RAIL_CENTRE_WINS = (5, 3)
RAIL_CENTRE_SNAP = 3.0    # px within which a point is moved the whole way across
                          # onto the stroke, unsmoothed
RAIL_CENTRE_TOL = 0.4     # px; simplify tolerance on a centred line, so the
                          # stored shape stays on the stroke


def across(P, disp):
    """The component of each row of `disp` normal to the polyline `P`."""
    t = np.gradient(P, axis=0)
    t /= np.maximum(np.hypot(*t.T), 1e-9)[:, None]
    nrm = np.c_[-t[:, 1], t[:, 0]]
    return nrm * (disp * nrm).sum(1)[:, None]


RAIL_KNOT = 8.0    # px; a run of points that stays this close to where it
                   # started is a knot, and only its first and last are kept


def deknot(P, r=RAIL_KNOT):
    """`P` with every run of consecutive points that stays within `r` of its
    first point cut to that run's first and last point.

    Where the warp runs on past the end of a drawn ribbon, as at the edge of the
    Downtown call-out, the mask snap pins a long stretch of it to the few pixels
    at the ribbon's end. That leaves dozens of points in a blob a few px across,
    and a line through them zigzags."""
    P = np.asarray(P, dtype=float)
    keep, i, n = [0], 0, len(P)
    while i < n - 1:
        j = i + 1
        while j + 1 < n and np.hypot(*(P[j + 1] - P[i])) < r:
            j += 1
        keep.append(j)
        i = j
    return P[keep]


def centre_rail(P, centre, max_gap=45):
    """`P` moved sideways onto the line's drawn stroke where it is within reach
    of it.

    Only the move across the line is applied. The stroke stops at the edge of a
    terminal platform marker and the line ends at the marker's centre, so the
    nearest stroke point to an end lies back along the line, and moving onto it
    would pull the end off the platform. Stretches the sheet does not draw,
    such as the Downtown call-out, stay where the mask snap left them."""
    P0 = np.array(densify([tuple(p) for p in deknot(P)], 2.0), dtype=float)
    # `square_ends` stood each end in its platform marker, where the last
    # segment need not run along the line, so its normal is no guide. Each end
    # keeps its place and every move below tapers in over the marker's radius.
    cum = cum_arc(P0)
    w = np.clip(np.minimum(cum, cum[-1] - cum) / TAIL_MARKER, 0.0, 1.0)[:, None]
    # The mask snap folds the line back on itself for a few px where it
    # crosses a platform marker, which is a hole in the mask. A sideways move
    # keeps a fold, so the line is averaged first; the passes then put back
    # the curves the average cut.
    P = P0 + w * (unjitter(P0) - P0)
    aimed = rail_dir_tree(centre)
    for cap, win in zip(RAIL_CENTRE_CAPS, RAIL_CENTRE_WINS):
        Q = rail_pass(P, aimed, cap, win, max_gap, sideways=True)
        if Q is None:
            return P0
        P = Q
    dist, j = aimed.query(P)
    close = dist < RAIL_CENTRE_SNAP
    P[close] += across(P, aimed.data[j] - P)[close]
    return P0 + w * (P - P0)


def snap_rail(pts, tree, caps=(45.0, 24.0, 12.0), wins=(15, 9, 5), max_gap=45, rnd=2,
              centre=None):
    """Snap a warped rail polyline onto its drawn-track mask, coherently.

    Each pass pins points within `cap` of the track to it, interpolates that
    displacement across shorter unsnapped runs, and smooths it along the line,
    so a stretch where the schematic warp drifts off the drawn track is pulled
    back as a whole rather than a few points snapping and the rest sagging.
    Snapping each point to its own nearest track pixel leaves hooks where the
    track curves; the passes tighten the cap so the second reels in what the
    first left bulging, and the third, smoothed over a short window, rounds a
    corner to the radius the sheet draws rather than the window's. Runs
    longer than `max_gap` densified points keep the raw warp instead, since
    the ghosted downtown call-out has no track to snap onto. Corners are rounded
    with Chaikin so turns read as curves, not right angles.

    The mask is read through `rail_dir_tree`, so where the line crosses itself
    the limb the shape is not running cannot claim it.

    The last re-snap puts each point near the mask on its nearest mask pixel,
    which is the ribbon's edge rather than its middle. `centre`, a tree over the
    line's drawn stroke (`rail_centre_tree`), moves the finished line onto the
    stroke with `centre_rail`."""
    P = np.array(densify(pts, 4.0), dtype=float)
    aimed = rail_dir_tree(tree)          # the ends still read the plain mask
    for pass_i, (cap, win) in enumerate(zip(caps, wins)):
        Q = rail_pass(P, aimed, cap, win, max_gap)
        if Q is None:
            if pass_i == 0:
                return [tuple(p) for p in P]    # nothing drawn here: keep the warp
            break
        P = Q
    dist, j = aimed.query(P)                     # final tight re-snap on the track
    close = dist < 8
    P[close] = aimed.data[j[close]]
    P = square_ends(P, tree)
    if centre is None:
        return [tuple(p) for p in chaikin(simplify(P, 1.0), rnd)]
    return [tuple(p) for p in chaikin(simplify(centre_rail(P, centre), RAIL_CENTRE_TOL), rnd)]


def resample(P, n):
    """`P` redrawn as `n` points evenly spaced along its own length."""
    P = np.asarray(P, dtype=float)
    cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(P, axis=0).T))])
    if len(P) < 2 or cum[-1] <= 0:
        return P
    t = np.linspace(0, cum[-1], n)
    return np.c_[np.interp(t, cum, P[:, 0]), np.interp(t, cum, P[:, 1])]


def square_ends(P, tree):
    """Line both ends of a snapped line up with where the map stops drawing it:
    cut back an overshoot, run out to a terminus the warp fell short of, then
    stand the end in the middle of the platform it finished at.

    Snapping only moves a point sideways, and it pads its smoothing at the ends,
    so an end finishes wherever the warp left it along the line rather than
    where the artwork stops, which is a different place whenever the warp's
    error runs along the line instead of across it."""
    lo, hi = (rail_trim(P, tree, e) for e in (0, -1))
    if lo + hi + 4 < len(P):
        P = P[lo:len(P) - hi]
    head, tail = (rail_tail(P, tree, e) for e in (0, -1))
    P = np.vstack([head[::-1], P, tail])
    for e in (0, -1):
        P = rail_platform(P, e)
    return P


HAND_TOL = 0.4    # px; simplify tolerance inside an `exact` override path

# Feeds whose fitted shapes are moved onto their own PDF strokes as the last
# step: every bus feed. The sheet rounds each corner on a radius of about 5 px,
# and the fit cuts across it on a chord, so the vehicle turns early and the
# line shows a corner the drawing does not have. Seating puts the corner back
# on the curve. A shape whose branch set no `seat_ink` is left as fitted.
SEAT_FEEDS = set(FEEDS) - {"gtfs_rail", "metrolink"}
SEAT_REACH = 6.0      # px a point may move onto a stroke. Under the ~10 px
                      # between neighbouring drawn lines, so a point is never
                      # carried onto the next street.
SEAT_ALIGN = 0.6      # |cos| between the shape's heading and the stroke's
                      # below which the stroke is not the shape's own line.
                      # Rejects a street crossing at a junction.
SEAT_SWITCH = 4.0     # px of nearness a change of stroke costs, so a run
                      # between two drawn lines a few px apart can't alternate.
SEAT_FOLD = 24.0      # px of line, out and back, within which a retrace is
                      # dropped. The drawn spurs routes run out and back
                      # along are 40 px and longer.
SEAT_HEAD = 3.0       # px of line either side a point's heading is read over.
                      # Points bunched at a terminal have no heading of their own.
SEAT_STEP = 1.0       # px between points before seating. The fit can turn a
                      # corner in one step of 10 px or more, which leaves no
                      # point inside the curve to put on it, and a 5 px
                      # radius needs about 8 points to read as a curve.
SEAT_TOL = 0.1        # px; simplify tolerance for points seated on a stroke.
                      # Straight strokes still reduce to their ends, and a
                      # 5 px corner keeps a vertex every 15 degrees or so.
                      # At 1.2 px a corner stores as one diagonal.
WALK_BRIDGE = 6.0     # px a stroke end is joined across to the next stroke in
                      # the walk between seated runs. The PDF stops a line's
                      # pieces a few px short of each other at corners and
                      # crossings; neighbouring drawn lines stand ~10 px apart.
WALK_STRETCH = 2.2    # a walk along the strokes up to this many times the
WALK_SLACK = 20.0     # unseated run's length, plus this many px, replaces it.
WALK_NEAR = 40.0      # px the walk may stand from the run it replaces. Keeps a
                      # walk on a shared ink from taking another line's street.
WALK_SPAN = 400.0     # px of run the walk may replace; longer is a stretch the
                      # sheet draws elsewhere or not at all.
WALK_OFF = 3.0        # px off the strokes a run must reach before it is walked.
                      # A run nearer than that is a seated corner the alignment
                      # test broke up, and the walk would cut across it.
WALK_FOLD = 60.0      # px of line, out and back, within which a retrace that
                      # a walk took part in is dropped. A walk can visit a
                      # point the fit seated on a crossing stroke and come
                      # back; drawn spurs run 40 px out and further.
WALK_BACK = 2.0       # px; see the hold after the walk in seat_on_strokes.
WALK_ISLAND = 6.0     # px; a seated run shorter than this with unseated points
                      # either side is where the fit crossed another stroke,
                      # and is walked over. As an end, the walk would visit it
                      # and come back, a spur the drawing does not have.
_SEAT_INK = {}
_SEAT_GRAPH = {}


def densify_pair(full, base, flags, step):
    """`full` and `base` with points added where `full` steps further than
    `step`, at the same fractions of the step on both, so they stay index for
    index. `flags` (None for all False; one column or several) is carried to
    the added points from the step's start."""
    F = np.asarray(full, dtype=float)
    Bs = np.asarray(base, dtype=float)
    fl = np.zeros(len(F), bool) if flags is None else np.asarray(flags, bool)
    n = np.maximum(1, np.ceil(np.hypot(*np.diff(F, axis=0).T) / step).astype(int))
    t = np.concatenate([np.arange(k) / k for k in n] + [[0.0]])
    i = np.concatenate([np.full(k, a) for a, k in enumerate(n)] + [[len(F) - 1]])
    nxt = np.minimum(i + 1, len(F) - 1)
    w = t[:, None]
    return (F[i] * (1 - w) + F[nxt] * w, Bs[i] * (1 - w) + Bs[nxt] * w, fl[i].copy())


def stroke_tangents(colors, dashed=None, step=0.5, region="main"):
    """(points, unit tangents, stroke ids) along every PDF stroke in one of
    `colors`, in map px, less the regions the masks skip. `dashed` picks the
    stroke style as in pdf_ink. region "inset" keeps the strokes inside the
    Downtown call-out instead."""
    key = (tuple(map(tuple, colors)), dashed) + ((region,) if region != "main" else ())
    if key in _SEAT_INK:
        return _SEAT_INK[key]
    import fitz
    page = fitz.open(PDF)[0]
    s = map_image()[0].shape[1] / page.rect.width
    P, T, S = [], [], []
    drawings = page.get_drawings()
    floor = panel_floor(drawings, s) if region == "inset" else -1
    for sid, it in enumerate(drawings):
        if sid <= floor:
            continue
        c = it.get("color")
        if c is None or not any(sum((a - b) ** 2 for a, b in zip(c, k)) < 1e-4
                                for k in colors):
            continue
        if dashed is not None and ((it.get("dashes") or "[] 0") != "[] 0") != dashed:
            continue
        for seg in it["items"]:
            if seg[0] == "l":
                q = np.array([(seg[1].x * s, seg[1].y * s), (seg[2].x * s, seg[2].y * s)])
            elif seg[0] == "c":
                b = [np.array([v.x * s, v.y * s]) for v in seg[1:5]]
                t = np.linspace(0, 1, 24)[:, None]
                q = ((1 - t) ** 3 * b[0] + 3 * (1 - t) ** 2 * t * b[1]
                     + 3 * (1 - t) * t ** 2 * b[2] + t ** 3 * b[3])
            else:
                continue
            d = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(q, axis=0).T))])
            if d[-1] < 1e-6:
                continue
            u = np.linspace(0, d[-1], max(2, int(d[-1] / step) + 1))
            pts = np.c_[np.interp(u, d, q[:, 0]), np.interp(u, d, q[:, 1])]
            tg = np.gradient(pts, axis=0)
            tg /= np.maximum(np.hypot(*tg.T), 1e-9)[:, None]
            P.append(pts)
            T.append(tg)
            S.append(np.full(len(pts), sid))
    P, T, S = np.vstack(P), np.vstack(T), np.concatenate(S)
    keep = (maskable(P, "inset-ink") if region == "inset"
            else maskable(P) & ~inside_callout(P))
    _SEAT_INK[key] = (P[keep], T[keep], S[keep], cKDTree(P[keep]))
    return _SEAT_INK[key]


def seat_strokes(ink, region="main"):
    """stroke_tangents for `ink`: one (colors, dashed), or a list of them
    whose strokes are pooled."""
    if isinstance(ink, tuple):
        return stroke_tangents(*ink, region=region)
    key = (tuple((tuple(map(tuple, c)), d) for c, d in ink), region)
    if key not in _SEAT_INK:
        parts = [stroke_tangents(c, d, region=region) for c, d in ink]
        P = np.vstack([q[0] for q in parts])
        _SEAT_INK[key] = (P, np.vstack([q[1] for q in parts]),
                          np.concatenate([q[2] for q in parts]), cKDTree(P))
    return _SEAT_INK[key]


def seat_graph(ink, region="main"):
    """(nodes, KD-tree, graph) over the strokes of `ink`, as stroke_graph."""
    key = ((tuple(map(tuple, ink[0])), ink[1]) if isinstance(ink, tuple)
           else tuple((tuple(map(tuple, c)), d) for c, d in ink))
    if region != "main":
        key = (key, region)
    if key not in _SEAT_GRAPH:
        _SEAT_GRAPH[key] = stroke_graph(seat_strokes(ink, region)[0], cell=0.5, r=0.75,
                                        bridge=WALK_BRIDGE)
    return _SEAT_GRAPH[key]


def seat_gaps(out, placed, hold, ink, region="main"):
    """Each run of unseated points between two seated ones, replaced by the
    walk along the strokes between them where that walk is no longer than
    WALK_STRETCH times the run plus WALK_SLACK and stays within WALK_NEAR px
    of it. The fit cuts across a drawn corner or dip further than SEAT_REACH
    on a chord, and seating alone leaves the chord between two seated ends.
    A run holding a point in `hold` is kept. Returns which points were walked."""
    walked = np.zeros(len(out), bool)
    end = placed.copy()
    k = 0
    while k < len(out):
        if not placed[k]:
            k += 1
            continue
        j = k
        while j + 1 < len(out) and placed[j + 1]:
            j += 1
        if (k > 0 and j + 1 < len(out)
                and np.hypot(*np.diff(out[k:j + 1], axis=0).T).sum() < WALK_ISLAND):
            end[k:j + 1] = False
        k = j + 1
    idx = np.where(end)[0]
    nodes = tree = G = None
    for a, b in zip(idx, idx[1:]):
        if b - a < 2 or hold[a + 1:b].any():
            continue
        run = out[a:b + 1]
        arc = np.hypot(*np.diff(run, axis=0).T).sum()
        if arc > WALK_SPAN:
            continue
        if nodes is None:
            nodes, tree, G = seat_graph(ink, region)
        if tree.query(run)[0].max() <= WALK_OFF:
            continue
        na, nb = tree.query(out[a])[1], tree.query(out[b])[1]
        D, pred = dijkstra(G, indices=[na], limit=WALK_STRETCH * arc + WALK_SLACK,
                           return_predecessors=True)
        if not np.isfinite(D[0][nb]):
            continue
        path = [nb]
        while path[-1] != na:
            path.append(pred[0][path[-1]])
        pl = np.vstack([out[a][None], nodes[path[::-1]], out[b][None]])
        if cKDTree(densify([tuple(q) for q in run], 1.0)).query(pl)[0].max() > WALK_NEAR:
            continue
        cum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(pl, axis=0).T))])
        t = np.linspace(0, cum[-1], b - a + 1)
        out[a:b + 1] = np.c_[np.interp(t, cum, pl[:, 0]), np.interp(t, cum, pl[:, 1])]
        walked[a + 1:b] = True
    return walked


def seat_on_strokes(full, ink, skip=None, drawn=None, region="main"):
    """(`full` with each point moved onto a stroke of `ink`, (colors, dashed),
    that runs the
    way the shape does there, index for index; which points were placed). The stroke for each run of points
    is chosen by Viterbi, nearness against SEAT_SWITCH per change of stroke,
    so a run between two drawn lines a few px apart keeps to one of them.
    Points further than SEAT_REACH from any such stroke, and points in `skip`,
    stay put and end the run. A retrace that starts and turns on points in
    `drawn` (an override's path) is the sheet's own spur and is kept. One
    that starts on the fit and comes back on an override is the overlap at a
    splice, and is folded."""
    P, T, S, tree = seat_strokes(ink, region)
    F = np.asarray(full, dtype=float)
    n = len(F)
    arc = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(F, axis=0).T))])
    ahead = np.c_[np.interp(np.minimum(arc + SEAT_HEAD, arc[-1]), arc, F[:, 0]),
                  np.interp(np.minimum(arc + SEAT_HEAD, arc[-1]), arc, F[:, 1])]
    behind = np.c_[np.interp(np.maximum(arc - SEAT_HEAD, 0), arc, F[:, 0]),
                   np.interp(np.maximum(arc - SEAT_HEAD, 0), arc, F[:, 1])]
    head = ahead - behind
    head /= np.maximum(np.hypot(*head.T), 1e-9)[:, None]
    d, j = tree.query(F, k=32, distance_upper_bound=SEAT_REACH)
    cands = []
    for i in range(n):
        best = {}
        if skip is None or not skip[i]:
            for dd, jj in zip(d[i], j[i]):
                if not np.isfinite(dd):
                    break
                if abs(T[jj] @ head[i]) >= SEAT_ALIGN and S[jj] not in best:
                    best[S[jj]] = (dd, jj)
        cands.append(best)
    out = F.copy()
    placed = np.array([bool(c) for c in cands])
    i = 0
    while i < n:
        if not cands[i]:
            i += 1
            continue
        e = i
        while e + 1 < n and cands[e + 1]:
            e += 1
        cost = {s: c[0] for s, c in cands[i].items()}
        back = [{}]
        for k in range(i + 1, e + 1):
            low = min(cost, key=cost.get)
            new, frm = {}, {}
            for s, (dd, _) in cands[k].items():
                stay = cost.get(s, np.inf)
                if stay <= cost[low] + SEAT_SWITCH:
                    new[s], frm[s] = stay + dd, s
                else:
                    new[s], frm[s] = cost[low] + SEAT_SWITCH + dd, low
            cost = new
            back.append(frm)
        s = min(cost, key=cost.get)
        for k in range(e, i - 1, -1):
            out[k] = P[cands[k][s][1]]
            if k > i:
                s = back[k - i][s]
        i = e + 1
    hold = np.zeros(n, bool)
    for h in (skip, drawn):
        if h is not None:
            hold |= np.asarray(h, bool)
    walked = seat_gaps(out, placed, hold, ink, region)
    # The nearest point on a stroke can lie behind the previous one where the
    # fit bunches points or two stroke pieces overlap at a join, and a point
    # left where the fit put it can lie behind a seated neighbour. A point
    # that would step back next to a seated one holds where the last one is.
    # A walk follows the strokes, not the fit's heading, and is left alone.
    for k in range(1, n):
        if (not walked[k] and (placed[k] or placed[k - 1])
                and (out[k] - out[k - 1]) @ head[k] < 0):
            out[k] = out[k - 1]
    # Where a walk meets the seated points at its ends, the nearest stroke
    # node can lie a fraction of a px behind them, and the path steps back.
    # Near a walk, a step under WALK_BACK px against the last direction of
    # travel holds where the last point is.
    near = ndi.binary_dilation(walked, iterations=3)
    last = None
    for k in range(1, n):
        d = out[k] - out[k - 1]
        L = math.hypot(*d)
        if L < 1e-9:
            continue
        if near[k] and last is not None and d @ last < 0 and L < WALK_BACK:
            out[k] = out[k - 1]
            continue
        last = d
    placed |= walked
    # The fit sometimes runs a few px along a drawn line and straight back, as
    # where a feed loops through a parking lot the sheet draws as one point.
    # Seated, that is an exact retrace and the vehicle visibly reverses. An
    # excursion that leaves a seated point and returns to it within SEAT_FOLD
    # px of line holds at that point instead.
    step = np.concatenate([[0], np.hypot(*np.diff(out, axis=0).T)])
    i = 0
    while i < n:
        j, arc, far, end = i, 0.0, 0.0, -1
        while j + 1 < n and arc + step[j + 1] <= WALK_FOLD:
            j += 1
            arc += step[j]
            gap = math.dist(out[i], out[j])
            far = max(far, gap)
            if drawn is not None and drawn[i] and drawn[j]:
                break
            if (placed[i] and placed[j] and gap <= 0.75 and far >= 2.0
                    and (arc <= SEAT_FOLD or walked[i:j + 1].any())):
                end = j
        if end > i:
            out[i + 1:end + 1] = out[i]
            i = end
        else:
            i += 1
    return out, placed


def simplify(pts, tol=1.2, mask=False):
    """Douglas-Peucker. With mask=True also returns which points survived, so
    a caller can carry a parameterization of the original through it."""
    pts = np.asarray(pts)
    keep = np.zeros(len(pts), bool)
    keep[[0, -1]] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i0, i1 = stack.pop()
        if i1 <= i0 + 1:
            continue
        seg = pts[i1] - pts[i0]
        L2 = seg @ seg
        rel = pts[i0 + 1:i1] - pts[i0]
        if L2 == 0:
            d = np.hypot(rel[:, 0], rel[:, 1])
        else:
            t = np.clip(rel @ seg / L2, 0, 1)
            proj = np.outer(t, seg)
            d = np.hypot(*(rel - proj).T)
        im = int(np.argmax(d))
        if d[im] > tol:
            k = i0 + 1 + im
            keep[k] = True
            stack += [(i0, k), (k, i1)]
    return (pts[keep], keep) if mask else pts[keep]


def project_stops(shape_px, cum, stop_px):
    """Distance along shape for each stop: minimum-cost monotone assignment.

    Projects every stop onto every shape segment, then a DP picks the
    non-decreasing (by segment) sequence minimizing total squared stop-to-shape
    distance. A greedy nearest-point ratchet fails on loops and overlapping
    out/back legs: one stop matching the wrong leg jams all later stops at the
    end of the shape, freezing the whole pattern.
    """
    P = np.asarray(shape_px, dtype=float)
    S = len(stop_px)
    if len(P) < 2:
        return [0.0] * S
    A, Bv = P[:-1], P[1:] - P[:-1]
    L2 = (Bv ** 2).sum(1)
    L2[L2 == 0] = 1e-9
    stops = np.asarray(stop_px, dtype=float)
    rel = stops[:, None, :] - A[None, :, :]              # S x N x 2
    t = np.clip((rel * Bv).sum(2) / L2, 0.0, 1.0)
    proj = A + Bv * t[..., None]
    d2 = ((proj - stops[:, None, :]) ** 2).sum(2)        # S x N
    along = cum[:-1] + t * np.sqrt(L2)
    N = d2.shape[1]
    idx = np.arange(N)
    pmarg = np.empty((S, N), dtype=np.int32)             # backtrack pointers
    best = d2[0]
    for i in range(1, S):
        m = np.minimum.accumulate(best)
        arg = np.where(best <= m, idx, 0)
        np.maximum.accumulate(arg, out=arg)              # argmin of best[:k+1]
        pmarg[i] = arg
        best = d2[i] + m
    ks = np.empty(S, dtype=np.int64)
    ks[-1] = int(np.argmin(best))
    for i in range(S - 1, 0, -1):
        ks[i - 1] = pmarg[i][ks[i]]
    dists = along[np.arange(S), ks]
    np.maximum.accumulate(dists, out=dists)              # order ties within a segment
    return [float(v) for v in dists]


def project_onto(P, cum, pts):
    """(distance along P, distance off it) of each point's foot on P."""
    Q = np.asarray(pts, dtype=float)
    A, Bv = P[:-1], P[1:] - P[:-1]
    L2 = (Bv ** 2).sum(1)
    L2[L2 == 0] = 1e-9
    rel = Q[:, None, :] - A[None, :, :]
    t = np.clip((rel * Bv).sum(2) / L2, 0.0, 1.0)
    d2 = (((A + Bv * t[..., None]) - Q[:, None, :]) ** 2).sum(2)
    k = d2.argmin(1)
    i = np.arange(len(Q))
    return (cum[:-1] + t * np.sqrt(L2))[i, k], np.sqrt(d2[i, k])


PLATFORM_NEAR = 14.0    # px a drawn platform may sit off the line it serves
PLATFORM_GATE = 120.0   # px along the line a stop may be moved to reach its own


def platform_stops(shape_px, cum, stop_px, gate=PLATFORM_GATE, passes=()):
    """Move each rail stop onto the platform the map draws for it.

    Rail platforms are drawn: the white shape with the black stroke, a circle
    alone or conjoined where lines meet. A stop projected from its warped
    position lands beside one rather than on it, so the train eases to a halt
    short of the platform or past it.

    Matching each stop to its nearest marker independently isn't enough,
    because near the sheet's schematic corners the warp lags the artwork by
    more than the stops are apart, so two stops double-book one platform and
    everything past them shifts a station early. The
    platforms along a line *are* its stop sequence, in order, so the two are
    aligned as sequences instead, by a monotone one-to-one match, which pins
    each stop to its own platform however far the warp has slid. Stops whose
    platform the sheet doesn't draw fall in the gaps and keep the warp; that is
    most of downtown, where the call-out panel covers the markers.

    `passes` are platform centres the shape runs past without serving; the
    markers there are left out.
    """
    P = np.asarray(shape_px, dtype=float)
    M = station_markers()
    for q in passes:
        M = M[np.hypot(*(M[:, :2] - q).T) > 3]
    if len(P) < 2 or not len(M):
        return stop_px
    ms, moff = project_onto(P, cum, M[:, :2])
    on = np.nonzero(moff < PLATFORM_NEAR)[0]
    if not len(on):
        return stop_px
    on = on[np.argsort(ms[on])]
    s, plat = ms[on], M[on, :2]
    u = project_onto(P, cum, stop_px)[0]
    S, K = len(u), len(s)

    # Needleman-Wunsch: match, leave the stop on the warp, or leave the
    # platform to another line. Leaving a platform out is free, since a shape
    # may run past platforms its pattern doesn't call at, while a stop that
    # finds no platform costs the gate, so any match inside the gate beats
    # skipping.
    cost = np.abs(u[:, None] - s[None, :])
    cost[cost >= gate] = np.inf
    cost **= 2
    F = np.zeros((S + 1, K + 1))
    src = np.zeros((S + 1, K + 1), dtype=np.int32)   # which g the row min came from
    hit = np.zeros((S + 1, K + 1), dtype=bool)       # ...and whether it was a match
    ks = np.arange(K + 1)
    for i in range(1, S + 1):
        g = np.empty(K + 1)
        g[0] = F[i - 1, 0] + gate ** 2
        match, skip = F[i - 1, :K] + cost[i - 1], F[i - 1, 1:] + gate ** 2
        g[1:] = np.minimum(match, skip)
        hit[i, 1:] = match <= skip
        F[i] = np.minimum.accumulate(g)
        src[i] = np.maximum.accumulate(np.where(g <= F[i], ks, 0))

    out = list(stop_px)
    i, k = S, K
    while i > 0:
        kk = int(src[i, k])
        if kk and hit[i, kk]:
            out[i - 1] = tuple(plat[kk - 1])
            k = kk - 1
        else:
            k = kk
        i -= 1
    return out


INSET_SLACK = 25.0   # inset px a shape may stray outside the frame and still
                     # count as inside: ~4x the inset fit's median residual


def outside_inset(ix, iy):
    """How far each point falls outside the inset's frame, in inset px."""
    x0, y0, x1, y1 = INSET_RECT
    return np.maximum.reduce([x0 - ix, ix - x1, y0 - iy, iy - y1,
                              np.zeros(len(ix))])


# The cap ladder and smoothing window the call-out snaps on. A mask of one
# route's colour can reach as far there as rail's does on the main map, and
# needs to: the panel magnifies downtown about fourfold, so the same warp error
# is four times the pixels, and the corner by Union Station is still tens of px
# out. A tree holding every bus line in the panel at once gets the short reach
# it always had, since a longer one would only find a neighbour sooner. Both
# take the shorter window, which the magnified grid's right-angle turns want
# rather than the livery.
INSET_CAPS = (60.0, 30.0, 14.0)
INSET_SOLE_CAPS = (120.0, 60.0, 30.0, 14.0)
INSET_WIN = 15


# Diversions the call-out doesn't draw, in inset px. A feed sometimes routes
# some workings of a route off the line the sheet gives it, usually round a
# closure, and the panel is the one view that draws the difference, on streets
# it never badges the route along. The box brackets the stretch; the run of the
# shape inside it is replaced by its own chord, so a variant that keeps to the
# corridor is left exactly as it was and only the diverted one is straightened.
# Which workings divert, and why, belongs to the feed and changes with it.
INSET_DIVERSIONS = {
    ("gtfs_bus", "18"): [(3550, 2980, 3710, 3100)],
}
DIVERSION_BULGE = 25.0   # px off its own chord before a run counts as diverted


def undivert(pts, boxes):
    """`pts` with any boxed run that bulges off its chord flattened onto it."""
    P = np.asarray(pts, dtype=float)
    for x0, y0, x1, y1 in boxes:
        k = np.nonzero((P[:, 0] >= x0) & (P[:, 0] <= x1)
                       & (P[:, 1] >= y0) & (P[:, 1] <= y1))[0]
        if len(k) < 3:
            continue
        lo, hi = int(k[0]), int(k[-1])
        a, b = P[lo], P[hi]
        n = b - a
        L = float(np.hypot(*n))
        if L < 1e-6:
            continue
        u, V = n / L, P[lo:hi + 1] - a
        off = np.abs(u[0] * V[:, 1] - u[1] * V[:, 0])
        if off.max() < DIVERSION_BULGE:
            continue
        t = np.linspace(0, 1, hi - lo + 1)[:, None]
        P[lo:hi + 1] = a + t * n
    return P


# Corridors drawn by hand for the call-out, in inset px, keyed by (feed, route).
# The panel's counterpart of OVERRIDE_PATHS, for a run the snap leaves off the
# line the panel draws. `box` is matched against the snapped run, and the points
# from the first to the last inside it are replaced by `path`, which is traced
# off the panel's strokes. Its direction comes from the run, so one path serves
# both directions. `pass` picks one of several passes through the box (0 the
# first, -1 the last), for a run that crosses it twice with the stretch between
# outside it. `paths` in place of `path` offers alternatives, for two drawn
# lines side by side, and the one whose ends meet the run outside the box best
# is used.
# `shape_ids` limits an entry to some variants. Stops are
# projected onto the run afterwards, so nothing needs to stay index-aligned.
# A path shorter than 10 px drops the run, for a stub the warp re-enters by.
CE534_PATSAOURAS = [
    (3812.0, 2773.3), (3774.2, 2791.5), (3764.2, 2795.8), (3755.7, 2798.6),
    (3752.1, 2800.3), (3749.8, 2802.7), (3748.7, 2805.5), (3748.8, 2808.7),
    (3749.9, 2812.0), (3751.2, 2814.7), (3754.0, 2820.4), (3755.3, 2823.8),
    (3755.4, 2827.1), (3754.7, 2830.0), (3753.0, 2832.5), (3750.2, 2834.3),
    (3746.3, 2835.5), (3743.1, 2836.1), (3740.0, 2836.5), (3736.7, 2836.9),
    (3732.8, 2837.1), (3719.6, 2837.2), (3717.6, 2838.0), (3716.8, 2840.0),
    (3716.8, 2850.0),
]
INSET_OVERRIDE_PATHS = {
    ("foothill", "20707"): [   # Silver Streak, westbound
        {"box": (3375, 3375, 3455, 3460),
         "path": [(3438.4, 3375.0), (3438.4, 3400.3)],
         "shape_ids": ("22814_shp-v4E-a2", "22819_shp-v4E-a2", "22841_shp-v4E-a2")},
    ],
    ("ladot", "29"): [         # Commuter Express 409
        {"box": (3380, 2490, 3520, 2610),
         "path": [(3460.9, 2611.7), (3474.5, 2608.2), (3493.1, 2604.9), (3496.4, 2599.5),
                  (3492.3, 2589.6), (3452.2, 2506.1)]},
    ],
    ("ladot", "867"): [        # Commuter Express 419
        {"box": (3380, 2490, 3520, 2610),
         "path": [(3460.9, 2611.7), (3410.1, 2506.0)]},
        {"box": (3355, 3480, 3480, 3706),
         "paths": [[(3372.4, 3480.0), (3372.4, 3706.0)], [(3417.8, 3480.0), (3417.8, 3706.0)]]},
    ],
    ("ladot", "30"): [         # Commuter Express 422
        {"box": (3355, 3480, 3480, 3706),
         "paths": [[(3372.4, 3480.0), (3372.4, 3706.0)], [(3417.8, 3480.0), (3417.8, 3706.0)]]},
    ],
    ("ladot", "31"): [         # Commuter Express 423
        {"box": (3355, 2875, 3470, 3479),
         "paths": [[(3456.6, 2875.0), (3456.6, 2918.3), (3453.7, 2937.1), (3447.9, 2951.2),
                    (3426.3, 2988.0), (3420.5, 3000.5), (3418.1, 3040.0), (3418.1, 3174.8),
                    (3417.8, 3479.0)],
                   [(3456.6, 2875.0), (3456.6, 2918.3), (3459.3, 2938.9), (3458.9, 3028.5),
                    (3456.3, 3031.1), (3451.1, 3031.9), (3386.7, 3032.1), (3383.5, 3033.3),
                    (3379.8, 3036.8), (3377.1, 3044.4), (3377.1, 3132.1), (3372.4, 3150.5),
                    (3372.4, 3479.0)]]},
        {"box": (3355, 3480, 3480, 3706),
         "paths": [[(3372.4, 3480.0), (3372.4, 3706.0)], [(3417.8, 3480.0), (3417.8, 3706.0)]]},
    ],
    ("ladot", "27"): [         # Commuter Express 438
        {"box": (3355, 2875, 3470, 3479),
         "paths": [[(3456.6, 2875.0), (3456.6, 2918.3), (3453.7, 2937.1), (3447.9, 2951.2),
                    (3426.3, 2988.0), (3420.5, 3000.5), (3418.1, 3040.0), (3418.1, 3174.8),
                    (3417.8, 3479.0)],
                   [(3456.6, 2875.0), (3456.6, 2918.3), (3459.3, 2938.9), (3458.9, 3028.5),
                    (3456.3, 3031.1), (3451.1, 3031.9), (3386.7, 3032.1), (3383.5, 3033.3),
                    (3379.8, 3036.8), (3377.1, 3044.4), (3377.1, 3132.1), (3372.4, 3150.5),
                    (3372.4, 3479.0)]]},
        {"box": (3355, 3480, 3480, 3706),
         "paths": [[(3372.4, 3480.0), (3372.4, 3706.0)], [(3417.8, 3480.0), (3417.8, 3706.0)]]},
    ],
    ("ladot", "1458"): [       # Commuter Express 438B
        {"box": (3355, 2875, 3470, 3479),
         "paths": [[(3456.6, 2875.0), (3456.6, 2918.3), (3453.7, 2937.1), (3447.9, 2951.2),
                    (3426.3, 2988.0), (3420.5, 3000.5), (3418.1, 3040.0), (3418.1, 3174.8),
                    (3417.8, 3479.0)],
                   [(3456.6, 2875.0), (3456.6, 2918.3), (3459.3, 2938.9), (3458.9, 3028.5),
                    (3456.3, 3031.1), (3451.1, 3031.9), (3386.7, 3032.1), (3383.5, 3033.3),
                    (3379.8, 3036.8), (3377.1, 3044.4), (3377.1, 3132.1), (3372.4, 3150.5),
                    (3372.4, 3479.0)]]},
        {"box": (3355, 3480, 3480, 3706),
         "paths": [[(3372.4, 3480.0), (3372.4, 3706.0)], [(3417.8, 3480.0), (3417.8, 3706.0)]]},
    ],
    ("ladot", "4278"): [       # Commuter Express 438B
        {"box": (3355, 2875, 3470, 3479),
         "paths": [[(3456.6, 2875.0), (3456.6, 2918.3), (3453.7, 2937.1), (3447.9, 2951.2),
                    (3426.3, 2988.0), (3420.5, 3000.5), (3418.1, 3040.0), (3418.1, 3174.8),
                    (3417.8, 3479.0)],
                   [(3456.6, 2875.0), (3456.6, 2918.3), (3459.3, 2938.9), (3458.9, 3028.5),
                    (3456.3, 3031.1), (3451.1, 3031.9), (3386.7, 3032.1), (3383.5, 3033.3),
                    (3379.8, 3036.8), (3377.1, 3044.4), (3377.1, 3132.1), (3372.4, 3150.5),
                    (3372.4, 3479.0)]]},
        {"box": (3355, 3480, 3480, 3706),
         "paths": [[(3372.4, 3480.0), (3372.4, 3706.0)], [(3417.8, 3480.0), (3417.8, 3706.0)]]},
    ],
    ("ladot", "871"): [        # Commuter Express 534
        {"box": (3705, 2745, 3885, 2850), "shape_ids": ("11606",),
         "path": CE534_PATSAOURAS},
        {"box": (3705, 2764.5, 3885, 2850), "shape_ids": ("2972",),
         "path": CE534_PATSAOURAS},
        {"box": (3825, 2740, 3852, 2764), "shape_ids": ("2972",),
         "path": [(3812.0, 2773.3), (3812.0, 2773.3)]},
    ],
    ("ladot", "4291"): [       # Commuter Express 439
        {"box": (3355, 3480, 3480, 3706),
         "paths": [[(3372.4, 3480.0), (3372.4, 3706.0)], [(3417.8, 3480.0), (3417.8, 3706.0)]]},
    ],
    ("ladot", "28"): [         # Commuter Express 448
        {"box": (3355, 2875, 3470, 3479),
         "paths": [[(3456.6, 2875.0), (3456.6, 2918.3), (3453.7, 2937.1), (3447.9, 2951.2),
                    (3426.3, 2988.0), (3420.5, 3000.5), (3418.1, 3040.0), (3418.1, 3174.8),
                    (3417.8, 3479.0)],
                   [(3456.6, 2875.0), (3456.6, 2918.3), (3459.3, 2938.9), (3458.9, 3028.5),
                    (3456.3, 3031.1), (3451.1, 3031.9), (3386.7, 3032.1), (3383.5, 3033.3),
                    (3379.8, 3036.8), (3377.1, 3044.4), (3377.1, 3132.1), (3372.4, 3150.5),
                    (3372.4, 3479.0)]]},
        {"box": (3355, 3480, 3480, 3706),
         "paths": [[(3372.4, 3480.0), (3372.4, 3706.0)], [(3417.8, 3480.0), (3417.8, 3706.0)]]},
    ],
    ("ladot", "4443"): [       # DASH B
        {"box": (3440, 2490, 3711, 2760), "pass": 0,
         "path": [(3453.1, 2507.9), (3495.6, 2596.3), (3498.6, 2600.1), (3502.3, 2602.0),
                  (3508.1, 2602.7), (3518.9, 2600.7), (3621.0, 2551.7), (3624.6, 2551.4),
                  (3629.1, 2553.3), (3636.7, 2567.2), (3650.9, 2597.0), (3649.9, 2598.9),
                  (3536.5, 2653.6), (3529.6, 2657.2), (3528.2, 2659.3), (3528.3, 2664.2),
                  (3547.2, 2702.4), (3550.3, 2703.7), (3554.5, 2702.8), (3662.9, 2650.5),
                  (3668.9, 2648.7), (3673.5, 2652.0), (3700.8, 2709.0), (3704.5, 2712.5),
                  (3709.1, 2714.1)]},
        {"box": (3440, 2490, 3711, 2760), "pass": -1,
         "path": [(3709.1, 2714.1), (3704.5, 2712.5), (3700.8, 2709.0), (3673.5, 2652.0),
                  (3668.9, 2648.7), (3654.7, 2654.4), (3554.5, 2702.8), (3550.3, 2703.7),
                  (3545.7, 2700.4), (3528.3, 2664.2), (3527.7, 2661.7), (3529.6, 2657.2),
                  (3649.9, 2598.9), (3650.9, 2597.0), (3636.7, 2567.2), (3630.7, 2555.2),
                  (3627.0, 2552.0), (3622.2, 2551.4), (3618.8, 2552.6), (3518.9, 2600.7),
                  (3508.1, 2602.7), (3499.8, 2600.9), (3495.7, 2602.2), (3492.6, 2605.1),
                  (3481.4, 2607.1), (3466.7, 2609.0), (3459.2, 2606.2), (3456.1, 2601.8),
                  (3412.7, 2511.5)]},
    ],
    ("foothill", "10490"): [{"box": (3450, 3270, 3500, 3335), "path": [(3460.8, 3270.0), (3460.8, 3286.8)]}],
    ("foothill", "10495"): [{"box": (3450, 3270, 3500, 3335), "path": [(3460.8, 3270.0), (3460.8, 3286.8)]}],
    ("foothill", "10499"): [{"box": (3450, 3270, 3500, 3335), "path": [(3460.8, 3270.0), (3460.8, 3286.8)]}],
    ("foothill", "10699"): [{"box": (3450, 3270, 3500, 3335), "path": [(3460.8, 3270.0), (3460.8, 3286.8)]}],
    ("foothill", "20493"): [{"box": (3450, 3270, 3500, 3335), "path": [(3460.8, 3270.0), (3460.8, 3286.8)]}],
    ("foothill", "20498"): [{"box": (3450, 3270, 3500, 3335), "path": [(3460.8, 3270.0), (3460.8, 3286.8)]}],
}


def inset_override(pts, specs, flags=None):
    """(`pts` with the run inside each spec's box replaced by its path, a
    per-point flag). The flag is `flags` carried over the points kept, and
    True on every point of a path."""
    P = np.asarray(pts, dtype=float)
    hand = np.zeros(len(P), bool) if flags is None else np.asarray(flags, bool)
    for spec in specs:
        x0, y0, x1, y1 = spec["box"]
        k = np.nonzero((P[:, 0] >= x0) & (P[:, 0] <= x1)
                       & (P[:, 1] >= y0) & (P[:, 1] <= y1))[0]
        if not len(k):
            continue
        if "pass" in spec:
            k = np.split(k, np.nonzero(np.diff(k) > 1)[0] + 1)[spec["pass"]]
        lo, hi = int(k[0]), int(k[-1])
        # Judged against the points either side of the run. A run that ends
        # inside the box has one such point, and its own end is not on a line.
        a = P[lo - 1] if lo > 0 else None
        b = P[hi + 1] if hi + 1 < len(P) else None
        if a is None and b is None:
            a, b = P[lo], P[hi]
        ends = lambda p: ((0 if a is None else np.hypot(*(a - p[0])))
                          + (0 if b is None else np.hypot(*(b - p[-1]))))
        paths = [np.asarray(p, dtype=float) for p in spec.get("paths", [spec.get("path")])]
        path = min((q for p in paths for q in (p, p[::-1])), key=ends)
        P = np.vstack([P[:lo], path, P[hi + 1:]])
        hand = np.r_[hand[:lo], np.ones(len(path), bool), hand[hi + 1:]]
    return P, hand


def source_curve(ll):
    """A geographic shape in local coordinates and normalized distance."""
    ll = np.asarray(ll, dtype=float)
    P = ll - ll[0]
    P[:, 0] *= np.cos(np.radians(ll[:, 1].mean()))
    cum = np.r_[0, np.cumsum(np.hypot(*np.diff(P, axis=0).T))]
    return P, cum / max(cum[-1], 1e-12)


def source_positions(ll, stops):
    P, u = source_curve(ll)
    Q = np.asarray(stops, dtype=float) - np.asarray(ll)[0]
    Q[:, 0] *= np.cos(np.radians(np.asarray(ll)[:, 1].mean()))
    cum = np.r_[0, np.cumsum(np.hypot(*np.diff(P, axis=0).T))]
    return np.asarray(project_stops(P, cum, Q)) / max(cum[-1], 1e-12)


def parse_distance(value):
    try:
        out = float(value)
        return out if math.isfinite(out) and out >= 0 else None
    except (ValueError, TypeError):
        return None


def measured_positions(ll, measures, stops, distances):
    """Validated GTFS measures as geographic fractions, or None for fallback.

    Both files must use ordered measures. Interpolated positions must agree
    with the stops within 150 m, rejecting mismatched units or shape measures.
    """
    if (measures is None or distances is None or len(measures) != len(ll)
            or len(distances) != len(stops)
            or any(v is None for v in (*measures, *distances))):
        return None
    m, d = np.asarray(measures, float), np.asarray(distances, float)
    if (len(m) < 2 or not np.isfinite(m).all() or not np.isfinite(d).all()
            or m[-1] <= m[0] or (np.diff(m) < 0).any() or (np.diff(d) < 0).any()
            or d[0] < m[0] or d[-1] > m[-1]):
        return None
    P, u = source_curve(ll)
    # A flat measure cannot describe movement along the shape.
    if ((np.diff(m) == 0) & (np.hypot(*np.diff(P, axis=0).T) * 111320 > 2)).any():
        return None
    placed = np.c_[np.interp(d, m, P[:, 0]), np.interp(d, m, P[:, 1])]
    Q = np.asarray(stops, float) - np.asarray(ll)[0]
    Q[:, 0] *= np.cos(np.radians(np.asarray(ll)[:, 1].mean()))
    if (np.hypot(*(placed - Q).T) * 111320 > 150).any():
        return None
    return np.interp(d, m, u)


def inset_runs(ll, snap_tree=None, anchors=None, sole=False,
               boxes=(), speckled=True, overrides=(), centre=None, seat=None):
    """Inset polylines with entry and exit distances on the geographic shape.

    `centre`, a tree over the line's stroke in the call-out, moves each snapped
    run onto that stroke with `centre_rail`. `seat`, the inks the run was
    snapped on, moves it onto their strokes with `seat_on_strokes`."""
    ll = np.asarray(ll, dtype=float)
    if TR_INSET is None or len(ll) < 2:
        return None
    _, u = source_curve(ll)
    ix, iy = to_inset_px(ll[:, 0], ll[:, 1])
    x0, y0, x1, y1 = INSET_RECT
    inside = (ix > x0) & (ix < x1) & (iy > y0) & (iy < y1)
    if not inside.any():
        return None
    # Both tests above read the raw warp, which is only good to a few pixels,
    # so a stretch drawn well inside the frame can measure as outside it and
    # split the shape into two runs. That costs the vehicle its inset sprite
    # entirely: the renderer wants the stops either side of it to agree on a
    # run, and when they disagree it draws nothing, so a line whose warp grazes
    # a few px past the frame edge vanishes from the panel for that stretch.
    # So fill in gaps the route never really left
    # through. A genuine exit from downtown misses by hundreds of px, not tens,
    # and still splits the runs, which is what should happen.
    slack = outside_inset(ix, iy)
    known = np.nonzero(inside)[0]
    i = known[0]
    while i < known[-1]:
        if inside[i]:
            i += 1
            continue
        j = i
        while not inside[j]:
            j += 1
        if slack[i:j].max() <= INSET_SLACK:
            inside[i:j] = True
        i = j
    spans, i, n = [], 0, len(ll)
    while i < n:
        if not inside[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and inside[j + 1]:
            j += 1
        a, b = max(0, i - 1), min(n - 1, j + 1)   # one point past each edge
        spans.append((a, b))
        i = j + 1
    out = []
    for a, b in spans:
        if b - a < 1:
            continue
        pts = np.c_[ix[a:b+1], iy[a:b+1]]
        if boxes:
            pts = undivert(pts, boxes)
        if snap_tree is not None:
            # the same coherent snap as the main map, scaled for the magnified
            # inset: a short smoothing window keeps the grid's right-angle
            # turns square
            sc = snap_coherent([tuple(p) for p in pts], snap_tree,
                               caps=INSET_SOLE_CAPS if sole else INSET_CAPS,
                               win=INSET_WIN, anchors=anchors, anchor_gate=75.0,
                               min_frac=0.35, sole=sole, speckled=speckled,
                               region="inset" if speckled else "inset-ink")
            if sc is not None:
                pts = unjitter(np.asarray(sc), tree=snap_tree)
        if centre is not None:
            pts = simplify(centre_rail(pts, centre), RAIL_CENTRE_TOL)
        pts = np.asarray(pts, dtype=float)
        seated = None
        if seat and snap_tree is not None:
            pts = densify_pair(pts, pts, None, SEAT_STEP)[0]
            pts, seated = seat_on_strokes(pts, seat, region="inset")
        if overrides:
            pts, seated = inset_override(pts, overrides, seated)
            if not seat:
                seated = None
        if seated is not None:
            keep = simplify(pts, mask=True)[1]
            keep |= simplify(pts, tol=SEAT_TOL, mask=True)[1] & seated
            pts = pts[keep]
        # drop edge-hugging slivers that never meaningfully enter the frame
        vis = ((pts[:, 0] > x0 + 8) & (pts[:, 0] < x1 - 8) &
               (pts[:, 1] > y0 + 8) & (pts[:, 1] < y1 - 8))
        if not vis.any():
            continue
        icum = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(pts, axis=0).T))])
        if icum[-1] < 10:
            continue
        out.append({"pts": pts, "icum": icum, "u0": float(u[a]), "u1": float(u[b])})
    return out or None


def inset_stop_map(runs, stop_u, stop_ipx):
    """Per stop: (run index or -1, distance along that run's inset polyline).
    Source distances distinguish separate passes through the panel."""
    ir = [-1] * len(stop_u)
    idist = [0.0] * len(stop_u)
    x0, y0, x1, y1 = INSET_RECT
    for r, run in enumerate(runs):
        members = [k for k, su in enumerate(stop_u)
                   if run["u0"] <= su <= run["u1"] and ir[k] < 0
                   and x0 - 40 < stop_ipx[k][0] < x1 + 40
                   and y0 - 40 < stop_ipx[k][1] < y1 + 40]
        if not members:
            continue
        proj = project_stops(run["pts"], run["icum"], [stop_ipx[k] for k in members])
        for k, v in zip(members, proj):
            ir[k] = r
            idist[k] = v
    return ir, idist


def settle(full, base, anc, line_ink):
    """The best of the cleanup candidates for a snapped shape.

    Straightening one spike can leave a sharper residual where it met a bend,
    and simplify() can turn a helped dense path into a worse stored one, so
    neither cleanup is taken on faith. Every candidate is scored on the *stored*
    geometry the animation plays, by the same measure path_check ranks on, and
    the best of them wins with the snapper's own shape taking ties, so no shape
    comes out worse than it went in. Taking a fold out is what leaves the
    residual despike files off, so the two together usually win; but not always,
    and a pass run unconditionally ahead of the other can rob it of a better
    answer, so each stands on the ballot alone as well.

    The ballot is scored on two measures, not one. `spike_penalty` charges only
    turning that doubles back inside 12 px, and the snapper's 61-point smoothing
    turns an occluded stretch into a smooth bulge with no sharp turn anywhere in
    it, scoring a flat 0 while visibly off its line. Scored on that alone,
    `undetour` can never win a shape it is the only fix for: it ties, and the
    tie goes to the snapper. So the excursion is priced too, and the
    winner minimises both.

    The old promise still holds, and is explicit: a candidate that would rank
    worse on `spike_penalty` than the snapper's own shape is thrown out before
    it can be scored, so nothing buys a straighter line at the cost of a
    hairpin. A candidate that has lost more than FOLD_KEEP of the line's arc
    goes the same way, and for the same reason: the folds each read as the
    snapper's, but a route drawn as one line and driven as two offers one at
    every point along it, and flattening the lot leaves a line too short for
    the timetable it carries."""
    as_snapped = full
    spike0 = stored_penalty(as_snapped)
    floor = FOLD_KEEP * arc_length(as_snapped)
    best = spike0 + DETOUR_WEIGHT * detour_penalty(as_snapped, base, anc, line_ink)
    unfolded = unfold(as_snapped, base, anc)
    undet = undetour(as_snapped, base, anc, line_ink)
    # Both hand back the shape they were given where there was nothing to take
    # out, and the ballot then asks for the same cleanup of the same values two
    # or three times over. A candidate equal to the snapper's own shape loses
    # below in any case, and one equal to an earlier candidate cannot beat it
    # on a strict improvement, so neither is built.
    cands = [despike(as_snapped)]
    if not np.array_equal(unfolded, as_snapped):
        cands += [unfolded, despike(unfolded)]
    if not np.array_equal(undet, as_snapped):
        cands += [undet, despike(undet), unfold(undet, base, anc)]
    for cand in cands:
        if np.array_equal(cand, as_snapped):
            continue
        if arc_length(cand) < floor:
            continue
        spike = stored_penalty(cand)
        if spike > spike0:
            continue
        penalty = spike + DETOUR_WEIGHT * detour_penalty(cand, base, anc, line_ink)
        if penalty < best:
            full, best = cand, penalty
    return full


def build_schedule(feeds):
    """Fit the supplied feeds and return their complete schedule."""
    DETOUR_AUDIT.clear()
    rail_trees = load_masks() if "gtfs_rail" in feeds else {}

    routes, route_idx = [], {}      # route_idx[(feed, route_id)]
    systems, system_idx = [], {}    # per-feed display names, routes point in
    shapes_raw = {}                 # (feed, shape_id) -> [(x,y)...] px
    shape_ll = {}                   # shape key -> [(lon,lat)...] original
    shape_isnap = {}                # (feed, shape_id) -> (colors, tol, tokens)
    shape_iink = {}                 # (feed, shape_id) -> [(inks, dashed)] in the panel
    stops_name = {}                 # (feed, stop_id) -> printed name
    route_stops = {}                # (feed, route_id) -> {stop_id}
    shape_param = {}                # (feed, shape_id) -> pre-snap polyline,
                                    # its cumulative dist, and that sampled at
                                    # the points simplify() kept
    trips_out = []
    patterns, pattern_idx = [], {}  # key (feed, shape_id, stop_seq)
    stops_px = {}                   # (feed, stop_id) -> (x, y)
    stops_ll = {}                   # (feed, stop_id) -> (lon, lat)
    shape_route = {}                # (feed, shape_id) -> route id, sans suffix
    shape_measures, pattern_measures, shape_start = {}, {}, {}
    arc_moves = {}                  # shape key -> (raw arc, moved arc) at each warp point
    stats = defaultdict(int)

    for feed in feeds:
        is_metro = feed in ("gtfs_rail", "gtfs_bus")

        trip_rows = read_csv(feed, "trips.txt")
        for row in trip_rows:
            row["route_id"] = TRIP_ROUTE_IDS.get((feed, row["route_id"]), row["route_id"])
        tps = defaultdict(int)
        for row in trip_rows:
            tps[row["service_id"]] += 1
        days = pick_dates(feed, tps)
        if not any(days):
            raise ValueError(f"{feed}: no usable service date")
        # Which weekdays each service_id runs on, as a bitmask over the seven
        # dates above. A trip is emitted once and carried by every day it runs.
        dow_of = defaultdict(int)
        for i, d in enumerate(days):
            if d is None:
                continue
            for s in active_services(feed, d):
                dow_of[s] |= 1 << i

        srows = read_csv(feed, "stops.txt")
        if srows:
            xs, ys = to_px(np.array([float(r["stop_lon"]) for r in srows]),
                           np.array([float(r["stop_lat"]) for r in srows]))
            for r, x, y in zip(srows, xs, ys):
                stops_px[(feed, r["stop_id"])] = (x, y)
                stops_name[(feed, r["stop_id"])] = r.get("stop_name", "")
                stops_ll[(feed, r["stop_id"])] = (float(r["stop_lon"]), float(r["stop_lat"]))

        rmeta, badge_tokens, sheet_tokens, is_dash = {}, {}, {}, {}
        for row in read_csv(feed, "routes.txt"):
            sheet_label = (MAP_LABELS.get(route_key(feed, row["route_id"]))
                           or AGENCY_SYMBOLS.get(feed))
            label = sheet_label or route_label(
                row.get("route_short_name", ""), row.get("route_long_name", ""))
            extra = set()          # designations the sheet prints that the
                                   # feed's short name doesn't carry; see 910
            color = (row.get("route_color") or "").strip()
            text = (row.get("route_text_color") or "").strip()
            is_dash[row["route_id"]] = "DASH" in (row.get("route_long_name") or "")
            if not color:
                color, text = (METRO_BUS_COLOR, METRO_BUS_TEXT) if is_metro else (FALLBACK_COLOR, FALLBACK_TEXT)
            if color == "000000" and is_metro:
                # GTFS says black; the map draws 720/754/761 in its Rapid-red
                # ribbon, so the sprite takes that ribbon's own ink, the same
                # red these shapes now snap onto (RAPID_RED_INK).
                color = "%02X%02X%02X" % tuple(round(v * 255) for v in RAPID_RED_INK[0])
            if row["route_id"].split("-")[0] in ("910", "950"):
                color, text = BUSWAY_GRAY, "FFFFFF"   # J Line rides the gray busway
                # And badged by number, not by letter: route_label takes the
                # first token of the long name and stops, which leaves these
                # vehicles carrying a letter the sheet prints nowhere. This is
                # the case route_label's docstring describes and cannot reach
                # here, the designation being four characters already.
                #
                # "910" of the pair, for the reason route_label prefers the
                # first part of a split designation: it is what the sheet
                # prints, and the working most of these trips are. It costs the
                # longer working a badge, the sheet printing only "950" there.
                label = "910"
                # It costs them the *sprite*, at least. As an anchor the sheet's
                # other number is wanted whatever the vehicles are labelled, and
                # nothing else here can supply it: Metro leaves
                # route_short_name empty on the busways and writes the numbers
                # into the long name, so a shape's tokens would be its label
                # and nothing besides. The other number is the only thing on the
                # sheet that says where this line goes past the point the
                # station names run out. See the busway snap below.
                extra = {"950"}
            if row["route_id"].split("-")[0] == "901":
                color, text = "%02X%02X%02X" % BUSWAY_ORANGE, "FFFFFF"   # G Line's own
            rail = row.get("route_type") in ("0", "1", "2")
            rmeta[row["route_id"]] = (label, color, text or "FFFFFF", rail)
            # tokens as printed on map badges, for anchor lookup
            short = (row.get("route_short_name") or "").strip()
            badge_tokens[row["route_id"]] = (
                set(short.replace("/", " ").split()) | {label} | extra)
            # ...and, apart, the ones read off the artwork rather than out of
            # the feed. A DASH is anchored on those alone; see ladot_livery.
            sheet_tokens[row["route_id"]] = {sheet_label} if sheet_label else set()

        trip_info, trip_dow, trip_block = {}, {}, {}
        for row in trip_rows:
            if row["service_id"] not in dow_of:
                continue
            if feed in SHEET_ROUTES and row["route_id"] not in SHEET_ROUTES[feed]:
                continue
            sid = row.get("shape_id", "")
            sid = TRIP_SHAPE_IDS.get((feed, sid), sid)
            if feed == "metrolink":
                sid = METROLINK_SHAPES.get((row["route_id"], row.get("direction_id", "")), sid)
            trip_info[row["trip_id"]] = (row["route_id"], sid)
            trip_dow[row["trip_id"]] = dow_of[row["service_id"]]
            trip_block[row["trip_id"]] = (row["service_id"], row.get("block_id", ""))

        def route_index(rid):
            """This feed's route, registered on first sight."""
            key = (feed, rid)
            if key not in route_idx:
                label, color, text, rail = rmeta[rid]
                if feed not in system_idx:
                    system_idx[feed] = len(systems)
                    systems.append(FEED_NAMES.get(feed, feed))
                route_idx[key] = len(routes)
                routes.append({"n": label, "c": "#" + color, "t": "#" + text, "id": rid,
                               "rail": rail, "sy": system_idx[feed]})
            return route_idx[key]

        stop_times = defaultdict(list)
        for ti, seq, at, dt, sid_, measure, timepoint in read_cols(
                feed, "stop_times.txt",
                ("trip_id", "stop_sequence", "arrival_time", "departure_time",
                 "stop_id", "shape_dist_traveled", "timepoint")):
            if ti in trip_info and at.strip():
                # keep both times: a stop is a dwell [arrival, departure], and at
                # the origin that dwell is a layover we must not draw (see below)
                stop_times[ti].append((int(seq), parse_time(at),
                                       parse_time(dt) if dt.strip() else parse_time(at),
                                       sid_, parse_distance(measure),
                                       timepoint.strip() != "0" or bool(dt.strip() and at != dt)))

        chained = chain_block_trips(stop_times, trip_info, trip_block)
        n_before = len(trips_out)
        used_shapes = set()
        # Some feeds publish trips with no shape at all. Such a trip gets one
        # drawn straight through its own stops, one per stop sequence, and the
        # snap pulls it onto the drawn line like any other warp. Without it the
        # trip has no geometry and is dropped.
        stop_shapes = {}
        for ti, sts in stop_times.items():
            if len(sts) < 2:
                continue
            rid, sid = trip_info[ti]
            sts.sort()
            if impossible_hop(sts, feed, stops_ll):
                stats["impossible_dropped"] += 1
                continue
            if not sid and feed != "metrolink":
                seq = tuple(s for _, _, _, s, _, _ in sts)
                sid = "stops-" + hashlib.sha1("|".join(seq).encode()).hexdigest()[:12]
                stop_shapes[sid] = (rid, seq)
                trip_info[ti] = (rid, sid)
            route_stops.setdefault((feed, rid), set()).update(s for _, _, _, s, _, _ in sts)
            # A bus laying over at its origin before it enters service is not yet
            # a vehicle anyone can ride, and drawing it parked there for the
            # length of the layover pools whole fleets motionless on the
            # terminals that time an origin early. Some feeds give the first
            # stop an arrival_time a median 15 minutes, and up to two hours,
            # before its departure_time. The trip starts when it departs, so the
            # origin is timed by its departure; every later stop
            # keeps its arrival (arrival and departure are equal there anyway, so
            # this changes nothing downstream). Clamped so a malformed feed whose
            # departure trails the next arrival can't make the clock run backward.
            times = [t for _, t, _, _, _, _ in sts]
            if len(times) > 1:
                times[0] = min(sts[0][2], times[1])
            stop_seq = tuple(s for _, _, _, s, _, _ in sts)
            ridx = route_index(rid)
            pkey = (feed, sid, stop_seq)
            measures = tuple(m for _, _, _, _, m, _ in sts)
            if pkey not in pattern_measures:
                pattern_measures[pkey] = measures
            elif pattern_measures[pkey] != measures:
                pattern_measures[pkey] = None
            if pkey not in pattern_idx:
                pattern_idx[pkey] = len(patterns)
                patterns.append(pkey)
            trips_out.append((ridx, pkey, times, trip_dow[ti],
                              tuple(st[-1] for st in sts)))
            used_shapes.add(sid)

        # load shapes used by this feed
        tmp = defaultdict(list)
        for sid_, seq, lon, lat, measure in read_cols(
                feed, "shapes.txt",
                ("shape_id", "shape_pt_sequence", "shape_pt_lon", "shape_pt_lat", "shape_dist_traveled")):
            if sid_ in used_shapes:
                tmp[sid_].append((int(seq), float(lon), float(lat), parse_distance(measure)))
        for sid_, (_, seq) in stop_shapes.items():
            tmp[sid_] = [(i, *stops_ll[(feed, s)], None) for i, s in enumerate(seq)]
        if feed in AGENCY_SYMBOLS:
            seqs = defaultdict(list)
            hops = {}               # pattern -> shortest scheduled time per hop
            for _, pkey, times, _, _ in trips_out[n_before:]:
                gap = np.diff(times)
                hops[pkey] = np.minimum(hops[pkey], gap) if pkey in hops else gap
            for f_, s_, seq_ in pattern_idx:
                if f_ == feed and s_ in tmp and (f_, s_, seq_) in hops:
                    seqs[s_].append((seq_, hops[(f_, s_, seq_)]))
            for sid_, seq_list in seqs.items():
                tmp[sid_] = cut_excursions(sorted(tmp[sid_]), seq_list, stops_ll, feed)
        route_by_shape = {row.get("shape_id", ""): row["route_id"] for row in trip_rows}
        route_by_shape.update({s: r for s, (r, _) in stop_shapes.items()})
        if feed == "metrolink":
            # trips.txt leaves shape_id empty here, so the line above keys every
            # Metrolink route under "" and no shape can find the route it
            # belongs to. METROLINK_SHAPES already paired the two; trip_info
            # carries that pairing.
            route_by_shape = {s: r for r, s in trip_info.values()}
        warped = {}
        for sid, p in tmp.items():
            p.sort()
            x, y = to_px(np.array([q[1] for q in p]), np.array([q[2] for q in p]))
            warped[sid] = list(zip(x, y))
        move = None
        if feed in AGENCY_SYMBOLS and feed not in ALIGN_SKIP and warped:
            move = align_to_ink(np.vstack([densify(w, 4.0) for w in warped.values()]),
                                pdf_ink([LEGEND_INK[feed]]))
        if feed in GRID_PINS:
            move = grid_move(feed, move)
            warped = {sid: densify(w, 4.0) for sid, w in warped.items()}
        if move is not None:
            # A move can stretch a shape by up to ALIGN's scale clamp, so arc
            # measured on the raw warp falls short of the moved one. Keep both
            # arcs so measured stop positions are placed on the moved shape.
            for sid, w in warped.items():
                R = np.asarray(densify(w, 4.0), float)
                arc_moves[(feed, sid)] = (cum_arc(R), cum_arc(move(R)))
            warped = {sid: [tuple(q) for q in move(w)] for sid, w in warped.items()}
            for k in [k for k in stops_px if k[0] == feed]:
                stops_px[k] = tuple(move([stops_px[k]])[0])
        if feed in AGENCY_SYMBOLS:
            for sid in [sid for sid in warped if sid in stop_shapes]:
                warped[sid] = stops_on_strokes(warped[sid], pdf_ink([LEGEND_INK[feed]]))

        # the shapes each route runs, and their warps as trees, so a badge can
        # be handed to the variant that actually passes it (branch_anchors)
        route_sids = defaultdict(list)
        for sid in warped:
            route_sids[route_by_shape.get(sid)].append(sid)
        # Where the sheet designates a whole agency rather than each route, one
        # symbol covers several routes and branch_anchors has to range over all
        # of their shapes, not just one route's variants: every instance of the
        # symbol is a candidate anchor for every route the operator runs, so one
        # printed on a neighbour's leg will drag this route off its own line.
        label_sids = defaultdict(list)
        for sid in warped:
            r = route_by_shape.get(sid)
            label_sids[rmeta[r][0] if r in rmeta else r].append(sid)
        _kd, _slide = {}, {}

        def kd_for(sid):
            if sid not in _kd:
                _kd[sid] = cKDTree(np.asarray(densify(warped[sid], 4.0), dtype=float))
            return _kd[sid]

        def slide_for(sids, A):
            """The warp's local error where a route's badges are, as the one
            translation that best puts its whole drawing on them, which is the
            reading branch_anchors weighs the variants against.

            Fitted over every variant at once, so it is the error they share
            rather than one of them pulled onto another's badges, and taken only
            where one vector can speak for the error at all (SLIDE_SPAN).
            anchor_slide refuses a slide the badges don't agree on a direction
            for, so a route whose variants disagree keeps its warp and is read
            as it stands."""
            key = tuple(sids)
            if key not in _slide:
                span = np.hypot(*(A.max(0) - A.min(0))) if len(A) else 0.0
                _slide[key] = (anchor_slide(np.vstack([kd_for(s).data for s in sids]),
                                            A, ANCHOR_GATE)
                               if span <= SLIDE_SPAN else np.zeros(2))
            return _slide[key]

        # snap shapes onto the drawn lines of this system where they exist
        agency_tree, sprite_cols, good = None, None, []
        if feed in LEGEND_SEEDS and warped:
            seeds = LEGEND_SEEDS[feed]
            # The seed refined against the artwork the routes lie over, and,
            # where there isn't enough of that to refine from, the same reading
            # taken on the sheet's own strokes instead. Without the
            # fallback an agency the refinement can't reach has no mask at all
            # and every one of its shapes keeps the warp, which is what left
            # BurbankBus's two workings off their drawn teal.
            refined = [refine_color(list(warped.values()), s) for s in seeds]
            good = [c for c in refined if c] or [c for c in [stroke_color(feed)] if c]
            if good:
                agency_tree = mask_tree(good, 30.0)
            # Sprites take the color the sheet actually prints: the PDF's ink
            # where the feed's lines are read from it, and otherwise the tiles,
            # falling back to map.png's washed-out reading then the legend
            # swatch.
            sprite_cols = ([INK_SPRITES[feed]] if feed in INK_SPRITES else
                           [drawn_color(list(warped.values()), s) or c or tuple(s)
                            for c, s in zip(refined, seeds)])
            print(f"  {feed} drawn color(s): {good}")
        elif feed in DRAWN_COLORS:
            sprite_cols = [DRAWN_COLORS[feed]]
        elif feed in SYMBOL_FEEDS:
            sprite_cols = [tuple(round(v * 255) for v in LEGEND_INK[feed])]

        # recolor this agency's sprites to match the line color the map draws
        # (GTFS route_color is the agency's own branding, not the map's)
        if sprite_cols:
            for (f, rid), ridx in route_idx.items():
                if f != feed:
                    continue
                col = sprite_cols[0]
                if (feed, routes[ridx]["n"]) in SYMBOL_INK:
                    col = tuple(round(v * 255) for v in SYMBOL_INK[(feed, routes[ridx]["n"])])
                routes[ridx]["c"] = "#%02X%02X%02X" % tuple(col)
                routes[ridx]["t"] = "#FFFFFF"

        snapped = anchored = fitted = 0
        for sid, pts in warped.items():
            fitted += 1
            out_pts, anc, can_refit = None, [], False
            # The drawing this shape was snapped on: the PDF's strokes where it
            # has them, its agency's colour mask where it does not. It is the
            # arbiter of whether a detour is really the drawn line; see
            # _ink_vouches, which reads it far enough out along the run that a
            # mask's label-shaped holes cannot answer for the whole of it.
            line_ink = None
            seat_ink = None             # (colors, dashed) seat_on_strokes uses
            rid = route_by_shape.get(sid)
            rkey = route_key(feed, rid)
            shape_route[(feed, sid)] = rkey[1]
            toks = badge_tokens.get(rid, set())
            pins = PINNED_ANCHORS.get(rkey, [])
            skips = SKIP_ANCHORS.get(rkey, ())
            cuts = pins + TRIM_TERMINI.get(rkey, [])
            if cuts:
                pts, shape_start[(feed, sid)] = trim_terminus(pts, cuts, with_offset=True)
            centred = False             # on the drawn stroke, see centre_rail
            if feed == "gtfs_rail":
                tree = rail_trees.get(rid)
                if tree is not None:
                    centre = rail_centre_tree(rid)
                    out_pts = snap_rail(pts, tree, centre=centre)
                    centred = centre is not None
                    if rid in RAIL_LOOPS:
                        out_pts = [tuple(p) for p in rail_loop(out_pts, RAIL_LOOPS[rid])]
                if rid in ROUTE_COLORS:
                    shape_isnap[(feed, sid)] = ([ROUTE_COLORS[rid]], TOL, toks)
            elif feed == "gtfs_bus":
                rid0 = (rid or "").split("-")[0]
                # Both ribbons the sheet draws in an ink of their own, and both
                # snap the same way: on that ink, pinned by the station names
                # printed beside it. A colour mask is no use for the J Line:
                # its drawn gray is a rounding from the freeway's in map.png, so
                # the mask would take every freeway on the sheet with it, and
                # the raw warp stood instead. The PDF has no such collision, so
                # there was never anything to snap onto except the wrong thing
                # to read it from. See JLINE_INK.
                busway = rid0 in ("901", "910")
                if rid0 in ("720", "754", "761"):
                    cols = [RAPID_RED]
                elif rid0 == "910":
                    cols = [JLINE_GRAY]
                else:
                    cols = [BUSWAY_ORANGE] if busway else [ORANGE]
                if cols is not None:
                    # Snap on the strokes, anchor on the pixels. The badges are
                    # chips filled with the line color, not strokes of it, so
                    # they stand on the mask and not on the ink.
                    seat_ink = (JLINE_INK if rid0 == "910" else
                                BUSWAY_INK if busway else
                                RAPID_RED_INK if cols == [RAPID_RED] else ORANGE_INK, None)
                    ink = ink_tree(seat_ink[0])
                    # The busway is pinned by station names beside the ribbon
                    # rather than by badges on it, so it has no use for a mask
                    # and every use for being rid of one: on the raster its
                    # orange is nearly the streets', and even read off the tiles
                    # (where the two stay 57 apart) the badge chips' antialiased
                    # fringe blends into tolerance and bends the line. The ink
                    # has one stroke per drawn line and no chips at all.
                    tree = (ink or tile_tree(cols, BUSWAY_TOL)) if busway else mask_tree(cols)
                    snap_tree = ink or tree
                    line_ink = ink
                    # no color gate: Metro's orange badges render with variable
                    # fade (crisp ~1 px from orange, faded ~70), overlapping
                    # muted foreign badge colors, so a color test drops genuine
                    # ones. Metro's number badges are dense and its anchoring
                    # was already tuned without it.
                    if busway:
                        # Station names, plus any numbers printed along the
                        # ribbon. The names run out where the stations do, and
                        # past the last one a snap cannot recover a switchback
                        # on its own, since every point of the chord across
                        # one is already sitting on some part of it. Only a walk
                        # between two anchors does (`trace_anchors`), so the
                        # numbers are what bracket that stretch.
                        #
                        # Numbers only: the G Line's designation is a letter,
                        # and the sole "G" the sheet sets is a caption standing
                        # 4 px from the ribbon it captions.
                        anc = (station_anchors(
                                   route_stops.get((feed, rid), ()), tree,
                                   {s: stops_name.get((feed, s), "")
                                    for s in route_stops.get((feed, rid), ())},
                                   {s: stops_px.get((feed, s))
                                    for s in route_stops.get((feed, rid), ())})
                               + route_anchors({t for t in toks if any(c.isdigit()
                                                                      for c in t)},
                                               tree, near=BADGE_NEAR_INK))
                    else:
                        anc = route_anchors(toks, tree) + pins
                    # A badge is printed on one line, and the "950" at the loop
                    # is on the one variant that gets there. The workings that
                    # turn back at Harbor Gateway must not be dragged 640 px
                    # south onto it.
                    anc = branch_anchors(anc, sid, route_sids[rid], kd_for,
                                         slide_for, skips)
                    anchored += bool(anc)
                    can_refit = not busway
                    out_pts = snap_recording(pts, snap_tree, anchors=anc,
                                            caps=(BUSWAY_CAPS if busway else
                                                  INK_CAPS if ink else None),
                                            win=BUSWAY_WIN if busway else 61,
                                            speckled=ink is None)
                    # The busway is drawn the way a rail line is, with its own
                    # ribbon ending at a drawn platform, so its ends are
                    # squared against that ribbon the same way. It needs it more
                    # than rail does: out in the Valley the warp's error runs
                    # *along* the busway as much as across it, which a sideways
                    # snap cannot answer for, so every end landed somewhere
                    # other than its terminus.
                    #
                    # Squaring trims and extends, so the result is resampled
                    # back to the point count it came in with, keeping it
                    # index-aligned with the warp, which is what carries the
                    # stops over (see below). Handing those stops to
                    # platform_stops instead, as rail does, is worse: the warp
                    # lags by half the distance between stations here, so the
                    # alignment minimising total offset is the one putting every
                    # station on the platform *before* its own.
                    if busway and out_pts is not None:
                        out_pts = resample(
                            square_ends(np.asarray(out_pts, dtype=float), snap_tree),
                            len(out_pts))
                    # The call-out redraws every Metro bus line in orange (see
                    # runs_for) except the J Line, which stays the gray
                    # transitway there and snaps on that ink.
                    if rid0 != "910":
                        shape_isnap[(feed, sid)] = (cols, 38.0, toks)
                    else:
                        shape_iink[(feed, sid)] = [(JLINE_INK, False)]
            elif feed == "metrolink":
                # The railroad ink holds railroads and nothing else, which is
                # enough to put a line on track but not to say *which* track
                # where two run together. The sheet's own name for the line
                # says that, so it anchors like a numbered route's badges.
                tree = line_ink = rail_line_tree()
                if tree is not None:
                    # `+ pins` as every other branch does it. A railroad's name
                    # is written along it a handful of times and nowhere else,
                    # so a line can run a quarter of its length on the sheet
                    # before the first one, and where the warp has to be told
                    # which of two parallel tracks is which, that head is the
                    # stretch with nothing to tell it. See the Riverside Line.
                    anc = line_name_anchors(rid or "", tree) + pins
                    anchored += bool(anc)
                    can_refit = True
                    out_pts = snap_recording(pts, tree, anchors=anc, caps=RAIL_CAPS,
                                            win=RAIL_WIN, speckled=False,
                                            aim=rail_dir_tree(tree))
                    shape_iink[(feed, sid)] = [(RAIL_INK, False)]
            elif feed == "ladot":
                # LADOT's two liveries are two stroke styles of one olive ink,
                # DASH solid and Commuter Express dashed, so each snaps to its
                # own network and neither is dragged onto the other's streets.
                # Which style a route is drawn in is settled by its badges
                # rather than by its name; see ladot_livery.
                #
                # Commuter Express needs pinning where the warp is worst: out
                # at the coast it exceeds the length of the leg it is displacing,
                # so the leg has no way to tell which end of the drawn line is
                # which. A DASH is pinned only by the
                # designation MAP_LABELS reads off the sheet, the feed's own
                # name for it being no designation the sheet prints.
                tree, anc = ladot_livery(toks, bool(is_dash.get(rid)),
                                         sheet_tokens.get(rid, set()))
                line_ink = tree
                # `+ pins` as every other branch does it. LADOT was one of the
                # networks PINNED_ANCHORS could not reach, which is a gap rather
                # than a policy: a hand-placed point on the drawn line serves
                # here exactly as it does elsewhere, and a DASH, badged once or
                # twice on the whole sheet if at all, is the case with least
                # else to go on.
                anc = branch_anchors(anc + pins, sid, route_sids[rid], kd_for,
                                     slide_for, skips)
                anchored += bool(anc)
                if tree is not None:
                    can_refit = True
                    out_pts = snap_recording(pts, tree, anchors=anc, caps=LADOT_CAPS,
                                            win=LADOT_WIN, speckled=False)
                shape_isnap[(feed, sid)] = (good, 30.0, toks)
                # In the panel, Commuter Express south of Bunker Hill runs the
                # Harbor Transitway, drawn as the gray busway with the route
                # numbers set beside it rather than as a dashed line.
                dashed = tree is ink_tree(LADOT_INK, dashed=True)
                shape_iink[(feed, sid)] = [(LADOT_INK, dashed)] + (
                    [(JLINE_INK, False)] if dashed else [])
                seat_ink = (LADOT_INK, dashed) if tree is not None else None
            elif feed in SYMBOL_FEEDS:
                # Snapped and anchored on the sheet's own strokes; see
                # SYMBOL_FEEDS for why the mask can hold neither. Beach Cities
                # shares its evergreen with Foothill Transit, which the legend
                # is explicit about and the geography makes harmless: the
                # nearest Foothill stroke is most of the county away, further
                # than any cap here can reach.
                sym_ink = symbol_ink(feed, rmeta[rid][0] if rid in rmeta else None)
                tree = line_ink = ink_tree([sym_ink])
                # A pinned warp is already on the grid. One symbol for every
                # route anchors each on whichever line its badges sit by.
                anc = [] if feed in GRID_PINS else route_anchors(toks, tree, near=BADGE_NEAR_INK)
                owned = SYMBOL_OWNERS.get(rkey)
                if owned is None:
                    anc = branch_anchors(
                        anc, sid,
                        label_sids[rmeta[rid][0] if rid in rmeta else rid], kd_for,
                        slide_for, skips)
                else:
                    # Named by hand, so `branch_anchors` has nothing left to
                    # decide. See SYMBOL_OWNERS, which exists because the
                    # distances it decides by are the ones that went wrong.
                    anc = [p for p in anc
                           if min(math.hypot(p[0] - q[0], p[1] - q[1])
                                  for q in owned) <= SYMBOL_OWNER_NEAR]
                anchored += bool(anc)
                if tree is not None:
                    can_refit = True
                    out_pts = snap_recording(pts, tree, anchors=anc,
                                             caps=INK_CAPS, win=61, speckled=False)
                shape_isnap[(feed, sid)] = (good, 30.0, toks)
                shape_iink[(feed, sid)] = [([sym_ink], None)]
                seat_ink = ([sym_ink], None)
            elif agency_tree is not None:
                anchor_tree = agency_tree
                anchor_cols = list(good)
                if feed in BADGE_FILLS:
                    anchor_cols = good + [BADGE_FILLS[feed]]
                    anchor_tree = mask_tree(anchor_cols, 30.0)
                # The colour gate below rejects a badge whose chip is better
                # explained by another agency's colour than by this one's, but
                # an agency's *own* colours must never play that rival. `good`
                # is refined off the drawn lines and drifts a dozen px from the
                # legend seed it started at, and that seed is still in the rival
                # palette, sitting nearer the agency's own chip than the refined
                # colour does, so it out-explains `good` and the gate throws out
                # the agency's own badges. Folding the seeds into the own-set
                # keeps them off the rival list; a genuinely foreign chip is
                # still far from every one of them and still rejected.
                gate_cols = anchor_cols + LEGEND_SEEDS.get(feed, [])
                anc = branch_anchors(
                    route_anchors(toks, anchor_tree, colors=gate_cols) + pins,
                    sid, route_sids[rid], kd_for, slide_for, skips)
                anchored += bool(anc)
                can_refit = True
                # Snap on the strokes where the sheet's vectors can be trusted
                # to hold this agency's whole drawing, anchor on the pixels
                # either way: the same split Metro's branch makes above, and
                # for the same reason: a chip is filled with the line colour
                # rather than stroked in it, so it stands on the mask and not
                # on the ink. The ink is the centreline alone, which is what
                # INK_CAPS' coarse-to-fine ladder is for; a mask smears each
                # line across its casing and its badges, and the two tight
                # passes anchored mask snapping settles for cannot answer for
                # the distance. `speckled` goes with the mask: the ink has no
                # stray pixels to shrug off. See INK_SNAP.
                ink = ink_tree([LEGEND_INK[feed]]) if feed in INK_SNAP else None
                out_pts = snap_recording(pts, ink or agency_tree, anchors=anc,
                                         caps=INK_CAPS if ink else None,
                                         speckled=ink is None)
                line_ink = ink or agency_tree
                shape_isnap[(feed, sid)] = (good, 30.0, toks)
                if feed in LEGEND_INK:
                    shape_iink[(feed, sid)] = [([LEGEND_INK[feed]], None)]
                    seat_ink = ([LEGEND_INK[feed]], None)
            elif feed in STREET_SNAP:
                # No livery, so no anchors either: the sheet prints "PT" beside
                # the street, never a route number, so there is nothing to tell
                # 31 from 32 where they part. The snap is unanchored and short-
                # reaching by design, refining within the corridor the warp
                # already chose rather than choosing one.
                out_pts = snap_coherent(pts, street_tree(), caps=STREET_CAPS,
                                        speckled=False)
            # An aligned walk is a corridor the length band would have thrown
            # away, taken because the two courses could be aligned. That is a
            # judgement, so it is checked rather than trusted: fit the shape
            # again with those walks refused, and keep them only if what they
            # produce is no worse on the hairpin measure and no further from the
            # drawing. The corridors are usually right, which is where the
            # drift win comes from, but a handful of routes came out kinked
            # when every alignment was believed, and this is what stops them.
            aligned_fit = bool(align_used()) and can_refit and out_pts is not None
            if out_pts is not None:
                snapped += 1
            # Keep the pre-snap polyline alongside the stored one. Stops are
            # warped, not snapped, so projecting them onto a snapped shape asks
            # them to find themselves on a line that has moved out from under
            # them, by half a kilometre at the median. Where the offset rivals
            # the spacing between stops the monotone projection scrambles, and
            # the vehicle sprints between the stops it piles up. snap_coherent
            # displaces the densified polyline point by point, so the two agree
            # index for index and a stop's place on one is its place on the
            # other. snap_rail resamples, and falls back to projecting on the
            # stored shape; rail tracks the artwork closely enough not to care.
            base = np.array(densify(pts, 4.0), dtype=float)
            full = np.asarray(out_pts, dtype=float) if out_pts is not None else base
            if out_pts is not None and len(full) == len(base):
                # No cleanup is taken on faith: straightening one spike can
                # leave a sharper residual where it met a bend, and simplify()
                # can turn a helped dense path into a worse stored one. Every
                # candidate is scored on the *stored* geometry the animation
                # plays, by the measure path_check ranks on, and the best wins
                # with the snapper's own shape taking ties, so no shape comes
                # out worse than it went in. Each pass stands on the ballot
                # alone as well as combined, since one run unconditionally ahead
                # of another can rob it of a better answer.
                #
                # Scored on two measures. `spike_penalty` charges only turning
                # that doubles back inside 12 px, and the 61-point smoothing
                # makes an occluded stretch a smooth bulge with no sharp turn in
                # it, so on that alone `undetour` could never win a shape it
                # is the only fix for. The excursion is priced too, and the winner
                # minimises both. A candidate ranking worse than the snapper's
                # own shape on `spike_penalty` is thrown out before scoring, so
                # nothing buys a straighter line at the cost of a hairpin.
                full = settle(full, base, anc, line_ink)
                # An aligned walk is a corridor the length band would have
                # thrown away, taken because the two courses could be aligned
                # instead. That is a judgement, so it is checked rather than
                # trusted: fit the shape again with those walks refused, put
                # that through the same ballot, and keep the alignment only if
                # what ships is no worse on the hairpin measure and no further
                # from the drawing. The corridors are usually right, which is
                # where the drift comes from, but a handful of routes came out
                # kinked when every alignment was believed, and this is what
                # stops them, on the geometry that ships rather than on the one
                # the ballot was handed.
                if aligned_fit:
                    plain = resnap_without_alignment()
                    if plain is not None and len(plain) == len(base):
                        pf = settle(np.asarray(plain, float), base, anc, line_ink)
                        if (stored_penalty(full) > stored_penalty(pf)
                                or ink_offset(full, line_ink) > ink_offset(pf, line_ink) + 0.5):
                            full = pf
                            stats["align_refused"] += 1
                        else:
                            stats["align_kept"] += 1
            if len(full) == len(base) and os.environ.get("DETOUR_TRACE") == f"{feed}:{rid}":
                _o = np.hypot(*(full - base).T)
                _c = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(base, axis=0).T))])
                _st = max(1e-6, _c[-1] / max(1, len(_o) - 1))
                _w = int(min(len(_o) // 2 * 2 - 1, max(9, DETOUR_ARC / _st))) | 1
                _x = _o - ndi.median_filter(_o, size=_w, mode="nearest")
                _B = np.asarray(anc, dtype=float) if len(anc) else None
                print(f"  TRACE {feed}:{rid} sid={sid} n={len(_o)} arc={_c[-1]:.0f} "
                      f"medwin={_w} anchors={len(anc)} off p50={np.median(_o):.1f} "
                      f"max={_o.max():.1f} excess max={_x.max():.1f} "
                      f"runs={len(detour_runs(full, base, anc, line_ink))}")
                for _s in range(0, len(_o), max(1, len(_o) // 22)):
                    _e = min(len(_o), _s + max(1, len(_o) // 22))
                    _k = _s + int(np.argmax(_x[_s:_e]))
                    _bd = np.hypot(*(_B - full[_k]).T).min() if _B is not None else -1
                    print(f"    arc {_c[_k]:7.0f}  off {_o[_k]:6.1f}  exc {_x[_k]:6.1f}"
                          f"  badge {_bd:6.1f}  at ({full[_k][0]:.0f},{full[_k][1]:.0f})")
            if len(full) == len(base):
                for _lo, _hi, _pk in detour_runs(full, base, anc, line_ink):
                    _k = _lo + int(np.argmax(np.hypot(*(full - base).T)[_lo:_hi + 1]))
                    DETOUR_AUDIT.append((_pk, feed, rid or "?",
                                         int(full[_k][0]), int(full[_k][1])))
            # The ballot above picks between fits on how sharply they turn,
            # and a smoothed line reads differently enough there to change
            # which one ships, so it smooths after. An override's path is drawn
            # by hand, so it goes on after this rather than through it.
            # A centred line was averaged inside `centre_rail`, before it was
            # put on its stroke. Averaging it again would cut the inside of
            # each curve and pull its ends off the platforms.
            if out_pts is not None and not centred:
                full = unjitter(full, tree=line_ink)
            if (feed in AGENCY_SYMBOLS or feed == "lacounty") and len(full) == len(base):
                ink = symbol_ink(feed, rmeta[rid][0] if rid in rmeta else None)
                full = onto_strokes(full, pdf_ink([ink]), bus_ink_except(ink))
                own = pdf_ink([ink])
                cand = hmm_strokes(full, own)
                t_own = cKDTree(own)
                arc = lambda P: np.hypot(*np.diff(P, axis=0).T).sum()
                if (on_ink_share(cand, t_own) >= on_ink_share(full, t_own) + HMM_GAIN
                        and arc(cand) <= HMM_STRETCH * arc(full)):
                    full = cand
            override = OVERRIDE_PATHS.get(rkey)
            hand = None
            if feed in STROKE_MATCH and len(full) == len(base):
                full, base = match_stroke_network(
                    full, base, np.vstack([pdf_ink([*([LEGEND_INK[feed]] if feed in LEGEND_INK
                                                      else []), *STROKE_MATCH[feed]],
                                                   step=0.5), stroke_joins(feed)]),
                    SPUR_FITS.get(feed))
                hand = np.ones(len(full), bool)
            if feed == "calabasas" and len(full) == len(base):
                # The schematic connects branches by a longer loop than the
                # warp. Keep every drawn corner and its source correspondence.
                full, base = follow_stroke_network(
                    full, base, pdf_ink([LEGEND_INK[feed]], step=0.5))
                hand = np.ones(len(full), bool)
            drawn = None
            if override is not None and len(full) == len(base):
                hand = np.zeros(len(full), bool)
                drawn = np.zeros(len(full), bool)
                for spec in (override if isinstance(override, list) else [override]):
                    before = np.array(full, dtype=float)
                    full = np.asarray(apply_override(full, base, spec, sid), dtype=float)
                    moved = np.any(full != before, axis=1)
                    drawn |= moved
                    if spec.get("exact"):
                        hand |= moved
            seated = None
            if (feed in SEAT_FEEDS and seat_ink and len(full) == len(base)
                    and not (hand is not None and hand.all())):
                n0 = len(full)
                flags = np.c_[np.zeros(n0, bool) if hand is None else hand,
                              np.zeros(n0, bool) if drawn is None else drawn]
                full, base, flags = densify_pair(full, base, flags, SEAT_STEP)
                hand = flags[:, 0]
                full, seated = seat_on_strokes(full, seat_ink, skip=hand,
                                               drawn=flags[:, 1])
            if len(full) == len(base):
                stored, keep = simplify(full, mask=True)
                if hand is not None and hand.any():
                    keep |= simplify(full, tol=HAND_TOL, mask=True)[1] & hand
                if seated is not None and seated.any():
                    keep |= simplify(full, tol=SEAT_TOL, mask=True)[1] & seated
                stored = full[keep]
                cb = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(base, axis=0).T))])
                shape_param[(feed, sid)] = (base, cb, cb[keep])
            elif centred:
                stored = simplify(full, tol=RAIL_CENTRE_TOL)   # keep it on the stroke
            else:
                stored = simplify(full)
            shapes_raw[(feed, sid)] = stored
            p = tmp[sid]
            shape_ll[(feed, sid)] = [(q[1], q[2]) for q in p]
            shape_measures[(feed, sid)] = [q[3] for q in p]
        # Here rather than where the routes are registered: the badges are read
        # against the fitted shapes, which do not exist until now.
        split_route = {}                 # shape id -> the route it moved to
        for rid in [r for r in route_sids if route_key(feed, r) in SPLIT_LABELS]:
            base = route_idx.get((feed, rid))
            drawn = {s: shapes_raw[(feed, s)] for s in route_sids[rid]
                     if (feed, s) in shapes_raw}
            if base is None or len(drawn) < 2:
                continue
            label = routes[base]["n"]
            won = split_variants(SPLIT_LABELS[route_key(feed, rid)], drawn)
            moved = {s: t for s, t in won.items() if t and t != label}
            # every variant moving is one line under the other designation,
            # which is MAP_LABELS' question rather than the badges' answer
            if not moved or len(moved) == len(won):
                continue
            idx = {}
            for tok in sorted(set(moved.values())):
                # off the route's own entry, which carries the agency recolour
                idx[tok] = len(routes)
                routes.append(dict(routes[base], n=tok))
            split_route = {s: idx[t] for s, t in moved.items()}
            for k in range(n_before, len(trips_out)):
                ridx, pkey, times, dow, fixed = trips_out[k]
                if ridx == base and pkey[1] in split_route:
                    trips_out[k] = (split_route[pkey[1]], pkey, times, dow, fixed)
            print(f"  {feed} {label}: "
                  + ", ".join(f"{s}->{t}" for s, t in sorted(moved.items())))

        n_trips = len(trips_out) - n_before
        stats[feed] = n_trips
        picked = [d for d in days if d]
        print(f"{feed}: {n_trips} trips over {min(picked)}..{max(picked)} "
              f"({chained} chained, {snapped}/{len(warped)} shapes snapped, "
              f"{anchored} anchored)")

    # finalize shapes + cumulative dists (including stop-derived pseudo-shapes)
    shapes_out, cums, shape_index = [], [], {}

    def add_shape(key, pts):
        P = np.asarray(pts)
        seg = np.hypot(*np.diff(P, axis=0).T)
        shape_index[key] = len(shapes_out)
        cums.append(np.concatenate([[0], np.cumsum(seg)]))
        shapes_out.append([round(v, 1) for xy in P for v in xy])

    for key, pts in shapes_raw.items():
        add_shape(key, pts)

    native_shapes = len(shapes_out)

    def main_dist(key, si, px, source_u=None):
        """Distance along the stored shape of each map-px point.

        Where the snap displaced the warp point by point the two agree index
        for index, so a point is placed on the warp, which it was measured
        against, and carried over. Everything that has to speak about a
        position along a shape goes through here, because two callers using
        different rules is a mismatch that only shows up when the snap moves:
        the DTLA inset runs used to project onto the snapped shape while the
        stops carried over, and a shape shifting a few tens of px inside the
        call-out, where nothing is drawn and the geometry is the warp's own
        noise, was enough to put a stop outside its own run and drop a whole
        network out of the panel."""
        prm = shape_param.get(key)
        if prm is None:
            return project_stops(shapes_raw[key], cums[si], px)
        base, cb, cb_kept = prm
        if source_u is not None:
            ll = np.asarray(shape_ll[key])
            _, u = source_curve(ll)
            x, y = to_px(ll[:, 0], ll[:, 1])
            original = np.r_[0, np.cumsum(np.hypot(np.diff(x), np.diff(y)))]
            at = np.interp(source_u, u, original)
            if key in arc_moves:
                at = np.interp(at, *arc_moves[key])
            return np.interp(at - shape_start.get(key, 0), cb_kept, cums[si])
        return np.interp(project_stops(base, cb, px), cb_kept, cums[si])

    # DTLA inset: per-shape downtown runs in inset px, computed on demand
    shape_runs = {}                 # si -> runs or None

    def runs_for(key, si):
        if si not in shape_runs:
            ll = shape_ll.get(key)
            runs = None
            if ll is not None and TR_INSET is not None:
                cols, tol, toks = shape_isnap.get(key, (None, 0, set()))
                # The panel is snapped on the PDF's strokes inside it. It
                # letters its streets and prints its chips in the same olive,
                # sage and orange as the lines, so a mask read off the raster
                # holds all of that as well, and a run walks onto it. Every
                # Metro bus line is drawn there in one orange, the Rapid's red
                # ribbon running beside it on the same street. LADOT keeps the
                # dash style its livery picked on the main map, and an agency
                # with a legend ink snaps on that ink.
                # Metro rail keeps the pyramid mask of its own colour, which
                # has its badge chips cut out; see inset_tile_tree. Anything
                # else keeps the mask of the colour it was refined to.
                inks = [(ORANGE_INK, False)] if key[0] == "gtfs_bus" and cols \
                    else shape_iink.get(key)
                # The panel draws one railroad, a single stroke.
                tree = (inset_ink_tree(inks, 50 if key[0] == "metrolink" else 300)
                        if inks
                        else inset_tile_tree(cols) if cols and key[0] == "gtfs_rail"
                        else mask_tree(cols, tol, region="inset") if cols else None)
                # No badge anchors down here. They exist to pull a shape onto
                # its street where the warp is out by more than the streets are
                # apart, and the panel's is not: a chip is printed *beside* its
                # line, so anchoring on one now drags the line off the ink it
                # was already sitting on.
                runs = inset_runs(ll, tree,
                                  sole=key[0] == "gtfs_rail",
                                  centre=rail_centre_tree(shape_route.get(key),
                                                          region="inset")
                                  if key[0] == "gtfs_rail" else None,
                                  speckled=not inks,
                                  seat=inks if key[0] in SEAT_FEEDS else None,
                                  boxes=INSET_DIVERSIONS.get(
                                      (key[0], shape_route.get(key)), ()),
                                  overrides=[
                                      o for o in INSET_OVERRIDE_PATHS.get(
                                          (key[0], shape_route.get(key)), ())
                                      if key[1] in o.get("shape_ids", (key[1],))])
            shape_runs[si] = runs
        return shape_runs[si]

    patterns_out = []
    for feed, sid, stop_seq in patterns:
        spx = [stops_px[(feed, s)] for s in stop_seq]
        key = (feed, sid)
        if key not in shape_index:            # no shape in feed: polyline through stops
            # key per pattern: distinct stop sequences must not share one
            # pseudo-shape (all Metrolink lines once collided on an empty sid)
            key = (feed, sid, stop_seq)
            if key not in shape_index:
                if len(set(spx)) < 2:
                    patterns_out.append(None)
                    stats["skipped_no_shape"] += 1
                    continue
                shapes_raw[key] = spx
                shape_ll[key] = [stops_ll[(feed, s)] for s in stop_seq]
                add_shape(key, spx)
        si = shape_index[key]
        sll = np.array([stops_ll[(feed, s)] for s in stop_seq], dtype=float)
        u = measured_positions(shape_ll[key], shape_measures.get(key), sll,
                               pattern_measures.get((feed, sid, stop_seq)))
        if u is not None:
            stats["measured_patterns"] += 1
        if feed == "gtfs_rail":
            spx = platform_stops(shapes_raw[key], cums[si], spx,
                                 passes=loop_passes(shape_route.get(key), shapes_raw[key]))
            u = None
        d = main_dist(key, si, spx, u)
        entry = {"s": si, "d": [round(v) for v in d]}
        runs = runs_for(key, si)
        if runs:
            sx, sy = to_inset_px(sll[:, 0], sll[:, 1])
            if u is None:
                u = source_positions(shape_ll[key], sll)
            ir, idist = inset_stop_map(runs, u, list(zip(sx, sy)))
            entry["u"] = [round(float(v), 8) for v in u]
            entry["ir"] = ir
            entry["id"] = [round(v) for v in idist]
        patterns_out.append(entry)

    # Every trip of the week, once, with the weekdays it runs on as a bitmask
    # (bit 0 = Sunday) alongside; the client picks a day by filtering on it.
    # Rows identical in route, pattern and every time are merged, so a working
    # that keeps to one timetable all week carries several day bits instead of
    # costing several rows. Feeds give each day its own trip ids, and without
    # the merge the file would be most of seven whole timetables.
    trips_final, trip_days = [], []
    seen = {}

    def emit(row, dows):
        i = seen.setdefault(tuple(row), len(trips_final))
        if i == len(trips_final):
            trips_final.append(row)
            trip_days.append(0)
        trip_days[i] |= dows

    for ridx, pkey, times, dows, fixed in trips_out:
        pi = pattern_idx[pkey]
        if patterns_out[pi] is None:
            continue
        if not routes[ridx]["rail"]:
            repaired = repair_estimates(times, fixed, patterns_out[pi])
            stats["repaired_estimates"] += sum(a != b for a, b in zip(times, repaired))
            times = repaired
        t0 = times[0]
        deltas = [times[k] - times[k - 1] for k in range(1, len(times))]
        emit([ridx, pi, t0] + deltas, dows)
        if times[-1] > 86400:
            # The tail of a trip that crosses midnight belongs to the *next*
            # day: the vehicles running at 01:00 are yesterday's last workings.
            emit([ridx, pi, t0 - 86400] + deltas, (dows << 1 | dows >> 6) & 0x7F)
            stats["wrapped"] += 1

    # inset run geometry, only for shapes some pattern actually mapped onto
    used_si = {p["s"] for p in patterns_out if p and "ir" in p}
    insets_out = [None] * len(shapes_out)
    inset_ranges = [None] * len(shapes_out)
    for si in used_si:
        insets_out[si] = [[round(v, 1) for xy in r["pts"] for v in xy]
                          for r in shape_runs[si]]
        inset_ranges[si] = [[round(r["u0"], 8), round(r["u1"], 8)] for r in shape_runs[si]]
    stats["inset_shapes"] = len(used_si)

    out = {"date": TARGET.strftime("%Y%m%d"), "systems": systems,
           "routes": routes, "shapes": shapes_out,
           "patterns": patterns_out, "trips": trips_final,
           "tripDays": trip_days,
           "insets": insets_out, "insetRanges": inset_ranges, "insetRect": list(INSET_RECT)}
    out["_nativeShapes"] = native_shapes
    stats["routes"] = len(routes)
    stats["shapes"] = len(shapes_out)
    stats["patterns"] = len(patterns_out)
    stats["trips_total"] = len(trips_final)
    print(dict(stats))
    print("per weekday: " + ", ".join(
        f"{n} {sum(1 for m in trip_days if m >> i & 1)}" for i, n in enumerate(
            ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"])))
    if DETOUR_AUDIT:
        worst = sorted(DETOUR_AUDIT, reverse=True)
        print(f"detours: {len(worst)} on {len({(f, r) for _, f, r, _, _ in worst})} routes"
              f" (worst {worst[0][0]:.0f} px)")
        for pk, feed, rid, x, y in worst[:15]:
            print(f"  {pk:6.1f} px  {feed:<12} {rid:<8} at ({x},{y})")
        with open("scratch/detours.tsv", "w") as f:
            for pk, feed, rid, x, y in worst:
                f.write(f"{pk:.1f}\t{feed}\t{rid}\t{x}\t{y}\n")
    return out


def merge_schedules(parts):
    """Merge feed-local indices, keeping native shapes before stop-only shapes."""
    out = {"date": TARGET.strftime("%Y%m%d"), "systems": [], "routes": [],
           "shapes": [], "patterns": [], "trips": [], "tripDays": [],
           "insets": [], "insetRanges": [], "insetRect": list(INSET_RECT)}
    shape_maps = [{} for _ in parts]
    for native in (True, False):
        for part, mapping in zip(parts, shape_maps):
            cut = part["_nativeShapes"]
            indices = range(cut) if native else range(cut, len(part["shapes"]))
            for i in indices:
                mapping[i] = len(out["shapes"])
                out["shapes"].append(part["shapes"][i])
                out["insets"].append(part["insets"][i])
                out["insetRanges"].append(part["insetRanges"][i])
    for part, mapping in zip(parts, shape_maps):
        sy, ri, pi = len(out["systems"]), len(out["routes"]), len(out["patterns"])
        out["systems"].extend(part["systems"])
        out["routes"].extend(dict(r, sy=r["sy"] + sy) for r in part["routes"])
        out["patterns"].extend(dict(p, s=mapping[p["s"]]) if p else None
                               for p in part["patterns"])
        out["trips"].extend([t[0] + ri, t[1] + pi, *t[2:]] for t in part["trips"])
        out["tripDays"].extend(part["tripDays"])
    out["groups"] = [{"n": name, "sy": [i for i, sy in enumerate(out["systems"])
                                        if sy in {FEED_NAMES[f] for f in feeds}]}
                     for name, feeds in FILTER_GROUPS.items()]
    return out


def select_route(data, token):
    """A complete route subset, with compact route, pattern, and shape indices."""
    token = token.lower()
    routes = {i: None for i, r in enumerate(data["routes"])
              if token in {r["n"].lower(), r["id"].lower(),
                           r["id"].split("-")[0].lower()}}
    if not routes:
        raise ValueError(f"no route matching {token!r}")
    routes = {old: new for new, old in enumerate(routes)}
    trip_indices = [i for i, t in enumerate(data["trips"]) if t[0] in routes]
    used_patterns = {data["trips"][i][1] for i in trip_indices}
    pats = {old: new for new, old in enumerate(sorted(used_patterns))}
    shapes = {old: new for new, old in enumerate(sorted(
        {data["patterns"][i]["s"] for i in pats}))}
    return {**data, "routes": [data["routes"][i] for i in routes],
            "shapes": [data["shapes"][i] for i in shapes],
            "insets": [data["insets"][i] for i in shapes],
            "insetRanges": [data["insetRanges"][i] for i in shapes],
            "patterns": [dict(data["patterns"][i], s=shapes[data["patterns"][i]["s"]])
                         for i in pats],
            "trips": [[routes[data["trips"][i][0]], pats[data["trips"][i][1]],
                       *data["trips"][i][2:]] for i in trip_indices],
            "tripDays": [data["tripDays"][i] for i in trip_indices]}


def check_inputs(feeds):
    import fitz  # PDF support is required before any cache can be populated.
    required = [PDF, "map.png", "data/transform.json"]
    for feed in feeds:
        required += [f"{GTFS}/{feed}/{name}.txt"
                     for name in ("routes", "trips", "stops", "stop_times")]
        if not any(Path(f"{GTFS}/{feed}/{name}.txt").is_file()
                   for name in ("calendar", "calendar_dates")):
            raise ValueError(f"{feed}: missing calendar and calendar_dates")
    missing = [p for p in required if not Path(p).is_file()]
    if missing:
        raise ValueError("missing build inputs: " + ", ".join(missing))
    if TR_INSET is None:
        raise ValueError("missing inset transform; run scripts/georef_inset.py")


def main(argv=None):
    from build_cache import FeedCache, FEED_TABLES, atomic_json
    from schedule_check import validate
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--only", metavar="FEED[:ROUTE]", help="build a complete feed or route subset")
    ap.add_argument("-o", "--out", help="output JSON path")
    ap.add_argument("--no-cache", action="store_true", help="refit every requested feed")
    a = ap.parse_args(argv)
    feed, _, route = (a.only or "").partition(":")
    if a.only is not None and not feed:
        ap.error("--only requires a feed")
    if feed and feed not in FEEDS:
        ap.error(f"unknown feed {feed!r}")
    feeds = [feed] if feed else FEEDS
    output = a.out or (f"scratch/refit_{feed}.json" if feed else "schedule.json")
    if feed and Path(output).resolve() == Path("schedule.json").resolve():
        ap.error("--only cannot replace schedule.json; choose a subset output path")
    started = time.perf_counter()
    try:
        check_inputs(feeds)
        artwork = [PDF, "map.png", "data/transform.json"]
        for level in sorted({MASK_LEVEL, SPRITE_LEVEL}):
            tiles = sorted(Path(f"tiles/{level}").glob("*.webp"))
            if not tiles:
                raise ValueError(f"missing tiles/{level}")
            artwork.extend(tiles)
        settings = {"target": str(TARGET), "environment": {
            k: os.environ.get(k) for k in ("DETOUR_WEIGHT", "INK_QUANTILE",
                "TRACE_MIN", "TRACE_LO", "TRACE_HI", "TRACE_LIMIT", "ALIGN_SPACING", "ALIGN_DEG")}}
        cache = FeedCache("scratch/feed-cache", artwork,
                          ["scripts/build_data.py", "scripts/build_cache.py",
                           "scripts/georef.py", "scripts/georef_inset.py", "scripts/schedule_check.py",
                           "scripts/schedule_timing.py"],
                          settings, {name: globals()[name] for name in sorted(FEED_TABLES)})
        parts, manifest = [], {}
        for name in feeds:
            before = time.perf_counter()
            key = cache.key(name, Path(f"{GTFS}/{name}").glob("*.txt"))
            part = None if a.no_cache or os.environ.get("DETOUR_TRACE") else cache.read(name, key)
            hit = part is not None
            if hit:
                try:
                    validate(part)
                except (ValueError, KeyError, TypeError, IndexError):
                    part, hit = None, False
            if part is None:
                part = build_schedule([name])
                validate(part)
                cache.write(name, key, part)
            parts.append(part)
            elapsed = time.perf_counter() - before
            manifest[name] = {"key": key, "cached": hit, "seconds": round(elapsed, 3)}
            print(f"{name}: {'cached' if hit else 'fitted'} in {elapsed:.2f}s", flush=True)
        out = merge_schedules(parts)
        if route:
            out = select_route(out, route)
        validate(out)
        atomic_json(output, out)
        atomic_json("scratch/build-manifest.json", {**cache.shared, "feeds": manifest})
        print(f"built {output}: {len(out['shapes'])} shapes, {len(out['trips'])} trips "
              f"in {time.perf_counter() - started:.2f}s")
        return out
    except (ValueError, OSError, ImportError) as e:
        ap.exit(1, f"build failed: {e}\n")


if __name__ == "__main__":
    main()
