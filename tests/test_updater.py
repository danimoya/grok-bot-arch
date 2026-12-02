import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import tarfile
import tempfile
import unittest
from unittest import mock

path = Path(__file__).resolve().parents[1] / 'bin/grok-bot-update'
loader = importlib.machinery.SourceFileLoader('updater', str(path))
spec = importlib.util.spec_from_loader(loader.name, loader)
updater = importlib.util.module_from_spec(spec)
loader.exec_module(updater)


class UpdaterTests(unittest.TestCase):
    def test_source_selection_ignores_partial_and_repacked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('grok-bot-old.rpm', 'grok-bot-new.deb', 'grok-bot.rpm.part', 'grok-bot.pkg.tar.zst'):
                (root / name).touch()
            os.utime(root / 'grok-bot-old.rpm', ns=(1, 1))
            os.utime(root / 'grok-bot-new.deb', ns=(2, 2))
            self.assertEqual(updater.choose_source(root).name, 'grok-bot-new.deb')

    def test_archive_path_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / 'bad.tar'
            with tarfile.open(archive, 'w') as tar:
                item = tarfile.TarInfo('../escaped')
                item.size = 1
                tar.addfile(item, io.BytesIO(b'x'))
            with self.assertRaisesRegex(ValueError, 'Unsafe archive path'):
                updater.archive_names(archive)

    def test_archive_symlink_cannot_write_outside_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / 'stage'
            stage.mkdir()
            outside = root / 'outside'
            outside.mkdir()
            archive = root / 'grok-bot.rpm'
            with tarfile.open(archive, 'w') as tar:
                link = tarfile.TarInfo('./opt/link')
                link.type = tarfile.SYMTYPE
                link.linkname = str(outside)
                tar.addfile(link)
                item = tarfile.TarInfo('./opt/link/escaped')
                item.size = 1
                tar.addfile(item, io.BytesIO(b'x'))
            with self.assertRaises(updater.subprocess.CalledProcessError):
                updater.extract_payload(archive, stage)
            self.assertFalse((outside / 'escaped').exists())

    def test_shell_interpolation_inputs_are_rejected(self):
        for version, filename in [('1.2.3;touch /tmp/x', 'grok-bot.rpm'), ('1.2.3', '$(id).rpm')]:
            with self.assertRaises(ValueError):
                updater.pkgbuild(version, filename, 'a' * 64, False)

    def test_asar_reads_embedded_version_and_rejects_other_apps(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'app.asar'
            for name, expected in [('sand', '0.75.3'), ('another-app', None)]:
                data = json.dumps({'name': name, 'version': '0.75.3'}).encode()
                header = json.dumps({'files': {'package.json': {'size': len(data), 'offset': '0'}}}).encode()
                target.write_bytes(struct.pack('<4I', 4, len(header) + 8, len(header) + 4, len(header)) + header + data)
                if expected:
                    self.assertEqual(updater.app_version(target), expected)
                else:
                    with self.assertRaises(ValueError):
                        updater.app_version(target)

    def test_rejects_truncated_asar(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'app.asar'
            target.write_bytes(b'bad')
            with self.assertRaises(ValueError):
                updater.app_version(target)

    def test_validate_download_url_enforces_https_host_and_filename(self):
        good = 'https://downloads.cursor.com/grokbot/stable/abc/linux/x64/grok-bot-1.6.0-1.x86_64.rpm'
        self.assertEqual(updater.validate_download_url(good, 'rpm'), (good, 'grok-bot-1.6.0-1.x86_64.rpm'))
        for bad in (
            'http://downloads.cursor.com/grokbot/grok-bot-1.6.0-1.x86_64.rpm',
            'https://evil.example.com/grok-bot-1.6.0-1.x86_64.rpm',
            'https://downloads.cursor.com/grokbot/other-app.rpm',
            'https://downloads.cursor.com/grokbot/grok-bot-1.6.0-1.x86_64.deb',
        ):
            with self.assertRaises(ValueError):
                updater.validate_download_url(bad, 'rpm')

    def test_download_release_sends_user_agent_and_verifies_length(self):
        url = 'https://downloads.cursor.com/grokbot/stable/abc/linux/x64/grok-bot-1.6.0-1.x86_64.rpm'
        release = {'version': '1.6.0', 'rpmUrl': url}
        payload = b'rpm-payload'

        class FakeResponse(io.BytesIO):
            def __init__(self, body: bytes, content_length: int):
                super().__init__(body)
                self.headers = {'Content-Length': str(content_length)}

            def geturl(self):
                return url

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        seen_ua = []

        def fake_urlopen(request, timeout=0):
            seen_ua.append(request.get_header('User-agent'))
            return FakeResponse(payload, len(payload))

        with tempfile.TemporaryDirectory() as tmp:
            downloads = Path(tmp)
            with mock.patch.object(updater.urllib.request, 'urlopen', side_effect=fake_urlopen):
                target = updater.download_release(downloads, release, 'rpm')
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(seen_ua, [f'grok-bot-arch/{updater.VERSION}'])

            # Incomplete download cleans up .part and fails.
            target.unlink()
            with mock.patch.object(updater.urllib.request, 'urlopen', return_value=FakeResponse(b'short', 99)):
                with self.assertRaisesRegex(ValueError, 'Incomplete download'):
                    updater.download_release(downloads, release, 'rpm')
            self.assertEqual(list(downloads.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
