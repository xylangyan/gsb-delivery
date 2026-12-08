"""Persistent per-volume metadata cache.

Cold run: every volume is opened exactly once; its full body is read in a
single pass, the md5 checksum is derived from the same bytes, and metadata
is parsed from the same bytes via ``ebookmeta.get_metadata_from_bytes``.
The extracted snapshot (metadata fields + md5) is stored in a JSON cache
file keyed by absolute path and validated by (size, mtime_ns).

Warm runs (a permitted small change: an added/changed volume, a changed
template list, ...) reuse the cache and only read volumes that are new or
changed on disk, so a single small change costs a tiny fraction of the
cold run.
"""

import hashlib
import json
import os
from dataclasses import dataclass

import ebookmeta

CACHE_VERSION = 1

_SNAPSHOT_FIELDS = (
    'identifier', 'title', 'author_list', 'series', 'series_index',
    'lang', 'translator_list', 'format', 'format_version',
)


@dataclass
class VolumeMeta:
    path: str
    md5: str
    meta: ebookmeta.Metadata
    from_cache: bool


def _snapshot(meta):
    return {name: getattr(meta, name) for name in _SNAPSHOT_FIELDS}


def _restore(path, snap):
    meta = ebookmeta.Metadata()
    for name in _SNAPSHOT_FIELDS:
        setattr(meta, name, snap[name])
    meta.file = path
    return meta


class MetadataCache:
    def __init__(self, cache_path=None):
        self.cache_path = cache_path
        self.hits = 0
        self.misses = 0
        self._entries = {}
        if cache_path and os.path.exists(cache_path):
            with open(cache_path, 'r', encoding='utf-8') as handle:
                doc = json.load(handle)
            if doc.get('version') == CACHE_VERSION:
                self._entries = doc.get('entries', {})

    def get(self, path, tracker):
        """Return VolumeMeta for `path`, reading the body at most once."""
        key = os.path.abspath(path)
        stat = os.stat(path)
        entry = self._entries.get(key)
        if (entry is not None
                and entry.get('size') == stat.st_size
                and entry.get('mtime_ns') == stat.st_mtime_ns):
            self.hits += 1
            return VolumeMeta(path=key, md5=entry['md5'],
                              meta=_restore(key, entry['meta']),
                              from_cache=True)

        data = tracker.read_bytes(key)
        digest = hashlib.md5(data).hexdigest()
        meta = ebookmeta.get_metadata_from_bytes(data, key)
        self._entries[key] = {
            'size': stat.st_size,
            'mtime_ns': stat.st_mtime_ns,
            'md5': digest,
            'meta': _snapshot(meta),
            'names': {},
        }
        self.misses += 1
        return VolumeMeta(path=key, md5=digest, meta=meta, from_cache=False)

    def get_name(self, path, template, volume_meta):
        """Receiving name for a volume under a template.

        Cached per (volume, template patterns); a permitted small change
        (new/changed volume, changed template list) therefore does not
        re-evaluate names for untouched volumes.
        """
        key = os.path.abspath(path)
        entry = self._entries[key]
        names = entry.setdefault('names', {})
        template_key = '{}\n{}'.format(template.filename_pattern,
                                       template.author_pattern)
        name = names.get(template_key)
        if name is None:
            name = volume_meta.meta.get_filename_by_pattern(
                template.filename_pattern, template.author_pattern,
                md5=volume_meta.md5)
            names[template_key] = name
        return name

    def save(self):
        if not self.cache_path:
            return
        directory = os.path.dirname(self.cache_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        doc = {'version': CACHE_VERSION, 'entries': self._entries}
        with open(self.cache_path, 'w', encoding='utf-8') as handle:
            json.dump(doc, handle, ensure_ascii=False, indent=1, sort_keys=True)
