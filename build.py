#!/usr/bin/env python3
"""Build an installable Kodi zip: dist/plugin.video.herohero.co-<version>.zip

Only add-on files are packed; dev/ (captured pages, HAR) and build output are left out.
"""
import os
import re
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
ADDON_ID = os.path.basename(ROOT) if os.path.basename(ROOT).startswith('plugin.') \
    else 'plugin.video.herohero.co'
INCLUDE = ["addon.xml", "default.py", "service.py", "resources"]
SKIP_DIRS = {'__pycache__'}
SKIP_EXT = {'.pyc', '.pyo'}


def main():
    with open(os.path.join(ROOT, 'addon.xml'), encoding='utf-8') as f:
        version = re.search(r'<addon[^>]+version="([^"]+)"', f.read()).group(1)
    dist = os.path.join(ROOT, 'dist')
    os.makedirs(dist, exist_ok=True)
    out = os.path.join(dist, '%s-%s.zip' % (ADDON_ID, version))
    count = 0
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as zf:
        for entry in INCLUDE:
            path = os.path.join(ROOT, entry)
            if os.path.isfile(path):
                zf.write(path, '%s/%s' % (ADDON_ID, entry))
                count += 1
                continue
            for dirpath, dirnames, filenames in os.walk(path):
                dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
                for name in filenames:
                    if os.path.splitext(name)[1] in SKIP_EXT:
                        continue
                    full = os.path.join(dirpath, name)
                    rel = os.path.relpath(full, ROOT).replace(os.sep, '/')
                    zf.write(full, '%s/%s' % (ADDON_ID, rel))
                    count += 1
    print('Wrote %s (%d files)' % (out, count))


if __name__ == '__main__':
    main()
