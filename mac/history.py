"""Read-only, local WebDAV view for Finder and native file choosers."""
import base64
from datetime import datetime, timezone
from email.utils import formatdate
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import pwd
import re
import secrets
import struct
import subprocess
import tempfile
import threading
import time
import unicodedata
from urllib.parse import quote, unquote

from library import KINDS, bucket

PORT = 47934
ALL = '全部图片'
PREVIEWS = '缩略图'
ALLOW = 'OPTIONS, PROPFIND, HEAD, GET'


def _nfc(text):
    return unicodedata.normalize('NFC', text)


def _index(rows):
    # One shared row per photo; no reads of either originals or previews here.
    folders = {'': {}}

    def folder(parent, name):
        path = f'{parent}/{name}' if parent else name
        if path not in folders:
            folders[parent][name] = None
            folders[path] = {}
        return path

    for name in (ALL, *KINDS.values(), PREVIEWS):
        folder('', name)
    for row in rows:
        name = _nfc(row['filename'])
        if not name or name.startswith('.') or '/' in name or '\x00' in name:
            continue
        group = KINDS[row['kind']]
        if row['kind'] == 'other':
            group = folder(group, _nfc(bucket(row['album'])))
        stamp = min(32503680000, max(0, row['added']))
        month = time.strftime('%Y-%m', time.localtime(stamp))
        for parent in (ALL, group):
            folders[folder(parent, month)][name] = row
        preview = name.rsplit('.', 1)[0] + '.jpg'
        folders[folder(PREVIEWS, month)][preview] = row
    return folders


def _metadata(path, row, generated, sizes):
    if row is None:
        return generated, 0, 'httpd/unix-directory'
    stamp = min(32503680000, max(0, row['modified'] or row['added']))
    if path.startswith(PREVIEWS + '/'):
        return stamp, sizes.get((row['id'], stamp)), 'image/jpeg'
    mime = row['mime']
    if not re.fullmatch(r'image/[a-z0-9.+-]+', mime):
        mime = 'application/octet-stream'
    return stamp, row['size'], mime


def _prop(prefix, path, row, generated, sizes):
    stamp, size, mime = _metadata(path, row, generated, sizes)
    href = prefix + quote(path) + ('/' if row is None and path else '')
    kind = '<D:collection/>' if row is None else ''
    created = datetime.fromtimestamp(stamp, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    # WebDAVFS reads unknown-length files on open. Never prefetch an entire
    # month of thumbnails just to stat the directory.
    length = '' if size is None else f'<D:getcontentlength>{size}</D:getcontentlength>'
    return (f'<D:response><D:href>{href}</D:href><D:propstat><D:prop>'
            f'<D:resourcetype>{kind}</D:resourcetype>{length}'
            f'<D:getcontenttype>{mime}</D:getcontenttype>'
            f'<D:creationdate>{created}</D:creationdate>'
            f'<D:getlastmodified>{formatdate(stamp, usegmt=True)}</D:getlastmodified>'
            '</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>')


class _Handler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        pass  # Never log request paths, photo metadata or credentials.

    def _reply(self, status, data=b'', mime='text/plain', size=None, **headers):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data) if size is None else size))
        self.send_header('Cache-Control', 'private, no-store')
        for key, value in headers.items():
            self.send_header(key.replace('_', '-'), value)
        self.end_headers()
        if self.command != 'HEAD' and data:
            self.wfile.write(data)

    def _request(self):
        server = self.server
        if not self.path.startswith(server.prefix):
            return self._reply(404)
        if not hmac.compare_digest(self.headers.get('Authorization', '').encode(), server.auth):
            return self._reply(401, WWW_Authenticate='Basic realm="Phone Album"')
        if self.command == 'OPTIONS':
            return self._reply(200, DAV='1', Allow=ALLOW)
        if self.command not in ('PROPFIND', 'GET', 'HEAD'):
            return self._reply(405, Allow=ALLOW)
        # Only answer the WebDAVFS property set. No user XML is parsed, and
        # no path supplied by the client is ever opened on the local disk.
        path = _nfc(unquote(self.path[len(server.prefix):]).rstrip('/'))
        folders, generated = server.catalog()
        row = None
        if path not in folders:
            parent, _, name = path.rpartition('/')
            row = folders.get(parent, {}).get(name)
            if row is None:
                return self._reply(404)
        if self.command == 'PROPFIND':
            depth = self.headers.get('Depth', '0')
            if depth not in ('0', '1'):
                return self._reply(403)
            xml = ['<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">',
                   _prop(server.prefix, path, row, generated, server.sizes)]
            if row is None and depth == '1':
                prefix = path + '/' if path else ''
                xml.extend(_prop(server.prefix, prefix + name, item, generated, server.sizes)
                           for name, item in folders[path].items())
            xml.append('</D:multistatus>')
            return self._reply(207, ''.join(xml).encode(), 'application/xml; charset=utf-8')
        stamp, size, mime = _metadata(path, row, generated, server.sizes)
        headers = {'Last_Modified': formatdate(stamp, usegmt=True), 'Accept_Ranges': 'bytes'}
        if self.command == 'HEAD' and size is not None:
            return self._reply(200, mime=mime, size=size, **headers)
        if row is None:
            return self._reply(405, Allow='OPTIONS, PROPFIND, HEAD')
        with server.slots:
            try:
                preview = path.startswith(PREVIEWS + '/')
                data = server.fetch(row, preview)
                if not data or (not preview and len(data) != size):
                    raise ValueError('inconsistent photo size')
                size = len(data)
                if preview:
                    server.sizes[(row['id'], stamp)] = size
            except Exception:
                # WebDAVFS retries 503 hundreds of times on a single open,
                # exhausting its descriptors. 403 fails once and is retried
                # normally on the next open, e.g. when the phone reconnects.
                return self._reply(403)
            extent = self.headers.get('Range')
            if extent:
                match = re.fullmatch(r'bytes=(\d{0,20})-(\d{0,20})', extent)
                if match and any(match.groups()):
                    left, right = match.groups()
                    start = int(left) if left else max(0, size - int(right))
                    end = min(size - 1, int(right)) if left and right else size - 1
                    if start <= end:
                        return self._reply(206, memoryview(data)[start:end+1], mime,
                                           Content_Range=f'bytes {start}-{end}/{size}', **headers)
                return self._reply(416, Content_Range=f'bytes */{size}')
            self._reply(200, data, mime, **headers)

    do_OPTIONS = do_PROPFIND = do_HEAD = do_GET = _request
    do_POST = do_PUT = do_DELETE = do_MKCOL = do_COPY = do_MOVE = _request
    do_PROPPATCH = do_LOCK = do_UNLOCK = _request


class _Server(ThreadingHTTPServer):
    def __init__(self, rows, fetch):
        self.rows, self.fetch = rows, fetch
        self.prefix = '/phone-album-' + secrets.token_hex(24) + '/'
        self.password = secrets.token_urlsafe(32).encode()
        self.auth = b'Basic ' + base64.b64encode(b'album:' + self.password)
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(4)
        self.sizes = {}
        self.expires = 0
        super().__init__(('127.0.0.1', PORT), _Handler)
        self.origin = 'http://127.0.0.1:' + str(self.server_port)
        self.url = self.origin + self.prefix

    def catalog(self):
        with self.lock:
            if time.monotonic() >= self.expires:
                self.snapshot = _index(self.rows()), int(time.time())
                self.expires = time.monotonic() + 60
            return self.snapshot


def _mountpoint_source(path):
    # Check the mount table without stat'ing a potentially dead network volume.
    mounts = subprocess.check_output(['/sbin/mount'], timeout=4).decode(errors='replace')
    owner = pwd.getpwuid(os.getuid()).pw_name
    for line in mounts.splitlines():
        source, sep, flags = _nfc(line).partition(f' on {_nfc(str(path))} (')
        if sep:
            if not flags.startswith('webdav, ') or f'mounted by {owner})' not in flags:
                raise FileExistsError('unrelated mount')
            return source
    return None


def _unmount(path, source):
    if _mountpoint_source(path) == source:
        subprocess.run(['/sbin/umount', '-f', path], timeout=8, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class _History:
    def __init__(self, mountpoint, rows, fetch):
        self.path = mountpoint.parent.resolve() / mountpoint.name
        self.mounted = threading.Event()
        self.error = None
        self.stop = threading.Event()
        self.server = _Server(rows, fetch)
        self.http = threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True)
        self.worker = threading.Thread(target=self._watch, name='album-mount', daemon=True)
        self.http.start()
        self.worker.start()

    def refresh(self):
        with self.server.lock:
            self.server.expires = 0
            self.server.sizes.clear()

    def _ensure(self):
        server, path = self.server, self.path
        source = _mountpoint_source(path)
        if source == server.url:
            return
        self.mounted.clear()
        if source:
            # Only our previous instance can be stale: we own the fixed port.
            if not re.fullmatch(re.escape(server.origin) + r'/phone-album-[a-f0-9]{48}/', source):
                raise FileExistsError('unrelated WebDAV mount')
            _unmount(path, source)
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.is_symlink() or path.stat().st_uid != os.getuid():
            raise PermissionError('unsafe mount point')
        if any(child.name != '.DS_Store' for child in path.iterdir()):
            raise FileExistsError('nonempty mount point')
        # mount(8) exposes even a random URL to other users. Apple WebDAVFS's
        # -a descriptor carries user, password, proxy user/password, cert chain
        # as big-endian length-prefixed bytes. No password in argv or Keychain.
        with tempfile.TemporaryFile() as credentials:
            for value in (b'album', server.password, b'', b'', b''):
                credentials.write(struct.pack('!I', len(value)) + value)
            credentials.seek(0)
            fd = credentials.fileno()
            subprocess.run(['/sbin/mount_webdav', '-S', f'-a{fd}', '-o',
                            'rdonly,nobrowse,nodev,noexec,nosuid', server.url, path],
                           pass_fds=(fd,), timeout=12, check=True, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _watch(self):
        while not self.stop.is_set():
            try:
                self._ensure()
                self.error = None
                self.mounted.set()
            except (OSError, subprocess.SubprocessError) as exc:
                self.mounted.clear()
                self.error = type(exc).__name__
            self.stop.wait(10)

    def close(self):
        self.stop.set()
        self.worker.join()
        try:
            _unmount(self.path, self.server.url)
        except (OSError, subprocess.SubprocessError) as exc:
            self.error = type(exc).__name__
        finally:
            self.mounted.clear()
            self.server.shutdown()
            self.server.server_close()
            self.http.join()


def start(mountpoint: Path, rows, fetch):
    """Start the mount asynchronously. Call refresh after replacing rows; close on exit."""
    return _History(mountpoint, rows, fetch)
