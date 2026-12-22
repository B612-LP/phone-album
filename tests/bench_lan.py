#!/usr/bin/env python3
"""Opt-in paired phone benchmark, from Mac with the live service online.

Run `/opt/homebrew/opt/python@3.12/bin/python3.12 tests/bench_lan.py --run --model MODEL`.
Requires /usr/bin/python3 with Pillow + numpy, and adb. Adds temporary synthetic
images on this phone, then removes only those exact files. Do not take pictures,
change clipboard settings or disconnect during measurements. Uses installed code
and a private clipboard, not a second mass transfer. Times start at USB push
completion, not camera shutter; MediaStore can publish before the scan returns.
"""
import argparse
import contextlib
import hashlib
import os
from pathlib import Path
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid

APP = Path.home() / '.local/share/phone-album/app'
CLI = Path.home() / '.local/bin/phone-album'
sys.path.insert(0, str(APP))
import album
from library import Library, load
from transport import Phone, USB

SOURCES = {'camera': ('DCIM/Camera', 'IMG_', 'jpg'),
           'screenshot': ('Pictures/Screenshots', 'Screenshot_', 'png')}
CLOCK = time.monotonic


def generate(tmp):
    subprocess.run(['/usr/bin/python3', '-', str(tmp)], input=b'''
from PIL import Image, ImageDraw
import numpy as np, sys
from pathlib import Path
work = Path(sys.argv[1])
rng = np.random.default_rng(4512)
img = np.asarray(Image.fromarray(rng.integers(0,256,(375,500,3),dtype=np.uint8)).resize((4000,3000),3))
photo = Image.fromarray(np.clip(img.astype('int16') + rng.integers(-17,18,(3000,4000,1),dtype=np.int16),0,255).astype('uint8'))
photo.save(work/'camera.jpg', quality=82)
shot = Image.new('RGB',(1440,3200),'#f8f9fc')
d = ImageDraw.Draw(shot)
for y in range(50,3190,110):
    d.ellipse((40,y,114,y+74), fill='#538ce3')
    for j in range(2):
        x = 155
        for k in range(int(rng.integers(6,14))):
            w = int(rng.integers(30,130))
            d.rounded_rectangle((x,y+j*40,x+w,y+j*40+24), radius=4, fill=('#253547' if j==0 else '#93a2b3'))
            x += w+15
shot.paste(photo.resize((640,480)),(165,360))
shot.save(work/'screenshot.png')
''', check=True)


def target(model):
    lines = subprocess.check_output(['adb', 'devices', '-l'], text=True).splitlines()
    ids = [parts[0] for line in lines if len(parts := line.split()) > 2
           and parts[1] == 'device' and ('model:' + model) in parts]
    if len(ids) != 1:
        raise SystemExit('Connect exactly one authorized phone of the selected model')

    def adb(*args):
        try:
            return subprocess.check_output(['adb', '-s', ids[0], *args], timeout=15,
                                           stderr=subprocess.DEVNULL, text=True).strip()
        except subprocess.SubprocessError:
            raise RuntimeError('Phone command failed') from None

    if adb('shell', 'getprop', 'ro.product.model') != model:
        raise SystemExit('Device mismatch')
    return adb


def wait_for(fn, timeout=15, interval=.025):
    until = CLOCK() + timeout
    while CLOCK() < until:
        value = fn()
        if value:
            return value
        time.sleep(interval)
    raise TimeoutError('Timed out waiting for ' + fn.__name__)


@contextlib.contextmanager
def private_mirror(tmp, single):
    original = album.prefs
    settings = original()
    if not settings['sync'] or load(album.STATUS, {}).get('transport') != 'lan':
        raise SystemExit('Connect the production service via LAN first')
    os.environ['ALBUM_TEST_PASTEBOARD'] = 'local.spark.album.bench.' + uuid.uuid4().hex
    status = album.STATUS
    album.STATUS = tmp/'private-status.json'
    album.prefs = lambda: dict(settings, clipboard=True)
    phone = Phone(load(album.BASE/'pair.json', {}))
    phone.connect = lambda *args, **kwargs: Phone.connect(phone, allow_usb=False)
    lib = Library(tmp/'state', tmp/'private-album', phone)
    missing = lib.missing
    lib.missing = lambda: []  # Never backfill a second library.
    mirror = album.Mirror(lib)
    thread = threading.Thread(target=mirror.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: lib.online and phone.endpoint != USB and lib.rows)
        if settings['clipboard']:
            subprocess.run([CLI, 'toggle-clipboard'], check=True)
        if original()['clipboard']:
            raise RuntimeError('General clipboard not isolated')
        if single:
            # Measure the actual queue, not two Macs competing for Wi-Fi airtime.
            subprocess.run([CLI, 'toggle-sync'], check=True)
            wait_for(lambda: load(status, {}).get('state') == 'paused')
            initial_ids = {r['id'] for r in lib.rows}
            lib.missing = lambda: [r for r in missing() if r['id'] not in initial_ids]
        yield mirror, original
    finally:
        mirror.stop.set()
        if hasattr(mirror, 'wake'):
            mirror.wake.set()
        try:
            if single and not original()['sync']:
                subprocess.run([CLI, 'toggle-sync'], check=True)
                wait_for(lambda: load(status, {}).get('state') == 'connected')
        finally:
            album.prefs = original
            if original()['clipboard'] != settings['clipboard']:
                subprocess.run([CLI, 'toggle-clipboard'], check=True)
        thread.join(timeout=4)
        if thread.is_alive():
            raise RuntimeError('Private mirror shutdown delayed')
        print('Production clipboard setting restored:', original()['clipboard'] == settings['clipboard'], flush=True)


def board_size():
    board = os.environ['ALBUM_TEST_PASTEBOARD']
    if not board.startswith('local.spark.album.bench.'):
        raise RuntimeError('Not a private pasteboard')
    code = """ObjC.import('AppKit');
    function run(argv) {
        const pb = $.NSPasteboard.pasteboardWithName(argv[0]);
        const im = $.NSBitmapImageRep.imageRepWithData(pb.dataForType($.NSPasteboardTypePNG));
        return im.pixelsWide + 'x' + im.pixelsHigh;
    }"""
    return subprocess.check_output(['osascript', '-l', 'JavaScript', '-e', code, board],
                                   text=True, timeout=5).strip()


def sample(tmp, adb, m, original, kind, single):
    folder, prefix, ext = SOURCES[kind]
    base = '/storage/emulated/0/' + folder
    name = prefix + 'PhoneAlbumTest_' + uuid.uuid4().hex + '.' + ext
    remote = base + '/' + name
    local = tmp/(kind + '.' + ext)
    data = local.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if adb('shell', 'readlink', '-f', base) != base or adb('shell', f'test ! -e {remote} && echo free') != 'free':
        raise RuntimeError('Unsafe path; test cancelled')

    def scan():
        adb('shell', 'am', 'broadcast', '-a', 'android.intent.action.MEDIA_SCANNER_SCAN_FILE', '-d', 'file://' + remote)

    def match(rows):
        return next((r for r in rows if r['size'] == len(data) and r['kind'] == kind and r['id'] not in known), None)

    known = {r['id'] for r in m.lib.rows}
    count = m.metrics['copied']
    before = album.count()
    if original()['clipboard'] or m.phone.endpoint == USB or not m.lib.online:
        raise RuntimeError('Need private clipboard and active LAN')
    pushed = False
    try:
        start = CLOCK()
        adb('push', str(local), remote)
        pushed = True
        ready = CLOCK()
        scan()
        scanned = CLOCK()
        paste = finder = entry = None
        while CLOCK() < ready + 15:
            if not paste and m.metrics['copied'] > count:
                paste = CLOCK()
            if not entry:
                entry = match(m.lib.rows) or match(load(album.BASE/'index.json', []))
            if entry and not finder:
                matches = list((m.lib.root if single else album.ROOT).glob('??  * ' + str(entry['id']) + '.' + ext))
                if matches:
                    finder = CLOCK()
            if paste and finder:
                break
            time.sleep(.01)
        if not paste or not finder:
            raise RuntimeError(f'Failed: paste={bool(paste)} finder={bool(finder)} result={m.metrics.get("copy_result")}')
        if album.count() == before or m.metrics['copied'] != count + 1:
            raise RuntimeError('Ambiguous pasteboard result')
        if not any(r['name'] == name and r['id'] == entry['id'] for r in m.phone.images()):
            raise RuntimeError('Could not verify new MediaStore row')
        if matches[0].read_bytes() != data:
            raise RuntimeError('Original mismatch')
        size = board_size()
        if m.metrics.get('mode') == 'events' and size != {'camera':'2560x1920','screenshot':'1440x3200'}[kind]:
            raise RuntimeError('Unexpected clipboard resolution: ' + size)
        values = [ready-start, scanned-ready, paste-ready, finder-ready, paste-scanned]
        print(kind, size, len(data), 'bytes; USB / scan / paste / Finder / paste-after-scan (ms):',
              [round(t*1000) for t in values], flush=True)
        print('stages:', m.metrics.get('last_clip'), 'full scans:', m.metrics.get('full_scans'),
              'delta batches:', m.metrics.get('delta_batches'), flush=True)
        return values
    finally:
        if pushed:
            if (adb('shell', 'readlink', '-f', remote) != remote or remote != base + '/' + name
                    or adb('shell', 'sha256sum', remote).split()[0] != digest):
                raise RuntimeError('Path or digest changed; refusing cleanup')
            adb('shell', 'rm', remote)
            scan()
            wait_for(lambda: not match(m.lib.rows) and not match(load(album.BASE/'index.json', [])), interval=.1)
            wait_for(lambda: not any(r['name'] == name for r in m.phone.images()), interval=.5)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--run', required=True, action='store_true')
    p.add_argument('--rounds', type=int, choices=range(1, 6), default=3)
    p.add_argument('--model', required=True, help='exact model, as in adb devices -l')
    p.add_argument('--single', action='store_true', help='temporarily pause production sync; verify isolated Finder tree')
    a = p.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    adb = target(a.model)
    results = {k: [] for k in SOURCES}
    with tempfile.TemporaryDirectory(prefix='album-lan-') as root:
        tmp = Path(root)
        generate(tmp)
        with private_mirror(tmp, a.single) as (m, original):
            for i in range(a.rounds):
                for j, kind in enumerate(SOURCES):
                    # Vary phase relative to the older one-second polling cycle.
                    time.sleep((.13, .49, .84)[(i + j) % 3])
                    results[kind].append(sample(tmp, adb, m, original, kind, a.single))
    for kind, values in results.items():
        print(kind, 'medians (ms):', [round(1000*statistics.median(c)) for c in zip(*values)])


if __name__ == '__main__':
    main()
