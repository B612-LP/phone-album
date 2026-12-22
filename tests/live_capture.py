"""Opt-in integration on a paired phone: insert and remove only a unique synthetic PNG.

Uses a private pasteboard in this process. The login agent's automatic clipboard must
be switched OFF for the duration. Never reads the general clipboard contents.
"""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mac'))
import album
from library import Library, load
from transport import Phone, USB
from test_history import ORIGINAL


def adb(*args):
    return subprocess.check_output(['adb', '-d', *args], timeout=10, stderr=subprocess.DEVNULL).decode().strip()


def scan(path):
    adb('shell', 'am', 'broadcast', '-a', 'android.intent.action.MEDIA_SCANNER_SCAN_FILE',
        '-d', 'file://' + path)


def probe():
    if album.prefs()['clipboard'] or not album.prefs()['sync']:
        raise SystemExit('For this test turn automatic clipboard off and leave sync enabled')
    suffix = uuid.uuid4().hex
    os.environ['ALBUM_TEST_PASTEBOARD'] = 'local.spark.album.live.' + suffix
    base = '/storage/emulated/0/Pictures/Screenshots/'
    name = 'Screenshot_PhoneAlbum_Test_' + suffix + '.png'
    remote = base + name
    assert adb('shell', 'readlink', '-f', base) == base.rstrip('/')
    assert adb('shell', f'test ! -e {remote} && echo unused') == 'unused'
    phone = Phone(load(album.BASE / 'pair.json', {}))
    phone.connect = lambda: Phone.connect(phone, allow_usb=False)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        lib = Library(work / 'state', work / 'test-album', phone)
        original_prefs = album.prefs
        album.prefs = lambda: {'sync': True, 'clipboard': True, 'capacity': 1}
        m = album.Mirror(lib)
        m.tick()
        if not lib.online or phone.endpoint == USB:
            raise SystemExit('LAN connection required')
        before = album.count()
        local = work / name
        local.write_bytes(ORIGINAL)
        # Confirm the installed service is not currently configured to paste a test image.
        assert not original_prefs()['clipboard']
        pushed = False
        try:
            start = time.monotonic()
            adb('push', str(local), remote)
            pushed = True
            scan(remote)
            until = start + 16
            while time.monotonic() < until:
                m.tick()
                if m.last_job:
                    m.last_job.result(timeout=15)
                if m.metrics['copied']:
                    break
                time.sleep(1)
            elapsed = time.monotonic() - start
            assert m.metrics['copied'] == 1, m.metrics['copy_result']
            assert album.count() != before
            row = next(r for r in phone.images() if r['name'] == name)
            assert row['kind'] == 'screenshot'
            entry = next(r for r in lib.rows if r['id'] == row['id'])
            assert lib.path(entry).read_bytes() == ORIGINAL
            while time.monotonic() < until:
                matches = list(album.ROOT.glob(f"??  * {row['id']}.png"))
                if matches:
                    break
                time.sleep(.25)
            assert matches and matches[0].read_bytes() == ORIGINAL
            print(f'LAN + private clipboard {elapsed:.2f}s; real Finder view verified; unchanged PNG bytes.')
        finally:
            m.reset('offline')
            m.pool.shutdown()
            album.prefs = original_prefs
            if pushed:
                expected = hashlib.sha256(ORIGINAL).hexdigest()
                if adb('shell', 'readlink', '-f', remote) != remote or not remote.startswith(base):
                    raise RuntimeError('Test path changed, refusing cleanup')
                if adb('shell', 'sha256sum', remote).split()[0] != expected:
                    raise RuntimeError('Test data changed, refusing cleanup')
                adb('shell', 'rm', remote)
                scan(remote)
                end = time.monotonic() + 15
                while time.monotonic() < end:
                    if not any(r['name'] == name for r in phone.images()) and not any(
                            r['size'] == len(ORIGINAL) and r['added'] > time.time() - 40
                            for r in load(album.BASE / 'index.json', [])):
                        break
                    time.sleep(.5)
                else:
                    raise RuntimeError('Check whether MediaStore still lists this test image')
                print('Verified synthetic image removed from both indexes.')


if __name__ == '__main__':
    probe()
