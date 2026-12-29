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

## v1.2.0 (Dec 28, 2026)
- Wide viewports tiled: adsb.lol 250nm circles on an anchored grid cover the
  whole bbox (zoomed-out US shows thousands, canvas dots above 500 markers),
  stale-while-revalidate tile cache, positions older than 20s evicted.
- Client single-flight polling (1s close zoom, 2-3s wide) - superseded-reply
  dropping had starved updates when upstream latency exceeded the interval.
- Continuous pinch zoom (zoomSnap 0, marker zoom animation) - no pop.
- v1.2.4: zoom<=6 one OpenSky bbox call (thousands incl. ground) 30s SWR
  cache instead of throttling tile bursts; close zoom adsb.lol+adsb.fi union
  1s single-flight; stale >20s evicted; marker glide, no landing extrapolation;
  continuous pinch zoom. GRR terminal ground planes absent from all three
  feeds checked Dec 28 (transponders off / no ground receiver coverage).

## v1.2.7 — Dec 28, 2026
In-view/data-age pill fixed width (156px, 148px phone) with tabular digits;
age rounds to 1 decimal under 10s, whole seconds after, minutes when stale;
counts compact to k above 1,000. Phone top bar keeps the 68px right reserve
so Aero's Awake sun never overlaps the pill, and the search box no longer
resizes as digit counts change.

## v1.2.8 — Dec 29, 2026
Plane glitchiness fix (Lansing drive video): dead-reckoning glide between polls, hold-last-good merge (partial/429 polls no longer vanish aircraft or flip back to older cached fixes), selected drawer holds values/trail through brief feed gaps instead of blanking, trail appends only real progress (duplicate/outlier rejection, head follows smoothed marker), dot-mode hysteresis, icon rebuild only on color change, truthful age-based feed status. Location: continuous watchPosition from load (no button) + 15s stall watchdog restart + smooth marker glide. Header: search / live-data timer / compass button in equal thirds border-to-border, compass cell doubles as heading readout; iOS still requires a tap for orientation permission, armed on first interaction anywhere.
