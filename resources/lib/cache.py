# -*- coding: utf-8 -*-
"""Small file-based JSON cache with per-entry expiry.

Each entry is one file named by the SHA-1 of its key, so lookups never need
to read an index. Expired files are removed lazily (on read) and by prune().
"""
import hashlib
import json
import os
import shutil
import time


class Cache(object):
    def __init__(self, directory, enabled=True):
        self.directory = directory
        self.enabled = enabled
        self._gen_path = os.path.normpath(directory) + '.gen'
        if not os.path.isdir(directory):
            os.makedirs(directory)
        try:
            with open(self._gen_path, 'r') as f:
                self.generation = f.read().strip()
        except (IOError, OSError):
            self.generation = '0'

    def make_key(self, *parts):
        # The generation is part of every key, so bump() invalidates everything at once.
        raw = json.dumps((self.generation,) + parts, sort_keys=True, ensure_ascii=True,
                         default=str)
        return hashlib.sha1(raw.encode('utf-8')).hexdigest()

    def bump(self):
        """Invalidate all entries without deleting files (safe while another
        Kodi process is reading the cache). Old entries expire and get pruned."""
        self.generation = str(int(time.time() * 1000))
        try:
            with open(self._gen_path, 'w') as f:
                f.write(self.generation)
        except (IOError, OSError):
            pass

    def _path(self, key):
        return os.path.join(self.directory, key + '.json')

    def get(self, key):
        if not self.enabled:
            return None
        path = self._path(key)
        try:
            with open(path, 'r', encoding='utf-8') as f:
                entry = json.load(f)
        except (IOError, OSError, ValueError):
            return None
        if entry.get('expires', 0) < time.time():
            self._remove(path)
            return None
        return entry.get('data')

    def set(self, key, data, ttl):
        if not self.enabled or ttl <= 0:
            return
        path = self._path(key)
        tmp = path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({'expires': time.time() + ttl, 'data': data}, f)
            os.replace(tmp, path)
        except (IOError, OSError):
            self._remove(tmp)

    def prune(self):
        """Delete expired entries. Cheap enough to run on the root menu."""
        now = time.time()
        try:
            names = os.listdir(self.directory)
        except OSError:
            return
        for name in names:
            path = os.path.join(self.directory, name)
            if name.endswith('.tmp'):
                self._remove(path)
                continue
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    if json.load(f).get('expires', 0) < now:
                        raise ValueError
            except (IOError, OSError, ValueError):
                self._remove(path)

    def clear(self):
        shutil.rmtree(self.directory, ignore_errors=True)
        os.makedirs(self.directory)

    @staticmethod
    def _remove(path):
        try:
            os.remove(path)
        except OSError:
            pass
