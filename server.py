#!/usr/bin/env python3
"""
SkyTrack - Zero-Ad, Subscription-Free Live Flight Radar
Port: 8100 (served via Tailscale HTTPS on port 8448)
"""

import os
import sys
import json
import time
import math
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
import urllib.request
import urllib.parse
import urllib.error
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
PORT = 8100
HOST = "127.0.0.1"

# adsb.lol caps a query at 250 nm radius, so wide viewports are covered by a
# grid of overlapping tile queries (see tile_centers) instead of one circle.
MAX_TILES = 40
STALE_POSITION_S = 20.0   # drop aircraft whose last position fix is older

_cache_lock = threading.Lock()
_bbox_cache = {}          # bbox_key -> {"timestamp": float, "flights": list}
_rate_limit_state = {
    "backoff_until": 0.0,
    "remaining": None,
}
_track_cache = {}  # icao24 -> {"timestamp": float, "path": list}
_tile_cache = {}   # tile_key -> {"timestamp": float, "flights": list}
_tile_refreshing = set()
_upstream_sem = threading.Semaphore(12)
_tile_events = {}  # key -> Event set when cold fetch lands
_adsblol_backoff_until = 0.0  # never self-DoS / rate-limit the feed

_route_cache = {}  # callsign -> {"timestamp": float, "route": dict|None}


def haversine_distance_nm(lat1, lon1, lat2, lon2):
    R = 3440.065  # Nautical miles
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    a = math.sin(delta_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return round(R * c, 1)


def zoom_flight_limit(zoom):
    # Low zoom must still show the hundreds/thousands of aircraft actually in
    # view (Flightradar-style); the client switches to canvas dots >500.
    if zoom <= 4:
        return 2500
    if zoom <= 5:
        return 2000
    if zoom <= 6:
        return 1500
    if zoom <= 7:
        return 1000
    if zoom <= 8:
        return 700
    if zoom <= 10:
        return 500
    return 450


def spatial_sample_flights(flights, lamin, lomin, lamax, lomax, max_count):
    """Evenly thin flights across a viewport grid when low-zoom airspace exceeds max_count."""
    if len(flights) <= max_count:
        return flights

    lat_span = max(lamax - lamin, 0.01)
    lon_span = max(lomax - lomin, 0.01)
    grid_n = max(5, min(14, int(math.sqrt(max_count))))
    buckets = {}

    for f in flights:
        ry = int(min(grid_n - 1, max(0, ((f["lat"] - lamin) / lat_span) * grid_n)))
        rx = int(min(grid_n - 1, max(0, ((f["lon"] - lomin) / lon_span) * grid_n)))
        buckets.setdefault((ry, rx), []).append(f)

    sampled = []
    idx = 0
    while len(sampled) < max_count:
        progressed = False
        for key in sorted(buckets.keys()):
            cell = buckets[key]
            if idx < len(cell):
                sampled.append(cell[idx])
                progressed = True
                if len(sampled) >= max_count:
                    break
        if not progressed:
            break
        idx += 1
    return sampled



def _parse_adsblol(data):
    flights = []
    for a in (data.get("ac") or data.get("aircraft") or []):  # adsb.lol: ac, adsb.fi: aircraft
        if a.get("lat") is None or a.get("lon") is None:
            continue
        seen = a.get("seen_pos")
        if seen is not None and seen > STALE_POSITION_S:
            continue  # stale fix (e.g. landed, transponder quiet) - evict
        hexid = str(a.get("hex", "")).lstrip("~").lower()
        if not hexid:
            continue
        on_ground = a.get("alt_baro") == "ground"
        alt_ft = 0 if on_ground else int(a.get("alt_baro") or a.get("alt_geom") or 0)
        spd_kts = round(a.get("gs") or 0)
        flights.append({
            "icao24": hexid,
            "callsign": (a.get("flight") or a.get("r") or f"ICAO-{hexid.upper()}").strip(),
            "country": "United States",
            "lon": a["lon"], "lat": a["lat"],
            "altitude_ft": alt_ft,
            "speed_kts": spd_kts,
            "speed_mph": round(spd_kts * 1.15078),
            "track": round(a.get("track") or a.get("true_heading") or 0, 1),
            "vertical_fpm": int(a.get("baro_rate") or a.get("geom_rate") or 0),
            "on_ground": on_ground,
            "squawk": a.get("squawk"),
            "seen_pos_s": seen,
        })
    return flights


def _fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "SkyTrackOpenRadar/1.2"})
    if not _upstream_sem.acquire(timeout=2.5):
        raise TimeoutError("upstream busy")
    try:
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    finally:
        _upstream_sem.release()


def _fetch_tile(c_lat, c_lon, radius):
    """Close zoom: adsb.lol + adsb.fi union, either feed alone suffices
    (adsb.lol 429s under burst load; adsb.fi carries then, and vice versa).
    Wide tiles: adsb.lol only."""
    global _adsblol_backoff_until
    sources = []
    if time.time() >= _adsblol_backoff_until:
        sources.append(("lol", f"https://api.adsb.lol/v2/lat/{c_lat:.4f}/lon/{c_lon:.4f}/dist/{radius:.0f}"))
    if radius <= 60:
        sources.append(("fi", f"https://opendata.adsb.fi/api/v2/lat/{c_lat:.4f}/lon/{c_lon:.4f}/dist/{radius:.0f}"))
    if not sources:
        sources.append(("fi", f"https://opendata.adsb.fi/api/v2/lat/{c_lat:.4f}/lon/{c_lon:.4f}/dist/{radius:.0f}"))
    by_id = {}
    errors = []
    with ThreadPoolExecutor(max_workers=len(sources)) as ex:
        futs = {ex.submit(_fetch_json, url): name for name, url in sources}
        for fut, name in futs.items():
            try:
                for f in _parse_adsblol(fut.result()):
                    prev = by_id.get(f["icao24"])
                    if prev is None or (f.get("seen_pos_s") or 99) < (prev.get("seen_pos_s") or 99):
                        by_id[f["icao24"]] = f
            except Exception as e:
                errors.append(e)
                if name == "lol" and "429" in str(e):
                    _adsblol_backoff_until = time.time() + 45.0
                    print("[!] adsb.lol 429: backing off 45s, adsb.fi carries close zoom")
                else:
                    print(f"[!] {name} feed error: {e}")
    if not by_id and errors and len(errors) == len(sources):
        raise errors[0]
    return list(by_id.values())


def _tile_ttl(key, zoom):
    if zoom > 8:
        return 1.8  # poll answers 1s from SWR cache; upstream refresh ~2s
    # Deterministic jitter so a whole tile grid never expires in one burst.
    return (25.0 if zoom <= 5 else 15.0 if zoom == 6 else 4.0 if zoom <= 8 else 2.5) + (hash(key) % 40) / 10.0


def _get_tile(c_lat, c_lon, radius, zoom):
    """Tile flights with stale-while-revalidate: a cached tile is returned
    instantly (even if past TTL, up to 60s) while one background thread
    refreshes it, so /api/flights never waits on upstream latency."""
    key = f"{round(c_lat,2)}_{round(c_lon,2)}_{int(radius)}"
    now = time.time()
    with _cache_lock:
        e = _tile_cache.get(key)
        if e and now - e["timestamp"] < _tile_ttl(key, zoom):
            return e["flights"], e["timestamp"]
        if e and now - e["timestamp"] < 60.0:
            if key not in _tile_refreshing:
                _tile_refreshing.add(key)
                threading.Thread(target=_refresh_tile, args=(key, c_lat, c_lon, radius), daemon=True).start()
            return e["flights"], e["timestamp"]
    with _cache_lock:
        if key in _tile_refreshing:
            e = _tile_cache.get(key)
            if e:
                return e["flights"], e["timestamp"]
            ev = _tile_events.get(key)
        else:
            ev = None
            _tile_refreshing.add(key)
            _tile_events[key] = threading.Event()
    if ev is not None:
        ev.wait(timeout=14.0)  # ride the in-flight cold fetch, don't duplicate or return empty
        for _ in range(20):
            with _cache_lock:
                e = _tile_cache.get(key)
            if e:
                break
            time.sleep(0.05)
        if e:
            return e["flights"], e["timestamp"]
        return [], time.time()
    try:
        flights = _fetch_tile(c_lat, c_lon, radius)
    except Exception:
        with _cache_lock:
            e = _tile_cache.get(key)
        if e and now - e["timestamp"] < 120.0:
            return e["flights"], e["timestamp"]
        raise
    finally:
        with _cache_lock:
            _tile_refreshing.discard(key)
            ev = _tile_events.pop(key, None)
        if ev:
            ev.set()
    ts = time.time()
    with _cache_lock:
        if len(_tile_cache) > 300:
            oldest = min(_tile_cache, key=lambda k: _tile_cache[k]["timestamp"])
            _tile_cache.pop(oldest, None)
        _tile_cache[key] = {"timestamp": ts, "flights": flights}
    return flights, ts


def _refresh_tile(key, c_lat, c_lon, radius):
    try:
        flights = _fetch_tile(c_lat, c_lon, radius)
        with _cache_lock:
            _tile_cache[key] = {"timestamp": time.time(), "flights": flights}
    except Exception as e:
        print(f"[!] adsb.lol tile refresh error: {e}")
    finally:
        with _cache_lock:
            _tile_refreshing.discard(key)


def tile_centers(lamin, lomin, lamax, lomax):
    """Centers+radii covering the bbox. Small viewports: one exact circle.
    Wide viewports: anchored grid (cache-friendly across pans) of 250nm
    tiles; spacing grows only if the tile cap would be exceeded."""
    c_lat, c_lon = (lamin+lamax)/2.0, (lomin+lomax)/2.0
    corner = haversine_distance_nm(c_lat, c_lon, lamin, lomin)
    if corner <= 245.0:
        # Snap center to a 0.05deg grid so panning reuses the SWR tile cache
        # instead of cold-fetching upstream on every poll.
        q_lat = round(c_lat / 0.05) * 0.05
        q_lon = round(c_lon / 0.05) * 0.05
        snap = haversine_distance_nm(c_lat, c_lon, q_lat, q_lon)
        radius = min(250.0, max(15.0, corner + snap + 5.0))
        radius = math.ceil(radius / 10.0) * 10.0
        return [(q_lat, q_lon, radius)]
    lat_step = 6.5
    while True:
        lon_step = lat_step / max(0.3, math.cos(math.radians(c_lat)))
        lats = []
        v = math.floor(lamin / lat_step) * lat_step + lat_step / 2.0
        while v < lamax + lat_step / 2.0:
            lats.append(max(-82.0, min(82.0, v))); v += lat_step
        lons = []
        v = math.floor(lomin / lon_step) * lon_step + lon_step / 2.0
        while v < lomax + lon_step / 2.0:
            lons.append(max(-179.0, min(179.0, v))); v += lon_step
        if len(lats) * len(lons) <= MAX_TILES or lat_step > 30:
            return [(la, lo, 250.0) for la in lats for lo in lons]
        lat_step *= 1.35


def fetch_adsblol_flights(lamin, lomin, lamax, lomax, zoom=9):
    """Primary feed: adsb.lol community ADS-B, sub-second positions, ground
    included, tiled so zoomed-out views cover the whole viewport."""
    tiles = tile_centers(lamin, lomin, lamax, lomax)
    merged = {}
    oldest_ts = time.time()
    errors = 0
    if len(tiles) == 1:
        results = [_get_tile(*tiles[0], zoom)]
    else:
        ex = ThreadPoolExecutor(max_workers=10)
        futs = [ex.submit(_get_tile, la, lo, r, zoom) for la, lo, r in tiles]
        results = []
        try:
            for fut in as_completed(futs, timeout=13.0 if zoom <= 5 else 7.0):
                try:
                    results.append(fut.result())
                except Exception as e:
                    errors += 1
                    print(f"[!] adsb.lol tile error: {e}")
        except FuturesTimeout:
            errors += 1
            print("[!] adsb.lol tiles deadline: returning partial coverage, rest fill from cache next poll")
        ex.shutdown(wait=False)
    if not results:
        raise RuntimeError("all adsb.lol tiles failed")
    for flights, ts in results:
        oldest_ts = min(oldest_ts, ts)
        for f in flights:
            if not (lamin <= f["lat"] <= lamax and lomin <= f["lon"] <= lomax):
                continue
            prev = merged.get(f["icao24"])
            if prev is None or (f.get("seen_pos_s") or 99) < (prev.get("seen_pos_s") or 99):
                merged[f["icao24"]] = f
    age = time.time() - oldest_ts
    status = "live" if age < (16.0 if zoom <= 5 else 11.0 if zoom == 6 else 3.0) and not errors else "cached"
    return list(merged.values()), status, oldest_ts


def fetch_opensky_flights(lamin, lomin, lamax, lomax, force=False):
    now = time.time()
    precision = 1 if (lamax - lamin) <= 6.0 else 0
    bbox_key = f"{round(lamin, precision)}_{round(lomin, precision)}_{round(lamax, precision)}_{round(lomax, precision)}"

    with _cache_lock:
        entry = _bbox_cache.get(bbox_key)
        ttl = 3.0 if force else 10.0
        if entry and (now - entry["timestamp"]) < ttl:
            return entry["flights"], "cached", _rate_limit_state["remaining"]
        if now < _rate_limit_state["backoff_until"]:
            if entry and (now - entry["timestamp"]) < 120.0:
                return entry["flights"], "rate_limited_cached", _rate_limit_state["remaining"]
            return [], "rate_limited", _rate_limit_state["remaining"]

    url = (
        f"https://opensky-network.org/api/states/all"
        f"?lamin={lamin:.4f}&lomin={lomin:.4f}&lamax={lamax:.4f}&lomax={lomax:.4f}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "SkyTrackOpenRadar/1.2"})

    flights = []
    try:
        with urllib.request.urlopen(req, timeout=7) as resp:
            rem = resp.headers.get("X-Rate-Limit-Remaining")
            data = json.loads(resp.read().decode("utf-8"))
            states = data.get("states", []) or []
            for s in states:
                if s[5] is None or s[6] is None:
                    continue
                last_pos = s[3] or s[4] or 0
                if last_pos and time.time() - last_pos > STALE_POSITION_S:
                    continue

                callsign = (s[1] or "").strip()
                if not callsign:
                    callsign = f"ICAO-{s[0].upper()}"

                alt_m = s[7] or 0
                alt_ft = round(alt_m * 3.28084)
                spd_ms = s[9] or 0
                spd_kts = round(spd_ms * 1.94384)
                spd_mph = round(spd_kts * 1.15078)
                track = round(s[10] or 0, 1)
                vr_ms = s[11] or 0
                vr_fpm = round(vr_ms * 196.85)

                flights.append({
                    "icao24": s[0],
                    "callsign": callsign,
                    "country": s[2],
                    "lon": s[5],
                    "lat": s[6],
                    "altitude_ft": alt_ft,
                    "speed_kts": spd_kts,
                    "speed_mph": spd_mph,
                    "track": track,
                    "vertical_fpm": vr_fpm,
                    "on_ground": bool(s[8]),
                    "squawk": s[14],
                    "seen_pos_s": round(time.time() - last_pos, 1) if last_pos else None,
                })

        with _cache_lock:
            if rem is not None:
                try:
                    _rate_limit_state["remaining"] = int(rem)
                except ValueError:
                    pass
            if len(_bbox_cache) > 40:
                oldest_key = min(_bbox_cache.keys(), key=lambda k: _bbox_cache[k]["timestamp"])
                _bbox_cache.pop(oldest_key, None)
            _bbox_cache[bbox_key] = {"timestamp": time.time(), "flights": flights}

        return flights, "live", _rate_limit_state["remaining"]
    except urllib.error.HTTPError as e:
        print(f"[!] OpenSky API HTTP error: {e.code}")
        with _cache_lock:
            if e.code == 429:
                _rate_limit_state["backoff_until"] = time.time() + 45.0
                _rate_limit_state["remaining"] = 0
                status = "rate_limited"
            else:
                status = "unavailable"
            entry = _bbox_cache.get(bbox_key)
            if entry and (time.time() - entry["timestamp"]) < 120.0:
                return entry["flights"], f"{status}_cached", _rate_limit_state["remaining"]
            return [], status, _rate_limit_state["remaining"]
    except Exception as e:
        print(f"[!] OpenSky API fetch error: {e}")
        with _cache_lock:
            entry = _bbox_cache.get(bbox_key)
            if entry and (time.time() - entry["timestamp"]) < 120.0:
                return entry["flights"], "unavailable_cached", _rate_limit_state["remaining"]
            return [], "unavailable", _rate_limit_state["remaining"]


_wide_refreshing = set()
def fetch_wide_flights(lamin, lomin, lamax, lomax):
    """Zoomed-out views: one OpenSky bbox call (thousands incl. ground, ~1s)
    instead of dozens of adsb.lol tiles that throttle. Credit cost ~3/call,
    so 30s stale-while-revalidate cache; polls answer instantly from cache."""
    key = f"wide_{round(lamin)}_{round(lomin)}_{round(lamax)}_{round(lomax)}"
    now = time.time()
    with _cache_lock:
        e = _bbox_cache.get(key)
        if e and now - e["timestamp"] < 30.0:
            return e["flights"], "live" if now - e["timestamp"] < 35 else "cached", e["timestamp"]
        if e and now - e["timestamp"] < 300.0:
            if key not in _wide_refreshing:
                _wide_refreshing.add(key)
                threading.Thread(target=_refresh_wide, args=(key, lamin, lomin, lamax, lomax), daemon=True).start()
            return e["flights"], "cached", e["timestamp"]
    flights, status, _rem = fetch_opensky_flights(lamin, lomin, lamax, lomax, force=True)
    if status.startswith(("rate_limited", "unavailable")) and not flights:
        raise RuntimeError(f"OpenSky wide {status}")
    ts = time.time()
    with _cache_lock:
        _bbox_cache[key] = {"timestamp": ts, "flights": flights}
    return flights, "live", ts


def _refresh_wide(key, lamin, lomin, lamax, lomax):
    try:
        flights, status, _rem = fetch_opensky_flights(lamin, lomin, lamax, lomax, force=True)
        if flights:
            with _cache_lock:
                _bbox_cache[key] = {"timestamp": time.time(), "flights": flights}
    except Exception as e:
        print(f"[!] OpenSky wide refresh error: {e}")
    finally:
        with _cache_lock:
            _wide_refreshing.discard(key)


class FlightRequestHandler(BaseHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/flights":
            qs = urllib.parse.parse_qs(parsed.query)
            lat = float(qs.get("lat", [42.8778])[0])
            lon = float(qs.get("lon", [-85.8300])[0])
            radius_nm = float(qs.get("radius", [150.0])[0])
            zoom = int(float(qs.get("zoom", [9])[0]))
            force = qs.get("force", ["0"])[0] == "1"
            bbox_str = qs.get("bbox", [None])[0]

            bbox_clamped = False
            if bbox_str:
                try:
                    parts = [float(p) for p in bbox_str.split(",")]
                    if len(parts) == 4:
                        lamin = max(-85.0, min(85.0, parts[0]))
                        lomin = max(-180.0, min(180.0, parts[1]))
                        lamax = max(-85.0, min(85.0, parts[2]))
                        lomax = max(-180.0, min(180.0, parts[3]))
                        if lamin > lamax:
                            lamin, lamax = lamax, lamin
                        if lomin > lomax:
                            # Cross-antimeridian fallback around viewport center
                            center_lon = ((lomin + lomax + 360.0) / 2.0) % 360.0
                            if center_lon > 180.0:
                                center_lon -= 360.0
                            lomin = max(-180.0, center_lon - 11.0)
                            lomax = min(180.0, center_lon + 11.0)
                            bbox_clamped = True

                        c_lat = (lamin + lamax) / 2.0
                        c_lon = (lomin + lomax) / 2.0
                        mode = "bbox"
                    else:
                        raise ValueError("Invalid bbox count")
                except ValueError:
                    bbox_str = None

            if not bbox_str:
                mode = "radius"
                deg_lat = radius_nm / 60.0
                deg_lon = radius_nm / (60.0 * max(0.2, math.cos(math.radians(lat))))
                lamin = max(-85.0, lat - deg_lat)
                lamax = min(85.0, lat + deg_lat)
                lomin = max(-180.0, lon - deg_lon)
                lomax = min(180.0, lon + deg_lon)
                c_lat, c_lon = lat, lon

            try:
                if zoom <= 6:
                    try:
                        raw_flights, source_status, fetched_at = fetch_wide_flights(lamin, lomin, lamax, lomax)
                    except Exception as e:
                        print(f"[!] OpenSky wide error, adsb tile fallback: {e}")
                        raw_flights, source_status, fetched_at = fetch_adsblol_flights(lamin, lomin, lamax, lomax, zoom=zoom)
                else:
                    raw_flights, source_status, fetched_at = fetch_adsblol_flights(lamin, lomin, lamax, lomax, zoom=zoom)
                rem_credits = None
            except Exception as e:
                print(f"[!] adsb.lol fetch error, OpenSky fallback: {e}")
                raw_flights, source_status, rem_credits = fetch_opensky_flights(lamin, lomin, lamax, lomax, force=force)
                fetched_at = time.time()
            enriched = []
            for f in raw_flights:
                item = dict(f)
                item["dist_nm"] = haversine_distance_nm(lat, lon, item["lat"], item["lon"])
                item["_view_dist_nm"] = haversine_distance_nm(c_lat, c_lon, item["lat"], item["lon"])
                enriched.append(item)

            enriched.sort(key=lambda x: x["_view_dist_nm"])
            total_in_view = len(enriched)
            max_count = zoom_flight_limit(zoom) if mode == "bbox" else 400
            capped = spatial_sample_flights(enriched, lamin, lomin, lamax, lomax, max_count)
            # Keep a tracked aircraft even when zoom sampling would omit it.
            selected = qs.get("selected", [""])[0].lower()
            tracked = next((f for f in enriched if f["icao24"].lower() == selected), None)
            if tracked and not any(f["icao24"] == tracked["icao24"] for f in capped):
                capped = capped[:max_count - 1] + [tracked]
            for item in capped:
                item.pop("_view_dist_nm", None)

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "status": "ok",
                        "mode": mode,
                        "zoom": zoom,
                        "limit": max_count,
                        "bbox": [round(lamin, 4), round(lomin, 4), round(lamax, 4), round(lomax, 4)],
                        "bbox_clamped": bbox_clamped,
                        "total_in_view": total_in_view,
                        "count": len(capped),
                        "source_status": source_status, "fetched_at": fetched_at, "data_age_s": round(max(0.0, time.time() - fetched_at), 1),
                        "rate_limit_remaining": rem_credits,
                        "flights": capped,
                    }
                ).encode("utf-8")
            )
            return



        if path == "/api/route":
            qs = urllib.parse.parse_qs(parsed.query)
            callsign = qs.get("callsign", [""])[0].upper().strip()
            route, status = None, "unknown"
            if callsign:
                with _cache_lock:
                    e = _route_cache.get(callsign)
                if e and time.time() - e["timestamp"] < 3600.0:
                    route, status = e["route"], "cached" if e["route"] else "unknown"
                else:
                    try:
                        url = f"https://api.adsbdb.com/v0/callsign/{urllib.parse.quote(callsign)}"
                        req = urllib.request.Request(url, headers={"User-Agent": "SkyTrackOpenRadar/1.2"})
                        with urllib.request.urlopen(req, timeout=8) as resp:
                            data = json.loads(resp.read().decode("utf-8"))
                        fr = (data.get("response") or {}).get("flightroute") if isinstance(data.get("response"), dict) else None
                        if fr:
                            def ap(a):
                                return {"iata": a.get("iata_code"), "icao": a.get("icao_code"), "city": a.get("municipality"), "name": a.get("name")} if a else None
                            route = {"origin": ap(fr.get("origin")), "destination": ap(fr.get("destination")),
                                     "airline": (fr.get("airline") or {}).get("name")}
                            status = "live"
                        with _cache_lock:
                            _route_cache[callsign] = {"timestamp": time.time(), "route": route}
                    except Exception as e:
                        print(f"[!] adsbdb route error: {e}")
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
            self.wfile.write(json.dumps({"callsign": callsign, "status": status, "route": route}).encode())
            return

        if path == "/api/track":
            qs = urllib.parse.parse_qs(parsed.query)
            icao = qs.get("icao24", [""])[0].lower().strip()
            path_pts, status = [], "unavailable"
            if icao:
                with _cache_lock:
                    e = _track_cache.get(icao)
                if e and time.time() - e["timestamp"] < 60.0:
                    path_pts, status = e["path"], "cached"
                else:
                    try:
                        url = f"https://opensky-network.org/api/tracks/all?icao24={icao}&time=0"
                        req = urllib.request.Request(url, headers={"User-Agent": "SkyTrackOpenRadar/1.2"})
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            data = json.loads(resp.read().decode("utf-8"))
                        path_pts = [[pt[1], pt[2]] for pt in (data.get("path") or []) if pt[1] is not None and pt[2] is not None]
                        status = "live"
                        with _cache_lock:
                            _track_cache[icao] = {"timestamp": time.time(), "path": path_pts}
                    except Exception as e:
                        print(f"[!] OpenSky track error: {e}")
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
            self.wfile.write(json.dumps({"icao24": icao, "status": status, "count": len(path_pts), "path": path_pts}).encode())
            return

        if path == "/api/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "running", "service": "SkyTrack Flight Radar", "port": PORT}).encode("utf-8"))
            return

        # Static files
        if path == "/" or path == "/index.html":
            file_path = STATIC_DIR / "index.html"
            if file_path.exists():
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                with open(file_path, "rb") as f:
                    self.wfile.write(f.read())
                return

        self.send_response(404)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Not Found")


if __name__ == "__main__":
    server = ThreadingHTTPServer((HOST, PORT), FlightRequestHandler)
    print(f"[*] SkyTrack Server listening on http://{HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
