# SkyTrack Flight Radar

Zero-ad, subscription-free live flight radar. Polls OpenSky Network ADS-B
telemetry around the client GPS position and renders aircraft on a Leaflet
map with heading sprites, velocity vectors, and tap-to-track details
(altitude, speed, climb/descent, track, distance, squawk).

- Server: `server.py` (Python stdlib only), binds 127.0.0.1:8100
- Served on Andrew's tailnet via Tailscale HTTPS :8448
- Frontend: `static/index.html` (single file), auto-refreshes flights
  every 12 seconds; no manual Scan/Reload buttons (removed Dec 14, 2026)
- Tests: `python3 -m unittest test_server` and `node test_tracking.cjs`

Version: see `VERSION`.

## v1.1.0 — Dec 28, 2026
Primary feed adsb.lol (sub-second positions, ground aircraft included, 6s client refresh), OpenSky fallback + /api/track trail history with origin marker. Dotted user-to-plane line removed. Header app name removed (top-hat). Compass permission requested only on first tap (iOS gesture), never on load.

## v1.1.1 — Dec 28, 2026
Flyout from/to route via adsbdb callsign lookup (unknown honest for private), speed knots with (MPH) subtext underneath.

## v1.1.2 — Dec 28, 2026
Polling no longer aborts in-flight fetches (frozen stats), markers update in place, zoomSnap 0.25 clean stop, 5s refresh + visibility reload.

## v1.1.3 — Dec 28, 2026
1s polling (server cache 0.9s respecting adsb.lol), 250ms marker interpolation, visible data age in stat pill.
