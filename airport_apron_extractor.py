#!/usr/bin/env python3
"""
airport_apron_extractor.py
==========================

Find an airport / airbase by name (or ICAO / IATA code) in OpenStreetMap and
produce an annotated image with the runway(s), apron(s), terminal(s),
hangar(s) and control tower highlighted, plus a measurement table
(area, length, width, runway heading, apron-to-tower distance, north arrow,
scale bar).

Free data sources (no API key):
  * Photon / Nominatim (OSM geocoders) - find the airport by name
  * Overpass API (OSM data)       - downloads aeroway features
  * Esri World Imagery / OSM tiles - basemap

Dependencies: Python 3.8+, requests, Pillow  (no GIS stack needed)

Usage examples:
  python airport_apron_extractor.py "Halim Perdanakusuma"
  python airport_apron_extractor.py WIHH --basemap osm --format jpg
  python airport_apron_extractor.py "Juanda" --list            # show candidates only
  python airport_apron_extractor.py "Juanda" --pick 2          # choose candidate #2
  python airport_apron_extractor.py WIII --tower=-6.1236,106.6531  # manual tower (use =)

IMPORTANT LIMITS
  * All geometry comes from OpenStreetMap volunteer mapping. "Apron area" is
    the gross mapped aeroway=apron polygon, NOT a surveyed or operationally
    usable area (stands, clearances, markings, restrictions are UNKNOWN).
  * Measurements use a local tangent-plane projection (WGS84 radii at the
    airport latitude); error is well below 0.1 % over airport-sized extents,
    but the OSM geometry itself may be off by metres to tens of metres.
  * Not for operational, flight-planning or certification use.
"""

import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests
from PIL import Image, ImageDraw, ImageFont

__version__ = "1.2.1"

USER_AGENT = f"airport-apron-extractor/{__version__} (study tool; python-requests)"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
PHOTON_URL = "https://photon.komoot.io/api/"
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
BASEMAPS = {
    "satellite": {
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        "max_zoom": 19,
        "credit": "Imagery: Esri, Maxar, Earthstar Geographics, GIS User Community",
    },
    "osm": {
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "max_zoom": 19,
        "credit": "Map tiles: (c) OpenStreetMap contributors",
    },
    "none": {"url": None, "max_zoom": 19, "credit": "No basemap"},
}

# Display style per feature kind: (fill RGBA, outline RGB, legend label)
STYLE = {
    "apron":    ((0, 200, 255, 95),  (0, 220, 255),  "Apron"),
    "runway":   ((255, 60, 60, 150), (255, 80, 80),  "Runway"),
    "terminal": ((255, 170, 0, 120), (255, 190, 40), "Terminal"),
    "hangar":   ((190, 90, 255, 120), (205, 120, 255), "Hangar"),
    "tower":    ((255, 255, 0, 230), (255, 255, 0),  "Control tower"),
    "taxiway":  ((255, 230, 90, 140), (255, 230, 90), "Taxiway (context)"),
    "helipad":  ((80, 255, 120, 120), (80, 255, 120), "Helipad"),
}
DEFAULT_RUNWAY_WIDTH_M = 45.0  # drawing only, when OSM has no width tag

SESSION = requests.Session()
SESSION.headers["User-Agent"] = USER_AGENT


LOG_SINK = None  # the GUI sets this to a callable(msg) to capture progress messages


def log(msg):
    if LOG_SINK is not None:
        LOG_SINK(msg)
    else:
        print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# Network
# --------------------------------------------------------------------------
OVERPASS_CACHE = {"dir": None, "max_age_s": 7 * 86400, "refresh": False}  # set by run()/main()
OVERPASS_ROUNDS = 3              # passes over all servers before giving up
OVERPASS_WAITS_S = (20, 45)      # pause before pass 2 and pass 3


def _read_cache(cpath):
    try:
        with open(cpath, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def overpass(query):
    """Run an Overpass query. Replies are cached on disk (default 7 days), so re-rendering
    the same airport with other display options needs no download. If every server fails,
    an older cached reply is used when there is one."""
    cpath = None
    if OVERPASS_CACHE["dir"]:
        cpath = os.path.join(OVERPASS_CACHE["dir"], hashlib.sha1(query.encode("utf-8")).hexdigest() + ".json")
        if (not OVERPASS_CACHE["refresh"] and os.path.exists(cpath)
                and time.time() - os.path.getmtime(cpath) < OVERPASS_CACHE["max_age_s"]):
            data = _read_cache(cpath)
            if data is not None:
                log("  (OSM data from local cache; use --refresh for a fresh download)")
                return data
    try:
        data = _overpass_download(query)
    except RuntimeError:
        stale = _read_cache(cpath) if cpath and os.path.exists(cpath) else None
        if stale is None:
            raise
        age_d = (time.time() - os.path.getmtime(cpath)) / 86400
        log(f"  Overpass servers unavailable - using cached OSM data from {age_d:.0f} day(s) ago.")
        return stale
    if cpath:
        try:
            os.makedirs(os.path.dirname(cpath), exist_ok=True)
            with open(cpath, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
        except OSError:
            pass
    return data


def _overpass_try(url, query):
    """One request. Returns (data, None) on success or (None, short reason) on failure."""
    try:
        r = SESSION.post(url, data={"data": query}, timeout=200)
    except requests.RequestException as e:
        return None, type(e).__name__
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    try:
        data = r.json()
    except ValueError:
        # Overpass reports some failures as an HTML page with status 200
        m = re.search(r"Error</strong>:\s*([^<]+)", r.text)
        return None, "server error: " + (m.group(1).strip()[:60] if m else "not JSON")
    remark = data.get("remark") or ""
    if "error" in remark.lower():
        # e.g. "runtime error: Query timed out" - the data would be incomplete
        return None, "server error: " + remark.strip()[:60]
    return data, None


def _overpass_download(query):
    errors = {}
    for rnd in range(OVERPASS_ROUNDS):
        if rnd:
            wait = OVERPASS_WAITS_S[min(rnd - 1, len(OVERPASS_WAITS_S) - 1)]
            log(f"  All Overpass servers busy; retrying in {wait} s (attempt {rnd + 1}/{OVERPASS_ROUNDS}) ...")
            time.sleep(wait)
        for url in list(OVERPASS_URLS):
            data, why = _overpass_try(url, query)
            if data is not None:
                if OVERPASS_URLS[0] != url:  # try the server that answered first next time
                    OVERPASS_URLS.remove(url)
                    OVERPASS_URLS.insert(0, url)
                return data
            errors[url] = why
            log(f"  {url.split('/')[2]}: {why}")
    detail = "; ".join(f"{u.split('/')[2]}: {m}" for u, m in errors.items())
    raise RuntimeError(f"All Overpass servers failed after {OVERPASS_ROUNDS} attempts ({detail}). "
                       "The free servers are overloaded or down - try again later.")


def element_name(tags):
    return tags.get("name:en") or tags.get("name") or tags.get("official_name") or ""


def find_candidates(query, limit=10):
    """Return a list of aerodrome candidates: dicts with osm_type, osm_id, name, lat, lon, label."""
    q = query.strip()
    cands = []

    # 1) ICAO (4 letters) / IATA (3 letters) code lookup directly in OSM
    code_key = None
    if re.fullmatch(r"[A-Za-z0-9]{4}", q):
        code_key = "icao"
    elif re.fullmatch(r"[A-Za-z]{3}", q):
        code_key = "iata"
    if code_key:
        data = overpass(
            f'[out:json][timeout:60];nwr["aeroway"="aerodrome"]["{code_key}"="{q.upper()}"];out center tags;'
        )
        for el in data.get("elements", []):
            c = el.get("center") or {"lat": el.get("lat"), "lon": el.get("lon")}
            t = el.get("tags", {})
            cands.append({
                "osm_type": el["type"], "osm_id": el["id"], "name": element_name(t),
                "lat": c["lat"], "lon": c["lon"],
                "label": f'{element_name(t)} [{t.get("icao", "-")}/{t.get("iata", "-")}]',
            })
        if cands:
            return cands

    # 2) Name search with Photon (aerodromes only)
    cands = photon_candidates(q, limit)
    if cands:
        return cands

    # 3) Fallback: name search with Nominatim, keep aerodromes only
    for qq in (q, q + " airport"):
        r = SESSION.get(NOMINATIM_URL, params={"q": qq, "format": "jsonv2", "limit": 20,
                                               "extratags": 1}, timeout=60)
        r.raise_for_status()
        for res in r.json():
            if res.get("category") == "aeroway" and res.get("type") in ("aerodrome", "airstrip"):
                key = (res["osm_type"], int(res["osm_id"]))
                if any((c["osm_type"], c["osm_id"]) == key for c in cands):
                    continue
                cands.append({
                    "osm_type": res["osm_type"], "osm_id": int(res["osm_id"]),
                    "name": res.get("name") or res.get("display_name", "").split(",")[0],
                    "lat": float(res["lat"]), "lon": float(res["lon"]),
                    "label": res.get("display_name", ""),
                })
        if cands:
            break
        time.sleep(1.1)  # Nominatim usage policy: max 1 request / second

    return cands[:limit]


GENERIC_WORDS = r"\b(airport|airbase|air base|airfield|aerodrome|bandara|bandar udara|lanud|pangkalan udara|" \
                r"international|internasional|afb|ab)\b"


def photon_candidates(q, limit=10):
    """Photon (komoot) geocoder, filtered to aeroway=aerodrome. Fuzzy and not crowded out by roads."""
    out = []
    tries = [q]
    stripped = re.sub(GENERIC_WORDS, " ", q, flags=re.I).strip()
    if stripped and stripped.lower() != q.lower():
        tries.append(stripped)
    tmap = {"N": "node", "W": "way", "R": "relation"}
    for qq in tries:
        try:
            r = SESSION.get(PHOTON_URL, params={"q": qq, "osm_tag": "aeroway:aerodrome", "limit": limit}, timeout=60)
            r.raise_for_status()
            feats = r.json().get("features", [])
        except (requests.RequestException, ValueError) as e:
            log(f"  Photon search failed: {e}")
            return out
        for f in feats:
            p = f.get("properties", {})
            lon, lat = f["geometry"]["coordinates"]
            place = ", ".join(x for x in [p.get("city") or p.get("county") or p.get("state"), p.get("country")] if x)
            out.append({"osm_type": tmap.get(p.get("osm_type"), "node"), "osm_id": int(p["osm_id"]),
                        "name": p.get("name", ""), "lat": lat, "lon": lon,
                        "label": f'{p.get("name", "")} - {place}'})
        if out:
            break
    return out


# --------------------------------------------------------------------------
# Geometry helpers (local metric plane, x = east, y = north, metres)
# --------------------------------------------------------------------------
class LocalProj:
    """Local tangent-plane projection using WGS84 radii of curvature at lat0."""

    def __init__(self, lat0, lon0):
        a, f = 6378137.0, 1 / 298.257223563
        e2 = f * (2 - f)
        s = math.sin(math.radians(lat0))
        w = 1 - e2 * s * s
        n_rad = a / math.sqrt(w)                 # prime vertical radius
        m_rad = a * (1 - e2) / (w ** 1.5)        # meridional radius
        self.lat0, self.lon0 = lat0, lon0
        self.kx = n_rad * math.cos(math.radians(lat0)) * math.pi / 180
        self.ky = m_rad * math.pi / 180

    def fwd(self, lon, lat):
        return ((lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky)

    def inv(self, x, y):
        return (self.lon0 + x / self.kx, self.lat0 + y / self.ky)


def ring_signed_area(pts):
    s = 0.0
    for i in range(len(pts) - 1):
        x1, y1 = pts[i]
        x2, y2 = pts[i + 1]
        s += x1 * y2 - x2 * y1
    return s / 2.0


def ring_centroid(pts):
    a = ring_signed_area(pts)
    if abs(a) < 1e-9:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return sum(xs) / len(xs), sum(ys) / len(ys), 0.0
    cx = cy = 0.0
    for i in range(len(pts) - 1):
        x1, y1 = pts[i]
        x2, y2 = pts[i + 1]
        cr = x1 * y2 - x2 * y1
        cx += (x1 + x2) * cr
        cy += (y1 + y2) * cr
    return cx / (6 * a), cy / (6 * a), a


def polygon_area_centroid(outers, inners):
    tot = sx = sy = 0.0
    for ring, sign in [(r, 1) for r in outers] + [(r, -1) for r in inners]:
        cx, cy, a = ring_centroid(ring)
        a = abs(a) * sign
        tot += a
        sx += cx * a
        sy += cy * a
    if abs(tot) < 1e-9:
        pts = [p for r in outers for p in r]
        return 0.0, (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
    return tot, (sx / tot, sy / tot)


def convex_hull(points):
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def min_area_rect(points):
    """Minimum-area bounding rectangle. Returns (length, width, bearing_of_long_side_deg)."""
    hull = convex_hull(points)
    if len(hull) < 3:
        if len(hull) == 2:
            (x1, y1), (x2, y2) = hull
            return math.hypot(x2 - x1, y2 - y1), 0.0, math.degrees(math.atan2(x2 - x1, y2 - y1)) % 180
        return 0.0, 0.0, 0.0
    best = None
    for i in range(len(hull)):
        x1, y1 = hull[i]
        x2, y2 = hull[(i + 1) % len(hull)]
        ang = math.atan2(y2 - y1, x2 - x1)
        c, s = math.cos(-ang), math.sin(-ang)
        rx = [p[0] * c - p[1] * s for p in hull]
        ry = [p[0] * s + p[1] * c for p in hull]
        w, h = max(rx) - min(rx), max(ry) - min(ry)
        if best is None or w * h < best[0]:
            best = (w * h, w, h, ang)
    _, w, h, ang = best
    if w >= h:
        length, width, dir_ang = w, h, ang
    else:
        length, width, dir_ang = h, w, ang + math.pi / 2
    dx, dy = math.cos(dir_ang), math.sin(dir_ang)
    bearing = math.degrees(math.atan2(dx, dy)) % 180  # 0..180, true north based
    return length, width, bearing


def polyline_length(pts):
    return sum(math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1))


def point_seg_dist(p, a, b):
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    t = 0.0 if L2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def point_in_rings(p, rings):
    """Even-odd rule over all rings (outer + inner)."""
    x, y = p
    inside = False
    for ring in rings:
        for i in range(len(ring) - 1):
            x1, y1 = ring[i]
            x2, y2 = ring[i + 1]
            if (y1 > y) != (y2 > y):
                xi = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
                if xi > x:
                    inside = not inside
    return inside


def assemble_rings(segments):
    """Join open way segments (lists of (lon,lat)) into closed rings."""
    segs = [list(s) for s in segments if len(s) >= 2]
    rings = []
    while segs:
        ring = segs.pop(0)
        progressed = True
        while ring[0] != ring[-1] and progressed:
            progressed = False
            for i, s in enumerate(segs):
                if s[0] == ring[-1]:
                    ring = ring + s[1:]
                elif s[-1] == ring[-1]:
                    ring = ring + s[::-1][1:]
                elif s[-1] == ring[0]:
                    ring = s[:-1] + ring
                elif s[0] == ring[0]:
                    ring = s[::-1][:-1] + ring
                else:
                    continue
                segs.pop(i)
                progressed = True
                break
        if len(ring) >= 3:
            if ring[0] != ring[-1]:
                ring = ring + [ring[0]]
            if len(ring) >= 4:
                rings.append(ring)
    return rings


def bearing_deg(p, q):
    return math.degrees(math.atan2(q[0] - p[0], q[1] - p[1])) % 360


# --------------------------------------------------------------------------
# OSM -> features
# --------------------------------------------------------------------------
POLY_KINDS = {"apron", "terminal", "hangar", "tower", "helipad"}


def classify(tags):
    a = tags.get("aeroway", "")
    b = tags.get("building", "")
    if a == "runway":
        return "runway"
    if a == "apron":
        return "apron"
    if a in ("control_tower", "tower") or b == "control_tower" or (
            tags.get("man_made") == "tower" and re.search(r"airport|control", tags.get("tower:type", ""))):
        return "tower"
    if a == "terminal" or b == "terminal":
        return "terminal"
    if a == "hangar" or b == "hangar":
        return "hangar"
    if a == "taxiway":
        return "taxiway"
    if a == "helipad":
        return "helipad"
    return None


def element_geometry(el, force_area=False):
    """Return (geom_type, data) with lon/lat coords. data: point (lon,lat) | line [..] | (outers, inners)."""
    t = el["type"]
    tags = el.get("tags", {})
    if t == "node":
        return "point", (el["lon"], el["lat"])
    if t == "way":
        pts = [(g["lon"], g["lat"]) for g in el.get("geometry", []) if g]
        if len(pts) < 2:
            return None, None
        closed = pts[0] == pts[-1] and len(pts) >= 4
        kind = classify(tags)
        is_area = closed and (force_area or kind in POLY_KINDS or tags.get("area") == "yes" or "building" in tags)
        if kind in ("runway", "taxiway") and tags.get("area") != "yes":
            is_area = False
        return ("polygon", ([pts], [])) if is_area else ("line", pts)
    if t == "relation":
        outer_segs, inner_segs = [], []
        for m in el.get("members", []):
            if m.get("type") != "way" or not m.get("geometry"):
                continue
            seg = [(g["lon"], g["lat"]) for g in m["geometry"] if g]
            (inner_segs if m.get("role") == "inner" else outer_segs).append(seg)
        outers = assemble_rings(outer_segs)
        if not outers:
            return None, None
        return "polygon", (outers, assemble_rings(inner_segs))
    return None, None


def fetch_aerodrome(cand):
    data = overpass(f"[out:json][timeout:90];{cand['osm_type']}(id:{cand['osm_id']});out geom;")
    els = data.get("elements", [])
    if not els:
        raise RuntimeError("Aerodrome element not returned by Overpass.")
    el = els[0]
    gtype, geom = element_geometry(el, force_area=True)
    return el, gtype, geom


def fetch_features(s, w, n, e):
    bb = f"{s:.7f},{w:.7f},{n:.7f},{e:.7f}"
    q = f"""[out:json][timeout:180];
(
  nwr["aeroway"~"^(runway|apron|terminal|hangar|control_tower|tower|taxiway|helipad)$"]({bb});
  nwr["building"~"^(hangar|terminal|control_tower)$"]({bb});
  nwr["man_made"="tower"]["tower:type"~"airport|control"]({bb});
);
out geom;"""
    return overpass(q).get("elements", [])


def parse_width(tags):
    v = tags.get("width")
    if not v:
        return None
    m = re.match(r"\s*([0-9]+(?:\.[0-9]+)?)\s*(m|ft|')?", v)
    if not m:
        return None
    val = float(m.group(1))
    if m.group(2) in ("ft", "'"):
        val *= 0.3048
    return val


# --------------------------------------------------------------------------
# Main processing
# --------------------------------------------------------------------------
def build_features(elements, proj, clip_rings_ll):
    feats = []
    seen = set()
    for el in elements:
        key = (el["type"], el["id"])
        if key in seen:
            continue
        seen.add(key)
        tags = el.get("tags", {})
        kind = classify(tags)
        if not kind:
            continue
        gtype, geom = element_geometry(el)
        if gtype is None:
            continue
        # vertices in lon/lat for clipping
        if gtype == "point":
            verts = [geom]
        elif gtype == "line":
            verts = geom
        else:
            verts = [p for r in geom[0] for p in r]
        if clip_rings_ll and not any(point_in_rings(v, clip_rings_ll) for v in verts):
            continue
        f = {"kind": kind, "osm": f"{el['type']}/{el['id']}", "tags": tags, "gtype": gtype,
             "name": element_name(tags), "ref": tags.get("ref", "")}
        if gtype == "point":
            f["ll"] = geom
            f["xy"] = proj.fwd(*geom)
        elif gtype == "line":
            f["ll"] = geom
            f["xy"] = [proj.fwd(*p) for p in geom]
        else:
            outers, inners = geom
            f["ll"] = (outers, inners)
            f["xy"] = ([[proj.fwd(*p) for p in r] for r in outers], [[proj.fwd(*p) for p in r] for r in inners])
        measure(f, proj)
        feats.append(f)
    return feats


def measure(f, proj):
    m = {}
    tags = f["tags"]
    if f["gtype"] == "point":
        m["centroid_xy"] = f["xy"]
    elif f["gtype"] == "line":
        pts = f["xy"]
        m["length_m"] = polyline_length(pts)
        w = parse_width(tags)
        m["width_m"] = w
        m["width_source"] = "OSM width tag" if w else "not in OSM"
        h = bearing_deg(pts[0], pts[-1])
        m["heading_true_deg"] = h
        mid = pts[len(pts) // 2] if len(pts) > 2 else ((pts[0][0] + pts[-1][0]) / 2, (pts[0][1] + pts[-1][1]) / 2)
        m["centroid_xy"] = mid
        m["area_m2"] = m["length_m"] * w if w else None
        m["area_source"] = "length x OSM width" if w else None
    else:
        outers, inners = f["xy"]
        area, c = polygon_area_centroid(outers, inners)
        m["area_m2"] = abs(area)
        m["area_source"] = "polygon"
        m["centroid_xy"] = c
        L, W, brg = min_area_rect([p for r in outers for p in r])
        m["length_m"], m["width_m"], m["heading_true_deg"] = L, W, brg
        m["width_source"] = "min. bounding rectangle"
        m["perimeter_m"] = sum(polyline_length(r) for r in outers)
    lon, lat = proj.inv(*m["centroid_xy"])
    m["centroid_lat"], m["centroid_lon"] = lat, lon
    f["m"] = m


def assign_ids(feats):
    prefix = {"apron": "A", "runway": "R", "terminal": "T", "hangar": "H", "tower": "TWR",
              "taxiway": "TW", "helipad": "HP"}
    for kind, pre in prefix.items():
        group = [f for f in feats if f["kind"] == kind]
        group.sort(key=lambda f: -(f["m"].get("area_m2") or f["m"].get("length_m") or 0))
        for i, f in enumerate(group, 1):
            f["id"] = f"{pre}{i}"
    feats.sort(key=lambda f: (f["kind"], int(re.sub(r"\D", "", f["id"]) or 0)))


def tower_distances(feats, towers_xy):
    """towers_xy: list of (label, (x,y)). Adds distance to nearest tower for aprons (and others)."""
    if not towers_xy:
        return
    for f in feats:
        if f["kind"] == "tower":
            continue
        c = f["m"]["centroid_xy"]
        best = min(towers_xy, key=lambda t: math.hypot(c[0] - t[1][0], c[1] - t[1][1]))
        tl, txy = best
        f["m"]["tower_ref"] = tl
        f["m"]["dist_tower_centroid_m"] = math.hypot(c[0] - txy[0], c[1] - txy[1])
        f["m"]["bearing_from_tower_deg"] = bearing_deg(txy, c)
        if f["gtype"] == "polygon":
            outers, inners = f["xy"]
            if point_in_rings(txy, outers + inners):
                f["m"]["dist_tower_edge_m"] = 0.0
            else:
                f["m"]["dist_tower_edge_m"] = min(point_seg_dist(txy, r[i], r[i + 1])
                                                  for r in outers + inners for i in range(len(r) - 1))
        elif f["gtype"] == "line":
            pts = f["xy"]
            f["m"]["dist_tower_edge_m"] = min(point_seg_dist(txy, pts[i], pts[i + 1]) for i in range(len(pts) - 1))


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------
def lonlat_to_px(lon, lat, z):
    n = 256.0 * (2 ** z)
    lat = max(min(lat, 85.05112878), -85.05112878)
    s = math.sin(math.radians(lat))
    return (lon + 180.0) / 360.0 * n, (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * n


def load_font(size, bold=False):
    names = (["arialbd.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"] if bold
             else ["arial.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"])
    for nm in names:
        try:
            return ImageFont.truetype(nm, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def fetch_tile(basemap, z, x, y, cache_dir):
    bm = BASEMAPS[basemap]
    path = os.path.join(cache_dir, basemap, str(z), str(x), f"{y}.tile")
    if os.path.exists(path):
        try:
            return Image.open(path).convert("RGB")
        except OSError:
            pass
    url = bm["url"].format(z=z, x=x, y=y)
    try:
        r = SESSION.get(url, timeout=30)
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(r.content)
        return img
    except Exception as e:  # noqa: BLE001 - keep going with a blank tile
        log(f"  tile {z}/{x}/{y} failed: {e}")
        return Image.new("RGB", (256, 256), (60, 60, 60))


def choose_zoom(w_ll, s_ll, e_ll, n_ll, target_px, max_zoom, max_tiles):
    x0, y1 = lonlat_to_px(w_ll, s_ll, 0)
    x1, y0 = lonlat_to_px(e_ll, n_ll, 0)
    span0 = max(x1 - x0, y1 - y0, 1e-9)
    z = int(math.floor(math.log2(target_px / span0)))
    z = max(1, min(z, max_zoom))
    while z > 1:
        ax0, ay1 = lonlat_to_px(w_ll, s_ll, z)
        ax1, ay0 = lonlat_to_px(e_ll, n_ll, z)
        ntiles = (int(ax1 // 256) - int(ax0 // 256) + 1) * (int(ay1 // 256) - int(ay0 // 256) + 1)
        if ntiles <= max_tiles:
            break
        z -= 1
    return z


def nice_scale_length(max_m):
    exp = 10 ** math.floor(math.log10(max_m))
    for mult in (5, 2, 1):
        if mult * exp <= max_m:
            return mult * exp
    return exp


def dashed_line(draw, p, q, fill, width, dash=16, gap=10):
    L = math.hypot(q[0] - p[0], q[1] - p[1])
    if L == 0:
        return
    ux, uy = (q[0] - p[0]) / L, (q[1] - p[1]) / L
    d = 0.0
    while d < L:
        e = min(d + dash, L)
        draw.line([(p[0] + ux * d, p[1] + uy * d), (p[0] + ux * e, p[1] + uy * e)], fill=fill, width=width)
        d = e + gap


def fmt_m(v, unit="m"):
    if v is None:
        return "n/a"
    return f"{v:,.0f} {unit}"


def render(airport, feats, towers, bounds_ll, args, out_png, ad_rings_ll):
    w_ll, s_ll, e_ll, n_ll = bounds_ll
    bm = BASEMAPS[args.basemap]
    z = choose_zoom(w_ll, s_ll, e_ll, n_ll, args.size, bm["max_zoom"], args.max_tiles)
    gx0, gy1 = lonlat_to_px(w_ll, s_ll, z)
    gx1, gy0 = lonlat_to_px(e_ll, n_ll, z)
    tx0, tx1, ty0, ty1 = int(gx0 // 256), int(gx1 // 256), int(gy0 // 256), int(gy1 // 256)
    log(f"Basemap: {args.basemap}, zoom {z}, {(tx1 - tx0 + 1) * (ty1 - ty0 + 1)} tiles")

    mosaic = Image.new("RGB", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256), (45, 48, 52))
    if bm["url"]:
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                mosaic.paste(fetch_tile(args.basemap, z, tx, ty, args.cache_dir), ((tx - tx0) * 256, (ty - ty0) * 256))
                if args.basemap == "osm":
                    time.sleep(0.05)
    ox, oy = gx0 - tx0 * 256, gy0 - ty0 * 256
    base = mosaic.crop((int(ox), int(oy), int(ox + gx1 - gx0), int(oy + gy1 - gy0)))
    base = Image.blend(base, Image.new("RGB", base.size, (0, 0, 0)), 0.30).convert("RGBA")
    W, H = base.size

    def P(lon, lat):
        x, y = lonlat_to_px(lon, lat, z)
        return (x - gx0, y - gy0)

    center_lat = (s_ll + n_ll) / 2
    mpp = 156543.03392 * math.cos(math.radians(center_lat)) / (2 ** z)  # metres per pixel

    f_lbl = load_font(max(14, int(W / 95)), bold=True)
    f_sm = load_font(max(12, int(W / 130)), bold=True)

    simple = not args.full

    # Aerodrome boundary (full mode only)
    if not simple:
        ov = Image.new("RGBA", base.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        for ring in ad_rings_ll or []:
            pts = [P(*p) for p in ring]
            for i in range(len(pts) - 1):
                dashed_line(d, pts[i], pts[i + 1], (255, 255, 255, 140), 2, 10, 8)
        base = Image.alpha_composite(base, ov)

    order = (["apron", "runway", "tower"] if simple
             else ["apron", "taxiway", "runway", "helipad", "terminal", "hangar", "tower"])
    for kind in order:
        if kind == "taxiway" and args.no_taxiways:
            continue
        fill, outline, _ = STYLE[kind]
        ov = Image.new("RGBA", base.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        for f in [f for f in feats if f["kind"] == kind]:
            if f["gtype"] == "polygon":
                outers, inners = f["ll"]
                for r in outers:
                    d.polygon([P(*p) for p in r], fill=fill)
                for r in inners:
                    d.polygon([P(*p) for p in r], fill=(0, 0, 0, 0))
                for r in outers + inners:
                    d.line([P(*p) for p in r], fill=outline + (255,), width=3 if kind != "hangar" else 2)
            elif f["gtype"] == "line":
                if kind == "runway":
                    wm = f["m"]["width_m"] or DEFAULT_RUNWAY_WIDTH_M
                    lw = max(4, int(round(wm / mpp)))
                    d.line([P(*p) for p in f["ll"]], fill=fill, width=lw, joint="curve")
                    d.line([P(*p) for p in f["ll"]], fill=(255, 255, 255, 220), width=max(1, lw // 12))
                elif kind == "taxiway":
                    wm = parse_width(f["tags"]) or 0
                    lw = max(2, int(round(wm / mpp))) if wm else 2
                    d.line([P(*p) for p in f["ll"]], fill=fill, width=lw, joint="curve")
                else:
                    d.line([P(*p) for p in f["ll"]], fill=outline + (255,), width=3)
        base = Image.alpha_composite(base, ov)

    d = ImageDraw.Draw(base)

    # Tower-to-apron distance lines (full mode only)
    if towers and not simple:
        for f in [f for f in feats if f["kind"] == "apron"]:
            tl, txy, tll = min(((t[0], t[1], t[2]) for t in towers),
                               key=lambda t: math.hypot(f["m"]["centroid_xy"][0] - t[1][0],
                                                        f["m"]["centroid_xy"][1] - t[1][1]))
            p = P(*tll)
            q = P(f["m"]["centroid_lon"], f["m"]["centroid_lat"])
            dashed_line(d, p, q, (255, 255, 0, 255), 3)
            mx, my = (p[0] + q[0]) / 2, (p[1] + q[1]) / 2
            d.text((mx, my), f'{f["m"]["dist_tower_centroid_m"]:,.0f} m', font=f_sm, fill=(255, 255, 0),
                   anchor="mm", stroke_width=3, stroke_fill=(0, 0, 0))

    # Tower markers
    for tl, txy, tll in towers:
        x, y = P(*tll)
        r = max(9, int(W / 150))
        d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 0), outline=(0, 0, 0), width=3)
        d.text((x, y - r - 4), tl, font=f_lbl, fill=(255, 255, 0), anchor="mb", stroke_width=3, stroke_fill=(0, 0, 0))

    # Labels
    for f in feats:
        if f["kind"] in ("tower", "taxiway") or f["kind"] not in order:
            continue
        if f["kind"] == "hangar" and args.no_hangar_labels:
            continue
        x, y = P(f["m"]["centroid_lon"], f["m"]["centroid_lat"])
        lab = f["id"]
        if f["kind"] == "runway" and f["ref"]:
            lab = f["ref"] if simple else f'{f["id"]} {f["ref"]}'
        font = f_sm if f["kind"] == "hangar" else f_lbl
        d.text((x, y), lab, font=font, fill=STYLE[f["kind"]][1], anchor="mm", stroke_width=3, stroke_fill=(0, 0, 0))

    # North arrow (Web Mercator: grid north == true north, up)
    na = max(40, int(W / 22))
    cx, cy = W - na - 20, na + 25
    d.ellipse([cx - na * 0.75, cy - na * 0.15, cx + na * 0.75, cy + na * 1.35], fill=(0, 0, 0, 160))
    d.polygon([(cx, cy), (cx - na * 0.35, cy + na), (cx, cy + na * 0.75)], fill=(255, 255, 255))
    d.polygon([(cx, cy), (cx + na * 0.35, cy + na), (cx, cy + na * 0.75)], fill=(160, 160, 160))
    d.text((cx, cy - 4), "N", font=load_font(int(na * 0.55), True), fill=(255, 255, 255), anchor="mb",
           stroke_width=3, stroke_fill=(0, 0, 0))

    # Scale bar
    bar_m = nice_scale_length(W * 0.25 * mpp)
    bar_px = bar_m / mpp
    x0s, y0s = 25, H - 35
    d.rectangle([x0s - 10, y0s - 38, x0s + bar_px + 90, y0s + 20], fill=(0, 0, 0, 170))
    for i in range(4):
        seg = bar_px / 4
        d.rectangle([x0s + i * seg, y0s, x0s + (i + 1) * seg, y0s + 10],
                    fill=(255, 255, 255) if i % 2 == 0 else (0, 0, 0), outline=(255, 255, 255))
    lab = f"{bar_m / 1000:g} km" if bar_m >= 1000 else f"{bar_m:g} m"
    d.text((x0s, y0s - 6), "0", font=f_sm, fill=(255, 255, 255), anchor="lb")
    d.text((x0s + bar_px, y0s - 6), lab, font=f_sm, fill=(255, 255, 255), anchor="mb")

    if args.no_panel:
        # Map only. Data/imagery credit stays on the image (ODbL and Esri terms require it).
        f_cr = load_font(max(12, int(W / 160)))
        credit = "(c) OpenStreetMap contributors, ODbL"
        if bm["url"]:
            credit += "  |  " + bm["credit"].split(",")[0]
        credit += "  |  Not surveyed. Not for ops use."
        bb = d.textbbox((0, 0), credit, font=f_cr)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        light = args.theme == "light"
        d.rectangle([W - tw - 22, H - th - 18, W, H],
                    fill=(255, 255, 255, 200) if light else (0, 0, 0, 170))
        d.text((W - 11, H - 9), credit, font=f_cr, fill=(30, 30, 30) if light else (230, 230, 230), anchor="rb")
        out = base.convert("RGB")
        if args.format == "jpg":
            out.save(out_png, quality=92)
        else:
            out.save(out_png, optimize=True)
        return z, mpp

    # ---------------- side panel ----------------
    PW = 520 if simple else 760
    f_t = load_font(30, True)
    f_h = load_font(21, True)
    f_b = load_font(16)
    f_bb = load_font(16, True)
    f_s = load_font(13)
    lines = []  # (kind, payload)

    def add(text, font=f_b, color=(230, 230, 230), gap=4):
        lines.append(("text", text, font, color, gap))

    def table(headers, rows, cols, color=(230, 230, 230)):
        lines.append(("row", headers, cols, f_bb, (255, 255, 255)))
        for r in rows:
            lines.append(("row", r, cols, f_b, color))
        lines.append(("space", 8))

    tg = airport["tags"]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if simple:
        legend_kinds = ["runway", "apron", "tower"]
        add(airport["name"] or "Unnamed aerodrome", f_h, (255, 255, 255), 2)
        codes = " / ".join(x for x in [tg.get("icao", ""), tg.get("iata", "")] if x)
        if codes:
            add(codes, f_bb)
        lines.append(("space", 8))
        lines.append(("legend",))
        lines.append(("space", 10))

        rw = [f for f in feats if f["kind"] == "runway"]
        add("RUNWAY", f_h, STYLE["runway"][1], 4)
        if rw:
            rows = []
            for f in rw:
                h = f["m"]["heading_true_deg"]
                rows.append([f["ref"] or f["id"], fmt_m(f["m"].get("length_m")),
                             f"{h % 360:03.0f}° / {(h + 180) % 360:03.0f}°"])
            table(["Runway", "Length", "Heading (true)"], rows, [0, 130, 270])
        else:
            add("Not mapped in OSM", f_b, (255, 150, 150))

        ap = [f for f in feats if f["kind"] == "apron"]
        add("APRON", f_h, STYLE["apron"][1], 4)
        if ap:
            rows = [[f["id"], f'{f["m"]["area_m2"]:,.0f} m²'] for f in ap[:args.max_rows]]
            table(["Apron", "Area"], rows, [0, 130])
            if len(ap) > args.max_rows:
                rest = sum(f["m"]["area_m2"] for f in ap[args.max_rows:])
                add(f"+{len(ap) - args.max_rows} smaller aprons: {rest:,.0f} m²", f_s)
            tot = sum(f["m"]["area_m2"] for f in ap)
            add(f"Total: {tot:,.0f} m²  ({tot / 1e4:,.2f} ha)", f_bb, (255, 255, 255), 8)
        else:
            add("Not mapped in OSM", f_b, (255, 150, 150))

        add("TOWER", f_h, STYLE["tower"][1], 4)
        if towers:
            for tl, txy, tll in towers:
                add(f"{tl}: {tll[1]:.5f}, {tll[0]:.5f}", f_b)
        else:
            add("Not mapped in OSM", f_b, (255, 150, 150))
            add("(add with --tower=LAT,LON)", f_s, (200, 200, 200))
        lines.append(("space", 14))
        for t in ["(c) OpenStreetMap contributors, ODbL",
                  bm["credit"].split(",")[0],
                  f"{now}. From OSM, not surveyed.",
                  "Gross mapped apron area. Not for ops use."]:
            add(t, f_s, (170, 170, 170), 1)
    else:
        legend_kinds = ["runway", "apron", "terminal", "hangar", "tower"] + ([] if args.no_taxiways else ["taxiway"])
        _full_panel(add, table, lines, airport, feats, towers, args, f_t, f_h, f_b, f_bb, f_s, z, mpp, bm, now)

    # measure panel height
    tmp = ImageDraw.Draw(Image.new("RGB", (10, 10)))

    def line_h(font):
        bb = tmp.textbbox((0, 0), "Ag", font=font)
        return bb[3] - bb[1] + 6

    leg_cols = 2 if simple else 2
    leg_dx = 165 if simple else 340
    total_h = 30
    for ln in lines:
        if ln[0] == "text":
            total_h += line_h(ln[2]) + ln[4]
        elif ln[0] == "row":
            total_h += line_h(ln[3])
        elif ln[0] == "space":
            total_h += ln[1]
        elif ln[0] == "legend":
            total_h += ((len(legend_kinds) + leg_cols - 1) // leg_cols) * 28
    light = args.theme == "light"

    def tc(c):
        """Panel text colour for the theme. The panel content is written for the dark theme;
        the light theme maps it: white/grey text to dark, accent colours darkened for contrast."""
        c = tuple(c[:3])
        if not light:
            return c
        if c[0] == c[1] == c[2]:
            return (25, 25, 25) if c[0] >= 220 else (95, 95, 95)
        if c == (255, 150, 150):
            return (185, 30, 30)
        return tuple(int(v * 0.6) for v in c)

    canvas_h = max(H, total_h + 20)
    canvas = Image.new("RGB", (W + PW, canvas_h), (250, 250, 250) if light else (24, 27, 31))
    canvas.paste(base.convert("RGB"), (0, 0))
    cd = ImageDraw.Draw(canvas)
    x0, y = W + 28, 28
    for ln in lines:
        if ln[0] == "text":
            _, text, font, color, gap = ln
            cd.text((x0, y), text, font=font, fill=tc(color))
            y += line_h(font) + gap
        elif ln[0] == "row":
            _, cells, cols, font, color = ln
            for c, xo in zip(cells, cols):
                cd.text((x0 + xo, y), str(c), font=font, fill=tc(color))
            y += line_h(font)
        elif ln[0] == "space":
            y += ln[1]
        elif ln[0] == "legend":
            for i, k in enumerate(legend_kinds):
                lx = x0 + (i % leg_cols) * leg_dx
                ly = y + (i // leg_cols) * 28
                cd.rectangle([lx, ly + 2, lx + 30, ly + 20], fill=STYLE[k][1],
                             outline=(60, 60, 60) if light else (255, 255, 255))
                cd.text((lx + 42, ly), STYLE[k][2], font=f_b, fill=tc((230, 230, 230)))
            y += ((len(legend_kinds) + leg_cols - 1) // leg_cols) * 28

    if args.format == "jpg":
        canvas.save(out_png, quality=92)
    else:
        canvas.save(out_png, optimize=True)
    return z, mpp


def _full_panel(add, table, lines, airport, feats, towers, args, f_t, f_h, f_b, f_bb, f_s, z, mpp, bm, now):
    """Detailed panel (--full): runways, aprons with tower distances, tower, terminals, hangars."""
    tg = airport["tags"]
    add(airport["name"] or "Unnamed aerodrome", f_t, (255, 255, 255), 6)
    codes = " / ".join(x for x in [f'ICAO {tg["icao"]}' if tg.get("icao") else "",
                                   f'IATA {tg["iata"]}' if tg.get("iata") else ""] if x)
    if codes:
        add(codes, f_bb)
    add(f'Ref. point: {airport["lat"]:.5f}, {airport["lon"]:.5f}   OSM {airport["osm"]}', f_s)
    extra = []
    if tg.get("ele"):
        extra.append(f'Elevation (OSM): {tg["ele"]} m')
    if tg.get("aerodrome:type") or tg.get("aerodrome"):
        extra.append(f'Type: {tg.get("aerodrome:type") or tg.get("aerodrome")}')
    if tg.get("military") or tg.get("landuse") == "military":
        extra.append("Military: yes (OSM tag)")
    if extra:
        add("   ".join(extra), f_s)
    lines.append(("space", 10))

    # legend
    lines.append(("legend",))
    lines.append(("space", 8))

    rw = [f for f in feats if f["kind"] == "runway"]
    add("RUNWAYS", f_h, STYLE["runway"][1], 6)
    if rw:
        rows = []
        for f in rw:
            m = f["m"]
            h = m["heading_true_deg"]
            hd = f"{h % 360:05.1f}/{(h + 180) % 360:05.1f}" if f["gtype"] == "line" else f"{h:05.1f}/{h + 180:05.1f}"
            rows.append([f["id"], f["ref"] or "-", fmt_m(m.get("length_m")),
                         fmt_m(m.get("width_m")) + ("" if m.get("width_m") else "*"), hd,
                         f["tags"].get("surface", "-")])
        table(["ID", "Ref", "Length", "Width", "Hdg (T)", "Surface"], rows, [0, 55, 160, 270, 370, 520])
        if any(not f["m"].get("width_m") for f in rw):
            add("* width not in OSM; drawn at 45 m for display only", f_s, (200, 200, 200))
    else:
        add("No runway mapped in OSM", f_b, (255, 150, 150))
    lines.append(("space", 6))

    ap = [f for f in feats if f["kind"] == "apron"]
    add("APRONS (gross mapped area)", f_h, STYLE["apron"][1], 6)
    if ap:
        rows = []
        for f in ap[:args.max_rows]:
            m = f["m"]
            dist = (f'{m["dist_tower_centroid_m"]:,.0f} / {m["dist_tower_edge_m"]:,.0f}'
                    if m.get("dist_tower_centroid_m") is not None else "n/a")
            nm = (f["ref"] or f["name"] or "-")[:14]
            rows.append([f["id"], nm, f'{m["area_m2"]:,.0f}',
                         f'{m["length_m"]:,.0f} x {m["width_m"]:,.0f}', dist])
        table(["ID", "Name/ref", "Area m2", "L x W m", "To TWR m (c/e)"], rows, [0, 55, 215, 340, 505])
        if len(ap) > args.max_rows:
            add(f"... +{len(ap) - args.max_rows} more aprons (see CSV)", f_s)
        tot = sum(f["m"]["area_m2"] for f in ap)
        add(f"Total apron area: {tot:,.0f} m2  ({tot / 1e4:,.2f} ha)", f_bb)
        add("L x W = minimum bounding rectangle.  c = to centroid, e = to nearest edge.", f_s, (200, 200, 200))
    else:
        add("No apron mapped in OSM", f_b, (255, 150, 150))
    lines.append(("space", 6))

    add("CONTROL TOWER", f_h, STYLE["tower"][1], 6)
    if towers:
        for tl, txy, tll in towers:
            add(f"{tl}: {tll[1]:.5f}, {tll[0]:.5f}", f_b)
    else:
        add("No control tower mapped in OSM (use --tower=LAT,LON)", f_b, (255, 150, 150))
    lines.append(("space", 6))

    te = [f for f in feats if f["kind"] == "terminal"]
    add("TERMINALS", f_h, STYLE["terminal"][1], 6)
    if te:
        rows = [[f["id"], (f["name"] or f["ref"] or "-")[:26],
                 f'{f["m"]["area_m2"]:,.0f}' if f["m"].get("area_m2") else "point",
                 fmt_m(f["m"].get("dist_tower_centroid_m"))] for f in te[:10]]
        table(["ID", "Name", "Area m2", "To TWR"], rows, [0, 55, 380, 540])
        if len(te) > 10:
            add(f"... +{len(te) - 10} more (see CSV)", f_s)
    else:
        add("No terminal mapped in OSM", f_b, (255, 150, 150))
    lines.append(("space", 6))

    hg = [f for f in feats if f["kind"] == "hangar"]
    add("HANGARS", f_h, STYLE["hangar"][1], 6)
    if hg:
        tot = sum(f["m"].get("area_m2") or 0 for f in hg)
        add(f"{len(hg)} hangars, total footprint {tot:,.0f} m2", f_bb)
        rows = [[f["id"], (f["name"] or f["ref"] or "-")[:20],
                 f'{f["m"]["area_m2"]:,.0f}' if f["m"].get("area_m2") else "point",
                 f'{f["m"]["length_m"]:,.0f} x {f["m"]["width_m"]:,.0f}' if f["m"].get("length_m") else "-"]
                for f in hg[:args.max_rows]]
        table(["ID", "Name", "Area m2", "L x W m"], rows, [0, 55, 330, 480])
        if len(hg) > args.max_rows:
            add(f"... +{len(hg) - args.max_rows} more (see CSV)", f_s)
    else:
        add("No hangar mapped in OSM", f_b, (255, 150, 150))
    lines.append(("space", 14))

    for t in [f"Generated {now}  |  zoom {z}  |  {mpp:.2f} m/px at centre",
              "Data: (c) OpenStreetMap contributors, ODbL. " + bm["credit"],
              "Areas/lengths computed from OSM geometry - NOT surveyed.",
              "Gross mapped apron, not usable/certified stand area.",
              "Headings are TRUE (not magnetic). Not for operational use."]:
        add(t, f_s, (190, 190, 190), 2)



# --------------------------------------------------------------------------
# Output tables
# --------------------------------------------------------------------------
def write_tables(feats, airport, base_path):
    cols = ["id", "kind", "name", "ref", "osm", "geometry", "area_m2", "length_m", "width_m", "width_source",
            "heading_true_deg", "centroid_lat", "centroid_lon", "tower_ref", "dist_tower_centroid_m",
            "dist_tower_edge_m", "bearing_from_tower_deg", "surface"]
    rows = []
    for f in feats:
        m = f["m"]
        rows.append({
            "id": f["id"], "kind": f["kind"], "name": f["name"], "ref": f["ref"], "osm": f["osm"],
            "geometry": f["gtype"],
            **{k: (round(m[k], 2) if isinstance(m.get(k), float) else m.get(k)) for k in
               ["area_m2", "length_m", "width_m", "width_source", "heading_true_deg", "tower_ref",
                "dist_tower_centroid_m", "dist_tower_edge_m", "bearing_from_tower_deg"]},
            "centroid_lat": round(m["centroid_lat"], 7), "centroid_lon": round(m["centroid_lon"], 7),
            "surface": f["tags"].get("surface", ""),
        })
    with open(base_path + "_measurements.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    summary = {
        "airport": {k: airport[k] for k in ("name", "osm", "lat", "lon")},
        "airport_tags": airport["tags"],
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tool_version": __version__,
        "data_license": "(c) OpenStreetMap contributors, ODbL 1.0",
        "disclaimer": "Measurements derived from OSM geometry, not surveyed. Apron area is gross mapped "
                      "area, not usable stand area. Headings are true. Not for operational use.",
        "totals": {
            "apron_area_m2": round(sum(f["m"]["area_m2"] for f in feats if f["kind"] == "apron"), 1),
            "hangar_count": sum(1 for f in feats if f["kind"] == "hangar"),
            "terminal_count": sum(1 for f in feats if f["kind"] == "terminal"),
            "runway_count": sum(1 for f in feats if f["kind"] == "runway"),
            "tower_count": sum(1 for f in feats if f["kind"] == "tower"),
        },
        "features": rows,
    }
    with open(base_path + "_measurements.json", "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, ensure_ascii=False)


def slugify(s):
    s = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")
    return s[:60] or "airport"


# --------------------------------------------------------------------------
def build_parser():
    ap = argparse.ArgumentParser(description="Highlight runway/apron/terminal/hangar/tower of an airport from OSM.")
    ap.add_argument("airport", help='Airport/airbase name, or ICAO (e.g. WIHH) / IATA (e.g. HLP) code')
    ap.add_argument("--pick", type=int, default=1, help="Which search candidate to use (1-based, default 1)")
    ap.add_argument("--list", action="store_true", help="Only list search candidates and exit")
    ap.add_argument("--basemap", choices=list(BASEMAPS), default="satellite")
    ap.add_argument("--size", type=int, default=2000, help="Target map size in px, longest side (default 2000)")
    ap.add_argument("--format", choices=["png", "jpg"], default="png")
    ap.add_argument("--out", default="output", help="Output folder (default ./output)")
    ap.add_argument("--cache-dir", default="_tile_cache", help="Tile cache folder (default ./_tile_cache)")
    ap.add_argument("--tower", help="Manual tower position, write as --tower=LAT,LON (needed for negative latitudes); overrides OSM towers")
    ap.add_argument("--radius", type=float, default=2500, help="Search radius in m if the airport is only a point")
    ap.add_argument("--no-clip", action="store_true", help="Do not clip features to the aerodrome boundary")
    ap.add_argument("--full", action="store_true",
                    help="Detailed image: also terminals, hangars, taxiways, boundary, tower distances")
    ap.add_argument("--no-panel", action="store_true",
                    help="Map only, without the information panel (measurements still go to CSV/JSON)")
    ap.add_argument("--theme", choices=["dark", "light"], default="dark",
                    help="Information panel colour: dark (black, default) or light (white)")
    ap.add_argument("--overpass-url", action="append", metavar="URL",
                    help="Extra Overpass API interpreter URL to try first (can be repeated)")
    ap.add_argument("--refresh", action="store_true",
                    help="Download fresh OSM data instead of using the local cache (kept 7 days)")
    ap.add_argument("--no-taxiways", action="store_true", help="Do not draw taxiways")
    ap.add_argument("--no-hangar-labels", action="store_true", help="Do not label hangars on the map")
    ap.add_argument("--max-rows", type=int, default=20, help="Max apron/hangar rows in the panel (default 20); full list is in the CSV")
    ap.add_argument("--max-tiles", type=int, default=300, help="Max basemap tiles to download (default 300)")
    return ap


def run(args, cand):
    """Process one search candidate. Returns (image_path, csv_path, json_path, counts)."""
    OVERPASS_CACHE["dir"] = os.path.join(args.cache_dir, "overpass")
    OVERPASS_CACHE["refresh"] = args.refresh
    log(f"Using [{args.pick}] {cand['label']}")

    ad_el, ad_gtype, ad_geom = fetch_aerodrome(cand)
    tags = ad_el.get("tags", {})
    ad_rings_ll = []
    if ad_gtype == "polygon":
        ad_rings_ll = ad_geom[0] + ad_geom[1]
        pts = [p for r in ad_geom[0] for p in r]
        w_ll, e_ll = min(p[0] for p in pts), max(p[0] for p in pts)
        s_ll, n_ll = min(p[1] for p in pts), max(p[1] for p in pts)
        lat0, lon0 = (s_ll + n_ll) / 2, (w_ll + e_ll) / 2
    else:
        lat0, lon0 = cand["lat"], cand["lon"]
        pr = LocalProj(lat0, lon0)
        w_ll, s_ll = pr.inv(-args.radius, -args.radius)
        e_ll, n_ll = pr.inv(args.radius, args.radius)
        log("Aerodrome is mapped as a point - using a square search box, no boundary clipping.")
    proj = LocalProj(lat0, lon0)

    # Query a slightly larger box so runway ends outside the boundary are kept
    mw, ms = proj.inv(proj.fwd(w_ll, s_ll)[0] - 300, proj.fwd(w_ll, s_ll)[1] - 300)
    me, mn = proj.inv(proj.fwd(e_ll, n_ll)[0] + 300, proj.fwd(e_ll, n_ll)[1] + 300)
    log("Downloading aeroway features from Overpass ...")
    elements = fetch_features(ms, mw, mn, me)
    feats = build_features(elements, proj, None if args.no_clip else ad_rings_ll)
    if not feats:
        log("No aeroway features found inside the aerodrome.")
    assign_ids(feats)

    towers = []  # (label, xy, (lon,lat))
    if args.tower:
        lat_t, lon_t = [float(v) for v in args.tower.split(",")]
        towers.append(("TWR (user)", proj.fwd(lon_t, lat_t), (lon_t, lat_t)))
    else:
        for f in [f for f in feats if f["kind"] == "tower"]:
            towers.append((f["id"], f["m"]["centroid_xy"], (f["m"]["centroid_lon"], f["m"]["centroid_lat"])))
    tower_distances(feats, [(t[0], t[1]) for t in towers])

    # Map extent = aerodrome bounds U features, + margin
    all_ll = [(w_ll, s_ll), (e_ll, n_ll)]
    for f in feats:
        if f["gtype"] == "point":
            all_ll.append(f["ll"])
        elif f["gtype"] == "line":
            all_ll += f["ll"]
        else:
            all_ll += [p for r in f["ll"][0] for p in r]
    bw, be = min(p[0] for p in all_ll), max(p[0] for p in all_ll)
    bs, bn = min(p[1] for p in all_ll), max(p[1] for p in all_ll)
    mx, my = (be - bw) * 0.05, (bn - bs) * 0.05
    bounds = (bw - mx, bs - my, be + mx, bn + my)

    airport = {"name": element_name(tags) or cand["name"], "osm": f"{ad_el['type']}/{ad_el['id']}",
               "lat": lat0, "lon": lon0, "tags": tags}
    os.makedirs(args.out, exist_ok=True)
    code = tags.get("icao") or tags.get("iata") or ""
    base_path = os.path.join(args.out, slugify(f"{code}_{airport['name']}" if code else airport["name"]))
    out_img = f"{base_path}.{args.format}"
    log("Rendering ...")
    z, mpp = render(airport, feats, towers, bounds, args, out_img, ad_rings_ll)
    write_tables(feats, airport, base_path)

    counts = {k: sum(1 for f in feats if f["kind"] == k) for k in STYLE}
    log(f"Found: {counts}")
    return out_img, base_path + "_measurements.csv", base_path + "_measurements.json", counts


def main(argv=None):
    args = build_parser().parse_args(argv)
    for u in reversed(args.overpass_url or []):
        OVERPASS_URLS.insert(0, u)
    OVERPASS_CACHE["dir"] = os.path.join(args.cache_dir, "overpass")
    OVERPASS_CACHE["refresh"] = args.refresh
    log(f'Searching for "{args.airport}" ...')
    cands = find_candidates(args.airport)
    if not cands:
        log("No aerodrome found. Try the ICAO code, the official name, or add the city name.")
        return 2
    for i, c in enumerate(cands, 1):
        log(f"  [{i}] {c['label']}  ({c['osm_type']}/{c['osm_id']}, {c['lat']:.4f},{c['lon']:.4f})")
    if args.list:
        return 0
    if not 1 <= args.pick <= len(cands):
        log(f"--pick must be 1..{len(cands)}")
        return 2
    for path in run(args, cands[args.pick - 1])[:3]:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
