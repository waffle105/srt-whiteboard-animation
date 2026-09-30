"""Focused checks for local preview persistence and project boundaries."""
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from serve_preview import make_server


class PreviewTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cfg = {'canvas': {'width': 100, 'height': 100}, 'sceneDurationMs': 1500,
                    'customProjectField': '保留原项目字段', 'elements': [
                        {'sequence': 1, 'label': '原标题', 'region': {'x': 0, 'y': 0, 'width': 100, 'height': 100},
                         'reveal': {'startMs': 0, 'durationMs': 1000, 'direction': 'left_to_right'}}]}
        (self.root / 'scene.png').write_bytes(b'test-image')
        self.path = self.root / 'scene.annotation.json'
        self.path.write_text(json.dumps(self.cfg), encoding='utf-8')
        (self.root / 'private.txt').write_text('not served', encoding='utf-8')
        self.server = make_server(self.root)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = self.server.preview_url
        self.origin = f'http://127.0.0.1:{self.server.server_port}'
        self.sc = self.get('api/scenes')['scenes'][0]

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.temp.cleanup()

    def get(self, route):
        with urlopen(self.url + route) as response:
            return json.load(response)

    def save(self, cfg, rev=None, origin=None, route='api/scenes/0'):
        req = Request(self.url + route,
                      data=json.dumps({'cfg': cfg, 'revision': rev or self.sc['revision']}).encode(),
                      headers={'Content-Type': 'application/json', 'Origin': origin or self.origin})
        with urlopen(req) as response:
            return json.load(response)

    def test_save_reload_preserves_project_fields(self):
        cfg = copy.deepcopy(self.cfg)
        cfg['elements'][0]['label'] = '浏览器修改'
        result = self.save(cfg)
        self.assertNotEqual(result['revision'], self.sc['revision'])
        reloaded = self.get('api/scenes')['scenes'][0]
        self.assertEqual(reloaded['cfg'], cfg)
        self.assertEqual(json.loads(self.path.read_text(encoding='utf-8')), cfg)

    def test_stale_save_does_not_overwrite(self):
        self.path.write_text(json.dumps({**self.cfg, 'external': True}), encoding='utf-8')
        with self.assertRaises(HTTPError) as result:
            self.save(self.cfg)
        self.assertEqual(result.exception.code, 409)
        self.assertTrue(json.loads(self.path.read_text())['external'])

    def test_out_of_bounds_rejected(self):
        cfg = copy.deepcopy(self.cfg)
        cfg['elements'][0]['region']['x'] = 5
        before = self.path.read_bytes()
        with self.assertRaises(HTTPError) as result:
            self.save(cfg)
        self.assertEqual(result.exception.code, 400)
        self.assertEqual(self.path.read_bytes(), before)

    def test_cross_origin_rejected(self):
        with self.assertRaises(HTTPError) as result:
            self.save(self.cfg, origin='https://example.com')
        self.assertEqual(result.exception.code, 403)

    def test_arbitrary_files_not_served(self):
        for route in ['private.txt', '../private.txt', 'images/99', 'api/scenes/../../private.txt']:
            with self.subTest(route=route), self.assertRaises(HTTPError) as result:
                urlopen(self.url + route)
            self.assertEqual(result.exception.code, 404)

    def test_unknown_scene_cannot_be_written(self):
        with self.assertRaises(HTTPError) as result:
            self.save(self.cfg, route='api/scenes/99')
        self.assertEqual(result.exception.code, 404)


if __name__ == '__main__':
    unittest.main()
