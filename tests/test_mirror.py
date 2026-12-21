import concurrent.futures
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mac'))
import album
from library import Library, captures, normalize, selection, GiB, key
from transport import private, validate_pair


def image(ident, kind='camera', added=None, size=3):
    return dict(id=ident, size=size, kind=kind, name='unsafe/../test.exe', album='../../.trash',
                added=added or 1000 + ident, taken=0, modified=ident, mime='image/jpeg')


class Phone:
    def __init__(self):
        self.endpoint = None
        self.data_set = [image(1)]
        self.requests = []

    def state(self):
        return str(len(self.data_set)), 1005

    def connect(self):
        self.endpoint = ('192.168.1.1', 47931)
        return self.state()

    def images(self):
        return self.data_set

    def data(self, row, thumb):
        self.requests.append((row['id'], thumb))
        return b'jpg' if thumb else b'x' * row['size']


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / 'album'
        self.phone = Phone()
        self.lib = Library(base / 'state', self.root, self.phone)
        self.cfg = dict(sync=True, capacity=1, clipboard=True)
        for k, v in [('prefs', self.cfg), ('count', 100), ('copy', 0)]:
            obj = patch.object(album, k, return_value=v)
            setattr(self, k, obj.start())
            self.addCleanup(obj.stop)
        self.m = album.Mirror(self.lib)
        self.addCleanup(self.m.pool.shutdown)

    def flush(self):
        self.m.pool.submit(lambda: None).result(timeout=5)

    def test_only_latest_capture(self):
        self.m.tick()
        self.copy.assert_not_called()
        self.phone.data_set += [image(2), image(3, 'screenshot'), image(4, 'other')]
        self.m.tick()
        self.flush()
        self.copy.assert_called_once_with(self.lib.originals / '3-3-3', 100)
        self.assertEqual(self.m.metrics['copied'], 1)
        self.assertEqual(self.phone.requests, [(3, False)])
        self.phone.data_set.append(image(5, 'other'))
        self.m.tick()
        self.flush()
        self.assertEqual(self.copy.call_count, 1)

    def test_reconnect_pause_and_sleep_skip_backlog(self):
        self.m.tick()
        self.cfg['sync'] = False
        self.m.tick()
        self.assertFalse(self.lib.online)
        self.phone.data_set.append(image(2))
        self.cfg['sync'] = True
        self.m.tick()
        self.phone.data_set.append(image(3))
        self.m.last_wall -= 3600
        self.m.last_attempt -= 10
        self.m.tick()
        self.m.reset('offline')
        self.phone.data_set.append(image(4))
        self.m.last_attempt -= 10
        self.m.tick()
        self.flush()
        self.copy.assert_not_called()
        self.assertEqual(len(self.lib.rows), 4)

    def test_clipboard_preservation(self):
        self.m.tick()
        self.copy.return_value = 3
        self.phone.data_set.append(image(2))
        self.m.tick()
        self.flush()
        self.assertEqual(self.m.metrics['copy_result'], 'preserved')
        self.assertEqual(self.m.metrics['copied'], 0)
        self.cfg['clipboard'] = False
        self.phone.data_set.append(image(3))
        self.m.tick()
        self.flush()
        self.assertEqual(self.copy.call_count, 1)
        self.assertEqual(len(self.lib.rows), 3)

    def test_ordering_quota_eviction_and_safety(self):
        self.lib.online = True
        rows = normalize([image(1, 'other'), image(2), image(3, 'screenshot')])
        self.lib.reconcile(rows, 6)
        self.assertEqual([r['id'] for r in self.lib.missing()], [3, 2])
        for row in rows:
            self.lib.fetch(row)
        self.assertEqual(self.lib.used, 6)
        self.assertFalse(self.lib.path(rows[-1]).exists())
        title = rows[0]['filename']
        first = self.root / ('01  ' + title)
        self.assertTrue(first.samefile(self.root / '屏幕截图' / title))
        self.assertTrue(first.samefile(self.root / '最近图片' / title))
        other = self.root / '相机' / rows[1]['filename']
        other.unlink()
        other.write_bytes(b'user copy')
        self.lib.reconcile(rows[:1], 3)
        self.assertEqual(other.read_bytes(), b'user copy')
        self.assertEqual(self.lib.used, 3)
        self.assertFalse(self.lib.path(rows[1]).exists())
        self.assertNotIn('/', rows[-1]['filename'])
        self.lib.online = False
        self.assertEqual(self.lib.fetch(rows[0]), b'xxx')
        with self.assertRaises(ConnectionError):
            self.lib.fetch(rows[1])

    def test_quota_on_restart_and_deduplicated_fetches(self):
        self.lib.online = True
        rows = normalize([image(1)])
        self.lib.reconcile(rows, GiB)
        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            self.assertEqual(list(pool.map(self.lib.fetch, rows * 6)), [b'xxx'] * 6)
        self.assertEqual(len(self.phone.requests), 1)
        self.lib.fetch(rows[0], True)
        again = Library(self.lib.base, self.root, self.phone)
        self.assertEqual(again.fetch(rows[0], True), b'jpg')
        self.assertEqual(again.used, 3)
        self.assertEqual(again.missing(), [])

    def test_policy(self):
        self.assertFalse(private('8.8.8.8'))
        self.assertFalse(private('127.0.0.1'))
        self.assertTrue(private('172.16.2.2'))
        self.assertFalse(private('not-an-address'))
        with self.assertRaises(ValueError):
            validate_pair({'token': 'x', 'sha256': '00'})
        data = normalize([image(1, added=70), image(2, 'other', 99)])
        self.assertIsNone(captures([], data, 100))
        self.assertEqual(len(selection(data, 5)), 1)


if __name__ == '__main__':
    unittest.main()
