"""
Ordered, resumable dataset export driven by an application manifest.

An application manifest (申请单) lists catalog entries in delivery order.
Each slot is one of:

* a fixed catalog id with an optional pinned version::

      {"slot": "t1", "request": {"kind": "id", "id": "A", "version": 7}}

* a name alias carrying the binding that was approved for this round::

      {"slot": "t2", "request": {"kind": "alias", "name": "garden",
                                 "binding": {"id": "A", "version": 7}}}

The approved binding (never the live name->id resolution) is used for the
package_show call, so a later same-named dataset cannot slide into an
unfinished slot after recovery.

Only confirmable outcomes are recorded in the checkpoint file:

* a complete package_show reply (with the resolved id/version and a
  sha256 fingerprint of the body), or
* an attributed terminal error reply with concrete evidence.

Settled slots are kept in a per-slot map, so completed records are not
assumed to be a contiguous prefix.  On resume every slot keeps its original
request and approval; slots already settled are reconstructed from the
checkpoint without another API call.  Slots that explicitly approve the
same ``(id, version)`` share one stored body and one package_show fetch
per target while every slot still emits its own ordered output envelope
carrying its original slot identity.
"""

import gzip
import hashlib
import json
import os
import sys
from datetime import datetime, timezone

from ckanapi.cli import workers
from ckanapi.cli.utils import compact_json, quiet_int_pipe

MANIFEST_FORMAT = 'ckanapi-ordered-application/v1'
CHECKPOINT_FORMAT = 'ckanapi-ordered-checkpoint/v1'
OUTPUT_FORMAT = 'ckanapi-ordered-export/v1'

EXIT_OK = 0
EXIT_WORKER_ERROR = 1
EXIT_INTERRUPTED = 2
EXIT_BAD_MANIFEST = 3
EXIT_STATE_MISMATCH = 4

_PENDING = 'pending'
_COMPLETE = 'complete'
_ERROR = 'error'


class ManifestError(ValueError):
    """The application manifest is missing or malformed."""


class CheckpointError(ValueError):
    """The checkpoint file cannot be read or is incompatible."""


class CheckpointMismatch(CheckpointError):
    """A checkpoint belongs to a different application manifest."""


def now_iso(clock=None):
    if clock is not None:
        return clock()
    return datetime.now(timezone.utc).isoformat()


def canonical_json(value):
    """Deterministic UTF-8 JSON bytes used for digests and body hashes."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def clean_version(value, where):
    """Normalize a pinned version to a string, or None when unpinned."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ManifestError('{0}: version must be a string or number'.format(where))
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        trimmed = value.strip()
        if not trimmed:
            return None
        return trimmed
    raise ManifestError('{0}: version must be a string or number'.format(where))


def normalize_target(target, where):
    """Normalize an approved ``{id, version?}`` binding target."""
    if not isinstance(target, dict):
        raise ManifestError('{0}: binding must be an object with an "id"'.format(where))
    target_id = target.get('id') or target.get('dataset_id') or target.get('package_id')
    if not isinstance(target_id, str) or not target_id.strip():
        raise ManifestError('{0}: binding requires a non-empty string "id"'.format(where))
    return {
        'id': target_id.strip(),
        'version': clean_version(target.get('version'), where),
    }


def normalize_request(request, where):
    """
    Normalize a slot request to one of:

    * ``{'kind': 'id', 'id': ..., 'version': ...|None}``
    * ``{'kind': 'name', 'name': ...}`` (live name resolution)
    * ``{'kind': 'alias', 'name': ..., 'binding': {'id', 'version'}}``
    """
    if not isinstance(request, dict):
        raise ManifestError('{0}: request must be a JSON object'.format(where))

    kind = request.get('kind') or request.get('type')
    kind = str(kind).lower() if kind else None

    binding_raw = (request.get('binding') or request.get('approved')
                   or request.get('bind'))
    if kind == 'alias' or (binding_raw is not None and kind in (None, 'alias', 'name')):
        name = request.get('name') or request.get('alias') or request.get('title')
        if not isinstance(name, str) or not name.strip():
            raise ManifestError('{0}: alias request requires a "name"'.format(where))
        if binding_raw is None:
            raise ManifestError(
                '{0}: alias "{1}" requires an approved binding object '
                'with an "id" (and optional "version")'.format(where, name))
        binding = normalize_target(binding_raw, '{0} binding'.format(where))
        return {'kind': 'alias', 'name': name.strip(), 'binding': binding}

    if kind == 'name' or (kind is None and request.get('name') and not request.get('id')):
        name = request.get('name') or request.get('alias')
        if not isinstance(name, str) or not name.strip():
            raise ManifestError('{0}: name request requires a "name"'.format(where))
        return {'kind': 'name', 'name': name.strip()}

    target_id = request.get('id') or request.get('dataset_id') or request.get('package_id')
    if kind in (None, 'id', 'dataset'):
        if not isinstance(target_id, str) or not target_id.strip():
            raise ManifestError('{0}: id request requires a non-empty string "id"'.format(where))
        return {
            'kind': 'id',
            'id': target_id.strip(),
            'version': clean_version(request.get('version'), where),
        }

    raise ManifestError('{0}: unknown request kind {1!r}'.format(where, kind))


def slot_fetch_params(request):
    """
    Build the package_show parameters for a normalized request.

    Alias slots fetch the *approved binding* target, never the alias name,
    so live catalog renames cannot redirect them.
    """
    if request['kind'] == 'alias':
        target = request['binding']
    elif request['kind'] == 'id':
        target = request
    else:
        return {'id': request['name']}
    params = {'id': target['id']}
    if target.get('version') is not None:
        params['version'] = target['version']
    return params


def slot_target_key(request):
    """
    Identity of the approved version a slot refers to.

    Slots with the same key explicitly ask for the same material version
    and may share one body / one fetch.
    """
    params = slot_fetch_params(request)
    return [params['id'], params.get('version')]


def normalize_slot(entry, order):
    if not isinstance(entry, dict):
        raise ManifestError('manifest slot #{0} must be a JSON object'.format(order + 1))

    slot_id = entry.get('slot') or entry.get('slot_id') or entry.get('ticket')
    if slot_id is None or not str(slot_id).strip():
        slot_id = 'slot-{0:03d}'.format(order + 1)
    slot_id = str(slot_id).strip()

    if entry.get('request') is not None:
        request = normalize_request(entry['request'], 'slot {0!r}'.format(slot_id))
    elif any(key in entry for key in ('binding', 'approved', 'bind')):
        request = normalize_request({
            'kind': 'alias',
            'name': entry.get('name') or entry.get('alias'),
            'binding': (entry.get('binding') or entry.get('approved')
                        or entry.get('bind')),
        }, 'slot {0!r}'.format(slot_id))
    elif 'id' in entry:
        request = normalize_request({
            'kind': 'id',
            'id': entry.get('id'),
            'version': entry.get('version'),
        }, 'slot {0!r}'.format(slot_id))
    elif 'name' in entry or 'alias' in entry:
        request = normalize_request({
            'kind': 'name',
            'name': entry.get('name') or entry.get('alias'),
        }, 'slot {0!r}'.format(slot_id))
    else:
        raise ManifestError(
            'slot {0!r} must contain "request", "id", or "name"+"binding"'.format(slot_id))

    return {
        'slot': slot_id,
        'order': order,
        'request': request,
        'params': slot_fetch_params(request),
        'target_key': slot_target_key(request),
    }


def parse_manifest(data, source=None):
    if isinstance(data, list):
        data = {'slots': data}
    if not isinstance(data, dict):
        raise ManifestError('manifest must be a JSON object')
    raw_slots = data.get('slots') or data.get('entries') or data.get('items')
    if not isinstance(raw_slots, list) or not raw_slots:
        raise ManifestError('manifest must contain a non-empty "slots" list')

    slots = [normalize_slot(entry, i) for i, entry in enumerate(raw_slots)]

    seen = set()
    for slot in slots:
        if slot['slot'] in seen:
            raise ManifestError('duplicate slot id {0!r}'.format(slot['slot']))
        seen.add(slot['slot'])

    application_id = (data.get('application_id') or data.get('application')
                      or data.get('app_id') or data.get('id'))
    if application_id is None or not str(application_id).strip():
        digest_input = canonical_json({'slots': [
            {'slot': s['slot'], 'order': s['order'], 'request': s['request']}
            for s in slots]})
        application_id = 'application-' + sha256_hex(digest_input)[:12]
    application_id = str(application_id)

    normalized = {
        'format': MANIFEST_FORMAT,
        'application_id': application_id,
        'slots': [
            {'slot': s['slot'], 'order': s['order'], 'request': s['request']}
            for s in slots],
    }
    digest = sha256_hex(canonical_json(normalized))
    return {
        'format': MANIFEST_FORMAT,
        'application_id': application_id,
        'manifest_sha256': digest,
        'source': source,
        'slots': slots,
    }


def load_manifest(source):
    """Load a manifest from a path, a binary/text file-like, or a dict."""
    if isinstance(source, dict):
        return parse_manifest(source)
    if hasattr(source, 'read'):
        raw = source.read()
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8')
        return parse_manifest(json.loads(raw))
    if isinstance(source, (str, os.PathLike)):
        path = os.fspath(source)
        try:
            with open(path, 'rb') as handle:
                data = json.loads(handle.read().decode('utf-8'))
        except OSError as exc:
            raise ManifestError('cannot read manifest {0}: {1}'.format(path, exc))
        except ValueError as exc:
            raise ManifestError('manifest {0} is not valid JSON: {1}'.format(path, exc))
        app = parse_manifest(data, source=path)
        app['source'] = path
        return app
    raise ManifestError('unsupported manifest source: {0!r}'.format(type(source)))


def default_state_path(manifest_path):
    if not manifest_path or not isinstance(manifest_path, str):
        return None
    root, _ext = os.path.splitext(manifest_path)
    return root + '.checkpoint.json'


def extract_resolved(record):
    """Identity of the response actually returned by package_show."""
    if not isinstance(record, dict):
        return None
    return {
        'id': record.get('id'),
        'name': record.get('name'),
        'version': record.get('version'),
    }


class Checkpoint(object):
    """
    Durable per-slot export state.

    The state file is the recovery record: every manifest slot has an
    entry from the start (including pending originals), and only
    confirmed outcomes mutate it.  Writes are atomic.
    """

    def __init__(self, path, application, data=None, clock=None):
        self.path = path
        self.clock = clock
        if data is None:
            now = now_iso(clock)
            self.data = {
                'format': CHECKPOINT_FORMAT,
                'application_id': application['application_id'],
                'manifest_sha256': application['manifest_sha256'],
                'created_at': now,
                'updated_at': now,
                'slots': {slot['slot']: self._initial_slot(slot, now)
                          for slot in application['slots']},
                'bodies': {},
            }
        else:
            self.data = data

    @staticmethod
    def _initial_slot(slot, now):
        return {
            'slot': slot['slot'],
            'order': slot['order'],
            'request': slot['request'],
            'target_key': slot['target_key'],
            'status': _PENDING,
            'attempts': 0,
            'duplicates': 0,
            'first_settled_at': None,
            'settled_at': None,
            'body_sha256': None,
            'resolved': None,
            'shared_from': None,
            'error': None,
            'evidence': None,
        }

    @classmethod
    def open_or_create(cls, path, application, clock=None):
        if path and os.path.exists(path):
            return cls.load(path, application, clock=clock)
        checkpoint = cls(path, application, clock=clock)
        if path:
            checkpoint.save()
        return checkpoint

    @classmethod
    def load(cls, path, application, clock=None):
        try:
            with open(path, 'rb') as handle:
                data = json.loads(handle.read().decode('utf-8'))
        except OSError as exc:
            raise CheckpointError('cannot read checkpoint {0}: {1}'.format(path, exc))
        except ValueError as exc:
            raise CheckpointError('checkpoint {0} is not valid JSON: {1}'.format(path, exc))
        if not isinstance(data, dict) or data.get('format') != CHECKPOINT_FORMAT:
            raise CheckpointError('{0}: not a ckanapi ordered checkpoint'.format(path))
        if (data.get('application_id') != application['application_id']
                or data.get('manifest_sha256') != application['manifest_sha256']):
            raise CheckpointMismatch(
                'checkpoint {0} belongs to application {1!r} ({2}); '
                'refusing to apply application {3!r} ({4})'.format(
                    path, data.get('application_id'), data.get('manifest_sha256'),
                    application['application_id'], application['manifest_sha256']))
        for slot in application['slots']:
            if slot['slot'] not in data.get('slots', {}):
                raise CheckpointError(
                    'checkpoint {0} is missing slot {1!r}'.format(path, slot['slot']))
        return cls(path, application, data=data, clock=clock)

    def save(self):
        if not self.path:
            return
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        tmp_path = self.path + '.tmp'
        payload = json.dumps(self.data, ensure_ascii=False, indent=2,
                             sort_keys=False).encode('utf-8')
        with open(tmp_path, 'wb') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.path)

    def slot_state(self, slot_id):
        return self.data['slots'][slot_id]

    def is_settled(self, slot_id):
        return self.data['slots'][slot_id]['status'] in (_COMPLETE, _ERROR)

    def pending(self, slots):
        return [slot for slot in slots if not self.is_settled(slot['slot'])]

    def find_shared_donor(self, slot):
        """
        Return an already complete slot approving the same target version
        whose body is stored, so a resumed slot can share it without a
        new package_show call.
        """
        for other in self.data['slots'].values():
            if other['slot'] == slot['slot']:
                continue
            if other['status'] != _COMPLETE:
                continue
            if other.get('target_key') != slot['target_key']:
                continue
            body_sha = other.get('body_sha256')
            if body_sha and body_sha in self.data['bodies']:
                return other
        return None

    def apply_checkpoint_share(self, slot, donor):
        state = self.slot_state(slot['slot'])
        now = now_iso(self.clock)
        state['status'] = _COMPLETE
        state['body_sha256'] = donor['body_sha256']
        state['resolved'] = dict(donor['resolved'] or {})
        state['shared_from'] = donor['slot']
        state['settled_at'] = now
        state['first_settled_at'] = state['first_settled_at'] or now
        self.data['updated_at'] = now
        return 'shared'

    def record_group_reply(self, group, timestamp, error, record, detail=None):
        """
        Attribute one worker reply (a fetch target shared by one or more
        slots) to every slot in the group.  Returns 'duplicate' when the
        group was already settled by a repeated delivery.
        """
        member_ids = [slot['slot'] for slot in group['slots']]
        if all(self.is_settled(sid) for sid in member_ids):
            for sid in member_ids:
                self.slot_state(sid)['duplicates'] += 1
            return 'duplicate'

        now = now_iso(self.clock)
        body_sha = None
        resolved = None
        if error is None and record is not None:
            body_sha = sha256_hex(compact_json(record, sort_keys=True))
            self.data['bodies'].setdefault(body_sha, record)
            resolved = extract_resolved(record)

        for sid in member_ids:
            state = self.slot_state(sid)
            state['attempts'] += 1
            state['settled_at'] = now
            state['first_settled_at'] = state['first_settled_at'] or now
            if error is None and record is not None:
                state['status'] = _COMPLETE
                state['body_sha256'] = body_sha
                state['resolved'] = resolved
                state['error'] = None
                state['evidence'] = None
            else:
                state['status'] = _ERROR
                state['error'] = error or 'UnknownError'
                state['evidence'] = {
                    'timestamp': timestamp,
                    'error': error or 'UnknownError',
                    'detail': detail,
                    'request_params': group['params'],
                }
                state['body_sha256'] = None
                state['resolved'] = None
        self.data['updated_at'] = now
        return 'settled'

    def envelopes(self, slots):
        """Build ordered output envelopes for every manifest slot."""
        envelopes = []
        body_users = {}
        for slot in slots:
            state = self.slot_state(slot['slot'])
            if state.get('body_sha256'):
                body_users.setdefault(state['body_sha256'], []).append(slot['slot'])
        for slot in slots:
            state = self.slot_state(slot['slot'])
            body_sha = state.get('body_sha256')
            record = self.data['bodies'].get(body_sha) if body_sha else None
            shared = bool(body_sha) and len(body_users.get(body_sha, [])) > 1
            envelopes.append({
                'format': OUTPUT_FORMAT,
                'application_id': self.data['application_id'],
                'slot': slot['slot'],
                'order': slot['order'],
                'request': slot['request'],
                'target': {
                    'id': slot['target_key'][0],
                    'version': slot['target_key'][1],
                },
                'status': state['status'],
                'resolved': state.get('resolved'),
                'body_sha256': body_sha,
                'shared_body': shared,
                'shared_from': state.get('shared_from'),
                'attempts': state['attempts'],
                'duplicates': state['duplicates'],
                'first_settled_at': state.get('first_settled_at'),
                'settled_at': state.get('settled_at'),
                'error': state.get('error'),
                'evidence': state.get('evidence'),
                'record': record,
            })
        return envelopes


def write_ordered_jsonl(checkpoint, slots, stream):
    """Write one ordered envelope line per slot to a binary stream."""
    for envelope in checkpoint.envelopes(slots):
        stream.write(compact_json(envelope, sort_keys=True) + b'\n')
    if hasattr(stream, 'flush'):
        stream.flush()


def build_fetch_groups(application, checkpoint):
    """
    Decide which pending slots need a fetch.  Slots that can reuse a body
    already stored in the checkpoint are settled immediately; remaining
    slots are grouped by approved target so one package_show serves every
    slot explicitly naming the same version.
    """
    groups = []
    groups_by_key = {}
    for slot in application['slots']:
        if checkpoint.is_settled(slot['slot']):
            continue
        donor = checkpoint.find_shared_donor(slot)
        if donor is not None:
            checkpoint.apply_checkpoint_share(slot, donor)
            continue
        key = tuple(slot['target_key'])
        if key not in groups_by_key:
            group = {
                'gid': len(groups),
                'target_key': list(key),
                'params': dict(slot['params']),
                'slots': [],
            }
            groups_by_key[key] = group
            groups.append(group)
        groups_by_key[key]['slots'].append(slot)
    return groups


def _progress_line(slot, state):
    if state['status'] == _COMPLETE:
        resolved = state.get('resolved') or {}
        version = resolved.get('version')
        label = resolved.get('name') or resolved.get('id') or ''
        if version is not None:
            label = '{0}@v{1}'.format(label, version)
        extra = ' shared-from={0}'.format(state['shared_from']) if state.get('shared_from') else ''
        return '{order:>3} {slot:<24} complete {label}{extra}\n'.format(
            order=slot['order'] + 1, slot=slot['slot'], label=label, extra=extra)
    return '{order:>3} {slot:<24} error    {error} {detail}\n'.format(
        order=slot['order'] + 1, slot=slot['slot'],
        error=state.get('error') or 'UnknownError',
        detail=(state.get('evidence') or {}).get('detail') or '')


def export_application(ckan, manifest, state_path=None, output_stream=None,
        arguments=None, worker_pool=None, stdout=None, stderr=None,
        clock=None):
    """
    Run (or resume) an ordered application export.

    Returns a process-style exit code.  Checkpoint state is persisted after
    every confirmed group reply, so an interrupted run can be resumed by
    calling this function again with the same manifest and state path.
    """
    if stderr is None:
        stderr = getattr(sys.stderr, 'buffer', sys.stderr)
    if arguments is None:
        arguments = {}

    app = load_manifest(manifest)

    checkpoint = Checkpoint.open_or_create(state_path, app, clock=clock)
    groups = build_fetch_groups(app, checkpoint)
    checkpoint.save()

    quiet = bool(arguments.get('--quiet'))
    processes = int(arguments.get('--processes') or '1')
    if hasattr(ckan, 'parallel_limit'):
        processes = min(processes, ckan.parallel_limit)

    if groups:
        job_lines = []
        for group in groups:
            message = {
                '__ckanapi_app_job__': 1,
                'group': group['gid'],
                'params': group['params'],
            }
            job_lines.append((group['gid'], compact_json(message) + b'\n'))

        if worker_pool is None:
            from ckanapi.cli.dump import _worker_command_line
            worker_pool = workers.worker_pool
            cmd = _worker_command_line('datasets', arguments)
        else:
            cmd = None

        gid_to_group = {group['gid']: group for group in groups}
        duplicates = 0
        with quiet_int_pipe() as errors:
            try:
                pool = worker_pool(cmd, processes, iter(job_lines))
                for _job_ids, finished, result in pool:
                    if not result:
                        stderr.write(
                            b'ckanapi: a worker exited without a reply; '
                            b'checkpoint keeps all confirmed slots\n')
                        checkpoint.save()
                        return EXIT_WORKER_ERROR
                    try:
                        message = json.loads(result.decode('utf-8'))
                    except (ValueError, UnicodeDecodeError):
                        stderr.write(
                            b'ckanapi: received an incomplete worker reply; '
                            b'it was not recorded as complete\n')
                        checkpoint.save()
                        return EXIT_WORKER_ERROR
                    timestamp, error, record = message[0], message[1], message[2]
                    detail = message[3] if len(message) > 3 else None

                    group = gid_to_group.get(finished)
                    if group is None:
                        stderr.write(
                            ('ckanapi: reply for unknown job {0!r} ignored\n'.format(
                                finished)).encode('utf-8'))
                        continue

                    outcome = checkpoint.record_group_reply(
                        group, timestamp, error, record, detail=detail)
                    checkpoint.save()
                    if outcome == 'duplicate':
                        duplicates += 1

                    if not quiet:
                        for slot in group['slots']:
                            state = checkpoint.slot_state(slot['slot'])
                            stderr.write(_progress_line(slot, state).encode('utf-8'))
            except KeyboardInterrupt:
                checkpoint.save()
                return EXIT_INTERRUPTED
            except Exception as exc:  # worker cut / pipe failure etc.
                checkpoint.save()
                stderr.write(
                    ('ckanapi: ordered export stopped ({0}: {1}); '
                     'resume with the same --manifest and --state\n'.format(
                        type(exc).__name__, exc)).encode('utf-8'))
                return EXIT_WORKER_ERROR

            if 'interrupt' in errors:
                checkpoint.save()
                return EXIT_INTERRUPTED

        if duplicates and not quiet:
            stderr.write(
                ('ckanapi: ignored {0} duplicate reply/reply(s); '
                 'each slot is recorded once\n'.format(duplicates)).encode('utf-8'))

    pending = checkpoint.pending(app['slots'])
    if pending:
        stderr.write(
            ('ckanapi: {0} slot(s) still pending after the run: {1}\n'.format(
                len(pending), ', '.join(s['slot'] for s in pending))).encode('utf-8'))
        checkpoint.save()
        return EXIT_WORKER_ERROR

    if output_stream is not None:
        write_ordered_jsonl(checkpoint, app['slots'], output_stream)

    if not quiet:
        complete = sum(1 for s in app['slots']
                       if checkpoint.slot_state(s['slot'])['status'] == _COMPLETE)
        errors_count = len(app['slots']) - complete
        shared = sum(1 for env in checkpoint.envelopes(app['slots']) if env['shared_body'])
        stderr.write(
            ('ckanapi: application {0} delivered {1}/{2} slot(s)'
             '{3}; state={4}\n'.format(
                app['application_id'], complete, len(app['slots']),
                ', {0} with missing-evidence replies'.format(errors_count)
                if errors_count else '',
                state_path or '<in-memory>')).encode('utf-8'))
        if shared:
            stderr.write(
                ('ckanapi: {0} slot line(s) share a deduplicated approved body\n'.format(
                    shared)).encode('utf-8'))

    checkpoint.save()
    return EXIT_OK


def run_manifest_dump(ckan, arguments, stdout=None, stderr=None, worker_pool=None):
    """CLI entry point for ``ckanapi dump datasets --manifest ...``."""
    if stderr is None:
        stderr = getattr(sys.stderr, 'buffer', sys.stderr)

    manifest_path = (arguments.get('--manifest')
                     or arguments.get('--order-file'))
    try:
        app = load_manifest(manifest_path)
    except ManifestError as exc:
        stderr.write('ckanapi: invalid --manifest {0}: {1}\n'.format(
            manifest_path, exc).encode('utf-8'))
        return EXIT_BAD_MANIFEST

    state_path = (arguments.get('--state') or arguments.get('--checkpoint')
                  or default_state_path(app['source']))

    output_handle = stdout
    close_output = False
    if arguments.get('--output'):
        output_handle = open(arguments['--output'], 'wb')
        close_output = True

    gzip_handle = None
    output_stream = output_handle
    if arguments.get('--gzip'):
        gzip_handle = gzip.GzipFile(fileobj=output_handle)
        output_stream = gzip_handle

    try:
        return export_application(
            ckan, app, state_path=state_path, output_stream=output_stream,
            arguments=arguments, worker_pool=worker_pool, stderr=stderr)
    except CheckpointMismatch as exc:
        stderr.write('ckanapi: {0}\n'.format(exc).encode('utf-8'))
        return EXIT_STATE_MISMATCH
    except CheckpointError as exc:
        stderr.write('ckanapi: {0}\n'.format(exc).encode('utf-8'))
        return EXIT_BAD_MANIFEST
    finally:
        if gzip_handle is not None:
            gzip_handle.close()
        if close_output:
            output_handle.close()
