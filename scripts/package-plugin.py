#!/usr/bin/env python3
"""Pack the Stash plugin, and write the index that lets Stash install and update it."""

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re
import sys
import zipfile


PLUGIN = Path(__file__).resolve().parent.parent / 'plugin' / 'stash-automation'


def package(plugin, destination, released_at):
    manifest = (plugin / f'{plugin.name}.yml').read_text()
    name, description, version = (
        re.search(rf'^{key}: (.+)$', manifest, re.M)[1] for key in ('name', 'description', 'version'))
    archive = destination / f'{plugin.name}.zip'
    # Stash expects the files at the top level. Fixed times give the same archive for the same source.
    with zipfile.ZipFile(archive, 'x', zipfile.ZIP_DEFLATED) as target:
        for source in sorted(path for path in plugin.iterdir() if path.is_file()):
            entry = zipfile.ZipInfo(source.name, (1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            target.writestr(entry, source.read_bytes())
    # Stash offers an update when this date is newer than the installed one.
    (destination / 'index.yml').write_text(f'''\
- id: {plugin.name}
  name: {name}
  metadata:
    description: {description}
  version: {version}
  date: {released_at:%Y-%m-%d %H:%M:%S}
  path: {archive.name}
  sha256: {sha256(archive.read_bytes()).hexdigest()}
''')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit(f'Usage: {sys.argv[0]} OUTPUT_DIRECTORY UNIX_TIME')
    package(PLUGIN, Path(sys.argv[1]), datetime.fromtimestamp(int(sys.argv[2]), timezone.utc))
