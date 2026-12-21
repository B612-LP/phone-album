"""Run with /usr/bin/python3 menu/test_install.py; no real plugin or CLI is used."""

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


HERE = Path(__file__).resolve().parent
FIXTURE = r'''#!/bin/bash
row() { printf '%s\t%s | refresh=true %s\n' "$1" "$2" "$3"; }
status_row() { row "$1" ":circle.fill:  $2" "$3"; }
echo "🟢"
echo "---"
echo "GPT 出口 | size=11"
echo "---"
echo "立即探测 | refresh=true"
echo "更多设置"
echo "--自定义选项"
echo "-----"
echo "--刷新面板 | refresh=true"
'''


class MenuTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='fake home ', dir=HERE)
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.env = dict(os.environ, HOME=directory.name)
        self.plugin = self.home / 'Library/Application Support/SwiftBar/Plugins/status.30s.sh'
        self.backups = self.home / '.local/state/phone-album/swiftbar-backups'
        self.plugin.parent.mkdir(parents=True)
        self.plugin.write_text(FIXTURE, encoding='utf-8')
        self.plugin.chmod(0o751)
        self.cli = self.home / '.local/bin/phone-album'
        self.cli.parent.mkdir(parents=True)

    def install(self, *args, success=True):
        result = subprocess.run([sys.executable, HERE / 'install.py', *args], env=self.env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stdout + result.stderr

    def render(self, report):
        self.cli.write_text('#!/bin/bash\n[ "$1" = menu ] || exit 1\nprintf "%s\\n" "$REPORT"\n')
        self.cli.chmod(0o700)
        result = subprocess.run([self.plugin], env=dict(self.env, REPORT=report),
                                capture_output=True, text=True, check=True, timeout=5)
        self.assertEqual(result.stderr, '')
        return result.stdout

    def test_round_trip(self):
        self.install('--dry-run')
        self.assertFalse(self.backups.exists())
        self.assertEqual(self.plugin.read_text(), FIXTURE)
        self.install()
        first = self.plugin.stat().st_ino
        self.install()
        self.assertEqual(self.plugin.stat().st_ino, first)
        self.assertEqual(stat.S_IMODE(self.plugin.stat().st_mode), 0o751)
        backup, = self.backups.iterdir()
        self.assertEqual(backup.read_text(), FIXTURE)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.backups.stat().st_mode), 0o700)
        self.plugin.write_text(self.plugin.read_text().replace('自定义选项', '新选项'))
        self.install('--remove')
        self.install('--remove')
        self.assertEqual(len(list(self.backups.iterdir())), 2)
        self.assertEqual(self.plugin.read_text(), FIXTURE.replace('自定义选项', '新选项'))
        self.assertEqual(stat.S_IMODE(self.plugin.stat().st_mode), 0o751)

    def test_rows_and_actions(self):
        self.install()
        out = self.render('connected\ttrue\t832 MiB\t2\ttrue')
        self.assertTrue(out.startswith('🟢\n---\nGPT 出口 | size=11\n---\n手机相册 | size=11\n'))
        self.assertIn('一加 Ace 5 Pro\t:circle.fill:  已连接', out)
        self.assertIn('自动剪贴板\t:circle.fill:  已开启', out)
        self.assertLess(out.index('打开手机相册'), out.index('立即探测'))
        self.assertIn('更多设置\n--自定义选项\n-----\n--暂停同步 | checked=false', out)
        self.assertIn('--缓存用量\t832 MiB\n', out)
        for action in ['toggle-clipboard', 'open', 'toggle-sync']:
            self.assertIn(f'bash="{self.cli}" terminal=false param1={action}', out)
        for n in (1, 2, 5, 10):
            self.assertIn(f'----{n} GB | checked={str(n == 2).lower()}', out)
            self.assertIn(f'param1=capacity param2={n} refresh=true', out)
        offline = self.render('offline\tfalse\t0 B\t1\ttrue')
        self.assertIn('一加 Ace 5 Pro\t:circle.fill:  离线 | refresh=true sfsize=8 sfcolor=#8E8E93', offline)
        self.assertIn('自动剪贴板\t:circle.fill:  已暂停', offline)
        paused = self.render('paused\tfalse\t1.5 GiB\t10\tfalse')
        self.assertIn('--暂停同步 | checked=true', paused)
        self.assertIn('----10 GB | checked=true', paused)

    def test_unavailable_or_invalid_cli_never_supplies_menu_content(self):
        self.install()
        fallback = subprocess.check_output([self.plugin], env=self.env, text=True, timeout=5)
        self.assertIn('离线', fallback)
        self.assertNotIn('bash=', fallback)
        self.assertNotIn('param1=', fallback)
        for report in ('connected\ttrue\t1 B | bash=unexpected\t1\ttrue',
                       'connected\ttrue\t1 B\t1\ttrue\nextra data'):
            self.assertEqual(self.render(report), fallback)

    def test_stalled_cli_cannot_block_the_panel(self):
        self.install()
        self.cli.write_text('#!/usr/bin/python3\nimport signal\nsignal.alarm(8)\nsignal.pause()\n')
        self.cli.chmod(0o700)
        result = subprocess.run([self.plugin], env=self.env, text=True, check=True,
                                capture_output=True, timeout=5)
        self.assertIn('离线', result.stdout)
        self.assertIn('--刷新面板', result.stdout)
        self.assertEqual(result.stderr, '')

    def test_unknown_layout_syntax_error_and_broken_markers_refuse_writes(self):
        for original in (FIXTURE.replace('立即探测', 'X'), FIXTURE + 'if secret; then\n',
                         FIXTURE + '# BEGIN phone-album:menu\n'):
            self.plugin.write_text(original)
            self.assertNotIn('secret', self.install(success=False))
            self.assertEqual(self.plugin.read_text(), original)
            self.assertFalse(self.backups.exists())


if __name__ == '__main__':
    unittest.main()
