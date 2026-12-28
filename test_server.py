import importlib.util, threading, unittest, json, urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
spec=importlib.util.spec_from_file_location('skytrack',Path(__file__).with_name('server.py'))
sky=importlib.util.module_from_spec(spec);spec.loader.exec_module(sky)

class TrackingAPI(unittest.TestCase):
    def test_selected_aircraft_survives_viewport_sampling(self):
        flights=[{'icao24':f'{i:06x}','lat':43,'lon':-85} for i in range(500)]
        http=ThreadingHTTPServer(('127.0.0.1',0),sky.FlightRequestHandler)
        thread=threading.Thread(target=http.serve_forever,daemon=True);thread.start()
        try:
            with patch.object(sky,'fetch_adsblol_flights',return_value=(flights,'live',100)):
                u=f'http://127.0.0.1:{http.server_port}/api/flights?bbox=40,-87,45,-83&zoom=9&lat=43&lon=-85&selected=0001f3'
                result=json.load(urllib.request.urlopen(u))
            self.assertEqual(result['count'],500)
            self.assertTrue(any(f['icao24']=='0001f3' for f in result['flights']))
        finally:http.shutdown();http.server_close();thread.join()

if __name__=='__main__':unittest.main()

class TilingAndStale(unittest.TestCase):
    def test_us_view_tiles_cover_and_cap(self):
        tiles=sky.tile_centers(24,-125,50,-66)
        self.assertGreater(len(tiles),10); self.assertLessEqual(len(tiles),sky.MAX_TILES)
        self.assertTrue(all(r==250.0 for _,_,r in tiles))
    def test_small_view_single_tile(self):
        self.assertEqual(len(sky.tile_centers(42.86,-85.59,43.02,-85.45)),1)
    def test_stale_position_evicted(self):
        data={'ac':[{'hex':'abc123','lat':43,'lon':-85,'alt_baro':1000,'gs':100,'seen_pos':45},
                    {'hex':'def456','lat':43,'lon':-85,'alt_baro':'ground','gs':0,'seen_pos':1}]}
        out=sky._parse_adsblol(data)
        self.assertEqual([f['icao24'] for f in out],['def456']); self.assertTrue(out[0]['on_ground'])
    def test_low_zoom_limits_hundreds_plus(self):
        self.assertGreaterEqual(sky.zoom_flight_limit(4),2000)
        self.assertGreaterEqual(sky.zoom_flight_limit(6),1000)
    def test_adsbfi_aircraft_key_parsed(self):
        out=sky._parse_adsblol({'aircraft':[{'hex':'abc123','lat':43,'lon':-85,'alt_baro':'ground','gs':0,'seen_pos':1}]})
        self.assertEqual(len(out),1); self.assertTrue(out[0]['on_ground'])
