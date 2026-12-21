#!/usr/bin/env python3
"""Build and install with the phone connected by authorized USB. Never prints pairing data."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import http.client
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'mac'))
from transport import Phone, USB, PORT, validate_pair
from album import BASE, ROOT, LABEL, HELPER
from library import save

APP = BASE / 'app'
BIN = Path.home() / '.local/bin/phone-album'
PLIST = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
DOMAIN = f'gui/{os.getuid()}'
SERVICE = f'{DOMAIN}/{LABEL}'
ADB = ['adb', '-d']
PKG = 'local.spark.album'


def run(*args, **kwargs):
    return subprocess.run(args, check=True, cwd=HERE, **kwargs)


def adb(*args):
    return subprocess.check_output([*ADB, *args], timeout=15, stderr=subprocess.DEVNULL)


def paired_usb():
    records = adb('forward', '--list').decode().splitlines()
    port = f'tcp:{USB[1]}'
    used = [s.split() for s in records if len(s.split()) == 3 and s.split()[1] == port]
    if used and used != [[adb('get-serialno').decode().strip(), port, f'tcp:{PORT}']]:
        raise SystemExit('Local USB port already in use; not changing it')
    if not used:
        adb('forward', '--no-rebind', port, f'tcp:{PORT}')
    try:
        for _ in range(30):
            try:
                info = validate_pair(json.loads(adb('exec-out', 'run-as', PKG, 'cat', 'files/pair.json')))
                phone = Phone(info)
                phone.state(USB, timeout=2)
                phone.endpoint = USB
                total = len(phone.images())
                save(BASE / 'pair.json', info)
                print(f'USB paired, {total} visible images. Credentials saved locally only.')
                return
            except (ValueError, OSError, http.client.HTTPException, subprocess.SubprocessError):
                time.sleep(.4)
        raise SystemExit('Unable to pair. Unlock the phone and check media permission / service status.')
    finally:
        if not used:
            subprocess.run([*ADB, 'forward', '--remove', port], capture_output=True, timeout=10)


def phone(build):
    if build:
        run('/bin/bash', 'android/build.sh')
    try:
        run(*ADB, 'install', '-r', str(HERE / 'android/build/album.apk'), timeout=300)
    except subprocess.TimeoutExpired:
        raise SystemExit('Check the ColorOS installer on the phone. After installation, allow all photos, open the app and run install.py pair.')
    run(*ADB, 'shell', 'pm', 'grant', PKG, 'android.permission.READ_MEDIA_IMAGES')
    run(*ADB, 'shell', 'am', 'start', '-W', '-n', PKG + '/.MainActivity')
    paired_usb()


def stop():
    query = ['launchctl', 'print', SERVICE]
    if subprocess.run(query, capture_output=True).returncode == 0:
        run('launchctl', 'bootout', SERVICE)
        for _ in range(60):
            if subprocess.run(query, capture_output=True).returncode:
                return
            time.sleep(.2)
        raise SystemExit('Existing service still stopping')


def mac(build):
    if build:
        run('/bin/bash', 'native/build.sh')
    if not (BASE / 'pair.json').is_file():
        print('Waiting for a USB pairing before starting sync.')
    if ROOT.is_symlink() or (ROOT.exists() and not (BASE / 'managed').exists() and any(ROOT.iterdir())):
        raise SystemExit('Not taking over an existing Pictures folder')
    if BIN.exists() and not (BASE / 'managed').exists():
        raise SystemExit('CLI name already in use')
    py = '/opt/homebrew/opt/python@3.12/bin/python3.12'
    if not os.access(py, os.X_OK):
        py = sys.executable
    stop()
    for d in (ROOT, APP, BIN.parent, PLIST.parent):
        d.mkdir(parents=True, mode=0o700, exist_ok=True)
    ROOT.chmod(0o700)
    (BASE / 'managed').touch(mode=0o600)
    for filename in ('album.py', 'transport.py', 'library.py', 'history.py'):
        save(APP / filename, (HERE / 'mac' / filename).read_bytes())
    save(HELPER, (HERE / 'native/build/album-helper').read_bytes(), 0o700)
    wrapper = f'#!/bin/sh\nexec "{py}" -E -s "$HOME/.local/share/phone-album/app/album.py" "$@"\n'
    save(BIN, wrapper.encode(), 0o700)
    (BASE / 'service.log').touch(mode=0o600)
    (BASE / 'service.log').chmod(0o600)
    config = {'Label': LABEL, 'ProgramArguments': [str(BIN), 'serve'], 'RunAtLoad': True,
              'KeepAlive': True, 'ProcessType': 'Background', 'ThrottleInterval': 8,
              'ExitTimeOut': 18, 'StandardErrorPath': str(BASE / 'service.log'),
              'StandardOutPath': '/dev/null', 'Umask': 0o077}
    save(PLIST, plistlib.dumps(config))
    run('/usr/bin/plutil', '-lint', str(PLIST))
    run('launchctl', 'bootstrap', DOMAIN, str(PLIST))
    if subprocess.run([HELPER, 'check-favorite', ROOT]).returncode != 0:
        run(HELPER, 'favorite', ROOT)
        (BASE / 'added-favorite').touch(mode=0o600)
    print('Installed login service and Finder favorite.')


def menu(remove=False, optional=False):
    panel = Path.home() / 'Library/Application Support/SwiftBar/Plugins/status.30s.sh'
    if (optional or remove) and not panel.exists():
        print('No existing SwiftBar panel; skipping optional menu integration.')
        return
    run(sys.executable, 'menu/install.py', *(['--remove'] if remove else []))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('part', choices=('all', 'phone', 'pair', 'mac', 'menu', 'disable'), nargs='?', default='all')
    parser.add_argument('--built', action='store_true', help='use previously built native and Android artifacts')
    a = parser.parse_args()
    BASE.mkdir(parents=True, mode=0o700, exist_ok=True)
    BASE.chmod(0o700)
    if a.part in ('phone', 'all'):
        phone(not a.built)
    if a.part == 'pair':
        paired_usb()
    if a.part in ('mac', 'all'):
        mac(not a.built)
    if a.part in ('menu', 'all'):
        menu(optional=a.part == 'all')
    if a.part == 'disable':
        stop()
        if (BASE / 'added-favorite').is_file():
            run(HELPER, 'unfavorite', ROOT)
            (BASE / 'added-favorite').unlink()
        if PLIST.is_file() and plistlib.loads(PLIST.read_bytes()).get('Label') == LABEL:
            PLIST.unlink()
        menu(True)
        print('Mac service disabled. Cache, pairing and signing keys retained. Stop the phone service in its app.')


if __name__ == '__main__':
    main()
