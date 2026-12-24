"""Exercise the optional CLI against an isolated, synthetic Phone Album home."""
from datetime import datetime
import io
import json
import os
from pathlib import Path
import site
import subprocess
import sys
import tempfile
import time
import unittest

try:
    from PIL import Image
except ImportError:
    Image = None

REPO = Path(__file__).resolve().parents[1]
CLI = REPO / 'skills/phone-album/scripts/album.py'
sys.path.insert(0, str(REPO / 'mac'))
from library import key, normalize, save


class AlbumSkill(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.base = self.home / '.local/share/phone-album'
        self.root = self.home / 'Pictures/手机相册'
        (self.base / 'originals').mkdir(parents=True)
        (self.root / '最近图片').mkdir(parents=True)
        at = int(datetime(2026, 1, 2, 14).timestamp())
        self.rows = normalize([dict(id=i, size=3, added=at + delta, kind=kind, mime='image/png')
                               for i, delta, kind in [(91, -1, 'other'), (31, 0, 'screenshot'),
                                                      (32, 0, 'camera'), (8, 60, 'screenshot')]])
        save(self.base / 'index.json', self.rows)

    def run_cli(self, *args, fail=False):
        env = dict(os.environ, HOME=str(self.home), TMPDIR=str(self.home), PYTHONUSERBASE=site.getuserbase())
        p = subprocess.run([sys.executable, str(CLI), *args], cwd=self.home, env=env,
                           text=True, capture_output=True, timeout=10)
        if fail:
            self.assertNotEqual(p.returncode, 0)
            return p.stderr
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_selection(self):
        first = self.run_cli('list', '--kind', 'screenshot', '--limit', '1')
        self.assertEqual(first['items'][0]['id'], 8)
        self.assertTrue(first['more'])
        for opts, expected in [(['--before', '8', '--kind', 'screenshot'], [31]),
                               (['--after', '31'], [8, 32]), (['--after', '8'], []),
                               (['--since', '2026-01-02 14:00', '--until', '2026-01-02 14:01'], [32, 31])]:
            self.assertEqual([i['id'] for i in self.run_cli('list', *opts)['items']], expected)
        self.assertIn('cursor', self.run_cli('list', '--after', '404', fail=True))
        self.run_cli('preview', '--limit', '0', fail=True)

    def test_cached_and_missing(self):
        row = self.rows[0]
        src = self.base / 'originals' / key(row)
        src.write_bytes(b'abc')
        link = self.root / '最近图片' / row['filename']
        os.link(src, link)
        got = self.run_cli('get', '91', '8', '404')
        self.assertEqual(got['state'], 'offline')
        a, b, c = got['items']
        self.assertEqual((a['error'], b['path'], c['error']), ('not_available', str(link), 'not_indexed'))
        row['filename'] = '../escape.png'
        save(self.base / 'index.json', self.rows)
        self.assertIn('unsafe', self.run_cli('get', '8', fail=True))

    def test_history_only_when_connected(self):
        image = self.root / '历史相册/全部图片/2026-01' / self.rows[-1]['filename']
        image.parent.mkdir(parents=True)
        image.write_bytes(b'abc')
        for age, state in [(100, 'offline'), (0, 'connected')]:
            save(self.base / 'status.json', dict(state='connected', history=True, updated=time.time()-age))
            got = self.run_cli('get', '91')
            self.assertEqual(got['state'], state)
            self.assertEqual(got['items'][0].get('path'), str(image) if not age else None)
        save(self.base / 'settings.json', dict(sync=False))
        self.assertNotIn('sheet', self.run_cli('preview'))

    @unittest.skipUnless(Image and sys.platform == 'darwin', 'Optional macOS Pillow preview')
    def test_sheet(self):
        (self.base / 'thumbs').mkdir()
        for row, color in zip(self.rows, ['red', 'blue']):
            with io.BytesIO() as data:
                Image.new('RGB', (180, 300), color).save(data, 'PNG')
                (self.base / 'thumbs' / key(row)).write_bytes(data.getvalue())
        result = self.run_cli('preview')
        path = Path(result['sheet'])
        self.assertEqual(path.parent.resolve(), self.home)
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual(result['items'][2]['error'], 'not_available')
        with Image.open(path) as sheet:
            self.assertEqual(sheet.size, (1280, 400))
            self.assertGreater(sheet.getpixel((160, 210))[0], 240)
            self.assertGreater(sheet.getpixel((480, 210))[2], 240)


if __name__ == '__main__':
    unittest.main()
