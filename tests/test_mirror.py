import concurrent.futures
import json
from pathlib import Path
import sys
import tempfile
import threading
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
        if self.m.last_job:
            self.m.last_job.result(timeout=5)

    def test_only_latest_capture(self):
        self.m.tick()
        self.copy.assert_not_called()
        self.phone.data_set += [image(2), image(3, 'screenshot'), image(4, 'other')]
        self.m.tick()
        self.flush()
        self.copy.assert_called_once()
        path, expected, kind, marker, token = self.copy.call_args.args
        self.assertEqual((expected, kind, marker.read_text()), (100, 'screenshot', token))
        self.assertFalse(path.exists())
        self.assertEqual((self.lib.originals / '3-3-3').read_bytes(), b'xxx')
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

    def delta(self, *rows, removed=(), reset=False, delay=0):
        msg = dict(rows=list(rows), removed=list(removed), reset=reset, now=1005000)
        self.m.inbox.put((self.m.listener, msg, time.monotonic() - delay))
        self.m.tick()

    def test_incremental_preview_and_partial_deletes(self):
        self.m.tick()
        self.m.listener = object()
        self.phone.clip = lambda row: b'scaled'
        self.delta(image(2), image(3, 'other'), removed=[1, 2])
        self.flush()
        self.assertEqual(self.m.metrics['last_clip']['bytes'], 6)
        self.assertEqual(self.m.metrics['full_scans'], 1)
        self.assertEqual(self.phone.requests, [])
        self.assertEqual([r['id'] for r in self.lib.rows], [3, 2])
        camera = self.lib.rows[1]
        self.assertFalse(self.lib.path(camera).exists())
        self.assertEqual(self.lib.fetch(camera), b'xxx')
        self.delta(image(2))
        self.delta(image(2, size=4))
        self.delta(image(4, 'other'))
        self.delta(image(5, 'screenshot'), delay=10)
        self.flush()
        self.copy.assert_called_once()
        self.delta(reset=True)
        self.assertEqual(self.m.metrics['full_scans'], 2)
        self.assertEqual([r['id'] for r in self.lib.rows], [1])
        self.copy.assert_called_once()

    def test_capture_preempts_reconciliation_and_second_wins(self):
        self.m.tick()
        self.m.listener = object()
        release = threading.Event()
        started = threading.Event()
        def clip(row):
            started.set()
            release.wait(3)
            return b'preview'
        self.phone.clip = clip
        reconcile = self.lib.reconcile
        def check_order(*args, **kwargs):
            self.assertTrue(started.wait(2))
            reconcile(*args, **kwargs)
        with patch.object(self.lib, 'reconcile', check_order):
            self.delta(image(2))
        stale, marker = self.m.last_job, self.m.marker.read_bytes()
        try:
            self.delta(image(3, 'screenshot'))
            self.flush()
            self.assertNotEqual(marker, self.m.marker.read_bytes())
        finally:
            release.set()
        stale.result(timeout=2)
        self.copy.assert_called_once()
        self.assertEqual(self.copy.call_args.args[2], 'screenshot')
        self.assertEqual(self.phone.requests, [(3, False)])
        self.assertEqual(self.lib.path(self.lib.rows[0]).read_bytes(), b'xxx')

    def test_busy_decoder_retry_and_deleted_pending_cancel(self):
        self.m.tick()
        self.m.listener = object()
        with patch.object(self.phone, 'clip', create=True, side_effect=[album.Busy(), b'jpeg']):
            self.delta(image(2))
            self.flush()
        self.copy.assert_called_once()
        release = threading.Event()
        self.phone.clip = lambda row: release.wait(2) and b'jpeg'
        self.delta(image(3))
        self.delta(removed=[3])
        release.set()
        self.flush()
        self.assertFalse(self.m.marker.exists())
        self.copy.assert_called_once()

    def test_hotspot_change_breaks_backoff_without_pasting_backlog(self):
        self.m.last_attempt = time.monotonic()
        self.m.retry = 60
        self.m.tick()
        self.assertFalse(self.lib.online)
        self.phone.route_changed = lambda: True
        self.m.network = type('Network', (), {'changed': lambda self: True})()
        self.phone.data_set.append(image(2))
        self.m.tick()
        self.assertTrue(self.lib.online)
        self.assertEqual(self.m.retry, 0)
        self.copy.assert_not_called()

    def test_event_disconnect_and_replay_fence(self):
        self.m.tick()
        old = object()
        self.m.listener = object()
        self.m.inbox.put((old, ConnectionError(), 0))
        self.m.tick()
        self.assertTrue(self.lib.online)
        self.m.inbox.put((self.m.listener, ConnectionError(), 0))
        with self.assertRaises(ConnectionError):
            self.m.tick()
        self.copy.assert_not_called()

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
