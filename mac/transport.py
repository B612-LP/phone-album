"""Local-only transport. USB supplies the certificate pin, not LAN discovery."""
import ctypes
import hashlib
import hmac
import http.client
import ipaddress
import json
import re
import socket
import ssl
import subprocess
import threading
import time

PORT = 47931
DISCOVERY = 47932
USB = ('127.0.0.1', 47933)
NETWORKS = tuple(map(ipaddress.IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


def private(addr):
    try:
        ip = ipaddress.IPv4Address(addr)
        return any(ip in net for net in NETWORKS)
    except ValueError:
        return False


def validate_pair(pair):
    if not all(re.fullmatch(r'[0-9a-f]{64}', pair.get(field, '')) for field in ('token', 'sha256')):
        raise ValueError('Invalid USB pairing')
    return {field: pair[field] for field in ('sha256', 'token')}


def gateway():
    try:
        out = subprocess.check_output(['/sbin/route', '-n', 'get', 'default'], text=True,
                                      timeout=2, stderr=subprocess.DEVNULL)
        match = re.search(r'gateway:\s*([\d.]+)', out)
        if match and private(match[1]) and re.search(r'interface:\s*en\d+', out):
            return match[1]
    except (OSError, subprocess.SubprocessError):
        pass
    return None


class NetworkChanges:
    """Darwin's shared-memory notification bit. No probes or route changes."""
    def __init__(self):
        self.api = None
        self.token = ctypes.c_int()
        try:
            api = ctypes.CDLL(None)
            if api.notify_register_check(b'com.apple.system.config.network_change',
                                         ctypes.byref(self.token)) == 0:
                self.api = api
                self.changed()  # first check is always true
        except (OSError, AttributeError):
            self.close()  # regular backoff still works without Darwin notify

    def changed(self):
        flag = ctypes.c_int()
        return bool(self.api and self.api.notify_check(self.token, ctypes.byref(flag)) == 0 and flag.value)

    def close(self):
        if self.api:
            self.api.notify_cancel(self.token)
            self.api = None


def discover():
    """A reply is only a hint. Authenticated HTTPS is mandatory even over USB."""
    gw = gateway()
    results = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for host in (gw, '255.255.255.255'):
            if host:
                try:
                    s.sendto(b'spark-album-v1?', (host, DISCOVERY))
                except OSError:
                    continue
        end = time.monotonic() + .35
        while time.monotonic() < end and len(results) < 5:
            s.settimeout(max(.001, end - time.monotonic()))
            try:
                data, (host, _) = s.recvfrom(256)
                if data == b'spark-album-v1!' and private(host) and host not in results:
                    results.append(host)
            except OSError:
                break
    if gw and gw not in results:
        results.append(gw)  # The hotspot may filter discovery packets.
    return [(host, PORT) for host in results]


class Busy(ConnectionError):
    """A bounded Android worker pool is occupied."""


class PinnedConnection(http.client.HTTPSConnection):
    def __init__(self, endpoint, pin, context, timeout):
        super().__init__(*endpoint, timeout=timeout, context=context)
        self.pin = pin

    def connect(self):
        super().connect()
        digest = hashlib.sha256(self.sock.getpeercert(binary_form=True)).hexdigest()
        if not hmac.compare_digest(self.pin, digest):
            self.close()
            raise ssl.SSLError('USB certificate pin mismatch')


class Phone:
    def __init__(self, pair):
        self.pair = validate_pair(pair)
        self.endpoint = None
        self.local = threading.local()
        self.cursor = None
        self.waiter = None
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        # An offline, self-signed AndroidKeyStore cert: verify the exact DER pin instead of CA.
        self.context.check_hostname = False
        self.context.verify_mode = ssl.CERT_NONE

    def get(self, path, limit, endpoint=None, timeout=8):
        address = endpoint or self.endpoint
        if not address or (address != USB and not private(address[0])):
            raise ConnectionError('Not connected')
        conn = getattr(self.local, 'conn', None)
        if conn and address != (conn.host, conn.port):
            conn.close()
            conn = None
        if not conn:
            conn = self.local.conn = PinnedConnection(address, self.pair['sha256'], self.context, timeout)
        waiting = path.startswith('/events/')
        if waiting:
            self.waiter = conn
        for attempt in range(2):
            reuse = conn.sock is not None
            try:
                conn.timeout = timeout
                if reuse:
                    conn.sock.settimeout(timeout)
                conn.request('GET', path, headers={'Authorization': 'Bearer ' + self.pair['token']})
                r = conn.getresponse()
                if r.status != 200:
                    conn.close()
                    if r.status == 503:
                        raise Busy('HTTP 503')
                    raise ConnectionError(f'HTTP {r.status}')
                if r.length is not None and r.length > limit:
                    raise ValueError('Too large')
                data = r.read(limit + 1)
                if len(data) > limit or r.length:
                    raise ValueError('Invalid response size')
                return data
            except (OSError, http.client.HTTPException, ValueError) as e:
                conn.close()
                if waiting or not reuse or attempt or isinstance(e, (ssl.SSLError, ValueError, Busy)):
                    raise

    def state(self, endpoint=None, timeout=4):
        obj = json.loads(self.get('/state', 4096, endpoint, timeout))
        self.cursor = self.check_cursor(obj['cursor']) if 'cursor' in obj else None
        return str(obj['generation']), int(obj['now']) / 1000

    @staticmethod
    def check_cursor(value):
        if not isinstance(value, str) or not re.fullmatch('[A-Za-z0-9_-]{1,160}', value):
            raise ValueError('Invalid event cursor')
        return value

    def events(self, cursor):
        obj = json.loads(self.get('/events/' + self.check_cursor(cursor), 8 << 20, timeout=55))
        self.check_cursor(obj['cursor'])
        return obj

    def route_changed(self):
        if self.endpoint is None or self.endpoint == USB:
            return True
        # Filter out unrelated network notifications (e.g. a secondary interface).
        # A UDP connect selects a local route without transmitting a packet.
        sock = self.waiter.sock if self.waiter else None
        if sock is None:
            return False
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect(self.endpoint)
                return probe.getsockname()[0] != sock.getsockname()[0]
        except OSError:
            return True

    def interrupt(self):
        conn = self.waiter
        sock = conn.sock if conn else None
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def clip(self, row):
        return self.get('/clip/' + str(int(row['id'])), 16 << 20, timeout=8)

    def images(self):
        return json.loads(self.get('/images', 64 << 20, timeout=20))

    def data(self, row, thumb=False):
        path = ('/thumb/' if thumb else '/file/') + str(int(row['id']))
        return self.get(path, (4 << 20) if thumb else min(row['size'] + (1 << 20), 512 << 20), timeout=30)

    def connect(self, allow_usb=True):
        for addr in discover() + ([USB] if allow_usb else []):
            try:
                state = self.state(addr, timeout=1.4)
            except (OSError, ValueError, KeyError, http.client.HTTPException):
                continue
            self.endpoint = addr
            return state
        return None
