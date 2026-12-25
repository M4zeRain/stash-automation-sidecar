from datetime import datetime, timezone
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import zipfile

import automation


SCRIPT = Path(__file__).resolve().parent.parent / 'scripts' / 'package-plugin.py'
spec = spec_from_file_location('package_plugin', SCRIPT)
package_plugin = module_from_spec(spec)
spec.loader.exec_module(package_plugin)


class PackagePluginTests(unittest.TestCase):
    def test_archive_and_index(self):
        with TemporaryDirectory() as first, TemporaryDirectory() as second:
            released_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
            for directory in (first, second):
                package_plugin.package(package_plugin.PLUGIN, Path(directory), released_at)
            archive = (Path(first) / 'stash-automation.zip').read_bytes()
            self.assertEqual(archive, (Path(second) / 'stash-automation.zip').read_bytes())
            with zipfile.ZipFile(Path(first) / 'stash-automation.zip') as files:
                self.assertEqual(files.namelist(), ['stash-automation.css', 'stash-automation.js',
                                                    'stash-automation.yml', 'stash_automation.py'])
            index = (Path(first) / 'index.yml').read_text()
            self.assertIn('- id: stash-automation\n', index)
            self.assertIn('  date: 2026-01-02 03:04:05\n', index)
            self.assertIn('  path: stash-automation.zip\n', index)
            self.assertIn(f'  sha256: {sha256(archive).hexdigest()}\n', index)

    def test_plugin_and_sidecar_have_the_same_version(self):
        manifest = (package_plugin.PLUGIN / 'stash-automation.yml').read_text()
        version = automation.VERSION if automation.VERSION.count('.') == 2 else f'{automation.VERSION}.0'
        self.assertIn(f'\nversion: {version}\n', manifest)


if __name__ == '__main__':
    unittest.main()
