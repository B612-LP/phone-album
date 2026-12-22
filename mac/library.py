"""Local image mirror. Never modify phone data or remove user-created files."""
import datetime
import json
import os
from pathlib import Path
import re
import tempfile
import threading

MiB = 1024 * 1024
GiB = 1024 * MiB
KINDS = {'camera': '相机', 'screenshot': '屏幕截图', 'other': '其他相册'}
FORMATS = {'jpeg': 'jpg', 'jpg': 'jpg', 'png': 'png', 'heic': 'heic', 'heif': 'heif',
           'webp': 'webp', 'gif': 'gif', 'avif': 'avif', 'bmp': 'bmp', 'x-adobe-dng': 'dng',
           'tiff': 'tiff', 'vnd.wap.wbmp': 'wbmp', 'jxl': 'jxl', 'x-dng': 'dng'}


def save(path, data, mode=0o600):
    if not isinstance(data, bytes):
        data = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.replace(f.name, path)
        finally:
            if os.path.lexists(f.name):
                os.unlink(f.name)


def load(path, default):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return default


def bucket(value):
    value = re.sub(r'[\\/:\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', '_', value or '')
    return value[:45].strip('. ') or '未分类'


def normalize(images):
    rows = []
    seen = set()
    for obj in images:
        row = {k: int(obj.get(k) or 0) for k in ('id', 'size', 'added', 'modified', 'taken')}
        if row['id'] <= 0 or row['id'] in seen or row['size'] <= 0:
            continue
        mime = str(obj.get('mime') or '').lower()
        ext = FORMATS.get(mime.removeprefix('image/'))
        if not ext:
            suffix = str(obj.get('name')).lower().rsplit('.', 1)[-1]
            ext = suffix if suffix in FORMATS.values() else 'img'
        kind = obj['kind'] if obj.get('kind') in KINDS else 'other'
        row.update(kind=kind, album=bucket(obj.get('album')), mime=mime)
        stamp = datetime.datetime.fromtimestamp(max(0, min(32503680000, row['added'])))
        row['filename'] = f"{stamp:%Y-%m-%d %H.%M.%S} · {KINDS[kind] if kind != 'other' else row['album']} {row['id']}.{ext}"
        rows.append(row)
        seen.add(row['id'])
    return sorted(rows, key=lambda r: (r['added'], r['id']), reverse=True)


def key(row):
    return f"{row['id']}-{row['modified']}-{row['size']}"


def selection(rows, budget):
    result = {}
    for row in rows:
        if row['size'] <= min(budget, 512 * MiB):
            budget -= row['size']
            result[key(row)] = row
    return result


def captures(before, after, phone_time):
    known = {r['id'] for r in before}
    return next((r for r in after if r['kind'] in ('camera', 'screenshot') and r['id'] not in known
                 and -2 <= phone_time - r['added'] <= 12), None)


class Library:
    def __init__(self, base, root, phone, budget=GiB):
        self.base, self.root, self.phone = base, root, phone
        self.originals, self.thumbs = base / 'originals', base / 'thumbs'
        self.lock = threading.RLock()
        self.fetch_locks = [threading.Lock() for _ in range(31)]
        for d in [base, root, self.originals, self.thumbs]:
            if d.is_symlink():
                raise OSError('Unsafe album directory')
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.rows = load(base / 'index.json', [])
        self.links = load(base / 'links.json', {})
        self.wanted = {}
        self.views = {}
        self.used = 0
        self.online = False
        self.reconcile(self.rows, budget, persist=False)

    def path(self, row):
        return self.originals / key(row)

    def _dir(self, relative):
        path = self.root
        for part in relative.parts:
            if part in ('', '.', '..') or '/' in part:
                raise ValueError('Invalid directory')
            path = path / part
            if path.is_symlink():
                raise OSError('Unsafe album directory')
            path.mkdir(exist_ok=True, mode=0o700)
        return path

    def _unlink(self, rel, ident):
        p = Path(rel)
        if p.is_absolute() or '..' in p.parts or not re.fullmatch(r'[0-9]+--?[0-9]+-[0-9]+', ident):
            return
        dest = self._dir(p.parent) / p.name
        src = self.originals / ident
        try:
            if not dest.is_symlink() and dest.samefile(src):
                dest.unlink()
        except FileNotFoundError:
            pass

    def _link(self, ident, incremental=False):
        src = self.originals / ident
        for rel in self.views.get(ident, []):
            if incremental and self.links.get(rel) == ident:
                continue
            path = Path(rel)
            dest = self._dir(path.parent) / path.name
            try:
                os.link(src, dest)
            except FileExistsError:
                if dest.is_symlink() or not dest.samefile(src):
                    continue
            self.links[rel] = ident

    def reconcile(self, rows, budget, persist=True, incremental=False):
        with self.lock:
            self.rows = rows
            self.wanted = selection(rows, budget)
            self.views = {}
            for folder in ('最近图片', '相机', '屏幕截图', '其他相册'):
                self._dir(Path(folder))
            for n, (ident, row) in enumerate(self.wanted.items()):
                name = row['filename']
                group = Path(KINDS[row['kind']])
                if row['kind'] == 'other':
                    group /= row['album']
                views = [str(Path('最近图片') / name), str(group / name)]
                # Keep the first screen of the sidebar favorite useful in name-sorted dialogs.
                if n < 30:
                    views.append(f'{n+1:02d}  {name}')
                self.views[ident] = views
            for rel, ident in list(self.links.items()):
                if rel not in self.views.get(ident, ()):
                    self._unlink(rel, ident)
                    del self.links[rel]
            self.used = 0
            for src in self.originals.iterdir():
                if not re.fullmatch(r'[0-9]+--?[0-9]+-[0-9]+', src.name):
                    continue
                if src.name not in self.wanted:
                    src.unlink()
                else:
                    self.used += src.stat().st_size
                    self._link(src.name, incremental)
            if persist:
                save(self.base / 'index.json', rows)
            save(self.base / 'links.json', self.links)
            live = {key(r) for r in rows}
            for thumb in self.thumbs.iterdir():
                if thumb.name not in live and thumb.is_file():
                    thumb.unlink()

    def missing(self):
        with self.lock:
            return [r for r in self.wanted.values() if not self.path(r).exists()]

    def _cache_thumb(self, dest, data):
        save(dest, data, 0o400)
        files = sorted(self.thumbs.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        used = 0
        for p in files:
            used += p.stat().st_size
            if used > 64 * MiB:
                p.unlink()

    def fetch(self, row, thumb=False, *, prefetched=None):
        ident = key(row)
        dest = (self.thumbs if thumb else self.originals) / ident
        with self.fetch_locks[row['id'] % len(self.fetch_locks)]:
            with self.lock:
                if dest.exists():
                    return dest.read_bytes()
                if not self.online:
                    raise ConnectionError('Offline')
            data = self.phone.data(row, thumb) if prefetched is None else prefetched
            if not data or (not thumb and len(data) != row['size']):
                raise ValueError('Inconsistent MediaStore size')
            with self.lock:
                if thumb:
                    self._cache_thumb(dest, data)
                elif ident in self.wanted and not dest.exists():
                    save(dest, data, 0o444)
                    os.utime(dest, (row['added'], row['added']))
                    self.used += len(data)
                    self._link(ident)
                    save(self.base / 'links.json', self.links)
            return data
