"""Preflight (read-only) up-to-date evaluation.

A preflight run evaluates only checks that explicitly declare the local
evidence they use (configuration, files or saved task values).  The result is
saved in a manifest that can be handed over to a later ``doit run
--preflight``.  During that run a check whose declared evidence is still the
same is not executed again: the preflight result is reused instead.

This module only contains format/identifier helpers.  It must not import the
dependency manager (which imports this module), so that the format can be
shared by the dependency layer, the built-in checks and the commands.
"""

import hashlib
import json
import os

MANIFEST_VERSION = 1


def canonical_json(data):
    """return a stable JSON representation of *data*"""
    return json.dumps(data, sort_keys=True, default=repr)


def normalize_evidence(evidence):
    """round-trip through JSON so tuples and lists compare equal"""
    return json.loads(canonical_json(evidence))


def digest(data):
    """short stable digest of arbitrary JSON-able data"""
    return hashlib.md5(canonical_json(data).encode('utf-8')).hexdigest()


def config_digest(config, encoder=None):
    """digest configuration the same way ``config_changed`` does"""
    if isinstance(config, str):
        return config
    data = json.dumps(config, sort_keys=True, cls=encoder)
    return hashlib.md5(data.encode('utf-8')).hexdigest()


def file_evidence(path):
    """content based evidence for a file used by a local check"""
    try:
        with open(path, 'rb') as file_data:
            md5 = hashlib.md5()
            for block in iter(lambda: file_data.read(128 * md5.block_size), b''):
                md5.update(block)
    except OSError:
        return {'path': path, 'exists': False}
    stat = os.stat(path)
    return {
        'path': path,
        'exists': True,
        'size': stat.st_size,
        'mtime_ns': stat.st_mtime_ns,
        'md5': md5.hexdigest(),
    }


def check_id(utd):
    """stable identifier for an uptodate item.

    Must not depend on memory addresses: preflight and the night run are
    different processes.
    """
    identifier = getattr(utd, 'preflight_id', None)
    if identifier is not None:
        return identifier() if callable(identifier) else identifier
    if isinstance(utd, bool):
        return 'bool'
    module = getattr(utd, '__module__', type(utd).__module__)
    name = getattr(utd, '__qualname__', getattr(utd, '__name__',
                                                type(utd).__qualname__))
    return '{}:{}'.format(module, name)


def load_manifest(path):
    """load and validate a preflight manifest"""
    with open(path, 'r', encoding='utf-8') as manifest_file:
        data = json.load(manifest_file)
    if data.get('version') != MANIFEST_VERSION:
        raise ValueError(
            "Unsupported preflight manifest version {!r} in {!r}.".format(
                data.get('version'), path))
    if not isinstance(data.get('tasks'), dict):
        raise ValueError(
            "Invalid preflight manifest {!r}: missing 'tasks'.".format(path))
    return data


def save_manifest(path, data):
    """write a preflight manifest as stable, human readable JSON"""
    with open(path, 'w', encoding='utf-8') as manifest_file:
        json.dump(data, manifest_file, indent=2, sort_keys=True)
        manifest_file.write('\n')
