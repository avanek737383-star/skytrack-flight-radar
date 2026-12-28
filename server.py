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
import urllib.request
import urllib.parse
import urllib.error
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
PORT = 8100
HOST = "127.0.0.1"

# Max bounding box span queried against OpenSky per request (keeps responses fast & limits credit cost)
MAX_OPENSKY_LAT_SPAN = 14.0
MAX_OPENSKY_LON_SPAN = 22.0

_cache_lock = threading.Lock()
_bbox_cache = {}          # bbox_key -> {"timestamp": float, "flights": list}
_rate_limit_state = {
    "backoff_until": 0.0,
    "remaining": None,
}
_track_cache = {}  # icao24 -> {"timestamp": float, "path": list}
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
    if zoom <= 4:
        return 60
    if zoom <= 6:
        return 110
    if zoom <= 8:
        return 200
    if zoom <= 10:
        return 300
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



def fetch_adsblol_flights(lamin, lomin, lamax, lomax):
    """Primary feed: adsb.lol community ADS-B, sub-second positions, ground included."""
    c_lat, c_lon = (lamin+lamax)/2.0, (lomin+lomax)/2.0
    radius = min(250.0, max(10.0, haversine_distance_nm(c_lat, c_lon, lamin, lomin) + 5.0))
    key = f"lol_{round(c_lat,2)}_{round(c_lon,2)}_{int(radius)}"
    now = time.time()
    with _cache_lock:
        e = _bbox_cache.get(key)
        if e and now - e["timestamp"] < 4.0:
            return [f for f in e["flights"] if lamin <= f["lat"] <= lamax and lomin <= f["lon"] <= lomax], "live", None
    url = f"https://api.adsb.lol/v2/lat/{c_lat:.4f}/lon/{c_lon:.4f}/dist/{radius:.0f}"
    req = urllib.request.Request(url, headers={"User-Agent": "SkyTrackOpenRadar/1.1"})
    with urllib.request.urlopen(req, timeout=7) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    flights = []
    for a in data.get("ac", []) or []:
        if a.get("lat") is None or a.get("lon") is None:
            continue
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
            "seen_pos_s": a.get("seen_pos"),
        })
    with _cache_lock:
        _bbox_cache[key] = {"timestamp": time.time(), "flights": flights}
    return [f for f in flights if lamin <= f["lat"] <= lamax and lomin <= f["lon"] <= lomax], "live", None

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
    req = urllib.request.Request(url, headers={"User-Agent": "SkyTrackOpenRadar/1.1"})

    flights = []
    try:
        with urllib.request.urlopen(req, timeout=7) as resp:
            rem = resp.headers.get("X-Rate-Limit-Remaining")
            data = json.loads(resp.read().decode("utf-8"))
            states = data.get("states", []) or []
            for s in states:
                if s[5] is None or s[6] is None:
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
                            lomin = max(-180.0, center_lon - (MAX_OPENSKY_LON_SPAN / 2.0))
                            lomax = min(180.0, center_lon + (MAX_OPENSKY_LON_SPAN / 2.0))
                            bbox_clamped = True

                        c_lat = (lamin + lamax) / 2.0
                        c_lon = (lomin + lomax) / 2.0
                        if (lamax - lamin) > MAX_OPENSKY_LAT_SPAN:
                            lamin = max(-85.0, c_lat - (MAX_OPENSKY_LAT_SPAN / 2.0))
                            lamax = min(85.0, c_lat + (MAX_OPENSKY_LAT_SPAN / 2.0))
                            bbox_clamped = True
                        if (lomax - lomin) > MAX_OPENSKY_LON_SPAN:
                            lomin = max(-180.0, c_lon - (MAX_OPENSKY_LON_SPAN / 2.0))
                            lomax = min(180.0, c_lon + (MAX_OPENSKY_LON_SPAN / 2.0))
                            bbox_clamped = True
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
                raw_flights, source_status, rem_credits = fetch_adsblol_flights(lamin, lomin, lamax, lomax)
            except Exception as e:
                print(f"[!] adsb.lol fetch error, OpenSky fallback: {e}")
                raw_flights, source_status, rem_credits = fetch_opensky_flights(lamin, lomin, lamax, lomax, force=force)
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
                        "source_status": source_status, "fetched_at": time.time(),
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
                        req = urllib.request.Request(url, headers={"User-Agent": "SkyTrackOpenRadar/1.1"})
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
                        req = urllib.request.Request(url, headers={"User-Agent": "SkyTrackOpenRadar/1.1"})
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
