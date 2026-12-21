#!/usr/bin/env python3
"""phone-album: login service + small, local-only SwiftBar commands."""
import concurrent.futures
import contextlib
import fcntl
import http.client
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

from library import Library, captures, key, load, normalize, save, MiB, GiB
from transport import Phone, USB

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


def copy(path, expected):
    return subprocess.run([HELPER, 'copy', path, str(expected)], timeout=15).returncode


def publish(state):
    state.update(updated=time.time())
    save(STATUS, state)


class Mirror:
    def __init__(self, lib):
        self.lib = lib
        self.phone = lib.phone
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.event = threading.Event()
        self.pending = None
        self.mount = None
        self.generation = None
        self.last_ok = self.last_index = self.last_attempt = self.last_probe = 0
        self.last_config = prefs()
        self.metrics = {'state': 'offline', 'copied': 0, 'copy_result': 'none', 'error': None}
        self.pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix='clipboard')

    def report(self):
        self.metrics.update(cached=round(self.lib.used / MiB, 1), items=len(self.lib.rows),
                            missing=len(self.lib.missing()), history=os.path.ismount(ROOT / '历史相册'),
                            transport=('usb' if self.phone.endpoint == USB else 'lan')
                            if self.lib.online else None)
        publish(self.metrics)

    def fill(self):
        # Independent from state checks: a first sync must never block a new capture.
        backoff = {}
        while not self.stop.is_set():
            self.event.wait(timeout=10)
            self.event.clear()
            if not self.lib.online:
                continue
            for row in self.lib.missing():
                if not self.lib.online or self.event.is_set() or self.stop.is_set():
                    break
                if backoff.get(key(row), 0) > time.monotonic():
                    continue
                try:
                    self.lib.fetch(row)
                except FAILURES as e:
                    self.metrics['cache_error'] = type(e).__name__
                    backoff[key(row)] = time.monotonic() + 30
                    if isinstance(e, (TimeoutError, ConnectionRefusedError)):
                        break

    def paste(self, job):
        row, expected, expires = job
        try:
            if self.pending is not job or not self.lib.online:
                return
            self.lib.fetch(row)
            with self.lock:
                cfg = prefs()
                if (self.pending is not job or not self.lib.online or not cfg['sync'] or
                        not cfg['clipboard'] or time.monotonic() > expires):
                    return
                result = copy(self.lib.path(row), expected)
                self.metrics['copy_result'] = {0: 'ok', 3: 'preserved'}.get(result, 'unavailable')
                if result == 0:
                    self.metrics['copied'] += 1
        except FAILURES as e:
            self.metrics['copy_result'] = type(e).__name__

    def reset(self, state):
        with self.lock:
            self.pending = None
            self.lib.online = False
            self.phone.endpoint = None
            self.generation = None
            self.metrics['state'] = state

    def tick(self):
        cfg = prefs()
        now = time.monotonic()
        quota = cfg['capacity'] * GiB
        if not cfg['clipboard']:
            self.pending = None
        if cfg['capacity'] != self.last_config['capacity']:
            self.lib.reconcile(self.lib.rows, quota, persist=False)
            self.event.set()
        self.last_config = cfg
        if not cfg['sync']:
            self.reset('paused')
            self.last_attempt = 0
            return
        if self.lib.online and (now - self.last_ok > 6 or time.time() - self.last_wall > 6):
            self.reset('offline')  # wake from system sleep; never paste the backlog
        fresh = not self.lib.online
        if fresh:
            if now - self.last_attempt < 4:
                return
            self.last_attempt = self.last_probe = now
            state = self.phone.connect()
            if not state:
                self.metrics['state'] = 'offline'
                return
        else:
            state = None
            if self.phone.endpoint == USB and now - self.last_probe >= 12:
                self.last_probe = now
                state = self.phone.connect(allow_usb=False)
            if not state:
                state = self.phone.state()
        generation, phone_time = state
        self.lib.online = True
        self.metrics.update(state='connected', error=None)
        if fresh or generation != self.generation or now - self.last_index >= 120:
            expected = None
            if not fresh and cfg['clipboard'] and now - self.last_ok < 5:
                with contextlib.suppress(*FAILURES):
                    expected = count()
            rows = normalize(self.phone.images())
            new = captures(self.lib.rows, rows, phone_time) if expected is not None else None
            if rows != self.lib.rows:
                self.lib.reconcile(rows, quota)
                if self.mount:
                    self.mount.refresh()
            if new and key(new) in self.lib.wanted:
                with self.lock:
                    self.pending = (new, expected, time.monotonic() + 12)
                    self.pool.submit(self.paste, self.pending)
            self.generation = generation
            self.last_index = now
            self.event.set()
        self.last_ok, self.last_wall = time.monotonic(), time.time()

    def run(self):
        threading.Thread(target=self.fill, name='cache', daemon=True).start()
        last_report = 0
        while not self.stop.is_set():
            try:
                self.tick()
            except FAILURES as e:
                self.metrics['error'] = type(e).__name__
                self.reset('offline')
            if time.monotonic() - last_report >= 3:
                self.report()
                last_report = time.monotonic()
            self.stop.wait(1)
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
        mirror = Mirror(lib)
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
            if mount:
                mount.close()


def cli(args):
    os.umask(0o077)
    action = args[0] if args else 'status'
    if action == 'serve':
        return service()
    cfg = prefs()
    status = load(STATUS, {})
    if time.time() - status.get('updated', 0) > 15:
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
    else:
        raise SystemExit('phone-album [status|open|toggle-clipboard|toggle-sync|capacity 1|2|5|10]')


if __name__ == '__main__':
    cli(sys.argv[1:])
