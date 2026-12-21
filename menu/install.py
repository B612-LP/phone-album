#!/usr/bin/env python3
"""Add or remove the phone-album rows in the existing SwiftBar status plugin."""

import argparse
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path


# Use the panel's native tab stops and status colours. Bound the CLI call and
# whitelist the complete record before interpolating anything into SwiftBar.
MENU = r'''PA_BIN="$HOME/.local/bin/phone-album"
PA_DATA=$(/usr/bin/python3 - "$PA_BIN" 2>/dev/null <<'PA_PY'
import re, subprocess, sys
try:
    data = subprocess.check_output([sys.argv[1], 'menu'], timeout=1.5,
                                   stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
except (OSError, subprocess.SubprocessError):
    sys.exit(0)
if re.fullmatch(rb'(connected|offline|paused)\t(true|false)\t[0-9]+(?:\.[0-9]+)? '
                rb'(?:[KMGT]i?)?B\t(1|2|5|10)\t(true|false)\n?', data):
    print(data.decode('ascii').rstrip())
PA_PY
)
PA_CMD="bash=\"$PA_BIN\" terminal=false"
if [ -n "$PA_DATA" ]; then
  IFS=$'\t' read -r PA_LINK PA_AUTO PA_USED PA_LIMIT PA_SYNC <<<"$PA_DATA"
else
  PA_LINK=offline PA_AUTO=false PA_USED=— PA_LIMIT=0 PA_SYNC=true PA_CMD=''
fi
PA_COLOR='#8E8E93'
case "$PA_LINK" in
  connected) PA_TEXT=已连接; PA_COLOR='#248A3D,#30D158' ;;
  paused) PA_TEXT=已暂停 ;;
  *) PA_TEXT=离线 ;;
esac
PA_CLIP=已暂停
[ "$PA_AUTO" = true ] && PA_CLIP=已开启
echo "手机相册 | size=11"
row "一加 Ace 5 Pro" ":circle.fill:  $PA_TEXT" "sfsize=8 sfcolor=$PA_COLOR"
status_row "自动剪贴板" "$PA_CLIP" "${PA_CMD:+$PA_CMD param1=toggle-clipboard}"
echo ":photo.on.rectangle:  打开手机相册 | ${PA_CMD:+$PA_CMD param1=open} refresh=true"
echo "---"
'''

SETTINGS = r'''echo "-----"
PA_PAUSED=false
[ "$PA_SYNC" = false ] && PA_PAUSED=true
echo "--暂停同步 | checked=$PA_PAUSED ${PA_CMD:+$PA_CMD param1=toggle-sync} refresh=true"
printf '%s\t%s\n' '--缓存用量' "$PA_USED"
for PA_GB in 1 2 5 10; do
  PA_CHECK=false
  [ "$PA_LIMIT" = "$PA_GB" ] && PA_CHECK=true
  echo "----$PA_GB GB | checked=$PA_CHECK ${PA_CMD:+$PA_CMD param1=capacity param2=$PA_GB} refresh=true"
done
'''


def block(name, body):
    return f'# BEGIN phone-album:{name}\n{body}# END phone-album:{name}\n'


def transform(text, remove=False):
    # Only these paired blocks are ours. Never restore a whole old plugin over
    # changes the user has made to other sections since installation.
    markers = re.findall(r'^# (BEGIN|END) phone-album:(.*)$', text, re.M)
    expected = [(edge, name) for name in ('menu', 'settings') for edge in ('BEGIN', 'END')]
    if markers and markers != expected:
        raise ValueError('手机相册标记缺失或重复，未修改面板')
    clean = re.sub(r'^# BEGIN phone-album:(menu|settings)\n.*?^# END phone-album:\1\n?',
                   '', text, flags=re.M | re.S)
    if remove:
        return clean

    def anchor(pattern):
        hits = list(re.finditer(pattern, clean, re.M))
        if len(hits) != 1:
            raise ValueError('未找到唯一匹配的面板布局，未修改面板')
        return hits[0].start()

    anchor(r'^row\(\) *\{')
    anchor(r'^status_row\(\) *\{')
    gpt = anchor(r'^echo "GPT 出口 \|')
    probe = anchor(r'(?<=^echo "---"\n)echo "[^"\n]*立即探测 \|')
    more = anchor(r'^echo "[^"\n]*更多设置"$')
    settings = anchor(r'^echo "-----"\necho "--刷新面板 \|')
    if not gpt < probe < more < settings:
        raise ValueError('面板顺序已更改，未修改面板')
    return (clean[:probe] + block('menu', MENU) + clean[probe:settings]
            + block('settings', SETTINGS) + clean[settings:])


def install(remove=False, dry_run=False):
    home = Path.home()
    target = home / 'Library/Application Support/SwiftBar/Plugins/status.30s.sh'
    info = target.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('面板不是普通文件，未修改')
    before = target.read_bytes()
    after = transform(before.decode('utf-8'), remove).encode('utf-8')
    check = subprocess.run(['/bin/bash', '-n'], input=after,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if check.returncode:
        raise ValueError('面板未通过 Bash 语法检查，未修改')
    if before == after:
        return '面板无需修改'
    if dry_run:
        return '面板预检通过，未写入文件'

    backups = home / '.local/state/phone-album/swiftbar-backups'
    backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    if backups.is_symlink() or backups.stat().st_mode & 0o077:
        raise ValueError('备份目录非私有，未修改面板')
    with tempfile.NamedTemporaryFile(dir=backups, prefix='status.', suffix='.bak', delete=False) as bak:
        bak.write(before)
        bak.flush()
        os.fsync(bak.fileno())
    # Stage beside the plugin for atomic replacement, hidden from SwiftBar.
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.phone-album-', delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            tmp.write(after)
            tmp.flush()
            os.fchmod(tmp.fileno(), stat.S_IMODE(info.st_mode))
            current = target.lstat()
            if (not os.path.samestat(info, current) or info.st_mode != current.st_mode
                    or target.read_bytes() != before):
                raise ValueError('面板在安装期间发生变化，未替换文件')
            os.replace(staged, target)
        finally:
            staged.unlink(missing_ok=True)
    return '已移除手机相册菜单' if remove else '已安装手机相册菜单'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remove', action='store_true', help='仅移除手机相册相关行')
    parser.add_argument('--dry-run', action='store_true', help='仅预检，不写入面板或备份')
    args = parser.parse_args()
    try:
        print(install(args.remove, args.dry_run))
    except OSError as exc:
        parser.error(f'面板文件操作失败：{exc.strerror}')
    except ValueError as exc:
        parser.error(str(exc))
