"""Submission manifest: which series submit which volumes under which
approved templates.

Manifest is a JSON document::

    {
      "catalog_dir": "catalog",              // target directory (required)
      "author_pattern": "#l{ #fi.}",         // default author pattern
      "submit_cost": 1,                      // cost per new submission
      "reserved": ["Signed/Reserved.fb2"],   // signed reserved slots
      "series": [
        {
          "id": "foundation",
          "templates": [                     // approved templates, pick ONE
            {"id": "t1",
             "filename_pattern": "#Author/{#Series/}{#Padnumber. }#Title",
             "author_pattern": "#l{ #fi.}",  // optional override
             "cost": 0},                     // optional template cost
            ...
          ],
          "volumes": [
            {"path": "books/f1.fb2"},                       // new submission
            {"path": "books/f2.fb2",
             "current_name": "Asimov I/Foundation/02. X.fb2"}  // already issued
          ]
        }
      ]
    }

Relative paths are resolved against the manifest file's directory.
"""

import json
import os
from dataclasses import dataclass, field

from .normalize import normalize_receiver_name

DEFAULT_AUTHOR_PATTERN = '#l{ #fi.}'
DEFAULT_SUBMIT_COST = 1


class ManifestError(Exception):
    pass


@dataclass
class Template:
    id: str
    filename_pattern: str
    author_pattern: str
    cost: float = 0.0


@dataclass
class Volume:
    path: str                      # absolute path to the source file
    rel_path: str                  # path as written in the manifest
    current_name: str = None       # name under which it is already issued


@dataclass
class Series:
    id: str
    templates: list
    volumes: list


@dataclass
class Manifest:
    catalog_dir: str               # absolute path
    series: list
    reserved: list = field(default_factory=list)
    submit_cost: float = DEFAULT_SUBMIT_COST
    path: str = None


def _fail(message):
    raise ManifestError(message)


def load_manifest(path):
    with open(path, 'r', encoding='utf-8') as handle:
        try:
            doc = json.load(handle)
        except json.JSONDecodeError as exc:
            _fail('manifest is not valid JSON: {}'.format(exc))

    base = os.path.dirname(os.path.abspath(path))

    catalog_dir = doc.get('catalog_dir')
    if not catalog_dir:
        _fail('manifest misses "catalog_dir"')
    catalog_dir = os.path.abspath(os.path.join(base, catalog_dir))

    default_author_pattern = doc.get('author_pattern', DEFAULT_AUTHOR_PATTERN)
    submit_cost = doc.get('submit_cost', DEFAULT_SUBMIT_COST)

    reserved = doc.get('reserved', [])
    if not isinstance(reserved, list):
        _fail('"reserved" must be a list of names')

    series_docs = doc.get('series')
    if not series_docs:
        _fail('manifest has no "series"')

    series_list = []
    seen_series = set()
    seen_current = {}
    for sdoc in series_docs:
        sid = sdoc.get('id')
        if not sid:
            _fail('every series needs an "id"')
        if sid in seen_series:
            _fail('duplicate series id "{}"'.format(sid))
        seen_series.add(sid)

        template_docs = sdoc.get('templates')
        if not template_docs:
            _fail('series "{}" has no approved templates'.format(sid))
        templates = []
        seen_templates = set()
        for index, tdoc in enumerate(template_docs):
            tid = tdoc.get('id') or 't{}'.format(index + 1)
            if tid in seen_templates:
                _fail('duplicate template id "{}" in series "{}"'.format(tid, sid))
            seen_templates.add(tid)
            filename_pattern = tdoc.get('filename_pattern')
            if not filename_pattern:
                _fail('template "{}" of series "{}" misses "filename_pattern"'.format(tid, sid))
            templates.append(Template(
                id=tid,
                filename_pattern=filename_pattern,
                author_pattern=tdoc.get('author_pattern', default_author_pattern),
                cost=tdoc.get('cost', 0.0),
            ))

        volume_docs = sdoc.get('volumes')
        if not volume_docs:
            _fail('series "{}" has no volumes'.format(sid))
        volumes = []
        for vdoc in volume_docs:
            if isinstance(vdoc, str):
                vdoc = {'path': vdoc}
            rel = vdoc.get('path')
            if not rel:
                _fail('series "{}" has a volume without "path"'.format(sid))
            current_name = vdoc.get('current_name')
            if current_name:
                norm = normalize_receiver_name(current_name)
                if norm in seen_current:
                    _fail('current_name "{}" of series "{}" duplicates "{}"'.format(
                        current_name, sid, seen_current[norm]))
                seen_current[norm] = '{}:{}'.format(sid, rel)
            volumes.append(Volume(
                path=os.path.abspath(os.path.join(base, rel)),
                rel_path=rel,
                current_name=current_name,
            ))

        series_list.append(Series(id=sid, templates=templates, volumes=volumes))

    reserved_norms = set()
    for name in reserved:
        norm = normalize_receiver_name(name)
        if norm in reserved_norms:
            _fail('reserved slot "{}" duplicates another reserved slot'.format(name))
        if norm in seen_current:
            _fail('reserved slot "{}" duplicates issued name "{}"'.format(
                name, seen_current[norm]))
        reserved_norms.add(norm)

    return Manifest(
        catalog_dir=catalog_dir,
        series=series_list,
        reserved=list(reserved),
        submit_cost=submit_cost,
        path=os.path.abspath(path),
    )
