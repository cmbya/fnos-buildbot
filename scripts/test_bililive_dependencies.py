"""Offline regression tests for exact-version release recovery."""
import hashlib
import io
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import build_bililive as builder


def archive(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w:gz') as tf:
        for name, content in entries:
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tf.addfile(member, io.BytesIO(content))
    return output.getvalue()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / 'work'
        self.work.mkdir()
        self.old = self.root / 'old.fpk'
        self.pin = dict(builder.RECOVERY_FPK)
        self.assets = dict(builder.RECOVERY_ASSETS)
        self.elf = b'\x7fELF\x02\x01' + b'\0' * 12 + b'\x3e\0' + b'test'
        self.fonts = {key: (key + ' test').encode() for key in self.assets if key.endswith('.ttf')}
        for key, contents in self.fonts.items():
            url, _, _, members = self.assets[key]
            self.assets[key] = (url, hashlib.sha256(contents).hexdigest(), len(contents), members)
        self.pins = {}
        for key, (url, _, _, _) in self.assets.items():
            repo, tail = url.removeprefix('https://github.com/').split('/releases/download/')
            tag, name = tail.split('/')
            self.pins[key] = (repo, tag, name)
        self.meta = {
            'repo': 'renmu123/biliLive-tools', 'tag': self.pin['version'],
            'version': self.pin['version'], 'commit': self.pin['commit'],
            'dependencies': [{'url': url, 'sha256': digest, 'size': size}
                             for url, digest, size, _ in self.assets.values()],
        }
        self.entries = [('native/BUILD.json', json.dumps(self.meta).encode())]
        for key, (_, _, _, members) in self.assets.items():
            for member in members:
                self.entries.append(('./native/bundle/' + member, self.fonts.get(key, self.elf)))
        self.make_fpk()
        self.calls = []
        self.addCleanup(patch.stopall)
        patch.object(builder, 'RECOVERY_FPK', self.pin).start()
        patch.object(builder, 'RECOVERY_ASSETS', self.assets).start()

    def make_fpk(self):
        self.old.write_bytes(archive([('app.tgz', archive(self.entries))]))
        self.pin.update(sha256=builder.sha(self.old), size=self.old.stat().st_size)

    def download(self, url, dest, provenance):
        self.calls.append(url)
        if url != self.pin['url']:
            raise builder.ReleaseUnavailable('HTTP 404')
        shutil.copyfile(self.old, dest)
        provenance.append({'url': url, 'sha256': builder.sha(dest), 'size': dest.stat().st_size})

    def test_multiple_missing_assets_one_fpk(self):
        provenance = []
        with patch.object(builder, 'download', side_effect=self.download):
            result = builder.preload_release_assets(self.pins, self.work, provenance)
        self.assertEqual(self.calls.count(self.pin['url']), 1)
        self.assertEqual(result['DanmakuFactory'].read_bytes(), self.elf)
        self.assertEqual((result['BaseBinary'] / 'ffmpeg').read_bytes(), self.elf)
        self.assertEqual((result['BaseBinary'] / 'ffprobe').read_bytes(), self.elf)
        for key, font in self.fonts.items():
            self.assertEqual(result[key].read_bytes(), font)
        self.assertEqual(len(provenance), len(self.pins))
        self.assertTrue(all(r['recovery'] == 'verified-fpk-members' for r in provenance))
        self.assertEqual({r['requested_url'] for r in provenance}, {r[0] for r in self.assets.values()})

    def test_upstream_preferred(self):
        def available(url, dest, provenance):
            dest.write_bytes(b'upstream')
        with patch.object(builder, 'download', side_effect=available), patch.object(builder, 'recover_release_assets') as recover:
            result = builder.preload_release_assets(self.pins, self.work, [])
        recover.assert_not_called()
        self.assertTrue(all(p.read_bytes() == b'upstream' for p in result.values()))

    def test_new_version_no_recovery(self):
        self.pins['DanmakuFactory'] = ('renmu123/DanmakuFactory', 'v9.9.9', 'DanmakuFactory-linux-x86_64-CLI.zip')
        with patch.object(builder, 'download', side_effect=self.download), self.assertRaises(builder.ReleaseUnavailable):
            builder.preload_release_assets(self.pins, self.work, [])
        self.assertNotIn(self.pin['url'], self.calls)

    def test_integrity_failure_no_recovery(self):
        with patch.object(builder, 'download', side_effect=RuntimeError('Asset integrity mismatch')), patch.object(builder, 'recover_release_assets') as recover:
            with self.assertRaisesRegex(RuntimeError, 'integrity mismatch'):
                builder.preload_release_assets(self.pins, self.work, [])
        recover.assert_not_called()

    def test_tampered_fpk(self):
        self.pin['sha256'] = '0' * 64
        with patch.object(builder, 'download', side_effect=self.download), self.assertRaisesRegex(RuntimeError, 'historical SHA256'):
            builder.preload_release_assets(self.pins, self.work, [])

    def test_wrong_dependency_provenance(self):
        self.meta['dependencies'][0]['sha256'] = '0' * 64
        self.entries[0] = ('native/BUILD.json', json.dumps(self.meta).encode())
        self.make_fpk()
        with patch.object(builder, 'download', side_effect=self.download), self.assertRaisesRegex(RuntimeError, 'provenance mismatch'):
            builder.preload_release_assets(self.pins, self.work, [])

    def test_wrong_font(self):
        font_name = './native/bundle/fonts/NotoSansSC-Regular.ttf'
        self.entries = [(name, b'wrong' if name == font_name else contents) for name, contents in self.entries]
        self.make_fpk()
        with patch.object(builder, 'download', side_effect=self.download), self.assertRaisesRegex(RuntimeError, 'font does not match'):
            builder.preload_release_assets(self.pins, self.work, [])

    def test_missing_binary(self):
        self.entries = [(name, contents) for name, contents in self.entries if not name.endswith('/DanmakuFactory')]
        self.make_fpk()
        with patch.object(builder, 'download', side_effect=self.download), self.assertRaisesRegex(RuntimeError, 'member inventory mismatch'):
            builder.preload_release_assets(self.pins, self.work, [])

    def test_http_404_not_403(self):
        request = urllib.request.Request('https://example.invalid')
        for code, error_type in [(404, builder.ReleaseUnavailable), (403, RuntimeError)]:
            with patch.object(urllib.request, 'urlopen', side_effect=urllib.error.HTTPError(request.full_url, code, 'test', {}, None)):
                with self.assertRaises(error_type) as context:
                    builder.fetch(request, lambda r: r)
                self.assertIs(type(context.exception), error_type)


if __name__ == '__main__':
    unittest.main()
