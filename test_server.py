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
            with patch.object(sky,'fetch_opensky_flights',return_value=(flights,'live',100)):
                u=f'http://127.0.0.1:{http.server_port}/api/flights?bbox=40,-87,45,-83&zoom=9&lat=43&lon=-85&selected=0001f3'
                result=json.load(urllib.request.urlopen(u))
            self.assertEqual(result['count'],300)
            self.assertTrue(any(f['icao24']=='0001f3' for f in result['flights']))
        finally:http.shutdown();http.server_close();thread.join()

if __name__=='__main__':unittest.main()
