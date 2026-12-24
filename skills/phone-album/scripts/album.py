#!/usr/bin/python3
"""Read the Phone Album mirror. No pairing credentials or clipboard access."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import time

BASE = Path.home() / '.local/share/phone-album'
ROOT = Path.home() / 'Pictures/手机相册'
MAX = 20


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('list', 'preview'):
        cmd = commands.add_parser(action)
        cmd.add_argument('--kind', choices=('screenshot', 'camera', 'other'))
        cmd.add_argument('--limit', type=int, default=12, choices=range(1, MAX + 1))
        cmd.add_argument('--since', type=lambda s: datetime.fromisoformat(s).timestamp())
        cmd.add_argument('--until', type=lambda s: datetime.fromisoformat(s).timestamp())
        cmd.add_argument('--after', type=int, help='newer than this image ID')
        cmd.add_argument('--before', type=int, help='older than this image ID')
    commands.add_parser('get').add_argument('ids', nargs='+', type=int)
    args = parser.parse_args()
    if args.action == 'get':
        if len(args.ids) > MAX:
            parser.error('get accepts at most 20 IDs')
    elif args.since is not None and args.until is not None and args.since >= args.until:
        parser.error('--since must precede --until')
    return args


def config(name):
    try:
        return json.loads((BASE / name).read_bytes())
    except FileNotFoundError:
        return {}


def page(args, rows):
    # The daemon publishes an atomic snapshot, newest (added, id) first.
    by_id = {r['id']: r for r in rows}
    if args.action == 'get':
        return [by_id.get(i, {'id': i}) for i in args.ids], False
    ids = list(by_id)
    for anchor in (args.before, args.after):
        if anchor is not None and anchor not in by_id:
            raise ValueError('cursor no longer indexed; select by time')
    start = ids.index(args.before) + 1 if args.before is not None else 0
    end = ids.index(args.after) if args.after is not None else len(ids)
    matches = [r for r in rows[start:end] if (not args.kind or r['kind'] == args.kind)
               and (args.since is None or r['added'] >= args.since)
               and (args.until is None or r['added'] < args.until)]
    return matches[:args.limit], len(matches) > args.limit


def source(row, history, preview):
    name = row['filename']
    if not name or name.startswith('.') or Path(name).name != name:
        raise ValueError('unsafe index filename')
    key = '-'.join(str(int(row[k])) for k in ('id', 'modified', 'size'))
    if preview:
        thumb = BASE / 'thumbs' / key
        if not thumb.is_symlink() and thumb.is_file():
            return thumb
    original = BASE / 'originals' / key
    if not original.is_symlink() and original.is_file() and original.stat().st_size == row['size']:
        link = ROOT / '最近图片' / name
        if not link.is_symlink() and link.is_file() and link.samefile(original):
            return link
        return original  # Never substitute an unrelated file with the same name.
    if history:
        month = datetime.fromtimestamp(row['added']).strftime('%Y-%m')
        folder = '缩略图' if preview else '全部图片'
        if preview:
            name = Path(name).with_suffix('.jpg').name
        path = ROOT / '历史相册' / folder / month / name
        if not path.is_symlink() and path.is_file():
            return path
    return None


def sheet(items, paths):
    try:
        from PIL import Image, ImageDraw, ImageFont, ImageOps
    except ImportError:
        raise ValueError('preview requires Pillow; list and get work without it') from None
    width, height = 320, 400
    cols = min(len(items), 4)
    canvas = Image.new('RGB', (cols * width, ((len(items) + cols - 1) // cols) * height), '#17202b')
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.truetype('/System/Library/Fonts/Menlo.ttc', 18)
    for i, (item, path) in enumerate(zip(items, paths)):
        x, y = i % cols * width, i // cols * height
        draw.text((x + 10, y + 6), f"#{item['id']}  {item['kind']}", font=font)
        draw.text((x + 10, y + 29), item['time'], font=font, fill='#b8cbda')
        if path:
            try:
                with Image.open(path) as image:
                    image.thumbnail((width - 16, height - 64))
                    tile = ImageOps.exif_transpose(image).convert('RGB')
                    canvas.paste(tile, (x + (width - tile.width) // 2, y + 54 + (height - 64 - tile.height) // 2))
                continue
            except (OSError, ValueError, Image.DecompressionBombError):
                item['error'] = 'preview_failed; try get'
        draw.text((x + 72, y + 180), 'No preview', font=font)
    with tempfile.NamedTemporaryFile(prefix='phone-album-', suffix='.jpg', delete=False) as out:
        canvas.save(out, 'JPEG', quality=88)
        return out.name


def main(args):
    status = config('status.json')
    state = status.get('state', 'offline') if time.time() - status.get('updated', 0) <= 80 else 'offline'
    if not config('settings.json').get('sync', True):
        state = 'paused'
    history = state == 'connected' and status.get('history')
    rows, more = page(args, json.loads((BASE / 'index.json').read_bytes()))
    items, paths = [], []
    result = {'state': state, 'more': more, 'items': items}
    for row in rows:
        item = {'id': row['id']}
        items.append(item)
        if 'added' not in row:
            item['error'] = 'not_indexed'
            continue
        item.update(time=datetime.fromtimestamp(row['added']).isoformat(' '), kind=row['kind'])
        if args.action == 'list':
            continue
        try:
            path = source(row, history, args.action == 'preview')
        except OSError:
            path = None
        paths.append(path)
        if not path:
            item['error'] = 'not_available'
        elif args.action == 'get':
            item['path'] = str(path)
    if args.action == 'preview' and any(paths):
        result['sheet'] = sheet(items, paths)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main(options())
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        sys.exit(f'Album unavailable: {error}')
