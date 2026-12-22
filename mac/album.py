#!/usr/bin/env python3
"""phone-album: login service + small, local-only SwiftBar commands."""
import concurrent.futures
import fcntl
import http.client
import json
import os
from pathlib import Path
import queue
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time

from library import Library, captures, key, load, normalize, save, MiB, GiB
from transport import Phone, USB, Busy, NetworkChanges

BASE = Path.home() / '.local/share/phone-album'
ROOT = Path.home() / 'Pictures/手机相册'
HELPER = BASE / 'app/album-helper'
PREFS = BASE / 'settings.json'
STATUS = BASE / 'status.json'
LABEL = 'local.spark.phone-album'
FAILURES = (OSError, ValueError, KeyError, TypeError, http.client.HTTPException, subprocess.SubprocessError)


def prefs():
    return {'sync': True, 'clipboard': True, 'capacity': 1} | load(PREFS, {})


def count():
    return int(subprocess.check_output([HELPER, 'count'], timeout=3))


def copy(path, expected, kind, marker, token):
    command = 'screenshot' if kind == 'screenshot' else 'copy'
    return subprocess.run([HELPER, command, path, str(expected), marker, token], timeout=15).returncode


def merged(before, updates, removed):
    by_id = {r['id']: r for r in before}
    for ident in removed:
        by_id.pop(int(ident), None)
    by_id.update((r['id'], r) for r in updates)
    return sorted(by_id.values(), key=lambda r: (r['added'], r['id']), reverse=True)


def milliseconds(start, end):
    return round(1000 * (end - start), 1)


def publish(state):
    state.update(updated=time.time())
    save(STATUS, state)


class Mirror:
    def __init__(self, lib, network=None):
        self.network = network
        self.lib = lib
        self.phone = lib.phone
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.event = threading.Event()
        self.pending = None
        self.marker = lib.base / 'clip-generation'
        self.mount = None
        self.generation = None
        self.listener = None
        self.inbox = queue.Queue()
        self.last_ok = self.last_index = self.last_attempt = 0
        self.last_job = None
        self.last_wall = time.time()
        self.retry = 0
        self.last_config = prefs()
        self.metrics = {'state': 'offline', 'copied': 0, 'copy_result': 'none', 'error': None,
                        'full_scans': 0, 'event_replies': 0, 'delta_batches': 0}
        self.pool = concurrent.futures.ThreadPoolExecutor(2, thread_name_prefix='clipboard')

    def report(self):
        self.metrics.update(cached=round(self.lib.used / MiB, 1), items=len(self.lib.rows),
                            missing=len(self.lib.missing()), history=bool(self.mount and self.mount.mounted.is_set()),
                            transport=('usb' if self.phone.endpoint == USB else 'lan')
                            if self.lib.online else None)
        publish(dict(self.metrics))

    def fill(self):
        # Never compete with a new transfer. Screenshot bytes are reused in fetch().
        backoff = {}
        retry = None
        while not self.stop.is_set():
            self.event.wait(timeout=retry)
            self.event.clear()
            retry = None
            if not self.lib.online or self.pending:
                continue
            for row in self.lib.missing():
                if not self.lib.online or self.pending or self.event.is_set() or self.stop.is_set():
                    break
                if backoff.get(key(row), 0) > time.monotonic():
                    retry = 30
                    continue
                try:
                    self.lib.fetch(row)
                    backoff.pop(key(row), None)
                except FAILURES as e:
                    self.metrics['cache_error'] = type(e).__name__
                    backoff[key(row)] = time.monotonic() + 30
                    retry = 30
                    if isinstance(e, (TimeoutError, ConnectionRefusedError)):
                        break
            self.wake.set()

    def cancel_clip(self):
        with self.lock:
            if self.pending:
                self.marker.unlink(missing_ok=True)
                self.pending = None
                self.event.set()

    def schedule(self, row, arrived):
        self.cancel_clip()
        try:
            expected = count()
        except FAILURES as exc:
            self.metrics['copy_result'] = type(exc).__name__
            return None
        token = secrets.token_hex(16)
        indexed = threading.Event()
        save(self.marker, token.encode('ascii'))
        self.pending = (row, expected, arrived, token, indexed)
        self.last_job = self.pool.submit(self.paste, self.pending)
        return indexed

    def preview(self, job):
        # The phone has one decoder slot. During a burst it may still be encoding
        # a superseded shot. Only the newest job may retry, never a stale preview.
        for delay in (.08, .16, .32, .64, 0):
            if self.pending is not job or self.stop.is_set():
                return None
            try:
                return self.phone.clip(job[0])
            except Busy:
                if not delay:
                    raise
                self.stop.wait(delay)

    def paste(self, job):
        row, expected, arrived, token, indexed = job
        try:
            if self.pending is not job or not self.lib.online:
                return
            started = time.monotonic()
            scaled = row['kind'] == 'camera' and self.listener is not None
            try:
                data = self.preview(job) if scaled else self.phone.data(row, False)
            except FAILURES:
                if not scaled or self.pending is not job:
                    raise
                # If Android cannot decode a camera format, retain the Finder original.
                self.metrics['copy_result'] = 'preview_unavailable'
                return
            downloaded = time.monotonic()
            if not data or (not scaled and len(data) != row['size']):
                raise ValueError('Incomplete image')
            cfg = prefs()
            if (self.pending is not job or not self.lib.online or not cfg['sync'] or
                    not cfg['clipboard'] or downloaded - arrived > 12):
                return
            with tempfile.NamedTemporaryFile(dir=self.lib.base, prefix='.paste-') as tmp:
                tmp.write(data)
                tmp.flush()
                result = copy(Path(tmp.name), expected, row['kind'], self.marker, token)
            finished = time.monotonic()
            if self.pending is not job:
                return
            self.metrics['last_clip'] = dict(kind=row['kind'], bytes=len(data),
                queue_ms=milliseconds(arrived, started), transfer_ms=milliseconds(started, downloaded),
                paste_ms=milliseconds(downloaded, finished), total_ms=milliseconds(arrived, finished))
            self.metrics['copy_result'] = {0: 'ok', 3: 'preserved'}.get(result, 'unavailable')
            if result == 0:
                self.metrics['copied'] += 1
            # Photos use a distinct full-resolution transfer. Screenshots need only one.
            if not scaled and indexed.wait(5) and key(row) in self.lib.wanted:
                self.lib.fetch(row, prefetched=data)
        except FAILURES as e:
            if self.pending is job:
                self.metrics['copy_result'] = type(e).__name__
        finally:
            with self.lock:
                if self.pending is job:
                    self.pending = None
                    self.event.set()
                    self.wake.set()

    def listen(self, listener, cursor):
        # One outstanding long wait. Its thread owns a distinct, pinned TLS connection.
        while self.listener is listener and not self.stop.is_set():
            try:
                delta = self.phone.events(cursor)
                cursor = delta['cursor']
            except FAILURES as exc:
                self.inbox.put((listener, exc, time.monotonic()))
                self.wake.set()
                return
            self.inbox.put((listener, delta, time.monotonic()))
            self.wake.set()

    def reset(self, state):
        if self.listener:
            self.listener = None
            self.phone.interrupt()
        self.cancel_clip()
        self.lib.online = False
        self.phone.endpoint = None
        self.generation = None
        self.metrics.update(state=state, mode=None)

    def apply(self, rows, phone_time, arrived, allow_clip, incremental=False):
        if rows == self.lib.rows:
            return
        indexed = None
        new = captures(self.lib.rows, rows, phone_time) if allow_clip else None
        if new and self.last_config['clipboard'] and new['size'] <= 512 * MiB:
            indexed = self.schedule(new, arrived)
        else:
            pending = self.pending
            if pending and not any(r['id'] == pending[0]['id'] for r in rows):
                self.cancel_clip()
        try:
            self.lib.reconcile(rows, self.last_config['capacity'] * GiB, incremental=incremental)
            if self.mount:
                self.mount.refresh()
        finally:
            if indexed:
                indexed.set()
        self.event.set()

    def scan(self, phone_time, allow_clip=False):
        start = time.monotonic()
        rows = normalize(self.phone.images())
        self.metrics['full_scans'] += 1
        self.apply(rows, phone_time, start, allow_clip)
        self.last_index = time.monotonic()
        self.event.set()

    def receive(self):
        while True:
            try:
                listener, delta, arrived = self.inbox.get_nowait()
            except queue.Empty:
                break
            if listener is not self.listener:
                continue
            if isinstance(delta, Exception):
                raise delta
            self.metrics['event_replies'] += 1
            phone_time = int(delta['now']) / 1000
            self.last_ok = time.monotonic()
            if delta['reset']:
                self.cancel_clip()
                self.scan(phone_time)
            elif delta['rows'] or delta['removed']:
                rows = merged(self.lib.rows, normalize(delta['rows']), delta['removed'])
                self.metrics['delta_batches'] += 1
                self.apply(rows, phone_time, arrived, self.last_ok - arrived < 5, incremental=True)
        if time.monotonic() - self.last_index >= 1800:
            self.scan(0)  # rare repair of silent deletes; never replay a capture

    def tick(self):
        cfg = prefs()
        now = time.monotonic()
        elapsed = time.time() - self.last_wall
        self.last_wall = time.time()
        pending = self.pending
        if not cfg['clipboard'] or (pending and now - pending[2] > 12):
            self.cancel_clip()
        if cfg['capacity'] != self.last_config['capacity']:
            self.lib.reconcile(self.lib.rows, cfg['capacity'] * GiB, persist=False)
            self.event.set()
        self.last_config = cfg
        if not cfg['sync']:
            self.reset('paused')
            self.last_attempt = self.retry = 0
            return
        if elapsed > 8 or (self.network and self.network.changed() and self.phone.route_changed()):
            self.reset('offline')  # wake or network switch: reconnect without replaying a backlog
            self.last_attempt = self.retry = 0
        if not self.lib.online:
            if now - self.last_attempt < self.retry:
                return
            self.last_attempt = now
            state = self.phone.connect()
            if not state:
                self.metrics['state'] = 'offline'
                self.retry = min(60, max(2, self.retry * 2))
                return
            self.generation, phone_time = state
            self.lib.online = True
            self.metrics.update(state='connected', error=None, mode='legacy')
            cursor = getattr(self.phone, 'cursor', None)
            self.scan(phone_time)
            self.retry = 0
            if cursor:
                self.metrics['mode'] = 'events'
                self.listener = object()
                threading.Thread(target=self.listen, args=(self.listener, cursor),
                                 daemon=True, name='events').start()
        elif self.listener:
            self.receive()
            return
        else:
            # Compatibility while Android 1.0 is still installed.
            generation, phone_time = self.phone.state()
            if generation != self.generation or now - self.last_index >= 120:
                self.scan(phone_time, now - self.last_ok < 5)
                self.generation = generation
        self.last_ok = time.monotonic()

    def run(self):
        threading.Thread(target=self.fill, name='cache', daemon=True).start()
        last_report = 0
        last = None
        while not self.stop.is_set():
            self.wake.clear()
            try:
                self.tick()
            except FAILURES as e:
                self.metrics['error'] = type(e).__name__
                self.reset('offline')
                self.last_attempt = time.monotonic()
                self.retry = min(60, max(2, self.retry * 2))
            now = time.monotonic()
            state = (self.metrics['state'], self.metrics['copied'], self.metrics['copy_result'],
                     self.lib.used, len(self.lib.rows), bool(self.mount and self.mount.mounted.is_set()))
            if now - last_report >= 60 or (last != state and (not last or last[:3] != state[:3] or now - last_report >= 2)):
                self.report()
                last_report, last = now, state
            self.wake.wait(1 if self.metrics.get('mode') == 'legacy' else 2)
        self.reset('offline')
        self.event.set()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.report()


def service():
    import history
    with (BASE / 'run.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pair_path = BASE / 'pair.json'
        waiting = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: waiting.set())
        while not pair_path.exists():
            publish({'state': 'offline', 'error': 'not_paired'})
            if waiting.wait(3):
                return
        phone = Phone(load(pair_path, {}))
        lib = Library(BASE, ROOT, phone, prefs()['capacity'] * GiB)
        mirror = Mirror(lib, NetworkChanges())
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: mirror.stop.set())
        mount = None
        try:
            try:
                mount = mirror.mount = history.start(ROOT / '历史相册', lambda: lib.rows, lib.fetch)
            except Exception as e:
                mirror.metrics['history_error'] = type(e).__name__
            mirror.run()
        finally:
            mirror.network.close()
            if mount:
                mount.close()


def cli(args):
    os.umask(0o077)
    action = args[0] if args else 'status'
    if action == 'serve':
        return service()
    cfg = prefs()
    status = load(STATUS, {})
    if time.time() - status.get('updated', 0) > 80:
        status.update(state='offline', transport=None)
    if not cfg['sync']:
        status['state'] = 'paused'
    if action == 'menu':
        print(status['state'], str(cfg['clipboard']).lower(), f"{status.get('cached', 0):.0f} MiB",
              cfg['capacity'], str(cfg['sync']).lower(), sep='\t')
    elif action == 'status':
        print(json.dumps(status | cfg, ensure_ascii=False, indent=2))
    elif action == 'open':
        subprocess.run(['/usr/bin/open', ROOT], check=True)
    elif action in ('toggle-clipboard', 'toggle-sync', 'capacity'):
        with (BASE / 'settings.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            cfg = prefs()
            if action == 'capacity':
                if len(args) != 2 or args[1] not in ('1', '2', '5', '10'):
                    raise SystemExit('capacity 1|2|5|10')
                cfg['capacity'] = int(args[1])
            else:
                field = action.split('-')[1]
                cfg[field] = not cfg[field]
            save(PREFS, cfg)
            if not cfg['sync'] or not cfg['clipboard']:
                (BASE / 'clip-generation').unlink(missing_ok=True)
    else:
        raise SystemExit('phone-album [status|open|toggle-clipboard|toggle-sync|capacity 1|2|5|10]')


if __name__ == '__main__':
    cli(sys.argv[1:])
