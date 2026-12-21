"""Run with PHONE_ALBUM_TEST_MOUNT=1 on macOS to include native integration."""
import http.client
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote, unquote
import xml.etree.ElementTree as ET
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mac'))
import history
from library import normalize


def png():
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    header = struct.pack('>2I5B', 8, 8, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) +
            chunk(b'IDAT', zlib.compress((b'\0' + b'\xff\x33\x77' * 8) * 8)) + chunk(b'IEND', b''))


ORIGINAL = png()
ROWS = normalize([dict(id=i, kind=kind, album='Café 50% & #1', size=len(ORIGINAL),
                       added=1796171280, modified=1796171280, mime='image/png')
                  for i, kind in enumerate(['camera', 'screenshot', 'other'], 1)])
PHOTO = '全部图片/2026-12/' + ROWS[0]['filename']
PREVIEW = '缩略图/2026-12/' + Path(ROWS[0]['filename']).stem + '.jpg'


class DavTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.rows = list(ROWS)

        def fetch(row, thumb):
            self.calls.append((row['id'], thumb))
            return b'preview' if thumb else ORIGINAL

        with patch.object(history, 'PORT', 0):
            self.server = history._Server(lambda: self.rows, fetch)
        worker = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, auth=True, **headers):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            if auth:
                headers['Authorization'] = self.server.auth
            target = path if path.startswith('/') else self.server.prefix + quote(path)
            conn.request(method, target, headers=headers)
            res = conn.getresponse()
            return res.status, res.headers, res.read()
        finally:
            conn.close()

    def listing(self, path):
        status, _, data = self.request('PROPFIND', path, Depth='1')
        self.assertEqual(status, 207)
        return [unquote(e.text)[len(self.server.prefix):] for e in ET.fromstring(data).iter('{DAV:}href')]

    def test_private_and_read_only(self):
        self.assertEqual(self.server.server_address[0], '127.0.0.1')
        self.assertNotIn(self.server.password.decode(), self.server.url)
        self.assertEqual(self.request('GET', '/')[0], 404)
        self.assertEqual(self.request('GET', PHOTO, auth=False)[0], 401)
        self.assertEqual(self.request('OPTIONS', '')[1]['DAV'], '1')
        for method in ['PUT', 'DELETE', 'MKCOL', 'MOVE', 'PROPPATCH', 'LOCK']:
            self.assertEqual(self.request(method, PHOTO)[0], 405)
        for path in ['../', '../index.json', '全部图片/../index.json', '._.DS_Store']:
            self.assertEqual(self.request('GET', path)[0], 404)
        self.assertEqual(self.request('PROPFIND', '', Depth='infinity')[0], 403)
        self.assertEqual(self.calls, [])

    def test_directory_listing_and_original_head_do_not_fetch(self):
        self.assertEqual(self.listing(''), ['', '全部图片/', '相机/', '屏幕截图/', '其他相册/', '缩略图/'])
        self.assertIn(PHOTO, self.listing('全部图片/2026-12'))
        self.assertIn(PREVIEW, self.listing('缩略图/2026-12'))
        self.assertIn('其他相册/Café 50% & #1/', self.listing('其他相册'))
        for row in ROWS:
            group = {'camera': '相机', 'screenshot': '屏幕截图', 'other': '其他相册/Café 50% & #1'}[row['kind']]
            month = group + '/2026-12'
            self.assertIn(month + '/' + row['filename'], self.listing(month))
        status, headers, data = self.request('HEAD', PHOTO)
        self.assertEqual((status, headers['Content-Length'], data), (200, str(len(ORIGINAL)), b''))
        self.assertEqual(self.calls, [])

    def test_original_preview_and_ranges(self):
        self.assertEqual(self.request('GET', PHOTO)[2], ORIGINAL)
        self.assertEqual(self.request('GET', PREVIEW)[2], b'preview')
        self.assertEqual(self.calls, [(ROWS[0]['id'], False), (ROWS[0]['id'], True)])
        for extent, expected in [('2-5', ORIGINAL[2:6]), ('7-', ORIGINAL[7:]), ('-3', ORIGINAL[-3:])]:
            status, headers, data = self.request('GET', PHOTO, Range='bytes=' + extent)
            self.assertEqual((status, data), (206, expected))
            self.assertIn('Content-Range', headers)
        self.assertEqual(self.request('GET', PHOTO, Range='bytes=9999-')[0], 416)

    def test_unavailable_images_never_return_placeholders(self):
        def offline(*args):
            raise ConnectionError('offline')
        self.server.fetch = offline
        self.assertEqual(self.request('GET', PHOTO)[0], 403)
        self.assertEqual(self.request('GET', PREVIEW)[0], 403)
        self.server.fetch = lambda *args: b'truncated'
        self.assertEqual(self.request('GET', PHOTO)[0], 403)


@unittest.skipUnless(sys.platform == 'darwin' and os.getenv('PHONE_ALBUM_TEST_MOUNT') == '1',
                     'opt in to mounting an isolated mock album on macOS')
class NativeTests(unittest.TestCase):
    def test_finder_files(self):
        with tempfile.TemporaryDirectory(prefix='phone-album-test-') as tmp:
            root = Path(tmp).resolve()
            path = root / '历史相册'
            (root / 'mock.png').write_bytes(ORIGINAL)
            subprocess.run(['/usr/bin/sips', '-s', 'format', 'jpeg', root / 'mock.png',
                            '--out', root / 'thumb.jpg'], check=True, stdout=subprocess.DEVNULL)
            thumb = (root / 'thumb.jpg').read_bytes()
            calls = []

            def fetch(row, preview):
                calls.append((row['id'], preview))
                return thumb if preview else ORIGINAL

            rows = list(ROWS)
            # Never compete for a running instance's fixed port.
            with patch.object(history, 'PORT', 0):
                handle = history.start(path, lambda: rows, fetch)
            try:
                self.assertTrue(handle.mounted.wait(15), handle.error)
                self.assertTrue(os.path.ismount(path))
                self.assertEqual(path.stat().st_mode & 0o077, 0)
                self.assertEqual((path / PHOTO).stat().st_size, len(ORIGINAL))
                self.assertEqual(len(list((path / '缩略图/2026-12').iterdir())), len(rows))
                self.assertEqual(calls, [])
                with self.assertRaises(OSError):
                    (path / 'new').write_bytes(b'must not be created')
                # Use the native content-type and image loading APIs, without
                # opening a panel or changing Finder / Quick Look settings.
                swift = '''
import AppKit
import UniformTypeIdentifiers
let mount = URL(fileURLWithPath: CommandLine.arguments[1])
let children = try FileManager.default.contentsOfDirectory(at: mount.deletingLastPathComponent(), includingPropertiesForKeys: nil, options: .skipsHiddenFiles)
precondition(children.contains { $0.lastPathComponent == mount.lastPathComponent })
for path in CommandLine.arguments.dropFirst(2) {
    let url = URL(fileURLWithPath: path)
    let attrs = try url.resourceValues(forKeys: [.contentTypeKey, .isReadableKey, .isRegularFileKey, .isHiddenKey])
    precondition(attrs.contentType?.conforms(to: .image) == true && attrs.isReadable == true && attrs.isRegularFile == true && attrs.isHidden != true)
    precondition(NSImage(contentsOf: url)?.isValid == true)
}
'''
                subprocess.run(['/usr/bin/swift', '-', path, path / PHOTO, path / PREVIEW],
                               input=swift.encode(), timeout=90, check=True)
                self.assertEqual((path / PHOTO).read_bytes(), ORIGINAL)
                self.assertEqual((path / PREVIEW).read_bytes(), thumb)
                self.assertEqual({preview for _, preview in calls}, {False, True})
                uncached = next((path / '相机/2026-12').iterdir())
                with patch.object(handle.server, 'fetch', side_effect=ConnectionError) as offline:
                    with self.assertRaises(OSError):
                        uncached.read_bytes()
                    self.assertEqual(offline.call_count, 1)
                self.assertEqual(uncached.read_bytes(), ORIGINAL)
                rows.clear()
                handle.refresh()
                self.assertNotIn('全部图片/2026-12', handle.server.catalog()[0])
            finally:
                handle.close()
                self.assertFalse(os.path.ismount(path))
            self.assertIsNone(handle.error)
